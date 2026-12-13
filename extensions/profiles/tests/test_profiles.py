"""`profiles`: the library llm and vpn pick their `use:` entry with (`default:`, `like`, paths)."""

from __future__ import annotations

import os

import pytest
import yaml

from extensions.profiles.profiles import PREFIX, choose, library_file, read


def _lib(home, doc) -> os.PathLike:
    path = home / "profiles" / "t.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc))
    return path


def _check(where, entries):
    for n, e in entries.items():
        if not isinstance(e, dict):
            raise ValueError(f"{where}.{n} must be a mapping")


def _choose(given, **kw):
    return choose(given, ext="t", key="items", file="t.yml", check=_check, **kw)


def test_no_use_passes_through_and_reads_nothing(home):
    _lib(home, {"items": "broken"})
    assert _choose({"a": 1}) == {"a": 1}


def test_use_default_is_the_librarys_default(home):
    _lib(home, {"default": "b", "items": {"a": {"x": 1}, "b": {"x": 2}}})
    assert _choose({"use": "default", "y": 0}) == {"use": "b", "x": 2, "y": 0}


def test_an_entry_named_default_wins_over_the_librarys(home):
    _lib(home, {"default": "b", "items": {"b": {"x": 2}}})
    assert _choose({"use": "default", "items": {"default": {"x": 9}}})["x"] == 9


def test_use_default_without_one_says_so(home):
    path = _lib(home, {"items": {"a": {}}})
    with pytest.raises(ValueError, match=f"'default' is not in items .*; {path} sets no `default:`"):
        _choose({"use": "default"})


@pytest.mark.parametrize("default", ["nope", True])
def test_the_default_must_name_an_entry(home, default):
    path = _lib(home, {"default": default, "items": {"a": {}}})
    with pytest.raises(ValueError, match=rf"{path}: default: .* must name one of its items \(\['a'\]\)"):
        read("t.yml", "items")


def test_only_items_and_default(home):
    path = _lib(home, {"items": {}, "other": 1})
    with pytest.raises(ValueError, match=f"{path}: must be a mapping of `items:`"):
        read("t.yml", "items")


def test_a_library_entrys_path_is_the_librarys(home):
    _lib(home, {"items": {"lib": {"hook": "hooks/r.sh"}, "done": {"hook": f"{PREFIX}h.sh"}, "n": {"hook": 3}}})
    assert _choose({"use": "lib"}, paths=("hook",))["hook"] == f"{PREFIX}hooks/r.sh"
    assert _choose({"use": "done"}, paths=("hook",))["hook"] == f"{PREFIX}h.sh"  # not twice
    assert _choose({"use": "n"}, paths=("hook",))["hook"] == 3  # not a string: the flat check says so
    mine = {"use": "s", "items": {"s": {"hook": "local/r.sh"}}}
    assert _choose(mine, paths=("hook",))["hook"] == "local/r.sh"  # the session's own stays its own
    like = {"use": "s", "items": {"s": {"like": "lib", "other": 1}}}
    assert _choose(like, paths=("hook",))["hook"] == f"{PREFIX}hooks/r.sh"  # inherited: still the library's


def test_library_file_stays_inside_and_private(home, tmp_path):
    root = home / "profiles"
    (root / "hooks").mkdir(parents=True)
    (root / "hooks" / "r.sh").write_text("")
    assert library_file(f"{PREFIX}hooks/r.sh") == (root / "hooks" / "r.sh").resolve()
    for bad in (f"{PREFIX}../x.sh", f"{PREFIX}/etc/passwd", "hooks/r.sh"):
        with pytest.raises(ValueError, match="resolves outside"):
            library_file(bad)
    (tmp_path / "out.sh").write_text("")
    os.symlink(tmp_path / "out.sh", root / "hooks" / "link.sh")
    with pytest.raises(ValueError, match="resolves outside"):
        library_file(f"{PREFIX}hooks/link.sh")
    (root / "hooks").chmod(0o777)
    with pytest.raises(ValueError, match="writable by other users"):
        library_file(f"{PREFIX}hooks/r.sh")


def test_use_default_is_the_librarys_even_where_the_session_shadows_it(home):
    _lib(home, {"default": "b", "items": {"b": {"x": 2}}})
    assert _choose({"use": "default", "items": {"b": {"x": 9}}})["x"] == 2
    assert _choose({"use": "b", "items": {"b": {"x": 9}}})["x"] == 9  # by name: the session's


def test_a_library_symlinked_into_a_shared_directory_is_refused(home, tmp_path):
    shared = tmp_path / "pub"
    shared.mkdir()
    real = _lib(home, {"items": {"a": {}}}).rename(shared / "t.yml")
    (home / "profiles" / "t.yml").symlink_to(real)
    assert _choose({"use": "a"}) == {"use": "a"}
    shared.chmod(0o777)  # anyone may swap the file there
    with pytest.raises(ValueError, match=f"{shared}: writable by other users"):
        _choose({"use": "a"})
