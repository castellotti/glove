"""`glove new`."""

import json
import stat

import pytest
import yaml
from helpers import command_module, make_session, session_id
from typer.testing import CliRunner

from glove.api.commands import TEMPLATES_DIR
from glove.cli import app

runner = CliRunner()


def test_new_minimal_materializes_the_layout(home, tmp_path):
    d = tmp_path / "My Research.1"
    result = runner.invoke(app, ["new", "minimal", str(d)])
    assert result.exit_code == 0, result.output
    assert (d / "glove-session.yml").is_file() and (d / "work").is_dir()
    assert stat.S_IMODE((d / ".glove").stat().st_mode) == 0o700
    sid = session_id(d)
    assert sid.startswith("my-research-1-") and len(sid.rsplit("-", 1)[1]) == 6
    assert "extensions.llm.provider" in result.output  # the <set-me>s to fill in
    doc = json.loads((home / "registry.json").read_text())
    assert doc["v"] == 2
    row = doc["sessions"][0]
    assert row["id"] == sid and row["dir"] == str(d.resolve()) and row["template"] == "minimal"
    assert row["harness"] == "pi" and row["grants"] == {"observe": None, "filter": None}
    assert row["subnet"] == "172.31.0.0/24"
    assert (home / "control").is_dir()  # Layman's overlay condition (handoff §2)


def test_new_refuses_an_existing_session_and_unknown_templates(home, tmp_path):
    d = tmp_path / "s"
    assert runner.invoke(app, ["new", "minimal", str(d)]).exit_code == 0
    again = runner.invoke(app, ["new", "minimal", str(d)])
    assert again.exit_code == 1 and "already" in again.output
    bad = runner.invoke(app, ["new", "no-such-template", str(tmp_path / "t")])
    assert bad.exit_code == 1 and "minimal" in bad.output  # lists the bundled ones


def test_new_from_a_path_and_diff(home, tmp_path):
    tpl = make_session(tmp_path / "tpl")
    d = tmp_path / "s"
    assert runner.invoke(app, ["new", str(tpl), str(d)]).exit_code == 0
    assert "unchanged" in runner.invoke(app, ["new", "--diff", "x", str(d)]).output
    (tpl / "glove-session.yml").write_text((tpl / "glove-session.yml").read_text() + "brief: new\n")
    assert "+brief: new" in runner.invoke(app, ["new", "--diff", "x", str(d)]).output


def test_new_refuses_to_overwrite_an_unsupported_registry(home, tmp_path):
    home.mkdir()
    (home / "registry.json").write_text('[{"dir": "/x", "harness": "pi", "env_id": "x"}]')
    result = runner.invoke(app, ["new", "minimal", str(tmp_path / "s")])
    assert result.exit_code == 1 and "unsupported registry version" in result.output
    assert not (tmp_path / "s").exists()
    assert json.loads((home / "registry.json").read_text())[0]["env_id"] == "x"  # untouched


# --- the new form: `glove new [DIR] -t … --use … --yes` ------------------------------------------


def test_new_dir_t_yes_takes_the_templates_choices(home, tmp_path):
    d = tmp_path / "s"
    result = runner.invoke(app, ["new", str(d), "-t", "minimal", "--yes"])
    assert result.exit_code == 0, result.output
    assert (d / "glove-session.yml").read_text() == (TEMPLATES_DIR / "minimal" / "glove-session.yml").read_text()
    assert "going away" not in result.output


def test_the_old_form_still_works_with_a_note(home, tmp_path):
    result = runner.invoke(app, ["new", "minimal", str(tmp_path / "s")])
    assert result.exit_code == 0 and "going away: `glove new" in result.output


def test_a_template_name_alone_is_not_taken_for_a_directory(home, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["new", "minimal"])
    assert result.exit_code == 1 and "did you mean `glove new -t minimal`" in result.output
    assert not (tmp_path / "minimal").exists()


def test_without_a_terminal_it_names_the_questions(home, tmp_path):
    result = runner.invoke(app, ["new", str(tmp_path / "s"), "-t", "pi-search"])
    assert result.exit_code == 1 and "no terminal to ask: network, search, playwright" in result.output
    assert not (tmp_path / "s").exists()


def test_an_ambiguous_fragment_with_yes_is_refused(home, tmp_path):
    result = runner.invoke(app, ["new", str(tmp_path / "s"), "-t", "search", "--yes"])
    assert result.exit_code == 1 and "matches pi-search, vibe-search" in result.output


def test_use_writes_the_name(home, tmp_path):
    (home / "profiles").mkdir(parents=True)
    (home / "profiles" / "llm.yml").write_text("models:\n  big: {location: host, endpoint: 'localhost:1', model: m}\n")
    d = tmp_path / "s"
    result = runner.invoke(app, ["new", str(d), "-t", "pi-rag", "--use", "big", "--yes"])
    assert result.exit_code == 0, result.output
    llm = yaml.safe_load((d / "glove-session.yml").read_text())["extensions"]["llm"]
    assert llm["use"] == "big" and llm["provider"] == "<set-me>" and "endpoint" not in llm
    assert "extensions.llm.provider" in result.output  # still to set: the entry has no provider
    assert runner.invoke(app, ["new", "--diff", str(d)]).output.count("unchanged") == 1  # the template's digest


def test_in_a_terminal_it_asks_then_confirms(home, tmp_path, monkeypatch):
    mod = command_module("new")
    asked = []

    def answer(q):
        asked.append(q.key)
        return {"template": "minimal", "network": "tor", "search": True, "confirm": True}.get(q.key, q.default)
    monkeypatch.setattr(mod, "_terminal", lambda: True)
    monkeypatch.setattr(mod, "_questionary", answer)
    d = tmp_path / "s"
    result = runner.invoke(app, ["new", str(d)])
    assert result.exit_code == 0, result.output
    assert asked == ["template", "network", "search", "playwright", "confirm"]
    assert list(yaml.safe_load((d / "glove-session.yml").read_text())["extensions"]) == ["llm", "tor", "search"]
    assert "Template: minimal" in result.output and "Network: tor" in result.output


def test_declining_writes_nothing(home, tmp_path, monkeypatch):
    mod = command_module("new")
    monkeypatch.setattr(mod, "_terminal", lambda: True)
    monkeypatch.setattr(mod, "_questionary", lambda q: False if q.key == "confirm" else q.default)
    result = runner.invoke(app, ["new", str(tmp_path / "s"), "-t", "minimal"])
    assert result.exit_code == 1 and not (tmp_path / "s").exists()


def test_the_old_form_takes_no_use(home, tmp_path):
    result = runner.invoke(app, ["new", "minimal", str(tmp_path / "s"), "--use", "x"])
    assert result.exit_code == 1 and "-t minimal --use x" in result.output and not (tmp_path / "s").exists()


def test_an_existing_session_is_refused_before_any_question(home, tmp_path, monkeypatch):
    d = tmp_path / "s"
    assert runner.invoke(app, ["new", str(d), "-t", "minimal", "--yes"]).exit_code == 0
    mod = command_module("new")
    monkeypatch.setattr(mod, "_terminal", lambda: True)
    monkeypatch.setattr(mod, "_questionary", lambda q: pytest.fail(f"asked {q.key}"))
    result = runner.invoke(app, ["new", str(d), "-t", "minimal"])
    assert result.exit_code == 1 and "already" in result.output
