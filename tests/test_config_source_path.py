# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
import importlib
import ntpath
import os
import shutil
import subprocess
import sys
import zipfile
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple

from pytest import MonkeyPatch, fixture, mark, raises, skip

import hydra
from hydra._internal import config_source_path
from hydra._internal.config_repository import ConfigRepository
from hydra._internal.config_source_path import (
    ConfigPathOutsideRootError,
    normalize_config_path,
)
from hydra._internal.core_plugins.file_config_source import FileConfigSource
from hydra._internal.core_plugins.importlib_resources_config_source import (
    ImportlibResourcesConfigSource,
)
from hydra._internal.utils import create_config_search_path
from hydra.core.object_type import ObjectType
from hydra.core.plugins import Plugins
from hydra.plugins.config_source import ConfigLoadError, ConfigSource
from hydra.test_utils.test_utils import run_with_error

PACKAGE = "config_source_path_fixture"
OPERATIONS = ["load_config", "is_config", "is_group", "list"]


def run(source: ConfigSource, operation: str, path: str) -> Any:
    if operation == "list":
        return source.list(path, None)
    return getattr(source, operation)(path)


def symlink(link: Path, target: Path, is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=is_directory)
    except OSError as error:
        skip(f"Symlink creation is unavailable: {error}")


class VirtualResource:
    """A resource of a custom reader; it follows '..' if Hydra passes it on."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.name = path.name

    def joinpath(self, path: str) -> "VirtualResource":
        return VirtualResource(self._path / path)

    def is_file(self) -> bool:
        return self._path.is_file()

    def is_dir(self) -> bool:
        return self._path.is_dir()

    def iterdir(self) -> Any:
        return (VirtualResource(path) for path in self._path.iterdir())

    def open(self, **kwargs: Any) -> Any:
        return self._path.open(**kwargs)


def package_with_reader(monkeypatch: MonkeyPatch, root: Any) -> ConfigSource:
    class Reader:
        def files(self) -> Any:
            return root

    class ReaderLoader(Loader):
        def get_resource_reader(self, fullname: str) -> Any:
            return Reader()

    module = ModuleType(PACKAGE)
    module.__spec__ = ModuleSpec(PACKAGE, ReaderLoader(), is_package=True)
    module.__spec__.origin = "custom-reader"
    monkeypatch.setitem(sys.modules, PACKAGE, module)
    return ImportlibResourcesConfigSource("test", f"pkg://{PACKAGE}")


class Tree(NamedTuple):
    source: ConfigSource
    root: Path


@fixture(params=["file", "package", "zip", "virtual"])
def tree(request: Any, tmp_path: Path, monkeypatch: MonkeyPatch) -> Any:
    """The same config folder, with configs beside it, behind each kind of source."""
    root = tmp_path / PACKAGE
    for folder in (root, tmp_path / "beside"):
        (folder / "group").mkdir(parents=True)
        (folder / "config.yaml").write_text(f"in: {folder.name}\n")
        (folder / "group" / "option.yaml").write_text("option: 1\n")
    (tmp_path / "config.yaml").write_text("in: parent\n")
    (root / "__init__.py").write_text("")
    (root / "..data").mkdir()
    (root / "..data" / "config.yaml").write_text("in: dotted\n")
    source: ConfigSource
    if request.param == "file":
        source = FileConfigSource("test", f"file://{root}")
    elif request.param == "virtual":
        source = package_with_reader(monkeypatch, VirtualResource(root))
    else:
        search_path = tmp_path
        if request.param == "zip":
            search_path = tmp_path / "configs.zip"
            with zipfile.ZipFile(search_path, "w") as archive:
                for path in tmp_path.rglob("*"):
                    if path.is_file() and path != search_path:
                        archive.write(path, path.relative_to(tmp_path))
        monkeypatch.syspath_prepend(str(search_path))
        source = ImportlibResourcesConfigSource("test", f"pkg://{PACKAGE}")
    yield Tree(source, root)
    sys.modules.pop(PACKAGE, None)
    importlib.invalidate_caches()


@mark.parametrize(
    "path,expected",
    [
        ("config", {"in": PACKAGE}),
        ("./config", {"in": PACKAGE}),
        ("group//option", {"option": 1}),
        ("group/./option", {"option": 1}),
        ("group/../config", {"in": PACKAGE}),
        ("missing/../config", {"in": PACKAGE}),
        ("..data/config", {"in": "dotted"}),
    ],
)
def test_allowed_spellings(tree: Tree, path: str, expected: Any) -> None:
    source = tree.source
    assert source.is_config(path)
    assert source.load_config(path).config == expected
    folder = path.rpartition("/")[0]
    assert source.is_group(folder)
    assert path.rpartition("/")[2] in source.list(folder, ObjectType.CONFIG)


@mark.parametrize("operation", OPERATIONS)
@mark.parametrize(
    "path",
    [
        "../config",
        "../beside/group",
        "../beside/config",
        f"../{PACKAGE}/config",
        "group/../../config",
        f"group/../../{PACKAGE}/config",
        "/config",
        "//config",
        "{root}/config",
        "group\0",
    ],
)
def test_refused_spellings(tree: Tree, path: str, operation: str) -> None:
    path = path.format(root=tree.root)
    with raises(ConfigPathOutsideRootError, match="is not allowed"):
        run(tree.source, operation, path)


@mark.parametrize("operation", OPERATIONS)
@mark.parametrize(
    "path",
    [
        "..\\config",
        "group\\..\\..\\config",
        "\\config",
        "\\\\server\\share\\config",
        "//server/share/config",
        "\\\\?\\C:\\config",
        "C:\\config",
        "C:/config",
        "C:config",
        "group/C:/config",
        "group/C:config",
        "config:stream",
        "group./option",
        "group /option",
        ".. /config",
        ".../config",
        "NUL/config",
        "group/aux.x/option",
        "group/COM1 .x/option",
        "lpt9/option",
    ],
)
def test_refused_windows_spellings(
    tree: Tree, monkeypatch: MonkeyPatch, path: str, operation: str
) -> None:
    monkeypatch.setattr(config_source_path, "_WINDOWS", True)
    with raises(ConfigPathOutsideRootError, match="is not allowed"):
        run(tree.source, operation, path)


def test_windows_rules_accept_ordinary_paths(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(config_source_path, "_WINDOWS", True)
    assert normalize_config_path("group\\..data/console.yaml") == [
        "group",
        "..data",
        "console.yaml",
    ]
    assert normalize_config_path("group\\..\\nullable") == ["nullable"]


def test_config_path_is_refused_before_any_file_access(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    source = FileConfigSource("test", f"file://{tmp_path}")

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("The file system was used for a refused path")

    monkeypatch.setattr(config_source_path, "_WINDOWS", True)
    with monkeypatch.context() as patch:
        for name in ("stat", "lstat", "listdir", "scandir", "readlink"):
            patch.setattr(os, name, fail)
        for name in ("realpath", "exists", "isfile", "isdir"):
            patch.setattr(os.path, name, fail)
        for operation in OPERATIONS:
            with raises(ConfigPathOutsideRootError):
                run(source, operation, "//server/share/config")


@fixture(params=["file", "package"])
def linked_tree(request: Any, tmp_path: Path, monkeypatch: MonkeyPatch) -> Any:
    root = tmp_path / PACKAGE
    target = tmp_path / "elsewhere" / "target"
    target.mkdir(parents=True)
    root.mkdir()
    (root / "__init__.py").write_text("")
    (root / "config.yaml").write_text("in: root\n")
    (target / "option.yaml").write_text("in: target\n")
    (target.parent / "config.yaml").write_text("in: elsewhere\n")
    (tmp_path / "config.yaml").write_text("in: parent\n")
    symlink(root / "link", target, is_directory=True)
    symlink(root / "linked.yaml", target / "option.yaml")
    symlink(root / "broken.yaml", target / "missing.yaml")
    symlink(root / "loop.yaml", root / "loop.yaml")
    if request.param == "file":
        yield FileConfigSource("test", f"file://{root}")
    else:
        monkeypatch.syspath_prepend(str(tmp_path))
        yield ImportlibResourcesConfigSource("test", f"pkg://{PACKAGE}")
    sys.modules.pop(PACKAGE, None)


def test_links_are_followed(linked_tree: ConfigSource) -> None:
    assert linked_tree.list("", None) == ["config", "link", "linked"]
    assert linked_tree.list("", ObjectType.GROUP) == ["link"]
    assert linked_tree.list("link", None) == ["option"]
    assert linked_tree.is_group("link")
    assert linked_tree.is_config("linked")
    assert linked_tree.load_config("link/option").config == {"in": "target"}
    assert linked_tree.load_config("linked").config == {"in": "target"}
    for name in ("broken", "loop"):
        assert not linked_tree.is_config(name)
        with raises(ConfigLoadError, match="Config not found"):
            linked_tree.load_config(name)


def test_parent_of_a_link_is_the_folder_that_holds_it(
    linked_tree: ConfigSource,
) -> None:
    assert linked_tree.load_config("link/../config").config == {"in": "root"}
    assert not linked_tree.is_config("link/../target/option")
    assert not linked_tree.is_group("link/../target")
    assert linked_tree.list("link/..", None) == linked_tree.list("", None)
    for operation in OPERATIONS:
        with raises(ConfigPathOutsideRootError):
            run(linked_tree, operation, "link/../../config")


@mark.skipif(os.name == "nt", reason="zipfile rewrites backslashes on Windows")
@mark.parametrize("windows", [False, True])
def test_list_skips_names_that_a_config_path_cannot_express(
    tmp_path: Path, monkeypatch: MonkeyPatch, windows: bool
) -> None:
    Plugins.instance()
    odd_names = ["x:y.yaml", "a\\b.yaml", "nul.yaml", "dot./option.yaml"]
    with zipfile.ZipFile(tmp_path / "configs.zip", "w") as archive:
        for name in ["__init__.py", "config.yaml", *odd_names]:
            archive.writestr(
                f"{PACKAGE}/{name}", "value: 1\n" if name[0] != "_" else ""
            )
    monkeypatch.syspath_prepend(str(tmp_path / "configs.zip"))
    monkeypatch.setattr(config_source_path, "_WINDOWS", windows)
    source = ImportlibResourcesConfigSource("test", f"pkg://{PACKAGE}")
    try:
        expected = ["config"] if windows else ["a\\b", "config", "dot.", "nul", "x:y"]
        assert source.list("", None) == expected
        for name in source.list("", ObjectType.CONFIG):
            assert source.load_config(name).config == {"value": 1}
    finally:
        sys.modules.pop(PACKAGE, None)


def test_list_skips_paths_that_a_reader_reports_as_names(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text("value: 1\n")

    class Root(VirtualResource):
        def iterdir(self) -> Any:
            for name in ("../config.yaml", "a/b.yaml", "..", ".", "", "config.yaml"):
                child = VirtualResource(self._path / "config.yaml")
                child.name = name
                yield child

    source = package_with_reader(monkeypatch, Root(tmp_path))
    assert source.list("", None) == ["config"]


def test_reader_may_return_concrete_paths(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """An editable install maps package resources to files in a source folder."""
    sources = tmp_path / "sources"
    (sources / "group").mkdir(parents=True)
    (sources / "config.yaml").write_text("value: 1\n")
    (sources / "group" / "option.yaml").write_text("option: 1\n")

    class Root:
        name = PACKAGE

        def joinpath(self, path: str) -> Path:
            return sources / path

        def is_file(self) -> bool:
            return False

        def is_dir(self) -> bool:
            return True

        def iterdir(self) -> Any:
            return sources.iterdir()

        def open(self, **kwargs: Any) -> Any:
            raise AssertionError("A folder is not opened")

    source = package_with_reader(monkeypatch, Root())
    assert source.list("", None) == ["config", "group"]
    assert source.list("group", None) == ["option"]
    assert source.load_config("group/option").config == {"option": 1}
    with raises(ConfigPathOutsideRootError):
        source.load_config("../config")


def escaped(path: Path) -> str:
    """A path as a message shows it: Windows separators are doubled."""
    return repr(str(path))[1:-1]


@mark.parametrize("operation", ["load_config", "config_exists", "group_exists", "list"])
def test_repository_names_the_selected_folder(
    tmp_path: Path, hydra_restore_singletons: Any, operation: str
) -> None:
    Plugins.instance()
    repository = ConfigRepository(create_config_search_path(str(tmp_path)))
    with raises(ConfigPathOutsideRootError) as error:
        if operation == "list":
            repository.get_group_options("../group")
        else:
            getattr(repository, operation)("../group")
    message = str(error.value)
    assert "'../group" in message
    assert escaped(tmp_path) in message
    assert "hydra.conf" not in message


@fixture
def app(tmp_path: Path) -> Path:
    (tmp_path / "conf").mkdir()
    (tmp_path / "conf" / "config.yaml").write_text("value: 1\n")
    (tmp_path / "outside.yaml").write_text("value: 2\n")
    script = tmp_path / "app.py"
    script.write_text(
        "import hydra\n\n"
        "@hydra.main(config_path='conf', config_name='config')\n"
        "def main(cfg):\n    print(cfg)\n\n"
        "main()\n"
    )
    return script


@mark.parametrize("name", ["../outside", "{root}/outside"])
def test_refusal_is_a_short_message(app: Path, name: str) -> None:
    name = name.format(root=app.parent.as_posix())
    error = run_with_error([str(app), f"--config-name={name}"])
    assert "Traceback" not in error
    assert len(error.splitlines()) == 3
    assert f"{name}.yaml" in error
    assert escaped(app.parent / "conf") in error


def test_defaults_list_refusal_is_a_short_message(app: Path) -> None:
    outside = app.parent.as_posix() + "/outside"
    (app.parent / "conf" / "config.yaml").write_text(f"defaults: ['/{outside}']\n")
    error = run_with_error([str(app)])
    assert "Traceback" not in error
    assert escaped(app.parent / "conf") in error


def link_tree(source: Path, destination: Path) -> None:
    """Install a package as real folders with one link per file."""
    for folder, folders, files in os.walk(source):
        folders[:] = [name for name in folders if name != "__pycache__"]
        target = destination / Path(folder).relative_to(source)
        target.mkdir(parents=True)
        for file in files:
            symlink(target / file, Path(folder) / file)


def test_hydra_and_config_package_installed_as_links(tmp_path: Path) -> None:
    store = tmp_path / "store"
    shutil.copytree(
        Path(hydra.__file__).parent,
        store / "hydra",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (store / "company" / "conf" / "db").mkdir(parents=True)
    (store / "company" / "__init__.py").write_text("")
    (store / "company" / "conf" / "__init__.py").write_text("")
    (store / "company" / "conf" / "config.yaml").write_text("defaults: [db: a]\n")
    for name in ("a", "b"):
        (store / "company" / "conf" / "db" / f"{name}.yaml").write_text(
            f"name: {name}\n"
        )
    (store / "company" / "app.py").write_text(
        "import hydra\n\n"
        "@hydra.main(config_path='pkg://company.conf', config_name='config')\n"
        "def main(cfg):\n    print(hydra.__file__, cfg)\n\n"
        "main()\n"
    )
    site = tmp_path / "site"
    for package in ("hydra", "company"):
        link_tree(store / package, site / package)

    def run_app(*args: str) -> str:
        return subprocess.check_output(
            [sys.executable, "-m", "company.app", *args],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(site)},
            text=True,
        )

    output = run_app("db=b", "hydra.run.dir=.", "hydra.output_subdir=null")
    assert str(site / "hydra" / "__init__.py") in output
    assert "{'db': {'name': 'b'}}" in output
    assert "db: a, b" in run_app("--help")


def test_file_source_opens_both_windows_file_uri_spellings(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(os, "path", ntpath)
    expected = os.path.abspath("C:/folder")
    for uri in ("file:///C:/folder", "file://C:/folder"):
        assert FileConfigSource("test", uri)._root == expected
