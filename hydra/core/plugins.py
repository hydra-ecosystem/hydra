# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import importlib
import importlib.util
import inspect
import pkgutil
import re
import sys
import warnings
from collections import defaultdict
from contextvars import ContextVar
from dataclasses import dataclass, field
from difflib import get_close_matches
from importlib.metadata import EntryPoint
from timeit import default_timer as timer
from typing import Any, Callable

from omegaconf import DictConfig

from hydra._internal.authorization import (
    _CONFIG_LOAD_GUARD,
    _GRANT_FIELDS,
    LEGACY,
    _AuthorizationBootstrap,
    _checks_anything,
    _class_names,
    _comparable,
    _effective_policy,
    _grant_registration,
    _is_unlisted,
    _permission_message,
    _registration_scopes,
    _reject_in_config_load,
    _report,
    _resolved,
)
from hydra._internal.execution_policy import _trusted_internal_target
from hydra._internal.installed_plugins import (
    InstalledPlugin,
    entry_identity,
    installed_plugins,
    official_plugins,
)
from hydra._internal.sources_registry import SourcesRegistry
from hydra.core.singleton import Singleton
from hydra.errors import HydraException
from hydra.plugins.completion_plugin import CompletionPlugin
from hydra.plugins.config_source import ConfigSource
from hydra.plugins.launcher import Launcher
from hydra.plugins.plugin import Plugin
from hydra.plugins.search_path_plugin import SearchPathPlugin
from hydra.plugins.sweeper import Sweeper
from hydra.types import HydraContext, TaskFunction
from hydra.utils import instantiate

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
# The plugin module being imported, and the registration scopes around its import.
_IMPORTING: ContextVar[tuple[str, tuple[Any, ...]] | None] = ContextVar(
    "hydra_importing_plugin_module", default=None
)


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
        # Selector (entry-point name or module:attribute) -> loaded class.
        self._selection: dict[str, type[Plugin]] = {}
        # Selected without an explicit permission, but its import failed.
        self._unavailable: set[str] = set()
        core_plugins = importlib.import_module("hydra._internal.core_plugins")
        self._core_plugins = self._scan_all_plugins([core_plugins])[0]
        for clazz in self._core_plugins:
            self._register(clazz)

    def _ensure_discovered(self) -> None:
        self._current_policy()

    def _current_policy(self) -> Any:
        """Discover once, then refuse policy that needs discovery beyond it."""
        policy = _effective_policy(tuple(self._baseline_grants))
        discovered = self._discovery_policy
        if discovered is None:
            self._initialize()
            # Plugin modules imported by discovery may have registered classes.
            return _effective_policy(tuple(self._baseline_grants))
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
                else [
                    s
                    for s in policy.granted("allowed_plugins")
                    if s not in self._selection and s not in self._unavailable
                ]
            )
            if not unselected:
                return policy
            missing = ", ".join(repr(s) for s in unselected)
        raise HydraException(
            f"Plugin authorization requires discovery outside the initialized "
            f"plugin selection: {missing}. Authorize plugins before Hydra "
            "initializes them."
        )

    def _permitted(self, clazz: type[Plugin], policy: Any) -> bool:
        return (
            _loads_all(policy)
            or any(clazz is c for c in self._core_plugins)
            or any(
                clazz is self._selection.get(s)
                for s in policy.granted("allowed_plugins")
            )
            or any(clazz is c for c in policy.registered_plugins)
        )

    def _require_permitted(self, clazz: type[Plugin], use: str) -> None:
        """Check permission at use time; cached registry presence grants nothing."""
        if any(clazz is c for c in self._core_plugins):
            return
        if not self._permitted(clazz, self._current_policy()):
            plugin = f"{clazz.__module__}:{clazz.__qualname__}"
            message = _permission_message("allowed_plugins", [plugin], refused=True)
            raise HydraException(f"{use}:\n{message}")

    def _unauthorized_entry_points(self) -> list[str]:
        """Names of installed entry points the active policy skips, for diagnostics."""
        policy = _effective_policy(tuple(self._baseline_grants))
        if _loads_all(policy):
            return []
        granted = policy.granted("allowed_plugins")
        return sorted(
            {
                plugin.describe()
                for plugin in installed_plugins()
                if plugin.name not in granted and plugin.identity not in granted
            }
        )

    def _initialize(self) -> None:
        policy = _effective_policy(tuple(self._baseline_grants))
        load_all = _loads_all(policy)
        installed = installed_plugins()
        if policy.allowed_plugins is LEGACY:
            official = official_plugins()
            requests = [p.describe() for p in installed if p.identity not in official]
            if not installed and _scan_enabled(policy) and _has_plugin_namespace():
                requests = ["hydra_plugins"]
            if requests:
                _report("allowed_plugins", sorted(requests), policy)
        # Resolve every selector from metadata before importing any candidate.
        selected = (
            [(plugin.name, plugin.entry_point) for plugin in installed]
            if load_all
            else _resolve_selectors(policy.granted("allowed_plugins"), installed)
        )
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
                name, lambda: importlib.import_module(name)
            ),
        )
        entry_point_plugins: set[int] = set()
        selection: dict[str, type[Plugin]] = {}
        self._unavailable = set()
        # A broken plugin stops Hydra only when the policy names it.
        named: Any = () if load_all else policy.allowed_plugins
        named = {*named, *(p.identity for p in installed if p.name in named)}
        optional = set(official_plugins()) - named
        # Names with several metadata identities cannot be selected by name later.
        ambiguous = {
            name
            for name, candidates in _group_by_name(installed).items()
            if load_all and len(candidates) > 1
        }
        for selector, entry_point in selected:
            load_start = timer()
            try:
                clazz = self._import_plugin_module(
                    _entry_identity(entry_point).partition(":")[0], entry_point.load
                )
            except Exception as e:
                message = f"Error loading Hydra plugin entry point '{selector}': {e}"
                if not load_all and selector not in optional:
                    raise HydraException(message) from e
                warnings.warn(message, UserWarning)
                self._unavailable.add(_entry_identity(entry_point))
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
                message = (
                    f"Hydra plugin entry point '{selector}' is not a "
                    "concrete plugin class"
                )
                if not load_all and selector not in optional:
                    raise HydraException(message)
                warnings.warn(message, UserWarning)
                self._unavailable.add(_entry_identity(entry_point))
                continue
            identity = entry_identity(entry_point)
            if load_all and identity:
                selection[identity] = clazz
            # A name with a colon can look like the class of another plugin.
            if not load_all or ":" not in selector:
                selection[selector] = clazz
            scanned_plugins.append(clazz)
            entry_point_plugins.add(id(clazz))

        for clazz in sorted(
            (
                clazz
                for identity, clazz in namespace_plugins.items()
                if identity not in entry_point_plugins
            ),
            key=lambda cls: f"{cls.__module__}.{cls.__qualname__}",
        ):
            warnings.warn(
                f"Hydra plugin '{clazz.__module__}.{clazz.__qualname__}' relies on "
                "deprecated hydra_plugins namespace discovery. Plugin authors "
                "should declare a hydra.plugins entry point for this class. See "
                "https://hydra.cc/docs/upgrades/1.3_to_1.4/plugin_discovery/.",
                FutureWarning,
            )

        if hydra_plugins is not None:
            _warn_unenumerable_editable_namespace(
                hydra_plugins.__path__, [plugin.entry_point for plugin in installed]
            )
        for clazz in scanned_plugins:
            defining = _defining_selector(clazz)
            if defining is not None:
                selection.setdefault(defining, clazz)
        self._selection = {k: v for k, v in selection.items() if k not in ambiguous}
        self._rebuild(scanned_plugins)
        self._discovery_policy = policy

    def _import_plugin_module(self, module: str, load: Callable[[], Any]) -> Any:
        """Load from a plugin module, keeping the classes its import registers.

        Python runs a module once, but every session starts without the plugins that
        earlier sessions registered, so repeat what the first import registered.
        """
        if module not in sys.modules:
            # The module will run again, for example after a failed import.
            _IMPORT_REGISTRATIONS.pop(module, None)
        token = _IMPORTING.set((module, _registration_scopes()))
        try:
            loaded = load()
            for clazz in tuple(_IMPORT_REGISTRATIONS.get(module, ())):
                self.register(clazz)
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
        baseline = tuple(plugins._baseline_grants) if plugins is not None else ()
        policy = _effective_policy(baseline)
        if not _checks_anything(policy):
            # The old contract carries no classes, so none need to pickle.
            return _AuthorizationBootstrap(policy._replace(registered_plugins=()), None)
        selection = None
        if plugins is not None and not _loads_all(policy):
            granted = policy.granted("allowed_plugins")
            found = plugins._selection
            if all(s in found or s in plugins._unavailable for s in granted):
                selection = tuple((s, found[s]) for s in granted if s in found)
        return _AuthorizationBootstrap(_resolved(policy), selection)

    def _adopt(self, bootstrap: Any) -> None:
        """Use the parent's resolved classes; a worker never re-resolves names."""
        if bootstrap is None or not _checks_anything(bootstrap.policy):
            return
        # A class of the main script can arrive as two copies; use the permitted one.
        policy = _effective_policy(tuple(self._baseline_grants))
        self._explicit_plugins = list(policy.registered_plugins)
        if bootstrap.selection is None:
            return  # Discovered lazily under the installed policy.
        self._selection = dict(bootstrap.selection)
        granted = policy.granted("allowed_plugins")
        self._unavailable = set(granted).difference(self._selection)
        self._rebuild(self._core_plugins + list(self._selection.values()))
        self.stats = ScanStats()
        self._discovery_policy = policy

    def register(self, clazz: type[Plugin]) -> None:
        """
        Call Plugins.instance().register(MyPlugin) to manually register a plugin class.
        Inside an authorization scope the class is authorized only for that scope.
        """
        loading = bool(_CONFIG_LOAD_GUARD.get())
        if _checks_anything(_effective_policy()):
            _reject_in_config_load("register a plugin")
        if not _is_concrete_plugin_type(clazz):
            raise ValueError("Not a valid Hydra Plugin")
        # A narrower scope that the module entered itself ends its registrations.
        module, scopes = _IMPORTING.get() or (None, None)
        importing = module is not None and scopes == _registration_scopes()
        if module is not None and importing:
            recorded = _IMPORT_REGISTRATIONS.setdefault(module, [])
            if not any(clazz is c for c in recorded):
                recorded.append(clazz)
        if clazz not in self._explicit_plugins:
            self._explicit_plugins.append(clazz)
        if (importing or loading) and _loads_all(_effective_policy()):
            # No plugin was selected, so a later checked policy must not inherit this.
            pass
        elif not _grant_registration(clazz):
            if not any(clazz is c for c in self._baseline_grants):
                self._baseline_grants.append(clazz)
        self._register(clazz)

    def _register(self, clazz: type[Plugin]) -> None:
        assert _is_concrete_plugin_type(clazz)
        for plugin_type in PLUGIN_TYPES:
            if issubclass(clazz, plugin_type):
                classes = self.plugin_type_to_subclass_list.setdefault(plugin_type, [])
                if clazz not in classes:
                    classes.append(clazz)
        name = f"{clazz.__module__}.{clazz.__name__}"
        self.class_name_to_class[name] = clazz
        if issubclass(clazz, ConfigSource):
            SourcesRegistry.instance().register(clazz)

    def _instantiate(
        self, config: DictConfig, plugin_type: type[Plugin] = Plugin
    ) -> Plugin:
        from hydra._internal import utils as internal_utils

        self._ensure_discovered()
        classname = internal_utils._get_cls_name(config, pop=False)
        try:
            if classname is None:
                raise ImportError("class not configured")

            if classname not in self.class_name_to_class.keys():
                raise RuntimeError(f"Unknown plugin class : '{classname}'")
            clazz = self.class_name_to_class[classname]
        except ImportError as e:
            raise ImportError(
                f"Could not instantiate plugin {classname} : {str(e)}\n\n\tIS THE PLUGIN INSTALLED?\n\n"
            )
        self._require_permitted(clazz, f"Instantiating '{classname}'")
        if not issubclass(clazz, plugin_type):
            raise HydraException(f"'{classname}' is not a {plugin_type.__name__}")

        with _trusted_internal_target(classname):
            plugin = instantiate(
                config=config,
                _target_=clazz,
                _execution_whitelist_=classname,
                _recursive_=False,
            )
        assert isinstance(plugin, Plugin)
        return plugin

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
        assert isinstance(sweeper, Sweeper)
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

        launcher = self._instantiate(config.hydra.launcher, Launcher)
        assert isinstance(launcher, Launcher)
        policy = self._current_policy()
        if _checks_anything(policy):
            bootstrap = hydra_context.authorization_bootstrap
            if not launcher.supports_authorization_bootstrap:
                problem = f"launcher '{type(launcher).__name__}' does not declare it"
            elif (
                bootstrap is None
                or _comparable(bootstrap.policy) != _comparable(policy)
                or _class_names(bootstrap.policy.registered_plugins)
                != _class_names(policy.registered_plugins)
            ):
                problem = "the launch context is missing the current policy"
            else:
                problem = None
            if problem is not None:
                raise HydraException(
                    "The active authorization policy requires launcher support for "
                    f"worker authorization bootstrap, but {problem}. See {_LAUNCHER_GUIDE}"
                )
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


_LAUNCHER_GUIDE = (
    "https://hydra.cc/docs/advanced/plugins/develop/#launcher-worker-authorization"
)


def _has_plugin_namespace() -> bool:
    """Whether a hydra_plugins package exists, without importing it."""
    try:
        return importlib.util.find_spec("hydra_plugins") is not None
    except ValueError:  # Already imported without a spec.
        return True


def _loads_all(policy: Any) -> bool:
    """LEGACY and the unsafe value load every installed entry point."""
    return _is_unlisted(policy.allowed_plugins)


def _scan_enabled(policy: Any) -> bool:
    """Scan the hydra_plugins namespace only for LEGACY or an explicit opt-in."""
    setting = policy.legacy_plugin_discovery
    if setting is True and not _loads_all(policy):
        raise HydraException(
            "legacy_plugin_discovery=True requires allowed_plugins=LEGACY or "
            "UNSAFE_DISABLE_AUTHORIZATION_CHECKS"
        )
    return policy.allowed_plugins is LEGACY if setting is None else setting


def _defining_selector(clazz: type) -> str | None:
    """module:qualname for a class only when that path resolves to the same class."""
    target: Any = sys.modules.get(clazz.__module__)
    for part in clazz.__qualname__.split("."):
        target = getattr(target, part, None)
    return f"{clazz.__module__}:{clazz.__qualname__}" if target is clazz else None


def _entry_identity(entry_point: Any) -> str:
    return entry_identity(entry_point) or entry_point.name


def _group_by_name(
    installed: list[InstalledPlugin],
) -> dict[str, dict[str, Any]]:
    """Group entry points by name and module:attribute identity, without loading."""
    by_name: dict[str, dict[str, Any]] = {}
    for plugin in installed:
        by_name.setdefault(plugin.name, {}).setdefault(
            plugin.identity or plugin.name, plugin.entry_point
        )
    return by_name


def _resolve_selectors(
    selectors: Any, installed: list[InstalledPlugin]
) -> list[tuple[str, EntryPoint]]:
    """Map selectors to entry points from metadata alone, without loading any."""
    by_name = _group_by_name(installed)
    identities = {plugin.identity for plugin in installed}
    resolved: list[tuple[str, EntryPoint]] = []
    for selector in selectors:
        if ":" in selector:
            # A package chooses the names of its entry points, also this text.
            if selector in by_name and selector not in identities:
                found = ", ".join(sorted(by_name[selector]))
                raise HydraException(
                    f"Ambiguous Hydra plugin '{selector}': it is a class, and the name "
                    f"of the entry point for {found}. Select the class of the plugin. "
                    f"See {_GRANT_FIELDS['allowed_plugins'].page}"
                )
            module, _, attr = selector.partition(":")
            parts = module.split(".") + attr.split(".")
            if not all(part.isidentifier() for part in parts):
                raise HydraException(
                    f"Invalid plugin selector '{selector}': expected an entry-point "
                    "name or module:attribute"
                )
            resolved.append((selector, EntryPoint(selector, selector, "hydra.plugins")))
            continue
        candidates = by_name.get(selector, {})
        if len(candidates) != 1:
            if candidates:
                problem = f"Ambiguous Hydra plugin '{selector}'"
                hint = f"It can be: {', '.join(sorted(candidates))}"
            else:
                problem = f"Unknown Hydra plugin '{selector}'"
                close = get_close_matches(selector, by_name, n=1)
                hint = f"Did you mean '{close[0]}'? " if close else ""
                hint += f"Installed plugins: {', '.join(sorted(by_name)) or 'none'}"
            page = _GRANT_FIELDS["allowed_plugins"].page
            raise HydraException(f"{problem}. {hint}. See {page}")
        resolved.append((selector, *candidates.values()))
    return resolved


def _is_concrete_plugin_type(obj: Any) -> bool:
    return (
        inspect.isclass(obj) and issubclass(obj, Plugin) and not inspect.isabstract(obj)
    )


def _warn_unenumerable_editable_namespace(path: Any, plugin_entry_points: Any) -> None:
    covered = {
        re.sub(r"[-_.]+", "_", entry_point.dist.name).lower()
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
