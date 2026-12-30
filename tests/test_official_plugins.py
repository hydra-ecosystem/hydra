# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""Hydra's own plugins are allowed by default when their installed metadata matches."""

import ast
import os
import subprocess
import sys
import types
import warnings
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

from packaging.version import Version
from pytest import MonkeyPatch, fixture, mark, param, raises, warns

from hydra import compose, initialize
from hydra._internal import authorization, installed_plugins
from hydra._internal.authorization import (
    LEGACY,
    AuthorizationLegacyWarning,
    AuthorizationPolicy,
    replace,
)
from hydra._internal.core_plugins.basic_launcher import BasicLauncher
from hydra._internal.installed_plugins import OFFICIAL_PLUGINS, _version_key
from hydra.core.plugins import Plugins
from hydra.core.singleton import Singleton
from hydra.errors import CompactHydraException, HydraException, MissingConfigException
from hydra.plugins.launcher import Launcher

REPO = Path(__file__).resolve().parents[1]
HERE = __name__
STRICT = AuthorizationPolicy.strict()


class Official(BasicLauncher):
    pass


class Second(BasicLauncher):
    pass


OFFICIAL = f"{HERE}:Official"


@fixture(autouse=True)
def _fresh(hydra_restore_singletons: Any, monkeypatch: MonkeyPatch) -> None:
    Singleton._instances.pop(Plugins, None)
    monkeypatch.setitem(OFFICIAL_PLUGINS, OFFICIAL, ("hydra-official", "1.4.0rc4"))
    authorization._warned().clear()


def _entry(
    name: str = "official",
    value: str = OFFICIAL,
    dist: str | None = "hydra-official",
    version: str | None = "1.4.0rc4",
) -> EntryPoint:
    entry_point = EntryPoint(name, value, "hydra.plugins")
    distribution = types.SimpleNamespace(name=dist, version=version)
    vars(entry_point)["dist"] = None if dist is None else distribution
    return entry_point


def _install(monkeypatch: MonkeyPatch, *entries: EntryPoint) -> None:
    monkeypatch.setattr(installed_plugins, "entry_points", lambda **kw: list(entries))


def _launchers() -> list[type]:
    return list(Plugins.instance().discover(Launcher))


def _setup_calls(folder: str) -> dict[str, tuple[str, str]]:
    """module:Class -> (distribution, version) of every plugin below a folder."""
    declared = {}
    for setup in sorted((REPO / folder).glob("*/setup.py")):
        for node in ast.walk(ast.parse(setup.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "setup":
                arguments = {k.arg: k.value for k in node.keywords}
                name = ast.literal_eval(arguments["name"])
                entries = ast.literal_eval(arguments["entry_points"])
                (init,) = (setup.parent / "hydra_plugins").glob("*/__init__.py")
                version = next(
                    line.partition('"')[2].rstrip('"')
                    for line in init.read_text(encoding="utf-8").splitlines()
                    if line.startswith("__version__")
                )
                for entry in entries["hydra.plugins"]:
                    declared[entry.partition("=")[2].strip()] = name, version
    return declared


def test_table_lists_the_plugins_of_this_repository(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.delitem(OFFICIAL_PLUGINS, OFFICIAL)
    declared = _setup_calls("plugins")
    assert declared
    expected = {
        identity: owner
        for identity, owner in declared.items()
        if owner[0] != "hydra-ray-launcher"
    }
    assert {i: name for i, (name, _) in OFFICIAL_PLUGINS.items()} == {
        i: name for i, (name, _) in expected.items()
    }
    # Every plugin in the tree passes its own check.
    for identity, (_, version) in expected.items():
        assert Version(version) >= Version(OFFICIAL_PLUGINS[identity][1])


def test_documentation_lists_the_official_plugins(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.delitem(OFFICIAL_PLUGINS, OFFICIAL)
    page = REPO / "website" / "docs" / "advanced" / "authorization.md"
    text = page.read_text(encoding="utf-8")
    for identity, (distribution, _) in OFFICIAL_PLUGINS.items():
        assert f"`{distribution}`" in text
        assert f"`{identity.rpartition(':')[2]}`" in text


_VERSIONS = (
    "1.3.2 1.4.0.dev9 1.4.0a1.dev1 1.4.0a1 1.4.0b2 1.4.0rc3 1.4.0rc4.dev1 1.4.0rc4 "
    "1.4.0rc4+local.1 1.4.0rc4.post1.dev2 1.4.0rc4.post1 1.4.0rc10 1.4.dev1 1.4 1.4.0 "
    "1.4.0.post0 1.4.0.post1.dev0 1.4.0.post1 1.4.1.dev0 1.10 2.0.0rc1 1!0.1 0!1.4.0"
).split()


def test_versions_order_as_packaging_tools_order_them() -> None:
    for left in _VERSIONS:
        for right in _VERSIONS:
            # Hydra ignores the local part.
            expected = Version(Version(left).public) < Version(Version(right).public)
            found = _version_key(left) < _version_key(right)  # type: ignore
            assert found == expected, (left, right)


@mark.parametrize("version", [None, "", "1.4.x", "new", "1.4.0rc4 ", "1.4\n", 1.4])
def test_unreadable_version_has_no_key(version: Any) -> None:
    assert _version_key(version) is None


@mark.parametrize("policy", [STRICT, AuthorizationPolicy(allowed_plugins=[])])
@mark.parametrize("dist", ["hydra-official", "Hydra_Official", "hydra.official"])
@mark.parametrize("version", ["1.4.0rc4", "1.4.0", "2.0.0"])
def test_official_plugin_needs_no_grant(
    monkeypatch: MonkeyPatch, policy: AuthorizationPolicy, dist: str, version: str
) -> None:
    # The entry-point name does not matter.
    _install(monkeypatch, _entry("renamed", dist=dist, version=version))
    with policy:
        assert Official in _launchers()
    with AuthorizationPolicy(allowed_plugins=replace([])):
        assert Official not in _launchers()


@mark.parametrize(
    "entries",
    [
        param([], id="not-installed"),
        param([_entry(dist="hydra-fork")], id="other-distribution"),
        param([_entry(dist=None)], id="no-distribution"),
        param([_entry(value=f"{HERE}:Second")], id="other-class"),
        param([_entry(version="1.4.0rc3")], id="old"),
        param([_entry(version=None)], id="no-version"),
        param([_entry(version="new")], id="unreadable-version"),
        param([_entry(), _entry(dist="hydra-fork")], id="two-distributions"),
        param([_entry(), _entry("x", dist=None)], id="unknown-second-distribution"),
        param([_entry(), _entry(version="1.3.0")], id="two-versions"),
    ],
)
def test_default_grants_only_an_exact_match(
    monkeypatch: MonkeyPatch, entries: list[EntryPoint]
) -> None:
    def load(self: EntryPoint) -> Any:
        raise AssertionError(f"{self.value} was imported")

    monkeypatch.setattr(EntryPoint, "load", load)
    _install(monkeypatch, *entries)
    with STRICT:
        assert not {Official, Second} & set(_launchers())


def test_one_distribution_may_declare_a_class_twice(monkeypatch: MonkeyPatch) -> None:
    _install(monkeypatch, _entry("one"), _entry("two"))
    with STRICT:
        assert _launchers().count(Official) == 1


@mark.parametrize("grant", ["official", OFFICIAL])
def test_application_may_grant_an_old_release(
    monkeypatch: MonkeyPatch, grant: str
) -> None:
    _install(monkeypatch, _entry(version="1.3.0"))
    with AuthorizationPolicy(allowed_plugins=[grant]):
        assert Official in _launchers()


@mark.parametrize(
    "version,shown",
    [("1.3.2", "hydra-official 1.3.2"), (None, "hydra-official of an unknown version")],
)
def test_old_release_message_says_how_to_upgrade(
    monkeypatch: MonkeyPatch, version: str | None, shown: str
) -> None:
    _install(monkeypatch, _entry(version=version))
    expected = [shown, "1.4.0rc4 or newer", "pip install -U hydra-official"]
    policy = AuthorizationPolicy(allowed_plugins=[])
    with initialize(authorization=policy):
        with raises(MissingConfigException) as missing:
            compose(overrides=["hydra/launcher=official"])
        with raises(HydraException) as named:
            Plugins.instance()._plugin_class(
                {"_target_": f"{HERE}.Official"},  # type: ignore
                Launcher,
            )
    with AuthorizationPolicy(legacy_plugin_discovery=False):
        Plugins.instance().discover()  # LEGACY loads it, and a checked policy narrows.
        with policy, raises(HydraException) as narrowed:
            Plugins.instance()._require_permitted(Official, "Test")
    for error in (missing, named, narrowed):
        assert all(text in str(error.value) for text in expected), str(error.value)


def test_legacy_warning_covers_only_what_the_default_does_not_grant(
    monkeypatch: MonkeyPatch,
) -> None:
    def legacy_warnings(*entries: EntryPoint) -> list[str]:
        _install(monkeypatch, *entries)
        Singleton._instances.pop(Plugins, None)
        authorization._warned().clear()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with AuthorizationPolicy(legacy_plugin_discovery=False):
                Plugins.instance().discover()
                Plugins.instance().discover()
        return [
            str(w.message)
            for w in caught
            if w.category is AuthorizationLegacyWarning
            and "allowed_plugins" in str(w.message)
        ]

    assert legacy_warnings() == []
    assert legacy_warnings(_entry()) == []
    (other,) = legacy_warnings(_entry(), _entry("mine", f"{HERE}:Second"))
    # The class, not the name: any package can use an official name.
    assert f"('{HERE}:Second')" in other and "pip install" not in other
    (old,) = legacy_warnings(_entry(version="1.3.0"))
    assert f"('{HERE}:Official')" in old and "pip install -U hydra-official" in old


@mark.parametrize(
    "entries, reason",
    [
        ([_entry(), _entry(dist="hydra-fork")], "Several installed packages declare"),
        ([_entry(dist="hydra-fork")], "allowed by default only from hydra-official"),
    ],
)
def test_refusal_says_why_the_default_does_not_apply(
    monkeypatch: MonkeyPatch, entries: list[EntryPoint], reason: str
) -> None:
    _install(monkeypatch, *entries)
    with initialize(authorization=STRICT), raises(HydraException) as refusal:
        Plugins.instance()._plugin_class(
            {"_target_": f"{HERE}.Official"},  # type: ignore
            Launcher,
        )
    assert reason in str(refusal.value) and "hydra-fork" in str(refusal.value)


def _fail_to_load(monkeypatch: MonkeyPatch) -> None:
    def load(self: EntryPoint) -> Any:
        raise ImportError("a dependency is missing")

    monkeypatch.setattr(EntryPoint, "load", load)


def test_official_plugin_that_cannot_load_is_skipped(monkeypatch: MonkeyPatch) -> None:
    _fail_to_load(monkeypatch)
    _install(monkeypatch, _entry())
    with STRICT:
        with warns(UserWarning, match=f"'{OFFICIAL}': a dependency is missing"):
            assert Official not in _launchers()
        # The rest of Hydra works, and workers do not try again.
        assert _launchers()
        bootstrap = Plugins._worker_bootstrap()
    assert bootstrap.policy.allowed_plugins == ()
    assert bootstrap.selection == ()


def test_named_plugin_that_cannot_load_is_an_error(monkeypatch: MonkeyPatch) -> None:
    _fail_to_load(monkeypatch)
    _install(monkeypatch, _entry())
    with AuthorizationPolicy(allowed_plugins=["official"]):
        with raises(CompactHydraException, match="a dependency is missing"):
            Plugins.instance().discover()


@mark.parametrize(
    "selector,shown",
    [
        ("oficial", "Did you mean 'official'?"),
        ("unrelated_name", "Installed plugins: 'official', 'other'"),
        (f"{HERE}:Oficial", f"Did you mean '{OFFICIAL}'?"),
        ("no_such_module:Plugin", "No module named 'no_such_module'"),
        ("no_such_module:Plugin", "Installed plugins: 'official', 'other'"),
    ],
)
def test_unknown_selector_lists_what_is_installed(
    monkeypatch: MonkeyPatch, selector: str, shown: str
) -> None:
    _install(monkeypatch, _entry(), _entry("other", f"{HERE}:Second"))
    with AuthorizationPolicy(allowed_plugins=[selector]):
        with raises(CompactHydraException) as error:
            Plugins.instance().discover()
    assert shown in str(error.value)


def test_selector_errors_are_bounded_and_quoted(monkeypatch: MonkeyPatch) -> None:
    names = [f"plugin{n}\x1b" + "x" * 300 for n in range(500)]
    _install(monkeypatch, *(_entry(name, f"{HERE}:Second") for name in names))
    for selector in ("y" * 10_000 + "\x1b", "y" * 10_000 + ":", "a:b:c"):
        with AuthorizationPolicy(allowed_plugins=[selector]):
            with raises(CompactHydraException) as error:
                Plugins.instance().discover()
        assert "\x1b" not in str(error.value)
        assert "None" not in str(error.value)
        assert len(str(error.value)) < 6000


def test_default_grants_are_resolved_once_per_discovery(
    monkeypatch: MonkeyPatch,
) -> None:
    _install(monkeypatch, _entry())
    with initialize(authorization=STRICT):
        # A package that changes on disk does not change a running session.
        _install(monkeypatch)
        assert Official in _launchers()
        assert OFFICIAL in authorization._worker_policy().allowed_plugins
    with initialize(authorization=STRICT):
        assert Official not in _launchers()


def test_official_plugin_yields_to_replace_after_discovery(
    monkeypatch: MonkeyPatch,
) -> None:
    _install(monkeypatch, _entry())
    with initialize(authorization=STRICT):
        with AuthorizationPolicy(allowed_plugins=replace([])):
            assert Official not in _launchers()
            with raises(HydraException, match="does not select"):
                Plugins.instance()._require_permitted(Official, "Test")
        assert Official in _launchers()


def test_discovery_under_replace_does_not_import_official_plugins(
    monkeypatch: MonkeyPatch,
) -> None:
    _fail_to_load(monkeypatch)
    _install(monkeypatch, _entry())
    with initialize(authorization=AuthorizationPolicy(allowed_plugins=replace([]))):
        assert Official not in _launchers()


@mark.parametrize("release_default", [LEGACY, "checked"])
def test_release_default(monkeypatch: MonkeyPatch, release_default: Any) -> None:
    _install(monkeypatch, _entry())
    if release_default == "checked":
        monkeypatch.setattr(authorization, "_release_rejects_legacy", lambda: True)
    with AuthorizationPolicy(legacy_plugin_discovery=False):
        assert Official in _launchers()


def test_plugin_in_an_editable_install_is_official(tmp_path: Path) -> None:
    """Metadata as an editable install of this repository writes it."""
    identity = "hydra_plugins.hydra_colorlog.colorlog:HydraColorlogSearchPathPlugin"
    info = tmp_path / "hydra_colorlog-1.4.0rc4.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: hydra-colorlog\nVersion: 1.4.0rc4\n",
        encoding="utf-8",
    )
    (info / "entry_points.txt").write_text(
        f"[hydra.plugins]\ncolorlog = {identity}\n", encoding="utf-8"
    )
    (tmp_path / "__editable__.hydra_colorlog-1.4.0rc4.pth").write_text("")
    code = (
        "from hydra._internal.installed_plugins import *\n"
        "print(*official_plugins(installed_plugins()))"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), env.get("PYTHONPATH", "")])
    output = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert identity in output.stdout.split()
