# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import importlib
import pkgutil
import sys
import types
import warnings
from abc import ABCMeta
from contextvars import Context
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
from threading import Thread
from typing import Any, Sequence

from omegaconf import DictConfig, OmegaConf
from pytest import MonkeyPatch, fixture, mark, raises, warns

from hydra._internal import authorization
from hydra._internal.authorization import (
    LEGACY,
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
    AuthorizationPolicy,
    replace,
)
from hydra._internal.core_plugins.file_config_source import FileConfigSource
from hydra._internal.sources_registry import SourcesRegistry
from hydra.core import plugins as plugins_module
from hydra.core.config_search_path import ConfigSearchPath
from hydra.core.config_store import ConfigStore
from hydra.core.plugins import Plugins, _warn_unenumerable_editable_namespace
from hydra.core.utils import JobReturn
from hydra.errors import HydraException
from hydra.plugins.launcher import Launcher
from hydra.plugins.plugin import Plugin
from hydra.plugins.search_path_plugin import SearchPathPlugin
from hydra.plugins.sweeper import Sweeper
from hydra.types import HydraContext, TaskFunction
from hydra.utils import execution_whitelist, get_class

# This only test core plugins.
# Individual plugins are responsible to test that they are discoverable.
launchers = ["hydra._internal.core_plugins.basic_launcher.BasicLauncher"]
sweepers = ["hydra._internal.core_plugins.basic_sweeper.BasicSweeper"]
search_path_plugins: list[str] = []


class PluginWithNestedTarget(Launcher):
    def __init__(self, nested: DictConfig) -> None:
        self.nested = nested

    def setup(
        self,
        *,
        hydra_context: HydraContext,
        task_function: TaskFunction,
        config: DictConfig,
    ) -> None:
        pass

    def launch(
        self, job_overrides: Sequence[Sequence[str]], initial_job_idx: int
    ) -> Sequence[JobReturn]:
        raise NotImplementedError()


PluginWithNestedTarget.__module__ = "hydra._internal.core_plugins.test_plugin"


class ExternalLauncher(PluginWithNestedTarget):
    pass


class ImportFailingLauncher(PluginWithNestedTarget):
    def __init__(self) -> None:
        super().__init__(nested=OmegaConf.create({}))
        raise ImportError("optional dependency unavailable")


class ExternalSweeper(Sweeper):
    def setup(
        self,
        *,
        hydra_context: HydraContext,
        task_function: TaskFunction,
        config: DictConfig,
    ) -> None:
        pass

    def sweep(self, arguments: Sequence[str]) -> Any:
        return []


@mark.parametrize(
    "plugin_type, expected",
    [
        (Launcher, launchers),
        (Sweeper, sweepers),
        (SearchPathPlugin, search_path_plugins),
        (Plugin, launchers + sweepers + search_path_plugins),
    ],
)
def test_discover(plugin_type: type[Plugin], expected: list[str]) -> None:
    plugins = Plugins.instance().discover(plugin_type)
    expected_classes = [get_class(c) for c in expected]
    for ex in expected_classes:
        assert ex in plugins


def test_register_plugin() -> None:
    class MyPlugin(SearchPathPlugin):
        def manipulate_search_path(self, search_path: ConfigSearchPath) -> None: ...

    Plugins.instance().register(MyPlugin)

    assert MyPlugin in Plugins.instance().discover(Plugin)
    assert MyPlugin in Plugins.instance().discover(SearchPathPlugin)
    assert MyPlugin not in Plugins.instance().discover(Launcher)


def test_register_bad_plugin() -> None:
    class NotAPlugin: ...

    with raises(ValueError, match="Not a valid Hydra Plugin"):
        Plugins.instance().register(NotAPlugin)  # type: ignore


def test_registration_defers_external_discovery(
    monkeypatch: MonkeyPatch, hydra_restore_singletons: Any
) -> None:
    from hydra.core.singleton import Singleton

    loaded: list[str] = []
    entry = types.SimpleNamespace(
        name="external",
        load=lambda: loaded.append("external") or ExternalSweeper,
    )
    installed_entries = entry_points(group="hydra.plugins")
    monkeypatch.setattr(
        "hydra._internal.installed_plugins.entry_points",
        lambda **kwargs: [*installed_entries, entry],
    )
    monkeypatch.setattr(
        "hydra.core.plugins._warn_unenumerable_editable_namespace", lambda *args: None
    )
    Singleton._instances.pop(Plugins, None)
    plugins = Plugins.instance()
    plugins.register(ExternalLauncher)
    assert loaded == []

    assert ExternalLauncher in plugins.discover(Launcher)
    assert ExternalSweeper in plugins.discover(Sweeper)
    assert plugins.get_stats() is not None
    assert loaded == ["external"]


def test_discovery_preserves_imported_plugin_and_config(
    hydra_restore_singletons: Any,
) -> None:
    module = importlib.import_module("hydra._internal.core_plugins.basic_launcher")
    launcher = module.BasicLauncher
    cs = ConfigStore.instance()
    cs.store(
        group="hydra/launcher",
        name="basic",
        node={"custom": True},
        provider="test",
        replace=True,
    )

    plugins = Plugins.instance()
    plugins._initialize()

    assert module.BasicLauncher is launcher
    assert launcher in plugins.discover(Launcher)
    config = cs.load("hydra/launcher/basic.yaml")
    assert config.node == {"custom": True}
    assert config.provider == "test"


def test_entry_point_plugin_discovery(
    monkeypatch: MonkeyPatch, hydra_restore_singletons: Any
) -> None:
    original_import_module = importlib.import_module

    def import_module(name: str) -> Any:
        if name == "hydra_plugins":
            raise ImportError(name)
        return original_import_module(name)

    class EntryPoint:
        name = "external"

        def load(self) -> type[ExternalLauncher]:
            return ExternalLauncher

    with monkeypatch.context() as patch:
        patch.setattr("hydra.core.plugins.importlib.import_module", import_module)
        patch.setattr(
            "hydra._internal.installed_plugins.entry_points",
            lambda group: [EntryPoint()],
        )
        Plugins.instance()._initialize()
        assert ExternalLauncher in Plugins.instance().discover(Launcher)
        stats = Plugins.instance().get_stats()
        assert stats is not None
        assert "entry point: external" in stats.modules_import_time
        assert stats.total_time >= stats.total_modules_import_time


@mark.parametrize("error_type", [AttributeError, RuntimeError])
def test_bad_entry_point_does_not_stop_discovery(
    monkeypatch: MonkeyPatch,
    hydra_restore_singletons: Any,
    error_type: type[Exception],
) -> None:
    original_import_module = importlib.import_module

    def import_module(name: str) -> Any:
        if name == "hydra_plugins":
            raise ImportError(name)
        return original_import_module(name)

    class MissingEntryPoint:
        name = "missing"

        def load(self) -> None:
            raise error_type("plugin could not load")

    class ValidEntryPoint:
        name = "valid"

        def load(self) -> type[ExternalLauncher]:
            return ExternalLauncher

    with monkeypatch.context() as patch:
        patch.setattr("hydra.core.plugins.importlib.import_module", import_module)
        patch.setattr(
            "hydra._internal.installed_plugins.entry_points",
            lambda group: [MissingEntryPoint(), ValidEntryPoint()],
        )
        with warns(UserWarning, match="entry point 'missing'"):
            Plugins.instance()._initialize()
        assert ExternalLauncher in Plugins.instance().discover(Launcher)
        stats = Plugins.instance().get_stats()
        assert stats is not None
        assert "entry point: missing" in stats.modules_import_time


@mark.parametrize("entry_kind", ["absent", "same", "unrelated", "invalid", "failed"])
def test_namespace_plugin_migration_warning(
    monkeypatch: MonkeyPatch, hydra_restore_singletons: Any, entry_kind: str
) -> None:
    original_import = importlib.import_module
    original_walk = pkgutil.walk_packages
    namespace_path = ["test namespace"]
    namespace = types.SimpleNamespace(__name__="hydra_plugins", __path__=namespace_path)
    # The scanner can find aliases for a class defined outside hydra_plugins.
    module = types.SimpleNamespace(
        first=ExternalLauncher, alias=ExternalLauncher, imported_core_base=Plugin
    )

    def import_module(name: str) -> Any:
        if name == "hydra_plugins":
            return namespace
        if name == "hydra_plugins.legacy":
            return module
        return original_import(name)

    def walk_packages(path: Any, **kwargs: Any) -> Any:
        if path is namespace_path:
            return [(None, "hydra_plugins.legacy", False)]
        return original_walk(path=path, **kwargs)

    class EntryPoint:
        name = "legacy"

        def load(self) -> Any:
            if entry_kind == "failed":
                raise ImportError("missing plugin")
            return {
                "same": ExternalLauncher,
                "unrelated": ExternalSweeper,
                "invalid": object(),
            }[entry_kind]

    monkeypatch.setattr("hydra.core.plugins.importlib.import_module", import_module)
    monkeypatch.setattr("hydra.core.plugins.pkgutil.walk_packages", walk_packages)
    monkeypatch.setattr(
        "hydra._internal.installed_plugins.entry_points",
        lambda **kwargs: [] if entry_kind == "absent" else [EntryPoint()],
    )
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        plugins = Plugins.instance()
        plugins._initialize()
        assert ExternalLauncher in plugins.discover(Launcher)
        plugins.get_stats()
    migration = [item for item in recorded if item.category is FutureWarning]
    if entry_kind == "same":
        assert migration == []
    else:
        assert len(migration) == 1
        message = str(migration[0].message)
        assert (
            f"{ExternalLauncher.__module__}.{ExternalLauncher.__qualname__}" in message
        )
        assert "https://hydra.cc/docs/upgrades/1.3_to_1.4/plugin_discovery/" in message
    if entry_kind in {"invalid", "failed"}:
        assert any(item.category is UserWarning for item in recorded)


@mark.parametrize(
    "entry_kind,expected_names",
    [
        ("absent", ["NamespaceOne", "NamespaceTwo"]),
        ("same", ["NamespaceTwo"]),
        ("equal", ["NamespaceOne", "NamespaceTwo"]),
    ],
)
def test_namespace_warning_uses_class_identity(
    monkeypatch: MonkeyPatch,
    hydra_restore_singletons: Any,
    entry_kind: str,
    expected_names: list[str],
) -> None:
    class EqualMeta(ABCMeta):
        def __hash__(cls) -> int:
            return 1

        def __eq__(cls, other: object) -> bool:
            return isinstance(other, EqualMeta)

    class NamespaceOne(ExternalLauncher, metaclass=EqualMeta):
        pass

    class NamespaceTwo(ExternalLauncher, metaclass=EqualMeta):
        pass

    class DistinctEntryPlugin(ExternalLauncher, metaclass=EqualMeta):
        pass

    assert NamespaceOne is not NamespaceTwo
    assert NamespaceOne == NamespaceTwo == DistinctEntryPlugin
    original_import = importlib.import_module
    original_walk = pkgutil.walk_packages
    namespace_path = ["identity test namespace"]
    namespace = types.SimpleNamespace(__name__="hydra_plugins", __path__=namespace_path)
    module = types.SimpleNamespace(
        one=NamespaceOne, alias=NamespaceOne, two=NamespaceTwo
    )

    def import_module(name: str) -> Any:
        if name == "hydra_plugins":
            return namespace
        if name == "hydra_plugins.identity":
            return module
        return original_import(name)

    def walk_packages(path: Any, **kwargs: Any) -> Any:
        if path is namespace_path:
            return [(None, "hydra_plugins.identity", False)]
        return original_walk(path=path, **kwargs)

    class EntryPoint:
        name = "identity"

        def load(self) -> type[Launcher]:
            return NamespaceOne if entry_kind == "same" else DistinctEntryPlugin

    monkeypatch.setattr("hydra.core.plugins.importlib.import_module", import_module)
    monkeypatch.setattr("hydra.core.plugins.pkgutil.walk_packages", walk_packages)
    monkeypatch.setattr(
        "hydra._internal.installed_plugins.entry_points",
        lambda **kwargs: [] if entry_kind == "absent" else [EntryPoint()],
    )
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        Plugins.instance()._initialize()
    migration = [
        str(item.message) for item in recorded if item.category is FutureWarning
    ]
    assert len(migration) == len(expected_names)
    for name, message in zip(expected_names, migration, strict=True):
        assert f".{name}' relies on" in message


def test_editable_namespace_without_enumerable_plugins_warns() -> None:
    with warns(UserWarning, match="editable hydra_plugins namespace install"):
        _warn_unenumerable_editable_namespace(
            ["__editable__.example-1.0.finder.__path_hook__"], []
        )


def test_unrelated_entry_point_does_not_hide_editable_warning(
    monkeypatch: MonkeyPatch, hydra_restore_singletons: Any
) -> None:
    original_import_module = importlib.import_module
    namespace = types.SimpleNamespace(
        __name__="hydra_plugins",
        __path__=["__editable__.legacy_plugin-1.0.finder.__path_hook__"],
    )

    def import_module(name: str) -> Any:
        if name == "hydra_plugins":
            return namespace
        return original_import_module(name)

    class EntryPoint:
        name = "external"
        dist = types.SimpleNamespace(name="another-plugin")

        def load(self) -> type[ExternalLauncher]:
            return ExternalLauncher

    with monkeypatch.context() as patch:
        patch.setattr("hydra.core.plugins.importlib.import_module", import_module)
        patch.setattr(
            "hydra._internal.installed_plugins.entry_points",
            lambda group: [EntryPoint()],
        )
        with warns(UserWarning, match="editable hydra_plugins namespace install"):
            Plugins.instance()._initialize()


def test_matching_entry_point_covers_editable_namespace() -> None:
    entry_point = types.SimpleNamespace(
        dist=types.SimpleNamespace(name="legacy-plugin")
    )
    with warnings.catch_warnings(record=True) as recorded:
        _warn_unenumerable_editable_namespace(
            ["__editable__.legacy_plugin-1.0.finder.__path_hook__"], [entry_point]
        )
    assert recorded == []


def test_registered_plugins_outside_hydra_namespace(
    hydra_restore_singletons: Any,
) -> None:
    plugins = Plugins.instance()
    plugins.register(ExternalLauncher)
    plugins.register(ExternalSweeper)

    launcher = plugins._instantiate(
        OmegaConf.create(
            {
                "_target_": f"{ExternalLauncher.__module__}.{ExternalLauncher.__qualname__}",
                "nested": {},
            }
        )
    )
    sweeper = plugins._instantiate(
        OmegaConf.create(
            {"_target_": f"{ExternalSweeper.__module__}.{ExternalSweeper.__qualname__}"}
        )
    )
    assert isinstance(launcher, ExternalLauncher)
    assert isinstance(sweeper, ExternalSweeper)


def test_unregistered_plugin_is_rejected(hydra_restore_singletons: Any) -> None:
    with raises(RuntimeError, match="Unknown plugin class"):
        Plugins.instance()._instantiate(
            OmegaConf.create(
                {
                    "_target_": f"{ExternalLauncher.__module__}.{ExternalLauncher.__qualname__}"
                }
            )
        )


def test_plugin_constructor_import_error_is_preserved(
    hydra_restore_singletons: Any,
) -> None:
    plugins = Plugins.instance()
    plugins.register(ImportFailingLauncher)

    with raises(ImportError, match="^optional dependency unavailable$"):
        plugins._instantiate(
            OmegaConf.create(
                {
                    "_target_": f"{ImportFailingLauncher.__module__}.{ImportFailingLauncher.__qualname__}"
                }
            )
        )


def test_plugin_instantiation_is_not_recursive(
    monkeypatch: MonkeyPatch, hydra_restore_singletons: Any
) -> None:
    classname = "hydra._internal.core_plugins.test_plugin.PluginWithNestedTarget"
    module = types.ModuleType("hydra._internal.core_plugins.test_plugin")
    setattr(module, "PluginWithNestedTarget", PluginWithNestedTarget)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    Plugins.instance().register(PluginWithNestedTarget)

    plugin = Plugins.instance()._instantiate(
        OmegaConf.create(
            {
                "_target_": classname,
                "nested": {
                    "_target_": "tests.instantiate.AClass",
                    "a": 1,
                    "b": 2,
                    "c": 3,
                },
            }
        )
    )

    assert isinstance(plugin, PluginWithNestedTarget)
    assert isinstance(plugin.nested, DictConfig)
    assert plugin.nested._target_ == "tests.instantiate.AClass"


# An exported alias for a class defined elsewhere.
AliasedSweeper = ExternalSweeper
NOT_A_PLUGIN = object()
HERE = __name__


class ScopedSource(FileConfigSource):
    @staticmethod
    def scheme() -> str:
        return "scoped"


def _entry(name: str, attr: str, module: str = HERE) -> EntryPoint:
    return EntryPoint(name, f"{module}:{attr}", "hydra.plugins")


@fixture
def loads(monkeypatch: MonkeyPatch, hydra_restore_singletons: Any) -> list[str]:
    """Fresh Plugins with recorded entry-point loads and namespace-scan imports."""
    from hydra.core.singleton import Singleton

    loaded: list[str] = []
    load = EntryPoint.load
    monkeypatch.setattr(
        EntryPoint, "load", lambda self: loaded.append(self.value) or load(self)
    )
    original_import = importlib.import_module

    def import_module(name: str) -> Any:
        if name.startswith("hydra_plugins"):
            loaded.append(f"scan {name}")
            raise ImportError(name)
        return original_import(name)

    monkeypatch.setattr("hydra.core.plugins.importlib.import_module", import_module)
    monkeypatch.setattr(
        "hydra.core.plugins._warn_unenumerable_editable_namespace", lambda *a: None
    )
    _install(
        monkeypatch,
        _entry("ext", "ExternalLauncher"),
        _entry("never", "Plugin", module="tests.never_imported_plugin"),
    )
    Singleton._instances.pop(Plugins, None)
    return loaded


def _install(monkeypatch: MonkeyPatch, *entries: EntryPoint) -> None:
    monkeypatch.setattr(
        "hydra._internal.installed_plugins.entry_points", lambda **kw: list(entries)
    )


def _instantiate(clazz: type) -> Plugin:
    target = f"{clazz.__module__}.{clazz.__qualname__}"
    return Plugins.instance()._instantiate(OmegaConf.create({"_target_": target}))


def test_selectors_load_only_selected_entry_points(loads: list[str]) -> None:
    alias = f"{HERE}:AliasedSweeper"
    with AuthorizationPolicy(allowed_plugins=["ext", alias]):
        plugins = Plugins.instance()
        assert ExternalLauncher in plugins.discover(Launcher)
        assert plugins.discover(Sweeper)[-1] is ExternalSweeper
        assert isinstance(_instantiate(ExternalSweeper), ExternalSweeper)
    assert loads == [f"{HERE}:ExternalLauncher", alias]
    assert plugins._selection["ext"] is ExternalLauncher
    assert plugins._selection[alias] is ExternalSweeper


@mark.parametrize(
    "selector,match",
    [
        ("missing", "Unknown Hydra plugin 'missing'. Installed plugins: dup, ext"),
        ("exT", "Unknown Hydra plugin 'exT'. Did you mean 'ext'?"),
        ("dup", r"Ambiguous .*'dup'\. .*:ExternalLauncher, .*:ExternalSweeper\."),
        ("bad:", "Invalid plugin selector 'bad:'"),
        ("a..b:C", "Invalid plugin selector"),
    ],
)
def test_bad_selector_fails_before_import(
    loads: list[str], monkeypatch: MonkeyPatch, selector: str, match: str
) -> None:
    _install(
        monkeypatch,
        _entry("ext", "ExternalLauncher"),
        _entry("dup", "ExternalLauncher"),
        _entry("dup", "ExternalSweeper"),
    )
    with AuthorizationPolicy(allowed_plugins=["ext", selector]):
        with raises(HydraException, match=match):
            Plugins.instance().discover()
    assert loads == []


def test_repeated_metadata_for_one_identity_is_one_selection(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    _install(
        monkeypatch,
        _entry("ext", "ExternalLauncher"),
        _entry("ext", "ExternalLauncher"),
    )
    with AuthorizationPolicy(allowed_plugins=["ext"]):
        assert ExternalLauncher in Plugins.instance().discover(Launcher)
    assert loads == [f"{HERE}:ExternalLauncher"]


@mark.parametrize(
    "selector,match",
    [
        (f"{HERE}:NOT_A_PLUGIN", "not a concrete plugin class"),
        ("never", "Error loading Hydra plugin entry point 'never'"),
    ],
)
def test_selected_load_failure_is_an_error(
    loads: list[str], selector: str, match: str
) -> None:
    plugins = Plugins.instance()
    registered = dict(plugins.class_name_to_class)
    with AuthorizationPolicy(allowed_plugins=[selector]):
        with raises(HydraException, match=match):
            plugins.discover()
    assert plugins.class_name_to_class == registered


def test_ambiguous_legacy_name_cannot_narrow(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    _install(
        monkeypatch, _entry("dup", "ExternalLauncher"), _entry("dup", "ExternalSweeper")
    )
    Plugins.instance().discover()
    with AuthorizationPolicy(allowed_plugins=["dup"]):
        with raises(HydraException, match="outside the initialized plugin selection"):
            Plugins.instance().discover()
    with AuthorizationPolicy(allowed_plugins=[f"{HERE}:ExternalSweeper"]):
        assert ExternalSweeper in Plugins.instance().discover(Sweeper)


def test_unsafe_loads_installed_entry_points_with_validation(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    _install(
        monkeypatch, _entry("ext", "ExternalLauncher"), _entry("bad", "NOT_A_PLUGIN")
    )
    with AuthorizationPolicy(allowed_plugins=UNSAFE_DISABLE_AUTHORIZATION_CHECKS):
        with warns(UserWarning, match="'bad' is not a concrete plugin class"):
            assert ExternalLauncher in Plugins.instance().discover(Launcher)
    assert loads == [f"{HERE}:ExternalLauncher", f"{HERE}:NOT_A_PLUGIN"]


@mark.parametrize(
    "plugins,setting,scans",
    [
        (LEGACY, None, True),
        (LEGACY, False, False),
        (UNSAFE_DISABLE_AUTHORIZATION_CHECKS, None, False),
        (UNSAFE_DISABLE_AUTHORIZATION_CHECKS, True, True),
        (["ext"], None, False),
        (["ext"], False, False),
    ],
)
def test_namespace_scan_follows_policy(
    loads: list[str],
    monkeypatch: MonkeyPatch,
    plugins: Any,
    setting: bool | None,
    scans: bool,
) -> None:
    _install(monkeypatch, _entry("ext", "ExternalLauncher"))
    with AuthorizationPolicy(allowed_plugins=plugins, legacy_plugin_discovery=setting):
        assert ExternalLauncher in Plugins.instance().discover(Launcher)
    assert ("scan hydra_plugins" in loads) is scans


def test_explicit_scan_requires_unchecked_plugins(loads: list[str]) -> None:
    with AuthorizationPolicy(allowed_plugins=["ext"], legacy_plugin_discovery=True):
        with raises(HydraException, match="legacy_plugin_discovery=True requires"):
            Plugins.instance().discover()
    assert loads == []


def test_selected_entry_point_may_live_under_hydra_plugins(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    module = types.ModuleType("hydra_plugins.selected_only")
    setattr(module, "Selected", ExternalLauncher)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    _install(monkeypatch, _entry("selected", "Selected", module=module.__name__))
    with AuthorizationPolicy(
        allowed_plugins=["selected"], legacy_plugin_discovery=False
    ):
        assert ExternalLauncher in Plugins.instance().discover(Launcher)
    assert loads == ["hydra_plugins.selected_only:Selected"]


def test_release_default_selects_no_external_plugins(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(authorization, "_release_rejects_legacy", lambda: True)
    launchers = Plugins.instance().discover(Launcher)
    assert ExternalLauncher not in launchers
    assert get_class(launchers[0].__module__ + ".BasicLauncher") in launchers
    assert loads == []


def test_widening_initialized_selection_fails_before_import(loads: list[str]) -> None:
    with AuthorizationPolicy(allowed_plugins=["ext"]):
        Plugins.instance().discover()
        for policy in (
            AuthorizationPolicy(allowed_plugins=["never"]),
            AuthorizationPolicy(allowed_plugins=UNSAFE_DISABLE_AUTHORIZATION_CHECKS),
            AuthorizationPolicy(legacy_plugin_discovery=False),
        ):
            with policy, raises(HydraException, match="outside the initialized"):
                Plugins.instance().discover()
        with AuthorizationPolicy(allowed_plugins=replace([])):
            assert ExternalLauncher not in Plugins.instance().discover(Launcher)
    assert loads == [f"{HERE}:ExternalLauncher"]


def test_cached_presence_does_not_grant(loads: list[str]) -> None:
    plugins = Plugins.instance()
    with AuthorizationPolicy(allowed_plugins=replace([])):
        with AuthorizationPolicy():
            plugins.register(ExternalSweeper)
            plugins.register(ScopedSource)
            plugins.register(ExternalSweeper)
            registered = authorization._effective_policy().registered_plugins
            assert registered == (ExternalSweeper, ScopedSource)
            assert ExternalSweeper in plugins.discover(Sweeper)
            assert isinstance(_instantiate(ExternalSweeper), ExternalSweeper)
            assert SourcesRegistry.instance().resolve("scoped") is ScopedSource
        assert ExternalSweeper in plugins.class_name_to_class.values()
        assert ExternalSweeper not in plugins.discover(Sweeper)
        with raises(HydraException, match="need permission"):
            _instantiate(ExternalSweeper)
        with raises(HydraException, match="Config source scheme 'scoped'"):
            SourcesRegistry.instance().resolve("scoped")
        assert SourcesRegistry.instance().resolve("file") is FileConfigSource
    assert authorization._SCOPES.get() == ()
    assert plugins._baseline_grants == []


def test_baseline_registration_yields_to_replace(loads: list[str]) -> None:
    plugins = Plugins.instance()
    plugins.register(ExternalSweeper)
    with AuthorizationPolicy(allowed_plugins=[]):
        assert ExternalSweeper in plugins.discover(Sweeper)
        with AuthorizationPolicy(allowed_plugins=replace([])):
            assert ExternalSweeper not in plugins.discover(Sweeper)


def test_session_keeps_registrations_cleared_by_replace(loads: list[str]) -> None:
    from hydra import initialize

    plugins = Plugins.instance()
    cleared = AuthorizationPolicy(allowed_plugins=replace([]))

    def permitted() -> bool:
        return ExternalSweeper in plugins.discover(Sweeper)

    with AuthorizationPolicy():
        plugins.register(ExternalSweeper)
        with cleared, initialize():
            assert not permitted()
    plugins.register(ExternalSweeper)
    with cleared, initialize():
        assert not permitted()
    with initialize(authorization=cleared):
        assert not permitted()
        # Registering again inside the session is a new trusted grant.
        plugins.register(ExternalSweeper)
        assert permitted()
    with cleared:
        assert not permitted()


def test_session_registration_does_not_outlive_the_session(loads: list[str]) -> None:
    from hydra import initialize

    plugins = Plugins.instance()
    with AuthorizationPolicy(allowed_plugins=[]):
        with initialize():
            plugins.register(ExternalSweeper)
            assert ExternalSweeper in plugins.discover(Sweeper)
        assert authorization._effective_policy().registered_plugins == ()
        assert plugins._baseline_grants == []


_REGISTERING_PLUGIN = """
from hydra._internal.core_plugins.basic_launcher import BasicLauncher
from hydra.core.plugins import Plugins

class Selected(BasicLauncher): pass
class Registered(BasicLauncher): pass

Plugins.instance().register(Registered)
"""


def test_every_session_gets_classes_registered_by_plugin_import(
    loads: list[str], monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from hydra import initialize

    (tmp_path / "registering_plugin.py").write_text(
        _REGISTERING_PLUGIN, encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    _install(monkeypatch, _entry("reg", "Selected", module="registering_plugin"))

    def names() -> set[str]:
        return {c.__name__ for c in Plugins.instance().discover(Launcher)}

    for _ in range(2):
        with initialize(authorization=AuthorizationPolicy(allowed_plugins=["reg"])):
            assert {"Selected", "Registered"} <= names()
        with initialize(authorization=AuthorizationPolicy(allowed_plugins=[])):
            assert not {"Selected", "Registered"} & names()


@mark.parametrize("session_first", [False, True])
def test_classes_registered_by_legacy_discovery_are_not_granted(
    loads: list[str], monkeypatch: MonkeyPatch, tmp_path: Path, session_first: bool
) -> None:
    from hydra import initialize

    # A module name per case: Python must run each import once.
    module = f"legacy_registering_plugin_{session_first}"
    (tmp_path / f"{module}.py").write_text(_REGISTERING_PLUGIN, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    _install(monkeypatch, _entry("reg", "Selected", module=module))

    def names() -> set[str]:
        return {c.__name__ for c in Plugins.instance().discover(Launcher)}

    if session_first:
        with initialize():
            assert {"Selected", "Registered"} <= names()
    assert {"Selected", "Registered"} <= names()
    checked = AuthorizationPolicy(allowed_plugins=[])
    with checked:
        assert not {"Selected", "Registered"} & names()
    with initialize(authorization=checked):
        assert not {"Selected", "Registered"} & names()
    with initialize(authorization=AuthorizationPolicy(allowed_plugins=["reg"])):
        assert {"Selected", "Registered"} <= names()


@mark.parametrize(
    "scope",
    [
        "AuthorizationPolicy(allowed_plugins=[])",
        "AuthorizationPolicy(allowed_plugins=LEGACY)",
        "initialize()",
    ],
)
def test_import_registration_in_a_nested_scope_ends_with_it(
    loads: list[str], monkeypatch: MonkeyPatch, tmp_path: Path, scope: str
) -> None:
    from hydra import initialize

    module = f"scoped_registering_plugin_{len(scope)}"
    (tmp_path / f"{module}.py").write_text(
        "from hydra import initialize\n"
        "from hydra.authorization import LEGACY, AuthorizationPolicy\n"
        + _REGISTERING_PLUGIN.replace(
            "Plugins.instance()",
            f"with {scope}: Plugins.instance()",
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    _install(monkeypatch, _entry("reg", "Selected", module=module))
    for _ in range(2):
        with initialize(authorization=AuthorizationPolicy(allowed_plugins=["reg"])):
            names = {c.__name__ for c in Plugins.instance().discover(Launcher)}
            assert "Selected" in names and "Registered" not in names


def test_registration_in_another_thread_is_not_credited_to_an_import(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    plugins = Plugins.instance()
    monkeypatch.setattr("hydra.core.plugins._IMPORT_REGISTRATIONS", {})

    def load() -> None:
        # The application registers a plugin while this import is in progress.
        thread = Thread(target=lambda: Context().run(plugins.register, ExternalSweeper))
        thread.start()
        thread.join()

    plugins._import_plugin_module("importing", load)
    assert plugins_module._IMPORT_REGISTRATIONS == {}
    assert plugins._baseline_grants == [ExternalSweeper]


def test_failed_plugin_import_registers_nothing_later(
    loads: list[str], monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from hydra import initialize

    source = tmp_path / "retried_plugin.py"
    source.write_text(_REGISTERING_PLUGIN + "raise ImportError\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    _install(monkeypatch, _entry("reg", "Selected", module="retried_plugin"))
    policy = AuthorizationPolicy(allowed_plugins=["reg"])
    with raises(HydraException, match="Error loading Hydra plugin"):
        initialize(authorization=policy)
    source.write_text(_REGISTERING_PLUGIN, encoding="utf-8")
    importlib.invalidate_caches()
    with initialize(authorization=policy):
        names = [c.__name__ for c in Plugins.instance().discover(Launcher)]
    assert names.count("Registered") == 1


def test_nested_session_restores_shown_legacy_warnings(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    from hydra import initialize

    _install(monkeypatch)

    def warned(field: str) -> bool:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            authorization._report(field, ["x"], authorization._effective_policy())
        return bool(caught)

    outer = authorization._InitializationSession(closes_on_clear=False)
    with outer:
        assert warned("allowed_plugins")
        with initialize():
            assert warned("allowed_search_path_entries")
        assert not warned("allowed_plugins")
        assert warned("allowed_search_path_entries")
    outer.close()


def test_selected_entry_point_with_extras_is_not_reported_as_skipped(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    _install(
        monkeypatch,
        EntryPoint("ext", f"{HERE}:ExternalLauncher [feature]", "hydra.plugins"),
    )
    with AuthorizationPolicy(allowed_plugins=[f"{HERE}:ExternalLauncher"]):
        assert Plugins.instance()._unauthorized_entry_points() == []


def test_legacy_warning_raised_as_error_is_raised_again() -> None:
    authorization._start_invocation()
    policy = authorization._effective_policy()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for _ in range(2):
            with raises(authorization.AuthorizationLegacyWarning):
                authorization._report("allowed_plugins", ["x"], policy)


def test_missing_config_names_unauthorized_plugins(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    from hydra import compose, initialize
    from hydra.errors import MissingConfigException

    _install(monkeypatch, _entry("ext", "ExternalLauncher"))
    with initialize(authorization=AuthorizationPolicy(allowed_plugins=[])):
        with raises(MissingConfigException) as exc_info:
            compose(overrides=["hydra/launcher=external"])
    message = str(exc_info.value)
    assert "Installed plugins that are not allowed: ext" in message
    assert "/authorization/#plugins" in message
    assert loads == []


@mark.parametrize(
    ("plugins", "warned"),
    [(LEGACY, True), (UNSAFE_DISABLE_AUTHORIZATION_CHECKS, False)],
)
def test_only_legacy_namespace_scan_warns(
    loads: list[str], monkeypatch: MonkeyPatch, plugins: Any, warned: bool
) -> None:
    scanned_when_warned: list[bool] = []

    def showwarning(message: Any, category: Any, *args: Any, **kwargs: Any) -> None:
        if category is authorization.AuthorizationLegacyWarning:
            scanned_when_warned.append("scan hydra_plugins" in loads)

    _install(monkeypatch)
    monkeypatch.setattr(
        "hydra.core.plugins.importlib.util.find_spec", lambda name: object()
    )
    authorization._start_invocation()
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        monkeypatch.setattr(warnings, "showwarning", showwarning)
        with AuthorizationPolicy(allowed_plugins=plugins, legacy_plugin_discovery=True):
            Plugins.instance().discover()
    assert "scan hydra_plugins" in loads
    assert scanned_when_warned == ([False] if warned else [])


def test_registration_cannot_grant_during_config_load(loads: list[str]) -> None:
    plugins = Plugins.instance()
    with AuthorizationPolicy(allowed_plugins=[]), authorization._config_load_guard():
        with raises(HydraException, match="Cannot register a plugin while Hydra"):
            plugins.register(ExternalSweeper)
    assert ExternalSweeper not in plugins._explicit_plugins
    assert plugins._baseline_grants == []


def test_unchecked_registration_during_config_load_grants_nothing(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    _install(monkeypatch)
    plugins = Plugins.instance()
    with authorization._config_load_guard():
        plugins.register(ExternalSweeper)
        assert ExternalSweeper in plugins.discover(Sweeper)
    assert plugins._baseline_grants == []
    with AuthorizationPolicy(allowed_plugins=[]):
        assert ExternalSweeper not in plugins.discover(Sweeper)


def test_initialization_frame_restores_registration_grants(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    from hydra import initialize

    _install(monkeypatch, _entry("ext", "ExternalLauncher"))
    plugins = Plugins.instance()
    with initialize():
        plugins.register(ExternalSweeper)
        registered = authorization._effective_policy().registered_plugins
        assert registered == (ExternalSweeper,)
    assert authorization._effective_policy().registered_plugins == ()
    assert plugins._baseline_grants == []
    assert plugins._discovery_policy is None


def test_new_initialization_session_discovers_under_its_policy(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    from hydra import initialize

    _install(monkeypatch, _entry("ext", "ExternalLauncher"))
    plugins = Plugins.instance()
    with AuthorizationPolicy(allowed_plugins=replace([])):
        assert ExternalLauncher not in plugins.discover(Launcher)
    discovered = plugins._discovery_policy
    with AuthorizationPolicy(allowed_plugins=replace([])), initialize():
        # The same session policy reuses the existing discovery.
        assert plugins._discovery_policy is discovered
    with AuthorizationPolicy(allowed_plugins=["ext"], legacy_plugin_discovery=False):
        with initialize():
            assert ExternalLauncher in plugins.discover(Launcher)
    assert plugins._discovery_policy is discovered
    assert loads == [f"{HERE}:ExternalLauncher"]


def test_execution_only_context_does_not_scope_registration(
    loads: list[str],
) -> None:
    plugins = Plugins.instance()
    with AuthorizationPolicy(allowed_plugins=replace([])):
        with execution_whitelist("tests.instantiate.AClass"):
            plugins.register(ExternalSweeper)
            assert ExternalSweeper in plugins.discover(Sweeper)
        assert ExternalSweeper in plugins.discover(Sweeper)
    with AuthorizationPolicy(allowed_plugins=replace([])):
        assert ExternalSweeper not in plugins.discover(Sweeper)
    assert plugins._baseline_grants == []


def test_legacy_session_narrows_by_metadata_identity(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    namespace = types.SimpleNamespace(__name__="hydra_plugins", __path__=["ns"])
    module = types.SimpleNamespace(NamespaceOnly=ExternalLauncher)
    original_import = importlib.import_module
    original_walk = pkgutil.walk_packages

    def import_module(name: str) -> Any:
        return {"hydra_plugins": namespace, "hydra_plugins.legacy": module}.get(
            name
        ) or original_import(name)

    def walk_packages(path: Any, **kwargs: Any) -> Any:
        if path is namespace.__path__:
            return [(None, "hydra_plugins.legacy", False)]
        return original_walk(path=path, **kwargs)

    monkeypatch.setattr("hydra.core.plugins.importlib.import_module", import_module)
    monkeypatch.setattr("hydra.core.plugins.pkgutil.walk_packages", walk_packages)
    _install(
        monkeypatch,
        _entry("dup", "ExternalSweeper"),
        _entry("dup", "Missing", module="tests.never_imported_plugin"),
        _entry("alias", "AliasedSweeper"),
    )
    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        Plugins.instance().discover()
    with AuthorizationPolicy(allowed_plugins=["dup"]):
        with raises(HydraException, match="outside the initialized plugin selection"):
            Plugins.instance().discover()
    defining = [f"{HERE}:ExternalSweeper", f"{HERE}:ExternalLauncher"]
    with AuthorizationPolicy(
        allowed_plugins=["alias", f"{HERE}:AliasedSweeper", *defining]
    ):
        found = Plugins.instance().discover()
    assert ExternalSweeper in found and ExternalLauncher in found


def test_defining_name_selector_requires_matching_class(
    loads: list[str], monkeypatch: MonkeyPatch
) -> None:
    class Impostor(ExternalSweeper):
        pass

    Impostor.__module__ = HERE
    Impostor.__qualname__ = "ExternalSweeper"
    impostor_module = types.ModuleType("tests.impostor_plugin")
    setattr(impostor_module, "Impostor", Impostor)
    monkeypatch.setitem(sys.modules, impostor_module.__name__, impostor_module)
    _install(
        monkeypatch,
        _entry("imp", "Impostor", module=impostor_module.__name__),
        _entry("alias", "AliasedSweeper"),
    )
    Plugins.instance().discover()
    with AuthorizationPolicy(allowed_plugins=[f"{HERE}:ExternalSweeper"]):
        sweepers = Plugins.instance().discover(Sweeper)
    assert ExternalSweeper in sweepers
    assert Impostor not in sweepers
