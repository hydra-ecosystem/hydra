# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""Environment variables and commands that a config asks for."""

import os
import pickle
import sys
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

from omegaconf import DictConfig, OmegaConf
from pytest import MonkeyPatch, fixture, mark, param, raises, warns

import hydra
from hydra._internal import authorization
from hydra._internal.authorization import (
    AuthorizationLegacyWarning,
    _authorize_commands,
    _effective_policy,
    authorization_worker_context,
)
from hydra.authorization import LEGACY, AuthorizationPolicy, authorize_command, replace
from hydra.authorization import UNSAFE_DISABLE_AUTHORIZATION_CHECKS as UNSAFE
from hydra.core.plugins import Plugins
from hydra.errors import HydraException

NAMES = ("HYDRA_TEST_A", "HYDRA_TEST_B")
QUIET = ["hydra/job_logging=disabled", "hydra/hydra_logging=disabled"]
Run = Callable[..., list[dict[str, Any]]]


@fixture(autouse=True)
def new_invocation(monkeypatch: MonkeyPatch) -> None:
    Plugins.instance()  # registers built-in configs before a test saves the state
    authorization._start_invocation()
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)


@fixture
def run(tmp_path: Path, monkeypatch: MonkeyPatch, hydra_restore_singletons: Any) -> Run:
    """Run an application in this process, and return the variables of each job."""

    def run(policy: Any, *args: str, **job: Any) -> list[dict[str, Any]]:
        seen: list[dict[str, Any]] = []

        def task(_: DictConfig) -> None:
            seen.append({name: os.environ.get(name) for name in NAMES})

        (tmp_path / "conf" / "exp").mkdir(parents=True, exist_ok=True)
        config = {"x": 0, "hydra": {"job": {"name": "app", **job}}}
        OmegaConf.save(config, tmp_path / "conf" / "config.yaml")
        (tmp_path / "conf" / "exp" / "plain.yaml").write_text("{}")
        (tmp_path / "conf" / "exp" / "sets.yaml").write_text(
            "# @package _global_\nhydra:\n  job:\n    env_set:\n      HYDRA_TEST_A: s\n"
        )
        app = hydra.main(
            config_path=str(tmp_path / "conf"),
            config_name="config",
            authorization=policy,
        )(task)
        monkeypatch.setattr(sys, "argv", ["app.py", *args, *QUIET])
        monkeypatch.setenv("HYDRA_FULL_ERROR", "1")
        app()
        return seen

    monkeypatch.chdir(tmp_path)
    return run


@mark.parametrize("multirun", [False, True])
def test_all_names_are_refused_before_any_job(
    multirun: bool, run: Run, tmp_path: Path
) -> None:
    policy = AuthorizationPolicy(allowed_env_vars=[])
    args = ["-m", "x=1,2"] if multirun else []
    with raises(HydraException) as error:
        run(policy, *args, env_set=dict.fromkeys(NAMES, "v"))
    message = str(error.value)
    assert all(f"'{name}'" in message for name in NAMES)
    assert "/authorization/#environment-variables" in message
    assert not any(name in os.environ for name in NAMES)
    assert not list(tmp_path.glob("outputs/**/.hydra"))


def test_later_batch_is_checked_before_the_first_job(run: Run) -> None:
    batches = ["-m", "+exp=plain,sets", "hydra.sweeper.max_batch_size=1"]
    with raises(HydraException, match="HYDRA_TEST_A"):
        run(AuthorizationPolicy(allowed_env_vars=[]), *batches)
    allowed = AuthorizationPolicy(allowed_env_vars=["HYDRA_TEST_A"])
    assert [job["HYDRA_TEST_A"] for job in run(allowed, *batches)] == [None, "s"]


@mark.parametrize(
    "value,refused,warned",
    [
        param(["HYDRA_TEST_A"], False, False, id="listed"),
        param(["HYDRA_TEST_a"], True, False, id="other_case"),
        param(["HYDRA_TEST_*"], True, False, id="no_wildcard"),
        param(replace([]), True, False, id="replace"),
        param(UNSAFE, False, False, id="unsafe"),
        param(LEGACY, False, True, id="legacy"),
    ],
)
def test_env_var_stages(value: Any, refused: bool, warned: bool, run: Run) -> None:
    policy = AuthorizationPolicy(allowed_env_vars=value)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        if refused:
            with raises(HydraException, match="HYDRA_TEST_A"):
                run(policy, "+hydra.job.env_set.HYDRA_TEST_A=v")
        else:
            jobs = run(policy, "+hydra.job.env_set.HYDRA_TEST_A=v")
            assert jobs[0]["HYDRA_TEST_A"] == "v"
    texts = [str(w.message) for w in caught if "environment" in str(w.message)]
    assert len(texts) == warned


def test_current_value_needs_no_permission(run: Run, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("HYDRA_TEST_A", "current")
    policy = AuthorizationPolicy(allowed_env_vars=[])
    copied = run(policy, "-m", "x=1,2", env_copy=["HYDRA_TEST_A"])
    assert [job["HYDRA_TEST_A"] for job in copied] == ["current"] * 2
    assert run(policy, env_set={"HYDRA_TEST_A": "current"})
    with raises(HydraException, match="HYDRA_TEST_A"):
        run(policy, env_set={"HYDRA_TEST_A": "changed"})


def test_value_that_only_the_job_knows(run: Run) -> None:
    env = {"HYDRA_TEST_A": "${hydra.job.num}"}
    with raises(HydraException, match="HYDRA_TEST_A"):
        run(AuthorizationPolicy(allowed_env_vars=[]), "-m", "x=1,2", env_set=env)
    policy = AuthorizationPolicy(allowed_env_vars=["HYDRA_TEST_A"])
    jobs = run(policy, "-m", "x=1,2", env_set=env)
    assert [job["HYDRA_TEST_A"] for job in jobs] == ["0", "1"]


@mark.parametrize("multirun", [False, True])
def test_value_cannot_change_after_the_check(
    multirun: bool, run: Run, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setenv("HYDRA_TEST_B", "original")
    # Text that is an interpolation again, and reads a variable that this job sets.
    late = r"\${oc.env:HYDRA_TEST_A,\${oc.env:HYDRA_TEST_B}}"
    if multirun:
        texts = {f"m{number}": late for number in range(2)}
        number = "${oc.select:hydra.job.num,none}"
        late = "${oc.select:texts.m" + number + ",${oc.env:HYDRA_TEST_B}}"
    else:
        texts = {}
    policy = AuthorizationPolicy(allowed_env_vars=["HYDRA_TEST_A"])
    args = ["-m", "x=1,2"] if multirun else []
    args += [f"+texts.{key}='{value}'" for key, value in texts.items()]
    try:
        jobs = run(policy, *args, env_set={"HYDRA_TEST_A": "new", "HYDRA_TEST_B": late})
    except HydraException as error:
        assert "HYDRA_TEST_B" in str(error)
    else:
        assert {job["HYDRA_TEST_B"] for job in jobs} == {"original"}


@mark.parametrize("entry", ["", "A=B", "A\0B", 1, ["A"]])
def test_invalid_env_var_entry(entry: Any) -> None:
    with raises(TypeError, match="Invalid allowed_env_vars entry"):
        AuthorizationPolicy(allowed_env_vars=[entry])


@mark.parametrize("entry", ["tool 'a b'", ["tool", "a b"], ("tool", "a b")])
@mark.parametrize("command", ["tool 'a b'", ["tool", "a b"]])
def test_text_and_list_are_the_same_command(entry: Any, command: Any) -> None:
    for grants in ([entry], replace([entry])):
        with AuthorizationPolicy(allowed_commands=grants):
            authorize_command(command)


@mark.parametrize(
    "command",
    [
        "tool a b",
        "tool  'a b'",
        'tool "a b"',
        "tool 'a b' ",
        "tool 'a b'; id",
        "tool 'a b'\nid",
        ["tool", "a", "b"],
        ["tool 'a b'"],
        ["tool", "a b", ""],
        ["tool", "a b\n"],
        ["TOOL", "a b"],
    ],
)
def test_different_command_is_refused(command: Any) -> None:
    with AuthorizationPolicy(allowed_commands=["tool 'a b'"]):
        with raises(HydraException, match="commands that need permission"):
            authorize_command(command)


def test_command_stages_and_one_message() -> None:
    commands: list[Any] = ["one", ["two", "2 3"], "one"]
    with warns(AuthorizationLegacyWarning) as caught:
        _authorize_commands(commands)
        _authorize_commands(["one"])
    assert len(caught) == 1
    with AuthorizationPolicy(allowed_commands=["three"]):
        with raises(HydraException) as error:
            _authorize_commands([*commands, "three"])
        with AuthorizationPolicy(allowed_commands=UNSAFE):
            _authorize_commands(commands)
    assert str(error.value).splitlines() == [
        "Hydra authorization: commands that need permission:",
        "  'one'",
        "  \"two '2 3'\"",
        "This is not allowed. See "
        "https://hydra.cc/docs/advanced/authorization/#commands",
    ]
    for empty in ("", []):
        with raises(ValueError, match="must not be empty"):
            authorize_command(empty)


@mark.parametrize("entry", ["", 1, None, [1]])
def test_invalid_command_entry(entry: Any) -> None:
    with raises(TypeError, match="Invalid allowed_commands entry"):
        AuthorizationPolicy(allowed_commands=[entry])


def test_list_of_words_is_an_entry_only_for_commands() -> None:
    with raises(TypeError, match="Invalid allowed_plugins entry"):
        AuthorizationPolicy(allowed_plugins=replace([["a", "b"]]))


def test_policy_of_the_run_reaches_a_worker(hydra_restore_singletons: Any) -> None:
    policy = AuthorizationPolicy(
        allowed_env_vars=["HYDRA_TEST_A"], allowed_commands=[["tool", "a b"]]
    )
    with policy:
        bootstrap = pickle.loads(pickle.dumps(Plugins._worker_bootstrap()))  # nosec B301
    with authorization_worker_context(bootstrap):
        granted = _effective_policy().granted
        assert granted("allowed_env_vars") == ("HYDRA_TEST_A",)
        authorize_command("tool 'a b'")
        with raises(HydraException):
            authorize_command("other")
