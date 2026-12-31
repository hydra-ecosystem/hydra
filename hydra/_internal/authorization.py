# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
import itertools
import os
import re
import shlex
import subprocess  # nosec B404: only quotes an argument for Windows
import threading
import warnings
from collections import namedtuple
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import partial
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


UNSAFE_DISABLE_AUTHORIZATION_CHECKS = _UnsafeDisableAuthorizationChecks()
LEGACY = _Legacy()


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
    if isinstance(grants, (str, bytes, Mapping)) or not isinstance(grants, Iterable):
        raise TypeError("replace() expects a sequence of grant strings")
    captured = tuple(grants)
    for grant in captured:
        if isinstance(grant, _Replace):
            raise TypeError("replace() values cannot be nested")
        if type(grant) is not str:
            raise TypeError(f"Invalid authorization grant {grant!r}: expected a string")
    return _Replace(captured)


def _release_rejects_legacy() -> bool:
    from hydra import __version__
    from hydra.version import _parse_version

    return _parse_version(__version__) >= (1, 5)


def _check_legacy_supported(field: str) -> None:
    if _release_rejects_legacy():
        raise HydraException(
            f"LEGACY is not supported for {field} in this Hydra release; "
            "pass explicit grants or UNSAFE_DISABLE_AUTHORIZATION_CHECKS"
        )


class _DefaultGrants:
    """A private grant that stands for everything a category allows by default.

    It is an ordinary element of a grant tuple. It enters a tuple only with the release
    default and when a list follows LEGACY. A policy never holds one, so replace() drops
    it and a user cannot write it.
    """

    __slots__ = ("name", "expand")

    def __init__(self, name: str, expand: Callable[[], tuple[str, ...]]) -> None:
        self.name = name
        self.expand = expand

    def __repr__(self) -> str:
        return self.name

    def __reduce__(self) -> str:
        return self.name


def _official_plugins() -> tuple[str, ...]:
    """Selectors of the installed official plugins, as plugin discovery found them."""
    from hydra._internal.installed_plugins import installed_plugins, official_plugins
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton

    plugins = Singleton._instances.get(Plugins)
    if isinstance(plugins, Plugins) and plugins._official is not None:
        return plugins._official
    return official_plugins(installed_plugins())


_OFFICIAL_PLUGINS = _DefaultGrants("_OFFICIAL_PLUGINS", _official_plugins)


def _plain_grant(field: str, entry: Any) -> str:
    if type(entry) is not str or entry == "":
        raise TypeError(f"Invalid {field} entry {entry!r}: expected a nonempty string")
    return entry


def _source_grant(field: str, entry: Any) -> str:
    # Canonical keys anchored at capture; malformed grants fail here.
    from hydra._internal.utils import (
        detect_calling_file_of_policy,
        resolve_config_source,
    )

    name = f"{field} entry {_shown(_plain_grant(field, entry))}"
    relative = entry.startswith("caller://")
    calling_file = detect_calling_file_of_policy() if relative else None
    return _source_key(resolve_config_source(name, entry, calling_file, None))


def _execution_grant(field: str, entry: Any) -> str:
    from hydra._internal.execution_policy import _validate_execution_whitelist_pattern

    return _validate_execution_whitelist_pattern(entry)


class _GrantField(NamedTuple):
    # Checks one entry of a list and returns its canonical form.
    normalize: Callable[[str, Any], str]
    default_grants: tuple[_DefaultGrants, ...] = ()
    # Whether a plain string is accepted as a list of one entry.
    accepts_string: bool = False
    # Whether a grant can be a pattern such as "package.*".
    has_patterns: bool = False


# The only list of the grant fields. Every other place loops over it.
_GRANT_FIELDS: dict[str, _GrantField] = {
    "allowed_search_path_entries": _GrantField(_source_grant),
    "allowed_plugins": _GrantField(_plain_grant, (_OFFICIAL_PLUGINS,)),
    "execution_whitelist": _GrantField(
        _execution_grant, accepts_string=True, has_patterns=True
    ),
}
# Settings are None (inherit), True or False.
_SETTINGS = ("legacy_plugin_discovery", "authorize_from_overrides")
_POLICY_FIELDS = (*_GRANT_FIELDS, *_SETTINGS)


def _is_unchecked(value: Any) -> bool:
    return value is LEGACY or value is UNSAFE_DISABLE_AUTHORIZATION_CHECKS


def _normalize_field(name: str, value: Any) -> Any:
    """Return None (inherit), LEGACY, the unsafe value, a replacement, or grants."""
    if value is None or value is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        return value
    if value is LEGACY:
        _check_legacy_supported(name)
        return value
    field = _GRANT_FIELDS[name]
    entries = value.grants if isinstance(value, _Replace) else value
    if field.accepts_string and isinstance(entries, str):
        entries = (entries,)
    if isinstance(entries, (str, bytes, Mapping)) or not isinstance(entries, Iterable):
        raise TypeError(f"Invalid {name}: expected a sequence of strings")
    grants = tuple(field.normalize(name, entry) for entry in entries)
    return _Replace(grants) if isinstance(value, _Replace) else grants


def _combine(name: str, inherited: Any, value: Any) -> Any:
    if value is None:
        return inherited
    if _is_unchecked(value):
        return value
    if isinstance(value, _Replace):
        return value.grants
    if inherited is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        return inherited
    if inherited is LEGACY:
        inherited = _GRANT_FIELDS[name].default_grants
    return tuple(dict.fromkeys(inherited + value))


# What one policy changes. None inherits.
_Delta = namedtuple("_Delta", (*_POLICY_FIELDS,))
# The combined policy. registered_plugins holds the classes that trusted code passed to
# Plugins.register(); replace() of allowed_plugins clears them.
_EffectivePolicy = namedtuple(
    "_EffectivePolicy", (*_POLICY_FIELDS, "registered_plugins"), defaults=[()]
)


def _delta(**values: Any) -> _Delta:
    return _Delta(**{**dict.fromkeys(_POLICY_FIELDS), **values})


class _ActivationId:
    """Payload-free identity of one activation or session."""

    __slots__ = ()


class _Frame(NamedTuple):
    """Immutable frame value; replace it in the ContextVar to change its payload."""

    identity: _ActivationId
    # The object whose ``with`` block this frame is.
    owner: "_Activation"
    delta: Any
    registrations: tuple[Any, ...] = ()


# The ``with policy:`` blocks active in this context, outermost first.
_AUTHORIZATION_FRAMES: ContextVar[tuple[_Frame, ...]] = ContextVar(
    "hydra_authorization_frames", default=()
)
# None outside config loading, else whether making a grant is refused or only warns.
_CONFIG_LOAD_GUARD: ContextVar[bool | None] = ContextVar(
    "hydra_config_load_guard", default=None
)
# Open sessions of the whole process, oldest first. The last one is current. Threads that
# an application starts do not copy the context, so sessions cannot live in one.
_SESSIONS: list["_Session"] = []
_SESSION_NUMBERS = itertools.count()
# Held while a session opens or closes, with the capture or restore of Hydra's state.
_SESSION_LOCK = threading.RLock()


def _renew_session_lock() -> None:
    """A thread that held the lock at a fork does not exist in the child to release it."""
    global _SESSION_LOCK
    _SESSION_LOCK = threading.RLock()


if hasattr(os, "register_at_fork"):  # Not on Windows.
    os.register_at_fork(after_in_child=_renew_session_lock)

# Identities of the open sessions that this context, or one it was copied from, created.
_NATIVE_SESSIONS: ContextVar[tuple[_ActivationId, ...]] = ContextVar(
    "hydra_native_sessions", default=()
)


def _default_policy() -> Any:
    checked = _release_rejects_legacy()
    return _EffectivePolicy(
        **{
            name: field.default_grants if checked else LEGACY
            for name, field in _GRANT_FIELDS.items()
        },
        **dict.fromkeys(_SETTINGS),
    )


def _apply(policy: Any, frames: Iterable[_Frame]) -> Any:
    """Combine a policy with the frames that surround the caller, outermost first."""
    for _, _, delta, registrations in frames:
        values = {
            name: _combine(name, getattr(policy, name), getattr(delta, name))
            for name in _GRANT_FIELDS
        }
        for name in _SETTINGS:
            setting = getattr(delta, name)
            values[name] = getattr(policy, name) if setting is None else setting
        replaced = isinstance(delta.allowed_plugins, _Replace)
        registered = () if replaced else policy.registered_plugins
        policy = _EffectivePolicy(
            **values, registered_plugins=registered + registrations
        )
    return policy


def _current_session() -> "_Session | None":
    # A slice, because another thread may close the last session at any time.
    current = _SESSIONS[-1:]
    return current[0] if current else None


def _baseline_grants() -> tuple[Any, ...]:
    """Trusted registrations made outside any scope, without creating Plugins."""
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton

    plugins = Singleton._instances.get(Plugins)
    return tuple(plugins._baseline_grants) if isinstance(plugins, Plugins) else ()


def _effective_policy(registered: tuple[Any, ...] = ()) -> Any:
    """Passive read of the policy active in this context.

    ``registered`` holds application baseline grants. They apply beneath every frame.
    A session already includes them, and the frames that were active when it started.
    """
    frames = _AUTHORIZATION_FRAMES.get()
    session = _current_session()
    if session is None:
        return _apply(_default_policy()._replace(registered_plugins=registered), frames)
    base = session.policy._replace(
        registered_plugins=session.policy.registered_plugins + session.registrations
    )
    policy = _apply(base, [f for f in frames if f.identity not in session.consumed])
    if session.identity in _NATIVE_SESSIONS.get():
        return policy
    # Another context opened this session. It may narrow the policy of this context, but
    # not widen it.
    own = _apply(_default_policy(), frames)
    changes: dict[str, Any] = {}
    for name in _GRANT_FIELDS:
        mine, deltas = getattr(own, name), [getattr(f.delta, name) for f in frames]
        if _is_unchecked(getattr(session.policy, name)):
            # The session must not switch off a check: the own frames decide alone.
            if any(delta is not None for delta in deltas):
                changes[name] = mine
        elif any(isinstance(d, _Replace) for d in deltas) and not _is_unchecked(mine):
            changes[name] = _common_grants(name, mine, getattr(policy, name))
    changes.update({name: False for name in _SETTINGS if getattr(own, name) is False})
    return policy._replace(**changes)


def _common_grants(name: str, first: Any, second: Any) -> tuple[str, ...]:
    """What both grant lists allow: of a pattern and a grant that it covers, the grant."""
    from hydra._internal.execution_policy import _matches_target_patterns

    first, second = _expand(first), _expand(second)
    covered = (
        _matches_target_patterns
        if _GRANT_FIELDS[name].has_patterns
        else lambda grant, grants: grant in grants
    )
    common = [grant for grant in first if covered(grant, second)]
    common += [grant for grant in second if covered(grant, first)]
    return tuple(dict.fromkeys(common))


def _grant_registration(clazz: Any) -> bool:
    """Grant a trusted registration to the innermost policy scope, else the session."""
    session = _current_session()
    frames = _AUTHORIZATION_FRAMES.get()
    for index in reversed(range(len(frames))):
        frame = frames[index]
        if session is not None and frame.identity in session.consumed:
            continue
        if frame.owner._receives_registrations:
            if not any(c is clazz for c in frame.registrations):
                frame = frame._replace(registrations=(*frame.registrations, clazz))
                _AUTHORIZATION_FRAMES.set(
                    (*frames[:index], frame, *frames[index + 1 :])
                )
            return True
    if session is None:
        return False
    if not any(c is clazz for c in _effective_policy().registered_plugins):
        session.registrations += (clazz,)
    return True


@contextmanager
def _config_load_guard() -> Iterator[None]:
    """Refuse grants from code that runs because Hydra loads configuration.

    When every category is LEGACY, making a grant only warns.

    This is a tripwire, not a boundary. It belongs to its context, so a thread, or code
    that runs after loading ends, passes it.
    """
    refuse = _CONFIG_LOAD_GUARD.get()
    if not refuse:
        policy = _effective_policy()
        refuse = any(getattr(policy, name) is not LEGACY for name in _GRANT_FIELDS)
    token = _CONFIG_LOAD_GUARD.set(refuse)
    try:
        yield
    finally:
        _CONFIG_LOAD_GUARD.reset(token)


_GUIDE = "https://hydra.cc/docs/advanced/authorization/"


class AuthorizationLegacyWarning(FutureWarning):
    """A LEGACY authorization category allowed something a checked policy refuses."""


# LEGACY warnings shown outside any session. A session has its own set.
_WARNED: set[str] = set()


def _warned() -> set[str]:
    """What LEGACY warnings must not repeat. An invocation shows each one once."""
    session = _current_session()
    return _WARNED if session is None else session.warned


def _warn_once(keys: Iterable[str], message: str, stacklevel: int) -> None:
    """Warn unless the session already warned about every one of the keys."""
    warned = _warned()
    if warned.issuperset(keys):
        return
    warnings.warn(message, AuthorizationLegacyWarning, stacklevel=stacklevel + 1)
    # Only now: a filter that turns the warning into an error must raise every time.
    warned.update(keys)


def _warn_legacy(field: str, request: str, note: str = "") -> None:
    _warn_once(
        [field],
        f"Hydra authorization LEGACY: {request} is allowed only because {field} "
        "is LEGACY. Hydra 1.5 refuses "
        f"it unless trusted code grants it with AuthorizationPolicy({field}=[...]). "
        f"{note + ' ' if note else ''}See {_GUIDE}",
        stacklevel=3,
    )


def _checks_off_announced() -> bool:
    """Whether this run already warned that every check is off."""
    session = _current_session()
    return (session is not None and session.checks_off_announced) or any(
        frame.owner._announces_checks_off for frame in _AUTHORIZATION_FRAMES.get()
    )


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
    refuse = _CONFIG_LOAD_GUARD.get()
    if refuse is None:
        return
    remedy = "Configure authorization from trusted Python code before composing."
    if refuse:
        raise HydraException(
            f"Cannot {action} while Hydra is loading configuration. {remedy}"
        )
    _warn_once(
        [action],
        f"Hydra authorization LEGACY: code that Hydra ran while loading configuration "
        f"can {action} only because every category is LEGACY. Hydra 1.5 refuses it. "
        f"{remedy} See {_GUIDE}",
        stacklevel=3,
    )


class _Activation:
    """Push one frame per entry, so one object can be reused and nested."""

    _receives_registrations = False
    _announces_checks_off = False

    def __init__(self, delta: Any) -> None:
        self._delta = delta

    def __enter__(self) -> Any:
        _reject_in_config_load("activate an authorization policy")
        if self._announces_checks_off and not _checks_off_announced():
            warnings.warn(
                "Hydra's authorization checks are off. Configs can run any code. "
                "Use this only with configs you trust.",
                UserWarning,
                stacklevel=2,
            )
            session = _current_session()
            if session is not None:
                session.checks_off_announced = True
        frame = _Frame(_ActivationId(), self, self._delta)
        _AUTHORIZATION_FRAMES.set((*_AUTHORIZATION_FRAMES.get(), frame))
        return self

    def __exit__(self, *args: Any) -> None:
        """Remove this object's innermost frame, also when other frames are inside it."""
        if _CONFIG_LOAD_GUARD.get():  # Otherwise entering it was the warning.
            _reject_in_config_load("leave an authorization policy")
        frames = _AUTHORIZATION_FRAMES.get()
        entered = [frame for frame in frames if frame.owner is self]
        if not entered:
            raise RuntimeError(
                "Cannot leave an authorization policy that is not active in this context"
            )
        _AUTHORIZATION_FRAMES.set(tuple(f for f in frames if f is not entered[-1]))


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
        authorize_from_overrides: bool | None = None,
    ) -> None:
        # Spelled out for editors and type checkers; a test compares it with the table.
        values = {
            "allowed_search_path_entries": allowed_search_path_entries,
            "allowed_plugins": allowed_plugins,
            "execution_whitelist": execution_whitelist,
            "legacy_plugin_discovery": legacy_plugin_discovery,
            "authorize_from_overrides": authorize_from_overrides,
        }
        for name in _SETTINGS:
            setting = values[name]
            if setting is not None and type(setting) is not bool:
                raise TypeError(f"{name} must be None or a bool")
        grants = {name: _normalize_field(name, values[name]) for name in _GRANT_FIELDS}
        plugins = grants["allowed_plugins"]
        if (
            legacy_plugin_discovery
            and plugins is not None
            and not _is_unchecked(plugins)
        ):
            raise HydraException(
                "legacy_plugin_discovery=True requires allowed_plugins=LEGACY or "
                "UNSAFE_DISABLE_AUTHORIZATION_CHECKS"
            )
        super().__init__(_delta(**{**values, **grants}))

    def __init_subclass__(cls) -> None:
        raise TypeError("AuthorizationPolicy cannot be subclassed")

    @staticmethod
    def strict() -> "AuthorizationPolicy":
        """
        Turn on every authorization check of this Hydra release.

        A request that is not allowed is an error. This includes checks that this release
        introduces as a warning.

        Strict does not mean that nothing is allowed:

        - Hydra's official plugins stay allowed.
        - Callers can add grants. Lists from surrounding and inner policies combine with
          this policy.
        - A surrounding UNSAFE_DISABLE_AUTHORIZATION_CHECKS value stays in effect.

        For the full lockdown, pass ``replace([])`` in every field instead.
        """
        grants: dict[str, Any] = {name: [] for name in _GRANT_FIELDS}
        return AuthorizationPolicy(**grants)

    @staticmethod
    def unsafe_disable_all_checks() -> "AuthorizationPolicy":
        """
        Turn off every authorization check. A config can then run any code as you.

        Use this only with configs you trust. It warns once per run.
        """
        unsafe: dict[str, Any] = dict.fromkeys(
            _GRANT_FIELDS, UNSAFE_DISABLE_AUTHORIZATION_CHECKS
        )
        policy = AuthorizationPolicy(**unsafe, legacy_plugin_discovery=True)
        policy._announces_checks_off = True
        return policy

    def __reduce__(self) -> Any:
        return (_policy_from_delta, (self._delta, self._announces_checks_off))

    def __repr__(self) -> str:
        fields = ", ".join(
            f"{name}={value!r}"
            for name, value in self._delta._asdict().items()
            if value is not None
        )
        return f"AuthorizationPolicy({fields})"


def _policy_from_delta(delta: Any, announces_checks_off: bool) -> AuthorizationPolicy:
    """Rebuild a copied or unpickled policy without normalizing its grants again."""
    policy = AuthorizationPolicy.__new__(AuthorizationPolicy)
    _Activation.__init__(policy, delta)
    policy._announces_checks_off = announces_checks_off
    return policy


def _shown(value: Any) -> str:
    """Text from a config for a message: escaped, and at most 200 characters long."""
    text = repr(value)
    return text if len(text) <= 200 else f"{text[:197]}..."


def _source_key(path: str) -> str:
    """Canonical source URI from its spelling alone; never imports or reads it."""
    from hydra._internal.config_source_path import file_uri_path

    invalid = ConfigCompositionException(f"Invalid config source {_shown(path)}")
    if "\0" in path:
        raise invalid
    scheme, sep, body = path.partition("://")
    if not sep:
        scheme, body = "file", path
    if scheme == "file":
        body = file_uri_path(body)
        if (
            os.name == "nt"
            and len(body) > 1
            and body[1] == ":"
            and body[2:3] not in ("\\", "/")
        ):
            raise invalid
        return "file://" + os.path.normcase(os.path.abspath(body))
    if scheme in ("pkg", "structured"):
        module = body.replace("/", ".").rstrip(".") if scheme == "pkg" else body
        if module and (not all(module.split(".")) or "/" in module or "\\" in module):
            raise invalid
        return f"{scheme}://{module}"
    if scheme == "caller":
        raise ConfigCompositionException(
            f"Invalid config source {_shown(path)}: only config_search_path and "
            "AuthorizationPolicy accept caller://"
        )
    return f"{scheme}://{body}"


class _Origin(NamedTuple):
    """Who asked for a config source."""

    description: str
    # Whether authorize_from_overrides=False makes it need a grant from Python.
    from_override: bool = False


# Trusted Python code, including authorized search path plugins.
_FROM_CODE = _Origin("trusted Python code")
_FROM_CONFIG = _Origin("hydra.searchpath in a config")
_FROM_OVERRIDE = _Origin("a hydra.searchpath override", from_override=True)
_FROM_CONFIG_DIR = _Origin("--config-dir", from_override=True)
_FROM_CONFIG_PATH = _Origin("--config-path", from_override=True)


class _Declaration(NamedTuple):
    """Private marker attached to a search-path element."""

    uri: str
    origin: _Origin
    authorized: bool


# Marks an override that a person typed or that a caller passed to compose().
_TYPED_OVERRIDE = object()
_TYPED_MARKER = "_hydra_typed"
_DECLARATION = "_hydra_source_declaration"
# Set while Hydra completes a command line for a shell.
_COMPLETING: ContextVar[bool] = ContextVar("hydra_completing", default=False)


def _mark_typed(overrides: Iterable[Any]) -> None:
    """Mark the overrides that the command line or a compose() call received.

    Call it only at these two places. Text that an alias produced comes from the config,
    and so does the value of an interpolation, so such an override stays unmarked.
    """
    for override in overrides:
        if override.original_input_line is None and "${" not in override.input_line:
            setattr(override, _TYPED_MARKER, _TYPED_OVERRIDE)


def _approves(override: Any) -> bool:
    """Whether an override authorizes what it names."""
    return (
        getattr(override, _TYPED_MARKER, None) is _TYPED_OVERRIDE
        and _effective_policy().authorize_from_overrides is True
    )


def _declare_source(element: Any, origin: _Origin, authorized: bool = True) -> None:
    """Record who asked for the element's current URI, and if that authorizes it."""
    _reject_in_config_load("declare a config source")
    try:
        uri = _source_key(element.path)
    except ConfigCompositionException:
        return  # A malformed spelling stays undeclared; the gate reports it.
    setattr(element, _DECLARATION, _Declaration(uri, origin, authorized))


def _declare_command_line_source(element: Any, origin: _Origin) -> None:
    """Declare the source of a command-line flag, which authorizes it by default."""
    allowed = _effective_policy().authorize_from_overrides is not False
    _declare_source(element, origin, authorized=allowed)


def _declare_hook_changes(elements: Iterable[Any]) -> None:
    """Declare entries an authorized search-path hook added or changed."""
    _reject_in_config_load("declare a config source")
    for element in elements:
        if _declaration(element) is None:
            _declare_source(element, _FROM_CODE)


def _declaration(element: Any) -> _Declaration | None:
    """The marker of an element, unless its path changed after the declaration."""
    marker = getattr(element, _DECLARATION, None)
    if type(marker) is not _Declaration:
        return None
    try:
        return marker if marker.uri == _source_key(element.path) else None
    except ConfigCompositionException:
        return None


def _authorize_sources(elements: Iterable[Any]) -> None:
    """Refuse the sources that nothing authorizes. Call it before using any source."""
    policy = _effective_policy()
    granted = policy.allowed_search_path_entries
    if granted is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        for element in elements:
            # This value turns off authorization, not validity checks.
            _source_key(element.path)
        return
    declared = [(element, _declaration(element)) for element in elements]
    authorized = {d.uri for _, d in declared if d is not None and d.authorized}
    # Canonical URI -> origins. A source is listed once.
    refused: dict[str, set[_Origin]] = {}
    legacy: dict[str, set[_Origin]] = {}
    for element, declaration in declared:
        origin = (
            _Origin(f"search path provider {_shown(element.provider)}")
            if declaration is None
            else declaration.origin
        )
        needs_grant = origin.from_override and policy.authorize_from_overrides is False
        try:
            uri = _source_key(element.path)
        except ConfigCompositionException:
            if granted is not LEGACY or policy.authorize_from_overrides is False:
                raise
            uri = element.path
        if uri in authorized or (granted is not LEGACY and uri in granted):
            continue
        found = legacy if granted is LEGACY and not needs_grant else refused
        found.setdefault(uri, set()).add(origin)
    if refused:
        raise ConfigCompositionException(
            "Hydra refuses every config source that is not authorized:"
            + _source_advice(refused, policy.authorize_from_overrides)
        )
    if legacy:
        _warn_once(
            legacy,
            "Hydra authorization LEGACY: allowed_search_path_entries is LEGACY, so Hydra "
            "allows these config sources. Hydra 1.5 refuses them:"
            + _source_advice(legacy, policy.authorize_from_overrides),
            stacklevel=2,
        )


def _shell_argument(folder: str) -> str | None:
    """Quote a folder for a shell, or return None if no quotes work in every shell."""
    if os.name != "nt":
        return shlex.quote(folder)
    # cmd.exe and PowerShell run or expand different characters, some inside quotes too.
    if re.fullmatch(r"[\w .:~+\\/-]+", folder) is None:
        return None
    return subprocess.list2cmdline([folder])


def _source_advice(sources: dict[str, set[_Origin]], from_overrides: Any) -> str:
    """List sources and say how a person who trusts them can authorize them."""
    lines = [
        f"  {_shown(uri)} (from {', '.join(sorted(o.description for o in origins))})"
        for uri, origins in sources.items()
    ]
    grants = [repr(uri) for uri in sources]
    lines.append("Authorize only sources that you trust. In Python, pass:")
    if grants == [_shown(uri) for uri in sources]:
        entries = ", ".join(grants)
    else:
        entries = "..."  # A shortened URI is not valid Python.
    lines.append(f"  AuthorizationPolicy(allowed_search_path_entries=[{entries}])")
    if from_overrides is not False:
        folders = [uri[7:] for uri in sources if uri.startswith("file://")]
        # Text that _shown() would change cannot be copied to a shell.
        flags = [
            f"  --config-dir={argument}"
            for folder in folders
            if folder.isprintable() and len(folder) <= 200
            if (argument := _shell_argument(folder)) is not None
        ]
        if flags:
            lines += ["On the command line, you can authorize one folder with:", *flags]
        if any(_FROM_OVERRIDE in origins for origins in sources.values()):
            lines.append(
                "With AuthorizationPolicy(authorize_from_overrides=True), overrides from "
                "the command line or a compose() call authorize the sources they name."
            )
    return "\n".join(["", *lines, f"See {_GUIDE}"])


def _describe_policy() -> list[str]:
    """Show each policy field with its state, its grants and where they come from."""
    policy = _effective_policy(_baseline_grants())
    session = _current_session()
    command_line = _delta() if session is None else session.command_line
    lines = []
    for name in _GRANT_FIELDS:
        value = getattr(policy, name)
        flags = getattr(command_line, name) or ()
        if value is LEGACY:
            lines.append(f"{name}: LEGACY (a request without a grant only warns)")
        elif value is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
            lines.append(f"{name}: {value!r} (every request is allowed)")
        else:
            lines.append(f"{name}: checked (a request without a grant is an error)")
        origins: dict[str, str] = {}
        for grant in () if _is_unchecked(value) else value:
            if isinstance(grant, _DefaultGrants):
                origins.update(dict.fromkeys(grant.expand(), "default"))
            else:
                origins.setdefault(grant, "policy")
        origins.update(dict.fromkeys(flags, "command line"))
        lines += [f"    {_shown(grant)} ({origins[grant]})" for grant in origins]
        if not origins and not _is_unchecked(value):
            lines.append("    no grants")
    for name in _SETTINGS:
        setting = getattr(policy, name)
        lines.append(f"{name}: {'None (not set)' if setting is None else setting}")
    return lines


class _AuthorizationBootstrap(NamedTuple):
    """Trusted policy a launcher carries to its workers, separate from job config."""

    policy: Any
    # Selector -> class resolved in the parent; None means the worker discovers.
    selection: tuple[tuple[str, Any], ...] | None
    # Warnings that the run already showed; a job does not repeat them.
    warned: frozenset[str]
    checks_off_announced: bool


def _bootstrap_required(policy: Any) -> bool:
    """Only a policy that checks nothing and forbids nothing keeps the old contract."""
    return any(getattr(policy, name) is not LEGACY for name in _GRANT_FIELDS) or any(
        getattr(policy, name) is False for name in _SETTINGS
    )


def _expand(grants: Any) -> Any:
    """Replace each default token by the grants that it stands for."""
    if _is_unchecked(grants):
        return grants
    expanded = ((g.expand() if isinstance(g, _DefaultGrants) else (g,)) for g in grants)
    return tuple(dict.fromkeys(itertools.chain.from_iterable(expanded)))


def _worker_policy() -> Any:
    """The active policy as a worker gets it: a worker does not expand defaults."""
    policy = _effective_policy(_baseline_grants())
    return policy._replace(
        **{name: _expand(getattr(policy, name)) for name in _GRANT_FIELDS}
    )


@contextmanager
def authorization_worker_context(bootstrap: Any) -> Iterator[None]:
    """
    Install the parent's authorization policy before a worker restores Hydra state.

    Enter it around each job, before Singleton.set_state(), discovery, sweep
    composition and logging setup. On exit the worker's previous policy, singleton
    instances and resolvers are restored, so a reused worker keeps no job state.
    """
    from omegaconf.basecontainer import BaseContainer

    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton

    _reject_in_config_load("start a launcher job")
    frames = _AUTHORIZATION_FRAMES.get()

    def restore() -> None:
        Singleton._instances, BaseContainer._resolvers = instances, resolvers

    if bootstrap is None:
        bootstrap = Plugins._worker_bootstrap()
    with _SESSION_LOCK:
        instances, resolvers = Singleton._instances, BaseContainer._resolvers
        native = _NATIVE_SESSIONS.get()
        if any(
            other.identity not in native and other.pid == os.getpid()
            for other in _SESSIONS[:]
        ):
            raise HydraException(
                "A job cannot start while another thread of the process has an open "
                "Hydra session. Run jobs in separate processes or one after the other."
            )
        warned = _warned()
        warned.update(bootstrap.warned)
        session = _Session(bootstrap.policy, warned, restore)
    session.checks_off_announced = bootstrap.checks_off_announced
    try:
        yield
    finally:
        session.close()
        _AUTHORIZATION_FRAMES.set(frames)


def _classes_by_name(classes: Iterable[Any]) -> dict[tuple[str, str], Any]:
    """Index classes for a comparison between two processes.

    Identity does not work: a class from the main script can reach a worker twice, as two
    copies. A multiprocessing worker also imports that script under another name.
    """
    return {
        (c.__module__.replace("__mp_main__", "__main__"), c.__qualname__): c
        for c in classes
    }


def _require_worker_policy(bootstrap: Any, action: str) -> None:
    """Refuse an action that needs the parent's policy when it is not installed."""
    if bootstrap is None or not _bootstrap_required(bootstrap.policy):
        return
    active, expected = _worker_policy(), bootstrap.policy
    registered = _classes_by_name(active.registered_plugins).keys()
    if (
        active._replace(registered_plugins=())
        != expected._replace(registered_plugins=())
        or not _classes_by_name(expected.registered_plugins).keys() <= registered
    ):
        raise HydraException(
            f"{action} for a restricted authorization policy requires the launcher to "
            "enter authorization_worker_context() first"
        )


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
                state = {"hydra": instance.hydra}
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
                    "_official": instance._official,
                    "_ungranted": instance._ungranted,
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
    """A policy that applies to every thread of the process while the session is open.

    An initializer, hydra.main() and each job of a launcher worker open one.
    """

    def __init__(
        self, policy: Any, warned: set[str], restore: Callable[[], None]
    ) -> None:
        outer = _current_session()
        self.identity = _ActivationId()
        self.number = next(_SESSION_NUMBERS)
        # A forked process inherits the sessions of its parent, not their threads.
        self.pid = os.getpid()
        self.policy = policy
        # Classes that trusted code registered in the session, outside any policy scope.
        self.registrations: tuple[Any, ...] = ()
        # Frames that the policy already includes. The frames of an outer session count,
        # because that session may belong to another thread.
        self.consumed = frozenset(
            frame.identity for frame in _AUTHORIZATION_FRAMES.get()
        ) | (outer.consumed if outer is not None else frozenset())
        self.warned = warned
        # What command-line flags authorized, to show where a grant comes from.
        self.command_line = _delta()
        self.checks_off_announced = _checks_off_announced()
        self.restores = [restore]
        # Whether clearing GlobalHydra, a newer session or an outer scope may close it.
        self.closable = False
        self._closes_on_clear = False
        still_open = {session.identity for session in _SESSIONS}
        native = [i for i in _NATIVE_SESSIONS.get() if i in still_open]
        _NATIVE_SESSIONS.set((*native, self.identity))
        _SESSIONS.append(self)

    def __enter__(self) -> "_Session":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if exc_type is not None:
            self.close()
        else:
            self.closable = self._closes_on_clear

    def close(self) -> None:
        """Close newer sessions that nothing else will close, newest first, then this."""
        with _SESSION_LOCK:
            for session in reversed(_SESSIONS[:]):
                newer = session.number > self.number
                if session is self or (session.closable and newer):
                    session._end()

    def _end(self) -> None:
        index = _SESSIONS.index(self)
        newer = _SESSIONS[index + 1 : index + 2]
        _SESSIONS.remove(self)
        if newer:
            # The newer session still uses the state. It restores it when it closes.
            newer[0].restores += self.restores
            return
        for restore in self.restores:
            restore()


def _open_initialization_session(closes_on_clear: bool = True) -> _Session:
    """Open the session of an initializer, which is a ``with`` block around its body.

    The session captures the policy active now, including the initializer's own. It also
    captures Hydra-owned registry state, but does not copy application objects.

    hydra.main() passes closes_on_clear=False: a task that clears GlobalHydra must
    not end the invocation's session or its plugins while other jobs still run.
    """
    from hydra._internal.sources_registry import SourcesRegistry
    from hydra.core.global_hydra import GlobalHydra
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton

    def initialized() -> bool:
        instance = Singleton._instances.get(GlobalHydra)
        return isinstance(instance, GlobalHydra) and instance.is_initialized()

    _reject_in_config_load("start an initializer")
    with _SESSION_LOCK:
        # Code that replaced GlobalHydra instead of clearing it left its session open.
        while (stale := _current_session()) and stale.closable and not initialized():
            stale.close()
        if initialized():
            raise ValueError(
                "GlobalHydra is already initialized, call GlobalHydra.instance().clear() if you want to re-initialize"
            )
        snapshots = _snapshot_singletons(GlobalHydra, Plugins, SourcesRegistry)
        policy = _effective_policy(_baseline_grants())
        plugins = Singleton._instances.get(Plugins)
        if isinstance(plugins, Plugins) and plugins._discovery_policy is not None:
            # A new session discovers plugins under its own policy; closing it restores.
            discovered = plugins._discovery_policy
            if (policy.allowed_plugins, policy.legacy_plugin_discovery) != (
                discovered.allowed_plugins,
                discovered.legacy_plugin_discovery,
            ):
                plugins._discovery_policy = plugins._official = None
        session = _Session(policy, set(), partial(_restore_singletons, snapshots))
        session._closes_on_clear = closes_on_clear
        return session


def _close_cleared_session() -> None:
    """End the current session because its GlobalHydra was cleared."""
    session = _current_session()
    if session is not None and session.closable:
        _reject_in_config_load("clear GlobalHydra")
        session.close()


@contextmanager
def _isolated_sessions() -> Iterator[None]:
    """Protect the sessions that are open now, and close those that open inside."""
    outer = [(session, session.closable) for session in _SESSIONS]
    for session, _ in outer:
        session.closable = False
    try:
        yield
    finally:
        kept = [session for session, _ in outer]
        for session in reversed([s for s in _SESSIONS if s not in kept]):
            session.close()
        for session, closable in outer:
            session.closable = closable
