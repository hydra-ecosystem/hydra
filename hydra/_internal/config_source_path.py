# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
import ntpath
import os
import zipfile
from pathlib import Path
from typing import Any

from hydra.plugins.config_source import ConfigLoadError


class ConfigPathOutsideRootError(ConfigLoadError):
    """A config path is absolute, or leaves its source root with '..'."""


def relative_config_path(config_path: str) -> str:
    """Check a config path as text, and return it without '.' and '..' parts.

    Links are not looked at. They are followed when the path is used.
    """
    rooted = config_path.startswith(("/", "\\"))
    parts: list[str] = []
    for part in config_path.replace(os.sep, "/").split("/"):
        # On Windows a drive starts a new path, also after another part, and
        # '..' with more dots or spaces can mean '..'.
        special = ntpath.splitdrive(part)[0] or (
            part not in ("", ".", "..") and not part.strip(". ")
        )
        if rooted or special or (part == ".." and not parts):
            raise ConfigPathOutsideRootError(
                f"Config path '{config_path}' is outside its source root"
            )
        if part == "..":
            parts.pop()
        elif part not in ("", "."):
            parts.append(part)
    return "/".join(parts)


def resolve_file_path(root: str, config_path: str) -> str:
    """Return the path of a config below a filesystem source root."""
    relative = relative_config_path(config_path)
    return os.path.join(root, relative) if relative else root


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
    """Return the resource of a config below a native, archive or virtual root."""
    if isinstance(root, Path):
        return Path(resolve_file_path(str(root), config_path))
    if "\\" in config_path:
        raise ConfigPathOutsideRootError(
            f"Config path '{config_path}' is outside the package resource root"
        )
    relative = relative_config_path(config_path)
    resource = root.joinpath(relative) if relative else root
    if not isinstance(root, zipfile.Path) and isinstance(
        resource, (Path, zipfile.Path)
    ):
        raise ConfigLoadError("Unsupported concrete package resource containment")
    _require_traversable(resource)
    return resource


def require_package_reader(root: Any, resource: Any) -> None:
    """Require the complete reader protocol before reading or listing content."""
    _require_traversable(root, reading=True)
    _require_traversable(resource, reading=True)


def package_resource_name(resource: Any) -> str:
    """Check an enumerated component before using it in any resource traversal."""
    name = getattr(resource, "name", None)
    if (
        not isinstance(name, str)
        or not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or ntpath.splitdrive(name)[0]
    ):
        raise ConfigLoadError(f"Invalid package resource name: {name!r}")
    return name
