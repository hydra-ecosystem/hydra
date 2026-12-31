# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import copy
from pathlib import Path
from typing import Callable, Generator

from pytest import fixture

from hydra.core.singleton import Singleton
from hydra.test_utils.test_utils import SweepTaskFunction, TaskTestFunction
from hydra.types import TaskFunction


@fixture(scope="function")
def hydra_restore_singletons() -> Generator[None, None, None]:
    """
    Restore singletons state after the function returns
    """
    from hydra._internal.authorization import (
        _current_session,
        _isolated_sessions,
        _restore_singletons,
        _snapshot_singletons,
    )
    from hydra.core.plugins import Plugins

    state = copy.deepcopy(Singleton.get_state())
    plugins = []
    if _current_session() is not None:
        # An outer fixture owns this session. The test can neither end it nor replace
        # its plugins, so put them back as they are instead of discovering them again.
        plugins = _snapshot_singletons(Plugins)
        state["authorization_bootstrap"] = None
    with _isolated_sessions():
        yield
    Singleton.set_state(state)
    _restore_singletons(plugins)


@fixture(scope="function")
def hydra_sweep_runner() -> Callable[
    [
        str | None,
        str | None,
        TaskFunction | None,
        str | None,
        str | None,
        list[str] | None,
        Path | None,
        bool,
    ],
    SweepTaskFunction,
]:
    def _(
        calling_file: str | None,
        calling_module: str | None,
        task_function: TaskFunction | None,
        config_path: str | None,
        config_name: str | None,
        overrides: list[str] | None,
        temp_dir: Path | None = None,
        configure_logging: bool = False,
    ) -> SweepTaskFunction:
        sweep = SweepTaskFunction()
        sweep.calling_file = calling_file
        sweep.calling_module = calling_module
        sweep.task_function = task_function
        sweep.config_path = config_path
        sweep.config_name = config_name
        sweep.overrides = overrides or []
        sweep.temp_dir = str(temp_dir)
        sweep.configure_logging = configure_logging
        return sweep

    return _


@fixture(scope="function")
def hydra_task_runner() -> Callable[
    [
        str | None,
        str | None,
        str | None,
        str | None,
        list[str] | None,
        bool,
    ],
    TaskTestFunction,
]:
    def _(
        calling_file: str | None,
        calling_module: str | None,
        config_path: str | None,
        config_name: str | None,
        overrides: list[str] | None = None,
        configure_logging: bool = False,
    ) -> TaskTestFunction:
        task = TaskTestFunction()
        task.overrides = overrides or []
        task.calling_file = calling_file
        task.config_name = config_name
        task.calling_module = calling_module
        task.config_path = config_path
        task.configure_logging = configure_logging
        return task

    return _
