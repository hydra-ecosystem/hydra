# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""Installed plugins as their packages describe them. Nothing here imports a plugin."""

import re
import sys
from functools import lru_cache
from importlib.metadata import entry_points
from typing import Any, Callable, NamedTuple

# Official plugins that give a config no extra power: the class, its package, and the
# first version with the needed safeguards. All others need an explicit permission.
_OFFICIAL = {
    "hydra_plugins.hydra_colorlog.colorlog:HydraColorlogSearchPathPlugin": (
        "hydra-colorlog",
        "1.4.0rc5",
    ),
    "hydra_plugins.hydra_joblib_launcher.joblib_launcher:JoblibLauncher": (
        "hydra-joblib-launcher",
        "1.4.0rc5",
    ),
    "hydra_plugins.hydra_nevergrad_sweeper.nevergrad_sweeper:NevergradSweeper": (
        "hydra-nevergrad-sweeper",
        "1.4.0rc5",
    ),
    "hydra_plugins.hydra_submitit_launcher.submitit_launcher:LocalLauncher": (
        "hydra-submitit-launcher",
        "1.4.0rc5",
    ),
    "hydra_plugins.hydra_submitit_launcher.submitit_launcher:SlurmLauncher": (
        "hydra-submitit-launcher",
        "1.4.0rc5",
    ),
    "hydra_plugins.hydra_optuna_sweeper.optuna_sweeper:OptunaSweeper": (
        "hydra-optuna-sweeper",
        "1.4.0rc5",
    ),
    "hydra_plugins.hydra_ax_sweeper.ax_sweeper:AxSweeper": (
        "hydra-ax-sweeper",
        "1.4.0rc5",
    ),
    # Refuses to launch jobs while anything is checked.
    "hydra_plugins.hydra_rq_launcher.rq_launcher:RQLauncher": (
        "hydra-rq-launcher",
        "1.4.0rc5",
    ),
}

_VERSION = re.compile(
    r"([0-9]{1,9}(?:\.[0-9]{1,9})*)(?:(\.dev|a|b|rc)([0-9]{1,9}))?", re.ASCII
)
_STAGES = (".dev", "a", "b", "rc", None)


class InstalledPlugin(NamedTuple):
    """One entry point of the group hydra.plugins."""

    name: str
    identity: str  # module:Class, or empty when the entry point is not valid
    package: str
    version: str
    entry_point: Any

    def is_official(self) -> bool:
        package, minimum = _OFFICIAL.get(self.identity, (None, ""))
        if self.package != package:
            return False
        version, needed = _version_key(self.version), _version_key(minimum)
        return version is not None and needed is not None and version >= needed

    def describe(self) -> str:
        """The name, and for an old release of an official plugin what it needs."""
        package, minimum = _OFFICIAL.get(self.identity, (None, ""))
        if self.package != package or self.is_official():
            return self.name
        version = self.version or "without a version"
        return f"{self.name} ({package} {version}, needs {minimum} or later)"


def _version_key(version: str) -> tuple[Any, ...] | None:
    """Order versions such as 1.10 and 1.4.0rc4; None for any other form."""
    match = _VERSION.fullmatch(version)
    if match is None:
        return None
    release = [int(part) for part in match[1].split(".")]
    while release and release[-1] == 0:
        release.pop()
    return tuple(release), _STAGES.index(match[2]), int(match[3] or 0)


def entry_identity(entry_point: Any) -> str:
    """module:Class, or empty when the value is not a valid object reference."""
    try:
        module, attr = entry_point.module, entry_point.attr
    except (AssertionError, AttributeError, TypeError, ValueError):
        return ""
    return f"{module}:{attr}" if module and attr else ""


def _describe_entry_point(entry_point: Any) -> InstalledPlugin:
    package = version = ""
    try:
        package = re.sub(r"[-_.]+", "-", entry_point.dist.name).lower()
        version = str(entry_point.dist.version or "")
    except (AttributeError, KeyError, TypeError):
        pass  # The package has no readable metadata.
    identity = entry_identity(entry_point)
    return InstalledPlugin(entry_point.name, identity, package, version, entry_point)


@lru_cache(maxsize=1)
def _read(read: Callable[..., Any], _path: tuple[str, ...]) -> list[InstalledPlugin]:
    return [_describe_entry_point(ep) for ep in read(group="hydra.plugins")]


def installed_plugins() -> list[InstalledPlugin]:
    """All installed plugins. Read once for each session, or when sys.path changes."""
    return _read(entry_points, tuple(sys.path))


def forget_installed_plugins() -> None:
    _read.cache_clear()


def official_plugins() -> tuple[str, ...]:
    """The classes of installed official plugins that need no explicit permission."""
    providers: dict[str, list[InstalledPlugin]] = {}
    for plugin in installed_plugins():
        providers.setdefault(plugin.identity, []).append(plugin)
    # With a second package behind the same name, it is unclear which one is imported.
    return tuple(
        identity
        for identity in _OFFICIAL
        if identity in providers and all(p.is_official() for p in providers[identity])
    )
