# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import functools
from typing import Any, Callable, Sequence

from omegaconf import DictConfig

from . import version
from ._internal.authorization import _policy_scope
from ._internal.execution_policy import ExecutionWhitelist
from ._internal.execution_policy import (
    execution_whitelist as execution_whitelist_context,
)
from ._internal.utils import _invocation_policy, _run_hydra, get_args_parser
from .types import TaskFunction

_OMITTED: Any = object()


def main(
    config_path: str | None = None,
    config_name: str | None = None,
    version_base: str | None = version._UNSPECIFIED_,
    execution_whitelist: ExecutionWhitelist = _OMITTED,
    *,
    config_search_path: Sequence[str] | None = None,
    authorization: Any = None,
) -> Callable[[TaskFunction], Any]:
    """
    :param config_path: The config path, a directory where Hydra will search for
                        config files. This path is added to Hydra's searchpath.
                        Relative paths are interpreted relative to the declaring python
                        file. Alternatively, you can use the prefix `pkg://` to specify
                        a python package to add to the searchpath.
                        If config_path is None no directory is added to the Config search path.
    :param config_name: The name of the config (usually the file name without the .yaml extension)
    :param execution_whitelist: Trusted targets allowed for calls to instantiate()
                            and for Python logging configured by Hydra. Use
                            authorization=AuthorizationPolicy(execution_whitelist=...)
                            instead when passing a policy.
    :param config_search_path: Additional config sources searched after config_path,
                            in order: absolute file://, pkg://, structured://module or
                            caller:// URIs (caller:// is relative to the declaring file).
    :param authorization: An AuthorizationPolicy active for the whole invocation. Set
                            authorize_from_overrides=False in it when other people can
                            choose the command-line arguments.
    """

    if authorization is not None and execution_whitelist is not _OMITTED:
        raise TypeError(
            "hydra.main() got both authorization and execution_whitelist; pass "
            "AuthorizationPolicy(execution_whitelist=...) as authorization instead"
        )
    policy = _policy_scope(authorization)
    version.setbase(version_base)

    def main_decorator(task_function: TaskFunction) -> Callable[[], None]:
        @functools.wraps(task_function)
        def decorated_main(cfg_passthrough: DictConfig | None = None) -> Any:
            if authorization is None:
                old = None if execution_whitelist is _OMITTED else execution_whitelist
                scope = execution_whitelist_context(old)
            else:
                scope = policy
            with scope:
                if cfg_passthrough is not None:
                    return task_function(cfg_passthrough)
                else:
                    args_parser = get_args_parser()
                    args = args_parser.parse_intermixed_args()
                    # no return value from run_hydra() as it may sometime actually run the task_function
                    # multiple times (--multirun)
                    with _invocation_policy(args):
                        _run_hydra(
                            args=args,
                            args_parser=args_parser,
                            task_function=task_function,
                            config_path=config_path,
                            config_name=config_name,
                            config_search_path=config_search_path,
                        )

        return decorated_main

    return main_decorator
