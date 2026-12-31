# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
import os
import shlex
import sys
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from itertools import takewhile
from typing import Any, NamedTuple

from omegaconf.errors import OmegaConfBaseException

from hydra._internal.installed_plugins import (
    forget_installed_plugins,
    official_plugins,
)
from hydra.errors import (
    CompactHydraException,
    ConfigCompositionException,
    HydraException,
)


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


def replace(grants: Iterable[str | Sequence[str]]) -> _Replace:
    """Replace one category's inherited grants instead of adding to them."""
    if isinstance(grants, (str, bytes)) or not isinstance(grants, Iterable):
        raise TypeError("replace() expects a sequence of grant strings")
    captured = tuple(grants)
    for grant in captured:
        if isinstance(grant, _Replace):
            raise TypeError("replace() values cannot be nested")
        if type(grant) is not str and not _is_argument_list(grant):
            raise TypeError(f"Invalid authorization grant {grant!r}: expected a string")
    return _Replace(captured)


def _is_argument_list(value: Any) -> bool:
    """A command as a list of its arguments."""
    return type(value) in (list, tuple) and all(type(item) is str for item in value)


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
    # The entries that need no explicit permission.
    defaults: Callable[[], tuple[str, ...]] = tuple


def _execution_entry(entry: str) -> str:
    from hydra._internal.execution_policy import _validate_execution_whitelist_pattern

    return _validate_execution_whitelist_pattern(entry)


# Combining, workers, the shortcuts, messages and --info authorization loop over
# this table. A new list needs a row, a field in _Delta, and its check.
_GRANT_FIELDS: dict[str, _GrantField] = {
    "allowed_search_path_entries": _GrantField(
        lambda entry: _source_entry(entry),
        "config sources that need permission",
        f"{_DOCS}/authorization/#config-sources",
    ),
    "allowed_plugins": _GrantField(
        str,
        "plugins that need permission",
        f"{_DOCS}/authorization/#plugins",
        official_plugins,
    ),
    "execution_whitelist": _GrantField(
        _execution_entry,
        "Python targets that need permission",
        f"{_DOCS}/execution_whitelist/",
    ),
    "allowed_env_vars": _GrantField(
        lambda entry: _env_entry(entry),
        "environment variables that need permission",
        f"{_DOCS}/authorization/#environment-variables",
    ),
    "allowed_commands": _GrantField(
        str,
        "commands that need permission",
        f"{_DOCS}/authorization/#commands",
    ),
    "allowed_output_dirs": _GrantField(
        lambda entry: _output_dir_entry(entry),
        "output locations that need permission",
        f"{_DOCS}/authorization/#output-folders",
        lambda: _default_output_dirs(),
    ),
}


_SETTINGS = ("legacy_plugin_discovery", "authorize_from_overrides")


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
    if field == "allowed_commands":
        # A list and its shell text are the same permission.
        captured = tuple(
            _command_text(c) if _is_argument_list(c) else c for c in captured
        )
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
    allowed_env_vars: Any = None
    allowed_commands: Any = None
    allowed_output_dirs: Any = None
    legacy_plugin_discovery: bool | None = None
    authorize_from_overrides: bool | None = None
    # Trusted Plugins.register() class grants, only in an effective policy. A
    # replace() of allowed_plugins clears them.
    registered_plugins: tuple[Any, ...] = ()
    # Folders of a typed hydra.run.dir or hydra.sweep.dir, only in an effective policy.
    # A replace() of allowed_output_dirs clears them.
    typed_output_dirs: tuple[str, ...] = ()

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
                for entry in (defaults() if item is _DEFAULTS else (item,))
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
    for name in _SETTINGS:
        if getattr(delta, name) is not None:
            changes[name] = getattr(delta, name)
    if isinstance(delta.allowed_plugins, _Replace):
        changes["registered_plugins"] = ()
    if isinstance(delta.allowed_output_dirs, _Replace):
        changes["typed_output_dirs"] = ()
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
    forget_installed_plugins()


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
            for entry in (row.defaults() if item is _DEFAULTS else (item,))
        ]
        if field == "allowed_plugins" and state == "checked":
            entries += [
                (f"{c.__module__}:{c.__qualname__}", "Python")
                for c in policy.registered_plugins
            ]
        if field == "allowed_output_dirs" and state == "checked":
            if policy.authorize_from_overrides is not False:
                entries += [(e, "command line") for e in policy.typed_output_dirs]
            entries = [(_folder_text(entry), origin) for entry, origin in entries]
        lines += [f"  {entry} ({origin})" for entry, origin in entries]
        if state == "checked" and not entries:
            lines.append("  nothing is allowed")
    for name in _SETTINGS:
        setting = getattr(policy, name)
        lines.append(f"{name}: {'not set' if setting is None else setting}")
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
        allowed_env_vars: Any = None,
        allowed_commands: Any = None,
        allowed_output_dirs: Any = None,
        legacy_plugin_discovery: bool | None = None,
        authorize_from_overrides: bool | None = None,
    ) -> None:
        settings = {
            "legacy_plugin_discovery": legacy_plugin_discovery,
            "authorize_from_overrides": authorize_from_overrides,
        }
        for name, setting in settings.items():
            if setting is not None and type(setting) is not bool:
                raise TypeError(f"{name} must be None or a bool")
        lists = {
            "allowed_search_path_entries": allowed_search_path_entries,
            "allowed_plugins": allowed_plugins,
            "execution_whitelist": execution_whitelist,
            "allowed_env_vars": allowed_env_vars,
            "allowed_commands": allowed_commands,
            "allowed_output_dirs": allowed_output_dirs,
        }
        super().__init__(
            _Delta(
                **{name: _normalize_field(name, v) for name, v in lists.items()},
                **settings,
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
            if name in _GRANT_FIELDS or name in _SETTINGS
            if value is not None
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


def _uri_entry(field: str, entry: str) -> str:
    """A full URI, with caller:// resolved now."""

    def invalid(reason: str) -> HydraException:
        return HydraException(
            f"Invalid {field} entry {entry!r}: {reason}. See {_GRANT_FIELDS[field].page}"
        )

    scheme, _, body = entry.partition("://")
    if not scheme or (not body and scheme != "caller"):
        raise invalid("expected a full URI, such as pkg:// or caller://")
    if scheme == "caller":
        from hydra._internal.utils import compute_search_path_dir

        if body.startswith(("/", "\\")) or os.path.isabs(body) or "://" in body:
            raise invalid("expected a path relative to the file")
        frame: Any = sys._getframe()
        while frame is not None and frame.f_globals.get("__name__") == __name__:
            frame = frame.f_back
        file = frame.f_globals.get("__file__") if frame is not None else None
        if file is None or not os.path.isfile(file):  # "<stdin>" is not a file
            raise invalid("the policy is not created in a file")
        return f"file://{compute_search_path_dir(file, None, body or '.')}"
    if scheme == "file" and not os.path.isabs(body):
        raise invalid("expected an absolute path")
    if scheme != "file" and field == "allowed_output_dirs":
        raise invalid("expected a folder, or a file:// or caller:// URI")
    return entry


def _source_entry(entry: str) -> str:
    return _source_key(_uri_entry("allowed_search_path_entries", entry))


# Where a source comes from. Anything without a declaration comes from a config.
_PYTHON = "Python"  # the application, or a SearchPathPlugin that is authorized
_OPTION = "option"  # --config-dir or --config-path
_TYPED = "typed override"  # on the command line, or passed to compose()
_OVERRIDE = "override"  # any other override text: a sweeper, an alias, a saved run


class _Declaration(NamedTuple):
    """Private marker on a search-path element: who asks for this URI."""

    uri: str
    kind: str


_DECLARATION = "_hydra_source_declaration"


class _TypedOverride(str):
    """Override text from the command line of hydra.main() or a compose() call."""


def _mark_typed(overrides: Iterable[str]) -> list[str]:
    """Mark overrides where a person or the caller entered them.

    Text with an interpolation is not marked: a config or the environment can
    decide what it means.
    """
    return [o if "${" in o else _TypedOverride(o) for o in overrides]


def _declare_source(element: Any, kind: str) -> None:
    """Record who asks for the element's current URI (internal use)."""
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
        if _declared_by(element) is None:
            _declare_source(element, _PYTHON)


def _declared_by(element: Any) -> str | None:
    marker = getattr(element, _DECLARATION, None)
    if type(marker) is not _Declaration:
        return None
    try:
        return marker.kind if marker.uri == _source_key(element.path) else None
    except ConfigCompositionException:
        return None


def _is_granted(element: Any, granted: Any) -> bool:
    key = _source_key(element.path)
    if key not in granted:
        return False
    if key.startswith("file://"):
        # A lexical match must name the directory the source really opens.
        _, sep, body = element.path.partition("://")
        spelled = os.path.realpath(body if sep else element.path)
        if spelled != os.path.realpath(key[len("file://") :]):
            raise ConfigCompositionException(
                f"Config source '{element.path}' (provider={element.provider}) "
                "resolves outside the granted location; spell it without '..' "
                "after a symbolic link."
            )
    return True


def _authorize_sources(elements: Iterable[Any]) -> None:
    """Refuse the sources of a search path that nothing permits, all in one message."""
    field = "allowed_search_path_entries"
    policy = _effective_policy()
    granted = policy.granted(field)
    if granted is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        return
    from_overrides = policy.authorize_from_overrides
    trusted = {_PYTHON}
    if from_overrides is not False:
        trusted.add(_OPTION)
    if from_overrides:
        trusted.add(_TYPED)
    asked = [(e, _declared_by(e)) for e in elements]
    asked = [(element, kind) for element, kind in asked if kind not in trusted]
    if granted is not LEGACY:
        asked = [(e, kind) for e, kind in asked if not _is_granted(e, granted)]
    elif from_overrides is False and any(kind for _, kind in asked):
        # The application does not accept these, also while the list only warns.
        asked = [(element, kind) for element, kind in asked if kind]
        policy = policy._replace(allowed_search_path_entries=())
    if asked:
        paths = [element.path for element, _ in asked]
        _report(field, paths, policy, ConfigCompositionException)


def _env_entry(entry: str) -> str:
    if "=" in entry or "\0" in entry:
        raise TypeError(
            f"Invalid allowed_env_vars entry {entry!r}: expected the name of a variable"
        )
    return entry


def _authorize_env(variables: Mapping[Any, Any]) -> None:
    """Check the names that a config sets, all together, before any of them is set.

    A variable that already has the value needs no permission: env_copy sets those.
    """
    field = "allowed_env_vars"
    policy = _effective_policy()
    granted = policy.granted(field)
    if granted is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        return
    names = []
    for name in variables:
        try:
            unchanged = os.environ.get(str(name)) == str(variables[name])
        except OmegaConfBaseException:
            unchanged = False  # Known only in the job, for example the job number.
        if not unchanged and (granted is LEGACY or str(name) not in granted):
            names.append(str(name))
    if names:
        _report(field, names, policy, CompactHydraException)


def _command_text(command: Any) -> str:
    text = command if isinstance(command, str) else shlex.join(command)
    if not text:
        raise ValueError("A command must not be empty")
    return text


def _authorize_commands(commands: Iterable[str | Sequence[str]]) -> None:
    """Check commands from a config, and report all that need permission together."""
    field = "allowed_commands"
    policy = _effective_policy()
    granted = policy.granted(field)
    asked = [_command_text(command) for command in commands]
    if granted is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        return
    if granted is not LEGACY:
        asked = [command for command in asked if command not in granted]
    if asked:
        _report(field, asked, policy, CompactHydraException)


def authorize_command(command: str | Sequence[str]) -> None:
    """Check a command that comes from a config, just before you run it.

    It returns, warns or raises, and does not change or run the command.

    :param command: the text for an ``sh`` shell, or the list of arguments. A list is
           compared as its ``shlex.join()`` text. For another shell, pass the complete
           list, for example ``["cmd", "/c", "dir"]``.
    """
    _authorize_commands([command])


# A relative folder keeps the working directory that it belongs to, before this mark. An
# absolute path from os.path.abspath() cannot contain it.
_RELATIVE = "/./"


def _output_dir_entry(entry: str) -> str:
    if "\0" in entry:
        raise TypeError(f"Invalid allowed_output_dirs entry {entry!r}")
    if "://" in entry:
        entry = _uri_entry("allowed_output_dirs", entry).removeprefix("file://")
    if os.path.isabs(entry):
        return os.path.abspath(entry)
    return f"{os.getcwd()}{_RELATIVE}{entry}"


def _default_output_dirs() -> tuple[str, ...]:
    """The default folders, in the working directory where the session started."""
    session = _current_session()
    start = os.getcwd() if session is None else session.directory
    return tuple(f"{start}{_RELATIVE}{name}" for name in ("outputs", "multirun"))


def _folder_text(entry: str) -> str:
    start, relative, name = entry.partition(_RELATIVE)
    return os.path.normpath(os.path.join(start, name)) if relative else entry


def _is_within(path: str, folder: str) -> bool:
    path, folder = os.path.normcase(path), os.path.normcase(folder)
    try:
        return os.path.commonpath([path, folder]) == folder
    except ValueError:
        return False  # Another drive.


def _leaves_through_link(entry: str) -> bool:
    """A relative folder counts only when its links stay in the working directory."""
    start, relative, _ = entry.partition(_RELATIVE)
    text = _folder_text(entry)
    return (
        relative != ""
        and _is_within(text, start)
        and not _is_within(os.path.realpath(text), os.path.realpath(start))
    )


def _refuse_output(request: str, path: str, policy: _EffectivePolicy) -> None:
    field = "allowed_output_dirs"
    if policy.allowed_output_dirs is LEGACY:
        typed = [os.path.realpath(_folder_text(e)) for e in policy.typed_output_dirs]
        if policy.authorize_from_overrides is False and any(
            _is_within(path, folder) for folder in typed
        ):
            # The application does not accept it, also while the list only warns.
            policy = policy._replace(allowed_output_dirs=())
        elif any(f == field and _is_within(path, shown) for f, shown in _WARNED):
            return  # A folder above it has the warning.
    _report(field, [request], policy, CompactHydraException)
    _WARNED.add((field, path))


def authorize_output_path(path: str | os.PathLike[str]) -> str:
    """Check a file or folder that a config names, just before you create or change it.

    It warns or raises when no allowed folder contains the location, with links resolved.

    :return: the resolved path. Write there.
    """
    field = "allowed_output_dirs"
    policy = _effective_policy()
    resolved = os.path.realpath(os.fspath(path))
    granted = policy.granted(field)
    if granted is UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        return resolved
    entries = _default_output_dirs() if granted is LEGACY else granted
    if policy.authorize_from_overrides is not False:
        entries += policy.typed_output_dirs
    request = resolved
    for entry in entries:
        if _is_within(resolved, os.path.realpath(_folder_text(entry))):
            if not _leaves_through_link(entry):
                return resolved
            # The reason comes first, because a long request is cut.
            request = f"through a link that leaves the working directory: {resolved}"
    _refuse_output(request, resolved, policy)
    return resolved


def _authorize_log_file(path: Any, builtin: bool) -> str:
    """Check the file of a log handler. ``builtin``: exactly logging.FileHandler."""
    resolved = authorize_output_path(os.fsdecode(path))
    policy = _effective_policy()
    if policy.allowed_output_dirs is not UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        if builtin and not resolved.lower().endswith((".log", ".txt")):
            request = f"log file that does not end in .log or .txt: {resolved}"
            _report("allowed_output_dirs", [request], policy, CompactHydraException)
        if os.name == "nt" and ":" in os.path.splitdrive(resolved)[1]:
            request = f"log file with a colon in its name: {resolved}"
            _report("allowed_output_dirs", [request], policy, CompactHydraException)
    return resolved


def _authorize_log_suffix(suffix: str) -> None:
    """A rotated log file must stay in the folder of the log file."""
    policy = _effective_policy()
    if policy.allowed_output_dirs is not UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
        if "/" in suffix or "\\" in suffix:
            request = f"suffix of a log file with a path: {suffix}"
            _report("allowed_output_dirs", [request], policy, CompactHydraException)


class _AuthorizationBootstrap(NamedTuple):
    """Trusted policy a launcher carries to its workers, separate from job config."""

    policy: _EffectivePolicy
    # Selector -> class resolved in the parent; None means the worker discovers.
    selection: tuple[tuple[str, Any], ...] | None


def _checks_anything(policy: _EffectivePolicy) -> bool:
    return any(getattr(policy, name) is False for name in _SETTINGS) or any(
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
    outer = _current_session()
    session = _Session(active if bootstrap is None else bootstrap.policy, restore)
    if outer is not None:
        session.directory = outer.directory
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
    settings = (getattr(policy, name) for name in _SETTINGS)
    return (*lists, *settings, policy.typed_output_dirs)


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
                    "_unavailable": set(instance._unavailable),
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
        self.directory = os.getcwd()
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

    def __init__(
        self, closes_on_clear: bool = True, typed_output_dirs: Iterable[str] = ()
    ) -> None:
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
        typed = tuple(_output_dir_entry(folder) for folder in typed_output_dirs)
        policy = _effective_policy(_baseline_grants())
        policy = policy._replace(typed_output_dirs=(*policy.typed_output_dirs, *typed))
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
