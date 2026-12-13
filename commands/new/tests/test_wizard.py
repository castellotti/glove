"""`glove new`'s questions and the edits their answers make (commands/new/wizard.py, templates.py)."""

import difflib

import pytest
import yaml

from glove.api.commands import TEMPLATES_DIR
from glove.cli import COMMANDS_DIR
from glove.extensions import load_module

w = load_module(COMMANDS_DIR / "new" / "wizard.py", "new", ns="glove_cmd")
t = load_module(COMMANDS_DIR / "new" / "templates.py", "new", ns="glove_cmd")

LIB = {"big": {"provider": "openai-compatible", "location": "lan", "endpoint": "lan.test:8080", "model": "big-1",
               "capabilities": {"vision": True, "context_window": 262144}, "api_key": "keychain:test"},
       "small": {"location": "host", "endpoint": "localhost:9931", "model": "small-1"}}

SEARCH = """\
glove: 3
harness: pi
extensions:
  llm:                         # the model
    use: big                   # the first
    provider: openai-compatible
    harness: {defaultThinkingLevel: xhigh}
  # Egress: one of them
  vpn:
    provider: custom
    # a comment inside vpn
    register_hook: local/x.sh
  # tor: {}                    # an alternative, kept
  search: {}                   # SearXNG
  webfetch:
    downloads: work
  ocr: {}
  playwright:                  # the browser
    downloads: work
    tools: [browser_navigate,
            browser_click]
  observe: {}
limits: { pids: 512, memory: 4g }
"""

FLAT = """\
glove: 3
harness: pi
extensions:
  llm:
    provider: <set-me>         # which
    location: <set-me>
    endpoint: <set-me>
    model: auto
    # api_key: keychain:<set-me>
    harness: {defaultThinkingLevel: medium}
"""


def library(home, lib=LIB):
    (home / "profiles").mkdir(parents=True)
    (home / "profiles" / "llm.yml").write_text(yaml.safe_dump({"models": lib}))


def asker(**answers):
    asked = []

    def ask(q):
        asked.append(q.key)
        return answers.get(q.key, q.default)
    return ask, asked


def run(text, **answers):
    ask, asked = asker(**answers)
    out, _ = w.run(text, ask)
    yaml.safe_load(out)  # always a valid file
    return out, asked


def _diff(before, after, sign):
    return [ln[2:] for ln in difflib.ndiff(before.splitlines(), after.splitlines()) if ln.startswith(sign)]


def removed(before, after):
    return _diff(before, after, "- ")


def added(before, after):
    return _diff(before, after, "+ ")


# --- defaults change nothing ------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(d.name for d in TEMPLATES_DIR.iterdir() if (d / "glove-session.yml").is_file()))
def test_every_default_leaves_a_bundled_template_byte_for_byte(home, name):
    text = (TEMPLATES_DIR / name / "glove-session.yml").read_text()
    out, asked = run(text)
    assert out == text and ("network" in asked) == (name != "corporate")  # corporate's gate is not a choice


def test_the_defaults_are_the_templates_choices(home):
    library(home)
    out, asked = run(SEARCH)
    assert out == SEARCH and asked == ["model", "network", "search", "playwright", "vnc"]


# --- the model ----------------------------------------------------------------------------------


def test_a_flat_template_defaults_to_itself_and_a_target_replaces_its_placeholders(home):
    library(home)
    q = w.model_question(yaml.safe_load(FLAT)["extensions"]["llm"], LIB)
    assert [v for _, v in q.choices] == ["big", "small", w.KEEP] and q.default == w.KEEP
    assert run(FLAT)[0] == FLAT
    out, _ = run(FLAT, model="big")
    assert removed(FLAT, out) == ["    provider: <set-me>         # which", "    location: <set-me>",
                                  "    endpoint: <set-me>", "    model: auto"]
    assert added(FLAT, out) == ["    use: big   # a name from `models:` or ~/.glove/profiles/llm.yml"]
    assert "    # api_key: keychain:<set-me>" in out and "harness: {defaultThinkingLevel: medium}" in out


def test_an_entry_without_a_provider_keeps_the_templates_placeholder(home):
    library(home)
    out, _ = run(FLAT, model="small")
    assert "    provider: <set-me>         # which" in out and "endpoint: <set-me>" not in out


def test_switching_use_replaces_its_line_and_comment(home):
    library(home)
    out, _ = run(SEARCH, model="small")
    assert removed(SEARCH, out) == ["    use: big                   # the first"]
    assert added(SEARCH, out) == ["    use: small"]


def test_an_entry_with_another_provider_is_not_offered(home):
    llm = {"provider": "anthropic", "use": "a", "models": {"a": {"api_key": "keychain:a"}, "b": {}}}
    q = w.model_question(llm, LIB)
    assert [v for _, v in q.choices] == ["a", "b", "small"] and q.default == "a"


def test_use_must_be_offered(home):
    library(home)
    with pytest.raises(w.WizardError, match=r"model: 'nope' is not one of big, small"):
        w.run(SEARCH, asker()[0], use="nope")
    out, _ = w.run(SEARCH, asker()[0], use="small")
    assert "    use: small" in out


def test_no_targets_and_use_is_an_error(home):
    with pytest.raises(w.WizardError, match="no named targets"):
        w.run(FLAT, asker()[0], use="x")


def test_an_llm_block_the_entry_empties_keeps_its_key(home):
    library(home)
    text = "glove: 3\nharness: pi\nextensions:\n  llm:\n    provider: openai-compatible\n    endpoint: e:1\n  ocr: {}\n"
    out, _ = run(text, model="big")
    assert out.endswith("  llm:\n    use: big   # a name from `models:` or ~/.glove/profiles/llm.yml\n  ocr: {}\n")


# --- the network --------------------------------------------------------------------------------


def test_the_network_choices_offer_vpn_only_as_configured(home):
    q = w.network_question(yaml.safe_load(SEARCH)["extensions"], w.discover())
    assert [v for _, v in q.choices] == ["none", "vpn", "tor", "direct"] and q.default == "vpn"
    q = w.network_question({"direct": {}}, w.discover())
    assert [v for _, v in q.choices] == ["none", "tor", "direct"] and q.default == "direct"
    assert w.network_question({"corporate": {}}, w.discover()) is None  # its gate is the point


def test_swapping_the_egress_keeps_the_comments_around_it(home):
    out, _ = run(SEARCH, network="tor")
    assert removed(SEARCH, out) == ["  vpn:", "    provider: custom", "    # a comment inside vpn",
                                    "    register_hook: local/x.sh"]
    assert added(SEARCH, out) == ["  tor: {}"]
    assert out.index("# Egress: one of them") < out.index("  tor: {}") < out.index("  # tor: {}")


def test_no_network_drops_everything_that_needs_one(home):
    out, asked = run(SEARCH, network="none")
    exts = yaml.safe_load(out)["extensions"]
    assert list(exts) == ["llm", "ocr", "observe"] and asked == ["network"]
    assert "  # tor: {}                    # an alternative, kept" in out


def test_a_browser_on_the_host_needs_no_egress(home):
    m = w.discover()["playwright"]
    assert w.needs_egress(m, {}) and w.needs_egress(m, {"mode": "novnc"}) and not w.needs_egress(m, {"mode": "host"})


def test_an_egress_where_there_was_none_goes_after_llm(home):
    text = "glove: 3\nharness: pi\nextensions:\n  llm: {provider: x}\n  ocr: {}\n"
    out, asked = run(text, network="direct", search=True, playwright=True, vnc=True)
    assert list(yaml.safe_load(out)["extensions"]) == ["llm", "direct", "search", "playwright", "ocr"]
    assert "  playwright: {mode: novnc}\n" in out and asked == ["network", "search", "playwright", "vnc"]


# --- search, the browser, VNC ----------------------------------------------------------------------


def test_features_come_and_go(home):
    out, _ = run(SEARCH, search=False, playwright=False)
    assert removed(SEARCH, out) == ["  search: {}                   # SearXNG",
                                    "  playwright:                  # the browser", "    downloads: work",
                                    "    tools: [browser_navigate,", "            browser_click]"]


@pytest.mark.parametrize(("block", "want"), [
    ("  playwright:                  # the browser\n    downloads: work\n",
     "  playwright:                  # the browser\n    mode: novnc\n    downloads: work\n"),
    ("  playwright: {}               # the browser\n", "  playwright: {mode: novnc}    # the browser\n"),
    ("  playwright: {downloads: work}\n", "  playwright: {mode: novnc, downloads: work}\n"),
    ("  playwright:\n", "  playwright: {mode: novnc}\n"),
])
def test_vnc_on(home, block, want):
    text = f"glove: 3\nharness: pi\nextensions:\n  direct: {{}}\n{block}"
    out, _ = run(text, vnc=True, search=False)
    assert out == text.replace(block, want)


def test_vnc_off_drops_the_mode(home):
    text = "glove: 3\nharness: pi\nextensions:\n  direct: {}\n  playwright:\n    mode: novnc  # watch\n    x: 1\n"
    out, _ = run(text, vnc=False)
    assert out == text.replace("    mode: novnc  # watch\n", "")


# --- template sources ---------------------------------------------------------------------------


def test_private_templates_shadow_bundled_ones(home, tmp_path):
    root = tmp_path / "mine"
    for d in ("glove-template-pi-search", "glove-template-zeta", "not-a-template"):
        (root / d).mkdir(parents=True)
    (root / "glove-template-pi-search" / "glove-session.yml").write_text("glove: 3\n")
    (root / "glove-template-zeta" / "glove-session.yml").write_text("glove: 3\n")
    home.mkdir()
    (home / "config.yml").write_text(f"template_paths: [{root}]\n")
    found = t.all_templates()
    assert list(found)[:2] == ["pi-search", "zeta"] and "not-a-template" not in found
    assert found["pi-search"].private and found["pi-search"].spec == str(root / "glove-template-pi-search")
    assert not found["minimal"].private and found["minimal"].spec == "minimal"
    assert t.default(found).name == "pi-search"
    assert [x.name for x in t.matching(found, "search")] == ["pi-search", "vibe-search"]
    assert [x.name for x in t.matching(found, "pi-search")] == ["pi-search"]
    assert t.matching(found, "zzz") == []


def test_the_default_without_private_templates_is_pi_search(home):
    assert t.default(t.all_templates()).name == "pi-search"


# --- review findings: flow style, odd templates, the library --------------------------------------


@pytest.mark.parametrize(("block", "answers", "want"), [
    ("  playwright: {downloads: work, mode: novnc}   # b\n", {"vnc": False},
     "  playwright: {downloads: work}                # b\n"),  # the comment keeps its column
    ("  playwright: {mode: headless}\n", {"vnc": True}, "  playwright: {mode: novnc}\n"),
])
def test_a_flow_mapping_is_edited_inside_its_braces(home, block, answers, want):
    text = f"glove: 3\nharness: pi\nextensions:\n  direct: {{}}\n{block}"
    out, _ = run(text, search=False, **answers)
    assert out == text.replace(block, want)


def test_a_flow_llm_block_takes_use(home):
    library(home)
    text = 'glove: 3\nharness: pi\nextensions:\n  llm: {provider: llama.cpp, location: host, endpoint: "h:1"}\n'
    out, _ = w.run(text, asker()[0], use="small")
    assert out.endswith("  llm: {use: small, provider: llama.cpp}\n")


def test_a_flow_mapping_over_several_lines_is_refused(home):
    library(home)
    text = "glove: 3\nharness: pi\nextensions:\n  llm: {provider: x,\n         endpoint: e}\n"
    with pytest.raises(w.WizardError, match="over several lines"):
        w.run(text, asker()[0], use="small")


def test_a_use_not_offered_here_keeps_the_template(home):
    llm = {"use": "gone", "models": {"a": {}}}
    q = w.model_question(llm, {})
    assert [v for _, v in q.choices] == ["a", w.KEEP] and q.default == w.KEEP


def test_an_empty_session_entry_can_be_chosen(home):
    text = "glove: 3\nharness: pi\nextensions:\n  llm:\n    use: b\n    models:\n      a: {}\n      b: {}\n"
    assert "    use: a\n" in w.run(text, asker()[0], use="a")[0]


def test_a_cloud_entry_leaves_no_placeholder_but_provider(home):
    library(home, {"cloud": {"location": "internet", "model": "m", "api_key": "keychain:x"}})
    out, _ = w.run(FLAT, asker()[0], use="cloud")
    llm = yaml.safe_load(out)["extensions"]["llm"]
    assert llm == {"use": "cloud", "provider": "<set-me>", "harness": {"defaultThinkingLevel": "medium"}}


def test_a_library_others_can_write_is_not_offered(home):
    library(home)
    (home / "profiles" / "llm.yml").chmod(0o666)
    assert w.library() == {}


def test_bad_template_paths(home, tmp_path):
    home.mkdir()
    (home / "config.yml").write_text("template_paths: [123]\n")
    with pytest.raises(ValueError, match="must be a list of paths"):
        t.all_templates()
    (home / "config.yml").write_text(f"template_paths: [{tmp_path / 'missing'}]\n")
    assert "minimal" in t.all_templates()
