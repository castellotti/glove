"""The questions `glove new` asks, and the edits their answers make to the template's text.

Every default is the template's own choice or a library's, so glove holds no table of defaults.
The text is edited through a ruamel round-trip, so its comments and order stay; a template the
answers leave unchanged is written byte for byte."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from glove.api import foreign_writer, glove_home, is_secret_ref
from glove.api.commands import PLACEHOLDER, adapter_call, discover, get_profile

NETWORKS = ("none", "vpn", "tor", "direct")  # the egress choices (an egress needing settings: only the template's)
FEATURES = ("search", "playwright")  # asked with an egress: each needs one
KEEP = "<as in the template>"  # the model answer that leaves the template's llm block as it is
OTHER = "<other>"  # the context answer that asks for a number
CONTEXT_STEPS = (262144, 131072, 65536, 32768)  # offered below a model's maximum


class WizardError(ValueError):
    pass


@dataclass(frozen=True)
class Question:
    key: str  # its name where no terminal can ask it
    prompt: str
    choices: tuple[tuple[str, Any], ...]  # (title, value); values all bool: a yes/no question; none: typed
    default: Any
    check: Callable[[str], bool | str] | None = None  # a typed answer: True, or why it is refused


Ask = Callable[[Question], Any]


# --- text edits: ruamel finds where a key is; the edit is to those lines only, so every other
# line (comments, flow style, commented-out alternatives) stays byte for byte. Each re-parses.


def _load(text: str) -> CommentedMap:
    return YAML().load(text)


def _map(doc: CommentedMap, path: tuple[str, ...]) -> CommentedMap:
    for k in path:
        doc = doc[k]
    return doc


def _block_end(lines: list[str], start: int, indent: int) -> int:
    """The line after `start`'s block: what is indented deeper than its key (trailing blanks excluded)."""
    end = i = start + 1
    while i < len(lines):
        body = lines[i].strip()
        if body and len(lines[i]) - len(lines[i].lstrip()) <= indent:
            break
        i += 1
        if body:
            end = i
    return end


def _is_flow(text: str, m: Any) -> bool:
    """Whether `m` (a mapping found in `text`) is written `{…}`."""
    return isinstance(m, CommentedMap) and text.splitlines()[m.lc.line][m.lc.col:m.lc.col + 1] == "{"


def _edit_flow(text: str, m: CommentedMap, change: Callable[[dict], dict]) -> str:
    """`{…}` rewritten from `change(its contents)`, on its one line; a comment after it keeps its column."""
    lines = text.splitlines(keepends=True)
    line, col = m.lc.line, m.lc.col
    src, depth = lines[line], 0
    for end in range(col, len(src)):
        depth += {"{": 1, "}": -1}.get(src[end], 0)
        if depth == 0:
            break
    else:
        raise WizardError(f"line {line + 1}: a `{{…}}` over several lines; make it a block or edit it by hand")
    new = yaml.safe_dump(change(yaml.safe_load(src[col:end + 1])), default_flow_style=True, width=4096,
                         sort_keys=False).strip()
    rest, grow = src[end + 1:], len(new) - (end + 1 - col)
    pad = len(rest) - len(rest.lstrip(" "))
    if rest[pad:].startswith("#"):
        rest = rest[min(grow, pad - 1):] if grow > 0 else " " * -grow + rest
    lines[line] = src[:col] + new + rest
    return "".join(lines)


def delete_key(text: str, path: tuple[str, ...], key: str) -> str:
    if _is_flow(text, m := _map(_load(text), path)):
        return _edit_flow(text, m, lambda d: {k: v for k, v in d.items() if k != key})
    line, col = m.lc.key(key)
    lines = text.splitlines(keepends=True)
    return "".join(lines[:line] + lines[_block_end(lines, line, col):])


def insert_key(text: str, path: tuple[str, ...], entry: str, before: str | None = None, *,
               first: bool = False) -> str:
    """`entry` (one line, no indent) as a key of the mapping at `path`: right under its parent's key
    (`first`), before the key `before`, else last. An empty mapping (`llm:` alone) takes it too."""
    doc = _load(text)
    parent, m = _map(doc, path[:-1]), _map(doc, path)
    if _is_flow(text, m):
        def put(d: dict) -> dict:
            (k, v), = yaml.safe_load(entry).items()
            order = [x for x in d if x != k]
            at = 0 if first else order.index(before) if before in order else len(order)
            return {x: (v if x == k else d[x]) for x in [*order[:at], k, *order[at:]]}
        return _edit_flow(text, m, put)
    keys = list(m) if isinstance(m, CommentedMap) else []
    pline, pcol = parent.lc.key(path[-1])
    col = m.lc.key(keys[0])[1] if keys else pcol + 2
    lines = text.splitlines(keepends=True)
    if first or not keys:
        at = pline + 1
    elif before is not None:
        at = m.lc.key(before)[0]
    else:
        last, last_col = m.lc.key(keys[-1])
        at = _block_end(lines, last, last_col)
    return "".join([*lines[:at], " " * col + entry + "\n", *lines[at:]])


def replace_key(text: str, path: tuple[str, ...], key: str, entry: str) -> str:
    """`entry` (one line, no indent) in place of `key` and its block."""
    if _is_flow(text, m := _map(_load(text), path)):
        (k, v), = yaml.safe_load(entry).items()
        return _edit_flow(text, m, lambda d: {(k if x == key else x): (v if x == key else d[x]) for x in d})
    line, col = m.lc.key(key)
    lines = text.splitlines(keepends=True)
    return "".join([*lines[:line], " " * col + entry + "\n", *lines[_block_end(lines, line, col):]])


def set_key(text: str, path: tuple[str, ...], key: str, value: str) -> str:
    """A one-line `key: value` in place of the key's line (its comment goes: it described the old value)."""
    if _is_flow(text, m := _map(_load(text), path)):
        return _edit_flow(text, m, lambda d: {**d, key: yaml.safe_load(value)})
    line, col = m.lc.key(key)
    lines = text.splitlines(keepends=True)
    lines[line] = " " * col + f"{key}: {value}\n"
    return "".join(lines)


def _next_key(m: CommentedMap, key: str) -> str | None:
    keys = list(m)
    return keys[keys.index(key) + 1] if keys.index(key) + 1 < len(keys) else None


# ext → (its library file, the key of its entries, what an entry may set besides its settings)
LIBRARIES = {"llm": ("llm.yml", "models", {"like", "harnesses"}), "vpn": ("vpn.yml", "vpns", {"like"})}


def _private(path: Path) -> bool:
    """Writable by you only: the file, its directory, and where a symlink leads (as the `profiles` library)."""
    real = path.resolve()
    return not any(p.exists() and foreign_writer(p.stat(), ancestor=p not in (path, real))
                   for p in (path.parent, path, real, *real.parents))


def _read(ext: str) -> tuple[str | None, dict[str, dict]]:
    """(its `default:`, its entries) from `~/.glove/profiles/<file>`; nothing where the extension would
    refuse the library (missing, broken, writable by others, an unknown key, a secret not by reference:
    `glove check` says why), so the menus offer no entry `glove up` refuses."""
    file, key, extra = LIBRARIES[ext]
    path = glove_home() / "profiles" / file
    try:
        if not path.is_file() or not _private(path):
            return None, {}
        doc = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError):
        return None, {}
    schema = discover()[ext].settings_schema
    keys = set(schema) - {"use", key} | extra
    secrets = {k for k, spec in schema.items() if isinstance(spec, dict) and spec.get("type") == "secret"}
    got = doc.get(key) if isinstance(doc, dict) else None
    if not isinstance(got, dict) or set(doc) - {key, "default"} or not all(
            isinstance(e, dict) and not set(e) - keys and all(
                not isinstance(e[k], str) or is_secret_ref(e[k]) for k in secrets & set(e)) for e in got.values()):
        return None, {}
    entries = {str(n): e for n, e in got.items()}
    default = doc.get("default")
    if default is not None and (isinstance(default, bool) or str(default) not in entries):
        return None, {}
    return (None if default is None else str(default)), entries


def library() -> dict[str, dict]:
    """The model library's entries (`~/.glove/profiles/llm.yml`)."""
    return _read("llm")[1]


def vpn_library() -> tuple[str | None, dict[str, dict]]:
    """(its `default:`, its entries) from `~/.glove/profiles/vpn.yml`."""
    return _read("vpn")


def _value(name: str, default: str | None, entries: dict, chosen: Any) -> str:
    """What picking a library entry writes: `default` for the library's default (the session follows
    it), unless the template names it (or an entry is named `default`)."""
    return "default" if name == default and name != chosen and "default" not in entries else name


# --- the model ----------------------------------------------------------------------------


def _sub(entry: dict, key: str) -> dict:
    """`entry[key]` where it is a mapping, else {}."""
    return entry.get(key) if isinstance(entry.get(key), dict) else {}


def _title(name: str, entry: dict, where: str) -> str:
    caps = _sub(entry, "capabilities")
    bits = [str(entry["model"])] if isinstance(entry.get("model"), str) else []
    if isinstance(ctx := caps.get("context_window"), int):
        bits.append(f"{ctx // 1000}K")
    if caps.get("vision"):
        bits.append("vision")
    return f"{name}  ({', '.join([*bits, where])})"


def _own(llm: dict) -> dict[str, dict]:
    return {str(n): e for n, e in (llm.get("models") or {}).items() if isinstance(e, dict)}


def model_question(llm: dict, lib: dict[str, dict], default: str | None = None) -> Question | None:
    """The template's own `models:`, then the library's entries that fit (one setting its own
    `provider` only where the template's is unset or the same), then the template's flat block.
    The library's `default` is offered as `default` (`_value`)."""
    own = _own(llm)
    pool = {**lib, **own}
    fixed = llm.get("provider") if llm.get("provider") != PLACEHOLDER else None
    seen = {n: resolved(pool, n) for n in pool}
    choices = [(_title(n, seen[n], "template"), n) for n in own]
    choices += [(_title(n, seen[n], "library, default" if n == default else "library"),
                 _value(n, default, pool, llm.get("use"))) for n in lib
                if n not in own and (fixed is None or seen[n].get("provider", fixed) == fixed)]
    if not choices:
        return None
    default = llm.get("use")  # the template's choice
    if default not in [v for _, v in choices]:  # flat, or naming a target not offered here
        default = KEEP
        todo = any(v == PLACEHOLDER for v in llm.values())
        choices.append((f"as in the template{' (fill in its <set-me>s)' if todo else ''}", KEEP))
    return Question("model", "Model", tuple(choices), default)


def apply_model(text: str, llm: dict, name: str, entry: dict) -> str:
    """`use: name`; the keys the entry sets go (it wins over them), and the `<set-me>`s but `provider`'s
    (a cloud entry sets no endpoint; an entry without a provider still needs the template's)."""
    path = ("extensions", "llm")
    gone = [k for k in llm if k not in ("harness", "use", "models")
            and (k in entry or (llm[k] == PLACEHOLDER and k != "provider"))]
    for k in gone:
        text = delete_key(text, path, k)
    if "use" in llm:
        return set_key(text, path, "use", name)
    return insert_key(text, path, f"use: {name}   # a name from `models:` or ~/.glove/profiles/llm.yml", first=True)


# --- the context size and the thinking level: the chosen entry's own, else a variant of it ---------


def _base(pool: dict[str, dict], name: str) -> str:
    """The entry a variant is `like` (one in the pool, not itself), else `name`."""
    like = str(pool[name].get("like"))
    return like if like in pool and like != name else name


def resolved(pool: dict[str, dict], name: str, harness: str = "") -> dict:
    """The entry as llm sees it in a `harness` session: laid over its `like`, with that harness's
    `harnesses` block laid over its `harness` (llm's `settings` hook decides; this only reads)."""
    entry = dict(pool[name])
    entry.pop("like", None)
    if (base := _base(pool, name)) != name:
        entry = _overlay(pool[base], entry)
    if isinstance(own := (entry.pop("harnesses", None) or {}).get(harness), dict):
        entry["harness"] = _overlay(_sub(entry, "harness"), own)
    return entry


def _overlay(base: dict, top: dict) -> dict:
    out = dict(base)
    for k, v in top.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = _overlay(out[k] if isinstance(out.get(k), dict) else {}, v) if isinstance(v, dict) else v
    return out


def _tokens(top: int) -> Callable[[str], bool | str]:
    def check(typed: str) -> bool | str:
        n = int(typed) if typed.strip().isdigit() else 0
        return 1024 <= n <= top or f"a number of tokens from 1024 to {top}"
    return check


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def context_questions(top: Any, now: Any) -> tuple[Question, Callable[[], Question]] | None:
    """The context window: the model's maximum `top` or less (default: `now`, the one set, else the
    maximum); `OTHER` asks for a number."""
    if (top := _int(top)) is None:
        return None
    steps = [(f"{n:,}", n) for n in CONTEXT_STEPS if n < top]
    if (now := _int(now)) is not None and 1024 <= now < top and now not in CONTEXT_STEPS:
        steps = sorted([*steps, (f"{now:,}", now)], key=lambda c: -c[1])
    q = Question("context", "Context window (tokens)", ((f"{top:,} (the model's maximum)", top), *steps,
                                                        ("other: type a number", OTHER)),
                 now if now is not None and 1024 <= now <= top else top)
    return q, lambda: Question("tokens", f"Context window (tokens, at most {top:,})", (), str(top), _tokens(top))


def thinking_question(profile: Any, caps: dict, now: dict) -> tuple[str, Question, str] | None:
    """(the harness's setting, the question, the level it starts at unless set) for a reasoning model
    in a harness that has a level (its adapter's `thinking`): the levels both accept; default the one
    `now` (its settings) sets, else the harness's own start, so taking it writes nothing."""
    if profile is None or not caps.get("reasoning"):
        return None
    got = adapter_call(profile, "thinking", caps.get("reasoning_levels"))
    if not got or not got[1]:
        return None
    setting, levels, start = got
    default = now.get(setting) if now.get(setting) in levels else start
    return setting, Question("thinking", "Thinking level", tuple((lvl, lvl) for lvl in levels), default), start


def add_variant(text: str, llm: dict, variant: str, entry: dict) -> str:
    """A session `models:` entry (names only: what the library holds stays there)."""
    path = ("extensions", "llm")
    line = yaml.safe_dump({variant: entry}, default_flow_style=True, width=4096, sort_keys=False).strip()[1:-1]
    if isinstance(llm.get("models"), dict) and llm["models"]:
        return insert_key(text, (*path, "models"), line)
    if "models" in llm:
        text = delete_key(text, path, "models")
    return insert_key(text, path, f"models: {{{line}}}")


def apply_level(text: str, llm: dict, setting: str, level: str) -> str:
    """`harness: {<setting>: level}` in the session's llm block (shared by every target)."""
    path = ("extensions", "llm")
    own = llm.get("harness")
    if isinstance(own, dict) and setting in own:
        return set_key(text, (*path, "harness"), setting, level)
    if isinstance(own, dict) and (own or _is_flow(text, own)):
        return insert_key(text, (*path, "harness"), f"{setting}: {level}")
    if "harness" in llm:
        text = delete_key(text, path, "harness")
    return insert_key(text, path, f"harness: {{{setting}: {level}}}")


# --- the network and what needs it --------------------------------------------------------


def _egress(exts: dict, manifests: dict) -> list[str]:
    return [n for n in exts if n in manifests and "egress" in manifests[n].provides]


def _required(m) -> bool:
    return any(isinstance(s, dict) and s.get("required") for s in m.settings_schema.values())


def network_question(exts: dict, manifests: dict, vpns: tuple[str | None, dict[str, dict]] = (None, {})
                     ) -> Question | None:
    """none, and each egress in NETWORKS that runs without settings, or that the template configures;
    for vpn, also each in the VPN library (`("vpn", name)`: `vpn: {use: name}`). None for a template
    whose egress is another (corporate: its gate is the point of it)."""
    current = (_egress(exts, manifests) or ["none"])[0]
    if current not in NETWORKS:
        return None
    default, lib = vpns
    value: Any = current
    titles = {"none": "none (offline)", current: f"{current} (as in the template)"}
    use = exts["vpn"].get("use") if current == "vpn" and isinstance(exts.get("vpn"), dict) else None
    real = default if use == "default" and use not in lib else use  # the entry the template picks
    if isinstance(use, str) and real in lib:
        value = ("vpn", use)
        titles[value] = f"vpn: {real} ({'library default, ' if real != use else ''}as in the template)"
    named = [(f"vpn: {e} (library{', default' if e == default else ''})", ("vpn", _value(e, default, lib, use)))
             for e in lib if "vpn" in manifests and not (value != current and e == real)]
    choices: list[tuple[str, Any]] = []
    for n in NETWORKS:
        if n == "vpn":
            choices += [(titles[value], value)] * (current == "vpn") + named
        elif n in ("none", current) or (n in manifests and not _required(manifests[n])):
            choices.append((titles.get(n, n), n))
    return Question("network", "Network", tuple(choices), value)


def _when(when: Any, settings: Any, m) -> bool:
    """A manifest `when:` over the extension's own settings (given, else the default)."""
    if not isinstance(when, dict):
        return True
    given = settings if isinstance(settings, dict) else {}
    for k, want in when.items():
        v = given.get(k, (m.settings_schema.get(k) or {}).get("default"))
        if not (v in want if isinstance(want, list) else v == want):
            return False
    return True


def needs_egress(m, settings: Any) -> bool:
    for r in m.raw.get("requires") or []:
        if r == "egress" or (isinstance(r, dict) and r.get("slot") == "egress" and _when(r.get("when"), settings, m)):
            return True
    return False


def apply_network(text: str, exts: dict, choice: Any, manifests: dict) -> str:
    """Swap the egress in place (after `llm` when there was none); none also drops what needs one.
    `("vpn", name)`: `vpn: {use: name}`, the VPN's settings left to the library."""
    path = ("extensions",)
    current = _egress(exts, manifests)
    if choice == "none":
        entry = None
    elif isinstance(choice, tuple):
        entry = "vpn: " + yaml.safe_dump({"use": choice[1]}, default_flow_style=True).strip()
    else:
        entry = f"{choice}: {{}}"
    if entry and current:
        text = replace_key(text, path, current.pop(0), entry)
    elif entry:
        text = insert_key(text, path, entry, _next_key(_map(_load(text), path), "llm") if "llm" in exts else None)
    for n in current:
        text = delete_key(text, path, n)
    if choice == "none":
        for n in [n for n in exts if n in manifests and needs_egress(manifests[n], exts[n])]:
            text = delete_key(text, path, n)
    return text


def yes_no(key: str, prompt: str, default: bool) -> Question:
    return Question(key, prompt, (("yes", True), ("no", False)), default)


def apply_feature(text: str, name: str, on: bool, manifests: dict) -> str:
    """`name: {}` after the egress, or the block gone."""
    path = ("extensions",)
    if not on:
        return delete_key(text, path, name)
    exts = _map(_load(text), path)
    near = [n for n in exts if n in (*_egress(exts, manifests), *FEATURES)]  # after the egress and its kin
    return insert_key(text, path, f"{name}: {{}}", _next_key(exts, near[-1]) if near else None)


def apply_vnc(text: str, on: bool) -> str:
    """playwright `mode: novnc` set, or (headless, the default) dropped."""
    path = ("extensions", "playwright")
    pw = _map(_load(text), path)
    if not isinstance(pw, CommentedMap):  # `playwright:` with no value
        return set_key(text, path[:1], "playwright", "{mode: novnc}" if on else "{}")
    if "mode" in pw:
        return set_key(text, path, "mode", "novnc") if on else delete_key(text, path, "mode")
    if not on:
        return text
    return insert_key(text, path, "mode: novnc", first=True)


# --- the whole run --------------------------------------------------------------------------


def _size_and_level(text: str, answer: Callable[[Question], Any], name: str, pool: dict[str, dict],
                    harness: str) -> str:
    """Q3 and Q5 for the chosen entry, measured against its base (the entry, or what a variant is
    `like`): the base as it is, `use:` the base; a smaller context or a level the base fixes, a variant
    of it (one already in the pool when the same); a level it leaves open, the session's `harness`."""
    try:
        profile = get_profile(harness)
    except ValueError:  # unknown or missing: `glove check` says so; nothing harness-specific is asked
        profile = None
    base = _base(pool, name)
    cur, top = resolved(pool, name, harness), resolved(pool, base, harness)
    caps, top_caps, fixed = _sub(cur, "capabilities"), _sub(top, "capabilities"), _sub(cur, "harness")
    llm = _load(text)["extensions"]["llm"]
    body: dict[str, Any] = {}
    own: dict[str, Any] = {}  # the variant's `harnesses: {<harness>: …}`
    suffix = ""
    if qs := context_questions(top_caps.get("context_window"), caps.get("context_window")):
        size = answer(qs[0])
        if size == OTHER:
            size = int(answer(qs[1]()))
        if size != top_caps["context_window"]:
            body["capabilities"] = {"context_window": size}
            if (mt := _int(top_caps.get("max_tokens"))) is not None and mt > size // 4:  # room to read
                body["capabilities"]["max_tokens"] = mt = size // 4
            if profile is not None and mt is not None:
                own.update(adapter_call(profile, "context_settings", size, mt, default=None) or {})
            suffix += f"-{size // 1024}k"
    shared = _sub(llm, "harness")
    if got := thinking_question(profile, caps, {**shared, **fixed}):
        setting, q, start = got
        level = answer(q)
        if setting in fixed:  # the entry (or its variant) fixes it: it wins over the session's
            if level != _sub(top, "harness").get(setting):
                own[setting] = level
                suffix += f"-{level}"
        elif level != shared.get(setting) and (setting in shared or level != start):
            text = apply_level(text, llm, setting, level)
            llm = _load(text)["extensions"]["llm"]
    target = base
    if body or own:
        want = {"like": base, **body, **({"harnesses": {harness: own}} if own else {})}
        target, n = base + suffix, 1
        while target in pool and pool[target] != want:  # a name taken by another entry
            n += 1
            target = f"{base}{suffix}-{n}"
        if target not in pool:
            text = add_variant(text, llm, target, want)
    return text if target == name else set_key(text, ("extensions", "llm"), "use", target)


def run(text: str, ask: Ask, use: str | None = None) -> tuple[str, list[tuple[str, str]]]:
    """(the session file's text, the answers as (question, answer title))."""
    doc = _load(text)
    exts = doc.get("extensions") if isinstance(doc, dict) else None
    if not isinstance(exts, CommentedMap):
        raise WizardError("the template has no `extensions:` mapping")
    manifests = discover()
    answers: list[tuple[str, str]] = []

    def answer(q: Question, given: Any = None) -> Any:
        value = ask(q) if given is None else given
        if not q.choices:  # typed
            if (why := q.check(str(value)) if q.check else True) is not True:
                raise WizardError(f"{q.key}: {value!r}: {why}")
            answers.append((q.prompt, str(value)))
            return value
        title = next((t for t, v in q.choices if v == value), None)
        if title is None:
            raise WizardError(f"{q.key}: {value!r} is not one of {', '.join(str(v) for _, v in q.choices)}")
        answers.append((q.prompt, title))
        return value

    llm = exts.get("llm")
    lib_default, lib = _read("llm")
    q = model_question(llm, lib, lib_default) if isinstance(llm, CommentedMap) else None
    if q is None and use is not None:
        raise WizardError("--use: this template's llm block has no named targets, and the library has none that fit")
    if q is not None and use == "default" and lib_default and use not in [v for _, v in q.choices]:
        use = lib_default  # the template names the library's default itself: that name stays
    if q is not None and (name := answer(q, use)) != KEEP:
        pool = {**lib, **_own(llm)}
        real = lib_default if name == "default" and name not in pool else name  # what `default` picks
        if name != llm.get("use"):
            text = apply_model(text, llm, name, resolved(pool, real))
        text = _size_and_level(text, answer, real, pool, str(doc.get("harness") or ""))

    q = network_question(exts, manifests, vpn_library())
    if q is not None and (net := answer(q)) != q.default:
        text = apply_network(text, exts, net, manifests)
    exts = _load(text)["extensions"]
    if _egress(exts, manifests):
        for name, prompt in zip(FEATURES, ("Web search (SearXNG)", "Browser (Playwright)"), strict=True):
            if name in manifests and (on := answer(yes_no(name, prompt, name in exts))) != (name in exts):
                text = apply_feature(text, name, on, manifests)
        pw = _load(text)["extensions"].get("playwright", False)
        if pw is not False:
            had = isinstance(pw, dict) and pw.get("mode") == "novnc"
            if (on := answer(yes_no("vnc", "Watch the browser (noVNC)", had))) != had:
                text = apply_vnc(text, on)
    try:
        if not isinstance(yaml.safe_load(text), dict):
            raise WizardError("the edited file is not a mapping")
    except yaml.YAMLError as e:  # a template shape the edits do not handle: nothing is written
        raise WizardError(f"the edits broke the file ({e}); create it with --yes and edit it by hand") from e
    return text, answers
