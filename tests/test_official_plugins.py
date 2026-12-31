# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""Official plugins are recognized from package metadata, before any import."""

import ast
import sys
import types
import warnings
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any, cast

from omegaconf import OmegaConf
from pytest import MonkeyPatch, fixture, mark, param, raises, warns

from hydra import compose, initialize
from hydra._internal import authorization, installed_plugins
from hydra._internal.core_plugins.basic_launcher import BasicLauncher
from hydra._internal.core_plugins.basic_sweeper import BasicSweeper
from hydra._internal.installed_plugins import (
    _OFFICIAL,
    _version_key,
    official_plugins,
)
from hydra.authorization import UNSAFE_DISABLE_AUTHORIZATION_CHECKS as UNSAFE
from hydra.authorization import AuthorizationPolicy, replace
from hydra.core.plugins import Plugins
from hydra.core.singleton import Singleton
from hydra.errors import HydraException, MissingConfigException
from hydra.plugins.launcher import Launcher
from hydra.plugins.sweeper import Sweeper

JOBLIB = "hydra_plugins.hydra_joblib_launcher.joblib_launcher:JoblibLauncher"
PACKAGE, MINIMUM = _OFFICIAL[JOBLIB]
# These get a row in the slice that adds their safeguard, or never (Ray).
PENDING = {"submitit_local", "submitit_slurm", "optuna", "ax", "rq", "ray", "ray_aws"}


class Joblib(BasicLauncher):
    pass


class Named(EntryPoint):
    """An entry point of a package, as importlib.metadata returns it."""

    def of(self, package: Any, version: Any = MINIMUM) -> "Named":
        vars(self)["dist"] = types.SimpleNamespace(name=package, version=version)
        return self


def _entry(name: str = "joblib", value: str = JOBLIB) -> Named:
    return Named(name, value, "hydra.plugins")


@fixture
def install(monkeypatch: MonkeyPatch, hydra_restore_singletons: Any) -> Any:
    """Install entry points; the module of JOBLIB has a class of this file."""
    module = types.ModuleType(JOBLIB.partition(":")[0])
    setattr(module, "JoblibLauncher", Joblib)

    def install(*entries: EntryPoint, module: Any = module) -> list[str]:
        monkeypatch.setattr(
            installed_plugins, "entry_points", lambda **kw: list(entries)
        )
        monkeypatch.setitem(sys.modules, JOBLIB.partition(":")[0], module)
        return loaded

    loaded: list[str] = []
    load = EntryPoint.load
    monkeypatch.setattr(
        EntryPoint, "load", lambda self: loaded.append(self.value) or load(self)
    )
    monkeypatch.setattr(
        "hydra.core.plugins._warn_unenumerable_editable_namespace", lambda *a: None
    )
    Singleton._instances.pop(Plugins, None)
    authorization._start_invocation()
    return install


def _strict(**lists: Any) -> AuthorizationPolicy:
    settings: dict[str, Any] = {"allowed_plugins": [], **lists}
    return AuthorizationPolicy(legacy_plugin_discovery=False, **settings)


def test_versions_are_ordered() -> None:
    ordered = "1.4.0.dev2 1.4.0a1 1.4.0b1 1.4.0rc4 1.4.0rc10 1.4.0 1.4.1 1.9 1.10 2"
    keys = [_version_key(v) for v in ordered.split()]
    assert None not in keys
    assert keys == sorted(keys, key=lambda key: key or ())
    assert _version_key("1.4") == _version_key("1.4.0")
    for other in ("", "1.4.0.post1", "1.4+local", "v1", "1.4.0rc", "1..4", "x", " 1"):
        assert _version_key(other) is None


@mark.parametrize(
    "package,version,official",
    [
        param(PACKAGE, MINIMUM, True, id="minimum"),
        param("Hydra_Joblib.Launcher", "1.4.0", True, id="final_and_other_spelling"),
        param(PACKAGE, "1.10", True, id="1.10"),
        param(PACKAGE, "1.4.0rc4", False, id="old_candidate"),
        param(PACKAGE, "1.3.9", False, id="old"),
        param(PACKAGE, "", False, id="no_version"),
        param(PACKAGE, None, False, id="none_version"),
        param(PACKAGE, "9.unknown", False, id="unreadable_version"),
        param("joblib-launcher", MINIMUM, False, id="other_package"),
        param(None, MINIMUM, False, id="no_package_name"),
    ],
)
def test_official_plugin_needs_package_and_version(
    install: Any, package: Any, version: Any, official: bool
) -> None:
    loaded = install(_entry().of(package, version))
    assert official_plugins() == ((JOBLIB,) if official else ())
    with _strict():
        assert (Joblib in Plugins.instance().discover(Launcher)) is official
    assert loaded == ([JOBLIB] if official else [])


def test_name_of_an_official_plugin_in_another_package(install: Any) -> None:
    here = f"{__name__}:Joblib"
    loaded = install(_entry(value=here).of("other"), _entry(JOBLIB, here).of("other"))
    with _strict():
        assert Joblib not in Plugins.instance().discover(Launcher)
    assert official_plugins() == () and loaded == []


def test_name_cannot_replace_the_class_of_another_plugin(install: Any) -> None:
    class Other(BasicLauncher):
        pass

    module = types.ModuleType("other_plugin")
    setattr(module, "Other", Other)
    sys.modules["other_plugin"] = module
    try:
        install(_entry().of(PACKAGE), _entry(JOBLIB, "other_plugin:Other").of("other"))
        with AuthorizationPolicy(allowed_plugins=UNSAFE):
            assert Other in Plugins.instance().discover(Launcher)
        # The official class stays the selected one after all plugins were loaded.
        with AuthorizationPolicy(allowed_plugins=replace([JOBLIB])):
            assert Plugins.instance().discover(Launcher)[-1] is Joblib
            assert Other not in Plugins.instance().discover(Launcher)
    finally:
        del sys.modules["other_plugin"]


def test_second_package_for_the_same_class_is_not_official(install: Any) -> None:
    install(_entry().of(PACKAGE), _entry("copy").of("other"))
    assert official_plugins() == ()


def test_entry_point_name_with_a_colon(install: Any) -> None:
    here = f"{__name__}:Joblib"
    loaded = install(_entry("mymod:MyLauncher", here).of("other"))
    # The text can also mean a class that has no entry point.
    with _strict(allowed_plugins=["mymod:MyLauncher"]):
        with raises(HydraException, match=f"Ambiguous .* entry point for {here}"):
            Plugins.instance().discover()
    assert loaded == []
    with _strict(allowed_plugins=[here]):
        assert Joblib in Plugins.instance().discover(Launcher)
    # The same after everything was loaded.
    Singleton._instances.pop(Plugins, None)
    with AuthorizationPolicy(allowed_plugins=UNSAFE):
        assert Joblib in Plugins.instance().discover(Launcher)
    with AuthorizationPolicy(allowed_plugins=replace(["mymod:MyLauncher"])):
        with raises(HydraException, match="outside the initialized plugin selection"):
            Plugins.instance().discover()


def test_invalid_value_cannot_take_the_place_of_an_official_class(install: Any) -> None:
    class Other(BasicLauncher):
        pass

    install(_entry().of(PACKAGE), _entry(JOBLIB, "trick").of("other"))
    sys.modules["trick"] = cast(Any, Other)
    try:
        with AuthorizationPolicy(allowed_plugins=UNSAFE):
            assert Other in Plugins.instance().discover(Launcher)
    finally:
        del sys.modules["trick"]
    with AuthorizationPolicy(allowed_plugins=replace([JOBLIB])):
        found = Plugins.instance().discover(Launcher)
    assert Joblib in found and Other not in found


def test_replace_allows_no_official_plugin(install: Any) -> None:
    loaded = install(_entry().of(PACKAGE))
    with _strict(allowed_plugins=replace([])):
        assert Joblib not in Plugins.instance().discover(Launcher)
    assert loaded == []


@mark.parametrize("version,warned", [(MINIMUM, False), ("1.4.0rc4", True)])
def test_warning_only_without_permission(
    install: Any, version: str, warned: bool
) -> None:
    install(_entry().of(PACKAGE, version))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with AuthorizationPolicy(legacy_plugin_discovery=False):
            assert Joblib in Plugins.instance().discover(Launcher)
    texts = [str(w.message) for w in caught if "authorization" in str(w.message)]
    assert len(texts) == warned
    if warned:
        assert f"joblib ({PACKAGE} 1.4.0rc4, needs {MINIMUM} or later)" in texts[0]


def test_refused_old_release_is_named_with_both_versions(install: Any) -> None:
    install(_entry().of(PACKAGE, "1.4.0rc4"))
    with initialize(config_path=None, authorization=_strict()):
        with raises(MissingConfigException) as error:
            compose(overrides=["hydra/launcher=joblib"])
    assert f"joblib ({PACKAGE} 1.4.0rc4, needs {MINIMUM} or later)" in str(error.value)


@mark.parametrize("broken", [None, types.ModuleType("empty")])
def test_broken_official_plugin_does_not_stop_hydra(install: Any, broken: Any) -> None:
    install(_entry().of(PACKAGE), module=broken)
    with _strict():
        with warns(UserWarning, match=f"Error loading Hydra plugin .*{JOBLIB}"):
            plugins = Plugins.instance()
            assert Joblib not in plugins.discover(Launcher)
        assert BasicLauncher in plugins.discover(Launcher)
        bootstrap = plugins._worker_bootstrap()
        assert bootstrap.selection == ()
        plugins._adopt(bootstrap)
        assert BasicLauncher in plugins.discover(Launcher)
    Singleton._instances.pop(Plugins, None)
    with _strict(allowed_plugins=["joblib"]):
        with raises(HydraException, match="Error loading Hydra plugin"):
            Plugins.instance().discover()


@mark.parametrize(
    "value", ["not valid!", "", "module", "module:", types.SimpleNamespace()]
)
def test_invalid_entry_point_of_an_unused_plugin(install: Any, value: Any) -> None:
    install(_entry("bad", value).of("other"), _entry().of(PACKAGE))
    with _strict():
        assert Joblib in Plugins.instance().discover(Launcher)
    # When everything is loaded, it is only a warning.
    Singleton._instances.pop(Plugins, None)
    with AuthorizationPolicy(allowed_plugins=UNSAFE):
        with warns(UserWarning, match="Hydra plugin entry point 'bad'"):
            assert Joblib in Plugins.instance().discover(Launcher)


def test_class_of_the_wrong_type_is_not_created(install: Any) -> None:
    created: list[Any] = []

    class WrongType(BasicSweeper):
        def __init__(self) -> None:
            super().__init__(max_batch_size=None)
            created.append(self)

    install()
    target = f"{WrongType.__module__}.{WrongType.__name__}"
    config = OmegaConf.create({"hydra": {"launcher": {"_target_": target}}})
    context: Any = types.SimpleNamespace(authorization_bootstrap=None)
    with _strict():
        plugins = Plugins.instance()
        plugins.register(WrongType)
        with raises(HydraException, match=r"WrongType' is not a Launcher"):
            plugins.instantiate_launcher(context, lambda _: None, config)
        assert WrongType in plugins.discover(Sweeper)
    assert created == []


def test_table_equals_the_entry_points_of_the_repository() -> None:
    root = Path(__file__).parent.parent / "plugins"
    if not root.is_dir():
        return  # The tests of an installed package.
    declared, names = {}, set()
    for setup in root.glob("*/setup.py"):
        tree = ast.parse(setup.read_text(encoding="utf-8"))
        call = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and any(k.arg == "entry_points" for k in node.keywords)
        )
        values = {k.arg: k.value for k in call.keywords}
        package = ast.literal_eval(values["name"])
        entries = ast.literal_eval(values["entry_points"])["hydra.plugins"]
        for name, value in (entry.split(" = ") for entry in entries):
            names.add(name)
            if name not in PENDING:
                init = next(setup.parent.glob("hydra_plugins/*/__init__.py"))
                version = init.read_text(encoding="utf-8").split('"')[1]
                declared[value] = (package, version)
    assert {k: package for k, (package, _) in _OFFICIAL.items()} == {
        k: package for k, (package, _) in declared.items()
    }
    assert PENDING < names
    for identity, (_, version) in declared.items():
        current, minimum = _version_key(version), _version_key(_OFFICIAL[identity][1])
        assert current is not None and minimum is not None and current >= minimum
        assert minimum > (_version_key("1.4.0rc4") or ())
