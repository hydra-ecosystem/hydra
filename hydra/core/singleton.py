# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
from copy import deepcopy
from typing import Any

from omegaconf.basecontainer import BaseContainer

from hydra.errors import HydraException


class Singleton(type):
    _instances: dict[type, "Singleton"] = {}

    def __call__(cls, *args: Any, **kwargs: Any) -> Any:
        if cls not in cls._instances:
            cls._instances[cls] = super().__call__(*args, **kwargs)
        return cls._instances[cls]

    def instance(cls: Any, *args: Any, **kwargs: Any) -> Any:
        return cls(*args, **kwargs)

    @staticmethod
    def get_state() -> Any:
        instances = deepcopy(Singleton._instances)
        # Plugins can cause issues for pickling the singleton state
        # Exclude them and re-initialize them on set_state()
        from hydra.core.plugins import Plugins

        instances.pop(Plugins, None)
        return {
            "instances": instances,
            "omegaconf_resolvers": deepcopy(BaseContainer._resolvers),
            "authorization_bootstrap": Plugins._worker_bootstrap(),
        }

    @staticmethod
    def set_state(state: Any) -> None:
        from hydra._internal.authorization import _require_worker_policy
        from hydra.core.plugins import Plugins

        if "authorization_bootstrap" not in state:
            raise HydraException(
                "Singleton state has no 'authorization_bootstrap' entry. "
                "Pass the complete result of Singleton.get_state()."
            )
        bootstrap = state["authorization_bootstrap"]
        _require_worker_policy(bootstrap, "Restoring Hydra state")
        Singleton._instances = state["instances"]
        # Rebuild the Plugins singleton under the installed policy.
        Plugins.instance()._adopt(bootstrap)
        BaseContainer._resolvers = deepcopy(state["omegaconf_resolvers"])
