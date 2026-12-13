"""Named entries a session picks with `use:`: its own (`models:`, `vpns:`, …) or a library's,
`~/.glove/profiles/<file>`. llm and vpn call `choose` from their `settings` hook.

A library is a mapping: `<key>:` (name → settings) and an optional `default:`, the name `use: default`
picks. Only you may change it (`foreign_writer`): it decides where a key goes and, for vpn, which hook
runs. An entry may say `like: <name>`: it is laid over that entry (a variant names its base). A path
in a library entry is relative to the library's directory: `choose` hands it on as `profiles:<path>`
(`PREFIX`), which a session may also write, and `library_file` finds."""

from __future__ import annotations

import copy
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from glove.api import foreign_writer, glove_home, is_secret_ref

DEFAULT = "default"  # `use: default`: the library's `default:` (unless an entry has that name)
PREFIX = "profiles:"  # a path in ~/.glove/profiles/


def overlay(base: dict[str, Any], top: dict[str, Any]) -> dict[str, Any]:
    """`top` over `base`: mappings merge, a null removes the key, anything else replaces."""
    out = dict(base)
    for k, v in top.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict):  # a null inside removes, even with nothing to merge with
            out[k] = overlay(out[k] if isinstance(out.get(k), dict) else {}, v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def entry_check(manifest: Path, key: str, error: type[Exception], extra: frozenset[str] = frozenset()
                ) -> Callable[[str, dict[str, Any]], None]:
    """A `check` for `choose`: every entry is a mapping of the extension's settings (`manifest`'s, but
    `use` and `key`), `like` and `extra`, with a secret only by reference (core checks the chosen one's
    values as a flat block)."""
    schema = yaml.safe_load(manifest.read_text())["settings"]
    keys = frozenset(schema) - {"use", key} | {"like"} | extra
    secrets = sorted(k for k, spec in schema.items() if isinstance(spec, dict) and spec.get("type") == "secret")

    def check(where: str, entries: dict[str, Any]) -> None:
        for n, entry in entries.items():
            if not isinstance(entry, dict):
                raise error(f"{where}.{n} must be a mapping of settings")
            if bad := sorted(set(entry) - keys):
                raise error(f"{where}.{n}: unknown setting(s) {bad} (known: {sorted(keys)})")
            for k in secrets:
                if isinstance(entry.get(k), str) and not is_secret_ref(entry[k]):
                    raise error(f"{where}.{n}.{k} is a secret: use a reference (keychain:<service> | env:<VAR>)")
    return check


def library_dir() -> Path:
    return glove_home() / "profiles"


def library_file(value: str, error: type[Exception] = ValueError) -> Path:
    """`profiles:<path>` → the file. It must resolve inside the library's directory (a symlink may not lead
    out), and neither it nor a directory on the way may be writable by another user."""
    root = library_dir().resolve()
    path = (root / value.removeprefix(PREFIX)).resolve()
    if not value.startswith(PREFIX) or not path.is_relative_to(root):
        raise error(f"{value!r} resolves outside {library_dir()} ({path})")
    for p in (path, *path.parents):
        if p.exists() and (why := foreign_writer(p.stat())):
            raise error(f"{p}: {why}")
        if p == root:
            break
    return path


def read(file: str, key: str, error: type[Exception] = ValueError) -> tuple[Path, str | None, dict[str, Any]]:
    """(its path, its `default:`, its entries); none when the file is missing."""
    path = library_dir() / file
    try:
        real = path.resolve()  # a symlink's target and every directory above it, too: whoever can
        for p in (path.parent, path, real, *real.parents):  # swap the file decides where keys go
            if p.exists() and (why := foreign_writer(p.stat(), ancestor=p not in (path, real))):
                raise error(f"{p}: {why}; refusing to read it")
        doc = (yaml.safe_load(path.read_text()) if path.is_file() else None) or {}
    except (OSError, yaml.YAMLError) as e:
        raise error(f"{path}: {e}") from e
    if not isinstance(doc, dict) or set(doc) - {key, DEFAULT} or not isinstance(lib := doc.get(key) or {}, dict):
        raise error(f"{path}: must be a mapping of `{key}:` (name → settings) and an optional `default:` (a name)")
    lib = {str(n): e for n, e in lib.items()}  # a YAML name like `2024` reads as a number
    if (default := doc.get(DEFAULT)) is not None and (isinstance(default, bool) or str(default) not in lib):
        raise error(f"{path}: default: {default!r} must name one of its {key} ({sorted(lib)})")
    return path, None if default is None else str(default), lib


def choose(given: dict[str, Any], *, ext: str, key: str, file: str, check: Callable[[str, dict], None],
           error: type[Exception] = ValueError, paths: tuple[str, ...] = (),
           shape: Callable[[dict], dict] = lambda e: e) -> dict[str, Any]:
    """`given` with the `use:` entry laid over it, `key` gone and `use` naming the entry. `check(where,
    entries)` sees every entry, chosen or not; `shape` gets the chosen one before it is laid over; the
    `paths` keys of a library entry become `profiles:<path>`. Without `use:` the settings pass as given
    and the library is not read (a typo there breaks only its users)."""
    mine = {} if given.get(key) is None else given[key]
    if not isinstance(mine, dict):
        raise error(f"{ext}.{key} must be a mapping (name → settings)")
    mine = {str(n): e for n, e in mine.items()}
    rest, use = {k: v for k, v in given.items() if k != key}, given.get("use")
    if use is None:
        if mine:
            raise error(f"{ext}.{key} is set but {ext}.use is not: pick one of {sorted(mine)}")
        return rest
    if isinstance(use, bool) or not isinstance(use, str | int):
        raise error(f"{ext}.use must be a name from {ext}.{key}, got {use!r}")
    path, default, lib = read(file, key, error)
    check(f"{ext}.{key}", mine)
    check(f"{path}: {key}", lib)
    lib = {n: {k: f"{PREFIX}{v}" if k in paths and isinstance(v, str) and not v.startswith(PREFIX) else v
               for k, v in e.items()} for n, e in lib.items()}
    pool = {**lib, **mine}  # a session entry replaces the library's whole
    name = str(use)
    if name == DEFAULT and name not in pool and default is not None:
        name, entry = default, lib[default]  # the library's, even where the session has one of that name
    else:
        entry = pool.get(name)
    if entry is None:
        hint = "" if name != DEFAULT else f"; {path} sets no `default:`"
        raise error(f"{ext}.use: {name!r} is not in {key} (session: {sorted(mine)}; {path}: {sorted(lib)}{hint})")
    ours, entry = entry is mine.get(name), dict(entry)
    if (like := entry.pop("like", None)) is not None:
        base = pool.get(str(like))
        if base is None or str(like) == name or "like" in base:
            where = f"{ext}.{key}" if ours else f"{path}: {key}"
            raise error(f"{where}.{name}.like: {like!r} must name another entry, one without `like`")
        entry = overlay(base, entry)
    return overlay({**rest, "use": name}, shape(entry))
