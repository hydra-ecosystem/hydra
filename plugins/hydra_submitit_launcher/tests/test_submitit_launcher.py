# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import inspect
from pathlib import Path
from unittest.mock import MagicMock, patch

import submitit
from hydra.core.plugins import Plugins
from hydra.plugins.launcher import Launcher
from hydra.test_utils.launcher_common_tests import (
    IntegrationTestSuite,
    LauncherTestSuite,
)
from hydra.test_utils.test_utils import chdir_plugin_root, run_python_script
from hydra.utils import instantiate
from omegaconf import OmegaConf
from pytest import mark, raises

from hydra_plugins.hydra_submitit_launcher import submitit_launcher
from hydra_plugins.hydra_submitit_launcher.config import SlurmQueueConf

chdir_plugin_root()

pytestmark = mark.filterwarnings("ignore:pkg_resources is deprecated as an API:Warning")


def test_launcher_base_is_abstract() -> None:
    assert inspect.isabstract(submitit_launcher.BaseSubmititLauncher)
    with raises(TypeError, match="abstract"):
        submitit_launcher.BaseSubmititLauncher()  # type: ignore[bad-instantiation]
    launchers = Plugins.instance().discover(Launcher)
    assert submitit_launcher.BaseSubmititLauncher not in launchers
    for cls in (submitit_launcher.LocalLauncher, submitit_launcher.SlurmLauncher):
        assert not inspect.isabstract(cls)
        assert cls()._EXECUTOR in {"local", "slurm"}


@mark.parametrize(
    "cls", [submitit_launcher.LocalLauncher, submitit_launcher.SlurmLauncher]
)
def test_discovery(cls: type[Launcher]) -> None:
    # Tests that this plugin can be discovered via the plugins subsystem when looking for Launchers
    assert cls.__name__ in [x.__name__ for x in Plugins.instance().discover(Launcher)]


@mark.parametrize(
    "launcher_name, overrides", [("submitit_local", ["hydra.launcher.timeout_min=2"])]
)
class TestSubmititLauncher(LauncherTestSuite):
    pass


@mark.parametrize(
    "task_launcher_cfg, extra_flags",
    [
        (
            {},
            [
                "-m",
                "hydra/hydra_logging=disabled",
                "hydra/job_logging=disabled",
                "hydra/launcher=submitit_local",
                "hydra.launcher.gpus_per_node=0",
                "hydra.launcher.timeout_min=1",
            ],
        ),
    ],
)
class TestSubmititLauncherIntegration(IntegrationTestSuite):
    pass


@mark.parametrize("python", [None, "/opt/venv/bin/python"])
def test_slurm_python_parameter(tmp_path: Path, python: str | None) -> None:
    executor = MagicMock()
    executor.map_array.return_value = []
    auto_executor = MagicMock(return_value=executor)

    config = OmegaConf.create(
        {
            "hydra": {
                "job": {"name": "test"},
                "sweep": {"dir": str(tmp_path / "sweep")},
                "launcher": OmegaConf.structured(SlurmQueueConf),
            }
        }
    )
    config.hydra.launcher.python = python
    launcher = instantiate(
        config.hydra.launcher,
        _execution_whitelist_=(
            "hydra_plugins.hydra_submitit_launcher.submitit_launcher.SlurmLauncher"
        ),
    )
    launcher.config = config

    with patch.object(submitit, "AutoExecutor", auto_executor):
        assert launcher.launch([[]], initial_job_idx=0) == []

    auto_executor.assert_called_once_with(
        cluster="slurm",
        folder=str(tmp_path / "sweep" / ".submitit" / "%j"),
        slurm_max_num_timeout=0,
        slurm_python=python,
    )
    assert "slurm_python" not in executor.update_parameters.call_args.kwargs


@mark.parametrize("tasks_per_node", [1, None])
def test_slurm_tasks_per_node_is_optional_with_compatible_default(
    tmp_path: Path, tasks_per_node: int | None
) -> None:
    assert SlurmQueueConf().tasks_per_node == 1

    executor = MagicMock()
    executor.map_array.return_value = []
    config = OmegaConf.create(
        {
            "hydra": {
                "job": {"name": "test"},
                "sweep": {"dir": str(tmp_path / "sweep")},
                "launcher": OmegaConf.structured(SlurmQueueConf),
            }
        }
    )
    config.hydra.launcher.tasks_per_node = tasks_per_node
    launcher = instantiate(
        config.hydra.launcher,
        _execution_whitelist_=(
            "hydra_plugins.hydra_submitit_launcher.submitit_launcher.SlurmLauncher"
        ),
    )
    launcher.config = config

    with patch.object(submitit, "AutoExecutor", return_value=executor):
        assert launcher.launch([[]], initial_job_idx=0) == []

    assert (
        executor.update_parameters.call_args.kwargs["tasks_per_node"] == tasks_per_node
    )


@mark.parametrize("use_srun", [True, False])
def test_slurm_use_srun_parameter(tmp_path: Path, use_srun: bool) -> None:
    assert SlurmQueueConf().use_srun is True

    executor = MagicMock()
    executor.map_array.return_value = []
    config = OmegaConf.create(
        {
            "hydra": {
                "job": {"name": "test"},
                "sweep": {"dir": str(tmp_path / "sweep")},
                "launcher": OmegaConf.structured(SlurmQueueConf),
            }
        }
    )
    config.hydra.launcher.use_srun = use_srun
    launcher = instantiate(
        config.hydra.launcher,
        _execution_whitelist_=(
            "hydra_plugins.hydra_submitit_launcher.submitit_launcher.SlurmLauncher"
        ),
    )
    launcher.config = config

    with patch.object(submitit, "AutoExecutor", return_value=executor):
        assert launcher.launch([[]], initial_job_idx=0) == []

    assert executor.update_parameters.call_args.kwargs["slurm_use_srun"] is use_srun
    assert "use_srun" not in executor.update_parameters.call_args.kwargs


def test_example(tmpdir: Path) -> None:
    run_python_script(
        [
            "example/my_app.py",
            "-m",
            f"hydra.sweep.dir={tmpdir}",
            "hydra/launcher=submitit_local",
        ],
        allow_warnings=True,
    )


def test_failure_preserves_remote_traceback(tmp_path: Path) -> None:
    _stdout, stderr = run_python_script(
        [
            "tests/apps/failing_app.py",
            "--multirun",
            "hydra/launcher=submitit_local",
            "hydra.launcher.gpus_per_node=0",
            "hydra.launcher.timeout_min=1",
            "+job=0",
            f'hydra.sweep.dir="{tmp_path}"',
        ],
        allow_warnings=True,
        print_error=False,
        raise_exception=False,
    )

    for output in (stderr, (tmp_path / "0" / "failing_app.log").read_text()):
        assert "ValueError: submitit remote cause 0" in output
        assert "The above exception was the direct cause" in output
        assert "RuntimeError: submitit remote failure 0" in output
        assert any(
            f'{filename}", line 12, in main' in output
            for filename in ("failing_app.py", "<dynamic-code>")
        )


@mark.usefixtures("hydra_restore_singletons")
def test_resubmission_carries_authorization_bootstrap() -> None:
    import cloudpickle
    from hydra._internal.authorization import AuthorizationPolicy
    from hydra.core.singleton import Singleton
    from hydra.types import HydraContext

    Singleton._instances.pop(Plugins, None)
    with AuthorizationPolicy(allowed_plugins=[], legacy_plugin_discovery=False):
        Plugins.instance().discover()
        context = HydraContext(config_loader=MagicMock(), callbacks=MagicMock())
        state = Singleton.get_state()
    launcher = submitit_launcher.LocalLauncher()
    launcher.setup(
        hydra_context=context, task_function=MagicMock(), config=OmegaConf.create()
    )
    delayed = launcher.checkpoint([], "hydra.sweep.dir", 0, "job_id", state)
    resubmitted = cloudpickle.loads(cloudpickle.dumps(delayed))
    # The resubmitted call installs the same policy before restoring state.
    bootstrap = resubmitted.function.hydra_context.authorization_bootstrap
    assert bootstrap == context.authorization_bootstrap
    assert resubmitted.args[-1]["authorization_bootstrap"] == bootstrap
