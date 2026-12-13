"""`glove new` — materialize a session directory from a template, asking what to change."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import typer
from rich.syntax import Syntax

from glove.api.commands import (
    RegistryError,
    SessionError,
    console,
    ensure_home,
    err,
    fail,
    find_session,
    load_registry,
    load_session_file,
    materialize_session,
    placeholders_to_set,
    sync_registry,
    template_drift,
)

from . import templates, wizard

RANK = 1  # its place in `glove --help` (commands/README.md)


def _questionary(q: wizard.Question) -> Any:
    import questionary  # only when asking: every other `glove` run skips loading prompt_toolkit

    if not q.choices:
        got = questionary.text(q.prompt, default=str(q.default), validate=q.check or (lambda _: True)).ask()
    elif all(isinstance(v, bool) for _, v in q.choices):
        got = questionary.confirm(q.prompt, default=q.default).ask()
    else:
        choices = [questionary.Choice(t, value=v) for t, v in q.choices]
        got = questionary.select(q.prompt, choices=choices,
                                 default=next(c for c in choices if c.value == q.default)).ask()
    if got is None:  # Ctrl-C
        raise typer.Abort()
    return got


def _terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _diff(directory: Path) -> None:
    try:
        sd = find_session(directory)
    except SessionError as e:
        raise fail(str(e)) from e
    drift = template_drift(sd)
    if drift is None:
        console.print("[green]✓[/green] the template is unchanged since `glove new`")
        return
    console.print(f"[bold]template {drift[0]} changed since `glove new`[/bold] (your file ← template now)\n")
    console.print(Syntax(drift[1], "diff", theme="ansi_dark"))


def _pick(found: dict[str, templates.Template], given: str | None, ask: wizard.Ask, yes: bool) -> tuple[str, str]:
    """(the spec `materialize` takes, the name shown) for `-t` (a name, a part of one, a path or a git URL)."""
    hits = list(found.values())
    if given:
        if templates.is_location(given):
            return given, given
        if len(fit := templates.matching(found, given)) == 1:
            return fit[0].spec, fit[0].name
        if fit and yes:
            raise fail(f"-t {given} matches {', '.join(t.name for t in fit)}: name one")
        if fit:
            hits = fit
        elif yes:
            raise fail(f"no template matches {given!r}; templates: {', '.join(found) or '(none)'}")
        else:
            err.print(f"[yellow]no template matches {given!r}[/yellow]; pick one")
    if not hits:
        raise fail("no templates (bundled templates/ is missing, and `template_paths` names none)")
    first = templates.default(found)
    q = wizard.Question("template", "Template", tuple(
        (f"{t.name}  ({'private' if t.private else 'bundled'})", t.name) for t in hits),
        first.name if first in hits else hits[0].name)
    t = found[ask(q)]
    return t.spec, t.name


def command(
    directory: str | None = typer.Argument(None, metavar="[DIR]", help="the session directory (default: .)"),
    legacy_dir: Path | None = typer.Argument(None, hidden=True),  # `glove new TEMPLATE DIR`, the old form
    template: str | None = typer.Option(None, "-t", "--template",
                                        help="a template: its name or a unique part of it, a path, or a git URL"),
    use: str | None = typer.Option(None, "--use", help="the model: a name from the template's `models:` or "
                                                       "~/.glove/profiles/llm.yml"),
    yes: bool = typer.Option(False, "--yes", "-y", help="no questions: take every default (the template's choices)"),
    diff: bool = typer.Option(False, "--diff", help="show how the template changed since `glove new`"),
) -> None:
    """Materialize a session: glove-session.yml, work/ and .glove/ (0700). It asks for the
    template, the model, the network, search and the browser; each default is the template's."""
    legacy = legacy_dir is not None
    if legacy:  # the old `glove new TEMPLATE DIR`: the template as it is, no questions
        if template is not None or use is not None:
            raise fail(f"`glove new TEMPLATE DIR` copies the template as it is: `glove new {legacy_dir} -t "
                       f"{template or directory}{' --use ' + use if use else ''}` asks")
        template, target = directory, legacy_dir
    else:
        target = Path(directory or ".")
    if diff:
        _diff(target)
        return
    try:
        found = templates.all_templates()
    except ValueError as e:  # config.yml
        raise fail(str(e)) from e
    if not legacy and template is None and directory in found and not target.is_dir():
        raise fail(f"{directory} is a template, not a directory: did you mean `glove new -t {directory}`?")

    terminal = _terminal()
    quiet = yes or legacy
    missing: list[str] = []

    def ask(q: wizard.Question) -> Any:
        if quiet:
            return q.default
        if terminal:
            return _questionary(q)
        missing.append(q.key)
        return q.default

    spec, shown = _pick(found, template, ask, quiet)

    def edit(text: str) -> str:
        """The template's text → the session file's: the questions, then (in a terminal) a confirmation.
        It runs inside `materialize`, after its checks and before it writes anything."""
        try:
            new, answers = wizard.run(text, ask, use)
        except wizard.WizardError as e:
            raise fail(f"template {shown}: {e}") from e
        if missing:
            raise fail(f"no terminal to ask: {', '.join(missing)}. Pass --yes for the template's choices "
                       "(and -t/--use for yours), or run it in a terminal")
        if not quiet:
            console.print(f"  Template: [cyan]{shown}[/cyan]\n" + "".join(f"  {k}: [cyan]{v}[/cyan]\n"
                                                                         for k, v in answers), end="")
            if not ask(wizard.yes_no("confirm", f"Create the session in {target}?", True)):
                raise typer.Abort()
        return new

    if legacy:
        err.print(f"[yellow]note:[/yellow] `glove new TEMPLATE DIR` is going away: `glove new {target} -t {template}`")
    try:
        ensure_home()
        load_registry()  # refuse early on an unsupported registry, before writing the directory
        sd, sid = materialize_session(spec, target, None if legacy else edit)
        raw = load_session_file(sd)
        sync_registry(sd, sid, raw)
    except (SessionError, RegistryError) as e:
        raise fail(str(e)) from e
    console.print(f"[green]✓[/green] session [bold]{sid}[/bold] from template [cyan]{shown}[/cyan] at {sd.root}")
    todo = placeholders_to_set(raw)
    if todo:
        console.print(f"  set these in [cyan]{sd.file}[/cyan]: {', '.join(todo)}")
    cd = "" if sd.root == Path.cwd().resolve() else f"cd {sd.root} && "
    console.print(f"  then: [cyan]{cd}glove check && glove up[/cyan]")
