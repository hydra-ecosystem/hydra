# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
import os
import re
from pathlib import Path
from typing import Any

from hydra._internal.authorization import _shown
from hydra.errors import ConfigCompositionException
from hydra.plugins.config_source import ConfigLoadError

_WINDOWS = os.name == "nt"
_WINDOWS_DEVICES = frozenset(
    ("CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$")
    + tuple(f"{port}{digit}" for port in ("COM", "LPT") for digit in "123456789¹²³")
)


class ConfigPathOutsideRootError(ConfigLoadError, ConfigCompositionException):
    """The text of a config path does not name an item inside its source root."""


def file_uri_path(path: str) -> str:
    """Return the path of a file URI. Windows spells 'C:/folder' also '/C:/folder'."""
    if os.name == "nt" and re.match(r"/[a-zA-Z]:[/\\]", path):
        return path[1:]
    return path


def _refusal(config_path: str, reason: str) -> ConfigPathOutsideRootError:
    return ConfigPathOutsideRootError(
        f"Config path {_shown(config_path)} is not allowed: {reason}."
    )


def normalize_config_path(config_path: str) -> list[str]:
    """
    Return the components of a config path below its source root, or refuse it.

    Only the text decides, before any file access. '..' removes the previous component,
    also when that component is a link. Open the root joined with the returned
    components, never the original path: the file system reads 'link/..' differently.
    """
    if "\0" in config_path:
        raise _refusal(config_path, "it contains a null byte")
    text = config_path.replace("\\", "/") if _WINDOWS else config_path
    if text.startswith("/"):
        raise _refusal(config_path, "it is an absolute path")
    parts: list[str] = []
    for part in text.split("/"):
        if part == "..":
            if not parts:
                raise _refusal(config_path, "it leads outside the config folder")
            parts.pop()
        elif part and part != ".":
            if _WINDOWS and (
                ":" in part
                or part[-1] in ". "
                or part.partition(".")[0].rstrip(" ").upper() in _WINDOWS_DEVICES
            ):
                raise _refusal(
                    config_path, f"Windows does not accept {_shown(part)} as a name"
                )
            parts.append(part)
    return parts


def is_config_path_name(name: str) -> bool:
    """Check that a config path can express a listed name as one component."""
    try:
        return normalize_config_path(name) == [name]
    except ConfigPathOutsideRootError:
        return False


def resolve_file_path(root: str, config_path: str) -> str:
    """Return the path to open for a config path beneath a normalized root folder."""
    path = os.path.join(root, *normalize_config_path(config_path))
    if os.path.abspath(path) != path:
        # Windows would open something else, such as a device.
        raise _refusal(config_path, "it leads outside the config folder")
    return path


def package_resource_root(root: Any) -> Any:
    """Establish a supported public resource representation once per source."""
    if isinstance(root, Path):
        return Path(os.path.realpath(root))
    _require_traversable(root)
    return root


def _require_traversable(resource: Any, *, reading: bool = False) -> None:
    operations = ("joinpath", "is_file", "is_dir")
    if reading:
        operations += ("open", "iterdir")
    if not isinstance(getattr(resource, "name", None), str) or not all(
        callable(getattr(resource, operation, None)) for operation in operations
    ):
        raise ConfigLoadError("Unsupported package resource containment")


def resolve_package_path(root: Any, config_path: str) -> Any:
    """Return the resource to open beneath a folder, archive or trusted reader root."""
    if isinstance(root, Path):
        return Path(resolve_file_path(str(root), config_path))
    parts = normalize_config_path(config_path)
    resource = root.joinpath("/".join(parts)) if parts else root
    _require_traversable(resource)
    return resource


def require_package_reader(root: Any, resource: Any) -> None:
    """Require the complete reader protocol before reading or listing content."""
    _require_traversable(root, reading=True)
    _require_traversable(resource, reading=True)
