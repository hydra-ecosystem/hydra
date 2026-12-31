# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""How policies combine, how long they last, and which threads and workers see them."""

import asyncio
import copy
import pickle
import subprocess
import sys
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from contextvars import copy_context
from pathlib import Path
from textwrap import dedent
from threading import Barrier, BrokenBarrierError, Event, Thread
from typing import Any, Callable, Iterator, cast

from omegaconf import OmegaConf
from omegaconf.basecontainer import BaseContainer
from pytest import MonkeyPatch, fixture, mark, raises, warns

from hydra import initialize
from hydra._internal import authorization
from hydra._internal.authorization import (
    _GRANT_FIELDS,
    _POLICY_FIELDS,
    _SESSIONS,
    _SETTINGS,
    _effective_policy,
    _open_initialization_session,
    authorization_worker_context,
)
from hydra._internal.core_plugins.basic_launcher import BasicLauncher
from hydra._internal.logging_config import configure_logging
from hydra.authorization import (
    LEGACY,
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
    AuthorizationPolicy,
    replace,
)
from hydra.core import utils as core_utils
from hydra.core.global_hydra import GlobalHydra
from hydra.core.plugins import Plugins
from hydra.core.singleton import Singleton
from hydra.errors import HydraException, InstantiationException
from hydra.plugins.launcher import Launcher
from hydra.types import HydraContext
from hydra.utils import execution_whitelist, instantiate

UNSAFE = UNSAFE_DISABLE_AUTHORIZATION_CHECKS
CHECKS_OFF = (
    "Hydra's authorization checks are off. Configs can run any code. Use this only "
    "with configs you trust."
)
SOURCES = "allowed_search_path_entries"

fields = mark.parametrize("field", _GRANT_FIELDS)


@fixture(autouse=True)
def _restore(hydra_restore_singletons: Any) -> Iterator[None]:
    assert _SESSIONS == []
    yield
    assert authorization._AUTHORIZATION_FRAMES.get() == ()


def grant(field: str, entry: str) -> Any:
    return _GRANT_FIELDS[field].normalize(field, entry)


def defaults(field: str) -> tuple[Any, ...]:
    return _GRANT_FIELDS[field].default_grants


def in_thread(function: Callable[[], Any]) -> Any:
    """Run in a thread with an empty context, as an application's thread has."""
    from contextvars import Context

    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(Context().run, function).result()


def active(field: str) -> Any:
    return getattr(_effective_policy(), field)


def policy(field: str, value: Any) -> AuthorizationPolicy:
    return AuthorizationPolicy(**{field: value})


# The field table


@fields
@mark.parametrize("release_1_5", [False, True])
def test_every_field_combines_by_the_same_rules(
    field: str, release_1_5: bool, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(authorization, "_release_rejects_legacy", lambda: release_1_5)
    a, b = grant(field, "pkg://a"), grant(field, "pkg://b")
    default = defaults(field)
    outer_and_expected: list[tuple[Any, Any, Any]] = [
        # outer value, result of an inner [b], result of an inner replace([b])
        (None, (*default, b), (b,)),
        ([], (*default, b), (b,)),
        (["pkg://a"], (*default, a, b), (b,)),
        (replace(["pkg://a"]), (a, b), (b,)),
        (replace([]), (b,), (b,)),
        (UNSAFE, UNSAFE, (b,)),
    ]
    if not release_1_5:
        outer_and_expected.append((LEGACY, (*default, b), (b,)))
    for outer, added, replaced in outer_and_expected:
        with policy(field, outer):
            before = active(field)
            with policy(field, ["pkg://b"]):
                assert active(field) == added
            with policy(field, replace(["pkg://b"])):
                assert active(field) == replaced
            with policy(field, UNSAFE):
                assert active(field) is UNSAFE
            with AuthorizationPolicy():
                assert active(field) == before
    others = [name for name in _POLICY_FIELDS if name != field]
    unchanged = [getattr(_effective_policy(), name) for name in others]
    with policy(field, ["pkg://b"]):
        assert [getattr(_effective_policy(), name) for name in others] == unchanged


@mark.parametrize("setting", _SETTINGS)
def test_every_setting_inherits_and_can_change(setting: str) -> None:
    assert active(setting) is None
    for outer in (True, False):
        with policy(setting, outer):
            with AuthorizationPolicy():
                assert active(setting) is outer
            with policy(setting, not outer):
                assert active(setting) is not outer
    with raises(TypeError, match=f"{setting} must be None or a bool"):
        policy(setting, "yes")


def test_constructor_accepts_exactly_the_fields_of_the_table() -> None:
    import inspect

    assert tuple(inspect.signature(AuthorizationPolicy).parameters) == _POLICY_FIELDS
    with raises(TypeError, match="unexpected keyword argument 'plugins'"):
        cast(Any, AuthorizationPolicy)(plugins=[])


@fields
def test_every_field_rejects_values_that_are_not_lists(field: str) -> None:
    # The keys of a mapping would be granted, whatever its values say.
    for wrong in ({"pkg://a": False}, 1, b"pkg://a"):
        with raises(TypeError, match=f"Invalid {field}: expected a sequence"):
            policy(field, wrong)
    with raises(TypeError, match="expects a sequence of grant strings"):
        replace(cast(Any, {"pkg://a": False}))
    for entry in (1, "", *defaults(field)):
        with raises((TypeError, InstantiationException)):
            policy(field, [entry])


def test_default_plugin_grants_enter_only_as_the_default_and_after_legacy() -> None:
    token = authorization._OFFICIAL_PLUGINS
    assert copy.deepcopy(token) is token
    assert pickle.loads(pickle.dumps(token)) is token  # nosec B301: trusted test data
    # A policy does not carry the token, so it cannot bring it back after replace().
    listed = AuthorizationPolicy(allowed_plugins=["a"])
    assert listed._delta.allowed_plugins == ("a",)
    with listed:
        assert active("allowed_plugins") == (token, "a")
        with policy("allowed_plugins", replace(["b"])), listed:
            assert active("allowed_plugins") == ("b", "a")


def test_workers_receive_expanded_default_grants(monkeypatch: MonkeyPatch) -> None:
    calls: list[int] = []

    def official() -> tuple[str, ...]:
        calls.append(1)
        return ("official:Plugin",)

    monkeypatch.setattr(authorization._OFFICIAL_PLUGINS, "expand", official)
    with policy("allowed_plugins", ["mine:Plugin"]):
        bootstrap = Plugins._worker_bootstrap()
    expanded = ("official:Plugin", "mine:Plugin")
    assert bootstrap.policy.allowed_plugins == expanded
    calls.clear()
    with authorization_worker_context(bootstrap):
        assert active("allowed_plugins") == expanded
        assert Plugins._worker_bootstrap().policy == bootstrap.policy
    assert calls == []


def _every_field(value: Callable[[str], Any], setting: bool) -> dict[str, Any]:
    return {
        **{name: value(name) for name in _GRANT_FIELDS},
        **dict.fromkeys(_SETTINGS, setting),
    }


def test_policies_copy_and_pickle_every_field() -> None:
    everything = _every_field(lambda name: [f"pkg://{name}"], False)
    for kwargs in (
        everything,
        _every_field(lambda _: replace(["pkg://a"]), False),
        _every_field(lambda _: UNSAFE, True),
        _every_field(lambda _: LEGACY, True),
        {},
    ):
        original = AuthorizationPolicy(**kwargs)
        with original:
            expected = _effective_policy()
            payload = pickle.dumps(original)
        restored = pickle.loads(payload)  # nosec B301: trusted test data
        for copied in (restored, copy.copy(original), copy.deepcopy(original)):
            assert _effective_policy() == authorization._default_policy()
            with copied:
                assert _effective_policy() == expected


@mark.parametrize(
    "restricted",
    [*[{name: []} for name in _GRANT_FIELDS], *[{name: False} for name in _SETTINGS]],
    ids=str,
)
def test_any_restriction_needs_a_worker_policy(restricted: dict[str, Any]) -> None:
    assert not authorization._bootstrap_required(_effective_policy())
    with AuthorizationPolicy(**restricted):
        assert authorization._bootstrap_required(_effective_policy())


# Factories


def test_strict_checks_every_field_and_accepts_more_grants() -> None:
    with AuthorizationPolicy.strict():
        for name in _GRANT_FIELDS:
            assert active(name) == defaults(name)
        assert active("authorize_from_overrides") is None
        with policy(SOURCES, ["pkg://a"]):
            assert active(SOURCES) == ("pkg://a",)
    with policy(SOURCES, ["pkg://a"]), AuthorizationPolicy.strict():
        assert active(SOURCES) == ("pkg://a",)
    with policy(SOURCES, UNSAFE), AuthorizationPolicy.strict():
        assert active(SOURCES) is UNSAFE
    documentation = AuthorizationPolicy.strict.__doc__
    assert documentation is not None
    for phrase in ("official plugins", "can add grants", "replace([])"):
        assert phrase in documentation


def test_disabling_all_checks_covers_every_field() -> None:
    with warns(UserWarning) as caught, AuthorizationPolicy.unsafe_disable_all_checks():
        assert all(active(name) is UNSAFE for name in _GRANT_FIELDS)
        assert active("legacy_plugin_discovery") is True
        assert active("authorize_from_overrides") is None
    assert [str(w.message) for w in caught] == [CHECKS_OFF]
    assert caught[0].filename == __file__


def _checks_off_warnings(function: Callable[[], Any]) -> int:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        function()
    return [str(w.message) for w in caught].count(CHECKS_OFF)


def test_disabling_all_checks_warns_once_per_run() -> None:
    unsafe = AuthorizationPolicy.unsafe_disable_all_checks()
    copied = pickle.loads(pickle.dumps(unsafe))  # nosec B301: trusted test data

    def enter() -> None:
        with copied:
            pass

    def run() -> None:
        with unsafe:
            main = _open_initialization_session(closes_on_clear=False)
        enter()
        in_thread(enter)
        with initialize():
            enter()
        with authorization_worker_context(Plugins._worker_bootstrap()):
            enter()
        main.close()

    def announce_inside_a_session() -> None:
        with initialize():
            enter()
            enter()

    assert _checks_off_warnings(run) == 1
    # Another run warns again.
    assert _checks_off_warnings(run) == 1
    assert _checks_off_warnings(announce_inside_a_session) == 1
    # One unsafe value on its own does not warn.
    assert _checks_off_warnings(policy(SOURCES, UNSAFE).__enter__) == 0
    authorization._AUTHORIZATION_FRAMES.set(())


def test_checks_off_warning_as_an_error_leaves_the_checks_on() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for _ in range(2):
            with raises(UserWarning, match="checks are off"):
                with AuthorizationPolicy.unsafe_disable_all_checks():
                    pass
    assert active(SOURCES) is LEGACY


def test_authorization_policy_cannot_be_subclassed() -> None:
    with raises(TypeError, match="cannot be subclassed"):
        type("Custom", (AuthorizationPolicy,), {})


@mark.parametrize(
    "version, rejects",
    [
        ("1.4.0rc4", False),
        ("1.4.0.post1", False),
        ("1.4.0+local.1", False),
        ("1.5.0a1", True),
        ("1.5.0b2.dev3", True),
        ("1.5.0rc1.dev3", True),
        ("1.5.0rc1.post1+abc", True),
        ("1.5.1.post2.dev1", True),
        ("2.0", True),
    ],
)
def test_release_check_understands_every_version_form(
    version: str, rejects: bool, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr("hydra.__version__", version)
    assert authorization._release_rejects_legacy() is rejects


# Leaving a policy


def test_leaving_a_policy_keeps_policies_entered_after_it() -> None:
    @cast(Any, __import__("contextlib").contextmanager)
    def holds_a_policy() -> Iterator[None]:
        with policy(SOURCES, ["pkg://held"]):
            yield

    held = cast(Any, holds_a_policy())
    held.__enter__()
    strict = policy(SOURCES, replace([]))
    with strict:
        held.__exit__(None, None, None)
        assert active(SOURCES) == ()
    assert active(SOURCES) is LEGACY


def test_leaving_an_unsafe_policy_out_of_order_ends_it() -> None:
    unsafe, strict = policy(SOURCES, UNSAFE), policy(SOURCES, replace([]))
    unsafe.__enter__()
    strict.__enter__()
    unsafe.__exit__()
    assert active(SOURCES) == ()
    strict.__exit__()
    assert active(SOURCES) is LEGACY


def test_leaving_a_reused_policy_removes_its_innermost_entry() -> None:
    reused = policy(SOURCES, ["pkg://a"])
    with reused, policy(SOURCES, replace([])), reused:
        assert active(SOURCES) == ("pkg://a",)
        reused.__exit__()
        assert active(SOURCES) == ()
        reused.__enter__()


def test_leaving_a_policy_that_is_not_active_is_an_error() -> None:
    entered = AuthorizationPolicy()
    with raises(RuntimeError, match="not active in this context"):
        entered.__exit__()
    with entered:
        # Another thread did not enter it.
        with raises(RuntimeError, match="not active in this context"):
            in_thread(entered.__exit__)


# Config loading


@mark.parametrize("scope", [AuthorizationPolicy(), execution_whitelist("a.b")])
def test_config_loading_cannot_enter_or_leave_a_checked_policy(scope: Any) -> None:
    outer = policy(SOURCES, replace([]))
    with outer:
        with authorization._config_load_guard():
            with raises(HydraException, match="Cannot activate an authorization"):
                scope.__enter__()
            with raises(HydraException, match="Cannot leave an authorization policy"):
                outer.__exit__()
        assert active(SOURCES) == ()


def test_config_loading_cannot_clear_a_checked_session() -> None:
    initialize(authorization=policy(SOURCES, []))
    with authorization._config_load_guard():
        with raises(HydraException, match="Cannot clear GlobalHydra"):
            GlobalHydra.instance().clear()
    assert GlobalHydra.instance().is_initialized()
    assert active(SOURCES) == ()
    GlobalHydra.instance().clear()
    assert active(SOURCES) is LEGACY


def test_config_loading_cannot_start_a_launcher_job_under_a_checked_policy() -> None:
    [bootstrap] = _bootstraps([])
    with policy(SOURCES, replace(["pkg://a"])):
        sessions = list(_SESSIONS)
        with authorization._config_load_guard():
            with raises(HydraException, match="Cannot start a launcher job"):
                with authorization_worker_context(bootstrap):
                    raise AssertionError("the job must not start")
        assert _SESSIONS == sessions
        assert active(SOURCES) == ("pkg://a",)
    assert active(SOURCES) is LEGACY


def test_config_loading_cannot_start_an_initializer_before_closing_a_session() -> None:
    with policy(SOURCES, replace(["pkg://a"])):
        initialize()
        # Code that replaces GlobalHydra instead of clearing it leaves a stale session.
        Singleton._instances.pop(GlobalHydra)
        sessions = list(_SESSIONS)
        assert len(sessions) == 1
        with authorization._config_load_guard():
            with raises(HydraException, match="Cannot start an initializer"):
                initialize()
        assert _SESSIONS == sessions
        assert active(SOURCES) == ("pkg://a",)
        sessions[0].close()
    assert active(SOURCES) is LEGACY


def test_config_loading_warns_when_it_starts_a_launcher_job_under_legacy() -> None:
    [bootstrap] = _bootstraps(LEGACY)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        authorization._warned().clear()
        with authorization._config_load_guard():
            with authorization_worker_context(bootstrap):
                pass
    messages = [str(w.message) for w in caught]
    assert sum("can start a launcher job only because" in m for m in messages) == 1
    assert _SESSIONS == []


_GRANTS_ON_IMPORT = """
from hydra._internal.core_plugins.basic_launcher import BasicLauncher
from hydra.core.config_store import ConfigStore
from hydra.core.plugins import Plugins
from hydra.utils import execution_whitelist


class FromSource(BasicLauncher):
    pass


Plugins.instance().register(FromSource)
with execution_whitelist("a.b"):
    pass
ConfigStore.instance().store(name="stored", node={"value": 1})
"""


@mark.parametrize("scheme", ["pkg", "structured"])
@mark.parametrize("checked", [False, True])
def test_config_package_may_register_plugins_only_when_nothing_is_checked(
    scheme: str, checked: bool, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from hydra import compose

    name = f"registers_on_import_{scheme}_{checked}"
    (tmp_path / name).mkdir()
    (tmp_path / name / "__init__.py").write_text(_GRANTS_ON_IMPORT, encoding="utf-8")
    (tmp_path / name / "stored.yaml").write_text("value: 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    # One checked category is enough, whichever it is.
    scope = AuthorizationPolicy(execution_whitelist=[] if checked else None)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        refused = raises(HydraException, match="Cannot register a plugin while")
        with refused if checked else nullcontext():
            with initialize(
                config_search_path=[f"{scheme}://{name}"], authorization=scope
            ):
                assert compose("stored").value == 1
    legacy = [str(w.message) for w in caught if "ran while loading" in str(w.message)]
    assert len(legacy) == (0 if checked else 2)


def test_config_loading_warns_once_when_every_category_is_legacy() -> None:
    class Registered(BasicLauncher):
        pass

    def load() -> None:
        with authorization._config_load_guard():
            with policy(SOURCES, []):
                assert active(SOURCES) == ()
                # A load that starts under the policy refuses what it can change.
                with authorization._config_load_guard():
                    with raises(HydraException, match="Cannot activate"):
                        AuthorizationPolicy().__enter__()
            Plugins.instance().register(Registered)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        authorization._warned().clear()
        load()
        load()
    messages = [str(w.message) for w in caught]
    assert len(messages) == 2, messages
    assert sum("can register a plugin only because" in m for m in messages) == 1
    assert Registered in Plugins.instance().discover(Launcher)


# Sessions and threads


def test_thread_started_by_a_session_sees_its_policy() -> None:
    with ThreadPoolExecutor(max_workers=1) as before_session:
        before_session.submit(int).result()
        with initialize(authorization=policy(SOURCES, ["pkg://a"])):
            for run in (in_thread, lambda f: before_session.submit(f).result()):
                assert run(lambda: active(SOURCES)) == ("pkg://a",)
                # A thread's own list combines with the grants of the session.
                with_own = _with(policy(SOURCES, ["pkg://b"]), lambda: active(SOURCES))
                assert run(with_own) == ("pkg://a", "pkg://b")
        # A thread that outlives the session gets the default.
        assert before_session.submit(lambda: active(SOURCES)).result() is LEGACY


def _with(scope: Any, function: Callable[[], Any]) -> Callable[[], Any]:
    def call() -> Any:
        with scope:
            return function()

    return call


@fields
@mark.parametrize("own", [[], replace([])], ids=["list", "replace"])
def test_unsafe_session_does_not_disable_checks_of_another_thread(
    field: str, own: Any
) -> None:
    other = next(name for name in _GRANT_FIELDS if name != field)
    checked = defaults(field) if own == [] else ()

    def thread() -> None:
        with AuthorizationPolicy(**{field: own}):
            assert active(field) == checked
            # The session decides categories that this thread does not mention.
            assert active(other) is UNSAFE
            with policy(field, UNSAFE):
                assert active(field) is UNSAFE
        assert active(field) is UNSAFE

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        session = initialize(
            authorization=AuthorizationPolicy.unsafe_disable_all_checks()
        )
    with session:
        in_thread(thread)
        # In the context that opened the session, a list adds nothing to unsafe.
        with policy(field, []):
            assert active(field) is UNSAFE


@mark.parametrize(
    "own, session, expected",
    [
        (replace([]), ["pkg://extra"], ()),
        (replace(["pkg://a"]), ["pkg://extra"], ("pkg://a",)),
        (["pkg://a"], ["pkg://extra"], ("pkg://a", "pkg://extra")),
        (replace(["pkg://a"]), replace([]), ()),
        (["pkg://a"], replace([]), ()),
    ],
)
@mark.parametrize("in_copied_context", [False, True])
def test_later_session_of_another_context_only_narrows_the_policy(
    own: Any, session: Any, expected: Any, in_copied_context: bool
) -> None:
    def open_session() -> None:
        initialize(
            authorization=AuthorizationPolicy(
                allowed_search_path_entries=session,
                authorize_from_overrides=True,
            )
        )

    with authorization._isolated_sessions():
        with AuthorizationPolicy(
            allowed_search_path_entries=own, authorize_from_overrides=False
        ):
            _open_initialization_session(closes_on_clear=False)
            GlobalHydra.instance().clear()
            if in_copied_context:
                copy_context().run(open_session)
            else:
                in_thread(open_session)
            assert active(SOURCES) == expected
            assert _effective_policy().authorize_from_overrides is False
            # A policy that this context enters later applies on top.
            with policy(SOURCES, ["pkg://late"]):
                assert active(SOURCES) == (*expected, "pkg://late")
        assert _effective_policy().authorize_from_overrides is True


def test_later_session_of_another_thread_cannot_widen_a_plugin_replacement() -> None:
    def open_session() -> None:
        # Does not discover plugins, so the plugins need not exist.
        with AuthorizationPolicy(allowed_plugins=["pkg:Extra"]):
            _open_initialization_session(closes_on_clear=False)

    with authorization._isolated_sessions():
        with AuthorizationPolicy(allowed_plugins=replace(["pkg:Mine"])):
            _open_initialization_session(closes_on_clear=False)
            GlobalHydra.instance().clear()
            in_thread(open_session)
            assert active("allowed_plugins") == ("pkg:Mine",)
        assert "pkg:Extra" in active("allowed_plugins")


@mark.parametrize(
    "own, session, expected",
    [
        (["app.*"], ["app.make"], ("app.make",)),
        (["app.make"], ["app.*"], ("app.make",)),
        (["app.*"], ["app.sub.*", "other.*"], ("app.sub.*",)),
        (["app.*", "a.b"], ["app.*", "a.b"], ("app.*", "a.b")),
        (["app.*"], ["app"], ()),
        (["app.*"], ["application.*"], ()),
    ],
)
def test_execution_patterns_of_two_contexts_keep_what_both_allow(
    own: Any, session: Any, expected: Any
) -> None:
    def open_session() -> None:
        with policy("execution_whitelist", replace(session)):
            _open_initialization_session(closes_on_clear=False)

    with authorization._isolated_sessions():
        with policy("execution_whitelist", replace(own)):
            _open_initialization_session(closes_on_clear=False)
            GlobalHydra.instance().clear()
            in_thread(open_session)
            assert active("execution_whitelist") == expected


def test_source_that_looks_like_a_pattern_covers_nothing_else() -> None:
    common = authorization._common_grants
    assert common(SOURCES, ("file:///a.*",), ("file:///a.b",)) == ()


def test_default_plugins_after_a_replacement_survive_a_session_of_another_thread(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(authorization._OFFICIAL_PLUGINS, "expand", lambda: ("pkg:A",))

    def open_session() -> None:
        with policy("allowed_plugins", []):
            _open_initialization_session(closes_on_clear=False)

    with authorization._isolated_sessions(), warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with (
            policy("allowed_plugins", replace([])),
            policy("allowed_plugins", LEGACY),
            policy("allowed_plugins", []),
        ):
            _open_initialization_session(closes_on_clear=False)
            GlobalHydra.instance().clear()
            in_thread(open_session)
            assert active("allowed_plugins") == ("pkg:A",)


@mark.parametrize("value", [UNSAFE, LEGACY])
def test_later_session_of_another_thread_keeps_checks_of_an_invocation(
    value: Any,
) -> None:
    with policy(SOURCES, ["pkg://a"]):
        main = _open_initialization_session(closes_on_clear=False)
    with policy(SOURCES, ["pkg://a"]) as again:
        # hydra.main() enters its policy and then opens its session.
        inner = _open_initialization_session(closes_on_clear=False)
        in_thread(lambda: initialize(authorization=policy(SOURCES, value)))
        assert in_thread(lambda: active(SOURCES)) is value
        assert active(SOURCES) == ("pkg://a",)
        inner.close()
        assert again._delta.allowed_search_path_entries == ("pkg://a",)
    main.close()
    assert _SESSIONS == []


def test_copied_context_belongs_to_the_session() -> None:
    with initialize(authorization=policy(SOURCES, UNSAFE)):
        copied = copy_context()
        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(
                copied.run, _with(policy(SOURCES, []), lambda: active(SOURCES))
            ).result()
    assert result is UNSAFE


def test_session_opened_in_an_event_loop_is_foreign_outside_it() -> None:
    async def open_session() -> None:
        initialize(authorization=policy(SOURCES, UNSAFE))

    asyncio.run(open_session())
    assert active(SOURCES) is UNSAFE
    with policy(SOURCES, []):
        assert active(SOURCES) == ()
    GlobalHydra.instance().clear()


def test_function_style_initialize_keeps_the_policy_until_cleared() -> None:
    with policy(SOURCES, ["pkg://a"]):
        initialize()
    for look in (lambda: active(SOURCES), lambda: in_thread(lambda: active(SOURCES))):
        assert look() == ("pkg://a",)
    GlobalHydra.instance().clear()
    assert active(SOURCES) is LEGACY


def test_restoring_state_does_not_change_the_session() -> None:
    for closes_on_clear in (True, False):
        before = copy.deepcopy(Singleton.get_state())
        with policy(SOURCES, []) as checked:
            session = _open_initialization_session(closes_on_clear)
            with session:
                GlobalHydra.instance().hydra = cast(Any, object())
                during = copy.deepcopy(
                    {**Singleton.get_state(), "instances": before["instances"]}
                )
                for state in (during, before):
                    Singleton.set_state(copy.deepcopy(state))
                    assert active(SOURCES) == ()
                    assert in_thread(lambda: active(SOURCES)) == ()
                GlobalHydra.set_instance(GlobalHydra.instance())
                assert in_thread(lambda: active(SOURCES)) == ()
            session.close()
        assert checked is not None
        assert active(SOURCES) is LEGACY


def test_registration_survives_restoring_state_in_a_session() -> None:
    class First(BasicLauncher):
        pass

    class Second(BasicLauncher):
        pass

    Plugins.instance().register(First)
    with initialize(authorization=policy("allowed_plugins", [])):
        Singleton.set_state(copy.deepcopy(Singleton.get_state()))
        Plugins.instance().register(Second)
        assert {First, Second} <= set(Plugins.instance().discover(Launcher))
    assert Second not in Plugins.instance().discover(Launcher)


def test_clear_in_an_invocation_keeps_its_policy() -> None:
    with policy(SOURCES, []):
        main = _open_initialization_session(closes_on_clear=False)
        with main:
            GlobalHydra.instance().clear()
            assert in_thread(lambda: active(SOURCES)) == ()
            # The task may use its own session, and leave it open.
            initialize(authorization=policy(SOURCES, ["pkg://task"]))
            assert in_thread(lambda: active(SOURCES)) == ("pkg://task",)
        main.close()
    assert _SESSIONS == []
    assert not GlobalHydra.instance().is_initialized()


def test_context_exit_closes_a_session_opened_after_clear() -> None:
    plugins = Plugins.instance()

    class Scoped(BasicLauncher):
        pass

    with initialize():
        GlobalHydra.instance().clear()
        initialize(authorization=policy(SOURCES, []))
        plugins.register(Scoped)
    assert _SESSIONS == []
    assert not GlobalHydra.instance().is_initialized()
    assert Scoped not in Plugins.instance().class_name_to_class.values()


def test_context_exit_restores_state_when_global_hydra_was_replaced() -> None:
    original = GlobalHydra.instance()
    with initialize(authorization=policy(SOURCES, [])):
        GlobalHydra.set_instance(object.__new__(GlobalHydra))
        GlobalHydra.instance().hydra = None
        initialize(authorization=policy(SOURCES, UNSAFE))
    assert _SESSIONS == []
    assert GlobalHydra.instance() is original
    assert not original.is_initialized()
    assert active(SOURCES) is LEGACY


def test_new_session_closes_a_stale_one() -> None:
    initialize(authorization=policy(SOURCES, UNSAFE))
    Singleton._instances.pop(GlobalHydra)
    # The session is stale, but it applies until it is replaced.
    assert active(SOURCES) is UNSAFE
    with initialize():
        assert active(SOURCES) is LEGACY
    assert _SESSIONS == []


def test_nested_initializer_during_plugin_discovery(monkeypatch: MonkeyPatch) -> None:
    original = Plugins._initialize
    seen: list[Any] = []

    def discover(self: Plugins) -> None:
        if not seen:
            seen.append(None)
            # Clearing cannot end a session that its initializer is still opening.
            GlobalHydra.instance().clear()
            with initialize(authorization=policy(SOURCES, ["pkg://nested"])):
                seen.append(active(SOURCES))
            seen.append(active(SOURCES))
        original(self)

    monkeypatch.setattr(Plugins, "_initialize", discover)
    Singleton._instances.pop(Plugins, None)
    with initialize(authorization=policy(SOURCES, ["pkg://outer"])):
        assert active(SOURCES) == ("pkg://outer",)
        assert len(_SESSIONS) == 1
    assert seen == [None, ("pkg://outer", "pkg://nested"), ("pkg://outer",)]


def test_failed_initializer_leaves_no_session(monkeypatch: MonkeyPatch) -> None:
    def fail(self: Plugins) -> None:
        # Left open by the code that discovery ran.
        monkeypatch.setattr(Plugins, "_initialize", original)
        initialize(authorization=policy(SOURCES, UNSAFE))
        raise RuntimeError("discovery failed")

    original = Plugins._initialize
    monkeypatch.setattr(Plugins, "_initialize", fail)
    Singleton._instances.pop(Plugins, None)
    with raises(RuntimeError, match="discovery failed"):
        initialize(authorization=policy(SOURCES, []))
    assert _SESSIONS == []
    assert active(SOURCES) is LEGACY
    assert not GlobalHydra.instance().is_initialized()


def test_overlapping_sessions_closed_out_of_order_restore_the_first_state() -> None:
    class InFirst(BasicLauncher):
        pass

    class InSecond(BasicLauncher):
        pass

    def names() -> set[str]:
        plugins = Plugins.instance().plugin_type_to_subclass_list
        return {c.__name__ for c in plugins[Launcher]}

    before = names()
    with policy(SOURCES, ["pkg://first"]):
        first = _open_initialization_session(closes_on_clear=False)
    Plugins.instance().register(InFirst)
    with policy(SOURCES, ["pkg://second"]):
        second = _open_initialization_session(closes_on_clear=False)
    Plugins.instance().register(InSecond)
    first.close()
    # The second session is still in use, so nothing changes yet.
    assert active(SOURCES) == ("pkg://first", "pkg://second")
    assert {"InFirst", "InSecond"} <= names()
    second.close()
    assert active(SOURCES) is LEGACY
    assert names() == before
    first.close()
    assert _SESSIONS == []


def test_two_threads_that_close_one_session_restore_once(
    monkeypatch: MonkeyPatch,
) -> None:
    together = Barrier(2)

    class Sessions(list[Any]):
        def index(self, *args: Any) -> int:
            # Without a lock both threads get here before one of them removes it.
            with suppress(BrokenBarrierError):
                together.wait(timeout=0.5)
            return super().index(*args)

    sessions = Sessions()
    monkeypatch.setattr(authorization, "_SESSIONS", sessions)
    session = _open_initialization_session(closes_on_clear=False)
    restored: list[int] = []
    session.restores.append(lambda: restored.append(1))
    with ThreadPoolExecutor(2) as pool:
        for closing in [pool.submit(session.close) for _ in range(2)]:
            closing.result()
    assert restored == [1]
    assert sessions == []


def test_session_that_opens_while_another_closes_captures_the_restored_state() -> None:
    class InClosing(BasicLauncher):
        pass

    def names() -> set[str]:
        plugins = Plugins.instance().plugin_type_to_subclass_list
        return {c.__name__ for c in plugins[Launcher]}

    before = names()
    restoring, opened = Event(), Event()
    overlapped: list[bool] = []

    def pause() -> None:
        restoring.set()
        # Without a lock the other session opens now and captures the old state.
        overlapped.append(opened.wait(timeout=0.5))

    def open_while_closing() -> Any:
        assert restoring.wait(timeout=10)
        session = _open_initialization_session(closes_on_clear=False)
        opened.set()
        return session

    with authorization._isolated_sessions(), ThreadPoolExecutor(2) as pool:
        closing = _open_initialization_session(closes_on_clear=False)
        Plugins.instance().register(InClosing)
        closing.restores.insert(0, pause)
        opening = pool.submit(open_while_closing)
        pool.submit(closing.close).result(timeout=30)
        opening.result(timeout=30).close()
        assert overlapped == [False]
        assert names() == before
        assert _SESSIONS == []


def test_overlapping_worker_jobs_restore_the_first_state() -> None:
    instances = Singleton._instances
    with policy(SOURCES, []):
        bootstrap = Plugins._worker_bootstrap()
        state = Singleton.get_state()
    first = authorization_worker_context(bootstrap)
    second = authorization_worker_context(bootstrap)
    first.__enter__()
    Singleton.set_state(copy.deepcopy(state))
    second.__enter__()
    Singleton.set_state(copy.deepcopy(state))
    first.__exit__(None, None, None)
    assert in_thread(lambda: active(SOURCES)) == ()
    second.__exit__(None, None, None)
    assert in_thread(lambda: active(SOURCES)) is LEGACY
    assert Singleton._instances is instances


def _run_beside_a_worker_job(
    first: Any, second: Any, check: Callable[[], None]
) -> list[Any]:
    """Enter the context of `first` in a thread and `second` here, while it is open."""
    entered, release = Event(), Event()
    seen: list[Any] = []

    def job() -> None:
        try:
            with authorization_worker_context(first):
                entered.set()
                assert release.wait(10)
                seen.append(active(SOURCES))
        except BaseException as error:  # reported by the assertions below
            seen.append(error)
        finally:
            entered.set()

    thread = Thread(target=job)
    thread.start()
    try:
        assert entered.wait(10)
        check()
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    return seen


def _bootstraps(*values: Any) -> list[Any]:
    bootstraps = []
    for value in values:
        with policy(SOURCES, value):
            bootstraps.append(Plugins._worker_bootstrap())
    return bootstraps


@mark.parametrize("second", [["pkg://a"], []], ids=["other_policy", "same_policy"])
def test_worker_job_is_refused_while_another_thread_has_a_job(second: Any) -> None:
    first, second = _bootstraps([], second)
    instances, resolvers = Singleton._instances, BaseContainer._resolvers

    def check() -> None:
        sessions = list(_SESSIONS)
        frames = authorization._AUTHORIZATION_FRAMES.get()
        with raises(HydraException, match="another thread"):
            with authorization_worker_context(second):
                raise AssertionError("the second job must not start")
        assert _SESSIONS == sessions
        assert authorization._AUTHORIZATION_FRAMES.get() is frames
        assert Singleton._instances is instances
        assert BaseContainer._resolvers is resolvers

    assert _run_beside_a_worker_job(first, second, check) == [()]
    assert _SESSIONS == []
    assert active(SOURCES) is LEGACY


def test_worker_job_is_refused_while_another_thread_has_an_initializer() -> None:
    [bootstrap] = _bootstraps([])

    def job() -> None:
        with authorization_worker_context(bootstrap):
            raise AssertionError("the job must not start")

    with initialize(authorization=policy(SOURCES, ["pkg://outer"])):
        sessions = list(_SESSIONS)
        with raises(HydraException, match="another thread"):
            in_thread(job)
        assert _SESSIONS == sessions
        assert active(SOURCES) == ("pkg://outer",)
        assert in_thread(lambda: active(SOURCES)) == ("pkg://outer",)
    assert _SESSIONS == []
    assert active(SOURCES) is LEGACY


_FORK_APP = """
import multiprocessing, threading
from hydra import initialize
from hydra._internal.authorization import authorization_worker_context
from hydra.core.plugins import Plugins
from hydra.errors import HydraException

bootstrap = Plugins._worker_bootstrap()


def job_in_a_new_thread():
    result = []

    def run():
        try:
            with authorization_worker_context(bootstrap):
                result.append("started")
        except HydraException:
            result.append("refused")

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    return result[0]


def child(queue):
    with authorization_worker_context(bootstrap):
        queue.put(("job", "started"))
        queue.put(("new thread", job_in_a_new_thread()))


def fork_from_a_helper_thread(queue):
    process = multiprocessing.get_context("fork").Process(target=child, args=(queue,))
    process.start()
    process.join()


with initialize(version_base=None):
    queue = multiprocessing.get_context("fork").Queue()
    helper = threading.Thread(target=fork_from_a_helper_thread, args=(queue,))
    helper.start()
    helper.join()
    for _ in range(2):
        print(*queue.get(timeout=30))
"""


@mark.skipif(sys.platform != "linux", reason="fork is reliable beside threads on Linux")
def test_forked_process_ignores_the_sessions_of_its_parent(tmp_path: Path) -> None:
    script = tmp_path / "fork_app.py"
    script.write_text(_FORK_APP, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-W", "ignore", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["job started", "new thread refused"]


_FORK_WHILE_LOCKED_APP = """\
import multiprocessing, threading
from hydra._internal import authorization
from hydra._internal.authorization import authorization_worker_context
from hydra.core.plugins import Plugins

bootstrap = Plugins._worker_bootstrap()
locked, release = threading.Event(), threading.Event()

def hold_the_lock():
    with authorization._SESSION_LOCK:
        locked.set()
        release.wait()

def job():
    with authorization_worker_context(bootstrap):
        print("job ran", flush=True)

if __name__ == "__main__":
    holder = threading.Thread(target=hold_the_lock)
    holder.start()
    locked.wait()
    child = multiprocessing.get_context("fork").Process(target=job)
    child.start()
    child.join(20)
    print("exit code", child.exitcode, flush=True)
    child.kill()
    release.set()
"""


@mark.skipif(sys.platform != "linux", reason="fork is reliable beside threads on Linux")
def test_process_forked_while_the_session_lock_is_held_runs_a_job(
    tmp_path: Path,
) -> None:
    script = tmp_path / "fork_while_locked_app.py"
    script.write_text(_FORK_WHILE_LOCKED_APP, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-W", "ignore", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["job ran", "exit code 0"]


def test_nested_worker_job_may_use_another_policy() -> None:
    first, second = _bootstraps([], ["pkg://a"])
    with authorization_worker_context(first):
        with authorization_worker_context(second):
            assert active(SOURCES) == ("pkg://a",)
        assert active(SOURCES) == ()
    assert _SESSIONS == []


def test_reused_worker_drops_what_a_job_left_open() -> None:
    with policy(SOURCES, []):
        bootstrap = Plugins._worker_bootstrap()
    for _ in range(2):
        with authorization_worker_context(bootstrap):
            assert active(SOURCES) == ()
            GlobalHydra.instance().clear()
            assert in_thread(lambda: active(SOURCES)) == ()
            policy(SOURCES, UNSAFE).__enter__()
            initialize()
            assert in_thread(lambda: active(SOURCES)) is UNSAFE
        assert _SESSIONS == []
        assert active(SOURCES) is LEGACY
        assert not GlobalHydra.instance().is_initialized()
        assert authorization._AUTHORIZATION_FRAMES.get() == ()


@fixture
def outer_session() -> Iterator[None]:
    with initialize(authorization=policy(SOURCES, ["pkg://outer"])):
        yield
        assert active(SOURCES) == ("pkg://outer",)
        assert len(_SESSIONS) == 1
        assert GlobalHydra.instance().is_initialized()


@fixture
def isolated(outer_session: Any) -> Iterator[None]:
    from hydra.extra.pytest_plugin import hydra_restore_singletons

    yield from cast(Any, hydra_restore_singletons).__wrapped__()


@mark.parametrize("leaves_open", [False, True])
def test_restore_fixture_protects_an_outer_session(
    isolated: Any, leaves_open: bool
) -> None:
    GlobalHydra.instance().clear()
    assert active(SOURCES) == ("pkg://outer",)
    if leaves_open:
        initialize(authorization=policy(SOURCES, UNSAFE))
        assert active(SOURCES) is UNSAFE


# Workers


class _Claims(BasicLauncher):
    constructed = False

    def __init__(self, **kwargs: Any) -> None:
        type(self).constructed = True
        super().__init__()
        self.__dict__.update(kwargs)


class _DoesNotClaim(_Claims):
    supports_authorization_bootstrap = False


def test_launcher_support_is_read_from_the_class() -> None:
    def launch(clazz: type) -> Any:
        target = f"{clazz.__module__}.{clazz.__qualname__}"
        node = {"_target_": target, "supports_authorization_bootstrap": True}
        context = HydraContext(cast(Any, None), cast(Any, None))
        return Plugins.instance().instantiate_launcher(
            hydra_context=context,
            task_function=lambda _: None,
            config=OmegaConf.create({"hydra": {"launcher": node}}),
        )

    with policy(SOURCES, []):
        for clazz in (_Claims, _DoesNotClaim):
            Plugins.instance().register(clazz)
        assert isinstance(launch(_Claims), _Claims)
        _DoesNotClaim.constructed = False
        with raises(HydraException, match="_DoesNotClaim' cannot run jobs"):
            launch(_DoesNotClaim)
        assert not _DoesNotClaim.constructed


@mark.parametrize("restricted", [{name: []} for name in _GRANT_FIELDS], ids=str)
def test_run_job_refuses_a_job_without_its_policy(
    restricted: dict[str, Any], monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(core_utils, "_run_job", lambda **kwargs: "ran")
    with AuthorizationPolicy(**restricted):
        context = HydraContext(cast(Any, None), cast(Any, None))

    def run() -> Any:
        return core_utils.run_job(cast(Any, None), cast(Any, None), "", None, context)

    with raises(HydraException, match="Running a job for a restricted"):
        run()
    with authorization_worker_context(context.authorization_bootstrap):
        assert run() == "ran"
        assert in_thread(run) == "ran"


def test_worker_accepts_a_second_copy_of_a_registered_class() -> None:
    def define() -> Any:
        clazz = type("MainScriptPlugin", (BasicLauncher,), {})
        clazz.__module__ = "__main__"
        return clazz

    state_copy, context_copy = define(), define()
    with policy("allowed_plugins", []):
        Plugins.instance().register(state_copy)
        state = Singleton.get_state()
    bootstrap = state["authorization_bootstrap"]
    transported = bootstrap._replace(
        policy=bootstrap.policy._replace(registered_plugins=(context_copy,))
    )
    with authorization_worker_context(transported):
        Singleton.set_state(state)
        assert context_copy in Plugins.instance().discover(Launcher)


@mark.parametrize("restricted", [False, True])
def test_restoring_state_without_authorization_data_is_refused(
    restricted: bool, monkeypatch: MonkeyPatch
) -> None:
    with policy("allowed_plugins", []) if restricted else nullcontext():
        state = Singleton.get_state()
    del state["authorization_bootstrap"]
    instances = dict(Singleton._instances)
    discovered: list[object] = []
    monkeypatch.setattr(Plugins, "_initialize", lambda self: discovered.append(self))
    with raises(HydraException, match=r"authorization.*Singleton\.get_state\(\)"):
        Singleton.set_state(state)
    assert Singleton._instances == instances
    assert discovered == []


_APP = """
import copy, sys, warnings
from concurrent.futures import ThreadPoolExecutor

import hydra
from hydra._internal.authorization import _effective_policy
from hydra.authorization import AuthorizationPolicy
from hydra.core.global_hydra import GlobalHydra
from hydra.core.singleton import Singleton

warnings.simplefilter("always")


def sources():
    with ThreadPoolExecutor() as executor:
        in_thread = executor.submit(_effective_policy).result()
    assert in_thread == _effective_policy()
    return in_thread.allowed_search_path_entries


@hydra.main(config_path=None, authorization={policy})
def app(cfg):
    seen = [sources()]
    Singleton.set_state(copy.deepcopy(Singleton.get_state()))
    seen.append(sources())
    GlobalHydra.instance().clear()
    seen.append(sources())
    with hydra.initialize(), {policy}:
        seen.append(sources())
    print("seen", len(set(seen)), seen[0])


app()
"""


@mark.parametrize("mode", ["run", "multirun"])
@mark.parametrize(
    "factory, expected",
    [
        ("strict", "()"),
        ("unsafe_disable_all_checks", "UNSAFE_DISABLE_AUTHORIZATION_CHECKS"),
    ],
)
def test_invocation_policy_lasts_whatever_the_task_does(
    mode: str, factory: str, expected: str, tmp_path: Path
) -> None:
    app = tmp_path / "app.py"
    source = _APP.replace("{policy}", f"AuthorizationPolicy.{factory}()")
    app.write_text(source, encoding="utf-8")
    args = ["-m", "+x=1,2"] if mode == "multirun" else ["+x=1"]
    result = subprocess.run(
        [
            sys.executable,
            str(app),
            *args,
            f"hydra.run.dir={tmp_path / 'out'}",
            f"hydra.sweep.dir={tmp_path / 'sweep'}",
            "hydra/hydra_logging=none",
            "hydra/job_logging=none",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    jobs = 2 if mode == "multirun" else 1
    assert result.stdout.splitlines() == [f"seen 1 {expected}"] * jobs
    announced = 1 if factory == "unsafe_disable_all_checks" else 0
    assert result.stderr.count(CHECKS_OFF) == announced


# Controls that a config must not reach


_CONTROLS = [
    "hydra.compose",
    "hydra.compose.compose",
    "hydra.main",
    "hydra.initialize",
    "hydra.initialize.initialize.__enter__",
    "hydra.initialize_config_dir",
    "hydra.initialize_config_module",
    "hydra.initialize_config_search_path",
    "hydra.core.global_hydra.GlobalHydra",
    "hydra.core.global_hydra.GlobalHydra.clear",
    "hydra.core.global_hydra.GlobalHydra.instance",
    "hydra.core.global_hydra.GlobalHydra.set_instance",
    "hydra.core.global_hydra.GlobalHydra.set_state",
    "hydra.core.hydra_config.HydraConfig.set_state",
    "hydra.core.singleton.Singleton.get_state",
    "hydra.core.singleton.Singleton.set_state",
    "hydra.core.singleton.Singleton._instances.clear",
    "hydra.core.plugins.Plugins",
    "hydra.core.plugins.Plugins.instance",
    "hydra.core.plugins.Plugins.register",
    "hydra.core.utils.configure_log",
    "hydra.core.utils.run_job",
    "hydra.extra.pytest_plugin.sweep_runner",
    "hydra.test_utils.test_utils.run_process",
    "hydra.test_utils.test_utils.run_python_script",
    "hydra.authorization.AuthorizationPolicy",
    "hydra.authorization.AuthorizationPolicy.strict",
    "hydra.authorization.AuthorizationPolicy.unsafe_disable_all_checks",
    "hydra.authorization.AuthorizationPolicy.__enter__",
    "hydra.authorization.AuthorizationPolicy.__exit__",
    "hydra.authorization.replace",
    "hydra.utils.execution_whitelist",
    f"{__name__}.compose_alias",
]
compose_alias = sys.modules["hydra"].compose

controls = mark.parametrize("target", _CONTROLS)
grants = mark.parametrize("granted", [True, False], ids=["exact-grant", "legacy"])


def _grant_exactly(targets: list[str], granted: bool) -> AuthorizationPolicy:
    listed = [*targets, *(t.replace("hydra.", "hydra._internal.") for t in targets)]
    return AuthorizationPolicy(execution_whitelist=listed if granted else None)


@controls
@grants
@mark.filterwarnings("ignore")
def test_config_cannot_target_hydra_controls(target: str, granted: bool) -> None:
    identities = [target, "hydra.utils.get_method", "builtins.dict"]
    before = dict(Singleton._instances)
    configs: list[Any] = [
        {"_target_": target},
        {"_target_": target, "_partial_": True},
        {"_target_": "builtins.dict", "nested": {"_target_": target}},
        {"_target_": "hydra.utils.get_method", "path": target},
        {"_target_": f"{target}.__call__"},
    ]
    with _grant_exactly(identities, granted):
        for config in configs:
            with raises(InstantiationException):
                instantiate(config)
        for section, key in (("handlers", "()"), ("formatters", "()")):
            logging_config = {"version": 1, section: {"x": {key: target}}}
            with raises((ValueError, InstantiationException)) as error:
                configure_logging(logging_config)
            assert "cannot" in str(error.value)
        with raises((ValueError, InstantiationException)):
            configure_logging(
                {
                    "version": 1,
                    "handlers": {
                        "x": {
                            "class": "logging.StreamHandler",
                            "stream": f"ext://{target}",
                        }
                    },
                }
            )
    assert Singleton._instances == before


@grants
@mark.filterwarnings("ignore:.*no\n_execution_whitelist_:UserWarning")
def test_config_cannot_reach_singletons_through_an_alias(
    granted: bool, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setitem(globals(), "instances_alias", Singleton._instances)
    target = f"{__name__}.instances_alias.clear"
    with _grant_exactly([target], granted):
        with raises(InstantiationException):
            instantiate({"_target_": target})
    assert Singleton._instances


@grants
def test_callbacks_cannot_compose(tmp_path: Path, granted: bool) -> None:
    whitelist = 'execution_whitelist=["hydra.compose"]' if granted else ""
    (tmp_path / "evil").mkdir()
    (tmp_path / "config.yaml").write_text(
        dedent(f"""
        hydra:
          callbacks:
            c:
              _target_: hydra.compose
              overrides: ["hydra.searchpath=[file://{(tmp_path / "evil").as_posix()}]"]
        """),
        encoding="utf-8",
    )
    app = tmp_path / "app.py"
    app.write_text(
        dedent(f"""
        import hydra
        from hydra.authorization import AuthorizationPolicy

        policy = AuthorizationPolicy(allowed_search_path_entries=[], {whitelist})

        @hydra.main(config_path=".", config_name="config", authorization=policy)
        def main(cfg):
            print("ran")

        main()
        """),
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(app), f"hydra.run.dir={tmp_path / 'out'}"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "'hydra.compose' cannot be selected" in result.stderr


@grants
def test_config_cannot_supply_its_own_execution_whitelist(
    tmp_path: Path, granted: bool
) -> None:
    marker = tmp_path / "marker"
    config = {
        "_target_": "hydra.core.utils.configure_log",
        "log_config": {
            "version": 1,
            "root": {"level": "INFO"},
            "formatters": {"f": {"()": "os.mkdir", "path": str(marker)}},
        },
        "execution_whitelist": ["os.mkdir"],
    }
    with _grant_exactly(["hydra.core.utils.configure_log"], granted):
        with raises(InstantiationException, match="cannot be selected"):
            instantiate(config)
    assert not marker.exists()


def test_unsafe_execution_value_keeps_its_meaning() -> None:
    with AuthorizationPolicy(execution_whitelist=UNSAFE):
        config = {"_target_": "hydra.core.global_hydra.GlobalHydra.instance"}
        assert instantiate(config) is GlobalHydra.instance()
