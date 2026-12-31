# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""The lists of a policy, and the scope in which it is active."""

import asyncio
import contextvars
import copy
import os
import pickle
import sys
import warnings
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pytest import MonkeyPatch, fixture, mark, param, raises, warns

from hydra import compose, initialize
from hydra._internal import authorization
from hydra._internal.authorization import (
    _DEFAULTS,
    _GRANT_FIELDS,
    _SCOPES,
    _describe_policy,
    _effective_policy,
    authorization_worker_context,
)
from hydra._internal.core_plugins.basic_sweeper import BasicSweeper
from hydra.authorization import (
    LEGACY,
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
    AuthorizationPolicy,
    replace,
)
from hydra.core.global_hydra import GlobalHydra
from hydra.core.plugins import Plugins
from hydra.core.singleton import Singleton
from hydra.errors import HydraException, InstantiationException
from hydra.plugins.sweeper import Sweeper
from hydra.test_utils.test_utils import run_python_script
from hydra.utils import instantiate

UNSAFE = UNSAFE_DISABLE_AUTHORIZATION_CHECKS
FIELDS = list(_GRANT_FIELDS)


def _policy(**lists: Any) -> AuthorizationPolicy:
    return AuthorizationPolicy(**lists)


def _open(policy: AuthorizationPolicy, closes_on_clear: bool = False) -> Any:
    """Open a session as hydra.main() does, without an initialized Hydra."""
    with policy, authorization._InitializationSession(closes_on_clear) as session:
        return session


@contextmanager
def _session(policy: AuthorizationPolicy, closes_on_clear: bool = False) -> Any:
    session = _open(policy, closes_on_clear)
    try:
        yield session
    finally:
        session.close()


@fixture(params=FIELDS)
def field(request: Any, monkeypatch: MonkeyPatch) -> Any:
    """Each list, with one default permission."""
    row = _GRANT_FIELDS[request.param]._replace(
        defaults=lambda: ("pkg://default",), normalize=str
    )
    monkeypatch.setitem(_GRANT_FIELDS, request.param, row)
    return request.param


@mark.parametrize(
    "outer,inner,expected",
    [
        param(None, None, LEGACY, id="unset"),
        param(None, [], ("pkg://default",), id="legacy-empty-list"),
        param(None, ["pkg://a"], ("pkg://default", "pkg://a"), id="legacy-list"),
        param(["pkg://a"], ["pkg://b"], "all", id="list-list"),
        param(["pkg://a"], None, ("pkg://default", "pkg://a"), id="inherit"),
        param(["pkg://a"], replace(["pkg://b"]), ("pkg://b",), id="replace"),
        param(["pkg://a"], replace([]), (), id="replace-with-nothing"),
        param(["pkg://a"], LEGACY, LEGACY, id="list-legacy"),
        param(["pkg://a"], UNSAFE, UNSAFE, id="list-unsafe"),
        param(UNSAFE, ["pkg://a"], UNSAFE, id="unsafe-list"),
        param(UNSAFE, replace(["pkg://a"]), ("pkg://a",), id="unsafe-replace"),
    ],
)
def test_combination(field: str, outer: Any, inner: Any, expected: Any) -> None:
    if expected == "all":
        expected = ("pkg://default", "pkg://a", "pkg://b")
    with _policy(**{field: outer}):
        with _policy(**{field: inner}):
            assert _effective_policy().granted(field) == expected
            others = [_effective_policy().granted(f) for f in FIELDS if f != field]
            assert others == [LEGACY] * (len(FIELDS) - 1)
    assert _effective_policy().granted(field) is LEGACY


def test_defaults_are_filled_in_when_they_are_used(
    field: str, monkeypatch: MonkeyPatch
) -> None:
    with _policy(**{field: ["pkg://a"]}):
        policy = pickle.loads(pickle.dumps(_effective_policy()))  # nosec B301
        assert getattr(policy, field)[0] is _DEFAULTS
        row = _GRANT_FIELDS[field]._replace(defaults=lambda: ("pkg://later",))
        monkeypatch.setitem(_GRANT_FIELDS, field, row)
        assert policy.granted(field) == ("pkg://later", "pkg://a")


def test_strict_equals_the_defaults_of_1_5(monkeypatch: MonkeyPatch) -> None:
    with AuthorizationPolicy.strict():
        strict = _effective_policy()
    assert all(value == (_DEFAULTS,) for value in strict[: len(FIELDS)])
    monkeypatch.setattr(authorization, "_release_rejects_legacy", lambda: True)
    assert _effective_policy() == strict


def test_legacy_from_an_older_pickle_is_refused(
    field: str, monkeypatch: MonkeyPatch
) -> None:
    data = pickle.dumps(_policy(**{field: LEGACY}))
    monkeypatch.setattr(authorization, "_release_rejects_legacy", lambda: True)
    with raises(HydraException, match=f"LEGACY is not supported for {field}"):
        pickle.loads(data)  # nosec B301


def test_strict_adds_to_other_policies(field: str) -> None:
    with _policy(**{field: ["pkg://a"]}), AuthorizationPolicy.strict():
        assert _effective_policy().granted(field) == ("pkg://default", "pkg://a")
        with _policy(**{field: ["pkg://b"]}):
            assert "pkg://b" in _effective_policy().granted(field)
    with _policy(**{field: UNSAFE}), AuthorizationPolicy.strict():
        assert _effective_policy().granted(field) is UNSAFE


def test_unsafe_disable_all_checks() -> None:
    authorization._start_invocation()
    policy = AuthorizationPolicy.unsafe_disable_all_checks()
    with warns(UserWarning, match="All authorization checks of Hydra are off"):
        policy.__enter__()
    try:
        effective = _effective_policy()
        assert all(effective.granted(field) is UNSAFE for field in FIELDS)
        assert effective.legacy_plugin_discovery is True
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with policy:  # once per run
                pass
    finally:
        policy.__exit__()
    assert _effective_policy().granted(FIELDS[0]) is LEGACY


@mark.parametrize("shortcut", ["strict", "unsafe_disable_all_checks"])
def test_shortcuts_can_be_copied_and_shown(shortcut: str) -> None:
    policy = getattr(AuthorizationPolicy, shortcut)()
    copied = pickle.loads(pickle.dumps(policy))  # nosec B301
    assert type(copied) is AuthorizationPolicy
    assert repr(copied) == repr(policy)
    assert "allowed_plugins=" in repr(policy)
    assert "registered" not in repr(policy)


def test_unsafe_warning_as_error_leaves_no_policy() -> None:
    authorization._start_invocation()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with raises(UserWarning):
            with AuthorizationPolicy.unsafe_disable_all_checks():
                raise AssertionError("The block must not run")
    assert _effective_policy().granted(FIELDS[0]) is LEGACY


def test_describe_policy(monkeypatch: MonkeyPatch) -> None:
    class Registered:
        pass

    row = _GRANT_FIELDS["allowed_plugins"]._replace(defaults=lambda: ("official",))
    monkeypatch.setitem(_GRANT_FIELDS, "allowed_plugins", row)
    typed = authorization._CommandLineGrant("typed")
    with AuthorizationPolicy(allowed_plugins=["mine"], execution_whitelist=UNSAFE):
        policy = _effective_policy((Registered,))
        policy = policy._replace(allowed_plugins=(*policy.allowed_plugins, typed))
    assert _describe_policy(policy).splitlines() == [
        "allowed_search_path_entries: warns only",
        "allowed_plugins: checked",
        "  official (default)",
        "  mine (Python)",
        "  typed (command line)",
        f"  {__name__}:{Registered.__qualname__} (Python)",
        "execution_whitelist: off",
        "allowed_env_vars: warns only",
        "allowed_commands: warns only",
        "allowed_output_dirs: warns only",
        "legacy_plugin_discovery: not set",
        "authorize_from_overrides: not set",
    ]
    with AuthorizationPolicy(allowed_plugins=replace([])):
        lines = _describe_policy(_effective_policy()).splitlines()
    assert lines[1:3] == ["allowed_plugins: checked", "  nothing is allowed"]


def test_info_authorization_reads_no_config_or_plugin(tmp_path: Path) -> None:
    script = tmp_path / "app.py"
    script.write_text(
        "import hydra\n"
        "from hydra.authorization import AuthorizationPolicy\n"
        "policy = AuthorizationPolicy(allowed_search_path_entries=['pkg://mine'])\n"
        "@hydra.main(config_path='missing', config_name='x', authorization=policy)\n"
        "def app(cfg):\n    raise AssertionError\n"
        "app()\n"
    )
    out, _ = run_python_script(
        [str(script), "--authorize-plugin", "not_installed", "--info", "authorization"]
    )
    # Official plugins that are installed have a default permission.
    lines = [line for line in out.splitlines() if not line.endswith(" (default)")]
    assert lines == [
        "allowed_search_path_entries: checked",
        "  pkg://mine (Python)",
        "allowed_plugins: checked",
        "  not_installed (command line)",
        "execution_whitelist: warns only",
        "allowed_env_vars: warns only",
        "allowed_commands: warns only",
        "allowed_output_dirs: warns only",
        "legacy_plugin_discovery: not set",
        "authorize_from_overrides: not set",
    ]


def _source(name: str) -> AuthorizationPolicy:
    return AuthorizationPolicy(allowed_search_path_entries=replace([f"pkg://{name}"]))


def _sources() -> Any:
    return _effective_policy().granted("allowed_search_path_entries")


def _run_in_thread(context: contextvars.Context, function: Callable[[], Any]) -> Any:
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(context.run, function).result()


def _in_new_thread(function: Callable[[], Any]) -> Any:
    """Run in a thread with an empty context, as a thread of an application has."""
    return _run_in_thread(contextvars.Context(), function)


@fixture(autouse=True)
def no_scope_is_left(hydra_restore_singletons: Any) -> Any:
    yield
    assert [s for s in _SCOPES.get() if not authorization._has_ended(s)] == []


A, B = ("pkg://a",), ("pkg://b",)


@mark.parametrize("scope", [_source("a"), None])
def test_scope_is_active_in_its_thread_until_it_ends(scope: Any) -> None:
    entered: Any = scope or initialize(config_path=None, authorization=_source("a"))
    with entered:
        assert _sources() == A
        assert _in_new_thread(_sources) is LEGACY
        assert _run_in_thread(contextvars.copy_context(), _sources) == A
    assert _sources() is LEGACY


def test_thread_pool_has_the_scopes_that_each_call_enters() -> None:
    def work(name: str) -> Any:
        before = _sources()
        with _source(name):
            return before, _sources()

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(work, "abab"))
    assert results == [(LEGACY, A), (LEGACY, B)] * 2


def test_copied_block_belongs_to_the_thread() -> None:
    with _source("a"):
        copied = contextvars.copy_context()
    assert _run_in_thread(copied, _sources) == A
    with _source("b"):
        assert _run_in_thread(copied, _sources) == A
    assert _sources() is LEGACY


def test_tasks_have_their_own_blocks() -> None:
    async def task(name: str) -> Any:
        with _source(name):
            await asyncio.sleep(0)
            return _sources()

    async def main() -> Any:
        with AuthorizationPolicy(execution_whitelist=[]):
            return await asyncio.gather(task("a"), task("b"))

    assert asyncio.run(main()) == [A, B]


def _close_in_task(session: Any) -> None:
    async def close() -> None:
        session.close()

    asyncio.run(close())


@mark.parametrize(
    "end",
    [
        param(lambda session: session.close(), id="here"),
        param(_close_in_task, id="task"),
        param(lambda session: _in_new_thread(session.close), id="thread"),
    ],
)
def test_ended_session_applies_nowhere(end: Callable[[Any], None]) -> None:
    session = _open(AuthorizationPolicy(allowed_search_path_entries=UNSAFE))
    copied = contextvars.copy_context()

    def with_block() -> Any:
        with AuthorizationPolicy(allowed_search_path_entries=["pkg://a"]):
            with _session(AuthorizationPolicy()):
                return _sources()

    end(session)
    for run in (_in_new_thread, lambda f: f(), lambda f: _run_in_thread(copied, f)):
        assert run(_sources) is LEGACY
        assert run(with_block) == A
    session.close()  # in this context it only forgets the scope


def test_public_clear_in_a_task_ends_the_policy() -> None:
    async def clear() -> None:
        GlobalHydra.instance().clear()

    async def later() -> Any:
        with initialize(config_path=None):
            return _sources()

    unsafe = AuthorizationPolicy(allowed_search_path_entries=UNSAFE)
    initialize(config_path=None, authorization=unsafe)
    asyncio.run(clear())
    assert _sources() is LEGACY
    assert asyncio.run(later()) is LEGACY
    with initialize(config_path=None):
        assert _sources() is LEGACY


def test_session_keeps_the_policy_of_the_block_that_it_started_in() -> None:
    with AuthorizationPolicy.strict():
        with initialize(config_path=None):
            assert _sources() == ()
    with _source("a"):
        initialize(config_path=None)
    assert _sources() == A
    GlobalHydra.instance().clear()
    assert _sources() is LEGACY


def test_nested_sessions() -> None:
    with _session(_source("a")):
        with _session(AuthorizationPolicy(allowed_search_path_entries=["pkg://b"])):
            assert _sources() == A + B
        assert _sources() == A


def test_compose_has_the_policy_of_the_session_in_every_thread(tmp_path: Any) -> None:
    config = "hydra:\n  searchpath: [pkg://not_allowed]\n"
    (tmp_path / "config.yaml").write_text(config, encoding="utf-8")

    def call(**kwargs: Any) -> Any:
        with raises(HydraException, match="need permission"):
            compose("config", **kwargs)
        return _sources()

    with initialize(
        config_search_path=[f"file://{tmp_path}"],
        authorization=AuthorizationPolicy.strict(),
    ):
        assert call() == ()
        assert _in_new_thread(call) is LEGACY  # only during the call
        more = AuthorizationPolicy(allowed_search_path_entries=["pkg://other"])
        _in_new_thread(lambda: call(authorization=more))
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(more.__enter__).result()
            assert pool.submit(call).result() == ("pkg://other",)


def test_blocks_can_end_out_of_order() -> None:
    first, second = _source("a"), _source("b")
    first.__enter__()
    second.__enter__()
    first.__exit__()
    assert _sources() == B
    second.__exit__()
    assert _sources() is LEGACY
    with raises(RuntimeError, match="not active in this context"):
        second.__exit__()


@mark.parametrize("main_session", [False, True])
def test_clear_ends_only_the_session_of_an_initializer(main_session: bool) -> None:
    with _session(_source("a"), closes_on_clear=not main_session):
        GlobalHydra.instance().clear()
        assert _sources() == (A if main_session else LEGACY)


def test_restored_state_without_hydra_ends_the_session_of_an_initializer() -> None:
    state = copy.deepcopy(Singleton.get_state())
    initialize(config_path=None, authorization=_source("a"))
    Singleton.set_state(state)
    assert _sources() is LEGACY
    initialize(config_path=None, authorization=_source("a"))
    Singleton._instances = {}
    with initialize(config_path=None):
        assert _sources() is LEGACY


def test_restored_state_in_another_thread_ends_the_session() -> None:
    state = copy.deepcopy(Singleton.get_state())
    unsafe = AuthorizationPolicy(allowed_search_path_entries=UNSAFE)
    initialize(config_path=None, authorization=unsafe)
    _in_new_thread(lambda: Singleton.set_state(state))
    assert _sources() is LEGACY
    GlobalHydra.instance().clear()
    with _source("a"):
        pass


@mark.parametrize("outer", ["job", "main"])
def test_session_that_is_left_open_ends_with_the_outer_one(outer: str) -> None:
    unsafe = AuthorizationPolicy(allowed_search_path_entries=UNSAFE)
    before = Singleton._instances
    if outer == "job":
        with _source("a"):
            bootstrap = Plugins._worker_bootstrap()
        context: Any = authorization_worker_context(bootstrap)
    else:
        context = _session(_source("a"), closes_on_clear=False)
    with context:
        initialize(config_path=None, authorization=unsafe)
        assert _sources() is UNSAFE
    assert _sources() is LEGACY
    assert Singleton._instances is before
    assert not GlobalHydra.instance().is_initialized()


@mark.parametrize("clear", [False, True])
def test_end_of_the_session_below_a_job_keeps_the_job(clear: bool) -> None:
    state = copy.deepcopy(Singleton.get_state())
    initialize(config_path=None, authorization=_source("a"))
    before = Singleton._instances
    with authorization_worker_context(Plugins._worker_bootstrap()):
        if clear:
            GlobalHydra.instance().clear()
        else:
            Singleton.set_state(state)
        assert _sources() == A
        unsafe = AuthorizationPolicy(allowed_search_path_entries=UNSAFE)
        initialize(config_path=None, authorization=unsafe)
        assert _sources() is UNSAFE
    assert _sources() is LEGACY
    assert Singleton._instances is before


def test_job_has_exactly_the_policy_of_its_run() -> None:
    state = copy.deepcopy(Singleton.get_state())
    with _session(_source("a")), AuthorizationPolicy(execution_whitelist=["m.f"]):
        bootstrap = pickle.loads(pickle.dumps(Plugins._worker_bootstrap()))  # nosec B301
        run = authorization._comparable(_effective_policy())

    def policy() -> Any:
        return authorization._comparable(_effective_policy())

    def job() -> None:
        with authorization_worker_context(bootstrap):
            Singleton.set_state({**state, "authorization_bootstrap": bootstrap})
            assert policy() == run
            GlobalHydra.instance().clear()
            assert policy() == run
            copied.append(contextvars.copy_context())
            assert _run_in_thread(copied[0], policy) == run
        assert _sources() is LEGACY

    copied: list[Any] = []
    _in_new_thread(job)
    assert _run_in_thread(copied[0], _sources) is LEGACY  # the job ended
    with AuthorizationPolicy(allowed_search_path_entries=UNSAFE):
        with authorization_worker_context(bootstrap):
            assert _sources() == A


class _Registered(BasicSweeper):
    pass


def _classes() -> list[str]:
    registered = authorization._baseline_grants()
    return [c.__name__ for c in _effective_policy(registered).registered_plugins]


def test_registration_belongs_to_the_innermost_scope() -> None:
    checked = AuthorizationPolicy(allowed_plugins=[])
    with initialize(config_path=None, authorization=checked):
        with checked:
            Plugins.instance().register(_Registered)
            assert _Registered in Plugins.instance().discover(Sweeper)
        assert _classes() == []
        assert _Registered not in Plugins.instance().discover(Sweeper)
        Plugins.instance().register(_Registered)
        with checked:
            assert _classes() == ["_Registered"]
            with AuthorizationPolicy(allowed_plugins=replace([])):
                assert _classes() == []
        assert _in_new_thread(_classes) == []
    assert _classes() == []


def test_registration_in_one_session_does_not_reach_another() -> None:
    with _session(AuthorizationPolicy(allowed_plugins=replace([]))):
        outer = contextvars.copy_context()

        def other() -> list[str]:
            with _session(AuthorizationPolicy(allowed_plugins=replace([]))):
                outer.run(Plugins.instance().register, _Registered)
                return _classes()

        assert _in_new_thread(other) == []
        assert _classes() == ["_Registered"]


@mark.skipif(not hasattr(os, "fork"), reason="Requires os.fork()")
@mark.filterwarnings("ignore:.*use of fork:DeprecationWarning")
def test_forked_child_keeps_the_scopes() -> None:
    with initialize(config_path=None, authorization=_source("a")):
        pid = os.fork()
        if pid == 0:
            status = 1
            try:
                kept = _sources() == A
                GlobalHydra.instance().clear()
                status = 0 if kept and _sources() is LEGACY else 1
            finally:
                os._exit(status)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
        assert _sources() == A


@mark.parametrize(
    "action,text",
    [
        (lambda: _source("b").__enter__(), "activate an authorization policy"),
        (lambda: initialize(config_path=None), "start an initializer"),
        (lambda: GlobalHydra.instance().clear(), "clear GlobalHydra"),
        (
            lambda: Singleton.set_state({"instances": {}, "omegaconf_resolvers": {}}),
            "replace GlobalHydra",
        ),
        (lambda: authorization_worker_context(None).__enter__(), "start a job"),
        (lambda: Plugins.instance().register(_Registered), "register a plugin"),
    ],
)
def test_config_code_cannot_change_the_scopes(action: Any, text: str) -> None:
    with initialize(config_path=None, authorization=_source("a")):
        with authorization._config_load_guard():
            with raises(HydraException, match=f"Cannot {text} while"):
                action()
        assert _sources() == A
        assert GlobalHydra.instance().is_initialized()


def test_config_code_cannot_leave_a_policy() -> None:
    policy = _source("a")
    with policy:
        with authorization._config_load_guard():
            with raises(HydraException, match="Cannot leave an authorization policy"):
                policy.__exit__()
        assert _sources() == A


@mark.parametrize(
    "target",
    [
        "hydra.initialize",
        "hydra.initialize_config_dir",
        "hydra.initialize_config_module",
        "hydra.main",
        "hydra.initialize_config_search_path",
        "hydra.authorization.AuthorizationPolicy",
        "hydra.authorization.AuthorizationPolicy.unsafe_disable_all_checks",
        "hydra.authorization.replace",
        "hydra.utils.execution_whitelist",
        "hydra.core.global_hydra.GlobalHydra.instance",
        "hydra.core.plugins.Plugins.instance",
        "hydra.core.singleton.Singleton.set_state",
        "hydra._internal.authorization.authorization_worker_context",
    ],
)
@mark.parametrize("allowed", [False, True])
def test_config_cannot_select_functions_that_control_hydra(
    target: str, allowed: bool
) -> None:
    lists: dict[str, Any] = {"_execution_whitelist_": target} if allowed else {}
    with raises(InstantiationException, match="cannot be (authorized|selected)"):
        instantiate({"_target_": target}, **lists)


def test_config_cannot_reach_a_control_function_through_an_alias(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys.modules[__name__], "alias", initialize, raising=False)
    with raises(InstantiationException, match="cannot be authorized"):
        instantiate({"_target_": f"{__name__}.alias"}, _execution_whitelist_="tests.*")
