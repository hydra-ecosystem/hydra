# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
from copy import deepcopy
from typing import Any

from omegaconf.basecontainer import BaseContainer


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
        from hydra._internal.authorization import (
            _check_restored_bootstrap,
            _current_session,
            _end_replaced_sessions,
        )
        from hydra.core.global_hydra import GlobalHydra
        from hydra.core.plugins import Plugins

        bootstrap = state.get("authorization_bootstrap")
        _check_restored_bootstrap(bootstrap)
        _end_replaced_sessions(state["instances"])
        Singleton._instances = state["instances"]
        if GlobalHydra in Singleton._instances:
            GlobalHydra.instance()._session = _current_session()
        # Rebuild the Plugins singleton under the installed policy.
        Plugins.instance()._adopt(bootstrap)
        BaseContainer._resolvers = deepcopy(state["omegaconf_resolvers"])
