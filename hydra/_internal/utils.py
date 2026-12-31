# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import argparse
import inspect
import logging.config
import os
import sys
import traceback
import warnings
from contextlib import contextmanager, nullcontext
from os.path import dirname, join, normpath, realpath
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Iterator, NoReturn, Sequence, cast

from omegaconf import OmegaConf
from omegaconf.errors import OmegaConfBaseException

from hydra._internal._locate import _locate as _locate_impl
from hydra._internal.config_search_path_impl import ConfigSearchPathImpl
from hydra._internal.config_source_path import file_uri_path
from hydra.core.config_search_path import ConfigSearchPath, SearchPathQuery
from hydra.core.utils import (
    JobStatus,
    _create_synthetic_frame,
    _exception_group_members,
    get_valid_filename,
    validate_config_path,
)
from hydra.errors import (
    CompactHydraException,
    HydraException,
    InstantiationException,
    SearchPathException,
)
from hydra.types import RunMode, TaskFunction

if TYPE_CHECKING:
    from hydra.core.override_parser.types import Override

log = logging.getLogger(__name__)


def _get_module_name_override() -> str | None:
    module_envs = ["HYDRA_MAIN_MODULE", "FB_PAR_MAIN_MODULE", "FB_XAR_MAIN_MODULE"]
    for module_env in module_envs:
        if module_env in os.environ:
            return os.environ[module_env]
    return None


def detect_calling_file_or_module_from_task_function(
    task_function: Any,
) -> tuple[str | None, str | None]:
    # if function is decorated, unwrap it
    while hasattr(task_function, "__wrapped__"):
        task_function = task_function.__wrapped__

    mdl = task_function.__module__
    override = _get_module_name_override()
    if override is not None:
        mdl = override

    calling_file: str | None
    calling_module: str | None
    if mdl not in (None, "__main__"):
        calling_file = None
        calling_module = mdl
    else:
        try:
            calling_file = inspect.getfile(task_function)
        except TypeError:
            calling_file = None
        calling_module = None

    return calling_file, calling_module


def detect_calling_file_or_module_from_stack_frame(
    stack_depth: int,
) -> tuple[str | None, str | None]:
    return _detect_calling_file_or_module(inspect.stack()[stack_depth])


def detect_calling_file_of_policy() -> str:
    """Return the file of the code that creates an authorization policy.

    Hydra's own frames do not count, so a helper of Hydra can create the policy.
    """
    for frame in inspect.stack():
        name = str(frame[0].f_globals.get("__name__"))
        if not name.startswith("hydra._internal."):
            break
    calling_file, _ = _detect_calling_file_or_module(frame)
    assert calling_file is not None
    return calling_file


def _detect_calling_file_or_module(
    frame: inspect.FrameInfo,
) -> tuple[str | None, str | None]:
    if is_notebook() and "_dh" in frame[0].f_globals:
        pynb_dir = frame[0].f_globals["_dh"][0]
        calling_file = join(pynb_dir, "notebook.ipynb")
        return calling_file, None

    calling_file = frame.filename
    calling_module = None
    try:
        calling_module = _get_module_name_override()
        if calling_module is None:
            calling_module = frame[0].f_globals[frame[3]].__module__
    except KeyError:
        try:
            calling_module = frame[0].f_locals["self"].__module__
        except KeyError:
            pass

    return calling_file, calling_module


def is_notebook() -> bool:
    try:
        shell = get_ipython().__class__.__name__  # type: ignore
        if shell == "ZMQInteractiveShell":
            return True  # Jupyter notebook or qtconsole
        elif shell == "TerminalInteractiveShell":
            return False  # Terminal running IPython
        else:
            return False  # Other type (?)
    except NameError:
        return False


def detect_task_name(calling_file: str | None, calling_module: str | None) -> str:
    if calling_file is not None:
        target_file = os.path.basename(calling_file)
        task_name = get_valid_filename(os.path.splitext(target_file)[0])
    elif calling_module is not None:
        last_dot = calling_module.rfind(".")
        if last_dot != -1:
            task_name = calling_module[last_dot + 1 :]
        else:
            task_name = calling_module
    else:
        raise ValueError()

    return task_name


def compute_search_path_dir(
    calling_file: str | None,
    calling_module: str | None,
    config_path: str | None,
) -> str | None:
    if config_path is not None:
        if os.path.isabs(config_path):
            return config_path
        if config_path.startswith("pkg://"):
            return config_path

    if calling_file is not None:
        abs_base_dir = realpath(dirname(calling_file))

        if config_path is not None:
            search_path_dir = join(abs_base_dir, config_path)
        else:
            return None

        search_path_dir = normpath(search_path_dir)
    elif calling_module is not None:
        last_dot = calling_module.rfind(".")
        if last_dot != -1:
            calling_module = calling_module[0:last_dot]
        else:
            calling_module = ""

        if config_path is not None:
            config_path = config_path.replace(os.path.sep, "/")
            while str.startswith(config_path, "../"):
                config_path = config_path[len("../") :]
                last_dot = calling_module.rfind(".")
                if last_dot != -1:
                    calling_module = calling_module[0:last_dot]
                else:
                    calling_module = ""

        search_path_dir = "pkg://" + calling_module

        if config_path is not None:
            if calling_module != "":
                search_path_dir = search_path_dir + "/" + config_path
            else:
                search_path_dir = search_path_dir + config_path
    else:
        raise ValueError()

    return search_path_dir


def is_under_debugger() -> bool:
    """
    Attempts to detect if running under a debugger
    """
    frames = inspect.stack()
    if len(frames) >= 3:
        filename = frames[-3].filename
        if filename.endswith("/pdb.py"):
            return True
        elif filename.endswith("/pydevd.py"):
            return True

    # unknown debugging will sometimes set sys.trace
    return sys.gettrace() is not None


def create_automatic_config_search_path(
    calling_file: str | None,
    calling_module: str | None,
    config_path: str | None,
) -> ConfigSearchPath:
    search_path_dir = compute_search_path_dir(calling_file, calling_module, config_path)
    return create_config_search_path(search_path_dir)


def create_config_search_path(search_path_dir: str | None) -> ConfigSearchPath:
    sources = [] if search_path_dir is None else [search_path_dir]
    return create_config_search_path_from_sources(sources)


def resolve_config_search_path(
    config_search_path: Sequence[str] | None,
    calling_file: str | None,
    calling_module: str | None,
) -> list[str]:
    """Validate trusted config_search_path URIs and resolve caller:// entries."""
    if config_search_path is None:
        return []
    if isinstance(config_search_path, (str, bytes)) or not isinstance(
        config_search_path, Sequence
    ):
        raise HydraException("config_search_path must be a sequence of URI strings")
    return [
        resolve_config_source(
            f"config_search_path entry {index}", entry, calling_file, calling_module
        )
        for index, entry in enumerate(config_search_path)
    ]


def resolve_config_source(
    name: str, entry: Any, calling_file: str | None, calling_module: str | None
) -> str:
    """Validate a config source URI from trusted code and resolve caller://."""

    def refuse(problem: str) -> NoReturn:
        raise HydraException(
            f"{name} {problem}. Valid forms: 'file:///absolute/folder', "
            "'file:///C:/folder' on Windows, 'caller://relative/folder', 'pkg://package' and 'structured://module'"
        )

    if not isinstance(entry, str):
        refuse("must be a URI string")
    scheme, separator, path = entry.partition("://")
    if not separator:
        refuse("must be a URI")
    if scheme == "caller":
        if (
            path.startswith("/")
            or os.path.isabs(path)
            or os.path.splitdrive(path)[0]
            or "://" in path
        ):
            refuse("requires a relative caller path")
        if calling_file is not None and os.path.isfile(calling_file):
            # Tools such as cProfile run a script under the relative name they got.
            calling_file = os.path.abspath(calling_file)
        no_caller = calling_file is None and calling_module is None
        if no_caller or (calling_file is not None and not os.path.isabs(calling_file)):
            refuse("uses caller://, but the calling code is not in a file")
        caller_path = compute_search_path_dir(
            calling_file,
            calling_module,
            path or ("." if calling_file is not None else None),
        )
        assert caller_path is not None
        if "://" not in caller_path:
            # Pin the location now; a later job chdir must not move it.
            caller_path = f"file://{os.path.abspath(caller_path)}"
        return caller_path
    if not scheme or not path:
        refuse("must have a scheme and path")
    builtin = ("file", "pkg", "structured", "caller")
    if scheme not in builtin and scheme.lower() in builtin:
        refuse("must have a lowercase scheme")
    if scheme == "file":
        path = file_uri_path(path)
        if not os.path.isabs(path):
            refuse("requires an absolute file path")
        return f"file://{path}"
    return entry


def create_config_search_path_from_sources(
    sources: Sequence[str], config_path_flag: str | None = None
) -> ConfigSearchPath:
    """
    :param sources: sources that trusted code selected
    :param config_path_flag: the source that --config-path selected instead of the
        config_path of the application. It comes first.
    """
    from hydra._internal.authorization import (
        _FROM_CODE,
        _FROM_CONFIG_PATH,
        _declare_command_line_source,
        _declare_hook_changes,
        _declare_source,
    )
    from hydra.core.plugins import Plugins
    from hydra.plugins.search_path_plugin import SearchPathPlugin

    search_path = ConfigSearchPathImpl()
    search_path.append("hydra", "pkg://hydra.conf")
    _declare_source(search_path.get_path()[-1], _FROM_CODE)

    if config_path_flag is not None:
        search_path.append("main", config_path_flag)
        _declare_command_line_source(search_path.get_path()[-1], _FROM_CONFIG_PATH)
    for source in sources:
        search_path.append("main", source)
        _declare_source(search_path.get_path()[-1], _FROM_CODE)

    search_path_plugins = Plugins.instance().discover(SearchPathPlugin)
    for spp in search_path_plugins:
        plugin = spp()
        assert isinstance(plugin, SearchPathPlugin)
        plugin.manipulate_search_path(search_path)
        # Authorized hooks declare the entries they add or change.
        _declare_hook_changes(search_path.get_path())

    search_path.append("schema", "structured://")
    _declare_source(search_path.get_path()[-1], _FROM_CODE)

    return search_path


def _is_env_set(name: str) -> bool:
    return name in os.environ and os.environ[name] == "1"


def _build_traceback(frames: list[TracebackType]) -> TracebackType | None:
    result: TracebackType | None = None
    for frame in reversed(frames):
        result = TracebackType(result, frame.tb_frame, frame.tb_lasti, frame.tb_lineno)
    return result


def _traceback_module(tb: TracebackType, hydra_root: str | None = None) -> str:
    frame = tb.tb_frame
    module = frame.f_globals.get("__name__")
    if isinstance(module, str):
        return module
    if "_SyntheticTraceback" not in frame.f_globals:
        return ""

    # JobReturn restores remote frames with only their original code location.
    filename = frame.f_code.co_filename.replace("\\", "/")
    if hydra_root is not None and filename.startswith(hydra_root + "/"):
        if filename.endswith(".py"):
            relative = filename[len(hydra_root) + 1 : -3]
            return "hydra." + relative.replace("/", ".")
    if filename.endswith("/hydra/core/utils.py") and frame.f_code.co_name in {
        "run_job",
        "_run_job",
    }:
        return "hydra.core.utils"
    if "/importlib/" in filename:
        return "importlib." + filename.rsplit("/importlib/", 1)[1].removesuffix(
            ".py"
        ).replace("/", ".")
    if filename.startswith("<frozen importlib."):
        return filename.removeprefix("<frozen ").removesuffix(">")
    return ""


def _hidden_hydra_frame() -> TracebackType:
    # A path below the null device cannot resolve to unrelated local source.
    return TracebackType(
        None,
        _create_synthetic_frame(
            os.path.join(os.devnull, "Hydra frames hidden"), "omitted", 1
        ),
        -1,
        1,
    )


def _job_traceback(
    tb: TracebackType | None,
) -> tuple[TracebackType, str] | None:
    # The traceback before run_job belongs to Hydra's startup machinery.
    # The next frame is the application's entry point when a job was called.
    while tb is not None:
        if _traceback_module(
            tb
        ) == "hydra.core.utils" and tb.tb_frame.f_code.co_name in {
            "run_job",
            "_run_job",
        }:
            filename = tb.tb_frame.f_code.co_filename.replace("\\", "/")
            if not filename.endswith("/hydra/core/utils.py"):
                tb = tb.tb_next
                continue
            hydra_root = filename[: -len("/core/utils.py")]
            next_tb = tb.tb_next
            if next_tb is not None and not _traceback_module(
                next_tb, hydra_root
            ).startswith("hydra."):
                job_return = tb.tb_frame.f_locals.get("ret")
                restored = (
                    "_SyntheticTraceback" in tb.tb_frame.f_globals
                    and "__name__" not in tb.tb_frame.f_globals
                )
                if getattr(job_return, "status", None) is JobStatus.FAILED or restored:
                    return next_tb, hydra_root
        tb = tb.tb_next
    return None


def _filter_hydra_frames(
    tb: TracebackType | None, hydra_root: str
) -> TracebackType | None:
    frames = []
    hidden = False
    while tb is not None:
        if _traceback_module(tb, hydra_root).startswith("hydra."):
            hidden = True
        else:
            if hidden:
                frames.append(_hidden_hydra_frame())
            hidden = False
            frames.append(tb)
        tb = tb.tb_next
    if hidden:
        frames.append(_hidden_hydra_frame())
    return _build_traceback(frames)


def _hydra_cause_wrapper(error: BaseException, hydra_root: str) -> bool:
    error_type = type(error)
    instantiation_wrapper = (
        error_type.__module__ == InstantiationException.__module__
        and error_type.__name__ == InstantiationException.__name__
    )
    import_wrapper = (
        error_type.__module__ == ImportError.__module__
        and error_type.__name__ == ImportError.__name__
    )
    if not instantiation_wrapper and not import_wrapper:
        return False
    tb = error.__traceback__
    if tb is None:
        return False
    # The last frame is the raise site; user errors may traverse Hydra frames.
    while tb.tb_next is not None:
        tb = tb.tb_next
    return (
        instantiation_wrapper
        and _traceback_module(tb, hydra_root).startswith("hydra._internal.instantiate.")
    ) or (
        import_wrapper
        and _traceback_module(tb, hydra_root) == "hydra._internal._locate"
    )


def _report_job_traceback(
    ex: BaseException, job_tb: TracebackType, hydra_root: str
) -> None:
    filtered_tb = _filter_hydra_frames(job_tb, hydra_root)
    saved_tracebacks = []
    saved_args = []
    saved_import_messages = []
    try:
        pending: list[BaseException] = [ex]
        seen = set()
        while pending:
            current = pending.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            saved_tracebacks.append((current, current.__traceback__))
            trim_hydra_wrapper = _hydra_cause_wrapper(current, hydra_root)
            BaseException.with_traceback(
                current,
                filtered_tb
                if current is ex
                else _filter_hydra_frames(current.__traceback__, hydra_root),
            )
            if trim_hydra_wrapper and current.__cause__ is not None:
                message = str(current)
                repeated_cause = f"\n{repr(current.__cause__)}"
                if repeated_cause in message:
                    trimmed = message.replace(repeated_cause, "", 1)
                    original_args = current.args
                    current.args = (trimmed,)
                    saved_args.append((current, original_args))
                    if isinstance(current, ImportError):
                        # ImportError.__str__ uses msg rather than args.
                        saved_import_messages.append((current, current.msg))
                        current.msg = trimmed
            pending.extend(reversed(_exception_group_members(current)))
            chained = current.__cause__
            if chained is None and not current.__suppress_context__:
                chained = current.__context__
            if chained is not None:
                pending.append(chained)

        exception_hook = sys.excepthook
        if exception_hook is sys.__excepthook__ or not callable(exception_hook):
            traceback.print_exception(type(ex), ex, filtered_tb)
        else:
            try:
                exception_hook(type(ex), ex, filtered_tb)
            except Exception:
                traceback.print_exception(type(ex), ex, filtered_tb)
    finally:
        for error, original_args in saved_args:
            error.args = original_args
        for error, original_msg in saved_import_messages:
            error.msg = original_msg
        for error, original_tb in saved_tracebacks:
            BaseException.with_traceback(error, original_tb)


def run_and_report(func: Any) -> Any:
    try:
        return func()
    except Exception as ex:
        if _is_env_set("HYDRA_FULL_ERROR") or is_under_debugger():
            raise ex
        else:
            try:
                job_traceback = _job_traceback(ex.__traceback__)
                if job_traceback is not None:
                    _report_job_traceback(ex, *job_traceback)
                elif isinstance(ex, CompactHydraException):
                    sys.stderr.write(str(ex) + os.linesep)
                    if isinstance(ex.__cause__, OmegaConfBaseException):
                        sys.stderr.write(str(ex.__cause__) + os.linesep)
                else:
                    traceback.print_exc()
            except Exception as ex2:
                sys.stderr.write(
                    "An error occurred during Hydra's exception formatting:"
                    + os.linesep
                    + repr(ex2)
                    + os.linesep
                )
                raise ex
        sys.exit(1)


def _get_rerun_overrides(job_dir: str) -> tuple[str | None, list[str]]:
    from hydra.core.override_parser.types import Quote, QuotedString

    output_dir = Path(job_dir).resolve()
    metadata_dir = output_dir / ".hydra"
    saved_hydra = OmegaConf.load(metadata_dir / "hydra.yaml").hydra
    overrides = cast(
        list[str], OmegaConf.to_container(saved_hydra.overrides.hydra, resolve=False)
    ) + cast(
        list[str],
        OmegaConf.to_container(
            OmegaConf.load(metadata_dir / "overrides.yaml"), resolve=False
        ),
    )
    saved_job = cast(
        dict[str, Any], OmegaConf.to_container(saved_hydra.job, resolve=False)
    )
    for key in ("id", "num"):
        if not OmegaConf.is_missing(saved_hydra.job, key):
            value = saved_job[key]
            if isinstance(value, str):
                value = QuotedString(value, Quote.double).with_quotes()
            overrides.append(f"hydra.job.{key}={value}")
    # A saved sweep job is rerun as one job, in its original directory by default.
    overrides.extend(
        [
            "hydra.mode=RUN",
            f"hydra.run.dir={QuotedString(str(output_dir), Quote.double).with_quotes()}",
        ]
    )
    return saved_hydra.job.config_name, overrides


def _plugin_selectors(value: str) -> list[str]:
    """Parse one --authorize-plugin value: comma-separated, trimmed, nonempty."""
    selectors = [item.strip() for item in value.split(",")]
    if not all(selectors):
        raise argparse.ArgumentTypeError(
            f"empty plugin selector in '{value}'; separate selectors with commas"
        )
    return selectors


@contextmanager
def _invocation_policy(args: argparse.Namespace) -> Iterator[None]:
    """Apply what the command line decides for this invocation, before discovery."""
    from hydra._internal.authorization import AuthorizationPolicy, _effective_policy

    def refuse_flags() -> None:
        if (
            args.authorize_plugin is not None
            and _effective_policy().authorize_from_overrides is False
        ):
            raise CompactHydraException(
                "--authorize-plugin is not allowed: the application set "
                "authorize_from_overrides=False. Authorize plugins in Python with "
                "AuthorizationPolicy(allowed_plugins=[...])"
            )

    run_and_report(refuse_flags)
    selectors = _authorized_plugins(args)
    grants = AuthorizationPolicy(allowed_plugins=selectors) if selectors else None
    quiet = warnings.catch_warnings() if args.shell_completion else nullcontext()
    with quiet, grants or nullcontext():
        if args.shell_completion:
            # Everything that a completion prints reaches the user's prompt.
            warnings.simplefilter("ignore")
        yield


def _authorized_plugins(args: argparse.Namespace) -> tuple[str, ...]:
    values = args.authorize_plugin or []
    return tuple(dict.fromkeys(selector for value in values for selector in value))


def _command_line_sources(search_path: ConfigSearchPath) -> tuple[str, ...]:
    """The sources that --config-path and --config-dir authorized."""
    from hydra._internal.authorization import _declaration

    declared = [_declaration(element) for element in search_path.get_path()]
    return tuple(
        d.uri for d in declared if d and d.authorized and d.origin.from_override
    )


def _run_hydra(
    args: argparse.Namespace,
    args_parser: argparse.ArgumentParser,
    task_function: TaskFunction,
    config_path: str | None,
    config_name: str | None,
    caller_stack_depth: int = 2,
    config_search_path: Sequence[str] | None = None,
) -> None:
    from hydra._internal.authorization import (
        _FROM_CONFIG_DIR,
        _declare_command_line_source,
        _delta,
        _mark_typed,
        _open_initialization_session,
    )
    from hydra.core.global_hydra import GlobalHydra
    from hydra.core.override_parser.overrides_parser import OverridesParser

    from .hydra import Hydra

    saved_overrides: list[str] = []
    if args.experimental_rerun is not None:
        if args.multirun:
            raise ValueError("--experimental-rerun does not support --multirun")
        if args.config_name is not None:
            raise ValueError("--experimental-rerun does not support --config-name")
        config_name, saved_overrides = run_and_report(
            lambda: _get_rerun_overrides(args.experimental_rerun)
        )
        args.overrides = saved_overrides + args.overrides

    if args.config_name is not None:
        config_name = args.config_name

    if args.config_path is not None:
        config_path = args.config_path

    (
        calling_file,
        calling_module,
    ) = detect_calling_file_or_module_from_task_function(task_function)
    if calling_file is None and calling_module is None:
        (
            calling_file,
            calling_module,
        ) = detect_calling_file_or_module_from_stack_frame(caller_stack_depth + 1)
    task_name = detect_task_name(calling_file, calling_module)

    validate_config_path(config_path)

    def create_search_path() -> ConfigSearchPath:
        primary = compute_search_path_dir(calling_file, calling_module, config_path)
        extra = resolve_config_search_path(
            config_search_path, calling_file, calling_module
        )
        if args.config_path is not None:
            return create_config_search_path_from_sources(extra, primary)
        return create_config_search_path_from_sources(
            ([] if primary is None else [primary]) + extra
        )

    def add_conf_dir() -> None:
        if args.config_dir is not None:
            path = f"file://{os.path.abspath(args.config_dir)}"
            search_path.prepend(
                provider="command-line",
                path=path,
                anchor=SearchPathQuery(provider="schema"),
            )
            for element in search_path.get_path():
                if element.provider == "command-line" and element.path == path:
                    _declare_command_line_source(element, _FROM_CONFIG_DIR)

    def create_hydra() -> Hydra:
        # Checks that every source is authorized, before anything looks for one.
        created = Hydra.create_main_hydra2(
            task_name=task_name, config_search_path=search_path
        )
        if args.config_dir is not None:
            abs_config_dir = os.path.abspath(args.config_dir)
            if not os.path.isdir(abs_config_dir):
                raise SearchPathException(
                    f"Additional config directory '{abs_config_dir}' not found"
                )
        return created

    # The invocation is a session; closing it restores what it replaced.
    with run_and_report(
        lambda: _open_initialization_session(closes_on_clear=False)
    ) as session:
        search_path = run_and_report(create_search_path)
        run_and_report(add_conf_dir)
        hydra = run_and_report(create_hydra)
        session.command_line = _delta(
            allowed_search_path_entries=_command_line_sources(search_path),
            allowed_plugins=_authorized_plugins(args),
        )

    try:
        from .config_loader_impl import ConfigLoaderImpl

        def parse_overrides() -> list["Override"]:
            # Saved rerun inputs are canonical and come first. They are not typed.
            saved = len(saved_overrides)
            parsed = (
                hydra.config_loader.parse_overrides(
                    config_name, args.overrides, alias_start=saved
                )
                if isinstance(hydra.config_loader, ConfigLoaderImpl)
                else OverridesParser.create().parse_overrides(args.overrides)
            )
            _mark_typed(parsed[saved:])
            return parsed

        parsed_overrides = None
        without_config = ("aliases", "authorization", "plugins")
        if not args.shell_completion and args.info not in without_config:
            parsed_overrides = run_and_report(parse_overrides)
        if args.help:
            run_and_report(
                lambda: hydra.app_help(
                    config_name=config_name,
                    args_parser=args_parser,
                    args=args,
                    parsed_overrides=parsed_overrides,
                )
            )
            sys.exit(0)
        has_show_cfg = args.cfg is not None
        if args.resolve and (not has_show_cfg and not args.help):
            raise ValueError(
                "The --resolve flag can only be used in conjunction with --cfg or --help"
            )
        if args.hydra_help:
            run_and_report(
                lambda: hydra.hydra_help(
                    config_name=config_name,
                    args_parser=args_parser,
                    args=args,
                    parsed_overrides=parsed_overrides,
                )
            )
            sys.exit(0)

        num_commands = (
            args.run
            + has_show_cfg
            + args.multirun
            + args.shell_completion
            + (args.info is not None)
        )
        if num_commands > 1:
            raise ValueError(
                "Only one of --run, --multirun, --cfg, --info and --shell_completion can be specified"
            )
        if num_commands == 0:
            args.run = True

        overrides = args.overrides

        if args.run or args.multirun:
            if args.experimental_rerun is not None:
                run_mode = RunMode.RUN
            else:
                run_mode = run_and_report(
                    lambda: hydra.get_mode(
                        config_name=config_name,
                        overrides=overrides,
                        parsed_overrides=parsed_overrides,
                    )
                )
            _run_app(
                run=args.run,
                multirun=args.multirun,
                mode=run_mode,
                hydra=hydra,
                config_name=config_name,
                task_function=task_function,
                overrides=overrides,
                parsed_overrides=parsed_overrides,
            )
        elif args.cfg:
            run_and_report(
                lambda: hydra.show_cfg(
                    config_name=config_name,
                    overrides=args.overrides,
                    cfg_type=args.cfg,
                    package=args.package,
                    resolve=args.resolve,
                    parsed_overrides=parsed_overrides,
                )
            )
        elif args.shell_completion:
            run_and_report(
                lambda: hydra.shell_completion(
                    config_name=config_name, overrides=args.overrides
                )
            )
        elif args.info:
            run_and_report(
                lambda: hydra.show_info(
                    args.info,
                    config_name=config_name,
                    overrides=args.overrides,
                    parsed_overrides=parsed_overrides,
                    alias_start=len(saved_overrides),
                )
            )
        else:
            sys.stderr.write("Command not specified\n")
            sys.exit(1)
    finally:
        GlobalHydra.instance().clear()
        session.close()


def _run_app(
    run: bool,
    multirun: bool,
    mode: RunMode | None,
    hydra: Any,
    config_name: str | None,
    task_function: TaskFunction,
    overrides: list[str],
    parsed_overrides: list["Override"] | None = None,
) -> None:
    if mode is None:
        if run:
            mode = RunMode.RUN
        else:
            mode = RunMode.MULTIRUN
            overrides.extend(["hydra.mode=MULTIRUN"])
    else:
        if multirun and mode == RunMode.RUN:
            warnings.warn(
                message="\n"
                "\tRunning Hydra app with --multirun, overriding with `hydra.mode=MULTIRUN`.",
                category=UserWarning,
            )
            mode = RunMode.MULTIRUN
            overrides.extend(["hydra.mode=MULTIRUN"])

    if parsed_overrides is not None and len(overrides) > len(parsed_overrides):
        from hydra.core.override_parser.overrides_parser import OverridesParser

        parsed_overrides.extend(
            OverridesParser.create().parse_overrides(overrides[len(parsed_overrides) :])
        )

    if mode == RunMode.RUN:
        run_and_report(
            lambda: hydra.run(
                config_name=config_name,
                task_function=task_function,
                overrides=overrides,
                parsed_overrides=parsed_overrides,
            )
        )
    else:
        run_and_report(
            lambda: hydra.multirun(
                config_name=config_name,
                task_function=task_function,
                overrides=overrides,
                parsed_overrides=parsed_overrides,
            )
        )


def _get_exec_command() -> str:
    if sys.argv[0].endswith(".py"):
        return f"python {sys.argv[0]}"
    else:
        # Running as an installed app (setuptools entry point)
        executable = os.path.basename(sys.argv[0])
        return executable


def _get_completion_help() -> str:
    from hydra.core.plugins import Plugins
    from hydra.plugins.completion_plugin import CompletionPlugin

    completion_plugins = Plugins.instance().discover(CompletionPlugin)
    completion_info: list[str] = []
    for plugin_cls in completion_plugins:
        assert issubclass(plugin_cls, CompletionPlugin)
        for cmd in ["install", "uninstall"]:
            head = f"{plugin_cls.provides().capitalize()} - {cmd.capitalize()}:"
            completion_info.append(head)
            completion_info.append(plugin_cls.help(cmd).format(_get_exec_command()))
        completion_info.append("")

    completion_help = "\n".join(f"    {x}" if x else x for x in completion_info)
    return completion_help


def get_args_parser() -> argparse.ArgumentParser:
    from .. import __version__

    parser = argparse.ArgumentParser(add_help=False, description="Hydra")
    parser.add_argument("--help", "-h", action="store_true", help="Application's help")
    parser.add_argument("--hydra-help", action="store_true", help="Hydra's help")
    parser.add_argument(
        "--version",
        action="version",
        help="Show Hydra's version and exit",
        version=f"Hydra {__version__}",
    )
    parser.add_argument(
        "overrides",
        nargs="*",
        help="Any key=value arguments to override config values (use dots for.nested=overrides)",
    )

    parser.add_argument(
        "--cfg",
        "-c",
        choices=["job", "hydra", "all"],
        help="Show config instead of running [job|hydra|all]",
    )
    parser.add_argument(
        "--resolve",
        action="store_true",
        help="Used in conjunction with --cfg, resolve config interpolations before printing.",
    )

    parser.add_argument("--package", "-p", help="Config package to show")

    parser.add_argument("--run", "-r", action="store_true", help="Run a job")

    parser.add_argument(
        "--multirun",
        "-m",
        action="store_true",
        help="Run multiple jobs with the configured launcher and sweeper",
    )

    # defer building the completion help string until we actually need to render it
    class LazyCompletionHelp:
        def __repr__(self) -> str:
            return f"Install or Uninstall shell completion:\n{_get_completion_help()}"

    if sys.version_info >= (3, 14):
        # Python 3.14+ adds help message validation via ArgumentParser._check_help,
        # which calls formatter._expand_help(action) to validate that action.help
        # is a string that can be used in string formatting (e.g., "text %(prog)s").
        # This breaks our LazyCompletionHelp because `_expand_help` expects an actual
        # string.
        # It is safe to disable this validation temporarily because LazyCompletionHelp.
        # __repr__() returns a plain string (no % formatting)
        original_check_help = argparse.ArgumentParser._check_help  # type: ignore
        argparse.ArgumentParser._check_help = (  # type: ignore
            lambda self, action: None
        )
        try:
            parser.add_argument(
                "--shell-completion",
                "-sc",
                action="store_true",
                help=LazyCompletionHelp(),  # type: ignore
            )
        finally:
            # Immediately restore normal validation
            argparse.ArgumentParser._check_help = original_check_help  # type: ignore
    else:
        parser.add_argument(
            "--shell-completion",
            "-sc",
            action="store_true",
            help=LazyCompletionHelp(),  # type: ignore
        )

    parser.add_argument(
        "--config-path",
        "-cp",
        help="""Overrides the config_path specified in hydra.main().
                    The config_path is absolute or relative to the Python file declaring @hydra.main()""",
    )

    parser.add_argument(
        "--config-name",
        "-cn",
        help="Overrides the config_name specified in hydra.main()",
    )

    parser.add_argument(
        "--config-dir",
        "-cd",
        help="Adds an additional config dir to the config search path",
    )

    parser.add_argument(
        "--authorize-plugin",
        action="append",
        type=_plugin_selectors,
        metavar="SELECTOR[,SELECTOR...]",
        help="Authorize Hydra plugins by entry-point name or module:Class (repeatable)",
    )

    parser.add_argument(
        "--experimental-rerun",
        help="Rerun a job from its output directory",
    )

    info_choices = [
        "all",
        "aliases",
        "authorization",
        "config",
        "defaults",
        "defaults-tree",
        "plugins",
        "searchpath",
    ]
    parser.add_argument(
        "--info",
        "-i",
        const="all",
        nargs="?",
        action="store",
        choices=info_choices,
        help=f"Print Hydra information [{'|'.join(info_choices)}]",
    )
    return parser


def get_args(args: Sequence[str] | None = None) -> Any:
    return get_args_parser().parse_intermixed_args(args=args)


def get_column_widths(matrix: list[list[str]]) -> list[int]:
    num_cols = 0
    for row in matrix:
        num_cols = max(num_cols, len(row))
    widths: list[int] = [0] * num_cols
    for row in matrix:
        for idx, col in enumerate(row):
            widths[idx] = max(widths[idx], len(col))

    return widths


def _locate(path: str) -> Any:
    return _locate_impl(path)


def _get_cls_name(config: Any, pop: bool = True) -> str:
    if "_target_" not in config:
        raise InstantiationException("Input config does not have a `_target_` field")

    if pop:
        classname = config.pop("_target_")
    else:
        classname = config["_target_"]
    if not isinstance(classname, str):
        raise InstantiationException("_target_ field type must be a string")
    return classname
