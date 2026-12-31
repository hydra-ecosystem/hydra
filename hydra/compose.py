# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved

from contextlib import nullcontext
from typing import Any

from omegaconf import DictConfig, open_dict

from hydra._internal.authorization import _mark_typed, _policy_scope
from hydra.core.global_hydra import GlobalHydra
from hydra.types import RunMode


def compose(
    config_name: str | None = None,
    overrides: list[str] | None = None,
    return_hydra_config: bool = False,
    *,
    authorization: Any = None,
) -> DictConfig:
    """
    :param config_name: the name of the config
           (usually the file name without the .yaml extension)
    :param overrides: list of overrides for config file
    :param return_hydra_config: True to return the hydra config node in the result
    :param authorization: an AuthorizationPolicy applied to this call only, on top of
           the initialized session and the surrounding policy
    :return: the composed config
    """

    if overrides is None:
        overrides = []

    assert GlobalHydra().is_initialized(), (
        "GlobalHydra is not initialized, use @hydra.main() or call one of the hydra initialization methods first"
    )

    gh = GlobalHydra.instance()
    assert gh.hydra is not None
    session = gh._session.active() if gh._session is not None else nullcontext()
    with session, _policy_scope(authorization):
        from hydra.core.plugins import Plugins

        # Narrowing the initialized plugin selection works; widening it is refused.
        Plugins.instance()._current_policy()
        cfg = gh.hydra.compose_config(
            config_name=config_name,
            overrides=_mark_typed(overrides),
            run_mode=RunMode.RUN,
            from_shell=False,
            with_log_configuration=False,
        )
    assert isinstance(cfg, DictConfig)

    if not return_hydra_config:
        if "hydra" in cfg:
            with open_dict(cfg):
                del cfg["hydra"]

    return cfg
