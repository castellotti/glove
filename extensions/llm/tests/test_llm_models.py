"""llm `use:` / `models:` (core `profiles`): a session picking a named target
plans exactly as the equivalent flat session, and only that target's key counts."""

from __future__ import annotations

import pytest
from helpers import make_cfg, render

from glove.plan import secret_refs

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


def _plan(tmp_path, llm: dict):
    cfg = make_cfg(name="s", workdir=str(tmp_path / "work"))
    (tmp_path / "work").mkdir(parents=True, exist_ok=True)
    cfg.extensions = {"llm": llm}
    return render(cfg, tmp_path)


def _library(home, **models):
    import yaml

    (home / "profiles").mkdir(parents=True, exist_ok=True)
    (home / "profiles" / "llm.yml").write_text(yaml.safe_dump({"models": models}))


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
    # every hook (contribute, resolve, launch_env, doctor) sees the same settings
    a, b = (next(x for x in p.composition.active if x.name == "llm") for p in (plan, flat_plan))
    assert a.settings == b.settings and plan.model == flat_plan.model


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
