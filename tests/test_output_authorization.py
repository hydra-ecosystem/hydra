# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""Hydra writes only in folders that the application or the user permits."""

import logging
import os
import pickle
import sys
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from omegaconf import DictConfig, OmegaConf
from pytest import MonkeyPatch, fixture, mark, param, raises, skip

import hydra
from hydra import initialize
from hydra._internal import authorization
from hydra._internal.authorization import (
    _describe_policy,
    _effective_policy,
    authorization_worker_context,
)
from hydra._internal.logging_config import configure_logging
from hydra.authorization import (
    LEGACY,
    AuthorizationPolicy,
    authorize_output_path,
    replace,
)
from hydra.authorization import UNSAFE_DISABLE_AUTHORIZATION_CHECKS as UNSAFE
from hydra.core.plugins import Plugins
from hydra.errors import ConfigCompositionException, HydraException
from hydra.test_utils.test_utils import run_python_script

QUIET = ["hydra/hydra_logging=disabled"]
FIELD = "allowed_output_dirs"
REFUSED = "output locations that need permission"
Run = Callable[..., list[str]]


@fixture(autouse=True)
def work(monkeypatch: MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """A working directory, next to a folder that nothing permits."""
    Plugins.instance()  # registers built-in configs before a test saves the state
    authorization._start_invocation()
    (tmp_path / "work").mkdir()
    (tmp_path / "other").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    yield tmp_path / "work"
    for reference in logging._handlerList:  # type: ignore[attr-defined]
        if isinstance(handler := reference(), logging.FileHandler):
            handler.close()


@fixture
def run(monkeypatch: MonkeyPatch, hydra_restore_singletons: Any) -> Iterator[Run]:
    """Run an application in this process, and return the output folder of each job."""
    root = logging.getLogger()
    before = (root.handlers[:], root.level)

    def run(policy: Any, *args: str, config: Any = None) -> list[str]:
        seen: list[str] = []

        def task(cfg: DictConfig) -> None:
            seen.append(
                os.path.realpath(
                    hydra.core.hydra_config.HydraConfig.get().runtime.output_dir
                )
            )

        Path("conf").mkdir(exist_ok=True)
        OmegaConf.save({"x": 0, **(config or {})}, "conf/config.yaml")
        app = hydra.main(
            config_path=os.path.abspath("conf"),
            config_name="config",
            authorization=policy,
        )(task)
        monkeypatch.setattr(sys, "argv", ["app.py", *args, *QUIET])
        monkeypatch.setenv("HYDRA_FULL_ERROR", "1")
        app()
        return seen

    yield run
    for handler in root.handlers[:]:
        if handler not in before[0]:
            root.removeHandler(handler)
            handler.close()
    root.handlers[:], root.level = before


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        skip("symlinks are unavailable")


def _created(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*"))


def test_default_folders(run: Run, work: Path) -> None:
    strict = AuthorizationPolicy.strict()
    for folder in run(strict) + run(strict, "-m", "x=1,2"):
        assert Path(folder).parts[: len(work.resolve().parts)] == work.resolve().parts
        assert (Path(folder) / ".hydra" / "config.yaml").exists()
    assert {p.name for p in work.iterdir()} == {"conf", "outputs", "multirun"}


@mark.parametrize(
    "config",
    [
        param({"run": {"dir": "elsewhere"}}, id="run"),
        param({"run": {"dir": "outputs/../elsewhere"}}, id="dots"),
        param({"run": {"dir": "../other"}}, id="parent"),
        param({"run": {"dir": "outputs2"}}, id="prefix"),
        param({"output_subdir": "../../../../../other/x"}, id="subdir"),
        param({"mode": "MULTIRUN", "sweep": {"dir": "../other"}}, id="sweep"),
        param(
            {"mode": "MULTIRUN", "sweep": {"subdir": "../../../../../other"}},
            id="sweep_subdir",
        ),
        param(
            {"job_logging": {"handlers": {"file": {"filename": "../other/x.log"}}}},
            id="log",
        ),
        param({"job": {"name": "../../../../other/x"}}, id="job_name"),
    ],
)
def test_config_cannot_choose_another_folder(
    config: dict[str, Any], run: Run, work: Path
) -> None:
    with raises((HydraException, ValueError), match=REFUSED) as error:
        run(AuthorizationPolicy.strict(), config={"hydra": config})
    assert "/authorization/#output-folders" in str(error.value)
    assert _created(work.parent / "other") == []
    assert not (work / "elsewhere").exists()


@mark.parametrize(
    "value,refused,warned",
    [
        param(["../other"], False, False, id="relative"),
        param(["file://OTHER"], False, False, id="uri"),
        param(["OTHER"], False, False, id="absolute"),
        param(["OTHER/b"], True, False, id="next_to_it"),
        param(replace(["../other"]), False, False, id="replace"),
        param([], True, False, id="list"),
        param(UNSAFE, False, False, id="unsafe"),
        param(LEGACY, False, True, id="legacy"),
    ],
)
def test_stages(value: Any, refused: bool, warned: bool, run: Run, work: Path) -> None:
    if isinstance(value, list):
        value = [v.replace("OTHER", (work.parent / "other").as_posix()) for v in value]
    policy = AuthorizationPolicy(allowed_output_dirs=value)
    config = {"hydra": {"run": {"dir": "../other/a"}}}
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        if refused:
            with raises(HydraException, match=REFUSED):
                run(policy, config=config)
        else:
            assert run(policy, config=config) == [
                str((work.parent / "other/a").resolve())
            ]
    texts = [str(w.message) for w in caught if REFUSED in str(w.message)]
    # One warning for the folder, and none for the files in it.
    assert len(texts) == warned


def test_replace_removes_the_defaults(run: Run) -> None:
    with raises(HydraException, match=REFUSED):
        run(AuthorizationPolicy(allowed_output_dirs=replace([])))


def test_policy_keeps_the_directory_where_it_was_created(
    work: Path, monkeypatch: MonkeyPatch
) -> None:
    policy = AuthorizationPolicy(allowed_output_dirs=["mine"])
    with initialize(config_path=None, authorization=policy):
        monkeypatch.chdir(work.parent)
        for name in ("mine", "outputs", "multirun"):
            assert authorize_output_path(work / name / "x") == os.path.realpath(
                work / name / "x"
            )
            with raises(HydraException, match=REFUSED):
                authorize_output_path(f"{name}/x")


@mark.parametrize("name", ["outputs", "mine"])
def test_relative_folder_behind_a_link_does_not_count(name: str, work: Path) -> None:
    _link(work / name, work.parent / "other")
    (work / "real").mkdir()
    _link(work / "inside", work / "real")
    with AuthorizationPolicy(allowed_output_dirs=["mine", "inside"]):
        with raises(HydraException, match="leaves the working directory"):
            authorize_output_path(f"{name}/x")
        # A link that stays in the working directory counts.
        assert authorize_output_path("inside/x") == str((work / "real/x").resolve())
        # An absolute entry names the folder itself.
        absolute = AuthorizationPolicy(allowed_output_dirs=[str(work / name)])
        with absolute:
            assert authorize_output_path(f"{name}/x") == str(
                (work.parent / "other/x").resolve()
            )


def test_one_warning_for_a_folder(work: Path) -> None:
    _link(work / "outputs", work.parent / "other")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for name in ("outputs", "outputs/a", "outputs/a/x.log", "outputs/b"):
            authorize_output_path(name)
        assert len(caught) == 1
        authorize_output_path("elsewhere")
    assert len(caught) == 2


def test_link_in_an_allowed_folder(work: Path) -> None:
    (work / "outputs").mkdir()
    _link(work / "outputs" / "out", work.parent / "other")
    with AuthorizationPolicy.strict():
        with raises(HydraException, match=REFUSED):
            authorize_output_path("outputs/out/x")


def test_existing_link_of_a_file_is_not_followed(run: Run, work: Path) -> None:
    (work / "outputs" / ".hydra").mkdir(parents=True)
    _link(work / "outputs" / ".hydra" / "config.yaml", work.parent / "other" / "x")
    with raises(HydraException, match=REFUSED):
        run(AuthorizationPolicy.strict(), config={"hydra": {"run": {"dir": "outputs"}}})
    assert _created(work.parent / "other") == []


@mark.parametrize("key", ["hydra.run.dir", "hydra.sweep.dir"])
def test_typed_folder(key: str, run: Run, work: Path) -> None:
    other = (work.parent / "other").as_posix()
    mode = ["-m"] if "sweep" in key else []
    strict = AuthorizationPolicy.strict()
    for folder in (f"{other}/typed", "../other/typed", "mine"):
        assert run(strict, *mode, f"{key}='{folder}'")
    # Only text without an interpolation is a permission.
    with raises(HydraException, match=REFUSED):
        run(strict, *mode, key + "='" + other + "/${x}'")
    # The folder is permitted, and nothing next to it.
    config = {"hydra": {"output_subdir": "../next"}}
    if not mode:
        with raises(HydraException, match=REFUSED):
            run(strict, f"{key}='{other}/typed'", config=config)
    for lists in ({FIELD: []}, {}):
        settings: dict[str, Any] = {"authorize_from_overrides": False, **lists}
        policy = AuthorizationPolicy(**settings)
        with raises(HydraException, match=REFUSED):
            run(policy, *mode, f"{key}='{other}/typed'")


def test_warning_for_a_folder_does_not_permit_a_typed_folder_in_it(
    work: Path, hydra_restore_singletons: Any
) -> None:
    session = authorization._InitializationSession
    with AuthorizationPolicy(authorize_from_overrides=False):
        with session(typed_output_dirs=["../other/typed"]) as opened:
            authorize_output_path("../other")  # only a warning
            authorize_output_path("../other/x")
            with raises(HydraException, match=REFUSED):
                authorize_output_path("../other/typed/x")
        opened.close()


def test_typed_folder_that_is_a_link(run: Run, work: Path) -> None:
    _link(work / "typed", work.parent / "other")
    strict = AuthorizationPolicy.strict()
    with raises(HydraException, match="leaves the working directory"):
        run(strict, "hydra.run.dir=typed")
    assert run(strict, "hydra.run.dir=typed", "--authorize-output-dir", "typed")


def test_output_option(run: Run, work: Path) -> None:
    config = {"hydra": {"run": {"dir": "../other/a"}, "output_subdir": "../../b/c"}}
    options = ["--authorize-output-dir=../other", "--authorize-output-dir=../b"]
    strict = AuthorizationPolicy.strict()
    assert run(strict, *options, config=config)
    with raises(HydraException, match=REFUSED):
        run(strict, options[0], config=config)
    with raises(ConfigCompositionException, match="--authorize-output-dir"):
        run(AuthorizationPolicy(authorize_from_overrides=False), options[0])


@mark.parametrize("entry", ["s3://x", "file://x", "file://", "caller:///x", "a\0b"])
def test_invalid_entry(entry: str) -> None:
    with raises((TypeError, HydraException), match=f"Invalid {FIELD} entry"):
        AuthorizationPolicy(allowed_output_dirs=[entry])


def test_caller_entry() -> None:
    with AuthorizationPolicy(allowed_output_dirs=["caller://made"]):
        here = Path(__file__).parent.resolve() / "made" / "x"
        assert authorize_output_path(here) == str(here)


def test_description_and_worker(work: Path) -> None:
    policy = AuthorizationPolicy(allowed_output_dirs=["mine"])
    with initialize(config_path=None, authorization=policy):
        text = _describe_policy(_effective_policy())
        bootstrap = pickle.loads(pickle.dumps(Plugins._worker_bootstrap()))  # nosec B301
    here = Path(os.getcwd())
    lines = [f"  {here / 'outputs'} (default)", f"  {here / 'mine'} (Python)"]
    assert all(line in text.splitlines() for line in lines)
    os.chdir(work.parent)
    with authorization_worker_context(bootstrap):
        assert authorize_output_path(here / "mine/x")
        assert authorize_output_path(here / "outputs/x")
        with raises(HydraException, match=REFUSED):
            authorize_output_path("mine/x")


@mark.skipif(os.name != "nt", reason="Windows paths")
@mark.parametrize("path", ["Z:/x", "//server/share/x", "C:x", "\\\\?\\C:\\x", "\\x"])
def test_windows_paths(path: str) -> None:
    with AuthorizationPolicy.strict():
        with raises(HydraException, match=REFUSED):
            authorize_output_path(path)


class AppHandler(logging.FileHandler):
    """A handler of the application."""


class OwnPath(logging.FileHandler):
    opened: list[Any] = []

    def __init__(self, folder: str) -> None:
        super().__init__(os.path.join(folder, "own.data"))
        OwnPath.opened.append(self)


def make_handler(filename: str) -> logging.Handler:
    return AppHandler(filename)


class NotAFormatter:
    def format(self, record: Any) -> str:
        return ""


def _configure(handler: dict[str, Any], *allowed: str) -> None:
    config = {
        "version": 1,
        "disable_existing_loggers": False,
        "handlers": {"file": handler},
        "root": {"handlers": ["file"]},
    }
    root = logging.getLogger()
    before = root.handlers[:]
    try:
        configure_logging(config, execution_whitelist=allowed)
    finally:
        # Close the file now, and not when Python finds the unused handler.
        for created in root.handlers:
            if created not in before:
                created.close()
        root.handlers[:] = before


BUILTIN = "logging.FileHandler"
APP = [f"{__name__}.{name}" for name in ("AppHandler", "make_handler")]


@mark.parametrize("key", ["class", "()"])
@mark.parametrize("target", [BUILTIN, *APP])
def test_log_file_outside_is_refused_before_it_is_opened(
    key: str, target: str, work: Path
) -> None:
    if (key, target) == ("class", APP[1]):
        return  # A factory needs the () form.
    with AuthorizationPolicy.strict():
        with raises(ValueError, match=REFUSED):
            _configure({key: target, "filename": "../other/x.log"}, *APP)
    assert _created(work.parent / "other") == []


@mark.parametrize("key", ["class", "()"])
def test_ending_of_a_log_file(key: str, work: Path) -> None:
    (work / "outputs").mkdir()
    with AuthorizationPolicy.strict():
        for name in ("x.py", "x", "x.log.sh", ".log/x"):
            with raises(ValueError, match="does not end in .log or .txt"):
                _configure({key: BUILTIN, "filename": f"outputs/{name}"})
        assert _created(work / "outputs") == []
        for name in ("x.log", "x.TXT"):
            _configure({key: BUILTIN, "filename": f"outputs/{name}"})
        # A handler that the application permits can use another ending.
        _configure({key: APP[0], "filename": "outputs/x.data"}, *APP)
    assert _created(work / "outputs") == ["x.TXT", "x.data", "x.log"]


@mark.parametrize(
    "name,match", [("../other/x.log", REFUSED), ("outputs/x.py", "does not end in")]
)
def test_file_name_that_a_property_sets(name: str, match: str, work: Path) -> None:
    (work / "outputs").mkdir()
    handler = {
        "class": BUILTIN,
        "filename": "outputs/x.log",
        "delay": True,
        ".": {"baseFilename": os.path.abspath(name)},
    }
    with AuthorizationPolicy.strict():
        with raises(ValueError, match=match):
            _configure(handler)
    assert _created(work / "outputs") == []


@mark.parametrize("suffix", ["/../../other/x.sh", "\\..\\x", "%Y/x"])
def test_rotated_log_file_stays_in_its_folder(suffix: str, work: Path) -> None:
    (work / "outputs").mkdir()
    target = "logging.handlers.TimedRotatingFileHandler"
    handler = {"class": target, "filename": "outputs/x.log", "when": "S"}
    with AuthorizationPolicy.strict():
        _configure({**handler, ".": {"suffix": "%Y-%m-%d"}}, target)
        with raises(ValueError, match="suffix of a log file with a path"):
            _configure({**handler, ".": {"suffix": suffix}}, target)
    with AuthorizationPolicy(allowed_output_dirs=UNSAFE):
        _configure({**handler, ".": {"suffix": suffix}}, target)


def test_handler_with_its_own_path_is_closed(work: Path) -> None:
    OwnPath.opened.clear()
    own = f"{__name__}.OwnPath"
    with AuthorizationPolicy.strict():
        with raises(ValueError, match=REFUSED):
            _configure({"class": own, "folder": "../other"}, own)
    (handler,) = OwnPath.opened
    assert handler.stream is None


@mark.parametrize("target", [BUILTIN, APP[0]])
def test_formatter_of_another_type(target: str, work: Path) -> None:
    (work / "outputs").mkdir()
    handler = {
        "class": target,
        "filename": "outputs/x.log",
        ".": {"formatter": f"ext://{__name__}.NotAFormatter"},
    }
    names = (*APP, f"{__name__}.NotAFormatter")
    with AuthorizationPolicy.strict():
        with raises(ValueError, match="instead of logging.Formatter"):
            _configure(handler, *names)
        del handler["."]
        _configure(handler, *names)  # no formatter
        formatters = {"bad": {"()": names[-1]}}
        config: dict[str, Any] = {"version": 1, "formatters": formatters, "root": {}}
        with raises(ValueError, match="instead of logging.Formatter"):
            configure_logging(config, execution_whitelist=names)
    # Hydra 1.4 ignores the formatter when nothing is checked.
    config["handlers"] = {"out": {"class": "logging.StreamHandler", "formatter": "bad"}}
    config["root"] = {"handlers": ["out"]}
    root = logging.getLogger()
    before = root.handlers[:]
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            configure_logging(config)
        assert root.handlers[-1].formatter is None
        assert any(
            "ignoring the configured formatter" in str(w.message) for w in caught
        )
    finally:
        root.handlers[:] = before


EXAMPLES = Path(__file__).parent.parent / "examples" / "tutorials" / "basic"
_STRICT_APP = """
import runpy
import sys

from hydra.authorization import AuthorizationPolicy

sys.argv = sys.argv[1:]
with AuthorizationPolicy.strict():
    runpy.run_path(sys.argv[0], run_name="__main__")
"""


@mark.skipif(not EXAMPLES.is_dir(), reason="needs the examples of the repository")
@mark.parametrize("multirun", [False, True])
@mark.parametrize(
    "app",
    [
        "running_your_hydra_app/3_working_directory",
        "running_your_hydra_app/4_logging",
        "running_your_hydra_app/5_basic_sweep",
        "your_first_hydra_app/1_simple_cli",
        "your_first_hydra_app/2_config_file",
        "your_first_hydra_app/3_using_config",
        "your_first_hydra_app/4_config_groups",
        "your_first_hydra_app/5_defaults",
        "your_first_hydra_app/6_composition",
    ],
)
def test_tutorials_need_no_permission(app: str, multirun: bool, work: Path) -> None:
    (work / "strict.py").write_text(_STRICT_APP, encoding="utf-8")
    script = str(EXAMPLES / app / "my_app.py")
    args = ["-m", "+added=1,2"] if multirun else []
    if app.endswith("5_basic_sweep"):
        args.append("db=mysql")  # a mandatory value
    run_python_script([str(work / "strict.py"), script, *args])
    folder = "multirun" if multirun else "outputs"
    assert len(list(work.glob(f"{folder}/**/.hydra/config.yaml"))) >= 1 + multirun
