# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
import copy
import logging
import os
import pickle
import subprocess
import sys
import warnings
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from typing import Any

from omegaconf import OmegaConf
from pytest import CaptureFixture, MonkeyPatch, fixture, mark, raises

import hydra
from hydra import compose, initialize, initialize_config_dir
from hydra._internal.authorization import (
    AuthorizationLegacyWarning,
    _effective_policy,
    _shell_argument,
    _shown,
    _source_advice,
    _source_key,
)
from hydra._internal.config_loader_impl import ConfigLoaderImpl
from hydra._internal.core_plugins import (  # noqa: F401  # registers its configs
    basic_launcher,
    basic_sweeper,
)
from hydra._internal.core_plugins.file_config_source import FileConfigSource
from hydra.authorization import (
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
    AuthorizationPolicy,
    replace,
)
from hydra.core.global_hydra import GlobalHydra
from hydra.core.hydra_config import HydraConfig
from hydra.core.plugins import Plugins
from hydra.errors import ConfigCompositionException, HydraException
from hydra.test_utils.test_utils import run_process, run_with_error

NOT_AUTHORIZED = "not authorized"
SOURCES = "allowed_search_path_entries"
CORE_PLUGIN = "hydra._internal.core_plugins.basic_launcher:BasicLauncher"


def policy(sources: Any = None, overrides: bool | None = None) -> AuthorizationPolicy:
    return AuthorizationPolicy(
        allowed_search_path_entries=sources, authorize_from_overrides=overrides
    )


@fixture
def confs(tmp_path: Path, hydra_restore_singletons: Any) -> Path:
    """A primary folder, two more folders, and a package that must not be imported."""
    (tmp_path / "conf").mkdir()
    (tmp_path / "conf" / "config.yaml").write_text("x: 1\n")
    for name in ("extra", "other"):
        (tmp_path / name / "grp").mkdir(parents=True)
        (tmp_path / name / "grp" / "opt.yaml").write_text(f"source: {name}\n")
    (tmp_path / "source_pkg").mkdir()
    (tmp_path / "source_pkg" / "__init__.py").write_text("")
    return tmp_path


@fixture
def importable(confs: Path, monkeypatch: MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(confs))
    yield
    sys.modules.pop("source_pkg", None)


def text(path: Any) -> str:
    """A path as a config or an override can spell it on every platform."""
    return path.as_posix() if isinstance(path, Path) else str(path)


def uri(path: Path) -> str:
    return f"file://{text(path)}"


def shown(path: Path) -> str:
    """The source of a folder as a message shows it."""
    return _shown(_source_key(uri(path)))


def request(*paths: Any) -> str:
    return f"hydra.searchpath=[{','.join(map(text, paths))}]"


def config_requests(confs: Path, *paths: Any) -> None:
    OmegaConf.save(
        {"x": 1, "hydra": {"searchpath": [text(path) for path in paths]}},
        confs / "conf" / "config.yaml",
    )


def run_main(
    monkeypatch: MonkeyPatch,
    confs: Path,
    *args: str,
    authorization: Any = None,
    config_path: str | None = None,
) -> list[Any]:
    """Run an application in this process and return what each job saw."""
    jobs: list[Any] = []

    @hydra.main(
        config_path=config_path or str(confs / "conf"),
        config_name="config",
        authorization=authorization,
    )
    def app(cfg: Any) -> None:
        jobs.append((OmegaConf.to_container(cfg), copy.deepcopy(HydraConfig.get())))

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", root.handlers[:])
    monkeypatch.setattr(root, "level", root.level)
    argv = ["app.py", *args, f"hydra.run.dir={text(confs / 'out')}"]
    argv += ["hydra/hydra_logging=none", "hydra/job_logging=none"]
    monkeypatch.setattr(
        sys, "argv", [*argv, f"hydra.sweep.dir={text(confs / 'sweep')}"]
    )
    app()
    return jobs


def source_warnings(caught: Any) -> list[str]:
    return [
        str(w.message)
        for w in caught
        if issubclass(w.category, AuthorizationLegacyWarning)
        and SOURCES in str(w.message)
    ]


# Overrides ask for a source


def test_compose_override_asks_but_does_not_approve(confs: Path) -> None:
    ask = [request(confs / "extra"), "+grp=opt"]
    with initialize_config_dir(str(confs / "conf"), authorization=policy([])):
        with raises(ConfigCompositionException, match=NOT_AUTHORIZED):
            compose("config", ask)
        granted = policy([uri(confs / "extra")])
        assert compose("config", ask, authorization=granted).grp.source == "extra"
        approve = policy(overrides=True)
        assert compose("config", ask, authorization=approve).grp.source == "extra"
        # The approval ends with the call.
        with raises(ConfigCompositionException, match=NOT_AUTHORIZED):
            compose("config", ask)


def test_override_warns_by_default_and_works(confs: Path) -> None:
    for overrides, warned in ((True, 0), (None, 1)):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with initialize_config_dir(
                str(confs / "conf"), authorization=policy(overrides=overrides)
            ):
                cfg = compose("config", [request(confs / "extra"), "+grp=opt"])
        assert cfg.grp.source == "extra"
        assert len(source_warnings(caught)) == warned


@mark.parametrize("sources", [None, []])
def test_authorize_from_overrides_false_needs_a_grant(
    confs: Path, sources: Any
) -> None:
    ask = [request(confs / "extra")]
    session = policy(sources, overrides=False)
    with initialize_config_dir(str(confs / "conf"), authorization=session):
        with raises(ConfigCompositionException, match=NOT_AUTHORIZED):
            compose("config", ask)
        compose("config", ask, authorization=policy([uri(confs / "extra")]))
        compose("config", ask, authorization=policy(overrides=True))
        # An unsafe category needs no authorization.
        compose(
            "config",
            ask,
            authorization=policy(UNSAFE_DISABLE_AUTHORIZATION_CHECKS),
        )
        if sources is None:
            # A config still follows the category, which is LEGACY.
            config_requests(confs, confs / "extra")
            assert compose("config", ["+grp=opt"]).grp.source == "extra"


@mark.parametrize(
    "text",
    [
        "hydra.searchpath=['{extra}','${{oc.env:HOME}}']",
        "hydra.searchpath=['{extra}','\\${{x}}']",
        "sp=['{extra}']",
    ],
)
def test_interpolation_or_alias_approves_nothing(confs: Path, text: str) -> None:
    OmegaConf.save(
        {"hydra": {"aliases": {"sp": "hydra.searchpath"}}},
        confs / "conf" / "config.yaml",
    )
    with initialize_config_dir(
        str(confs / "conf"), authorization=policy([], overrides=True)
    ):
        with raises(ConfigCompositionException) as refusal:
            compose("config", [text.format(extra=confs / "extra")])
    assert shown(confs / "extra") in str(refusal.value)


def test_only_the_caller_marks_overrides_as_typed(confs: Path) -> None:
    from hydra._internal.utils import create_config_search_path

    loader = ConfigLoaderImpl(create_config_search_path(str(confs / "conf")))
    ask = [request(confs / "extra")]
    with policy([], overrides=True):
        with raises(ConfigCompositionException, match=NOT_AUTHORIZED):
            loader.load_configuration("config", ask, hydra.types.RunMode.RUN)
        with raises(ConfigCompositionException, match=NOT_AUTHORIZED):
            loader.get_group_options("grp", config_name="config", overrides=ask)


def test_main_value_also_applies_to_compose_in_the_task(
    confs: Path, monkeypatch: MonkeyPatch
) -> None:
    seen = []

    @hydra.main(
        config_path=str(confs / "conf"),
        config_name="config",
        authorization=policy([], overrides=True),
    )
    def app(cfg: Any) -> None:
        ask = [request(confs / "other"), "+grp=opt"]
        seen.append((cfg.grp.source, compose("config", ask).grp.source))
        with raises(ConfigCompositionException, match=NOT_AUTHORIZED):
            compose("config", ask, authorization=policy(overrides=False))

    argv = [
        request(confs / "extra"),
        "+grp=opt",
        f"hydra.run.dir={text(confs / 'out')}",
    ]
    monkeypatch.setattr(sys, "argv", ["app.py", *argv])
    app()
    assert seen == [("extra", "other")]


@mark.parametrize("info", ["--cfg=job", "--info=searchpath", "--help"])
def test_inspection_follows_the_same_rule(
    confs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str], info: str
) -> None:
    ask = request(confs / "extra")
    with raises(SystemExit) as stopped:
        run_main(monkeypatch, confs, info, ask, authorization=policy([]))
    err = capsys.readouterr().err
    assert stopped.value.code == 1
    assert NOT_AUTHORIZED in err
    assert "hydra.errors" not in err  # No traceback.
    try:
        run_main(monkeypatch, confs, info, ask, authorization=policy([], True))
    except SystemExit as e:
        assert e.code == 0


# Sources from the command line


@mark.parametrize("sources", [None, []])
@mark.parametrize("flag", ["--config-dir", "--config-path"])
def test_source_flags_approve_unless_overrides_do_not(
    confs: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
    flag: str,
    sources: Any,
) -> None:
    (confs / "extra" / "config.yaml").write_text("x: 2\n")
    args = [flag, str(confs / "extra"), "+grp=opt"]
    with raises(SystemExit):
        run_main(monkeypatch, confs, *args, authorization=policy(sources, False))
    err = capsys.readouterr().err
    assert NOT_AUTHORIZED in err
    assert flag in err
    grant = policy([uri(confs / "extra")], False)
    # By default the flag itself approves the source.
    for authorization in (grant, policy(sources)):
        jobs = run_main(monkeypatch, confs, *args, authorization=authorization)
        assert jobs[0][0]["grp"] == {"source": "extra"}


def test_refused_config_dir_does_not_reveal_whether_it_exists(
    confs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    with raises(SystemExit):
        run_main(
            monkeypatch,
            confs,
            "--config-dir",
            str(confs / "missing"),
            authorization=policy([], False),
        )
    err = capsys.readouterr().err
    assert NOT_AUTHORIZED in err
    assert "not found" not in err


def test_config_path_accepts_a_package(
    confs: Path,
    importable: None,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    (confs / "source_pkg" / "config.yaml").write_text("x: 3\n")
    args = ["--config-path", "pkg://source_pkg"]
    with raises(SystemExit):
        run_main(monkeypatch, confs, *args, authorization=policy([], False))
    assert NOT_AUTHORIZED in capsys.readouterr().err
    assert "source_pkg" not in sys.modules
    jobs = run_main(monkeypatch, confs, *args, authorization=policy([]))
    assert jobs[0][0] == {"x": 3}


@mark.parametrize("plugins", [None, [], UNSAFE_DISABLE_AUTHORIZATION_CHECKS])
def test_authorize_plugin_is_an_error_when_overrides_do_not_approve(
    confs: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
    plugins: Any,
) -> None:
    with raises(SystemExit) as stopped:
        run_main(
            monkeypatch,
            confs,
            "--authorize-plugin",
            "joblib",
            authorization=AuthorizationPolicy(
                allowed_plugins=plugins, authorize_from_overrides=False
            ),
        )
    err = capsys.readouterr().err
    assert stopped.value.code == 1
    assert "--authorize-plugin" in err and "authorize_from_overrides=False" in err
    assert "Traceback" not in err


def test_source_that_trusted_code_selected_can_be_requested_again(
    confs: Path, monkeypatch: MonkeyPatch
) -> None:
    config_requests(confs, confs / "conf", confs / "extra")
    jobs = run_main(
        monkeypatch,
        confs,
        f"--config-dir={confs / 'extra'}",
        "+grp=opt",
        authorization=policy([]),
    )
    assert jobs[0][0]["grp"] == {"source": "extra"}


# Multirun and rerun


def test_jobs_reuse_the_sources_of_the_invocation(
    confs: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(confs)
    args = ["-m", "x=1,2", "hydra.searchpath=[extra]", "+grp=opt"]
    args.append("hydra.job.chdir=True")
    with raises(SystemExit):
        run_main(monkeypatch, confs, *args, authorization=policy([]))
    for sources in (None, []):
        approve = policy(sources, overrides=True)
        jobs = run_main(monkeypatch, confs, *args, authorization=approve)
        assert [(job["x"], job["grp"]["source"]) for job, _ in jobs] == [
            (1, "extra"),
            (2, "extra"),
        ]


def test_glob_sweep_lists_a_granted_config_requested_source(
    confs: Path, monkeypatch: MonkeyPatch
) -> None:
    config_requests(confs, confs / "extra")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        jobs = run_main(
            monkeypatch,
            confs,
            "-m",
            "+grp=glob(*)",
            authorization=policy([uri(confs / "extra")]),
        )
    assert [job["grp"] for job, _ in jobs] == [{"source": "extra"}]
    assert source_warnings(caught) == []


def test_jobs_do_not_repeat_the_warning_of_the_invocation(
    confs: Path, monkeypatch: MonkeyPatch
) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        run_main(monkeypatch, confs, "-m", "x=1,2", request(confs / "extra"))
    assert len(source_warnings(caught)) == 1


@mark.parametrize("sources", [None, []])
def test_job_overrides_add_no_source(confs: Path, sources: Any) -> None:
    from hydra._internal.utils import create_config_search_path

    loader = ConfigLoaderImpl(create_config_search_path(str(confs / "conf")))
    approve = policy(sources, overrides=True)
    with approve:
        master = loader._load_configuration(
            "config",
            [request(confs / "extra")],
            hydra.types.RunMode.MULTIRUN,
            from_shell=True,
            validate_sweep_overrides=True,
            skip_missing_defaults=False,
            activate_config_repository=True,
            typed_overrides=True,
        )
        # A launcher sends the loader to its workers.
        worker = pickle.loads(pickle.dumps(loader))  # nosec B301: trusted test data
        job = worker.load_sweep_config(master, ["+grp=opt"])
        assert job.grp.source == "extra"
    session = policy([], overrides=True) if sources == [] else policy(None, False)
    with session:
        with raises(ConfigCompositionException, match=NOT_AUTHORIZED):
            worker.load_sweep_config(master, [request(confs / "other")])


def _active_loader(confs: Path, *overrides: str, sources: Any = None) -> Any:
    from hydra._internal.utils import create_config_search_path

    loader = ConfigLoaderImpl(create_config_search_path(str(confs / "conf")))
    loader._load_configuration(
        "config",
        list(overrides),
        hydra.types.RunMode.RUN,
        from_shell=True,
        validate_sweep_overrides=True,
        skip_missing_defaults=False,
        activate_config_repository=True,
        typed_overrides=True,
    )
    return loader


def test_group_options_of_the_active_repository_follow_the_current_policy(
    confs: Path,
) -> None:
    config_requests(confs, confs / "extra")
    with policy([uri(confs / "extra")]):
        loader = _active_loader(confs)
        assert loader.get_group_options("grp") == ["opt"]
        with policy(replace([])):
            with raises(ConfigCompositionException, match=NOT_AUTHORIZED):
                loader.get_group_options("grp")
        assert loader.get_group_options("grp") == ["opt"]


def test_group_options_keep_the_sources_of_the_invocation(
    confs: Path, monkeypatch: MonkeyPatch
) -> None:
    # An override that authorize_from_overrides=True authorized.
    with policy([], overrides=True):
        loader = _active_loader(confs, request(confs / "extra"))
        with policy(replace([])):
            assert loader.get_group_options("grp") == ["opt"]

    # A source that --config-dir selected.
    listed: list[Any] = []

    @hydra.main(config_path=str(confs / "conf"), config_name="config")
    def app(cfg: Any) -> None:
        with policy(replace([])):
            loader = GlobalHydra.instance().config_loader()
            listed.append(loader.get_group_options("grp"))

    monkeypatch.setattr(
        sys,
        "argv",
        ["app.py", f"--config-dir={text(confs / 'extra')}"]
        + [f"hydra.run.dir={text(confs / 'out')}", "hydra.output_subdir=null"],
    )
    app()
    assert listed == [["opt"]]


SOURCE_CALLS: list[str] = []


class RecordingSource(FileConfigSource):
    @staticmethod
    def scheme() -> str:
        return "recording"

    def available(self) -> bool:
        SOURCE_CALLS.append("available")
        return super().available()

    def is_group(self, config_path: str) -> bool:
        SOURCE_CALLS.append("is_group")
        return super().is_group(config_path)

    def is_config(self, config_path: str) -> bool:
        SOURCE_CALLS.append("is_config")
        return super().is_config(config_path)

    def list(self, config_path: str, results_filter: Any) -> Any:
        SOURCE_CALLS.append("list")
        return super().list(config_path, results_filter)

    def load_config(self, config_path: str) -> Any:
        SOURCE_CALLS.append("load_config")
        return super().load_config(config_path)


def test_narrower_plugin_policy_refuses_a_custom_source_before_it_runs(
    confs: Path,
) -> None:
    selector = f"{RecordingSource.__module__}:{RecordingSource.__qualname__}"
    with AuthorizationPolicy(allowed_plugins=[selector]):
        Plugins.instance().register(RecordingSource)
        with initialize(config_search_path=[f"recording://{confs / 'conf'}"]):
            loader = GlobalHydra.instance().config_loader()
            assert compose("config").x == 1
            SOURCE_CALLS.clear()
            narrower = AuthorizationPolicy(allowed_plugins=replace([]))
            for use in (
                lambda: compose("config", authorization=narrower),
                lambda: loader.get_group_options("grp"),
                lambda: loader.get_sources(),
            ):
                with narrower:
                    with raises(HydraException, match="RecordingSource"):
                        use()
                assert SOURCE_CALLS == []
            assert compose("config").x == 1
            assert len(loader.get_sources()) > 1


def test_cached_config_is_refused_when_the_plugin_policy_narrows(
    confs: Path,
) -> None:
    from hydra._internal.config_repository import (
        CachingConfigRepository,
        ConfigRepository,
    )
    from hydra._internal.utils import create_config_search_path_from_sources

    selector = f"{RecordingSource.__module__}:{RecordingSource.__qualname__}"
    with AuthorizationPolicy(allowed_plugins=[selector]):
        Plugins.instance().register(RecordingSource)
        repo = CachingConfigRepository(
            ConfigRepository(
                create_config_search_path_from_sources(
                    [f"recording://{confs / 'conf'}"]
                )
            )
        )
        assert repo.load_config("config") is not None
        SOURCE_CALLS.clear()
        with AuthorizationPolicy(allowed_plugins=replace([])):
            with raises(HydraException, match="RecordingSource"):
                repo.load_config("config")
        assert SOURCE_CALLS == []
        assert repo.load_config("config") is not None


def _rerun(confs: Path, monkeypatch: MonkeyPatch, *args: str, **kwargs: Any) -> Any:
    out = str(confs / "out")
    return run_main(monkeypatch, confs, "--experimental-rerun", out, *args, **kwargs)[0]


def test_rerun_uses_and_records_a_new_search_path(
    confs: Path, monkeypatch: MonkeyPatch
) -> None:
    run_main(monkeypatch, confs, request(confs / "extra"), "+grp=opt")
    cfg, saved = _rerun(confs, monkeypatch, request(confs / "other"))
    assert cfg["grp"] == {"source": "other"}
    assert saved.searchpath == [text(confs / "other")]
    providers = [
        s.path for s in saved.runtime.config_sources if "hydra.searchpath" in s.provider
    ]
    assert providers == [text(confs / "other")]
    record = OmegaConf.load(confs / "out" / ".hydra" / "hydra.yaml")
    assert record.hydra.searchpath == [text(confs / "other")]


@mark.filterwarnings("ignore:extend_list:UserWarning")
def test_rerun_can_extend_the_search_path(
    confs: Path, monkeypatch: MonkeyPatch
) -> None:
    run_main(monkeypatch, confs, request(confs / "extra"), "+grp=opt")
    extend = f"hydra.searchpath=extend_list({text(confs / 'other')})"
    cfg, saved = _rerun(confs, monkeypatch, extend)
    assert cfg["grp"] == {"source": "extra"}
    used = [
        s.path for s in saved.runtime.config_sources if "hydra.searchpath" in s.provider
    ]
    assert used == saved.searchpath == [text(confs / "extra"), text(confs / "other")]


def test_saved_override_approves_nothing(
    confs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    run_main(monkeypatch, confs, request(confs / "extra"), "+grp=opt")
    with raises(SystemExit):
        _rerun(confs, monkeypatch, authorization=policy([], overrides=True))
    assert NOT_AUTHORIZED in capsys.readouterr().err
    typed = request(confs / "extra")
    cfg, _ = _rerun(confs, monkeypatch, typed, authorization=policy([], overrides=True))
    assert cfg["grp"] == {"source": "extra"}


@mark.filterwarnings("ignore:extend_list:UserWarning")
def test_extending_the_search_path_keeps_the_entries_of_the_config(
    confs: Path,
) -> None:
    config_requests(confs, confs / "extra")
    extend = [f"hydra.searchpath=extend_list({text(confs / 'other')})"]
    with initialize_config_dir(str(confs / "conf")):
        cfg = compose("config", [*extend, "+grp=opt"], return_hydra_config=True)
        assert cfg.grp.source == "extra"
        # Only the typed entry is typed.
        with raises(ConfigCompositionException) as refusal:
            compose("config", extend, authorization=policy([], overrides=True))
    assert shown(confs / "extra") in str(refusal.value)
    assert shown(confs / "other") not in str(refusal.value)


# One message for all sources, before any of them is used


def test_every_refused_source_is_listed_before_any_is_used(
    confs: Path, importable: None, monkeypatch: MonkeyPatch
) -> None:
    from hydra._internal.sources_registry import SourcesRegistry

    config_requests(
        confs, confs / "extra", "pkg://source_pkg", "custom://a", confs / "other"
    )
    with initialize_config_dir(
        str(confs / "conf"), authorization=policy([uri(confs / "extra")])
    ):
        with monkeypatch.context() as patched:
            patched.setattr(SourcesRegistry, "resolve", None)
            with raises(ConfigCompositionException) as refusal:
                compose("config")
        message = str(refusal.value)
        line = (
            "AuthorizationPolicy(allowed_search_path_entries=["
            f"'pkg://source_pkg', 'custom://a', {shown(confs / 'other')}])"
        )
        assert line in message
        assert shown(confs / "extra") not in message
        assert f"--config-dir={_source_key(uri(confs / 'other'))[7:]}" in message
    assert "source_pkg" not in sys.modules


def test_suggested_policy_works(confs: Path) -> None:
    config_requests(confs, confs / "extra", confs / "it's here")
    (confs / "it's here").mkdir()
    with initialize_config_dir(str(confs / "conf"), authorization=policy([])):
        with raises(ConfigCompositionException) as refusal:
            compose("config")
        [line] = [
            text.strip()
            for text in str(refusal.value).splitlines()
            if text.strip().startswith("AuthorizationPolicy(")
        ]
        suggested = eval(line)  # nosec B307: text that this test produced
        assert compose("config", authorization=suggested).x == 1


def test_no_flag_is_suggested_when_flags_do_not_approve(confs: Path) -> None:
    config_requests(confs, confs / "extra")
    with initialize_config_dir(
        str(confs / "conf"), authorization=policy([], overrides=False)
    ):
        with raises(ConfigCompositionException) as refusal:
            compose("config")
    assert f"allowed_search_path_entries=[{shown(confs / 'extra')}]" in str(
        refusal.value
    )
    assert "--config-dir" not in str(refusal.value)
    assert "authorize_from_overrides" not in str(refusal.value)


def test_one_warning_lists_every_source(confs: Path) -> None:
    config_requests(confs, confs / "extra", confs / "other")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with initialize_config_dir(str(confs / "conf")):
            compose("config")
            compose("config")
    [message] = source_warnings(caught)
    assert message.startswith("Hydra authorization LEGACY:")
    for name in ("extra", "other"):
        assert shown(confs / name) in message


def test_another_source_in_the_same_session_warns_again(confs: Path) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with initialize_config_dir(str(confs / "conf")):
            for name in ("extra", "other", "extra"):
                compose("config", [f"hydra.searchpath=[{uri(confs / name)}]"])
    first, second = source_warnings(caught)
    assert shown(confs / "extra") in first
    assert shown(confs / "other") in second


def test_config_text_is_escaped_and_cut(confs: Path) -> None:
    config_requests(confs, "\x1b[2J" + "a" * 5000 + "://x")
    with initialize_config_dir(str(confs / "conf")):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with raises(ValueError) as unknown_scheme:
                compose("config")
        with raises(ConfigCompositionException) as refusal:
            compose("config", authorization=policy([]))
        with raises(ConfigCompositionException) as wrong_type:
            compose("config", [f"hydra.searchpath='{'b' * 5000}'"])
    for message in (
        *source_warnings(caught),
        str(refusal.value),
        str(unknown_scheme.value),
        str(wrong_type.value),
    ):
        assert "\x1b" not in message
        assert "a" * 201 not in message and "b" * 201 not in message


def test_config_path_refusal_is_cut(confs: Path) -> None:
    from hydra._internal.config_source_path import normalize_config_path

    with raises(ConfigCompositionException) as refusal:
        normalize_config_path("../" + "a" * 5000)
    assert len(str(refusal.value)) < 400


# Grants name sources in the forms of config_search_path


@mark.parametrize(
    "entry",
    [
        "conf",
        "./conf",
        "/etc/conf",
        "~/conf",
        "file://",
        "file://conf",
        "file://~/conf",
        "pkg:/x",
        "PKG://x",
        "File:///x",
        "pkg://",
        "structured://",
        "caller:///abs",
        "caller://pkg://x",
        "://x",
    ],
)
def test_policy_refuses_other_forms(entry: str) -> None:
    with raises((HydraException, TypeError)) as error:
        policy([entry])
    assert "file:///" in str(error.value)
    assert "caller://" in str(error.value)


def here(relative: str = "") -> str:
    return _source_key(uri(Path(__file__).resolve().parent / relative))


@mark.parametrize(
    ("entry", "folder"),
    [
        ("caller://", ""),
        ("caller://conf/x", "conf/x"),
        ("caller://../conf", "../conf"),
    ],
)
def test_caller_grant_names_the_file_that_creates_the_policy(
    entry: str, folder: str, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from hydra.authorization import replace

    monkeypatch.chdir(tmp_path)
    expected = Path(os.path.normpath(Path(__file__).resolve().parent / folder))
    created = policy([entry])
    unpickled = pickle.loads(pickle.dumps(created))  # nosec B301: trusted test data
    for each in (created, copy.deepcopy(created), unpickled):
        with each:
            [grant] = _effective_policy().allowed_search_path_entries
        assert grant == _source_key(uri(expected))
    with policy(replace([entry])):
        assert _effective_policy().allowed_search_path_entries == (
            _source_key(uri(expected)),
        )


def test_caller_grant_through_a_helper_of_hydra() -> None:
    helper = {"__name__": "hydra._internal.helper", "make": AuthorizationPolicy}
    exec(  # nosec B102: constant code
        compile("def build(**kw): return make(**kw)", "/nowhere/helper.py", "exec"),
        helper,
    )
    created = helper["build"](allowed_search_path_entries=["caller://conf"])  # type: ignore
    assert created._delta.allowed_search_path_entries == (here("conf"),)


@mark.parametrize("tool", ["trace", "cProfile"])
def test_caller_works_when_a_tool_runs_the_script_by_a_relative_name(
    confs: Path, tool: str
) -> None:
    (confs / "app.py").write_text(
        dedent(
            """
            import hydra
            from hydra.authorization import AuthorizationPolicy

            entries = ["caller://other"]
            policy = AuthorizationPolicy(allowed_search_path_entries=entries)

            @hydra.main("conf", "config", config_search_path=["caller://extra"],
                        authorization=policy)
            def app(cfg):
                print("RESULT", cfg.grp.source)

            app()
            """
        )
    )
    options = ["--trackcalls"] if tool == "trace" else []
    result = subprocess.run(
        [sys.executable, "-m", tool, *options, "app.py", "+grp=opt"],
        cwd=confs,
        capture_output=True,
        text=True,
    )
    assert "RESULT extra" in result.stdout, result.stderr


@mark.parametrize(
    "code",
    [
        "AuthorizationPolicy(allowed_search_path_entries=['caller://conf'])",
        "hydra.initialize(config_search_path=['caller://conf'])",
    ],
)
def test_caller_needs_a_file(code: str, tmp_path: Path) -> None:
    script = "import hydra; from hydra.authorization import AuthorizationPolicy; "
    err = run_with_error(
        ["-c", script + code], env={**os.environ, "PWD": str(tmp_path)}
    )
    assert "caller://" in err
    assert "file" in err


@mark.parametrize(
    ("sources", "message"),
    [
        (None, "schema 'caller'"),
        (
            UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
            "only config_search_path and AuthorizationPolicy accept caller://",
        ),
        ([], "only config_search_path and AuthorizationPolicy accept caller://"),
    ],
)
def test_config_cannot_use_caller(confs: Path, sources: Any, message: str) -> None:
    config_requests(confs, "caller://../extra")
    with initialize_config_dir(str(confs / "conf"), authorization=policy(sources)):
        with raises((ConfigCompositionException, ValueError), match=message):
            compose("config")


# --info authorization


def _info(
    confs: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
    *args: str,
    authorization: Any = None,
) -> str:
    run_main(
        monkeypatch, confs, "--info=authorization", *args, authorization=authorization
    )
    return capsys.readouterr().out


def test_info_shows_every_field(
    confs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    from hydra._internal.authorization import _POLICY_FIELDS

    out = _info(confs, monkeypatch, capsys)
    for name in _POLICY_FIELDS:
        assert f"{name}: " in out
    assert f"{SOURCES}: LEGACY" in out


def test_info_shows_grants_and_their_origin(
    confs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    from hydra._internal import authorization

    monkeypatch.setattr(
        authorization._OFFICIAL_PLUGINS, "expand", lambda: (CORE_PLUGIN,)
    )
    checked = AuthorizationPolicy(
        allowed_search_path_entries=["pkg://granted"],
        allowed_plugins=[],
        execution_whitelist=UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
        authorize_from_overrides=True,
    )
    out = _info(
        confs,
        monkeypatch,
        capsys,
        f"--config-dir={confs / 'extra'}",
        authorization=checked,
    )
    assert "'pkg://granted' (policy)" in out
    assert f"{shown(confs / 'extra')} (command line)" in out
    assert f"'{CORE_PLUGIN}' (default)" in out
    assert "execution_whitelist: UNSAFE_DISABLE_AUTHORIZATION_CHECKS" in out
    assert "authorize_from_overrides: True" in out


def test_info_works_when_the_config_is_refused(
    confs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    config_requests(confs, confs / "extra")
    out = _info(confs, monkeypatch, capsys, authorization=policy([]))
    assert f"{SOURCES}: checked" in out


# Completion


def _complete(confs: Path, line: str, *, sources: str = "None") -> Any:
    app = confs / "app.py"
    app.write_text(
        dedent(f"""
        import hydra
        from hydra.authorization import AuthorizationPolicy

        policy = AuthorizationPolicy(
            allowed_search_path_entries={sources}, authorize_from_overrides=True
        )

        @hydra.main(config_path="conf", config_name="config", authorization=policy)
        def app(cfg): ...

        app()
        """)
    )
    env = {**os.environ, "COMP_LINE": f"python app.py {line}", "PYTHONPATH": ""}
    env["PYTHONPATH"] = os.pathsep.join([str(confs), *filter(None, sys.path)])
    # Without the warning filters of run_python_script().
    return run_process([sys.executable, str(app), "-sc", "query=bash"], env=env)


@mark.parametrize(
    ("sources", "spelling"),
    [
        ("None", "pkg://source_pkg"),
        ("['pkg://source_pkg']", "pkg://source_pkg"),
        ("['pkg://source_pkg']", "pkg\\://source_pkg"),
    ],
)
def test_completion_does_not_import_a_typed_package(
    confs: Path, sources: str, spelling: str
) -> None:
    marker = confs / "imported"
    (confs / "source_pkg" / "__init__.py").write_text(
        f"open({str(marker)!r}, 'w').close()\n"
    )
    out, err = _complete(confs, f"hydra.searchpath=[{spelling}] x", sources=sources)
    assert not marker.exists()
    assert err == ""
    assert out == "x="


def test_completion_uses_a_typed_folder_silently(confs: Path) -> None:
    out, err = _complete(confs, f"hydra.searchpath=[{text(confs / 'extra')}] +grp=")
    assert (out, err) == ("+grp=opt", "")


@mark.parametrize("line", ["--authorize-plugin a,,b x", "--config-dir", "--version x"])
def test_completion_of_an_invalid_command_is_silent(confs: Path, line: str) -> None:
    assert _complete(confs, line) == ("", "")


def test_completion_does_not_warn_about_a_source_in_the_config(confs: Path) -> None:
    config_requests(confs, confs / "extra")
    assert _complete(confs, "+grp=") == ("+grp=opt", "")


def test_search_path_plugin_sources_need_no_grant(confs: Path) -> None:
    from hydra.core.plugins import Plugins
    from hydra.plugins.search_path_plugin import SearchPathPlugin

    (confs / "org" / "hydra" / "env").mkdir(parents=True)
    env = confs / "org" / "hydra" / "env" / "default.yaml"
    env.write_text("# @package _global_\norg: true\n")

    class OrgPlugin(SearchPathPlugin):
        def manipulate_search_path(self, search_path: Any) -> None:
            search_path.prepend("org", uri(confs / "org"))

    with AuthorizationPolicy(
        allowed_search_path_entries=[],
        allowed_plugins=[],
        authorize_from_overrides=False,
    ):
        Plugins.instance().register(OrgPlugin)
        with initialize_config_dir(str(confs / "conf")):
            assert compose("config").org is True
            config_requests(confs, confs / "extra")
            with raises(
                ConfigCompositionException, match="from hydra.searchpath in a config"
            ):
                compose("config")


def test_advice_has_no_broken_python_for_a_long_source() -> None:
    long = "file:///" + "a" * 201
    advice = _source_advice({long: set()}, None)
    assert "  AuthorizationPolicy(allowed_search_path_entries=[...])\n" in advice
    assert "--config-dir" not in advice


@mark.parametrize(
    "folder, expected",
    [
        (r"c:\conf", r"c:\conf"),
        (r"c:\my conf\RUNNER~1", '"c:\\my conf\\RUNNER~1"'),
        (r"\\server\share", r"\\server\share"),
        *[(f"c:\\a{c}b", None) for c in "&|<>^%!;$`'(){}@,\"\n"],
    ],
)
def test_windows_advice_only_shows_folders_that_are_safe_in_a_shell(
    monkeypatch: Any, folder: str, expected: str | None
) -> None:
    monkeypatch.setattr("hydra._internal.authorization.os", SimpleNamespace(name="nt"))
    assert _shell_argument(folder) == expected
