"""llm `use:` / `models:` (its `settings` hook): a session picking a named target
plans exactly as the equivalent flat session, and only that target's key counts."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from helpers import make_cfg, render

from glove.extensions import ExtensionError, discover, validate_settings
from glove.plan import secret_refs
from glove.sessionops import placeholders_to_set

FLAT = {"provider": "openai-compatible", "location": "lan", "endpoint": "lan.test:8080", "model": "big",
        "capabilities": {"vision": True, "context_window": 220000, "max_tokens": 32768},
        "api_key": "keychain:test-lan",
        "harness": {"defaultThinkingLevel": "xhigh", "compaction": {"reserveTokens": 40000, "keepRecentTokens": 30000}}}
SHARED = {"provider": "openai-compatible",
          "harness": {"defaultThinkingLevel": "xhigh", "compaction": {"keepRecentTokens": 30000}}}
LAN = {"location": "lan", "endpoint": "lan.test:8080", "model": "big",
       "capabilities": {"vision": True, "context_window": 220000, "max_tokens": 32768},
       "api_key": "keychain:test-lan", "harness": {"compaction": {"reserveTokens": 40000}}}
LOCAL = {"location": "host", "endpoint": "127.0.0.1:9931", "model": "small", "api_key": None}
BASE = {"provider": "openai-compatible", "location": "lan", "endpoint": "e:1"}


def _plan(tmp_path, llm: dict):
    cfg = make_cfg(name="s", workdir=str(tmp_path / "work"))
    (tmp_path / "work").mkdir(parents=True, exist_ok=True)
    cfg.extensions = {"llm": llm}
    return render(cfg, tmp_path)


def _library(home, text: str | None = None, **models) -> Path:
    path = home / "profiles" / "llm.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"models": models}) if text is None else text)
    return path


def _eff(given: dict, harness: str = "pi") -> dict:
    return validate_settings(discover()["llm"], given, harness)


# --- planning ----------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["session", "library"])
def test_a_selected_target_renders_as_the_flat_session(home, tmp_path, where):
    flat_plan, flat = _plan(tmp_path / "flat", FLAT)
    if where == "library":
        _library(home, lan=LAN, local=LOCAL)
        llm = {**SHARED, "use": "lan"}
    else:
        llm = {**SHARED, "use": "lan", "models": {"lan": LAN, "local": LOCAL}}
    plan, text = _plan(tmp_path / "flat", llm)  # the same paths: the render must be byte-identical
    assert text == flat
    # every hook (contribute, resolve, launch_env, doctor) sees the same settings, plus the name
    a, b = (next(x for x in p.composition.active if x.name == "llm") for p in (plan, flat_plan))
    assert a.settings == {**b.settings, "use": "lan"} and plan.model == flat_plan.model


def test_only_the_selected_targets_key_is_a_secret(home, tmp_path):
    _library(home, a={"api_key": "keychain:key-a"}, b={"api_key": "keychain:key-b"})
    plan, _ = _plan(tmp_path, {**FLAT, "api_key": None, "use": "b"})
    refs = [ref for _, ref in secret_refs(plan)]
    assert "keychain:key-b" in refs and "keychain:key-a" not in refs


@pytest.mark.parametrize(("use", "keyed"), [("lan", True), ("local", False)])
def test_the_api_key_gates_follow_the_selected_target(home, tmp_path, use, keyed):
    plan, text = _plan(tmp_path, {**SHARED, "use": use, "models": {"lan": LAN, "local": LOCAL}})
    comp = plan.composition
    assert ("llmauth" in comp.networks) is keyed
    assert any(item["name"] == "llm-auth-up" for _, item in comp.verify) is keyed
    assert ("glove-s-llm-auth" in text) is keyed
    assert [ref for _, ref in secret_refs(plan)] == (["keychain:test-lan"] if keyed else [])


# --- selection and merge -------------------------------------------------------------------


def test_no_use_is_as_before_and_reads_no_library(home):
    _library(home, "models:\n  bad: {endpont: x}\n- not even yaml: [\n")  # breaks only sessions using it
    assert _eff(BASE) == _eff({**BASE, "models": None})
    assert _eff(BASE)["use"] is None


def test_models_without_use_is_an_error(home):
    with pytest.raises(ExtensionError, match=r"llm.models is set but llm.use is not: pick one of \['x', 'y'\]"):
        _eff({**BASE, "models": {"y": {}, "x": {}}})


def test_a_session_entry_replaces_the_librarys_whole(home):
    _library(home, x={"endpoint": "lib:1", "api_key": "keychain:lib"})
    got = _eff({**BASE, "use": "x", "models": {"x": {"endpoint": "mine:1"}}})
    assert got["endpoint"] == "mine:1" and got["api_key"] is None and got["use"] == "x"


def test_mappings_merge_and_a_null_removes(home):
    got = _eff({**BASE, "api_key": "keychain:shared", "harness": {"a": 1, "c": {"k": 30000, "r": 1}}, "use": "x",
                "models": {"x": {"api_key": None, "harness": {"a": None, "c": {"r": 81920}, "d": {"e": None}}}}})
    assert got["api_key"] is None and got["harness"] == {"c": {"k": 30000, "r": 81920}, "d": {}}


@pytest.mark.parametrize(("harness", "want"), [
    ("pi", {"a": 1, "c": {"k": 1, "r": 2}}),
    ("vibe", {"a": 1, "c": {"k": 1}, "v": True}),
    ("claude-code", {"a": 1, "c": {"k": 1}}),
])
def test_an_entry_sets_each_harness_its_own_settings(home, harness, want):
    _library(home, x={"harness": {"c": {"k": 1}}, "harnesses": {"pi": {"c": {"r": 2}}, "vibe": {"v": True}}})
    got = _eff({**BASE, "harness": {"a": 1}, "use": "x"}, harness)
    assert got["harness"] == want and "harnesses" not in got


@pytest.mark.parametrize("bad", ["x", {"pi": "x"}])
def test_harnesses_maps_a_harness_to_settings(home, bad):
    with pytest.raises(ExtensionError, match=r"llm.models.x.harnesses must map a harness name"):
        _eff({**BASE, "use": "x", "models": {"x": {"harnesses": bad}}})


@pytest.mark.parametrize(("shared", "entry", "want"), [
    ("auto", {"vision": True}, {"vision": True}),
    ({"vision": True}, "auto", "auto"),
])
def test_capabilities_auto_or_a_map_either_way(home, shared, entry, want):
    assert _eff({**BASE, "capabilities": shared, "use": "x",
                 "models": {"x": {"capabilities": entry}}})["capabilities"] == want


def test_the_chosen_entry_is_validated_as_a_flat_block(home):
    with pytest.raises(ExtensionError, match="setting 'provider' is required"):
        _eff({"use": "x", "models": {"x": {"endpoint": "e:1"}}})
    with pytest.raises(ExtensionError, match="provider"):
        _eff({**BASE, "use": "x", "models": {"x": {"provider": "nope"}}})


def test_an_unknown_name_lists_both_sources(home):
    path = _library(home, c={})
    with pytest.raises(ExtensionError, match=rf"'q' is not in models \(session: \['a', 'b'\]; {path}: \['c'\]\)"):
        _eff({**BASE, "use": "q", "models": {"b": {}, "a": {}}})


@pytest.mark.parametrize(("entry", "said"), [
    ({"endpont": "x"}, r"llm.models.y: unknown setting\(s\) \['endpont'\]"),
    ({"use": "x"}, r"unknown setting\(s\) \['use'\]"),
    ({"models": {}}, r"unknown setting\(s\) \['models'\]"),
    ({"api_key": "sk-123"}, r"llm.models.y.api_key is a secret"),
    ("nope", r"llm.models.y must be a mapping of settings"),
])
def test_an_unselected_session_entry_is_checked(home, entry, said):
    with pytest.raises(ExtensionError, match=said):
        _eff({**BASE, "use": "x", "models": {"x": {}, "y": entry}})


def test_an_unselected_library_entry_is_checked(home):
    path = _library(home, ok={}, bad={"api_key": "sk-123"})
    with pytest.raises(ExtensionError, match=f"{path}: models.bad.api_key is a secret"):
        _eff({**BASE, "use": "ok"})


def test_a_library_others_can_write_is_refused(home):
    _library(home, ok={}).chmod(0o666)
    with pytest.raises(ExtensionError, match="writable by other users"):
        _eff({**BASE, "use": "ok"})


@pytest.mark.parametrize("text", ["models: [a]\n", "- a\n", "models: {}\nother: 1\n", "models: {a: [\n"])
def test_a_malformed_library_is_an_error(home, text):
    path = _library(home, text)
    with pytest.raises(ExtensionError, match=str(path)):
        _eff({**BASE, "use": "a"})


def test_a_numeric_model_name_can_be_chosen(home):
    got = _eff({**BASE, "use": 2024, "models": {2024: {"endpoint": "n:1"}}})
    assert got["endpoint"] == "n:1" and got["use"] == "2024"


@pytest.mark.parametrize(("llm", "said"), [
    ({"use": "x", "models": ["x"]}, r"llm\.models must be a mapping"),
    ({"use": True, "models": {"x": {}}}, r"llm\.use must be a name"),
])
def test_use_and_models_must_have_their_types(home, llm, said):
    with pytest.raises(ExtensionError, match=said):
        _eff({**BASE, **llm})


# --- what else sees the chosen target ------------------------------------------------------


def _raw(llm: dict) -> dict:
    return {"harness": "pi", "extensions": {"llm": llm}}


def test_a_placeholder_counts_only_where_the_chosen_target_uses_it(home):
    """Not in a key the entry overrides, nor in an entry not chosen; yes in the library's chosen entry."""
    llm = {**BASE, "endpoint": "<set-me>", "use": "lan",
           "models": {"lan": {"endpoint": "h:8080"}, "other": {"model": "<set-me>"}}}
    assert placeholders_to_set(_raw(llm)) == []
    _library(home, shared={"endpoint": "<set-me>"})
    assert placeholders_to_set(_raw({**BASE, "use": "shared"})) == ["extensions.llm.endpoint"]
    assert placeholders_to_set(_raw({**BASE, "endpoint": "<set-me>"})) == ["extensions.llm.endpoint"]  # flat
    # a bad choice still scans the file as written (planning names the error)
    assert placeholders_to_set(_raw({**BASE, "model": "<set-me>", "use": "zz"})) == ["extensions.llm.model"]


def test_the_doctor_names_the_target(home, tmp_path):
    from glove.extensions import call_hook

    plan, _ = _plan(tmp_path, {**SHARED, "use": "local", "models": {"local": LOCAL}})
    a = next(x for x in plan.composition.active if x.name == "llm")
    assert "(use local)" in call_hook(plan.composition, a, "doctor", None)[0][2]


# --- `like:` (a variant names its base) and `reasoning_levels` -------------------------------------


def test_a_variant_is_laid_over_the_entry_it_is_like(home):
    _library(home, lan={**LAN, "harnesses": {"pi": {"compaction": {"keepRecentTokens": 32000}}}})
    eff = _eff({**SHARED, "use": "lan-128k", "models": {"lan-128k": {
        "like": "lan", "capabilities": {"context_window": 131072},
        "harnesses": {"pi": {"compaction": {"reserveTokens": 40960}}}}}})
    assert eff["endpoint"] == "lan.test:8080" and eff["api_key"] == "keychain:test-lan"
    assert eff["capabilities"] == {"vision": True, "context_window": 131072, "max_tokens": 32768}
    assert eff["harness"]["compaction"] == {"reserveTokens": 40960, "keepRecentTokens": 32000}
    assert "like" not in eff and eff["use"] == "lan-128k"


@pytest.mark.parametrize("like", ["nope", "v", "w"])
def test_like_names_another_entry_without_its_own_like(home, like):
    _library(home, lan=LAN)
    models = {"v": {"like": like}, "w": {"like": "lan"}}
    with pytest.raises(ExtensionError, match="must name another entry"):
        _eff({**SHARED, "use": "v", "models": models})


@pytest.mark.parametrize("levels", [[], "xhigh", ["xhigh", "hot"], [{"xhigh": 1}]])
def test_reasoning_levels_lists_known_efforts(home, tmp_path, levels):
    with pytest.raises(ExtensionError, match="reasoning_levels must list"):
        _plan(tmp_path, {**FLAT, "capabilities": {"reasoning": True, "reasoning_levels": levels}})


def test_a_bad_like_in_the_library_names_the_library(home):
    path = _library(home, lan=LAN, v={"like": "v"})
    with pytest.raises(ExtensionError, match=f"{path}: models.v.like"):
        _eff({**SHARED, "use": "v"})


def test_use_default_is_the_librarys_default(home):
    _library(home, "default: lan\nmodels:\n  lan: {endpoint: 'lan.test:8080'}\n  other: {endpoint: 'o:1'}\n")
    got = _eff({**BASE, "use": "default"})
    assert got["use"] == "lan" and got["endpoint"] == "lan.test:8080"
