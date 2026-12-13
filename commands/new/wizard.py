"""The questions `glove new` asks, and the edits their answers make to the template's text.

Every default is the template's own choice or a library's, so glove holds no table of defaults.
The text is edited through a ruamel round-trip, so its comments and order stay; a template the
answers leave unchanged is written byte for byte."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from glove.api import foreign_writer, glove_home
from glove.api.commands import PLACEHOLDER, discover

NETWORKS = ("none", "vpn", "tor", "direct")  # the egress choices (an egress needing settings: only the template's)
FEATURES = ("search", "playwright")  # asked with an egress: each needs one
KEEP = "<as in the template>"  # the model answer that leaves the template's llm block as it is


class WizardError(ValueError):
    pass


@dataclass(frozen=True)
class Question:
    key: str  # its name where no terminal can ask it
    prompt: str
    choices: tuple[tuple[str, Any], ...]  # (title, value); values all bool: a yes/no question
    default: Any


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


def library() -> dict[str, dict]:
    """`~/.glove/profiles/llm.yml`'s entries; none when it is missing, broken or writable by others (llm
    would refuse it: `glove check` says why)."""
    path = glove_home() / "profiles" / "llm.yml"
    try:
        if not path.is_file() or any(foreign_writer(p.stat()) for p in (path.parent, path)):
            return {}
        doc = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError):
        return {}
    models = doc.get("models") if isinstance(doc, dict) else None
    return {str(n): e for n, e in models.items() if isinstance(e, dict)} if isinstance(models, dict) else {}


# --- the model ----------------------------------------------------------------------------


def _title(name: str, entry: dict, where: str) -> str:
    caps = entry.get("capabilities") if isinstance(entry.get("capabilities"), dict) else {}
    bits = [str(entry["model"])] if isinstance(entry.get("model"), str) else []
    if isinstance(ctx := caps.get("context_window"), int):
        bits.append(f"{ctx // 1000}K")
    if caps.get("vision"):
        bits.append("vision")
    return f"{name}  ({', '.join([*bits, where])})"


def _own(llm: dict) -> dict[str, dict]:
    return {str(n): e for n, e in (llm.get("models") or {}).items() if isinstance(e, dict)}


def model_question(llm: dict, lib: dict[str, dict]) -> Question | None:
    """The template's own `models:`, then the library's entries that fit (one setting its own
    `provider` only where the template's is unset or the same), then the template's flat block."""
    own = _own(llm)
    fixed = llm.get("provider") if llm.get("provider") != PLACEHOLDER else None
    choices = [(_title(n, e, "template"), n) for n, e in own.items()]
    choices += [(_title(n, e, "library"), n) for n, e in lib.items()
                if n not in own and (fixed is None or e.get("provider", fixed) == fixed)]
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


# --- the network and what needs it --------------------------------------------------------


def _egress(exts: dict, manifests: dict) -> list[str]:
    return [n for n in exts if n in manifests and "egress" in manifests[n].provides]


def _required(m) -> bool:
    return any(isinstance(s, dict) and s.get("required") for s in m.settings_schema.values())


def network_question(exts: dict, manifests: dict) -> Question | None:
    """none, and each egress in NETWORKS that runs without settings, or that the template configures.
    None for a template whose egress is another (corporate: its gate is the point of it)."""
    current = (_egress(exts, manifests) or ["none"])[0]
    if current not in NETWORKS:
        return None
    options = [n for n in NETWORKS if n in ("none", current) or (n in manifests and not _required(manifests[n]))]
    titles = {"none": "none (offline)", current: f"{current} (as in the template)"}
    return Question("network", "Network", tuple((titles.get(n, n), n) for n in options), current)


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


def apply_network(text: str, exts: dict, choice: str, manifests: dict) -> str:
    """Swap the egress in place (after `llm` when there was none); none also drops what needs one."""
    path = ("extensions",)
    current = _egress(exts, manifests)
    if choice != "none":
        at = current[0] if current else _next_key(_map(_load(text), path), "llm") if "llm" in exts else None
        text = insert_key(text, path, f"{choice}: {{}}", at)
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
        title = next((t for t, v in q.choices if v == value), None)
        if title is None:
            raise WizardError(f"{q.key}: {value!r} is not one of {', '.join(str(v) for _, v in q.choices)}")
        answers.append((q.prompt, title))
        return value

    llm = exts.get("llm")
    q = model_question(llm, lib := library()) if isinstance(llm, CommentedMap) else None
    if q is None and use is not None:
        raise WizardError("--use: this template's llm block has no named targets, and the library has none that fit")
    if q is not None and (name := answer(q, use)) != KEEP and name != llm.get("use"):
        text = apply_model(text, llm, name, {**lib, **_own(llm)}[name])

    q = network_question(exts, manifests)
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
