# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
from typing import Any

from hydra._internal.authorization import LEGACY, _effective_policy, _report
from hydra.errors import InstantiationException
from hydra.plugins.sweeper import Sweeper
from hydra.types import HydraContext, TaskFunction
from hydra.utils import instantiate
from omegaconf import DictConfig

from . import config as config

_PLUGIN = "hydra_plugins.hydra_optuna_sweeper"
_CMA_ES = "optuna.samplers.CmaEsSampler"
# The samplers of Optuna and their parts. Anything else needs an explicit permission.
_SAMPLERS = (
    f"{_PLUGIN}._impl.create_nsgaii_sampler",
    f"{_PLUGIN}._impl.create_nsgaiii_sampler",
    f"{_PLUGIN}.config.raise_motpe_removed",
    "optuna.samplers.BruteForceSampler",
    "optuna.samplers.GPSampler",
    "optuna.samplers.GridSampler",
    "optuna.samplers.NSGAIIISampler",
    "optuna.samplers.NSGAIISampler",
    "optuna.samplers.PartialFixedSampler",
    "optuna.samplers.QMCSampler",
    "optuna.samplers.RandomSampler",
    "optuna.samplers.TPESampler",
    "optuna.samplers.nsgaii.BLXAlphaCrossover",
    "optuna.samplers.nsgaii.PolynomialMutation",
    "optuna.samplers.nsgaii.SBXCrossover",
    "optuna.samplers.nsgaii.SPXCrossover",
    "optuna.samplers.nsgaii.UNDXCrossover",
    "optuna.samplers.nsgaii.UniformCrossover",
    "optuna.samplers.nsgaii.VSBXCrossover",
)


def _create_sampler(config: Any, storage: Any) -> Any:
    if storage is None:
        return instantiate(config, _execution_whitelist_=(*_SAMPLERS, _CMA_ES))
    # With a storage, CMA-ES needs a permission of the application.
    try:
        return instantiate(config, _execution_whitelist_=_SAMPLERS)
    except InstantiationException as error:
        policy = _effective_policy()
        if policy.execution_whitelist is not LEGACY or repr(_CMA_ES) not in str(error):
            raise
        _report("execution_whitelist", [_CMA_ES], policy)
        return instantiate(config, _execution_whitelist_=(*_SAMPLERS, _CMA_ES))


class OptunaSweeper(Sweeper):
    """Class to interface with Optuna"""

    def __init__(
        self,
        sampler: Any,
        direction: Any,
        storage: Any | None,
        study_name: str | None,
        n_trials: int,
        n_jobs: int,
        max_failure_rate: float,
        custom_search_space: str | None,
        params: DictConfig | None,
    ) -> None:
        from ._impl import OptunaSweeperImpl

        sampler = _create_sampler(sampler, storage)

        self.sweeper = OptunaSweeperImpl(
            sampler,
            direction,
            storage,
            study_name,
            n_trials,
            n_jobs,
            max_failure_rate,
            custom_search_space,
            params,
        )

    def setup(
        self,
        *,
        hydra_context: HydraContext,
        task_function: TaskFunction,
        config: DictConfig,
    ) -> None:
        self.sweeper.setup(
            hydra_context=hydra_context, task_function=task_function, config=config
        )

    def sweep(self, arguments: list[str]) -> None:
        return self.sweeper.sweep(arguments)
