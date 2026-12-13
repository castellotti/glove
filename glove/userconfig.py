"""User-global settings: ``~/.glove/config.yml`` (or ``$GLOVE_HOME/config.yml``).

Holds what applies to every session of this user, never to one session:
where out-of-tree extensions load from, which of them are trusted with
privilege exceptions, private templates (`glove new`), the default runtime, and where a
Landlock harness's binds come from on Docker Desktop (``docker_desktop_mounts``). Absent file ⇒ defaults.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields

import yaml

from .config import ConfigError, load_yaml
from .registry import glove_home

DESKTOP_MOUNTS = ("auto", "native", "virtiofs")


@dataclass(frozen=True)
class UserConfig:
    extension_paths: list[str] = field(default_factory=list)
    trusted_extensions: list[str] = field(default_factory=list)
    template_paths: list[str] = field(default_factory=list)  # dirs of private templates (`glove new`)
    runtime: str = "docker"
    subnet_pool: str = "172.31.0.0/16"
    docker_desktop_mounts: str = "auto"  # auto | native | virtiofs (glove/runtimes/landlock_mounts.py)


def load_user_config() -> UserConfig:
    path = glove_home() / "config.yml"
    if not path.is_file():
        return UserConfig()
    try:
        data = load_yaml(path.read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        raise ConfigError(f"{path}: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: must be a mapping")
    if unknown := set(data) - (keys := {f.name for f in fields(UserConfig)}):
        raise ConfigError(f"{path}: unknown keys {sorted(unknown)} (known: {sorted(keys)})")
    for k in ("extension_paths", "trusted_extensions", "template_paths"):
        if not isinstance(v := data.get(k, []), list) or not all(isinstance(x, str) for x in v):
            raise ConfigError(f"{path}: `{k}` must be a list of paths")
    if data.get("docker_desktop_mounts", "auto") not in DESKTOP_MOUNTS:
        raise ConfigError(f"{path}: `docker_desktop_mounts` must be one of {', '.join(DESKTOP_MOUNTS)}")
    return UserConfig(**data)
