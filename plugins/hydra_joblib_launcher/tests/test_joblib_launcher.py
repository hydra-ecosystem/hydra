# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import copy
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

from hydra.core.plugins import Plugins
from hydra.core.utils import JobReturn
from hydra.plugins.launcher import Launcher
from hydra.test_utils.launcher_common_tests import (
    IntegrationTestSuite,
    LauncherTestSuite,
)
from hydra.test_utils.test_utils import (
    TSweepRunner,
    chdir_plugin_root,
    run_python_script,
)
from joblib.externals.loky import get_reusable_executor  # type: ignore
from omegaconf import OmegaConf
from pytest import fixture, mark, raises

from hydra_plugins.hydra_joblib_launcher import _core
from hydra_plugins.hydra_joblib_launcher.joblib_launcher import JoblibLauncher

chdir_plugin_root()


class CallableTask:
    def __call__(self, cfg: Any) -> None:
        pass


def test_discovery() -> None:
    # Tests that this plugin can be discovered via the plugins subsystem when looking for Launchers
    assert JoblibLauncher.__name__ in [
        x.__name__ for x in Plugins.instance().discover(Launcher)
    ]


@mark.parametrize("launcher_name, overrides", [("joblib", [])])
class TestJoblibLauncher(LauncherTestSuite):
    """
    Run the Launcher test suite on this launcher.
    """

    @fixture(autouse=True)
    def fresh_workers(self, request: Any) -> None:
        # Reused loky workers predate the scan sentinel on sys.path.
        if request.node.originalname == "test_worker_authorization_policy":
            get_reusable_executor().shutdown(wait=True, kill_workers=True)


@mark.parametrize(
    "task_launcher_cfg, extra_flags",
    [
        # joblib with process-based backend (default)
        (
            {},
            [
                "-m",
                "hydra/job_logging=hydra_debug",
                "hydra/job_logging=disabled",
                "hydra/launcher=joblib",
            ],
        )
    ],
)
class TestJoblibLauncherIntegration(IntegrationTestSuite):
    """
    Run this launcher through the integration test suite.
    """

    pass


def test_example_app(hydra_sweep_runner: TSweepRunner, tmpdir: Any) -> None:
    with hydra_sweep_runner(
        calling_file="example/my_app.py",
        calling_module=None,
        task_function=None,
        config_path=".",
        config_name="config",
        overrides=["task=1,2,3,4", f"hydra.sweep.dir={tmpdir}"],
    ) as sweep:
        overrides = {("task=1",), ("task=2",), ("task=3",), ("task=4",)}

        assert sweep.returns is not None and len(sweep.returns[0]) == 4
        for ret in sweep.returns[0]:
            assert tuple(ret.overrides) in overrides


def test_example_app_loads_its_config(tmp_path: Path) -> None:
    stdout, _stderr = run_python_script(
        [
            "example/my_app.py",
            "--multirun",
            "task=1,2",
            f'hydra.sweep.dir="{tmp_path}"',
            "hydra.launcher.n_jobs=1",
        ],
    )

    assert "Joblib.Parallel" in stdout
    assert (tmp_path / "0" / "my_app.log").exists()
    assert (tmp_path / "1" / "my_app.log").exists()


@mark.parametrize("n_jobs", [1, 2])
def test_multiprocessing_backend_isolates_jobs_and_preserves_state(
    tmp_path: Path, n_jobs: int
) -> None:
    run_python_script(
        [
            "tests/apps/multiprocessing_app.py",
            "--multirun",
            "hydra/launcher=joblib",
            "hydra.launcher.backend=multiprocessing",
            f"hydra.launcher.n_jobs={n_jobs}",
            "+job=0,1,2,3",
            "+runtime_value=${runtime_test:ok}",
            f'hydra.sweep.dir="{tmp_path}"',
        ],
    )

    results = [
        (tmp_path / str(job_num) / "result.txt").read_text(encoding="utf-8")
        for job_num in range(4)
    ]
    pids = {result.split()[0] for result in results}

    assert len(pids) == 4
    assert {result.split()[1] for result in results} == {"resolved-ok"}


def test_multiprocessing_backend_runs_callable_task(tmp_path: Path) -> None:
    run_python_script(
        [
            "tests/apps/multiprocessing_callable_app.py",
            "--multirun",
            "hydra/launcher=joblib",
            "hydra.launcher.backend=multiprocessing",
            "hydra.launcher.n_jobs=2",
            "+job=0,1",
            f'hydra.sweep.dir="{tmp_path}"',
        ],
    )

    assert {
        (tmp_path / str(job_num) / "result.txt").read_text(encoding="utf-8")
        for job_num in range(2)
    } == {"callable-0", "callable-1"}


def test_multiprocessing_backend_transports_non_picklable_return_value(
    tmp_path: Path,
) -> None:
    run_python_script(
        [
            "tests/apps/multiprocessing_app.py",
            "--multirun",
            "hydra/launcher=joblib",
            "hydra.launcher.backend=multiprocessing",
            "hydra.launcher.n_jobs=2",
            "+job=0",
            "+runtime_value=${runtime_test:ok}",
            "+return_lambda=true",
            f'hydra.sweep.dir="{tmp_path}"',
        ],
    )

    assert (tmp_path / "0" / "result.txt").exists()


@mark.skipif(sys.platform != "linux", reason="fork is a default only on Linux")
def test_multiprocessing_backend_with_fork_runs_every_job_under_a_policy(
    tmp_path: Path,
) -> None:
    app = tmp_path / "app.py"
    app.write_text(
        "import hydra, os\n"
        "from hydra.authorization import AuthorizationPolicy\n"
        "from hydra.core.hydra_config import HydraConfig\n"
        "from pathlib import Path\n"
        "@hydra.main(version_base=None, config_path=None,\n"
        "            authorization=AuthorizationPolicy(allowed_search_path_entries=[]))\n"
        "def app(cfg):\n"
        "    out = Path(HydraConfig.get().runtime.output_dir)\n"
        "    (out / 'result.txt').write_text(str(os.getpid()))\n"
        "if __name__ == '__main__':\n"
        "    app()\n",
        encoding="utf-8",
    )
    run_python_script(
        [
            str(app),
            "--multirun",
            "hydra/launcher=joblib",
            "hydra.launcher.backend=multiprocessing",
            "hydra.launcher.n_jobs=2",
            "+job=0,1,2,3,4,5",
            f'hydra.sweep.dir="{tmp_path / "out"}"',
        ],
        env={**os.environ, "JOBLIB_START_METHOD": "fork"},
        allow_warnings=True,
    )

    assert all(
        (tmp_path / "out" / str(job_num) / "result.txt").exists()
        for job_num in range(6)
    )


@mark.parametrize("backend", ["threading", "sequential", "dask"])
def test_rejects_unsupported_backend(backend: str) -> None:
    with raises(ValueError, match="Unsupported Joblib backend"):
        _core.process_joblib_cfg({"backend": backend})


def test_null_backend_defaults_to_loky() -> None:
    config = {"backend": None}

    _core.process_joblib_cfg(config)

    assert config["backend"] == "loky"


def test_failure_preserves_remote_traceback(tmp_path: Path) -> None:
    _stdout, stderr = run_python_script(
        [
            "tests/apps/failing_app.py",
            "--multirun",
            "hydra/launcher=joblib",
            "hydra.launcher.n_jobs=2",
            f'hydra.sweep.dir="{tmp_path}"',
        ],
        print_error=False,
        raise_exception=False,
    )

    for output in (stderr, (tmp_path / "0" / "failing_app.log").read_text()):
        assert "ValueError: joblib remote cause" in output
        assert "The above exception was the direct cause" in output
        assert "RuntimeError: joblib remote failure" in output
        assert any(
            f'{filename}", line 12, in main' in output
            for filename in ("failing_app.py", "<dynamic-code>")
        )


def test_multiprocessing_enforces_process_isolation() -> None:
    config = {"backend": "multiprocessing", "batch_size": "auto"}

    _core.process_joblib_cfg(config)

    assert config["batch_size"] == 1
    assert config["maxtasksperchild"] == 1


def test_multiprocessing_accepts_callable_task() -> None:
    task = CallableTask()

    resolved_task, unwrap_depth = _core._get_multiprocessing_task_function(task)

    assert resolved_task is task
    assert unwrap_depth == 0


def test_multiprocessing_rejects_undiscoverable_function() -> None:
    def task(cfg: Any) -> None:
        pass

    with raises(TypeError, match="requires function tasks to be defined"):
        _core._get_multiprocessing_task_function(task)


@mark.parametrize(
    "config, message",
    [
        (
            {"backend": "multiprocessing", "inner_max_num_threads": 1},
            "inner_max_num_threads is supported only by the loky backend",
        ),
        (
            {"backend": "loky", "maxtasksperchild": 1},
            "maxtasksperchild is supported only by the multiprocessing backend",
        ),
        (
            {"backend": "multiprocessing", "batch_size": 2},
            "requires batch_size=1",
        ),
        (
            {"backend": "multiprocessing", "maxtasksperchild": 2},
            "fixes maxtasksperchild at 1",
        ),
    ],
)
def test_rejects_backend_specific_option(config: dict[str, Any], message: str) -> None:
    with raises(ValueError, match=message):
        _core.process_joblib_cfg(config)


def test_inner_max_num_threads_configures_loky_backend(
    hydra_sweep_runner: TSweepRunner, monkeypatch: Any
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_parallel_backend = _core.parallel_backend

    @contextmanager
    def spy_parallel_backend(*args: Any, **kwargs: Any) -> Iterator[None]:
        calls.append((args, kwargs))
        with real_parallel_backend(*args, **kwargs):
            yield

    monkeypatch.setattr(_core, "parallel_backend", spy_parallel_backend)

    with hydra_sweep_runner(
        calling_file="example/my_app.py",
        calling_module=None,
        task_function=None,
        config_path=".",
        config_name="config",
        overrides=[
            "hydra.launcher.n_jobs=1",
            "hydra.launcher.inner_max_num_threads=2",
        ],
    ) as sweep:
        assert sweep.returns is not None and len(sweep.returns[0]) == 1

    assert calls == [(("loky",), {"n_jobs": 1, "inner_max_num_threads": 2})]


def test_inner_max_num_threads_does_not_require_n_jobs(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backend_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    parallel_calls: list[dict[str, Any]] = []

    @contextmanager
    def spy_parallel_backend(*args: Any, **kwargs: Any) -> Iterator[None]:
        backend_calls.append((args, kwargs))
        yield

    class FakeParallel:
        def __init__(self, **kwargs: Any) -> None:
            parallel_calls.append(kwargs)

        def __call__(self, calls: Any) -> list[JobReturn]:
            return [JobReturn()]

    monkeypatch.setattr(_core, "parallel_backend", spy_parallel_backend)
    monkeypatch.setattr(_core, "Parallel", FakeParallel)

    launcher = JoblibLauncher(inner_max_num_threads=2)
    launcher.config = OmegaConf.create(
        {
            "hydra": {
                "hydra_logging": None,
                "verbose": False,
                "sweep": {"dir": str(tmp_path)},
            }
        }
    )
    launcher.task_function = cast(Any, lambda cfg: None)
    launcher.hydra_context = cast(Any, object())

    _core.launch(launcher=launcher, job_overrides=[[]], initial_job_idx=0)

    assert backend_calls == [(("loky",), {"inner_max_num_threads": 2})]
    assert parallel_calls == [{}]


@mark.parametrize(
    "overrides",
    [
        "hydra.launcher.batch_size=1",
        "hydra.launcher.max_nbytes=10000",
        "hydra.launcher.max_nbytes=1M",
        "hydra.launcher.pre_dispatch=all",
        "hydra.launcher.pre_dispatch=10",
        "hydra.launcher.pre_dispatch=3*n_jobs",
    ],
)
def test_example_app_launcher_overrides(
    hydra_sweep_runner: TSweepRunner, overrides: str
) -> None:
    with hydra_sweep_runner(
        calling_file="example/my_app.py",
        calling_module=None,
        task_function=None,
        config_path=".",
        config_name="config",
        overrides=[overrides],
    ) as sweep:
        assert sweep.returns is not None and len(sweep.returns[0]) == 1


@mark.usefixtures("hydra_restore_singletons")
@mark.parametrize("fail", [False, True])
def test_reused_worker_restores_state_after_job(monkeypatch: Any, fail: bool) -> None:
    from hydra._internal.authorization import AuthorizationPolicy
    from hydra.core.singleton import Singleton
    from hydra.types import HydraContext

    Singleton._instances.pop(Plugins, None)
    with AuthorizationPolicy(allowed_plugins=[], legacy_plugin_discovery=False):
        Plugins.instance().discover()
        state = copy.deepcopy(Singleton.get_state())
        context = HydraContext(config_loader=cast(Any, None), callbacks=cast(Any, None))
    # The worker runs outside the caller's policy, as a reused process would.
    instances = Singleton._instances

    def job(*args: Any) -> str:
        # set_state refuses a restricted snapshot unless the policy is installed.
        Singleton.set_state(args[-1])
        assert Singleton._instances is not instances
        if fail:
            raise RuntimeError("job failed")
        return "done"

    monkeypatch.setattr(_core, "_execute_job", job)

    def run() -> Any:
        return _core.execute_job(
            0, [], context, cast(Any, None), CallableTask(), 0, state, False
        )

    if fail:
        with raises(RuntimeError, match="job failed"):
            run()
    else:
        assert run() == "done"
    assert Singleton._instances is instances


_JOBLIB = f"{JoblibLauncher.__module__}:{JoblibLauncher.__qualname__}"


def _policy_in_worker(_: Any) -> Any:
    import warnings

    from hydra._internal.authorization import _effective_policy
    from hydra.authorization import AuthorizationPolicy

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with AuthorizationPolicy.unsafe_disable_all_checks():
            pass
    return os.getpid(), tuple(_effective_policy()), len(caught)


@mark.usefixtures("hydra_restore_singletons")
@mark.parametrize("backend", ["loky", "multiprocessing"])
@mark.parametrize("kind", ["list", "replace", "unsafe"])
def test_every_policy_field_reaches_the_worker(
    hydra_sweep_runner: TSweepRunner, tmpdir: Path, backend: str, kind: str
) -> None:
    import warnings

    from hydra._internal.authorization import _GRANT_FIELDS, _worker_policy
    from hydra.authorization import AuthorizationPolicy, replace
    from hydra.core.singleton import Singleton

    entries: dict[str, Any] = {name: [f"pkg://{name}"] for name in _GRANT_FIELDS}
    # The worker needs this grant to exist.
    entries["allowed_plugins"] = [_JOBLIB]
    lists = AuthorizationPolicy(**entries, authorize_from_overrides=False)
    replaced: dict[str, Any] = {name: replace(value) for name, value in entries.items()}
    policy = {
        "list": lists,
        "replace": AuthorizationPolicy(**replaced, legacy_plugin_discovery=False),
        "unsafe": AuthorizationPolicy.unsafe_disable_all_checks(),
    }[kind]
    Singleton._instances.pop(Plugins, None)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        policy.__enter__()
    try:
        with hydra_sweep_runner(
            calling_file=None,
            calling_module="hydra.test_utils.a_module",
            task_function=_policy_in_worker,
            config_path="configs",
            config_name="compose.yaml",
            overrides=[
                "hydra/launcher=joblib",
                f"hydra.launcher.backend={backend}",
                "hydra.launcher.n_jobs=2",
                "+a=0,1",
            ],
            temp_dir=tmpdir,
        ) as sweep:
            assert sweep.returns is not None and len(sweep.returns[0]) == 2
            expected = tuple(_worker_policy())
            for job in sweep.returns[0]:
                pid, in_worker, warned = job.return_value
                assert pid != os.getpid()
                assert in_worker == expected
                # The worker knows whether the parent already warned.
                assert warned == (0 if kind == "unsafe" else 1)
    finally:
        policy.__exit__(None, None, None)


@mark.parametrize("backend", ["loky", "multiprocessing"])
def test_plugin_class_of_the_main_script_works_in_workers(
    tmp_path: Path, backend: str
) -> None:
    app = tmp_path / "app.py"
    app.write_text(
        f"""
import hydra
from hydra.authorization import AuthorizationPolicy
from hydra.core.plugins import Plugins
from hydra.plugins.search_path_plugin import SearchPathPlugin


class FromMain(SearchPathPlugin):
    def manipulate_search_path(self, search_path):
        pass


@hydra.main(config_path=None)
def app(cfg):
    names = [c.__name__ for c in Plugins.instance().discover(SearchPathPlugin)]
    assert names.count("FromMain") == 1, names
    return cfg.x


if __name__ == "__main__":
    with AuthorizationPolicy(allowed_plugins=["{_JOBLIB}"]):
        Plugins.instance().register(FromMain)
        app()
""",
        encoding="utf-8",
    )
    run_python_script(
        [
            str(app),
            "-m",
            "+x=1,2",
            "hydra/launcher=joblib",
            f"hydra.launcher.backend={backend}",
            f"hydra.sweep.dir={tmp_path / 'sweep'}",
        ],
        allow_warnings=True,
    )


def _selection_in_worker(_: Any) -> Any:
    from hydra._internal.authorization import _worker_policy

    plugins = Plugins.instance()
    names = [c.__name__ for c in plugins.discover(Launcher)]
    stats = plugins.get_stats()
    assert stats is not None
    # Discovery records what it imports; adopting the parent's classes does not.
    return (
        os.getpid(),
        _worker_policy().allowed_plugins,
        "JoblibLauncher" in names,
        dict(stats.modules_import_time),
    )


@mark.usefixtures("hydra_restore_singletons")
@mark.parametrize("backend", ["loky", "multiprocessing"])
def test_strict_policy_allows_the_launcher_and_workers_do_not_discover(
    hydra_sweep_runner: TSweepRunner, tmpdir: Path, backend: str
) -> None:
    from hydra._internal.authorization import _worker_policy
    from hydra.authorization import AuthorizationPolicy
    from hydra.core.singleton import Singleton

    Singleton._instances.pop(Plugins, None)
    with AuthorizationPolicy.strict():
        with hydra_sweep_runner(
            calling_file=None,
            calling_module="hydra.test_utils.a_module",
            task_function=_selection_in_worker,
            config_path="configs",
            config_name="compose.yaml",
            overrides=[
                "hydra/launcher=joblib",
                f"hydra.launcher.backend={backend}",
                "hydra.launcher.n_jobs=2",
                "+a=0,1",
            ],
            temp_dir=tmpdir,
        ) as sweep:
            assert sweep.returns is not None and len(sweep.returns[0]) == 2
            expected = _worker_policy().allowed_plugins
            assert _JOBLIB in expected
            for job in sweep.returns[0]:
                pid, allowed, has_joblib, imported = job.return_value
                assert pid != os.getpid()
                assert allowed == expected
                assert has_joblib
                assert imported == {}


@mark.parametrize("policy", ["strict", "replace"])
def test_multirun_needs_no_grant_under_strict(tmp_path: Path, policy: str) -> None:
    app = tmp_path / "app.py"
    app.write_text(
        """
import sys
from pathlib import Path

import hydra
from hydra.authorization import AuthorizationPolicy, replace

policies = {
    "strict": AuthorizationPolicy.strict(),
    "replace": AuthorizationPolicy(allowed_plugins=replace([])),
}


@hydra.main(config_path=None, authorization=policies[sys.argv.pop(1)])
def app(cfg):
    Path(f"ran-{cfg.x}").touch()


if __name__ == "__main__":
    app()
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(app), policy, "-m", "+x=1,2", "hydra/launcher=joblib"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    ran = sorted(path.name for path in tmp_path.glob("ran-*"))
    if policy == "strict":
        assert (result.returncode, ran) == (0, ["ran-1", "ran-2"]), result.stderr
    else:
        assert (result.returncode, ran) == (1, [])
        skipped = result.stderr.partition("skipped as unauthorized: ")[2]
        assert "'joblib'" in skipped.splitlines()[0]
