"""Named extension profiles: a manifest's `profiles: {select, from}`, the session's
and the library's (`$GLOVE_HOME/profiles/<ext>.yml`) entries, and `--use`."""

from __future__ import annotations

from pathlib import Path

import pytest

from glove import sessionops
from glove.config import Config, ConfigError
from glove.extensions import ExtensionError, Manifest, validate_settings
from glove.manifest import check_manifest

SETTINGS = {
    "provider": {"type": "enum", "values": ["a", "b"], "required": True},
    "endpoint": {"type": "string"},
    "api_key": {"type": "secret"},
    "capabilities": {"type": "map", "also": ["auto"], "default": "auto"},
    "harness": {"type": "map", "default": {}},
    "use": {"type": "string"},
    "models": {"type": "map", "default": {}},
}
RAW = {"api": 2, "name": "p", "settings": SETTINGS, "profiles": {"select": "use", "from": "models"}}
M = Manifest("p", Path("/p"), RAW)


def _lib(home: Path, text: str) -> Path:
    path = home / "profiles" / "p.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _eff(given: dict) -> dict:
    """The validated settings, without the (always cleared) profile keys."""
    out = validate_settings(M, given)
    assert out["use"] is None and out["models"] == {}
    return {k: v for k, v in out.items() if k not in ("use", "models")}


# --- the manifest ----------------------------------------------------------------------


def test_a_manifest_may_declare_profiles():
    check_manifest("p", RAW)


@pytest.mark.parametrize(("profiles", "settings"), [
    ({"select": "pick", "from": "models"}, SETTINGS),  # not a setting
    ({"select": "use", "from": "nope"}, SETTINGS),
    ({"select": "models", "from": "use"}, SETTINGS),  # wrong types
    ({"select": "provider", "from": "models"}, SETTINGS),  # an enum, not a string
    ({"select": "use"}, SETTINGS),  # both keys
    ({"select": "use", "from": "models", "default": "x"}, SETTINGS),
    ({"select": ["use"], "from": "models"}, SETTINGS),
    ({"select": "use", "from": "models"}, "*"),  # free-form
])
def test_profiles_must_name_a_string_and_a_map_setting(profiles, settings):
    with pytest.raises(ExtensionError, match="`profiles` is"):
        check_manifest("p", {**RAW, "settings": settings, "profiles": profiles})


def test_profiles_must_be_a_mapping():
    with pytest.raises(ExtensionError, match="`profiles` must be a dict"):
        check_manifest("p", {**RAW, "profiles": ["use", "models"]})


# --- selection and merge ---------------------------------------------------------------


def test_no_use_is_as_before(home):
    _lib(home, "models: {lib: {endpoint: x}}\n")  # a library alone is fine
    assert _eff({"provider": "a", "endpoint": "e"}) == {
        "provider": "a", "endpoint": "e", "api_key": None, "capabilities": "auto", "harness": {}}


def test_models_without_use_is_an_error(home):
    with pytest.raises(ExtensionError, match=r"p.models is set but p.use is not: pick one of \['x', 'y'\]"):
        validate_settings(M, {"provider": "a", "models": {"y": {}, "x": {}}})


def test_a_session_entry_is_overlaid(home):
    got = _eff({"provider": "a", "endpoint": "shared", "use": "x",
                "models": {"x": {"endpoint": "mine", "api_key": "keychain:k"}, "y": {"provider": "b"}}})
    assert got["provider"] == "a" and got["endpoint"] == "mine" and got["api_key"] == "keychain:k"


def test_a_library_entry_is_overlaid(home):
    _lib(home, "models:\n  lib: {provider: b, endpoint: from-lib}\n")
    got = _eff({"provider": "a", "use": "lib"})
    assert got["provider"] == "b" and got["endpoint"] == "from-lib"


def test_a_session_entry_replaces_the_librarys_whole(home):
    _lib(home, "models:\n  x: {endpoint: lib, api_key: 'keychain:lib'}\n")
    got = _eff({"provider": "a", "use": "x", "models": {"x": {"endpoint": "mine"}}})
    assert got["endpoint"] == "mine" and got["api_key"] is None  # nothing taken from the library's x


def test_mappings_merge_and_the_entry_wins_per_leaf(home):
    shared = {"defaultThinkingLevel": "xhigh", "compaction": {"keepRecentTokens": 30000, "reserveTokens": 1}}
    got = _eff({"provider": "a", "harness": shared, "use": "x",
                "models": {"x": {"harness": {"compaction": {"reserveTokens": 81920}}}}})
    assert got["harness"] == {"defaultThinkingLevel": "xhigh",
                              "compaction": {"keepRecentTokens": 30000, "reserveTokens": 81920}}
    assert shared["compaction"]["reserveTokens"] == 1  # the session's own value is not modified


@pytest.mark.parametrize(("shared", "entry", "want"), [
    ("auto", {"vision": True}, {"vision": True}),
    ({"vision": True}, "auto", "auto"),
    ({"vision": True, "context_window": 8}, {"context_window": 16}, {"vision": True, "context_window": 16}),
])
def test_capabilities_auto_or_a_map_either_way(home, shared, entry, want):
    assert _eff({"provider": "a", "capabilities": shared, "use": "x",
                 "models": {"x": {"capabilities": entry}}})["capabilities"] == want


def test_a_null_in_the_entry_removes_the_key(home):
    got = _eff({"provider": "a", "api_key": "keychain:shared", "harness": {"a": 1, "b": 2}, "use": "x",
                "models": {"x": {"api_key": None, "harness": {"b": None}}}})
    assert got["api_key"] is None and got["harness"] == {"a": 1}
    got = _eff({"provider": "a", "use": "x", "models": {"x": {"harness": {"c": {"d": None, "e": 1}}}}})
    assert got["harness"] == {"c": {"e": 1}}  # nothing to merge with: the null still never reaches the harness


def test_the_effective_settings_are_validated_as_usual(home):
    with pytest.raises(ExtensionError, match="setting 'provider' is required"):
        validate_settings(M, {"use": "x", "models": {"x": {"endpoint": "e"}}})
    assert _eff({"use": "x", "models": {"x": {"provider": "b"}}})["provider"] == "b"  # from the entry only


def test_an_unknown_name_lists_both_sources(home):
    path = _lib(home, "models: {c: {}}\n")
    with pytest.raises(ExtensionError) as e:
        validate_settings(M, {"provider": "a", "use": "q", "models": {"b": {}, "a": {}}})
    assert str(e.value) == f"p.use: 'q' is not in models (session: ['a', 'b']; {path}: ['c'])"


@pytest.mark.parametrize(("entry", "said"), [
    ({"endpont": "x"}, r"p.models.y: unknown setting\(s\) \['endpont'\]"),
    ({"use": "x"}, r"\['use'\] \(known: \['api_key', 'capabilities', 'endpoint', 'harness', 'provider'\]\)"),
    ({"models": {}}, r"p.models.y: unknown setting\(s\) \['models'\]"),
    ({"provider": "c"}, r"p.models.y.provider must be one of"),
    ({"capabilities": 3}, r"p.models.y.capabilities must be a mapping"),
    ({"api_key": "sk-123"}, r"p.models.y.api_key is a secret"),
    ("nope", r"p.models.y must be a mapping of settings"),
])
def test_an_unselected_session_entry_is_checked(home, entry, said):
    with pytest.raises(ExtensionError, match=said):
        validate_settings(M, {"provider": "a", "use": "x", "models": {"x": {}, "y": entry}})


def test_an_unselected_library_entry_is_checked(home):
    path = _lib(home, "models:\n  ok: {}\n  bad: {api_key: sk-123}\n")
    with pytest.raises(ExtensionError, match=f"{path}: models.bad.api_key is a secret: use a reference"):
        validate_settings(M, {"provider": "a", "use": "ok"})  # though `ok` is the one chosen


def test_with_no_use_the_library_is_not_read(home):
    _lib(home, "models:\n  bad: {endpont: x}\n- not even yaml: [\n")  # breaks only sessions using it
    assert _eff({"provider": "a"})["provider"] == "a"


def test_a_library_others_can_write_is_refused(home):
    path = _lib(home, "models:\n  ok: {}\n")
    path.chmod(0o666)
    with pytest.raises(ExtensionError, match="writable by other users"):
        validate_settings(M, {"provider": "a", "use": "ok"})


def test_a_numeric_model_name_can_be_chosen(home):
    assert _eff({"provider": "a", "use": "2024", "models": {2024: {"endpoint": "e"}}})["endpoint"] == "e"


def test_models_must_be_a_mapping_even_when_empty(home):
    with pytest.raises(ExtensionError, match="models"):
        validate_settings(M, {"provider": "a", "models": []})


@pytest.mark.parametrize("text", ["models: [a]\n", "- a\n", "models: {}\nother: 1\n", "models: {a: [\n"])
def test_a_malformed_library_is_an_error(home, text):
    path = _lib(home, text)
    with pytest.raises(ExtensionError, match=str(path)):
        validate_settings(M, {"provider": "a", "use": "a"})


def test_no_library_file_or_an_empty_one_is_fine(home):
    assert _eff({"provider": "a"})["provider"] == "a"
    _lib(home, "")
    assert _eff({"provider": "a"})["provider"] == "a"


def test_use_and_models_must_have_their_types(home):
    with pytest.raises(ExtensionError, match=r"p\.models must be a mapping"):
        validate_settings(M, {"provider": "a", "use": "x", "models": ["x"]})
    with pytest.raises(ExtensionError, match=r"p\.use must be a string"):
        validate_settings(M, {"provider": "a", "use": 3, "models": {"3": {}}})


# --- --use -----------------------------------------------------------------------------


@pytest.fixture
def two(monkeypatch):
    """Two extensions with profiles (p, q) and one without (r)."""
    found = {"p": M, "q": Manifest("q", Path("/q"), {**RAW, "name": "q"}),
             "r": Manifest("r", Path("/r"), {"api": 2, "name": "r", "settings": {}})}
    monkeypatch.setattr(sessionops, "discover", lambda: found)


def _cfg(**exts) -> Config:
    return Config(harness="pi", extensions=exts)


def test_use_overrides_or_adds_the_selection(two):
    cfg = _cfg(p={"provider": "a", "use": "x"}, r={})
    assert sessionops.apply_use(cfg, "y") == "p" and cfg.extensions["p"] == {"provider": "a", "use": "y"}
    cfg = _cfg(p=None, r={})
    assert sessionops.apply_use(cfg, "y") == "p" and cfg.extensions["p"] == {"use": "y"}
    cfg = _cfg(p={"use": "x"})
    assert sessionops.apply_use(cfg, None) is None and cfg.extensions["p"] == {"use": "x"}


def test_use_names_the_extension_when_several_have_profiles(two):
    cfg = _cfg(p={}, q={})
    with pytest.raises(ConfigError, match=r"--use y: give EXT=NAME, EXT one of \['p', 'q'\]"):
        sessionops.apply_use(cfg, "y")
    assert sessionops.apply_use(cfg, "q=y") == "q" and cfg.extensions == {"p": {}, "q": {"use": "y"}}


@pytest.mark.parametrize(("exts", "use", "said"), [
    ({"r": {}}, "y", "no extension of this session has profiles"),
    ({"p": {}, "r": {}}, "r=y", r"give EXT=NAME, EXT one of \['p'\]"),
    ({"p": {}}, "q=y", r"give EXT=NAME, EXT one of \['p'\]"),  # q is not in the session
    ({"p": {}}, "p=", "give EXT=NAME"),
])
def test_use_refusals(two, exts, use, said):
    with pytest.raises(ConfigError, match=said):
        sessionops.apply_use(_cfg(**exts), use)


def test_selection_lines_note_a_different_last_launch(monkeypatch):
    from types import SimpleNamespace

    def lines(launched):
        monkeypatch.setattr(sessionops, "selections", lambda *a: {"llm": {"name": "a", "source": "session"}})
        monkeypatch.setattr(sessionops.sdm, "read_effective", lambda path: (None, {"use": launched}))
        return sessionops.selection_lines(SimpleNamespace(effective=None), None, None, None)

    assert lines({}) == lines(None) == ["llm: use a (session)"]
    assert lines({"llm": {"name": "a", "source": "--use"}}) == ["llm: use a (session)"]
    assert lines({"llm": {"name": "b", "source": "--use"}})[1] == (
        "the last launch used llm: b (--use); pass --use llm=b for that one")
    assert lines("garbage") == lines({"llm": "garbage"}) == ["llm: use a (session)"]
