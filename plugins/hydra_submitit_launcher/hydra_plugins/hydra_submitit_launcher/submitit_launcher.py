# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import logging
import os
import re
from abc import abstractmethod
from typing import Any, Sequence

from hydra._internal.authorization import (
    _authorize_commands,
    authorization_worker_context,
    authorize_output_path,
)
from hydra.core.singleton import Singleton
from hydra.core.utils import (
    JobReturn,
    _create_dir,
    filter_overrides,
    run_job,
    setup_globals,
)
from hydra.plugins.launcher import Launcher
from hydra.types import HydraContext, TaskFunction
from omegaconf import DictConfig, OmegaConf, open_dict

from .config import BaseQueueConf

log = logging.getLogger(__name__)


# Settings that hold commands. "teardown" is not in the config classes, but submitit has it.
_COMMAND_LINES = ("setup", "teardown")
_COMMAND_KEYS = ("python", *_COMMAND_LINES, "srun_args", "additional_parameters")


def _check_text(key: str, value: Any) -> None:
    """Refuse text that would end its line in the batch script and start a command."""
    if re.search(r"[\r\n\0]", str(value)):
        raise ValueError(f"hydra.launcher.{key} must not contain a line break")


def _authorize_settings(params: dict[str, Any]) -> None:
    """Check the settings that submitit puts into a command, before it is created."""
    commands: list[str | list[str]] = []
    if params.get("python") is not None:
        commands.append(str(params["python"]))
    for key in _COMMAND_LINES:
        commands += [str(line) for line in params.get(key) or ()]
    commands += [[str(argument)] for argument in params.get("srun_args") or ()]
    for key, value in (params.get("additional_parameters") or {}).items():
        if re.fullmatch(r"[A-Za-z0-9_-]+", str(key)) is None:
            raise ValueError(
                f"hydra.launcher.additional_parameters: invalid name {str(key)!r}"
            )
        _check_text(f"additional_parameters.{key}", value)
        # As submitit writes it.
        option = "--" + str(key).replace("_", "-")
        commands.append([option if value is True else f"{option}={value}"])
    for key, value in params.items():
        if key not in _COMMAND_KEYS:
            _check_text(key, value)
    _authorize_commands(commands)


class BaseSubmititLauncher(Launcher):
    supports_authorization_bootstrap = True

    @property
    @abstractmethod
    def _EXECUTOR(self) -> str: ...

    def __init__(self, **params: Any) -> None:
        self.params = {}
        for k, v in params.items():
            if OmegaConf.is_config(v):
                v = OmegaConf.to_container(v, resolve=True)
            self.params[k] = v

        self.config: DictConfig | None = None
        self.task_function: TaskFunction | None = None
        self.sweep_configs: TaskFunction | None = None
        self.hydra_context: HydraContext | None = None

    def setup(
        self,
        *,
        hydra_context: HydraContext,
        task_function: TaskFunction,
        config: DictConfig,
    ) -> None:
        self.config = config
        self.hydra_context = hydra_context
        self.task_function = task_function

    def __call__(
        self,
        sweep_overrides: list[str],
        job_dir_key: str,
        job_num: int,
        job_id: str,
        singleton_state: dict[type, Singleton],
    ) -> JobReturn:
        # lazy import to ensure plugin discovery remains fast
        import submitit

        assert self.hydra_context is not None
        assert self.config is not None
        assert self.task_function is not None

        # Resubmission via checkpoint() calls this again with the same state.
        with authorization_worker_context(self.hydra_context.authorization_bootstrap):
            Singleton.set_state(singleton_state)
            setup_globals()
            sweep_config = self.hydra_context.config_loader.load_sweep_config(
                self.config, sweep_overrides
            )

            with open_dict(sweep_config.hydra.job) as job:
                # Populate new job variables
                job.id = submitit.JobEnvironment().job_id  # type: ignore
                sweep_config.hydra.job.num = job_num

            return run_job(
                hydra_context=self.hydra_context,
                task_function=self.task_function,
                config=sweep_config,
                job_dir_key=job_dir_key,
                job_subdir_key="hydra.sweep.subdir",
            )

    def checkpoint(self, *args: Any, **kwargs: Any) -> Any:
        """Resubmit the current callable at its current state with the same initial arguments."""
        # lazy import to ensure plugin discovery remains fast
        import submitit

        return submitit.helpers.DelayedSubmission(self, *args, **kwargs)

    def launch(
        self, job_overrides: Sequence[Sequence[str]], initial_job_idx: int
    ) -> Sequence[JobReturn]:
        # lazy import to ensure plugin discovery remains fast
        import submitit

        assert self.config is not None

        num_jobs = len(job_overrides)
        assert num_jobs > 0
        params = self.params
        _authorize_settings(params)
        # build executor
        folder = authorize_output_path(str(self.params["submitit_folder"]))
        init_params = {"folder": folder}
        specific_init_keys = {"max_num_timeout", "python"}

        init_params.update(
            **{
                f"{self._EXECUTOR}_{x}": y
                for x, y in params.items()
                if x in specific_init_keys
            }
        )
        init_keys = specific_init_keys | {"submitit_folder"}
        executor = submitit.AutoExecutor(cluster=self._EXECUTOR, **init_params)

        # specify resources/parameters
        baseparams = set(OmegaConf.structured(BaseQueueConf).keys())
        params = {
            x if x in baseparams else f"{self._EXECUTOR}_{x}": y
            for x, y in params.items()
            if x not in init_keys
        }
        executor.update_parameters(**params)

        log.info(
            f"Submitit '{self._EXECUTOR}' sweep output dir : "
            f"{self.config.hydra.sweep.dir}"
        )
        sweep_dir = _create_dir(self.config.hydra.sweep.dir)
        if "mode" in self.config.hydra.sweep:
            mode = int(str(self.config.hydra.sweep.mode), 8)
            os.chmod(sweep_dir, mode=mode)

        job_params: list[Any] = []
        for idx, overrides in enumerate(job_overrides):
            idx = initial_job_idx + idx
            lst = " ".join(filter_overrides(overrides))
            log.info(f"\t#{idx} : {lst}")
            job_params.append(
                (
                    list(overrides),
                    "hydra.sweep.dir",
                    idx,
                    f"job_id_for_{idx}",
                    Singleton.get_state(),
                )
            )

        jobs = executor.map_array(self, *zip(*job_params))
        return [j.results()[0] for j in jobs]


class LocalLauncher(BaseSubmititLauncher):
    _EXECUTOR = "local"


class SlurmLauncher(BaseSubmititLauncher):
    _EXECUTOR = "slurm"
