# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""Config paths are checked as text, and links in config folders are followed."""

import importlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from pytest import fixture, mark, param, raises, skip

import hydra
from hydra import compose, initialize_config_dir, initialize_config_module
from hydra._internal.config_loader_impl import ConfigLoaderImpl
from hydra._internal.config_source_path import (
    ConfigPathOutsideRootError,
    relative_config_path,
)
from hydra._internal.core_plugins.bash_completion import BashCompletion
from hydra._internal.core_plugins.file_config_source import FileConfigSource
from hydra._internal.core_plugins.importlib_resources_config_source import (
    ImportlibResourcesConfigSource,
)
from hydra._internal.utils import create_config_search_path
from hydra.core.object_type import ObjectType
from hydra.core.plugins import Plugins
from hydra.plugins.config_source import ConfigSource

OUTSIDE = [
    param("../outside", id="parent_sibling"),
    param("group/../../outside", id="parent_after_group"),
    param("./../outside", id="parent_after_dot"),
    param("/etc/config", id="absolute"),
    param("//server/share/config", id="unc"),
    param("\\\\server\\share\\config", id="unc_backslash"),
    param("\\config", id="rooted_backslash"),
    param("C:/config", id="drive"),
    param("C:\\config", id="drive_backslash"),
    param("C:config", id="drive_relative"),
    param("group/C:/config", id="drive_after_group"),
    param("group/../C:/config", id="drive_after_parent"),
    param(".. /config", id="parent_with_space"),
    param("group/.../config", id="three_dots"),
    param("group/. ./config", id="dots_and_space"),
]


@fixture(params=["file", "pkg"])
def linked_source(request: Any, tmp_path: Path, monkeypatch: Any) -> Any:
    """A source whose folder holds links to a folder and to files elsewhere."""
    Plugins.instance()  # registers built-in configs before a test saves the state
    name = f"config_links_{request.param}"
    root, shared = tmp_path / name, tmp_path / "shared"
    for folder in (root, shared, root / "own"):
        folder.mkdir()
    (root / "__init__.py").write_text("")
    (root / "own" / "local.yaml").write_text("kind: local\n")
    (root / "config.yaml").write_text("defaults:\n  - db: mysql\n  - _self_\n")
    (shared / "mysql.yaml").write_text("driver: mysql\n")
    try:
        (root / "db").symlink_to(shared, target_is_directory=True)
        (root / "single.yaml").symlink_to(shared / "mysql.yaml")
        (root / "inside.yaml").symlink_to(root / "own" / "local.yaml")
        (root / "broken.yaml").symlink_to(shared / "missing.yaml")
    except OSError:
        skip("Symlinks are unavailable")
    monkeypatch.syspath_prepend(str(tmp_path))
    if request.param == "file":
        yield FileConfigSource("test", f"file://{root}")
    else:
        yield ImportlibResourcesConfigSource("test", f"pkg://{name}")
        sys.modules.pop(name, None)
        importlib.invalidate_caches()


@mark.parametrize(
    "config_path,expected",
    [
        ("", ""),
        (".", ""),
        ("config", "config"),
        ("./group//config/", "group/config"),
        ("group/../config", "config"),
        ("a/b/../../c", "c"),
        ("group/..config", "group/..config"),
        ("group/x=1:y", "group/x=1:y"),
    ],
)
def test_relative_config_path(config_path: str, expected: str) -> None:
    assert relative_config_path(config_path) == expected


def test_backslash_separates_only_on_windows() -> None:
    if os.name == "nt":
        assert relative_config_path("group\\..\\config") == "config"
        with raises(ConfigPathOutsideRootError):
            relative_config_path("group\\..\\..\\config")
    else:
        assert relative_config_path("group\\config") == "group\\config"


@mark.parametrize("config_path", OUTSIDE)
@mark.parametrize("operation", ["load_config", "is_config", "is_group", "list"])
@mark.parametrize("kind", ["file", "pkg"])
def test_path_outside_root_is_refused_as_text(
    kind: str, operation: str, config_path: str, tmp_path: Path, monkeypatch: Any
) -> None:
    source: ConfigSource
    if kind == "file":
        source = FileConfigSource("test", f"file://{tmp_path}")
    else:
        source = ImportlibResourcesConfigSource("test", "pkg://hydra.conf")
        assert source.available()

    def access(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("The file system was used before the check")

    args = (config_path, None) if operation == "list" else (config_path,)
    with monkeypatch.context() as patch:
        for name in ("open", "stat", "lstat", "listdir", "scandir"):
            patch.setattr(os, name, access)
        with raises(ConfigPathOutsideRootError, match="outside its source root"):
            getattr(source, operation)(*args)


def test_links_are_followed(linked_source: ConfigSource) -> None:
    assert linked_source.is_group("db")
    assert linked_source.is_config("db/mysql")
    assert linked_source.load_config("db/mysql").config == {"driver": "mysql"}
    assert linked_source.load_config("single").config == {"driver": "mysql"}
    assert linked_source.load_config("inside").config == {"kind": "local"}
    assert linked_source.list("db", None) == ["mysql"]
    assert linked_source.list("", ObjectType.GROUP) == ["db", "own"]
    assert linked_source.list("", ObjectType.CONFIG) == ["config", "inside", "single"]
    # '..' goes back in the text of the path, not to the parent of the target.
    assert linked_source.load_config("db/../own/local").config == {"kind": "local"}
    assert not linked_source.is_config("broken")
    with raises(ConfigPathOutsideRootError):
        linked_source.list("db/../..", None)
    with raises(ConfigPathOutsideRootError):
        linked_source.is_group("..")


def test_links_in_composition_and_completion(
    linked_source: ConfigSource, hydra_restore_singletons: Any
) -> None:
    if linked_source.scheme() == "file":
        context: Any = initialize_config_dir(config_dir=linked_source.path)
        config_dir = linked_source.path
    else:
        context = initialize_config_module(config_module=linked_source.path)
        config_dir = f"pkg://{linked_source.path}"
    with context:
        assert compose("config") == {"db": {"driver": "mysql"}}
    loader = ConfigLoaderImpl(create_config_search_path(config_dir))
    assert loader.get_group_options("db") == ["mysql"]
    assert BashCompletion(loader)._query("config", "db=") == ["db=mysql"]


def test_hydra_installed_as_links(tmp_path: Path) -> None:
    """Some installers link each file of a package to a shared cache."""
    package = Path(hydra.__file__).parent
    try:
        for folder, _, files in os.walk(package):
            target = tmp_path / "site" / "hydra" / Path(folder).relative_to(package)
            target.mkdir(parents=True)
            for file in files:
                (target / file).symlink_to(Path(folder) / file)
    except OSError:
        skip("Symlinks are unavailable")
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "config.yaml").write_text("value: 10\n")
    script = tmp_path / "app.py"
    script.write_text(
        "import hydra\n"
        f"assert hydra.__file__.startswith({str(tmp_path / 'site')!r}), hydra.__file__\n"
        "@hydra.main(version_base=None, config_path='conf', config_name='config')\n"
        "def app(cfg):\n    print('value', cfg.value)\n"
        "app()\n"
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path / "site")}
    result = subprocess.run(
        [sys.executable, "-W", "ignore", str(script), "hydra/job_logging=disabled"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "value 10"


@mark.skipif(os.name != "nt", reason="Requires native Windows junctions")
def test_windows_junction_is_followed(tmp_path: Path) -> None:
    root, shared = tmp_path / "conf", tmp_path / "shared"
    root.mkdir()
    shared.mkdir()
    (shared / "config.yaml").write_text("value: 7\n")
    link = root / "link"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(shared)],
        check=True,
        capture_output=True,
    )
    try:
        source = FileConfigSource("test", str(root))
        assert source.load_config("link/config").config == {"value": 7}
        assert source.list("link", None) == ["config"]
    finally:
        os.rmdir(link)
