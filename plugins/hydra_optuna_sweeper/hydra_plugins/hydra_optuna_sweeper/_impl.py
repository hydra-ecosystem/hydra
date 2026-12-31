# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import functools
import logging
import sys
from decimal import Decimal
from fractions import Fraction
from math import ceil, ulp
from typing import (
    Any,
    Callable,
    Literal,
    MutableSequence,
    Sequence,
    cast,
)

import numpy
import optuna
from hydra._internal.authorization import (
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
    _effective_policy,
    _report,
    authorize_output_path,
)
from hydra.core.override_parser.overrides_parser import OverridesParser
from hydra.core.override_parser.types import (
    ChoiceSweep,
    FloatRange,
    IntervalSweep,
    Override,
    RangeSweep,
    Transformer,
)
from hydra.core.plugins import Plugins
from hydra.core.utils import _save_output
from hydra.plugins.sweeper import Sweeper
from hydra.types import HydraContext, TaskFunction
from hydra.utils import instantiate
from omegaconf import DictConfig, OmegaConf
from optuna.distributions import (
    BaseDistribution,
    CategoricalChoiceType,
    CategoricalDistribution,
    FloatDistribution,
    IntDistribution,
)
from optuna.trial import Trial

from .config import Direction

log = logging.getLogger(__name__)


def create_nsgaii_sampler(
    mutation: Any | None = None, **kwargs: Any
) -> optuna.samplers.NSGAIISampler:
    # Optuna v5 adds mutation; omit it when unset for v4 compatibility.
    if mutation is not None:
        kwargs["mutation"] = mutation
    return optuna.samplers.NSGAIISampler(**kwargs)


def create_nsgaiii_sampler(
    reference_points: list[list[float]] | None = None,
    mutation: Any | None = None,
    **kwargs: Any,
) -> optuna.samplers.NSGAIIISampler:
    if (points := reference_points) is not None:
        kwargs["reference_points"] = numpy.asarray(points, dtype=float)
    # Optuna v5 adds mutation; omit it when unset for v4 compatibility.
    if mutation is not None:
        kwargs["mutation"] = mutation
    return optuna.samplers.NSGAIIISampler(**kwargs)


def create_optuna_distribution_from_override(override: Override) -> Any:
    if not override.is_sweep_override():
        return override.get_value_element_as_str()

    value = override.value()
    choices: list[CategoricalChoiceType] = []
    if override.is_choice_sweep():
        assert isinstance(value, ChoiceSweep)
        for x in override.sweep_iterator(transformer=Transformer.encode):
            assert isinstance(x, (str, int, float, bool, type(None))), (
                f"A choice sweep expects str, int, float, bool, or None type. Got {type(x)}."
            )
            choices.append(x)
        return CategoricalDistribution(choices)

    if override.is_range_sweep():
        assert isinstance(value, RangeSweep)
        assert value.start is not None
        assert value.stop is not None
        if value.step == 0:
            raise ValueError("An Optuna range sweep requires a nonzero step.")
        if value.shuffle or value.transformers:
            for x in override.sweep_iterator(transformer=Transformer.encode):
                assert isinstance(x, (str, int, float, bool, type(None))), (
                    f"A choice sweep expects str, int, float, bool, or None type. Got {type(x)}."
                )
                choices.append(x)
            return CategoricalDistribution(choices)
        values = value.range()
        if isinstance(values, range):
            if not values:
                raise ValueError(
                    "An Optuna range sweep must contain at least one value."
                )
            low, high = sorted((values[0], values[-1]))
            return IntDistribution(low, high, step=abs(values.step))

        assert isinstance(values.start, Decimal)
        assert isinstance(values.stop, Decimal)
        assert isinstance(values.step, Decimal)
        count = ceil(
            (Fraction(values.stop) - Fraction(values.start)) / Fraction(values.step)
        )
        if count <= 0:
            raise ValueError("An Optuna range sweep must contain at least one value.")
        # Optuna includes both endpoints; Hydra's stop is exclusive.
        last = values.start + (count - 1) * values.step
        low_float, high_float = sorted((float(values.start), float(last)))
        step_float = float(abs(values.step))
        if (
            Decimal(str(low_float)) != min(values.start, last)
            or Decimal(str(high_float)) != max(values.start, last)
            or Decimal(str(step_float)) != abs(values.step)
            or (
                step_float < max(ulp(low_float), ulp(high_float))
                and low_float != high_float
            )
        ):
            for x in override.sweep_iterator(transformer=Transformer.encode):
                assert isinstance(x, (str, int, float, bool, type(None))), (
                    f"A choice sweep expects str, int, float, bool, or None type. Got {type(x)}."
                )
                choices.append(x)
            return CategoricalDistribution(choices)
        return FloatDistribution(low_float, high_float, step=step_float)

    if override.is_interval_sweep():
        assert isinstance(value, IntervalSweep)
        assert value.start is not None
        assert value.end is not None
        if "log" in value.tags:
            if isinstance(value.start, int) and isinstance(value.end, int):
                return IntDistribution(int(value.start), int(value.end), log=True)
            return FloatDistribution(value.start, value.end, log=True)
        else:
            if isinstance(value.start, int) and isinstance(value.end, int):
                return IntDistribution(value.start, value.end)
            return FloatDistribution(value.start, value.end)

    raise NotImplementedError(f"{override} is not supported by Optuna sweeper.")


def create_params_from_overrides(
    arguments: list[str],
) -> tuple[dict[str, BaseDistribution], dict[str, Any], list[str]]:
    parser = OverridesParser.create()
    parsed = parser.parse_overrides(arguments)
    search_space_distributions = dict()
    fixed_params = dict()
    fixed_overrides = []

    for override in parsed:
        if override.is_delete():
            assert override.input_line is not None
            fixed_overrides.append(override.input_line)
            continue
        param_name = override.get_key_element()
        value = create_optuna_distribution_from_override(override)
        # The last override for a key wins, whether it is a sweep or a fixed value.
        if isinstance(value, BaseDistribution):
            fixed_params.pop(param_name, None)
            search_space_distributions[param_name] = value
        else:
            search_space_distributions.pop(param_name, None)
            fixed_params[param_name] = value
    return search_space_distributions, fixed_params, fixed_overrides


def _authorize_storage(storage: Any) -> Any:
    """Check the file of an SQLite storage, and return a URL with its real path."""
    if not isinstance(storage, str) or not storage.startswith("sqlite"):
        return storage
    from sqlalchemy.engine import make_url

    url = make_url(storage)
    if url.database in (None, "", ":memory:"):
        return storage
    if url.database.startswith("file:") or "uri" in url.query:
        # SQLite reads the location and options from this text itself.
        policy = _effective_policy()
        if policy.allowed_output_dirs is not UNSAFE_DISABLE_AUTHORIZATION_CHECKS:
            _report("allowed_output_dirs", [f"SQLite URI: {storage}"], policy)
        return storage
    url = url.set(database=authorize_output_path(url.database))
    return url.render_as_string(hide_password=False)


class OptunaSweeperImpl(Sweeper):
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
        self.sampler = sampler
        self.direction = direction
        self.storage = storage
        self.study_name = study_name
        self.n_trials = n_trials
        self.n_jobs = n_jobs
        self.max_failure_rate = max_failure_rate
        assert self.max_failure_rate >= 0.0
        assert self.max_failure_rate <= 1.0
        self.custom_search_space_extender: (
            Callable[[DictConfig, Trial], None] | None
        ) = None
        if custom_search_space:
            self.custom_search_space_extender = instantiate(
                {
                    "_target_": custom_search_space,
                    "_partial_": True,
                }
            )
        self.params = params
        self.job_idx: int = 0

    def _process_searchspace_config(self) -> None:
        if self.params is None:
            self.params = OmegaConf.create({})

    def setup(
        self,
        *,
        hydra_context: HydraContext,
        task_function: TaskFunction,
        config: DictConfig,
    ) -> None:
        self.job_idx = 0
        self.config = config
        self.hydra_context = hydra_context
        self.launcher = Plugins.instance().instantiate_launcher(
            config=config, hydra_context=hydra_context, task_function=task_function
        )
        self.sweep_dir = config.hydra.sweep.dir

    def _get_directions(self) -> list[str]:
        if isinstance(self.direction, MutableSequence):
            return [d.name if isinstance(d, Direction) else d for d in self.direction]
        elif isinstance(self.direction, str):
            return [self.direction]
        return [self.direction.name]

    def _configure_trials(
        self,
        trials: list[Trial],
        search_space_distributions: dict[str, BaseDistribution],
        fixed_params: dict[str, Any],
        fixed_overrides: list[str],
    ) -> Sequence[Sequence[str]]:
        overrides = []
        for trial in trials:
            for param_name, distribution in search_space_distributions.items():
                assert type(param_name) is str
                trial._suggest(param_name, distribution)
            for param_name, value in fixed_params.items():
                trial.set_user_attr(param_name, value)

            if self.custom_search_space_extender:
                assert self.config is not None
                self.custom_search_space_extender(self.config, trial)

            overlap = trial.params.keys() & trial.user_attrs
            if len(overlap):
                raise ValueError(
                    "Overlapping fixed parameters and search space parameters found!"
                    f"Overlapping parameters: {list(overlap)}"
                )
            params = dict(trial.params)
            params.update(fixed_params)

            overrides.append(
                tuple(f"{name}={val}" for name, val in params.items())
                + tuple(fixed_overrides)
            )
        return overrides

    def _parse_sweeper_params_config(self) -> list[str]:
        if not self.params:
            return []

        return [f"{k!s}={v}" for k, v in self.params.items()]

    @staticmethod
    def _to_grid_sampler_choices(distribution: BaseDistribution) -> Any:
        if isinstance(distribution, CategoricalDistribution):
            return distribution.choices
        elif isinstance(distribution, IntDistribution):
            assert distribution.step is not None, (
                "`step` of IntDistribution must be a positive integer."
            )
            return list(
                range(distribution.low, distribution.high + 1, distribution.step)
            )
        elif (
            isinstance(distribution, FloatDistribution)
            and distribution.step is not None
        ):
            choices = list(
                FloatRange(
                    distribution.low,
                    distribution.high,
                    distribution.step,
                )
            )
            if not choices or choices[-1] != distribution.high:
                choices.append(distribution.high)
            return choices
        else:
            raise ValueError("GridSampler only supports discrete distributions.")

    def sweep(self, arguments: list[str]) -> None:
        assert self.config is not None
        assert self.launcher is not None
        assert self.hydra_context is not None
        assert self.job_idx is not None

        self._process_searchspace_config()
        params_conf = self._parse_sweeper_params_config()
        params_conf.extend(arguments)

        is_grid_sampler = (
            isinstance(self.sampler, functools.partial)
            and self.sampler.func == optuna.samplers.GridSampler
        )

        (
            override_search_space_distributions,
            fixed_params,
            fixed_overrides,
        ) = create_params_from_overrides(params_conf)

        search_space_distributions = override_search_space_distributions

        if is_grid_sampler:
            search_space_for_grid_sampler = {
                name: self._to_grid_sampler_choices(distribution)
                for name, distribution in search_space_distributions.items()
            }

            self.sampler = self.sampler(search_space_for_grid_sampler)
            n_trial = 1
            for v in search_space_for_grid_sampler.values():
                n_trial *= len(v)
            self.n_trials = min(self.n_trials, n_trial)
            log.info(
                f"Updating num of trials to {self.n_trials} due to using GridSampler."
            )

        directions = self._get_directions()

        study = optuna.create_study(
            study_name=self.study_name,
            storage=_authorize_storage(self.storage),
            sampler=self.sampler,
            directions=cast(list[Literal["minimize", "maximize"]], directions),
            load_if_exists=True,
        )
        log.info(f"Study name: {study.study_name}")
        log.info(f"Storage: {self.storage}")
        log.info(f"Sampler: {type(self.sampler).__name__}")
        log.info(f"Directions: {directions}")

        batch_size = self.n_jobs
        n_trials_to_go = self.n_trials

        while n_trials_to_go > 0:
            batch_size = min(n_trials_to_go, batch_size)

            trials = [study.ask() for _ in range(batch_size)]
            overrides = self._configure_trials(
                trials, search_space_distributions, fixed_params, fixed_overrides
            )

            self.validate_batch_is_legal(overrides)
            returns = self.launcher.launch(overrides, initial_job_idx=self.job_idx)
            self.job_idx += len(returns)
            failures = []
            for trial, ret in zip(trials, returns):
                values: list[float] | None = None
                state: optuna.trial.TrialState = optuna.trial.TrialState.COMPLETE
                try:
                    if len(directions) == 1:
                        try:
                            values = [float(ret.return_value)]
                        except (ValueError, TypeError):
                            raise ValueError(
                                f"Return value must be float-castable. Got '{ret.return_value}'."
                            ).with_traceback(sys.exc_info()[2])
                    else:
                        try:
                            values = [float(v) for v in ret.return_value]
                        except (ValueError, TypeError):
                            raise ValueError(
                                "Return value must be a list or tuple of float-castable values."
                                f" Got '{ret.return_value}'."
                            ).with_traceback(sys.exc_info()[2])
                        if len(values) != len(directions):
                            raise ValueError(
                                "The number of the values and the number of the objectives are"
                                f" mismatched. Expect {len(directions)}, but actually {len(values)}."
                            )

                    try:
                        study.tell(trial=trial, state=state, values=values)
                    except RuntimeError as e:
                        if (
                            is_grid_sampler
                            and "`Study.stop` is supposed to be invoked inside an objective function or a callback."
                            in str(e)
                        ):
                            pass
                        else:
                            raise e

                except Exception as e:
                    state = optuna.trial.TrialState.FAIL
                    study.tell(trial=trial, state=state, values=None)
                    log.warning(f"Failed experiment: {e}")
                    failures.append(e)

            # raise if too many failures
            if len(failures) / len(returns) > self.max_failure_rate:
                log.error(
                    f"Failed {failures} times out of {len(returns)} "
                    f"with max_failure_rate={self.max_failure_rate}."
                )
                assert len(failures) > 0
                for ret in returns:
                    ret.return_value  # delegate raising to JobReturn, with actual traceback

            n_trials_to_go -= batch_size

        results_to_serialize: dict[str, Any]
        if len(directions) < 2:
            best_trial = study.best_trial
            results_to_serialize = {
                "name": "optuna",
                "best_params": best_trial.params,
                "best_value": best_trial.value,
            }
            log.info(f"Best parameters: {best_trial.params}")
            log.info(f"Best value: {best_trial.value}")
        else:
            best_trials = study.best_trials
            pareto_front = [
                {"params": t.params, "values": t.values} for t in best_trials
            ]
            results_to_serialize = {
                "name": "optuna",
                "solutions": pareto_front,
            }
            log.info(f"Number of Pareto solutions: {len(best_trials)}")
            for t in best_trials:
                log.info(f"    Values: {t.values}, Params: {t.params}")
        _save_output(
            OmegaConf.create(results_to_serialize),
            f"{self.config.hydra.sweep.dir}/optimization_results.yaml",
        )
