# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""What the metadata of installed packages says about Hydra plugins.

Nothing here imports a plugin, so the answers can decide which plugins Hydra imports.
"""

import difflib
import math
import re
from collections.abc import Iterable
from importlib.metadata import EntryPoint, entry_points
from typing import Any, NamedTuple

from hydra._internal.authorization import _shown
from hydra.errors import CompactHydraException

# The plugins that Hydra allows by default: module:Class -> the distribution that must
# declare this entry point, and its oldest allowed version. Raise the version when a
# plugin gets a security fix. Every plugin in this repository is here, except the Ray
# launchers and the examples. A test compares the table with the repository.
OFFICIAL_PLUGINS: dict[str, tuple[str, str]] = {
    "hydra_plugins.hydra_ax_sweeper.ax_sweeper:AxSweeper": (
        "hydra-ax-sweeper",
        "1.4.0rc4",
    ),
    "hydra_plugins.hydra_colorlog.colorlog:HydraColorlogSearchPathPlugin": (
        "hydra-colorlog",
        "1.4.0rc4",
    ),
    "hydra_plugins.hydra_joblib_launcher.joblib_launcher:JoblibLauncher": (
        "hydra-joblib-launcher",
        "1.4.0rc4",
    ),
    "hydra_plugins.hydra_nevergrad_sweeper.nevergrad_sweeper:NevergradSweeper": (
        "hydra-nevergrad-sweeper",
        "1.4.0rc4",
    ),
    "hydra_plugins.hydra_optuna_sweeper.optuna_sweeper:OptunaSweeper": (
        "hydra-optuna-sweeper",
        "1.4.0rc4",
    ),
    "hydra_plugins.hydra_rq_launcher.rq_launcher:RQLauncher": (
        "hydra-rq-launcher",
        "1.4.0rc4",
    ),
    "hydra_plugins.hydra_submitit_launcher.submitit_launcher:LocalLauncher": (
        "hydra-submitit-launcher",
        "1.4.0rc4",
    ),
    "hydra_plugins.hydra_submitit_launcher.submitit_launcher:SlurmLauncher": (
        "hydra-submitit-launcher",
        "1.4.0rc4",
    ),
}

_MAX_TEXT = 200
_MAX_NAMES = 20


class InstalledPlugin(NamedTuple):
    # The entry-point name, or the module:Class selector that asked for the plugin.
    name: str
    # module:Class, or None when the entry point does not name a class.
    identity: str | None
    entry_point: EntryPoint


def _is_identity(text: str) -> bool:
    module, separator, qualname = text.partition(":")
    parts = module.split(".") + qualname.split(".")
    return bool(separator) and all(part.isidentifier() for part in parts)


def installed_plugins() -> list[InstalledPlugin]:
    """Every entry point of the hydra.plugins group, also the broken ones."""
    found = []
    for entry_point in entry_points(group="hydra.plugins"):
        try:
            identity = f"{entry_point.module}:{entry_point.attr or ''}"
        except Exception:  # Python versions fail in different ways on a bad value.
            identity = ""
        found.append(
            InstalledPlugin(
                entry_point.name,
                identity if _is_identity(identity) else None,
                entry_point,
            )
        )
    return found


# The canonical form of PEP 440, which packaging tools write to metadata.
_VERSION = re.compile(
    r"(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:(?P<stage>a|b|rc)(?P<pre>[0-9]+))?"
    r"(?:\.post(?P<post>[0-9]+))?(?:\.dev(?P<dev>[0-9]+))?"
    r"(?:\+[a-z0-9]+(?:\.[a-z0-9]+)*)?",
    re.ASCII,
)


def _version_key(version: Any) -> tuple[Any, ...] | None:
    """A key that orders versions as PEP 440 does, or None for an unreadable one."""
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        return None
    release = [int(part) for part in match["release"].split(".")]
    while release and release[-1] == 0:
        release.pop()
    if match["stage"]:
        stage = (match["stage"], int(match["pre"]))
    elif match["dev"] and not match["post"]:
        stage = ("", 0)  # A development release comes before every pre-release.
    else:
        stage = ("z", 0)
    return (
        int(match["epoch"] or 0),
        tuple(release),
        stage,
        int(match["post"]) if match["post"] else -1,
        int(match["dev"]) if match["dev"] else math.inf,
    )


def _owner(entry_point: EntryPoint) -> tuple[str | None, str | None]:
    """Normalized name and version of the distribution that declares an entry point."""
    try:
        dist: Any = entry_point.dist
        return re.sub(r"[-_.]+", "-", dist.name).lower(), dist.version
    except Exception:  # No distribution, or one with unreadable metadata.
        return None, None


def _official_owners(
    installed: Iterable[InstalledPlugin],
) -> dict[str, set[tuple[str | None, str | None]]]:
    """Installed official plugins: module:Class -> who declares it, with its version."""
    owners: dict[str, set[tuple[str | None, str | None]]] = {}
    for plugin in installed:
        if plugin.identity in OFFICIAL_PLUGINS:
            owners.setdefault(plugin.identity, set()).add(_owner(plugin.entry_point))
    return owners


def _problem(identity: str, owners: set[tuple[str | None, str | None]]) -> str | None:
    """Why the default does not allow an official plugin, or None when it does."""
    distribution, minimum = OFFICIAL_PLUGINS[identity]
    names = {name for name, _ in owners}
    if len(owners) > 1:
        # It is unclear which one runs.
        return (
            f"Several installed packages declare {identity} "
            f"({quote_all(str(name) for name in names)}), so it is not allowed by "
            "default. Uninstall all but one."
        )
    if names != {distribution}:
        return (
            f"The installed package {_shown(names.pop() or 'unknown')} declares {identity}, which is "
            f"allowed by default only from {distribution}."
        )
    ((_, version),) = owners
    key, oldest = _version_key(version), _version_key(minimum)
    assert oldest is not None
    if key is not None and key >= oldest:
        return None
    shown = "of an unknown version" if key is None else str(version)
    return (
        f"The installed {distribution} {shown} is not allowed by default. Hydra needs "
        f'{minimum} or newer. Upgrade it with: pip install -U "{distribution}>={minimum}"'
    )


def official_plugins(installed: Iterable[InstalledPlugin]) -> tuple[str, ...]:
    """Selectors of the installed official plugins that Hydra allows by default."""
    owners = _official_owners(installed)
    return tuple(i for i, found in owners.items() if _problem(i, found) is None)


def rejected_official_plugins(installed: Iterable[InstalledPlugin]) -> dict[str, str]:
    """Official plugins that the default does not allow: module:Class -> why."""
    problems = {i: _problem(i, o) for i, o in _official_owners(installed).items()}
    return {i: problem for i, problem in problems.items() if problem is not None}


def quote_all(names: Iterable[str]) -> str:
    unique = sorted(set(names))
    more = len(unique) - _MAX_NAMES
    shown = [_shown(name) for name in unique[:_MAX_NAMES]]
    return ", ".join(shown + ([f"and {more} more"] if more > 0 else []))


def _by_name(installed: Iterable[InstalledPlugin]) -> dict[str, dict[str, EntryPoint]]:
    """Entry points that can be selected by name, grouped by name and module:Class."""
    by_name: dict[str, dict[str, EntryPoint]] = {}
    for plugin in installed:
        # A name with ':' would look like module:Class, which names a class exactly.
        if plugin.identity is not None and ":" not in plugin.name:
            by_name.setdefault(plugin.name, {}).setdefault(
                plugin.identity, plugin.entry_point
            )
    return by_name


def ambiguous_names(installed: Iterable[InstalledPlugin]) -> set[str]:
    """Names that several classes share. They cannot be selected by name."""
    return {name for name, found in _by_name(installed).items() if len(found) > 1}


def suggest(selector: str, installed: Iterable[InstalledPlugin]) -> str:
    """Say what a selector that does not work could be instead."""
    installed = list(installed)
    names = _by_name(installed)
    known = [*names] + [p.identity for p in installed if p.identity is not None]
    close = difflib.get_close_matches(selector[:_MAX_TEXT], known, 1)
    hint = f" Did you mean {_shown(close[0])}?" if close else ""
    listed = quote_all(names) if names else "none"
    return f"{hint}\nInstalled plugins: {listed}"


def resolve_selectors(
    selectors: Iterable[str], installed: list[InstalledPlugin], guide: str
) -> list[InstalledPlugin]:
    """Find the plugin that each selector names, from metadata alone."""
    by_name = _by_name(installed)
    resolved = []
    for selector in selectors:
        if ":" in selector:
            if not _is_identity(selector):
                raise CompactHydraException(
                    f"Invalid plugin selector {_shown(selector)}: expected an "
                    "entry-point name or module:Class"
                )
            entry_point = EntryPoint(selector, selector, "hydra.plugins")
            resolved.append(InstalledPlugin(selector, selector, entry_point))
            continue
        found = by_name.get(selector, {})
        if not found:
            raise CompactHydraException(
                f"Unknown Hydra plugin entry point {_shown(selector)}."
                f"{suggest(selector, installed)}\nSee {guide}"
            )
        if len(found) > 1:
            raise CompactHydraException(
                f"Ambiguous Hydra plugin entry point {_shown(selector)} "
                f"({quote_all(found)}). Select one of them by module:Class. See {guide}"
            )
        ((identity, entry_point),) = found.items()
        resolved.append(InstalledPlugin(selector, identity, entry_point))
    return resolved
