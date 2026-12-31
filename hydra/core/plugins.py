# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import importlib
import inspect
import pkgutil
import re
import sys
import warnings
from collections import defaultdict
from contextvars import ContextVar
from dataclasses import dataclass, field
from timeit import default_timer as timer
from typing import Any, Callable, NoReturn, TypeVar

from omegaconf import DictConfig

from hydra._internal.authorization import (
    _GUIDE,
    LEGACY,
    _AuthorizationBootstrap,
    _bootstrap_required,
    _checks_off_announced,
    _classes_by_name,
    _effective_policy,
    _expand,
    _grant_registration,
    _is_unchecked,
    _reject_in_config_load,
    _shown,
    _warn_legacy,
    _warned,
    _worker_policy,
)
from hydra._internal.execution_policy import _trusted_internal_target
from hydra._internal.installed_plugins import (
    InstalledPlugin,
    ambiguous_names,
    installed_plugins,
    official_plugins,
    quote_all,
    rejected_official_plugins,
    resolve_selectors,
    suggest,
)
from hydra._internal.sources_registry import SourcesRegistry
from hydra.core.singleton import Singleton
from hydra.errors import CompactHydraException, HydraException
from hydra.plugins.completion_plugin import CompletionPlugin
from hydra.plugins.config_source import ConfigSource
from hydra.plugins.launcher import Launcher
from hydra.plugins.plugin import Plugin
from hydra.plugins.search_path_plugin import SearchPathPlugin
from hydra.plugins.sweeper import Sweeper
from hydra.types import HydraContext, TaskFunction
from hydra.utils import instantiate

_P = TypeVar("_P", bound=Plugin)

PLUGIN_TYPES: list[type[Plugin]] = [
    Plugin,
    ConfigSource,
    CompletionPlugin,
    Launcher,
    Sweeper,
    SearchPathPlugin,
]


@dataclass
class ScanStats:
    total_time: float = 0
    total_modules_import_time: float = 0
    modules_import_time: dict[str, float] = field(default_factory=dict)


# Plugin module -> classes that importing it registered for the importing session.
_IMPORT_REGISTRATIONS: dict[str, list[type[Plugin]]] = {}
# The plugin module being imported, and whether the policy accepts what it registers.
_IMPORTING: ContextVar[tuple[str, bool] | None] = ContextVar(
    "hydra_importing_plugin_module", default=None
)
# Plugins that already had their namespace discovery warning in this process.
_NAMESPACE_WARNED: set[str] = set()


class Plugins(metaclass=Singleton):
    @staticmethod
    def instance(*args: Any, **kwargs: Any) -> "Plugins":
        ret = Singleton.instance(Plugins, *args, **kwargs)
        assert isinstance(ret, Plugins)
        return ret

    def __init__(self) -> None:
        self.plugin_type_to_subclass_list: dict[type[Plugin], list[type[Plugin]]] = {}
        self.class_name_to_class: dict[str, type[Plugin]] = {}
        self.stats: ScanStats | None = None
        # The effective policy that external discovery used; None before discovery.
        self._discovery_policy: Any = None
        self._explicit_plugins: list[type[Plugin]] = []
        # Trusted registrations made outside any authorization scope.
        self._baseline_grants: list[type[Plugin]] = []
        # Selector (entry-point name or module:Class) -> loaded class.
        self._selection: dict[str, type[Plugin]] = {}
        # What the default plugin grants stand for; None before discovery.
        self._official: tuple[str, ...] | None = None
        # For the LEGACY warning: what discovery loaded although the default does not
        # grant it, and which of it only needs an upgrade.
        self._ungranted: tuple[str, str] | None = None
        core_plugins = importlib.import_module("hydra._internal.core_plugins")
        self._core_plugins, _ = self._scan_all_plugins([core_plugins])
        for clazz in self._core_plugins:
            self._register(clazz)

    def _ensure_discovered(self) -> None:
        self._current_policy()

    def _current_policy(self) -> Any:
        """Discover once, then refuse policy that needs discovery beyond it."""
        policy = _effective_policy(tuple(self._baseline_grants))
        if self._discovery_policy is None:
            self._initialize()
            # Plugin modules imported by discovery may have registered classes.
            policy = _effective_policy(tuple(self._baseline_grants))
        else:
            self._require_discovered(policy, self._discovery_policy)
        if policy.allowed_plugins is LEGACY and self._ungranted is not None:
            _warn_legacy("allowed_plugins", *self._ungranted)
        return policy

    def _require_discovered(self, policy: Any, discovered: Any) -> None:
        if policy.legacy_plugin_discovery != discovered.legacy_plugin_discovery:
            missing = "a changed legacy_plugin_discovery setting"
        elif (_loads_all(policy) and not _loads_all(discovered)) or (
            _scan_enabled(policy) and not _scan_enabled(discovered)
        ):
            missing = f"allowed_plugins={policy.allowed_plugins!r}"
        else:
            unselected = (
                []
                if _loads_all(policy)
                else [s for s in _selectors(policy) if s not in self._selection]
            )
            if not unselected:
                return
            missing = quote_all(unselected)
        raise HydraException(
            f"Plugin authorization requires discovery outside the initialized "
            f"plugin selection: {missing}. Authorize plugins before Hydra "
            "initializes them."
        )

    def _permitted(self, clazz: type[Plugin], policy: Any) -> bool:
        return (
            _loads_all(policy)
            or any(clazz is c for c in self._core_plugins)
            or any(clazz is self._selection[s] for s in _selectors(policy))
            or any(clazz is c for c in policy.registered_plugins)
        )

    def _require_permitted(self, clazz: type[Plugin], use: str) -> None:
        """Check permission at use time; cached registry presence grants nothing."""
        if any(clazz is c for c in self._core_plugins):
            return
        if not self._permitted(clazz, self._current_policy()):
            _refuse(
                f"{use} requires plugin '{clazz.__module__}.{clazz.__qualname__}'",
                _defining_selector(clazz),
            )

    def _skipped_plugins(self) -> list[InstalledPlugin]:
        """Installed plugins that the active policy skips, for diagnostics."""
        policy = _effective_policy(tuple(self._baseline_grants))
        if _loads_all(policy):
            return []
        selectors = _selectors(policy)
        return [
            plugin
            for plugin in installed_plugins()
            if plugin.identity is not None
            and plugin.name not in selectors
            and plugin.identity not in selectors
        ]

    def _initialize(self) -> None:
        policy = _effective_policy(tuple(self._baseline_grants))
        load_all = _loads_all(policy)
        # Resolve every selector from metadata before importing any candidate.
        installed = installed_plugins()
        self._official = official = official_plugins(installed)
        selected = (
            [plugin for plugin in installed if plugin.identity is not None]
            if load_all
            else resolve_selectors(_selectors(policy), installed, _GUIDE)
        )
        # Issued at the end: a filter may turn a warning into an exception, which must
        # not leave a partly filled registry.
        problems = [
            f"Invalid Hydra plugin entry point {_shown(plugin.name)}: expected "
            f"module:Class, got {_shown(plugin.entry_point.value)}"
            for plugin in installed
            if load_all and plugin.identity is None
        ]
        refused = None if load_all else problems
        top_level: list[Any] = []
        core_plugins = importlib.import_module("hydra._internal.core_plugins")
        top_level.append(core_plugins)

        hydra_plugins = None
        if _scan_enabled(policy):
            try:
                hydra_plugins = importlib.import_module("hydra_plugins")
                top_level.append(hydra_plugins)
            except ImportError:
                # If no plugins are installed the hydra_plugins package does not exist.
                pass

        namespace_plugins: dict[int, type[Plugin]] = {}
        scanned_plugins, self.stats = self._scan_all_plugins(
            modules=top_level,
            namespace_plugins=namespace_plugins,
            load=lambda name: self._import_plugin_module(
                name, refused, lambda: importlib.import_module(name)
            ),
        )
        packages = {
            _top_package(plugin.identity) for plugin in selected if plugin.identity
        }
        ungranted = [
            str(p.identity) for p in selected if p.identity not in official
        ] + [
            package
            for package in map(_top_package, self.stats.modules_import_time)
            if package.startswith("hydra_plugins.") and package not in packages
        ]
        self._ungranted = None
        if ungranted:
            outdated = " ".join(
                sorted(set(rejected_official_plugins(installed).values()))
            )
            self._ungranted = f"Loading plugins ({quote_all(ungranted)})", outdated
        entry_point_plugins: set[int] = set()
        selection: dict[str, type[Plugin]] = {}
        # Names with several metadata identities cannot be selected by name later.
        ambiguous = ambiguous_names(installed)

        def reject(problem: str, cause: Exception | None = None) -> None:
            if not load_all and selector in policy.allowed_plugins:
                raise CompactHydraException(
                    f"{problem}.{suggest(selector, installed)}"
                ) from cause
            # The policy does not name the plugin, so the application can do without it.
            problems.append(problem)
            self._official = tuple(s for s in self._official or () if s != identity)

        for selector, identity, entry_point in selected:
            assert identity is not None
            load_start = timer()
            try:
                clazz = self._import_plugin_module(
                    identity.partition(":")[0], refused, entry_point.load
                )
            except Exception as e:
                reject(
                    f"Error loading Hydra plugin entry point {_shown(selector)}: {e}", e
                )
                continue
            finally:
                load_time = timer() - load_start
                self.stats.total_time += load_time
                self.stats.total_modules_import_time += load_time
                key = f"entry point: {selector}"
                self.stats.modules_import_time[key] = (
                    self.stats.modules_import_time.get(key, 0) + load_time
                )
            if not _is_concrete_plugin_type(clazz):
                reject(
                    f"Hydra plugin entry point {_shown(selector)} is not a "
                    "concrete plugin class"
                )
                continue
            # A name with ':' would look like module:Class, so it is not a selector.
            if selector not in ambiguous and ":" not in selector:
                selection.setdefault(selector, clazz)
            selection.setdefault(identity, clazz)
            scanned_plugins.append(clazz)
            entry_point_plugins.add(id(clazz))

        for clazz in scanned_plugins:
            defining = _defining_selector(clazz)
            if defining is not None:
                selection.setdefault(defining, clazz)
        self._selection = selection
        self._rebuild(scanned_plugins)
        self._discovery_policy = policy

        for problem in problems:
            warnings.warn(problem, UserWarning)
        for name in sorted(
            f"{clazz.__module__}.{clazz.__qualname__}"
            for identity, clazz in namespace_plugins.items()
            if identity not in entry_point_plugins
        ):
            if name in _NAMESPACE_WARNED:
                continue
            warnings.warn(
                f"Hydra plugin '{name}' relies on "
                "deprecated hydra_plugins namespace discovery. Plugin authors "
                "should declare a hydra.plugins entry point for this class. See "
                "https://hydra.cc/docs/upgrades/1.3_to_1.4/plugin_discovery/.",
                FutureWarning,
            )
            _NAMESPACE_WARNED.add(name)
        if hydra_plugins is not None:
            _warn_unenumerable_editable_namespace(
                hydra_plugins.__path__, [plugin.entry_point for plugin in installed]
            )

    def _import_plugin_module(
        self, module: str, refused: list[str] | None, load: Callable[[], Any]
    ) -> Any:
        """Load from a plugin module, and handle the classes that its import registers.

        A checked policy selects plugins one by one, so it does not accept these classes;
        ``refused`` then collects a message for each. Python runs a module once, but
        every session starts without the plugins that earlier sessions registered, so
        repeat what the first import registered.
        """
        if module not in sys.modules:
            # The module will run again, for example after a failed import.
            _IMPORT_REGISTRATIONS.pop(module, None)
        token = _IMPORTING.set((module, refused is None))
        try:
            loaded = load()
            for clazz in tuple(_IMPORT_REGISTRATIONS.get(module, ())):
                if refused is None:
                    self.register(clazz)
                else:
                    refused.append(
                        "Hydra ignored the registration of plugin "
                        f"'{clazz.__module__}.{clazz.__qualname__}', because importing "
                        f"the plugin module '{module}' made it and the active policy "
                        "checks plugins. Plugin authors should declare a hydra.plugins "
                        f"entry point for each class. To use it now, {_PLUGIN_REMEDY}"
                    )
            return loaded
        finally:
            _IMPORTING.reset(token)

    def _rebuild(self, classes: list[type[Plugin]]) -> None:
        # Scheme registrations from an earlier discovery must not survive it.
        SourcesRegistry.instance().types = {}
        self.plugin_type_to_subclass_list = defaultdict(list)
        self.class_name_to_class = {}
        for clazz in classes + self._explicit_plugins:
            self._register(clazz)

    @staticmethod
    def _worker_bootstrap() -> _AuthorizationBootstrap:
        """Passively capture the policy and resolved selection for workers."""
        found = Singleton._instances.get(Plugins)
        plugins = found if isinstance(found, Plugins) else None
        policy = _worker_policy()
        selection = None
        if not _bootstrap_required(policy):
            # The old contract carries no classes, so none need to pickle.
            policy = policy._replace(registered_plugins=())
        elif plugins is not None and not _loads_all(policy):
            selectors = policy.allowed_plugins
            if all(s in plugins._selection for s in selectors):
                selection = tuple((s, plugins._selection[s]) for s in selectors)
        return _AuthorizationBootstrap(
            policy, selection, frozenset(_warned()), _checks_off_announced()
        )

    def _adopt(self, bootstrap: Any) -> None:
        """Use the parent's resolved classes; a worker never re-resolves names."""
        if bootstrap is None or not _bootstrap_required(bootstrap.policy):
            return
        policy = bootstrap.policy
        # Prefer the classes of the active policy: a class from the main script reaches
        # the worker twice, and permission depends on the identity of the class.
        active = _classes_by_name(_effective_policy().registered_plugins)
        self._explicit_plugins = [
            active.get(name, clazz)
            for name, clazz in _classes_by_name(policy.registered_plugins).items()
        ]
        if bootstrap.selection is None:
            return  # Discovered lazily under the installed policy.
        self._selection = dict(bootstrap.selection)
        self._rebuild(self._core_plugins + list(self._selection.values()))
        self.stats = ScanStats()
        self._discovery_policy = policy

    def register(self, clazz: type[Plugin]) -> None:
        """
        Call Plugins.instance().register(MyPlugin) to manually register a plugin class.
        Inside an authorization scope the class is authorized only for that scope.
        """
        _reject_in_config_load("register a plugin")
        if not _is_concrete_plugin_type(clazz):
            raise ValueError("Not a valid Hydra Plugin")
        importing = _IMPORTING.get()
        if importing is not None:
            module, accepted = importing
            recorded = _IMPORT_REGISTRATIONS.setdefault(module, [])
            if not any(clazz is c for c in recorded):
                recorded.append(clazz)
            if not accepted:
                return
            # No plugin was selected, so a later checked policy must not inherit this.
        elif not _grant_registration(clazz):
            granted = _effective_policy(tuple(self._baseline_grants))
            if not any(clazz is c for c in granted.registered_plugins):
                self._baseline_grants.append(clazz)
        if clazz not in self._explicit_plugins:
            self._explicit_plugins.append(clazz)
        self._register(clazz)

    def _register(self, clazz: type[Plugin]) -> None:
        assert _is_concrete_plugin_type(clazz)
        for plugin_type in PLUGIN_TYPES:
            if issubclass(clazz, plugin_type):
                classes = self.plugin_type_to_subclass_list.setdefault(plugin_type, [])
                if clazz not in classes:
                    classes.append(clazz)
        # A class takes a name only when the name leads to it, and never a core name.
        name = f"{clazz.__module__}.{clazz.__qualname__}"
        if _defining_selector(clazz) is not None and (
            not name.startswith("hydra._internal.core_plugins.")
            or any(clazz is c for c in self._core_plugins)
        ):
            self.class_name_to_class[name] = clazz
        if issubclass(clazz, ConfigSource):
            SourcesRegistry.instance().register(clazz)

    def _plugin_class(self, config: DictConfig, expected: type[_P]) -> type[_P]:
        """The registered class that a config names, checked for permission and type."""
        from hydra._internal import utils as internal_utils

        self._ensure_discovered()
        classname = internal_utils._get_cls_name(config, pop=False)
        clazz = self.class_name_to_class.get(classname)
        if clazz is None:
            for plugin in self._skipped_plugins():
                if str(plugin.identity).replace(":", ".") == classname:
                    _refuse(f"The config names plugin '{classname}'", plugin.identity)
            raise RuntimeError(f"Unknown plugin class : {_shown(classname)}")
        self._require_permitted(clazz, f"Instantiating '{classname}'")
        if not issubclass(clazz, expected):
            raise CompactHydraException(
                f"Plugin '{classname}' is not a {expected.__name__}"
            )
        return clazz

    @staticmethod
    def _construct(clazz: type[_P], config: DictConfig) -> _P:
        """Construct a class that _plugin_class() returned, without a lookup by name."""
        with _trusted_internal_target(clazz):
            plugin = instantiate(
                config=config,
                _target_=clazz,
                _execution_whitelist_=f"{clazz.__module__}.{clazz.__qualname__}",
                _recursive_=False,
            )
        if not isinstance(plugin, clazz):
            raise CompactHydraException(
                f"The config of plugin '{clazz.__module__}.{clazz.__qualname__}' did "
                "not create the plugin. Remove _partial_ from it."
            )
        return plugin

    def _instantiate(self, config: DictConfig, expected: type[_P]) -> _P:
        return self._construct(self._plugin_class(config, expected), config)

    def instantiate_sweeper(
        self,
        *,
        hydra_context: HydraContext,
        task_function: TaskFunction,
        config: DictConfig,
    ) -> Sweeper:
        Plugins.check_usage(self)
        if config.hydra.sweeper is None:
            raise RuntimeError("Hydra sweeper is not configured")
        sweeper = self._instantiate(config.hydra.sweeper, Sweeper)
        sweeper.setup(
            hydra_context=hydra_context, task_function=task_function, config=config
        )
        return sweeper

    def instantiate_launcher(
        self,
        hydra_context: HydraContext,
        task_function: TaskFunction,
        config: DictConfig,
    ) -> Launcher:
        Plugins.check_usage(self)
        if config.hydra.launcher is None:
            raise RuntimeError("Hydra launcher is not configured")

        clazz = self._plugin_class(config.hydra.launcher, Launcher)
        if _bootstrap_required(_worker_policy()):
            _require_launcher_support(clazz, hydra_context.authorization_bootstrap)
        launcher = self._construct(clazz, config.hydra.launcher)
        launcher.setup(
            hydra_context=hydra_context, task_function=task_function, config=config
        )
        return launcher

    @staticmethod
    def _scan_all_plugins(
        modules: list[Any],
        *,
        namespace_plugins: dict[int, type[Plugin]] | None = None,
        load: Callable[[str], Any] | None = None,
    ) -> tuple[list[type[Plugin]], ScanStats]:
        stats = ScanStats()
        stats.total_time = timer()

        scanned_plugins: list[type[Plugin]] = []

        for mdl in modules:
            for _, modname, _ in pkgutil.walk_packages(
                path=mdl.__path__, prefix=mdl.__name__ + ".", onerror=lambda x: None
            ):
                try:
                    module_name = modname.rsplit(".", 1)[-1]
                    # If module's name starts with "_", do not load the module.
                    # But if the module's name starts with a "__", then load the
                    # module.
                    if module_name.startswith("_") and not module_name.startswith("__"):
                        continue
                    import_time = timer()

                    with warnings.catch_warnings(record=True) as recorded_warnings:
                        loaded_mod = (load or importlib.import_module)(modname)

                    import_time = timer() - import_time
                    if len(recorded_warnings) > 0:
                        sys.stderr.write(
                            f"[Hydra plugins scanner] : warnings from '{modname}'. Please report to plugin author.\n"
                        )
                        for w in recorded_warnings:
                            warnings.showwarning(
                                message=w.message,
                                category=w.category,
                                filename=w.filename,
                                lineno=w.lineno,
                                file=w.file,
                                line=w.line,
                            )

                    stats.total_modules_import_time += import_time

                    assert modname not in stats.modules_import_time
                    stats.modules_import_time[modname] = import_time

                    if loaded_mod is not None:
                        for name, obj in inspect.getmembers(loaded_mod):
                            if _is_concrete_plugin_type(obj):
                                if (
                                    namespace_plugins is not None
                                    and mdl.__name__ == "hydra_plugins"
                                    and not any(
                                        obj is clazz for clazz in scanned_plugins
                                    )
                                    and not any(obj is clazz for clazz in PLUGIN_TYPES)
                                ):
                                    namespace_plugins[id(obj)] = obj
                                scanned_plugins.append(obj)
                except ImportError as e:
                    warnings.warn(
                        message=f"\n"
                        f"\tError importing '{modname}'.\n"
                        f"\tPlugin is incompatible with this Hydra version or buggy.\n"
                        f"\tRecommended to uninstall or upgrade plugin.\n"
                        f"\t\t{type(e).__name__} : {e}",
                        category=UserWarning,
                    )

        stats.total_time = timer() - stats.total_time
        return scanned_plugins, stats

    def get_stats(self) -> ScanStats | None:
        self._ensure_discovered()
        return self.stats

    def discover(self, plugin_type: type[Plugin] | None = None) -> list[type[Plugin]]:
        """
        :param plugin_type: class of plugin to discover, None for all
        :return: a list of plugins implementing the plugin type (or all if plugin type is None)
        """
        Plugins.check_usage(self)
        policy = self._current_policy()
        if plugin_type is None:
            plugin_type = Plugin
        assert issubclass(plugin_type, Plugin)
        return [
            clazz
            for clazz in self.plugin_type_to_subclass_list.get(plugin_type, [])
            if self._permitted(clazz, policy)
        ]

    @staticmethod
    def check_usage(self_: Any) -> None:
        if not isinstance(self_, Plugins):
            raise ValueError(
                f"Plugins is now a Singleton. usage: Plugins.instance().{inspect.stack()[1][3]}(...)"
            )


_PLUGIN_REMEDY = (
    "authorize its entry-point name or module:Class from trusted code with "
    "AuthorizationPolicy(allowed_plugins=[...]) or on the command line with "
    f"--authorize-plugin. See {_GUIDE}"
)
_LAUNCHER_GUIDE = (
    "https://hydra.cc/docs/advanced/plugins/develop/#launcher-worker-authorization"
)


def _require_launcher_support(clazz: type[Plugin], bootstrap: Any) -> None:
    """Refuse a launcher that would run its jobs without the active policy."""
    name = f"{clazz.__module__}.{clazz.__qualname__}"
    # Read the class before it is constructed: a config can set instance attributes.
    if getattr(clazz, "supports_authorization_bootstrap", False) is not True:
        raise HydraException(
            f"Launcher '{name}' cannot run jobs under the active authorization policy, "
            "because it does not declare support for worker authorization. Upgrade its "
            "package, or select another launcher, for example hydra/launcher=basic. "
            f"See {_LAUNCHER_GUIDE}"
        )
    if bootstrap is None or bootstrap.policy != _worker_policy():
        raise HydraException(
            f"Launcher '{name}' cannot run jobs, because its launch context is missing "
            "the current authorization policy. Create the HydraContext after the policy "
            f"is active, and do not change the policy before the launch. See {_LAUNCHER_GUIDE}"
        )


def _refuse(use: str, identity: str | None) -> NoReturn:
    """Refuse a plugin; say how to upgrade it when that is all it needs."""
    outdated = rejected_official_plugins(installed_plugins()).get(identity or "", "")
    raise CompactHydraException(
        f"{use}, which the active plugin authorization does not select. "
        f"{outdated + ' ' if outdated else ''}To use it, {_PLUGIN_REMEDY}"
    )


def _top_package(name: str) -> str:
    """The first two parts of a module name or module:Class."""
    return ".".join(name.partition(":")[0].split(".")[:2])


def _loads_all(policy: Any) -> bool:
    """LEGACY and the unsafe value load every installed entry point."""
    return _is_unchecked(policy.allowed_plugins)


def _selectors(policy: Any) -> tuple[str, ...]:
    """The selectors that a checked policy grants, with the default grants expanded."""
    return _expand(policy.allowed_plugins)


def _scan_enabled(policy: Any) -> bool:
    """Scan the hydra_plugins namespace for LEGACY or an opt-in, never when checked."""
    setting = policy.legacy_plugin_discovery
    if setting is None:
        return policy.allowed_plugins is LEGACY
    return setting and _loads_all(policy)


def _defining_selector(clazz: type) -> str | None:
    """module:qualname for a class only when that path resolves to the same class."""
    target: Any = sys.modules.get(clazz.__module__)
    for part in clazz.__qualname__.split("."):
        target = getattr(target, part, None)
    return f"{clazz.__module__}:{clazz.__qualname__}" if target is clazz else None


def _is_concrete_plugin_type(obj: Any) -> bool:
    return (
        inspect.isclass(obj) and issubclass(obj, Plugin) and not inspect.isabstract(obj)
    )


def _warn_unenumerable_editable_namespace(path: Any, plugin_entry_points: Any) -> None:
    covered = {
        # Broken metadata has no name.
        re.sub(r"[-_.]+", "_", str(entry_point.dist.name)).lower()
        for entry_point in plugin_entry_points
        if getattr(entry_point, "dist", None) is not None
    }
    for item in path:
        if not (
            item.startswith("__editable__.") and item.endswith(".finder.__path_hook__")
        ):
            continue
        if any(pkgutil.iter_modules([item])):
            continue
        if any(item.startswith(f"__editable__.{name}-") for name in covered):
            continue
        warnings.warn(
            "Hydra could not discover plugins in an editable hydra_plugins "
            "namespace install. Legacy plugins can use "
            "'pip install -e . --config-settings editable_mode=strict'; "
            "plugin authors should migrate to entry points.",
            UserWarning,
        )
        return
