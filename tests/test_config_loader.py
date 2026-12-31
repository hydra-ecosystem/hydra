# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import copy
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from textwrap import dedent
from typing import Any, cast

from omegaconf import MISSING, DictConfig, OmegaConf, ValidationError, open_dict
from omegaconf.errors import InterpolationResolutionError
from pytest import fixture, mark, param, raises

from hydra import __version__, version
from hydra._internal.config_loader_impl import ConfigLoaderImpl
from hydra._internal.utils import create_config_search_path
from hydra.core.config_store import ConfigStore, ConfigStoreWithProvider
from hydra.core.override_parser.overrides_parser import OverridesParser
from hydra.core.singleton import Singleton
from hydra.core.utils import env_override, setup_globals
from hydra.errors import (
    ConfigCompositionException,
    HydraException,
    MissingConfigException,
)
from hydra.plugins.config_source import ConfigLoadError
from hydra.test_utils.test_utils import chdir_hydra_root
from hydra.types import RunMode
from tests.instantiate import UserGroup

chdir_hydra_root()


@dataclass
class MySQLConfig:
    driver: str = MISSING
    host: str = MISSING
    port: int = MISSING
    user: str = MISSING
    password: str = MISSING


@dataclass
class TopLevelConfig:
    normal_yaml_config: bool = MISSING
    db: MySQLConfig = field(default_factory=MySQLConfig)


@mark.parametrize(
    "path",
    [
        param("file://hydra/test_utils/configs", id="file"),
        param("pkg://hydra.test_utils.configs", id="pkg"),
    ],
)
class TestConfigLoader:
    def test_load_configuration(self, path: str) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        cfg = config_loader.load_configuration(
            config_name="config.yaml",
            overrides=["+abc=123"],
            run_mode=RunMode.RUN,
        )
        with open_dict(cfg):
            del cfg["hydra"]
        assert cfg == {"normal_yaml_config": True, "abc": 123}

    def test_load_configuration_sets_current_version_base(
        self, path: str, hydra_restore_singletons: Any
    ) -> None:
        Singleton._instances.pop(version.VersionBase, None)
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        cfg = config_loader.load_configuration(
            config_name="config.yaml",
            overrides=[],
            run_mode=RunMode.RUN,
        )
        assert cfg.hydra.runtime.version_base == version._get_version(__version__)

    def test_load_with_missing_default(self, path: str) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        with raises(MissingConfigException):
            config_loader.load_configuration(
                config_name="missing-default.yaml", overrides=[], run_mode=RunMode.RUN
            )

    def test_load_with_optional_default(self, path: str) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        cfg = config_loader.load_configuration(
            config_name="optional-default.yaml", overrides=[], run_mode=RunMode.RUN
        )
        with open_dict(cfg):
            del cfg["hydra"]
        assert cfg == {"foo": 10}

    @mark.parametrize(
        "overrides,expected",
        [
            param(
                [],
                {"pkg1": {"group1_option1": True}, "pkg2": {"group1_option1": True}},
                id="baseline",
            ),
            param(
                ["+group1@pkg3=option1"],
                {
                    "pkg1": {"group1_option1": True},
                    "pkg2": {"group1_option1": True},
                    "pkg3": {"group1_option1": True},
                },
                id="append",
            ),
            param(
                ["~group1@pkg1"],
                {"pkg2": {"group1_option1": True}},
                id="delete_package",
            ),
        ],
    )
    def test_override_compose_two_package_one_group(
        self, path: str, overrides: list[str], expected: Any
    ) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(f"{path}/package_tests")
        )
        cfg = config_loader.load_configuration(
            config_name="two_packages_one_group",
            overrides=overrides,
            run_mode=RunMode.RUN,
        )
        with open_dict(cfg):
            del cfg["hydra"]
        assert cfg == expected

    def test_load_adding_group_not_in_default(self, path: str) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        cfg = config_loader.load_configuration(
            config_name="optional-default.yaml",
            overrides=["+group2=file1"],
            run_mode=RunMode.RUN,
        )
        with open_dict(cfg):
            del cfg["hydra"]
        assert cfg == {"foo": 10, "bar": 100}

    def test_change_run_dir_with_override(self, path: str) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        cfg = config_loader.load_configuration(
            config_name="overriding_run_dir.yaml",
            overrides=["hydra.run.dir=abc"],
            run_mode=RunMode.RUN,
        )
        assert cfg.hydra.run.dir == "abc"

    def test_change_run_dir_with_config(self, path: str) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        cfg = config_loader.load_configuration(
            config_name="overriding_run_dir.yaml",
            overrides=[],
            run_mode=RunMode.RUN,
        )
        assert cfg.hydra.run.dir == "cde"

    def test_load_strict(self, path: str) -> None:
        """
        Ensure that in strict mode we can override only things that are already in the config
        :return:
        """
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        # Test that overriding existing things works in strict mode
        cfg = config_loader.load_configuration(
            config_name="compose.yaml",
            overrides=["foo=ZZZ"],
            run_mode=RunMode.RUN,
        )
        with open_dict(cfg):
            del cfg["hydra"]
        assert cfg == {"foo": "ZZZ", "bar": 100}

        # Test that accessing a key that is not there will fail
        with raises(AttributeError):
            # noinspection PyStatementEffect
            cfg.not_here

        # Test that bad overrides triggers the KeyError
        with raises(HydraException):
            config_loader.load_configuration(
                config_name="compose.yaml",
                overrides=["f00=ZZZ"],
                run_mode=RunMode.RUN,
            )

    def test_load_yml_file(self, path: str, hydra_restore_singletons: Any) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        with raises(
            ConfigLoadError,
            match=re.escape(
                "Unsupported config file extension '.yml'. "
                "Hydra config files must use the '.yaml' extension."
            ),
        ):
            config_loader.load_configuration(
                config_name="config.yml",
                overrides=[],
                run_mode=RunMode.RUN,
            )

    def test_override_with_equals(self, path: str) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        cfg = config_loader.load_configuration(
            config_name="config",
            overrides=["+abc='cde=12'"],
            run_mode=RunMode.RUN,
        )
        with open_dict(cfg):
            del cfg["hydra"]
        assert cfg == OmegaConf.create({"normal_yaml_config": True, "abc": "cde=12"})

    def test_compose_file_with_dot(self, path: str) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        cfg = config_loader.load_configuration(
            config_name="compose.yaml",
            overrides=["group1=abc.cde"],
            run_mode=RunMode.RUN,
        )
        with open_dict(cfg):
            del cfg["hydra"]
        assert cfg == {"abc=cde": None, "bar": 100}

    def test_load_config_with_schema(
        self, hydra_restore_singletons: Any, path: str
    ) -> None:
        ConfigStore.instance().store(
            name="config_with_schema", node=TopLevelConfig, provider="this_test"
        )
        ConfigStore.instance().store(
            group="db", name="base_mysql", node=MySQLConfig, provider="this_test"
        )

        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )

        cfg = config_loader.load_configuration(
            config_name="config",
            overrides=["+db=validated_mysql"],
            run_mode=RunMode.RUN,
        )

        with open_dict(cfg):
            del cfg["hydra"]
        assert cfg == {
            "normal_yaml_config": True,
            "db": {
                "driver": "mysql",
                "host": "???",
                "port": "???",
                "user": "omry",
                "password": "secret",
            },
        }

        # verify illegal modification is rejected at runtime
        with raises(ValidationError):
            cfg.db.port = "fail"

        # verify illegal override is rejected during load
        with raises(HydraException):
            config_loader.load_configuration(
                config_name="db/mysql", overrides=["db.port=fail"], run_mode=RunMode.RUN
            )

    def test_config_store_schema_is_not_automatically_matched(
        self, hydra_restore_singletons: Any, path: str
    ) -> None:
        with ConfigStoreWithProvider("this_test") as cs:
            cs.store(name="config", node=TopLevelConfig)
            cs.store(group="db", name="mysql", node=MySQLConfig, package="db")

        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )

        cfg = config_loader.load_configuration(
            config_name="config",
            overrides=["+db=mysql"],
            run_mode=RunMode.RUN,
        )

        with open_dict(cfg):
            del cfg["hydra"]
        assert cfg == {
            "normal_yaml_config": True,
            "db": {
                "driver": "mysql",
                "user": "omry",
                "password": "secret",
            },
        }

    def test_load_config_with_validation_error(
        self, hydra_restore_singletons: Any, path: str
    ) -> None:
        ConfigStore.instance().store(
            name="base_mysql", node=MySQLConfig, provider="this_test"
        )
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )

        msg = dedent("""\
            In 'schema_validation_error': ValidationError raised while composing config:
            Value 'not_an_int'( of type 'str')? could not be converted to Integer
                full_key: port
                object_type=MySQLConfig""")
        with raises(ConfigCompositionException, match=msg):
            config_loader.load_configuration(
                config_name="schema_validation_error",
                overrides=[],
                run_mode=RunMode.RUN,
            )

    def test_load_config_with_key_error(
        self, hydra_restore_singletons: Any, path: str
    ) -> None:
        ConfigStore.instance().store(
            name="base_mysql", node=MySQLConfig, provider="this_test"
        )
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )

        msg = dedent("""\
            In 'schema_key_error': ConfigKeyError raised while composing config:
            Key 'foo' not in 'MySQLConfig'
                full_key: foo
                object_type=MySQLConfig""")
        with raises(ConfigCompositionException, match=re.escape(msg)):
            config_loader.load_configuration(
                config_name="schema_key_error",
                overrides=[],
                run_mode=RunMode.RUN,
            )

    def test_assign_null(self, hydra_restore_singletons: Any, path: str) -> None:
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        cfg = config_loader.load_configuration(
            config_name="config.yaml", overrides=["+abc=null"], run_mode=RunMode.RUN
        )
        with open_dict(cfg):
            del cfg["hydra"]
        assert cfg == {"normal_yaml_config": True, "abc": None}

    def test_sweep_config_cache(
        self, hydra_restore_singletons: Any, path: str, monkeypatch: Any
    ) -> None:
        setup_globals()

        # pseudorandom resolvers with/without value caching
        pseudorandom_values = iter(["1st", "2nd", "3rd", "4th"])
        OmegaConf.register_resolver(
            "cached", lambda: next(pseudorandom_values), use_cache=True, replace=True
        )
        OmegaConf.register_resolver(
            "uncached", lambda: next(pseudorandom_values), use_cache=False, replace=True
        )

        monkeypatch.setenv("TEST_ENV", "test_env")

        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path(path)
        )
        master_cfg = config_loader.load_configuration(
            config_name="config.yaml",
            overrides=[
                "+time=${now:%H-%M-%S}",
                "+test_env=${oc.env:TEST_ENV}",
                "+test_cached=${cached:}",
                "+test_uncached=${uncached:}",
            ],
            run_mode=RunMode.RUN,
        )

        # trigger resolution by type assertion
        assert type(master_cfg.time) is str
        assert type(master_cfg.test_env) is str
        assert type(master_cfg.test_cached) is str  # "1st"
        assert type(master_cfg.test_uncached) is str  # "2nd"

        master_cfg_cache = OmegaConf.get_cache(master_cfg)
        assert "now" in master_cfg_cache.keys()
        # oc.env is not cached as of OmegaConf 2.1
        assert "oc.env" not in master_cfg_cache.keys()
        assert master_cfg.test_env == "test_env"
        assert "cached" in master_cfg_cache.keys()
        assert master_cfg.test_cached == "1st"  # use cached value
        assert "uncached" not in master_cfg_cache.keys()
        assert master_cfg.test_uncached == "3rd"  # use `next` value

        sweep_cfg = config_loader.load_sweep_config(
            master_config=master_cfg,
            sweep_overrides=[
                "+time=${now:%H-%M-%S}",
                "+test_env=${oc.env:TEST_ENV}",
                "+test_cached=${cached:}",
                "+test_uncached=${uncached:}",
            ],
        )

        sweep_cfg_cache = OmegaConf.get_cache(sweep_cfg)
        assert len(sweep_cfg_cache.keys()) == 2  # "now", and "cached"
        assert "now" in sweep_cfg_cache.keys()
        assert "oc.env" not in sweep_cfg_cache.keys()
        assert "cached" in sweep_cfg_cache.keys()
        assert "uncached" not in sweep_cfg_cache.keys()
        assert sweep_cfg_cache["now"] == master_cfg_cache["now"]
        assert sweep_cfg_cache["cached"] == master_cfg_cache["cached"]
        monkeypatch.setenv("TEST_ENV", "test_env2")
        assert sweep_cfg.test_env == "test_env2"
        assert master_cfg.test_cached == "1st"  # use cached value
        assert master_cfg.test_uncached == "4th"  # use `next` value


def test_defaults_not_list_exception() -> None:
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("hydra/test_utils/configs")
    )
    with raises(
        ConfigCompositionException,
        match="Invalid defaults list in 'defaults_not_list.yaml', defaults must be a list",
    ):
        config_loader.load_configuration(
            config_name="defaults_not_list.yaml",
            overrides=[],
            run_mode=RunMode.RUN,
        )


def test_config_store_defaults_list_error_provenance(
    hydra_restore_singletons: Any,
) -> None:
    cs = ConfigStore.instance()
    cs.store(name="provenance_missing", node={"defaults": [{"db": "???"}]})
    cs.store(group="db", name="first", node={})
    cs.store(group="db", name="second", node={})
    cs.store(name="provenance_nested", node={"defaults": [{"db": "second"}]})
    cs.store(
        name="provenance_conflict",
        node={"defaults": [{"db": "first"}, "provenance_nested"]},
    )
    cs.store(name="provenance_invalid", node={"defaults": {"db": "first"}})
    config_loader = ConfigLoaderImpl(config_search_path=create_config_search_path(None))

    with raises(ConfigCompositionException, match="In 'provenance_missing':") as e:
        config_loader.load_configuration(
            config_name="provenance_missing", overrides=[], run_mode=RunMode.RUN
        )
    assert "You must specify 'db'" in str(e.value)

    with raises(ConfigCompositionException, match="Multiple values for db") as e:
        config_loader.load_configuration(
            config_name="provenance_conflict", overrides=[], run_mode=RunMode.RUN
        )
    assert "'second' from 'provenance_nested'" in str(e.value)
    assert "'first' from 'provenance_conflict'" in str(e.value)

    with raises(ConfigCompositionException, match="provenance_invalid") as e:
        config_loader.load_configuration(
            config_name="provenance_invalid", overrides=[], run_mode=RunMode.RUN
        )
    assert "defaults must be a list (got mapping)" in str(e.value)


def test_override_hydra_config_value_from_config_file() -> None:
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("hydra/test_utils/configs")
    )

    cfg = config_loader.load_configuration(
        config_name="overriding_output_dir.yaml",
        overrides=[],
        run_mode=RunMode.RUN,
    )
    assert cfg.hydra.run.dir == "foo"


def test_list_groups() -> None:
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path(
            "examples/jupyter_notebooks/cloud_app/conf"
        )
    )
    groups = config_loader.list_groups("")
    assert sorted(groups) == [
        "application",
        "cloud_provider",
        "db",
        "environment",
        "hydra",
    ]

    assert sorted(config_loader.list_groups("hydra")) == [
        "env",
        "help",
        "hydra_help",
        "hydra_logging",
        "job_logging",
        "launcher",
        "output",
        "sweeper",
    ]


def test_load_schema_as_config(hydra_restore_singletons: Any) -> None:
    """
    Load structured config as a configuration
    """
    ConfigStore.instance().store(
        name="config", node=TopLevelConfig, provider="this_test"
    )

    ConfigStore.instance().store(
        name="db/mysql", node=MySQLConfig, provider="this_test"
    )

    config_loader = ConfigLoaderImpl(config_search_path=create_config_search_path(None))
    cfg = config_loader.load_configuration(
        config_name="config", overrides=[], run_mode=RunMode.RUN
    )

    with open_dict(cfg):
        del cfg["hydra"]
    assert cfg == {
        "normal_yaml_config": "???",
        "db": {
            "driver": MISSING,
            "host": MISSING,
            "port": MISSING,
            "user": MISSING,
            "password": MISSING,
        },
    }


@dataclass
class Plugin:
    name: str = MISSING
    params: Any = MISSING


@dataclass
class ConcretePlugin(Plugin):
    name: str = "foobar_plugin"

    @dataclass
    class FoobarParams:
        foo: int = 10

    params: FoobarParams = field(default_factory=FoobarParams)


@dataclass
# A plugin that does not extend the parent Plugin class
class InvalidPlugin:
    name: str = "invalid_plugin"


@dataclass
class Config:
    plugin: Plugin = field(default_factory=Plugin)


def test_overlapping_schemas(hydra_restore_singletons: Any) -> None:
    cs = ConfigStore.instance()
    cs.store(name="config", node=Config)
    cs.store(group="plugin", name="concrete", node=ConcretePlugin)

    config_loader = ConfigLoaderImpl(config_search_path=create_config_search_path(None))
    cfg = config_loader.load_configuration(
        config_name="config", overrides=[], run_mode=RunMode.RUN
    )
    with open_dict(cfg):
        del cfg["hydra"]

    assert cfg == {"plugin": {"name": "???", "params": "???"}}
    assert OmegaConf.get_type(cfg.plugin) == Plugin

    cfg = config_loader.load_configuration(
        config_name="config", overrides=["+plugin=concrete"], run_mode=RunMode.RUN
    )
    with open_dict(cfg):
        del cfg["hydra"]

    assert cfg == {"plugin": {"name": "foobar_plugin", "params": {"foo": 10}}}
    assert OmegaConf.get_type(cfg.plugin) == ConcretePlugin
    assert OmegaConf.get_type(cfg.plugin.params) == ConcretePlugin.FoobarParams
    with raises(ValidationError):
        cfg.plugin = 10


def test_invalid_plugin_merge(hydra_restore_singletons: Any) -> Any:
    cs = ConfigStore.instance()
    cs.store(name="config", node=Config)
    cs.store(group="plugin", name="invalid", node=InvalidPlugin)

    cl = ConfigLoaderImpl(config_search_path=create_config_search_path(None))
    with raises(HydraException):
        cl.load_configuration(
            config_name="config", overrides=["plugin=invalid"], run_mode=RunMode.RUN
        )


def test_job_env_copy() -> None:
    config_loader = ConfigLoaderImpl(config_search_path=create_config_search_path(None))
    with env_override({"zonk": "123456"}):
        cfg = config_loader.load_configuration(
            config_name=None,
            overrides=["hydra.job.env_copy=[zonk]"],
            run_mode=RunMode.RUN,
        )
        assert cfg.hydra.job.env_set == {"zonk": "123456"}


@mark.parametrize(
    "overrides,expected",
    [
        (
            [],
            {
                "optimizer": {"type": "adam", "lr": 0.1, "beta": 0.01},
                "dataset": {"name": "imagenet", "path": "/datasets/imagenet"},
                "adam_imagenet": True,
            },
        ),
        (
            ["optimizer=nesterov"],
            {
                "optimizer": {"type": "nesterov", "lr": 0.001},
                "dataset": {"name": "imagenet", "path": "/datasets/imagenet"},
                "nesterov_imagenet": True,
            },
        ),
    ],
)
def test_complex_defaults(overrides: Any, expected: Any) -> None:
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path(
            "tests/test_apps/sweep_complex_defaults/conf"
        )
    )

    cfg = config_loader.load_configuration(
        config_name="config", overrides=overrides, run_mode=RunMode.RUN
    )
    with open_dict(cfg):
        del cfg["hydra"]
    assert cfg == expected


@mark.parametrize(
    "input_cfg,overrides,expected",
    [
        # append
        param(
            {},
            ["x=10"],
            raises(
                HydraException,
                match=re.escape(
                    "Could not override 'x'.\nTo append to your config use +x=10"
                ),
            ),
            id="append:error:no_match",
        ),
        param({}, ["+x=10"], {"x": 10}, id="append"),
        param({}, ["+x=[1,2,3]"], {"x": [1, 2, 3]}, id="append:list"),
        param({}, ["+x={}"], {"x": {}}, id="append:dict:empty"),
        param({}, ["+x={a:1}"], {"x": {"a": 1}}, id="append:dict"),
        param({}, ["+x={a:1,b:2}"], {"x": {"a": 1, "b": 2}}, id="append:dict"),
        param({}, ["+x={a:10,b:20}"], {"x": {"a": 10, "b": 20}}, id="append:dict"),
        param(
            {"x": 20},
            ["+x=10"],
            raises(
                HydraException,
                match=re.escape(
                    "Could not append to config. An item is already at 'x'"
                ),
            ),
            id="append:error:already_there",
        ),
        # override
        param({"x": 20}, ["x=10"], {"x": 10}, id="override"),
        param({"x": 20}, ["x=10"], {"x": 10}, id="override"),
        param({"x": None}, ["x=[1,2,3]"], {"x": [1, 2, 3]}, id="override:list"),
        param({"x": 20}, ["x=null"], {"x": None}, id="override_with_null"),
        param({"x": {"a": 10}}, ["x={a:20}"], {"x": {"a": 20}}, id="merge_dict"),
        param(
            {"x": {"a": 10, "b": None}},
            ["x={b:20}"],
            {"x": {"a": 10, "b": 20}},
            id="merge_dict",
        ),
        param(
            {"x": {"a": 10}},
            ["+x={b:20}"],
            {"x": {"a": 10, "b": 20}},
            id="merge_dict",
        ),
        param(
            UserGroup,
            ["name=agents", "users=[]"],
            {"name": "agents", "users": []},
            id="merge_list",
        ),
        param(
            UserGroup,
            ["name=agents", "users=[{}]"],
            {"name": "agents", "users": [{"name": MISSING, "age": MISSING}]},
            id="merge_list",
        ),
        param(
            UserGroup,
            ["name=agents", "users=[{name:bond,age:7}]"],
            {"name": "agents", "users": [{"name": "bond", "age": 7}]},
            id="merge_list",
        ),
        param(
            UserGroup,
            ["name=agents", "users=[{name:bond,age:nope}]"],
            raises(
                ConfigCompositionException,
                match=re.escape("Error merging override users=[{name:bond,age:nope}]"),
            ),
            id="merge_list",
        ),
        # delete
        param({"x": 20}, ["~x"], {}, id="delete"),
        param({"x": 20}, ["~x=20"], {}, id="delete_strict"),
        param({"x": {"y": 10}}, ["~x"], {}, id="delete"),
        param({"x": {"y": 10}}, ["~x.y"], {"x": {}}, id="delete"),
        param({"x": {"y": 10}}, ["~x.y=10"], {"x": {}}, id="delete_strict"),
        param({"x": 20}, ["~x"], {}, id="delete"),
        param({"x": 20}, ["~x=20"], {}, id="delete_strict"),
        param({"x": {"y": 10}}, ["~x"], {}, id="delete"),
        param({"x": {"y": 10}}, ["~x.y"], {"x": {}}, id="delete"),
        param({"x": {"y": 10}}, ["~x.y=10"], {"x": {}}, id="delete_strict"),
        param({"x": [1, 2, 3]}, ["~x"], {}, id="delete:list"),
        param({"x": [1, 2, 3]}, ["~x=[1,2,3]"], {}, id="delete:list"),
        param({"x": [1, 2, 3]}, ["~x.0"], {"x": [2, 3]}, id="delete:list_item"),
        param({"x": [1, 2, 3]}, ["~x.1"], {"x": [1, 3]}, id="delete:list_item_middle"),
        param({"x": [None, 1]}, ["~x.0"], {"x": [1]}, id="delete:list_item_null"),
        param(
            {"x": [None, 1]},
            ["~x.0=null"],
            {"x": [1]},
            id="delete:list_item_null_strict",
        ),
        param({"x": [MISSING, 1]}, ["~x.0"], {"x": [1]}, id="delete:list_item_missing"),
        param(
            {"x": [MISSING, 1]},
            ["~x.0=???"],
            {"x": [1]},
            id="delete:list_item_missing_strict",
        ),
        param({"x": None}, ["~x"], {}, id="delete:null"),
        param({"x": {"y": None}}, ["~x.y"], {"x": {}}, id="delete:null_nested"),
        param({"x": None}, ["~x=null"], {}, id="delete:null_strict"),
        param({"x": MISSING}, ["~x=???"], {}, id="delete:missing_strict"),
        param({"x": MISSING}, ["~x"], {}, id="delete:missing"),
        param({"x": {"y": MISSING}}, ["~x.y"], {"x": {}}, id="delete:missing_nested"),
        param(
            {"x": 20},
            ["~z"],
            raises(
                HydraException,
                match=re.escape("Could not delete from config. 'z' does not exist."),
            ),
            id="delete_error_key",
        ),
        param(
            {"x": MISSING},
            ["~x.y"],
            raises(
                HydraException,
                match=re.escape("Could not delete from config. 'x.y' does not exist."),
            ),
            id="delete_error_missing_parent",
        ),
        param(
            {"x": None},
            ["~x.y"],
            raises(
                HydraException,
                match=re.escape("Could not delete from config. 'x.y' does not exist."),
            ),
            id="delete_error_null_parent",
        ),
        param(
            {"x": 20},
            ["~x=10"],
            raises(
                HydraException,
                match=re.escape(
                    "Could not delete from config. The value of 'x' is 20 and not 10."
                ),
            ),
            id="delete_error_value",
        ),
        param(
            {"x": 20},
            ["~x=null"],
            raises(
                HydraException,
                match=re.escape(
                    "Could not delete from config. The value of 'x' is 20 and not None."
                ),
            ),
            id="delete_error_value_null",
        ),
        param(
            {"x": 20},
            ["foo@bar=10"],
            raises(
                HydraException,
                match=re.escape(
                    "Override foo@bar=10 looks like a config group override, but config"
                    " group 'foo' does not exist."
                ),
            ),
            id="config_group_missing",
        ),
    ],
)
def test_apply_overrides_to_config(
    input_cfg: Any, overrides: list[str], expected: Any
) -> None:
    cfg = cast(DictConfig, OmegaConf.create(input_cfg))
    OmegaConf.set_struct(cfg, True)
    parser = OverridesParser.create()
    parsed = parser.parse_overrides(overrides=overrides)

    if isinstance(expected, dict):
        ConfigLoaderImpl._apply_overrides_to_config(overrides=parsed, cfg=cfg)
        assert cfg == expected
    else:
        with expected:
            ConfigLoaderImpl._apply_overrides_to_config(overrides=parsed, cfg=cfg)


@mark.parametrize(
    "config,overrides,expected",
    [
        param(
            "config",
            [],
            {"optimizer": {"type": "nesterov", "lr": 0.001}},
            id="default_choice",
        ),
        param(
            "config",
            ["optimizer=adam"],
            {"optimizer": {"type": "adam", "lr": 0.1, "beta": 0.01}},
            id="default_change",
        ),
        param(
            "config",
            ["optimizer={type:nesterov2,lr:1}"],
            {"optimizer": {"type": "nesterov2", "lr": 1}},
            id="dict_merge",
        ),
        param(
            "config",
            ["+optimizer={foo:10}"],
            {"optimizer": {"type": "nesterov", "lr": 0.001, "foo": 10}},
            id="dict_merge_append",
        ),
        param(
            # need to unset optimizer config group first, otherwise they get merged
            "missing_default",
            ["~optimizer", "+optimizer={type:super,good:true,fast:true}"],
            {"optimizer": {"type": "super", "good": True, "fast": True}},
            id="dict_replace_default",
        ),
    ],
)
def test_overriding_with_dict(config: str, overrides: Any, expected: Any) -> None:
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path(
            "tests/test_apps/app_with_cfg_groups/conf"
        ),
    )

    cfg = config_loader.load_configuration(
        config_name=config, overrides=overrides, run_mode=RunMode.RUN
    )
    with open_dict(cfg):
        del cfg["hydra"]
    assert cfg == expected


@mark.parametrize(
    ("config", "overrides", "expected_choices"),
    [
        param(
            "config",
            [],
            {
                "optimizer": "nesterov",
                "hydra/env": "default",
                "hydra/callbacks": None,
                "hydra/hydra_help": "default",
                "hydra/help": "default",
                "hydra/output": "default",
                "hydra/sweeper": "basic",
                "hydra/launcher": "basic",
                "hydra/job_logging": "default",
                "hydra/hydra_logging": "default",
            },
            id="test_choices",
        ),
        param(
            "config",
            ["optimizer=adam"],
            {
                "optimizer": "adam",
                "hydra/env": "default",
                "hydra/callbacks": None,
                "hydra/hydra_help": "default",
                "hydra/help": "default",
                "hydra/output": "default",
                "hydra/sweeper": "basic",
                "hydra/launcher": "basic",
                "hydra/job_logging": "default",
                "hydra/hydra_logging": "default",
            },
            id="test_choices:override",
        ),
    ],
)
def test_hydra_choices(config: str, overrides: Any, expected_choices: Any) -> None:
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path(
            "tests/test_apps/app_with_cfg_groups/conf"
        ),
    )

    cfg = config_loader.load_configuration(
        config_name=config, overrides=overrides, run_mode=RunMode.RUN
    )
    assert cfg.hydra.runtime.choices == expected_choices


def test_hydra_override_dirname_resolver_defaults(
    hydra_restore_singletons: Any,
) -> None:
    setup_globals()
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("hydra/test_utils/configs")
    )

    cfg = config_loader.load_configuration(
        config_name="config.yaml",
        overrides=["+b=2", "+a=1"],
        run_mode=RunMode.RUN,
    )
    with open_dict(cfg.hydra.sweep):
        cfg.hydra.sweep.subdir = "${hydra_override_dirname:}"

    assert OmegaConf.select(cfg, "hydra.sweep.subdir") == "+a=1,+b=2"


def test_hydra_override_dirname_resolver_options(
    hydra_restore_singletons: Any,
) -> None:
    setup_globals()
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("hydra/test_utils/configs")
    )

    cfg = config_loader.load_configuration(
        config_name="config.yaml",
        overrides=["+b=2", "+a=1", "+seed=123"],
        run_mode=RunMode.RUN,
    )
    with open_dict(cfg.hydra.sweep):
        cfg.hydra.sweep.subdir = (
            "${hydra_override_dirname:{kv_sep: '-', item_sep: '/', "
            "exclude_keys: [seed]}}"
        )

    assert OmegaConf.select(cfg, "hydra.sweep.subdir") == "+a-1/+b-2"


@mark.parametrize(
    ("options", "expected_error"),
    [
        param("{kv_sep: 1}", "hydra_override_dirname kv_sep must be a string"),
        param("{item_sep: 1}", "hydra_override_dirname item_sep must be a string"),
        param(
            "{exclude_keys: seed}",
            "hydra_override_dirname exclude_keys must be a list",
        ),
        param(
            "{exclude_keys: [seed, 1]}",
            "hydra_override_dirname exclude_keys must contain strings",
        ),
        param(
            "{element_resolver: 1}",
            "hydra_override_dirname element_resolver must be a string",
        ),
    ],
)
def test_hydra_override_dirname_resolver_validates_options(
    hydra_restore_singletons: Any, options: str, expected_error: str
) -> None:
    setup_globals()
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("hydra/test_utils/configs")
    )

    cfg = config_loader.load_configuration(
        config_name="config.yaml",
        overrides=["+a=1"],
        run_mode=RunMode.RUN,
    )
    with open_dict(cfg.hydra.sweep):
        cfg.hydra.sweep.subdir = f"${{hydra_override_dirname:{options}}}"

    with raises(InterpolationResolutionError, match=re.escape(expected_error)):
        OmegaConf.select(cfg, "hydra.sweep.subdir")


def test_hydra_override_dirname_resolver_options_from_config_node(
    hydra_restore_singletons: Any,
) -> None:
    setup_globals()
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("hydra/test_utils/configs")
    )

    cfg = config_loader.load_configuration(
        config_name="config.yaml",
        overrides=["+b=2", "+a=1", "+seed=123"],
        run_mode=RunMode.RUN,
    )
    with open_dict(cfg.hydra.sweep):
        cfg.hydra.sweep.override_dirname_options = {
            "kv_sep": "-",
            "item_sep": "/",
            "exclude_keys": ["seed"],
        }
        cfg.hydra.sweep.subdir = (
            "${hydra_override_dirname:${hydra.sweep.override_dirname_options}}"
        )

    assert OmegaConf.select(cfg, "hydra.sweep.subdir") == "+a-1/+b-2"


def test_hydra_override_dirname_resolver_element_resolver(
    hydra_restore_singletons: Any,
) -> None:
    setup_globals()
    try:
        OmegaConf.register_resolver(
            "pathsafe",
            lambda value: str(value).replace("/", "_").replace("\\", "_"),
            replace=True,
        )
        config_loader = ConfigLoaderImpl(
            config_search_path=create_config_search_path("hydra/test_utils/configs")
        )

        cfg = config_loader.load_configuration(
            config_name="config.yaml",
            overrides=["+models/temporal_nets=net2", "+seed=123"],
            run_mode=RunMode.RUN,
        )
        with open_dict(cfg.hydra.sweep):
            cfg.hydra.sweep.subdir = (
                "${hydra_override_dirname:{item_sep: '/', element_resolver: pathsafe}}"
            )

        assert (
            OmegaConf.select(cfg, "hydra.sweep.subdir")
            == "+models_temporal_nets=net2/+seed=123"
        )
    finally:
        OmegaConf.clear_resolver("pathsafe")


def test_hydra_job_override_dirname_uses_resolver(
    hydra_restore_singletons: Any,
) -> None:
    setup_globals()
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("hydra/test_utils/configs")
    )

    cfg = config_loader.load_configuration(
        config_name="config.yaml",
        overrides=["+x=1"],
        run_mode=RunMode.RUN,
    )

    assert "_override_dirname" not in cfg.hydra.job
    assert cfg.hydra.job.override_dirname == "+x=1"


def test_hydra_job_override_dirname_uses_legacy_options(
    hydra_restore_singletons: Any,
) -> None:
    setup_globals()
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("hydra/test_utils/configs")
    )

    cfg = config_loader.load_configuration(
        config_name="config.yaml",
        overrides=[
            "+a-1=2",
            "+a=1",
            "+seed=123",
            "hydra.job.config.override_dirname.kv_sep=-",
            "hydra.job.config.override_dirname.item_sep=/",
            "hydra.job.config.override_dirname.exclude_keys=[seed]",
        ],
        run_mode=RunMode.RUN,
    )

    assert cfg.hydra.job.override_dirname == "+a-1-2/+a-1"


@fixture
def source_configs(tmp_path: Any) -> Any:
    (tmp_path / "extra" / "grp").mkdir(parents=True)
    (tmp_path / "extra" / "grp" / "opt.yaml").write_text("extra: 1\n")
    OmegaConf.save({"x": 1}, tmp_path / "plain.yaml")
    OmegaConf.save(
        {"hydra": {"searchpath": [str(tmp_path / "extra")]}},
        tmp_path / "requests.yaml",
    )
    return tmp_path


def _checked_sources() -> Any:
    from hydra._internal.authorization import AuthorizationPolicy, replace

    return AuthorizationPolicy(
        allowed_search_path_entries=replace([]), authorize_from_overrides=True
    )


def _load_typed(
    loader: ConfigLoaderImpl,
    config_name: str,
    overrides: list[str],
    run_mode: RunMode = RunMode.RUN,
    activate: bool = False,
) -> Any:
    """Load as the command line and compose() do for the overrides they receive."""
    return loader._load_configuration(
        config_name,
        overrides,
        run_mode,
        from_shell=True,
        validate_sweep_overrides=True,
        skip_missing_defaults=False,
        activate_config_repository=activate,
        typed_overrides=True,
    )


def test_typed_searchpath_override_authorizes_only_its_call(
    source_configs: Any,
) -> None:
    loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
    selected = f"hydra.searchpath=[{source_configs / 'extra'}]"
    with _checked_sources():
        cfg = _load_typed(loader, "plain", [selected, "+grp=opt"])
        assert cfg.grp.extra == 1
        # The next call no longer sees the source: grp is a plain value now.
        later = loader.load_configuration("plain", ["+grp=opt"], RunMode.RUN)
        assert later.grp == "opt"


@mark.parametrize(
    "case", ["config", "saved", "interpolated", "group_options", "unchecked"]
)
def test_config_derived_source_requests_cannot_grant(
    source_configs: Any, monkeypatch: Any, case: str
) -> None:
    loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
    extra = str(source_configs / "extra")
    monkeypatch.setenv("EXTRA_SOURCE", extra)

    def compose() -> Any:
        if case in ("config", "unchecked"):
            return loader.load_configuration("requests", [], RunMode.RUN)
        if case == "group_options":
            return loader.get_group_options("grp", config_name="requests")
        if case == "saved":
            saved = [f"hydra.searchpath=[{extra}]"]
            return loader.load_configuration("plain", saved, RunMode.RUN)
        return _load_typed(
            loader, "plain", ["hydra.searchpath=[${oc.env:EXTRA_SOURCE}]"]
        )

    if case == "unchecked":
        compose()
        return
    with _checked_sources():
        with raises(ConfigCompositionException, match="is not authorized"):
            compose()


def test_sweep_recomposition_reuses_invocation_selections(source_configs: Any) -> None:
    loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
    extra = source_configs / "extra"
    other = source_configs / "other"
    (other / "grp").mkdir(parents=True)
    (other / "grp" / "opt.yaml").write_text("other: 1\n")
    selected = f"hydra.searchpath=[{extra}]"

    def sweep_job(master: Any, searchpath: str | None = None) -> Any:
        if searchpath is not None:
            # Saved job config is data: a different entry there is a request.
            master = copy.deepcopy(master)
            with open_dict(master):
                master.hydra.overrides.hydra = [searchpath]
        return loader.load_sweep_config(master, ["+grp=opt"])

    with _checked_sources():
        # A typed override of the activated multirun controller selects the source.
        master = _load_typed(loader, "plain", [selected], RunMode.MULTIRUN, True)
        # A Compose call inside a job neither clears nor extends that selection.
        _load_typed(loader, "plain", [f"hydra.searchpath=[{other}]"])
        loader.load_configuration("plain", [], RunMode.RUN)
        assert sweep_job(master).grp.extra == 1
        with raises(ConfigCompositionException, match="is not authorized"):
            sweep_job(master, f"hydra.searchpath=[{other}]")
        # A new activated invocation without the selection replaces it.
        loader._load_configuration("plain", [], RunMode.RUN, True, True, False, True)
        with raises(ConfigCompositionException, match="is not authorized"):
            sweep_job(master)


def test_pkg_config_package_import_cannot_grant(
    tmp_path: Any, monkeypatch: Any, hydra_restore_singletons: Any
) -> None:
    from hydra._internal.authorization import _effective_policy
    from hydra.errors import HydraException

    package = tmp_path / "grants_on_import_pkg"
    package.mkdir()
    (package / "__init__.py").write_text(
        "from hydra._internal.authorization import AuthorizationPolicy\n"
        "AuthorizationPolicy(allowed_search_path_entries=['pkg://x']).__enter__()\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    loader = ConfigLoaderImpl(create_config_search_path("pkg://grants_on_import_pkg"))
    with (
        _checked_sources(),
        raises(HydraException, match="while Hydra is loading configuration"),
    ):
        loader.load_configuration(None, [], RunMode.RUN)
    from hydra._internal.authorization import LEGACY

    assert _effective_policy().allowed_search_path_entries is LEGACY


def test_malformed_path_is_never_an_invocation_source(source_configs: Any) -> None:
    loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
    assert not loader._is_invocation_source("pkg://bad..name")


def test_retained_selections_only_authorize_sweep_recomposition(
    source_configs: Any,
) -> None:
    loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
    selected = f"hydra.searchpath=[{source_configs / 'extra'}]"
    with _checked_sources():
        _load_typed(loader, "plain", [selected], RunMode.MULTIRUN, True)
        # requests.yaml asks for the same source from config: still a request.
        with raises(ConfigCompositionException, match="is not authorized"):
            loader.load_configuration("requests", [], RunMode.RUN)
        with raises(ConfigCompositionException, match="is not authorized"):
            loader._load_configuration(
                "requests", [], RunMode.RUN, True, True, False, True
            )


def test_malformed_searchpath_override_reaches_the_gate(source_configs: Any) -> None:
    from pytest import warns

    loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
    malformed = "hydra.searchpath=[pkg://a..b]"
    with warns(UserWarning, match="is not available"):
        loader.load_configuration("plain", [malformed], RunMode.RUN)
    with _checked_sources():
        with raises(ConfigCompositionException, match="Invalid config source"):
            loader.load_configuration("plain", [malformed], RunMode.RUN)


def test_unsafe_sources_still_refuse_malformed_text(source_configs: Any) -> None:
    from hydra._internal.authorization import AuthorizationPolicy
    from hydra.authorization import UNSAFE_DISABLE_AUTHORIZATION_CHECKS

    loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
    unsafe = AuthorizationPolicy(
        allowed_search_path_entries=UNSAFE_DISABLE_AUTHORIZATION_CHECKS
    )
    for text in (
        "pkg://a..b",
        "structured://a..b",
        "structured://foo/bar",
        "pkg://a\\\\b",
    ):
        with unsafe:
            with raises(ConfigCompositionException, match="Invalid config source"):
                loader.load_configuration(
                    "plain", [f"hydra.searchpath=[{text}]"], RunMode.RUN
                )
    with unsafe:
        extra = f"hydra.searchpath=[{source_configs / 'extra'}]"
        loader.load_configuration("plain", [extra], RunMode.RUN)


@mark.parametrize("place", ["primary_mode", "mode_override", "deleted_value"])
@mark.parametrize("checked", [True, False])
def test_resolvers_during_composition_run_under_the_guard(
    source_configs: Any, place: str, checked: bool
) -> None:
    import warnings

    from hydra._internal import authorization
    from hydra._internal.authorization import AuthorizationPolicy
    from hydra.errors import HydraException

    outcomes: list[str] = []

    def attempt(_: str = "") -> str:
        policy = AuthorizationPolicy(allowed_plugins=["x"])
        try:
            policy.__enter__()
        except HydraException:
            outcomes.append("denied")
        else:
            outcomes.append("allowed")
            policy.__exit__()
        return "RUN" if place != "deleted_value" else "v"

    config = {
        "primary_mode": {"hydra": {"mode": "${attempt:}"}},
        "mode_override": {"x": 1},
        "deleted_value": {"probe": "${attempt:}"},
    }[place]
    overrides = {
        "primary_mode": [],
        "mode_override": ["hydra.mode=${attempt:}"],
        "deleted_value": ["~probe=v"],
    }[place]
    OmegaConf.save(config, source_configs / "resolving.yaml")
    OmegaConf.register_resolver("attempt", attempt, replace=True)
    try:
        loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
        authorization._warned().clear()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with _checked_sources() if checked else nullcontext():
                if place == "deleted_value":
                    loader.load_configuration("resolving", overrides, RunMode.RUN)
                else:
                    parsed = OverridesParser.create().parse_overrides(overrides)
                    loader.get_mode("resolving", overrides, parsed)
    finally:
        OmegaConf.clear_resolver("attempt")
    assert outcomes and set(outcomes) == {"denied" if checked else "allowed"}
    warned = [w for w in caught if "while loading configuration" in str(w.message)]
    assert len(warned) == (0 if checked else 1)


def test_nested_compose_during_composition_may_not_add_sources(
    source_configs: Any,
) -> None:
    loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
    outcomes: dict[str, str] = {}

    def nested(name: str) -> str:
        try:
            loader.load_configuration(name, [], RunMode.RUN)
            outcomes[name] = "works"
        except HydraException:
            outcomes[name] = "refused"
        return "v"

    OmegaConf.save({"probe": "${nested:plain}"}, source_configs / "outer_plain.yaml")
    OmegaConf.save(
        {"probe": "${nested:requests}"}, source_configs / "outer_requests.yaml"
    )
    OmegaConf.register_resolver("nested", nested, replace=True)
    try:
        with _checked_sources():
            for outer in ("outer_plain", "outer_requests"):
                loader.load_configuration(outer, ["~probe=v"], RunMode.RUN)
    finally:
        OmegaConf.clear_resolver("nested")
    assert outcomes == {"plain": "works", "requests": "refused"}


def test_config_searchpath_resolution_runs_under_the_guard(source_configs: Any) -> None:
    from hydra._internal.authorization import AuthorizationPolicy
    from hydra.errors import HydraException

    def grant(_: str) -> str:
        with AuthorizationPolicy(allowed_plugins=["x"]):
            return str(source_configs / "extra")

    OmegaConf.register_resolver("slice7_grant", grant, replace=True)
    try:
        OmegaConf.save(
            {"hydra": {"searchpath": ["${slice7_grant:x}"]}},
            source_configs / "resolves.yaml",
        )
        loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
        # OmegaConf wraps the guard's rejection raised inside the resolver.
        with (
            _checked_sources(),
            raises(
                (HydraException, InterpolationResolutionError),
                match="while Hydra is loading configuration",
            ),
        ):
            loader.load_configuration("resolves", [], RunMode.RUN)
    finally:
        OmegaConf.clear_resolver("slice7_grant")


def test_compose_nested_in_sweep_recomposition_gets_no_retained_selection(
    source_configs: Any, monkeypatch: Any
) -> None:
    monkeypatch.setenv("SLICE7_NESTED_PROBE", "1")
    loader = ConfigLoaderImpl(create_config_search_path(str(source_configs)))
    outcomes: list[str] = []

    def nested_compose(_: str) -> str:
        try:
            loader.load_configuration("requests", [], RunMode.RUN)
            outcomes.append("allowed")
        except HydraException:
            outcomes.append("denied")
        return "SLICE7_NESTED_PROBE"  # env_copy copies an existing variable

    OmegaConf.register_resolver("slice7_nested", nested_compose, replace=True)
    try:
        OmegaConf.save(
            {
                "probe": "${slice7_nested:x}",
                "hydra": {"job": {"env_copy": ["${probe}"]}},
            },
            source_configs / "nested.yaml",
        )
        selected = f"hydra.searchpath=[{source_configs / 'extra'}]"
        with _checked_sources():
            master = _load_typed(loader, "nested", [selected], RunMode.MULTIRUN, True)
            outcomes.clear()
            loader.load_sweep_config(master, [])
    finally:
        OmegaConf.clear_resolver("slice7_nested")
    assert outcomes and set(outcomes) == {"denied"}
