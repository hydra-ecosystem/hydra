# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import os
from typing import Any, Sequence

from hydra import version
from hydra._internal.authorization import _open_initialization_session, _policy_scope
from hydra._internal.deprecation_warning import deprecation_warning
from hydra._internal.hydra import Hydra
from hydra._internal.utils import (
    compute_search_path_dir,
    create_config_search_path,
    create_config_search_path_from_sources,
    detect_calling_file_or_module_from_stack_frame,
    detect_task_name,
    resolve_config_search_path,
)
from hydra.errors import HydraException


class initialize:
    """
    Initializes Hydra and add the config_path to the config search path.
    A relative config_path is resolved relative to the parent of the caller, or to the
    current working directory when the caller is not in a file.
    An absolute config_path is used as is.
    Hydra detects the caller type automatically at runtime.

    Supported callers:
    - Python scripts
    - Python modules
    - Unit tests
    - Jupyter notebooks.
    :param config_path: absolute path or path relative to the parent of the caller
    :param job_name: the value for hydra.job.name (By default it is automatically detected based on the caller)
    :param caller_stack_depth: stack depth of the caller, defaults to 1 (direct caller).
    :param config_search_path: additional config sources searched after config_path,
        in order: absolute file://, pkg://, structured://module or caller:// URIs.
    :param authorization: an AuthorizationPolicy for this initialization session.
    """

    def __init__(
        self,
        config_path: str | None = None,
        job_name: str | None = None,
        caller_stack_depth: int = 1,
        version_base: str | None = version._UNSPECIFIED_,
        *,
        config_search_path: Sequence[str] | None = None,
        authorization: Any = None,
    ) -> None:
        # The explicit policy is active before the session captures its policy.
        with (
            _policy_scope(authorization),
            _open_initialization_session() as self._session,
        ):
            version.setbase(version_base)

            calling_file, calling_module = (
                detect_calling_file_or_module_from_stack_frame(caller_stack_depth + 1)
            )
            if job_name is None:
                job_name = detect_task_name(
                    calling_file=calling_file, calling_module=calling_module
                )
            primary = compute_search_path_dir(calling_file, calling_module, config_path)
            sources = ([] if primary is None else [primary]) + (
                resolve_config_search_path(
                    config_search_path, calling_file, calling_module
                )
            )
            csp = create_config_search_path_from_sources(sources)
            Hydra.create_main_hydra2(task_name=job_name, config_search_path=csp)

    def __enter__(self, *args: Any, **kwargs: Any) -> None: ...

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._session.close()

    def __repr__(self) -> str:
        return "hydra.initialize()"


class initialize_config_module:
    """
    Initializes Hydra and add the config_module to the config search path.
    The config module must be an importable regular Python package.
    Its initializer may be Python source or a compiled extension.
    :param config_module: absolute module name, for example "foo.bar.conf".
    :param job_name: the value for hydra.job.name (default is 'app')
    """

    def __init__(
        self,
        config_module: str,
        job_name: str = "app",
        version_base: str | None = version._UNSPECIFIED_,
        *,
        authorization: Any = None,
    ):
        with (
            _policy_scope(authorization),
            _open_initialization_session() as self._session,
        ):
            version.setbase(version_base)

            Hydra.create_main_hydra_file_or_module(
                calling_file=None,
                calling_module=f"{config_module}.{job_name}",
                config_path=None,
                job_name=job_name,
            )

    def __enter__(self, *args: Any, **kwargs: Any) -> None: ...

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._session.close()

    def __repr__(self) -> str:
        return "hydra.initialize_config_module()"


class initialize_config_dir:
    """
    Initializes Hydra and add an absolute config dir to the to the config search path.
    The config_dir is always a path on the file system and is must be an absolute path.
    Relative paths will result in an error.
    :param config_dir: absolute file system path
    :param job_name: the value for hydra.job.name (default is 'app')
    """

    def __init__(
        self,
        config_dir: str,
        job_name: str = "app",
        version_base: str | None = version._UNSPECIFIED_,
        *,
        authorization: Any = None,
    ) -> None:
        with (
            _policy_scope(authorization),
            _open_initialization_session() as self._session,
        ):
            version.setbase(version_base)

            # Relative here would be interpreted as relative to cwd, which - depending on when it run
            # may have unexpected meaning. best to force an absolute path to avoid confusion.
            # Can consider using hydra.utils.to_absolute_path() to convert it at a future point if there is demand.
            if not os.path.isabs(config_dir):
                raise HydraException(
                    "initialize_config_dir() requires an absolute config_dir as input"
                )
            csp = create_config_search_path(search_path_dir=config_dir)
            Hydra.create_main_hydra2(task_name=job_name, config_search_path=csp)

    def __enter__(self, *args: Any, **kwargs: Any) -> None: ...

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._session.close()

    def __repr__(self) -> str:
        return "hydra.initialize_config_dir()"


class initialize_config_search_path(initialize):
    """Deprecated: use initialize(config_search_path=[...]) instead."""

    def __init__(
        self,
        config_search_path: Sequence[str],
        job_name: str = "app",
        *,
        authorization: Any = None,
    ) -> None:
        if isinstance(config_search_path, (str, bytes)) or not isinstance(
            config_search_path, Sequence
        ):
            raise HydraException("config_search_path must be a sequence of URI strings")
        if not config_search_path:
            raise HydraException("config_search_path requires at least one entry")
        deprecation_warning(
            "initialize_config_search_path() is deprecated; use "
            "initialize(config_path=None, config_search_path=[...]) instead. See "
            "https://hydra.cc/docs/advanced/authorization/",
            stacklevel=2,
        )
        super().__init__(
            config_path=None,
            job_name=job_name,
            caller_stack_depth=2,
            config_search_path=config_search_path,
            authorization=authorization,
        )

    def __repr__(self) -> str:
        return "hydra.initialize_config_search_path()"
