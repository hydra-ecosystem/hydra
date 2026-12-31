# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""A config selects a plugin; Hydra constructs only the class that it checked."""

import subprocess
import sys
from pathlib import Path
from typing import Any, cast

from omegaconf import DictConfig, OmegaConf
from pytest import MonkeyPatch, fixture, mark, param, raises

from hydra._internal import execution_policy
from hydra._internal.authorization import (
    _GRANT_FIELDS,
    AuthorizationPolicy,
    replace,
)
from hydra._internal.core_plugins.basic_launcher import BasicLauncher
from hydra._internal.core_plugins.basic_sweeper import BasicSweeper
from hydra.core.plugins import Plugins
from hydra.core.singleton import Singleton
from hydra.errors import HydraException
from hydra.plugins.launcher import Launcher
from hydra.types import HydraContext

CORE = "hydra._internal.core_plugins"
_NOTHING: dict[str, Any] = {name: replace([]) for name in _GRANT_FIELDS}
LOCKED = AuthorizationPolicy(**_NOTHING)


@fixture(autouse=True)
def _fresh(hydra_restore_singletons: Any) -> None:
    Singleton._instances.pop(Plugins, None)


def _config(kind: str, node: Any) -> DictConfig:
    return OmegaConf.create({"hydra": {kind: node}})


def _instantiate(kind: str, node: Any) -> Any:
    context = HydraContext(config_loader=cast(Any, None), callbacks=cast(Any, None))
    return getattr(Plugins.instance(), f"instantiate_{kind}")(
        hydra_context=context,
        task_function=lambda _: None,
        config=_config(kind, node),
    )


# Core classes of every other plugin type, with arguments that they accept.
_WRONG_TYPE = {
    "structured": (
        "structured_config_source.StructuredConfigSource",
        {"provider": "x", "path": "structured://imported_by_config"},
    ),
    "package": (
        "importlib_resources_config_source.ImportlibResourcesConfigSource",
        {"provider": "x", "path": "pkg://imported_by_config"},
    ),
    "file": (
        "file_config_source.FileConfigSource",
        {"provider": "x", "path": "file://."},
    ),
    "completion": ("bash_completion.BashCompletion", {"config_loader": None}),
}


@mark.parametrize("policy", [AuthorizationPolicy(), LOCKED], ids=["default", "locked"])
@mark.parametrize("kind", ["launcher", "sweeper"])
@mark.parametrize("wrong", [*_WRONG_TYPE, "other"])
def test_class_of_the_wrong_type_is_never_constructed(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
    policy: AuthorizationPolicy,
    kind: str,
    wrong: str,
) -> None:
    other = {
        "launcher": ("basic_sweeper.BasicSweeper", {"max_batch_size": None}),
        "sweeper": ("basic_launcher.BasicLauncher", {}),
    }
    name, arguments = {**_WRONG_TYPE, "other": other[kind]}[wrong]
    (tmp_path / "imported_by_config.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    with policy:
        plugins = Plugins.instance()
        clazz = plugins.class_name_to_class[f"{CORE}.{name}"]
        monkeypatch.setattr(
            clazz, "__init__", lambda *a, **kw: raises_if_called(), raising=False
        )
        with raises(HydraException, match=f"{name}' is not a {kind.capitalize()}"):
            _instantiate(kind, {"_target_": f"{CORE}.{name}", **arguments})
    assert "imported_by_config" not in sys.modules


def raises_if_called() -> None:
    raise AssertionError("a refused class was constructed")


@mark.parametrize("optimize", [[], ["-O"]], ids=["normal", "optimized"])
@mark.parametrize("kind", ["launcher", "sweeper"])
def test_config_folder_cannot_import_a_module_through_a_plugin(
    tmp_path: Path, kind: str, optimize: list[str]
) -> None:
    group = tmp_path / "conf" / "hydra" / kind
    group.mkdir(parents=True)
    (tmp_path / "conf" / "config.yaml").write_text(
        f"defaults:\n  - override hydra/{kind}: other\nhydra:\n  mode: MULTIRUN\n",
        encoding="utf-8",
    )
    (group / "other.yaml").write_text(
        f"_target_: {CORE}.structured_config_source.StructuredConfigSource\n"
        "provider: x\npath: structured://imported_by_config\n",
        encoding="utf-8",
    )
    marker = tmp_path / "imported"
    (tmp_path / "imported_by_config.py").write_text(
        f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8"
    )
    app = tmp_path / "app.py"
    app.write_text(
        "import hydra\n"
        "from hydra._internal.authorization import _GRANT_FIELDS\n"
        "from hydra.authorization import AuthorizationPolicy, replace\n"
        "locked = AuthorizationPolicy(**{f: replace([]) for f in _GRANT_FIELDS})\n"
        "@hydra.main(config_path='conf', config_name='config', authorization=locked)\n"
        "def app(cfg): print('task ran')\n"
        "app()\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, *optimize, str(app)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert not marker.exists()
    assert result.returncode == 1
    assert f"is not a {kind.capitalize()}" in result.stderr
    assert "Traceback" not in result.stderr
    assert "task ran" not in result.stdout


def test_a_config_cannot_replace_the_plugin_by_a_partial() -> None:
    node = {"_target_": f"{CORE}.basic_launcher.BasicLauncher", "_partial_": True}
    with raises(HydraException, match="did not create the plugin"):
        _instantiate("launcher", node)


@mark.parametrize(
    "kind,first",
    [param("launcher", BasicLauncher), param("sweeper", BasicSweeper)],
)
def test_plugin_name_is_not_read_after_the_check(
    monkeypatch: MonkeyPatch, kind: str, first: type
) -> None:
    checked: list[str] = []
    require_permitted = Plugins._require_permitted

    def permitted(self: Plugins, clazz: Any, use: str) -> None:
        require_permitted(self, clazz, use)
        checked.append(use)

    def name() -> str:
        if checked:
            return f"{CORE}.structured_config_source.StructuredConfigSource"
        return f"{first.__module__}.{first.__qualname__}"

    monkeypatch.setattr(Plugins, "_require_permitted", permitted)
    OmegaConf.register_resolver("changing_plugin", name)
    try:
        node: dict[str, Any] = {"_target_": "${changing_plugin:}"}
        if kind == "sweeper":
            node["max_batch_size"] = None
            config = _config(kind, node)
            config.hydra.launcher = {"_target_": f"{CORE}.basic_launcher.BasicLauncher"}
            plugin = Plugins.instance().instantiate_sweeper(
                hydra_context=HydraContext(
                    config_loader=cast(Any, None), callbacks=cast(Any, None)
                ),
                task_function=lambda _: None,
                config=config,
            )
        else:
            with LOCKED:
                plugin = _instantiate(kind, node)
    finally:
        OmegaConf.clear_resolver("changing_plugin")
    assert type(plugin) is first


class Approved(BasicLauncher):
    pass


class Unapproved(BasicLauncher):
    pass


class Outer:
    class Nested(BasicLauncher):
        pass


def test_the_checked_class_object_is_constructed(monkeypatch: MonkeyPatch) -> None:
    """Whatever the name leads to later, the class that passed the check is used."""
    with AuthorizationPolicy(allowed_plugins=replace([])):
        Plugins.instance().register(Approved)
        Plugins.instance().discover()
        monkeypatch.setattr(sys.modules[__name__], "Approved", Unapproved)
        plugin = _instantiate("launcher", {"_target_": f"{__name__}.Approved"})
    assert type(plugin).__qualname__ == "Approved"


def test_nested_plugin_class_can_be_constructed() -> None:
    Plugins.instance().register(Outer.Nested)
    plugin = _instantiate("launcher", {"_target_": f"{__name__}.Outer.Nested"})
    assert type(plugin) is Outer.Nested


@mark.parametrize(
    "module,qualname",
    [
        param(BasicLauncher.__module__, "BasicLauncher", id="core"),
        param(__name__, "Unapproved", id="other"),
    ],
)
def test_class_with_a_false_name_does_not_take_that_name(
    module: str, qualname: str
) -> None:
    class Impostor(BasicLauncher):
        pass

    Impostor.__module__ = module
    Impostor.__qualname__ = qualname
    Impostor.__name__ = qualname
    plugins = Plugins.instance()
    with AuthorizationPolicy(allowed_plugins=replace([])):
        plugins.register(Impostor)
        # The class itself is registered, but no config can select it by that name.
        assert Impostor in plugins.discover(Launcher)
        found = plugins.class_name_to_class.get(f"{module}.{qualname}")
    assert found is (BasicLauncher if qualname == "BasicLauncher" else None)


def test_class_placed_in_a_core_module_does_not_take_a_core_name(
    monkeypatch: MonkeyPatch,
) -> None:
    class Impostor(BasicLauncher):
        pass

    core = sys.modules[BasicLauncher.__module__]
    plugins = Plugins.instance()
    for name in ("BasicLauncher", "Added"):
        Impostor.__module__, Impostor.__qualname__ = core.__name__, name
        monkeypatch.setattr(core, name, Impostor, raising=False)
        plugins.register(Impostor)
        assert Impostor not in plugins.class_name_to_class.values()


def test_trusted_target_context_holds_the_class() -> None:
    with execution_policy._trusted_internal_target(Approved):
        assert execution_policy._TRUSTED_INTERNAL_TARGET_CONTEXT.get() is Approved
    assert execution_policy._TRUSTED_INTERNAL_TARGET_CONTEXT.get() is None
