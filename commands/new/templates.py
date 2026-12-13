"""Where `glove new` finds templates: the bundled `templates/` and the private dirs in
`template_paths` (`~/.glove/config.yml`). Each subdirectory with a session file is one, named
without a `glove-template-` prefix; a private one shadows a bundled one of the same name."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from glove.api.commands import SESSION_FILE, TEMPLATES_DIR, load_user_config

PREFIX = "glove-template-"


@dataclass(frozen=True)
class Template:
    name: str
    spec: str  # what `materialize` takes: a bundled name or an absolute path
    private: bool


def _found(root: Path) -> list[Path]:
    try:
        return sorted(d for d in root.iterdir() if (d / SESSION_FILE).is_file())
    except OSError:  # missing or unreadable: none from there
        return []


def all_templates() -> dict[str, Template]:
    """name → template, the private ones first (in `template_paths` order), then the bundled."""
    out: dict[str, Template] = {}
    for root in load_user_config().template_paths:
        for d in _found(Path(root).expanduser()):
            out.setdefault(n := d.name.removeprefix(PREFIX), Template(n, str(d), True))
    for d in _found(TEMPLATES_DIR):
        out.setdefault(d.name, Template(d.name, d.name, False))
    return out


def is_location(spec: str) -> bool:
    """A path or a git URL: taken as given, never matched against the names."""
    return "/" in spec or spec.startswith((".", "~")) or spec.endswith(".git")


def matching(found: dict[str, Template], fragment: str) -> list[Template]:
    """The exact name, else every name containing `fragment` (none: an empty list)."""
    if fragment in found:
        return [found[fragment]]
    return [t for n, t in found.items() if fragment in n]


def default(found: dict[str, Template]) -> Template | None:
    """The first private template, else the bundled `pi-search`, else the first."""
    return next((t for t in found.values() if t.private), None) or found.get("pi-search") or next(
        iter(found.values()), None)
