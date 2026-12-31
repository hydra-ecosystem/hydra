# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
from typing import Any, cast

from omegaconf import OmegaConf
from pytest import mark, param, raises

from hydra._internal.authorization import AuthorizationPolicy
from hydra._internal.core_plugins.basic_launcher import BasicLauncher
from hydra.core.plugins import Plugins
from hydra.core.singleton import Singleton
from hydra.errors import HydraException
from hydra.test_utils.launcher_common_tests import (
    BatchedSweeperTestSuite,
    IntegrationTestSuite,
    LauncherTestSuite,
)
from hydra.types import HydraContext


@mark.parametrize("launcher_name, overrides", [("basic", [])])
class TestBasicLauncher(LauncherTestSuite):
    pass


@mark.parametrize(
    "task_launcher_cfg, extra_flags",
    [
        param(
            {},
            [
                "-m",
                "hydra/launcher=basic",
                "hydra/hydra_logging=disabled",
                "hydra/job_logging=disabled",
            ],
            id="basic_launcher_multirun",
        )
    ],
)
class TestBasicLauncherIntegration(IntegrationTestSuite):
    """
    Run this launcher through the integration test suite.
    """

    pass


@mark.parametrize(
    "launcher_name, overrides",
    [
        (
            "basic",
            [
                "hydra/sweeper=basic",
                "hydra.sweeper.max_batch_size=2",
            ],
        )
    ],
)
class TestBasicSweeperWithBatching(BatchedSweeperTestSuite): ...


class LegacyContractLauncher(BasicLauncher):
    supports_authorization_bootstrap = False


def _instantiate(launcher: type, bootstrap: Any = "capture") -> Any:
    target = f"{launcher.__module__}.{launcher.__name__}"
    context = HydraContext(
        config_loader=cast(Any, object()), callbacks=cast(Any, object())
    )
    if bootstrap != "capture":
        context.authorization_bootstrap = bootstrap
    config = OmegaConf.create({"hydra": {"launcher": {"_target_": target}}})
    return Plugins.instance().instantiate_launcher(
        hydra_context=context, task_function=lambda _: None, config=config
    )


@mark.usefixtures("hydra_restore_singletons")
@mark.parametrize(
    "policy",
    [
        param({"allowed_plugins": []}, id="checked-plugins"),
        param({"allowed_search_path_entries": []}, id="checked-sources"),
        param({"execution_whitelist": ["x.y"]}, id="checked-execution"),
        param({"legacy_plugin_discovery": False}, id="scan-disabled"),
    ],
)
def test_unsupported_launcher_refused_before_dispatch(policy: Any) -> None:
    Singleton._instances.pop(Plugins, None)
    with AuthorizationPolicy(**policy):
        Plugins.instance().register(LegacyContractLauncher)
        with raises(
            HydraException, match="LegacyContractLauncher' .* does not declare support"
        ):
            _instantiate(LegacyContractLauncher)


@mark.usefixtures("hydra_restore_singletons")
def test_legacy_policy_keeps_unsupported_launcher_contract() -> None:
    Singleton._instances.pop(Plugins, None)
    Plugins.instance().register(LegacyContractLauncher)
    assert isinstance(_instantiate(LegacyContractLauncher), LegacyContractLauncher)


@mark.usefixtures("hydra_restore_singletons")
def test_missing_or_stale_bootstrap_refused_before_dispatch() -> None:
    Singleton._instances.pop(Plugins, None)
    stale = Plugins._worker_bootstrap()
    with AuthorizationPolicy(allowed_plugins=[]):
        with raises(HydraException, match="missing the current authorization policy"):
            _instantiate(BasicLauncher, bootstrap=None)
        with raises(HydraException, match="missing the current authorization policy"):
            _instantiate(BasicLauncher, bootstrap=stale)
        assert isinstance(_instantiate(BasicLauncher), BasicLauncher)
