# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""Who can permit a config source: Python, the command line, or an override."""

import os
import runpy
import sys
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

from omegaconf import DictConfig, OmegaConf
from pytest import MonkeyPatch, fixture, mark, param, raises, skip, warns

import hydra
from hydra import compose, initialize
from hydra._internal import authorization
from hydra._internal.authorization import AuthorizationLegacyWarning, _effective_policy
from hydra._internal.sources_registry import SourcesRegistry
from hydra.authorization import (
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS as UNSAFE,
)
from hydra.authorization import AuthorizationPolicy
from hydra.core.global_hydra import GlobalHydra
from hydra.core.plugins import Plugins
from hydra.errors import (
    ConfigCompositionException,
    HydraException,
    InstantiationException,
)
from hydra.utils import instantiate

SOURCES = "allowed_search_path_entries"
QUIET = ["hydra/job_logging=disabled", "hydra/hydra_logging=disabled"]
REFUSED = "This is not allowed"
Run = Callable[..., list[DictConfig]]


def _uri(path: Path) -> str:
    return f"file://{path.as_posix()}"


def _policy(checked: bool, **settings: Any) -> AuthorizationPolicy:
    lists: dict[str, Any] = {SOURCES: []} if checked else {}
    return AuthorizationPolicy(**lists, **settings)


@fixture(autouse=True)
def new_invocation() -> None:
    Plugins.instance()  # registers built-in configs before a test saves the state
    authorization._start_invocation()


@fixture
def configs(tmp_path: Path, hydra_restore_singletons: Any) -> Path:
    for name in ("main", "one", "two"):
        (tmp_path / name / "db").mkdir(parents=True)
        (tmp_path / name / "db" / f"{name}.yaml").write_text(f"name: {name}\n")
        (tmp_path / name / "config.yaml").write_text(f"where: {name}\n")
    requests = OmegaConf.create(
        {"hydra": {"searchpath": [_uri(tmp_path / "one"), _uri(tmp_path / "two")]}}
    )
    OmegaConf.save(requests, tmp_path / "main" / "requests.yaml")
    return tmp_path


@fixture
def run(configs: Path, monkeypatch: MonkeyPatch) -> Run:
    """Run an application in this process with a command line."""

    def run(policy: Any, *args: str, config_name: str = "config") -> list[DictConfig]:
        seen: list[DictConfig] = []
        app = hydra.main(
            config_path=str(configs / "main"),
            config_name=config_name,
            authorization=policy,
        )(seen.append)
        monkeypatch.setattr(sys, "argv", ["app.py", *args, *QUIET])
        monkeypatch.setenv("HYDRA_FULL_ERROR", "1")
        app()
        return seen

    monkeypatch.chdir(configs)
    return run


@mark.parametrize("checked", [True, False])
@mark.parametrize("trust", [None, True, False])
@mark.parametrize("entry", ["compose", "main"])
def test_override_permits_a_source_only_with_true(
    checked: bool, trust: Any, entry: str, configs: Path, run: Run
) -> None:
    policy = _policy(checked, authorize_from_overrides=trust)
    override = f"hydra.searchpath=['{_uri(configs / 'one')}']"

    def ask() -> Any:
        if entry == "main":
            return run(policy, override, "+db=one")[0]
        with initialize(config_search_path=[_uri(configs / "main")]):
            return compose("config", [override, "+db=one"], authorization=policy)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        if trust is False or (checked and not trust):
            with raises(ConfigCompositionException, match=REFUSED):
                ask()
        else:
            assert ask().db.name == "one"
    warned = [w for w in caught if w.category is AuthorizationLegacyWarning]
    assert len([w for w in warned if "config sources" in str(w.message)]) == (
        1 if trust is None and not checked else 0
    )


@mark.parametrize("checked", [True, False])
@mark.parametrize("trust", [None, True, False])
@mark.parametrize("option", ["--config-dir", "--config-path"])
def test_source_options(
    checked: bool, trust: Any, option: str, configs: Path, run: Run
) -> None:
    policy = _policy(checked, authorize_from_overrides=trust)
    args = [f"{option}={configs / 'one'}", "+db=one"]
    if trust is False:
        with raises(ConfigCompositionException, match=REFUSED):
            run(policy, *args)
        # A permission from Python, or no check at all.
        for value in ([_uri(configs / "one")], UNSAFE):
            allowed = AuthorizationPolicy(
                allowed_search_path_entries=value, authorize_from_overrides=False
            )
            assert run(allowed, *args)[0].db.name == "one"
    else:
        with warnings.catch_warnings():
            warnings.filterwarnings("error", "Hydra authorization: config sources")
            assert run(policy, *args)[0].db.name == "one"


@mark.parametrize("info", [[], ["--info", "authorization"]])
def test_plugin_option_is_an_error_when_the_command_line_permits_nothing(
    info: list[str], run: Run
) -> None:
    for policy in (_policy(True), AuthorizationPolicy(allowed_plugins=UNSAFE)):
        with policy:
            with raises(ConfigCompositionException, match="--authorize-plugin") as e:
                inner = AuthorizationPolicy(authorize_from_overrides=False)
                run(inner, "--authorize-plugin=x", *info)
    assert "/docs/advanced/authorization/#command-line" in str(e.value)


def test_command_line_text_that_is_not_typed_is_refused_with_false(
    configs: Path, run: Run
) -> None:
    # The list only warns, but the application does not accept this command line.
    hidden = f"hydra.searchpath=['{_uri(configs / 'one')}','${{oc.env:HOME}}']"
    with raises(ConfigCompositionException, match=REFUSED):
        run(_policy(False, authorize_from_overrides=False), hidden)
    with warns(AuthorizationLegacyWarning, match="config sources"):
        run(_policy(False, authorize_from_overrides=False), config_name="requests")


def test_config_cannot_call_compose_under_a_whitelist(configs: Path) -> None:
    override = f"hydra.searchpath=['{_uri(configs / 'one')}']"
    call = {
        "_target_": "hydra.compose",
        "config_name": "config",
        "overrides": [override, "+db=one"],
    }
    policy = _policy(True, authorize_from_overrides=True)
    with initialize(config_search_path=[_uri(configs / "main")], authorization=policy):
        for target in ("hydra.compose", "hydra.compose.compose"):
            with raises(InstantiationException, match="cannot be authorized"):
                instantiate({**call, "_target_": target}, _execution_whitelist_=target)


def test_setting_inherits_and_an_inner_policy_changes_it() -> None:
    def active() -> Any:
        return _effective_policy().authorize_from_overrides

    with AuthorizationPolicy(authorize_from_overrides=True):
        with AuthorizationPolicy.strict():
            assert active() is True
        with AuthorizationPolicy(authorize_from_overrides=False):
            assert active() is False
        with warns(UserWarning, match="All authorization checks of Hydra are off"):
            with AuthorizationPolicy.unsafe_disable_all_checks():
                assert active() is True
    assert active() is None


def test_false_reaches_workers_like_a_checked_list() -> None:
    policy = _effective_policy()._replace(authorize_from_overrides=False)
    assert authorization._checks_anything(policy)
    assert authorization._comparable(policy) != authorization._comparable(
        _effective_policy()
    )


@mark.parametrize("way", ["compose", "groups", "info", "completion"])
def test_one_message_lists_all_refused_sources_before_any_is_created(
    way: str, configs: Path, run: Run, monkeypatch: MonkeyPatch
) -> None:
    created: list[str] = []
    resolve = SourcesRegistry.resolve
    errors = []

    def recorded(self: SourcesRegistry, scheme: str) -> Any:
        created.append(scheme)
        return resolve(self, scheme)

    def ask() -> Any:
        if way == "info":
            return run(policy, "--info", "searchpath", config_name="requests")
        with initialize(
            config_search_path=[_uri(configs / "main")], authorization=policy
        ):
            created.clear()
            monkeypatch.setattr(SourcesRegistry, "resolve", recorded)
            loader = GlobalHydra.instance().config_loader()
            if way == "compose":
                return compose("requests")
            if way == "groups":
                return loader.get_group_options("db", config_name="requests")
            from hydra._internal.core_plugins.bash_completion import BashCompletion

            get_group_options = loader.get_group_options

            def options(*args: Any, **kwargs: Any) -> Any:
                try:
                    return get_group_options(*args, **kwargs)
                except ConfigCompositionException as error:
                    errors.append(error)
                    raise

            monkeypatch.setattr(loader, "get_group_options", options)
            assert BashCompletion(loader)._query("requests", "db=") == []
            raise errors[0]

    policy = _policy(True)
    with raises(ConfigCompositionException, match=REFUSED) as error:
        ask()
    message = str(error.value)
    assert _uri(configs / "one") in message and _uri(configs / "two") in message
    assert "pkg://hydra.conf" not in message
    assert created == []


@mark.parametrize("multirun", [False, True])
def test_true_covers_the_jobs_of_the_run(
    multirun: bool, configs: Path, run: Run
) -> None:
    policy = _policy(True, authorize_from_overrides=True)
    override = f"hydra.searchpath=['{_uri(configs / 'one')}']"
    more = ["-m", "+x=1,2"] if multirun else []
    jobs = run(policy, override, "+db=one", *more)
    assert [cfg.db.name for cfg in jobs] == ["one"] * (2 if multirun else 1)


def test_completion_uses_a_typed_source(configs: Path) -> None:
    from hydra._internal.core_plugins.bash_completion import BashCompletion

    line = f"hydra.searchpath=['{_uri(configs / 'one')}'] db="
    for trust, expected in ((True, ["db=main", "db=one"]), (None, [])):
        with initialize(
            config_search_path=[_uri(configs / "main")],
            authorization=_policy(True, authorize_from_overrides=trust),
        ):
            loader = GlobalHydra.instance().config_loader()
            assert BashCompletion(loader)._query("config", line) == expected


def test_last_searchpath_override_wins(configs: Path) -> None:
    one, two = (f"hydra.searchpath=['{_uri(configs / n)}']" for n in ("one", "two"))
    with initialize(
        config_search_path=[_uri(configs / "main")],
        authorization=AuthorizationPolicy(allowed_search_path_entries=UNSAFE),
    ):
        assert compose("config", [one, two, "+db=two"]).db.name == "two"
        with raises(ConfigCompositionException, match="db/one"):
            compose("config", [one, two, "+db@other=one"])


def test_rerun(configs: Path, run: Run) -> None:
    one, two = (f"hydra.searchpath=['{_uri(configs / n)}']" for n in ("one", "two"))
    trusted = _policy(True, authorize_from_overrides=True)
    run(trusted, one, "hydra.run.dir=saved")
    rerun = ["--experimental-rerun", "saved"]
    # The saved source is not typed, so it asks again.
    with raises(ConfigCompositionException, match=REFUSED):
        run(trusted, *rerun)
    # The typed one replaces the saved one.
    assert run(trusted, *rerun, two, "+db=two")[0].db.name == "two"


@mark.parametrize(
    "entry",
    [
        param("conf", id="bare"),
        param("./conf", id="relative"),
        param("/etc/conf", id="path_without_scheme"),
        param("file://conf", id="relative_file"),
        param("pkg://", id="empty"),
        param("://x", id="no_scheme"),
        param("caller:///etc", id="absolute_caller"),
        param("caller://pkg://x", id="scheme_in_caller"),
        param("caller://\\conf", id="rooted_caller_on_windows"),
    ],
)
def test_entry_must_be_a_full_uri(entry: str) -> None:
    with raises(HydraException, match="Invalid allowed_search_path_entries entry"):
        AuthorizationPolicy(allowed_search_path_entries=[entry])


def test_caller_entry_is_relative_to_the_file_of_the_policy(
    configs: Path, monkeypatch: MonkeyPatch
) -> None:
    script = configs / "main" / "policies.py"
    script.write_text(
        "from hydra.authorization import AuthorizationPolicy, replace\n"
        "a = AuthorizationPolicy(\n"
        "    allowed_search_path_entries=replace(['caller://../one', 'caller://']))\n"
    )
    monkeypatch.chdir(configs / "two")
    policy = runpy.run_path(str(script))["a"]
    monkeypatch.chdir(configs)
    with policy:
        granted = _effective_policy().granted(SOURCES)
    keys = [authorization._source_key(str(configs / n)) for n in ("one", "main")]
    assert [os.path.realpath(k) for k in granted] == [os.path.realpath(k) for k in keys]


@mark.parametrize("name", [{}, {"__file__": "<stdin>"}])
def test_caller_entry_needs_a_file(name: dict[str, str]) -> None:
    names: dict[str, Any] = {"P": AuthorizationPolicy, **name}
    code = "P(allowed_search_path_entries=['caller://conf'])"
    with raises(HydraException, match="not created in a file"):
        eval(code, names)  # nosec B307 - code without a file, as in a notebook


def test_target_of_a_link_is_not_an_authorized_source(configs: Path) -> None:
    link = configs / "main" / "linked"
    try:
        link.symlink_to(configs / "one" / "db", target_is_directory=True)
    except OSError:
        skip("symlinks are unavailable")
    target = _uri(configs / "one" / "db")
    policy = _policy(True, authorize_from_overrides=None)
    with initialize(config_search_path=[_uri(configs / "main")], authorization=policy):
        assert compose("config", ["+linked=one"]).linked.name == "one"
        for uri in (target, _uri(link)):
            with raises(ConfigCompositionException, match=REFUSED):
                compose("config", [f"hydra.searchpath=['{uri}']"])
