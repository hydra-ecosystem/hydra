# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
import os
import warnings
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from itertools import takewhile
from typing import Any, NamedTuple

from hydra.errors import ConfigCompositionException, HydraException


class _UnsafeDisableAuthorizationChecks:
    """The one value that disables a single category's authorization checks."""

    def __repr__(self) -> str:
        return "UNSAFE_DISABLE_AUTHORIZATION_CHECKS"

    def __reduce__(self) -> Any:
        from hydra._internal import execution_policy

        return (execution_policy._get_unsafe_disable_execution_checks, ())


class _Legacy:
    def __repr__(self) -> str:
        return "LEGACY"

    def __reduce__(self) -> Any:
        return (_get_legacy, ())


def _get_legacy() -> "_Legacy":
    return LEGACY


class _Defaults:
    """Stands for the default permissions of a list until they are used."""

    def __repr__(self) -> str:
        return "<default permissions>"

    def __reduce__(self) -> Any:
        return (_get_defaults, ())


def _get_defaults() -> "_Defaults":
    return _DEFAULTS


UNSAFE_DISABLE_AUTHORIZATION_CHECKS = _UnsafeDisableAuthorizationChecks()
LEGACY = _Legacy()
_DEFAULTS = _Defaults()


class _Replace:
    """An immutable grant list that replaces one inherited category."""

    __slots__ = ("grants",)
    grants: tuple[Any, ...]

    def __init__(self, grants: tuple[Any, ...]) -> None:
        object.__setattr__(self, "grants", grants)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("replace() values are immutable")

    def __reduce__(self) -> Any:
        return (_Replace, (self.grants,))

    def __copy__(self) -> "_Replace":
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> "_Replace":
        return self

    def __repr__(self) -> str:
        return f"replace({list(self.grants)!r})"


def replace(grants: Iterable[str]) -> _Replace:
    """Replace one category's inherited grants instead of adding to them."""
    if isinstance(grants, (str, bytes)) or not isinstance(grants, Iterable):
        raise TypeError("replace() expects a sequence of grant strings")
    captured = tuple(grants)
    for grant in captured:
        if isinstance(grant, _Replace):
            raise TypeError("replace() values cannot be nested")
        if type(grant) is not str:
            raise TypeError(f"Invalid authorization grant {grant!r}: expected a string")
    return _Replace(captured)


class _CommandLineGrant(str):
    """An entry that the user gave on the command line."""


def _origin(entry: str) -> str:
    return "command line" if isinstance(entry, _CommandLineGrant) else "Python"


def _release_rejects_legacy() -> bool:
    from hydra import __version__
    from hydra.version import _parse_version

    return _parse_version(__version__) >= (1, 5)


_DOCS = "https://hydra.cc/docs/advanced"


class _GrantField(NamedTuple):
    """One list of the policy: how its entries are stored, and what messages say."""

    normalize: Callable[[str], str]
    subject: str
    page: str
    defaults: tuple[str, ...] = ()


def _execution_entry(entry: str) -> str:
    from hydra._internal.execution_policy import _validate_execution_whitelist_pattern

    return _validate_execution_whitelist_pattern(entry)


# Combining, workers, the shortcuts, messages and --info authorization loop over
# this table. A new list needs a row, a field in _Delta, and its check.
_GRANT_FIELDS: dict[str, _GrantField] = {
    "allowed_search_path_entries": _GrantField(
        lambda entry: _source_key(entry),
        "config sources that need permission",
        f"{_DOCS}/authorization/#config-sources",
    ),
    "allowed_plugins": _GrantField(
        str,
        "plugins that need permission",
        f"{_DOCS}/authorization/#plugins",
    ),
    "execution_whitelist": _GrantField(
        _execution_entry,
        "Python targets that need permission",
        f"{_DOCS}/execution_whitelist/",
    ),
}


def _is_unlisted(value: Any) -> bool:
    """LEGACY and the unsafe value allow everything; anything else is a list."""
    return value is LEGACY or value is UNSAFE_DISABLE_AUTHORIZATION_CHECKS


def _check_legacy_supported(field: str) -> None:
    if _release_rejects_legacy():
        raise HydraException(
            f"LEGACY is not supported for {field} in this Hydra release. "
            f"See {_GRANT_FIELDS[field].page}"
        )


def _normalize_field(field: str, value: Any) -> Any:
    """Return None (inherit), LEGACY, the unsafe value, a replacement, or grants."""
    if value is None or value is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        return value
    if value is LEGACY:
        _check_legacy_supported(field)
        return value
    grants = value.grants if isinstance(value, _Replace) else value
    if field == "execution_whitelist" and isinstance(grants, str):
        grants = (grants,)
    if isinstance(grants, (str, bytes)) or not isinstance(grants, Iterable):
        raise TypeError(f"Invalid {field}: expected a sequence of strings")
    captured = tuple(grants)
    for grant in captured:
        if type(grant) is not str or grant == "":
            raise TypeError(
                f"Invalid {field} entry {grant!r}: expected a nonempty string"
            )
    # Stored in the form that the check compares; malformed entries fail here.
    captured = tuple(_GRANT_FIELDS[field].normalize(grant) for grant in captured)
    return _Replace(captured) if isinstance(value, _Replace) else captured


def _combine(inherited: Any, value: Any) -> Any:
    if value is None:
        return inherited
    if _is_unlisted(value):
        return value
    if isinstance(value, _Replace):
        return value.grants
    if inherited is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        return inherited
    if inherited is LEGACY:
        inherited = (_DEFAULTS,)
    return tuple(dict.fromkeys(inherited + value))


class _Delta(NamedTuple):
    """The values that one policy sets, or, as _EffectivePolicy, those in effect."""

    allowed_search_path_entries: Any = None
    allowed_plugins: Any = None
    execution_whitelist: Any = None
    legacy_plugin_discovery: bool | None = None
    # Trusted Plugins.register() class grants, only in an effective policy. A
    # replace() of allowed_plugins clears them.
    registered_plugins: tuple[Any, ...] = ()

    def granted(self, field: str) -> Any:
        """LEGACY, the unsafe value, or the entries with the defaults filled in."""
        value = getattr(self, field)
        if _is_unlisted(value):
            return value
        defaults = _GRANT_FIELDS[field].defaults
        return tuple(
            dict.fromkeys(
                entry
                for item in value
                for entry in (defaults if item is _DEFAULTS else (item,))
            )
        )


_EffectivePolicy = _Delta


class _Scope(NamedTuple):
    """One policy that is active in a thread, task or copied context."""

    owner: Any
    # A block holds what it sets. A session or job holds the complete policy.
    values: _Delta
    # Only policy blocks receive trusted registrations; execution-only ones do not.
    receives_registrations: bool = False
    registrations: tuple[Any, ...] = ()


# The scopes of this context, outermost first.
_SCOPES: ContextVar[tuple[_Scope, ...]] = ContextVar("hydra_authorization", default=())
_CONFIG_LOAD_GUARD: ContextVar[int] = ContextVar("hydra_config_load_guard", default=0)


def _default_policy() -> _EffectivePolicy:
    return _every_list((_DEFAULTS,) if _release_rejects_legacy() else LEGACY)


def _apply(policy: _EffectivePolicy, delta: _Delta) -> _EffectivePolicy:
    changes = {
        field: _combine(getattr(policy, field), getattr(delta, field))
        for field in _GRANT_FIELDS
    }
    if delta.legacy_plugin_discovery is not None:
        changes["legacy_plugin_discovery"] = delta.legacy_plugin_discovery
    if isinstance(delta.allowed_plugins, _Replace):
        changes["registered_plugins"] = ()
    return policy._replace(**changes)


def _baseline_grants() -> tuple[Any, ...]:
    """Trusted registrations made outside any scope, without creating Plugins."""
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton

    plugins = Singleton._instances.get(Plugins)
    return tuple(plugins._baseline_grants) if isinstance(plugins, Plugins) else ()


def _has_ended(scope: _Scope) -> bool:
    return isinstance(scope.owner, _Session) and scope.owner.ended


def _effective_policy(registered: tuple[Any, ...] = ()) -> _EffectivePolicy:
    """The policy of this context: the defaults, changed by each scope in order.

    ``registered`` holds the classes that trusted code registered outside any scope.
    """
    policy = _default_policy()._replace(registered_plugins=registered)
    for scope in _SCOPES.get():
        if _has_ended(scope):
            continue
        if isinstance(scope.owner, _Session):
            policy, classes = scope.values, scope.owner.registrations
        else:
            policy, classes = _apply(policy, scope.values), scope.registrations
        policy = policy._replace(registered_plugins=policy.registered_plugins + classes)
    return policy


def _enter(owner: Any, values: _Delta, receives_registrations: bool = False) -> None:
    active = (scope for scope in _SCOPES.get() if not _has_ended(scope))
    _SCOPES.set((*active, _Scope(owner, values, receives_registrations)))


def _leave(owner: Any) -> bool:
    """Remove the innermost scope of the owner, also when others are inside it."""
    scopes = _SCOPES.get()
    for index in reversed(range(len(scopes))):
        if scopes[index].owner is owner:
            _SCOPES.set(scopes[:index] + scopes[index + 1 :])
            return True
    return False


def _registration_scopes() -> tuple[tuple[int, int], ...]:
    """Index and owner of each scope that can receive a registration."""
    return tuple(
        (index, id(scope.owner))
        for index, scope in enumerate(_SCOPES.get())
        if (scope.receives_registrations or isinstance(scope.owner, _Session))
        and not _has_ended(scope)
    )


def _grant_registration(clazz: Any) -> bool:
    """Grant a trusted registration to the innermost block or session, if any."""
    receiving = _registration_scopes()
    if not receiving:
        return False
    index, scopes = receiving[-1][0], _SCOPES.get()
    scope = scopes[index]
    session = scope.owner if isinstance(scope.owner, _Session) else None
    known = scope.registrations if session is None else session.registrations
    if any(c is clazz for c in known):
        return True
    if session is not None:
        session.registrations = (*known, clazz)
    else:
        scope = scope._replace(registrations=(*known, clazz))
        _SCOPES.set((*scopes[:index], scope, *scopes[index + 1 :]))
    return True


@contextmanager
def _config_load_guard() -> Iterator[None]:
    """Mark Hydra-controlled config loading; grant-making entry is rejected."""
    token = _CONFIG_LOAD_GUARD.set(_CONFIG_LOAD_GUARD.get() + 1)
    try:
        yield
    finally:
        _CONFIG_LOAD_GUARD.reset(token)


class AuthorizationLegacyWarning(FutureWarning):
    """A LEGACY authorization category allowed something a checked policy refuses."""


# (field, request) pairs that this invocation already warned about.
_WARNED: set[tuple[str, str]] = set()


def _start_invocation() -> None:
    """Begin a new invocation: warnings may be shown again once."""
    _WARNED.clear()


def _show_request(request: str) -> str:
    """Text from a config is escaped and limited."""
    shown = repr(request)
    return shown if len(shown) <= 200 else f"{shown[:197]}..."


def _permission_message(field: str, requests: Iterable[str], refused: bool) -> str:
    """What asks for permission, and where to read about it; never how to give it."""
    row = _GRANT_FIELDS[field]
    # The fixed start lets users filter the warnings.
    lines = [
        f"Hydra authorization: {row.subject}:",
        *(f"  {_show_request(r)}" for r in requests),
    ]
    verdict = "This is not allowed" if refused else "Hydra 1.5 refuses this"
    return "\n".join([*lines, f"{verdict}. See {row.page}"])


def _report(
    field: str,
    requests: Iterable[str],
    policy: _EffectivePolicy,
    error: type[HydraException] = HydraException,
) -> None:
    """Refuse requests that a list does not allow, or warn once about each."""
    requests = list(dict.fromkeys(requests))
    if getattr(policy, field) is not LEGACY:
        raise error(_permission_message(field, requests, refused=True))
    new = [r for r in requests if (field, r) not in _WARNED]
    if new:
        warnings.warn(
            _permission_message(field, new, refused=False),
            AuthorizationLegacyWarning,
            stacklevel=3,
        )
        # Only now: a filter that turns the warning into an error must raise every time.
        _WARNED.update((field, r) for r in new)


def _describe_policy(policy: _EffectivePolicy) -> str:
    """The text of --info authorization."""
    lines = []
    for field, row in _GRANT_FIELDS.items():
        value = getattr(policy, field)
        state = "checked"
        if _is_unlisted(value):
            state, value = "warns only" if value is LEGACY else "off", ()
        lines.append(f"{field}: {state}")
        entries = [
            (entry, "default" if item is _DEFAULTS else _origin(entry))
            for item in value
            for entry in (row.defaults if item is _DEFAULTS else (item,))
        ]
        if field == "allowed_plugins" and state == "checked":
            entries += [
                (f"{c.__module__}:{c.__qualname__}", "Python")
                for c in policy.registered_plugins
            ]
        lines += [f"  {entry} ({origin})" for entry, origin in entries]
        if state == "checked" and not entries:
            lines.append("  nothing is allowed")
    setting = policy.legacy_plugin_discovery
    lines.append(
        f"legacy_plugin_discovery: {'not set' if setting is None else setting}"
    )
    return "\n".join(lines)


def _policy_scope(authorization: Any) -> Any:
    """Return the context for an explicit authorization= argument."""
    if authorization is None:
        return nullcontext()
    if type(authorization) is not AuthorizationPolicy:
        raise TypeError(
            "authorization must be an AuthorizationPolicy or None, "
            f"got {type(authorization).__name__}"
        )
    return authorization


def _reject_in_config_load(action: str) -> None:
    if _CONFIG_LOAD_GUARD.get():
        raise HydraException(
            f"Cannot {action} while Hydra is loading configuration. Configure "
            "authorization from trusted Python code before composing."
        )


class _Activation:
    """Each entry is a scope of its own, so one object can be reused and nested."""

    _receives_registrations = False

    def __init__(self, delta: _Delta) -> None:
        self._delta = delta

    def __enter__(self) -> Any:
        _reject_in_config_load("activate an authorization policy")
        _enter(self, self._delta, self._receives_registrations)
        return self

    def __exit__(self, *args: Any) -> None:
        _reject_in_config_load("leave an authorization policy")
        if not _leave(self):
            raise RuntimeError(
                "Cannot leave an authorization policy that is not active in this context"
            )


class AuthorizationPolicy(_Activation):
    """Immutable authorization delta, usable as a reusable context manager."""

    _receives_registrations = True

    def __init__(
        self,
        *,
        allowed_search_path_entries: Any = None,
        allowed_plugins: Any = None,
        execution_whitelist: Any = None,
        legacy_plugin_discovery: bool | None = None,
    ) -> None:
        if (
            legacy_plugin_discovery is not None
            and type(legacy_plugin_discovery) is not bool
        ):
            raise TypeError("legacy_plugin_discovery must be None or a bool")
        lists = {
            "allowed_search_path_entries": allowed_search_path_entries,
            "allowed_plugins": allowed_plugins,
            "execution_whitelist": execution_whitelist,
        }
        super().__init__(
            _Delta(
                **{name: _normalize_field(name, v) for name, v in lists.items()},
                legacy_plugin_discovery=legacy_plugin_discovery,
            )
        )

    @classmethod
    def strict(cls) -> "AuthorizationPolicy":
        """Turn on every check of this release. Problems are errors.

        The default permissions stay, and you can add your own around or inside it.
        To allow nothing, use ``replace([])`` for each list. Like any list, it does
        not turn on a check that an enclosing policy turned off with
        UNSAFE_DISABLE_AUTHORIZATION_CHECKS.
        """
        return _policy_from_delta(_every_list(()))

    @classmethod
    def unsafe_disable_all_checks(cls) -> "AuthorizationPolicy":
        """Turn off every check, and load plugins without an entry point.

        A config can then run code. Hydra warns when this first takes effect.
        """
        return _policy_from_delta(_all_checks_off())

    def __enter__(self) -> Any:
        if self._delta == _all_checks_off() and ("", "") not in _WARNED:
            # Before the policy is active: a filter can turn this into an error.
            warnings.warn(
                "All authorization checks of Hydra are off. A config can run code. "
                f"See {_DOCS}/authorization/",
                UserWarning,
                stacklevel=2,
            )
            _WARNED.add(("", ""))
        return super().__enter__()

    def __reduce__(self) -> Any:
        return (_policy_from_delta, (self._delta,))

    def __repr__(self) -> str:
        fields = ", ".join(
            f"{name}={value!r}"
            for name, value in self._delta._asdict().items()
            if value is not None and name != "registered_plugins"
        )
        return f"AuthorizationPolicy({fields})"


def _every_list(value: Any) -> _Delta:
    lists: dict[str, Any] = dict.fromkeys(_GRANT_FIELDS, value)
    return _Delta(**lists)


def _all_checks_off() -> _Delta:
    off = _every_list(UNSAFE_DISABLE_AUTHORIZATION_CHECKS)
    return off._replace(legacy_plugin_discovery=True)


def _policy_from_delta(delta: _Delta) -> AuthorizationPolicy:
    """Rebuild a copied or unpickled policy; activation tokens never travel."""
    for field in _GRANT_FIELDS:
        if getattr(delta, field) is LEGACY:
            _check_legacy_supported(field)  # a pickle can come from Hydra 1.4
    policy = AuthorizationPolicy.__new__(AuthorizationPolicy)
    _Activation.__init__(policy, delta)
    return policy


def _source_key(path: str) -> str:
    """Canonical source URI from its spelling alone; never imports or reads it."""
    if "\0" in path:
        raise ConfigCompositionException(f"Invalid config source {path!r}")
    scheme, sep, body = path.partition("://")
    if not sep:
        scheme, body = "file", path
    if scheme == "file":
        if (
            os.name == "nt"
            and len(body) > 1
            and body[1] == ":"
            and body[2:3] not in ("\\", "/")
        ):
            raise ConfigCompositionException(f"Invalid config source {path!r}")
        return "file://" + os.path.normcase(os.path.abspath(body))
    if scheme in ("pkg", "structured"):
        module = body.replace("/", ".").rstrip(".") if scheme == "pkg" else body
        if module and not all(module.split(".")):
            raise ConfigCompositionException(f"Invalid config source {path!r}")
        return f"{scheme}://{module}"
    return f"{scheme}://{body}"


class _Declaration(NamedTuple):
    """Private trusted-declaration marker attached to a search-path element."""

    uri: str
    kind: str


# Marks an override parsed from the real invocation (CLI or Compose arguments).
_INVOCATION_OVERRIDE = object()
_INVOCATION_MARKER = "_hydra_invocation"
_DECLARATION = "_hydra_source_declaration"


def _declare_source(element: Any, kind: str) -> None:
    """Record a trusted declaration for the element's current URI (internal use)."""
    _reject_in_config_load("declare a config source")
    try:
        uri = _source_key(element.path)
    except ConfigCompositionException:
        return  # A malformed spelling stays undeclared; the gate reports it.
    setattr(element, _DECLARATION, _Declaration(uri, kind))


def _declare_hook_changes(elements: Iterable[Any]) -> None:
    """Declare entries an authorized search-path hook added or changed."""
    _reject_in_config_load("declare a config source")
    for element in elements:
        if not _is_declared(element):
            _declare_source(element, "hook")


def _is_declared(element: Any) -> bool:
    marker = getattr(element, _DECLARATION, None)
    if type(marker) is not _Declaration:
        return False
    try:
        return marker.uri == _source_key(element.path)
    except ConfigCompositionException:
        return False


def _authorize_source(element: Any) -> None:
    """Refuse an undeclared source the current policy does not grant."""
    if _is_declared(element):
        return
    field = "allowed_search_path_entries"
    policy = _effective_policy()
    granted = policy.granted(field)
    if granted is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        return
    if granted is LEGACY:
        _report(field, [element.path], policy)
        return
    key = _source_key(element.path)
    if key in granted:
        if key.startswith("file://"):
            # A lexical match must name the directory the source really opens.
            scheme, sep, body = element.path.partition("://")
            spelled = os.path.realpath(body if sep else element.path)
            if spelled != os.path.realpath(key[len("file://") :]):
                raise ConfigCompositionException(
                    f"Config source '{element.path}' (provider={element.provider}) "
                    "resolves outside the granted location; spell it without '..' "
                    "after a symbolic link."
                )
        return
    _report(field, [element.path], policy, ConfigCompositionException)


class _AuthorizationBootstrap(NamedTuple):
    """Trusted policy a launcher carries to its workers, separate from job config."""

    policy: _EffectivePolicy
    # Selector -> class resolved in the parent; None means the worker discovers.
    selection: tuple[tuple[str, Any], ...] | None


def _checks_anything(policy: _EffectivePolicy) -> bool:
    return policy.legacy_plugin_discovery is False or any(
        getattr(policy, field) is not LEGACY for field in _GRANT_FIELDS
    )


def _resolved(policy: _EffectivePolicy) -> _EffectivePolicy:
    """A policy for another process, with the default permissions of this one."""
    lists = {field: policy.granted(field) for field in _GRANT_FIELDS}
    return policy._replace(**lists)


@contextmanager
def authorization_worker_context(bootstrap: Any) -> Iterator[None]:
    """
    Install the parent's authorization policy before a worker restores Hydra state.

    Enter it around each job, before Singleton.set_state(), discovery, sweep
    composition and logging setup. On exit the worker's previous policy, singleton
    instances and resolvers are restored, so a reused worker keeps no job state.
    """
    from omegaconf.basecontainer import BaseContainer

    from hydra.core.singleton import Singleton

    _reject_in_config_load("start a job")
    instances, resolvers = Singleton._instances, BaseContainer._resolvers

    def restore() -> None:
        Singleton._instances, BaseContainer._resolvers = instances, resolvers

    active = _effective_policy(_baseline_grants())
    session = _Session(active if bootstrap is None else bootstrap.policy, restore)
    try:
        yield
    finally:
        session.close()


def _class_names(classes: Iterable[Any]) -> set[tuple[str, str]]:
    """Name classes for a comparison between processes.

    A class of the main script reaches a worker as a copy, and a multiprocessing worker
    imports that script under another name.
    """
    return {
        (c.__module__.replace("__mp_main__", "__main__"), c.__qualname__)
        for c in classes
    }


def _check_restored_bootstrap(bootstrap: Any) -> None:
    """Refuse a restricted singleton snapshot whose policy is not installed."""
    if bootstrap is None or not _checks_anything(bootstrap.policy):
        return
    active, expected = _effective_policy(_baseline_grants()), bootstrap.policy
    if _comparable(active) != _comparable(expected) or _class_names(
        active.registered_plugins
    ) != _class_names(expected.registered_plugins):
        raise HydraException(
            "Restoring Hydra state for a restricted authorization policy requires "
            "the launcher to enter authorization_worker_context() first"
        )


def _comparable(policy: _EffectivePolicy) -> tuple[Any, ...]:
    """What two policies must share to be the same: all but registered classes."""
    lists = (policy.granted(field) for field in _GRANT_FIELDS)
    return (*lists, policy.legacy_plugin_discovery)


def _snapshot_singletons(*kinds: type) -> list[tuple[type, Any, dict[str, Any]]]:
    """Capture Hydra-owned registry state for _restore_singletons()."""
    from hydra._internal.sources_registry import SourcesRegistry
    from hydra.core.global_hydra import GlobalHydra
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton

    snapshots: list[tuple[type, Any, dict[str, Any]]] = []
    for kind in kinds:
        instance = Singleton._instances.get(kind)
        state: dict[str, Any] = {}
        if instance is not None:
            if isinstance(instance, GlobalHydra):
                state = {"hydra": instance.hydra, "_session": instance._session}
            elif isinstance(instance, Plugins):
                state = {
                    "plugin_type_to_subclass_list": {
                        key: list(classes)
                        for key, classes in instance.plugin_type_to_subclass_list.items()
                    },
                    "class_name_to_class": dict(instance.class_name_to_class),
                    "stats": instance.stats,
                    "_discovery_policy": instance._discovery_policy,
                    "_explicit_plugins": list(instance._explicit_plugins),
                    "_baseline_grants": list(instance._baseline_grants),
                    "_selection": dict(instance._selection),
                }
            elif isinstance(instance, SourcesRegistry):
                state = {"types": dict(instance.types)}
        snapshots.append((kind, instance, state))
    return snapshots


def _restore_singletons(snapshots: list[tuple[type, Any, dict[str, Any]]]) -> None:
    from hydra.core.singleton import Singleton

    for kind, instance, state in snapshots:
        if instance is None:
            Singleton._instances.pop(kind, None)
        else:
            instance.__dict__.update(state)
            Singleton._instances[kind] = instance


class _Session:
    """The scope of hydra.main(), an initializer or a job.

    All contexts that copied the scope share this object, so its end counts in all.
    """

    closes_on_clear = False

    def __init__(self, policy: _EffectivePolicy, restore: Callable[[], None]) -> None:
        # Classes that trusted code registered in the session, outside any block.
        self.registrations: tuple[Any, ...] = ()
        self.ended = False
        self._policy = policy
        self._restore = restore
        _enter(self, policy)

    @contextmanager
    def active(self) -> Iterator[None]:
        """Apply the policy below the scopes of a context that does not have it."""
        scopes = _SCOPES.get()
        if self.ended or any(scope.owner is self for scope in scopes):
            yield
            return
        token = _SCOPES.set((_Scope(self, self._policy), *scopes))
        try:
            yield
        finally:
            _SCOPES.reset(token)

    def close(self, restore: bool = True) -> None:
        owners = [scope.owner for scope in _SCOPES.get()]
        if self in owners:
            # A session that was left open inside this one ends with it. A running
            # job keeps its scope, and what is inside the job ends with the job.
            inside = owners[owners.index(self) + 1 :]
            sessions = [owner for owner in inside if isinstance(owner, _Session)]
            for session in reversed(
                list(takewhile(lambda session: session.closes_on_clear, sessions))
            ):
                session.close(restore)
        _leave(self)
        if not self.ended:
            self.ended = True
            if restore:
                self._restore()


def _current_session() -> _Session | None:
    owners = [scope.owner for scope in _SCOPES.get()]
    return next(
        (o for o in reversed(owners) if isinstance(o, _Session) and not o.ended), None
    )


def _end_replaced_sessions(instances: Any) -> None:
    """End an initializer session whose GlobalHydra is replaced, as clear() does."""
    from hydra.core.global_hydra import GlobalHydra
    from hydra.core.singleton import Singleton

    new = instances.get(GlobalHydra)
    if isinstance(new, GlobalHydra) and new.is_initialized():
        return
    # Another thread can have opened the session of the replaced GlobalHydra.
    replaced = Singleton._instances.get(GlobalHydra)
    sessions = [getattr(replaced, "_session", None), _current_session()]
    while sessions:
        session = sessions.pop()
        if session is not None and session.closes_on_clear and not session.ended:
            _reject_in_config_load("replace GlobalHydra")
            session.close(restore=False)
            sessions.append(_current_session())


class _InitializationSession(_Session):
    """The session of hydra.main() or an initializer; a ``with`` block around its start.

    hydra.main() passes closes_on_clear=False: a task that clears GlobalHydra must
    not end the invocation's session or its plugins while other jobs still run.
    """

    def __init__(self, closes_on_clear: bool = True) -> None:
        from hydra._internal.sources_registry import SourcesRegistry
        from hydra.core.global_hydra import GlobalHydra
        from hydra.core.plugins import Plugins
        from hydra.core.singleton import Singleton

        _reject_in_config_load("start an initializer")
        global_hydra = Singleton._instances.get(GlobalHydra)
        if isinstance(global_hydra, GlobalHydra) and global_hydra.is_initialized():
            raise ValueError(
                "GlobalHydra is already initialized, call "
                "GlobalHydra.instance().clear() if you want to re-initialize"
            )
        _end_replaced_sessions(Singleton._instances)
        policy = _effective_policy(_baseline_grants())
        warned = frozenset(_WARNED)
        _start_invocation()
        snapshots = _snapshot_singletons(GlobalHydra, Plugins, SourcesRegistry)
        plugins = Singleton._instances.get(Plugins)
        discovered = getattr(plugins, "_discovery_policy", None)
        if discovered is not None and (
            policy.allowed_plugins != discovered.allowed_plugins
            or policy.legacy_plugin_discovery != discovered.legacy_plugin_discovery
        ):
            # A new session discovers plugins under its own policy; closing restores.
            plugins._discovery_policy = None  # type: ignore[union-attr]

        def restore() -> None:
            _restore_singletons(snapshots)
            _WARNED.clear()
            _WARNED.update(warned)

        super().__init__(policy, restore)
        self._closes_on_clear = closes_on_clear

    def __enter__(self) -> "_InitializationSession":
        from hydra.core.global_hydra import GlobalHydra

        GlobalHydra.instance()._session = self
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        # Not before it has started: until then GlobalHydra is not initialized.
        self.closes_on_clear = self._closes_on_clear
        if exc_type is not None:
            self.close()
