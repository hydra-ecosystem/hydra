# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""The lists of a policy: stages, combination, shortcuts and --info."""

import pickle
import warnings
from pathlib import Path
from typing import Any

from pytest import MonkeyPatch, fixture, mark, param, raises, warns

from hydra._internal import authorization
from hydra._internal.authorization import (
    _DEFAULTS,
    _GRANT_FIELDS,
    _describe_policy,
    _effective_policy,
)
from hydra.authorization import (
    LEGACY,
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
    AuthorizationPolicy,
    replace,
)
from hydra.errors import HydraException
from hydra.test_utils.test_utils import run_python_script

UNSAFE = UNSAFE_DISABLE_AUTHORIZATION_CHECKS
FIELDS = list(_GRANT_FIELDS)


def _policy(**lists: Any) -> AuthorizationPolicy:
    return AuthorizationPolicy(**lists)


@fixture(params=FIELDS)
def field(request: Any, monkeypatch: MonkeyPatch) -> Any:
    """Each list, with one default permission."""
    row = _GRANT_FIELDS[request.param]._replace(defaults=("pkg://default",))
    monkeypatch.setitem(_GRANT_FIELDS, request.param, row)
    return request.param


@mark.parametrize(
    "outer,inner,expected",
    [
        param(None, None, LEGACY, id="unset"),
        param(None, [], ("pkg://default",), id="legacy-empty-list"),
        param(None, ["pkg://a"], ("pkg://default", "pkg://a"), id="legacy-list"),
        param(["pkg://a"], ["pkg://b"], "all", id="list-list"),
        param(["pkg://a"], None, ("pkg://default", "pkg://a"), id="inherit"),
        param(["pkg://a"], replace(["pkg://b"]), ("pkg://b",), id="replace"),
        param(["pkg://a"], replace([]), (), id="replace-with-nothing"),
        param(["pkg://a"], LEGACY, LEGACY, id="list-legacy"),
        param(["pkg://a"], UNSAFE, UNSAFE, id="list-unsafe"),
        param(UNSAFE, ["pkg://a"], UNSAFE, id="unsafe-list"),
        param(UNSAFE, replace(["pkg://a"]), ("pkg://a",), id="unsafe-replace"),
    ],
)
def test_combination(field: str, outer: Any, inner: Any, expected: Any) -> None:
    if expected == "all":
        expected = ("pkg://default", "pkg://a", "pkg://b")
    with _policy(**{field: outer}):
        with _policy(**{field: inner}):
            assert _effective_policy().granted(field) == expected
            others = [_effective_policy().granted(f) for f in FIELDS if f != field]
            assert others == [LEGACY] * (len(FIELDS) - 1)
    assert _effective_policy().granted(field) is LEGACY


def test_defaults_are_filled_in_when_they_are_used(
    field: str, monkeypatch: MonkeyPatch
) -> None:
    with _policy(**{field: ["pkg://a"]}):
        policy = pickle.loads(pickle.dumps(_effective_policy()))  # nosec B301
        assert getattr(policy, field)[0] is _DEFAULTS
        row = _GRANT_FIELDS[field]._replace(defaults=("pkg://later",))
        monkeypatch.setitem(_GRANT_FIELDS, field, row)
        assert policy.granted(field) == ("pkg://later", "pkg://a")


def test_strict_equals_the_defaults_of_1_5(monkeypatch: MonkeyPatch) -> None:
    with AuthorizationPolicy.strict():
        strict = _effective_policy()
    assert all(value == (_DEFAULTS,) for value in strict[: len(FIELDS)])
    monkeypatch.setattr(authorization, "_release_rejects_legacy", lambda: True)
    assert _effective_policy() == strict


def test_legacy_from_an_older_pickle_is_refused(
    field: str, monkeypatch: MonkeyPatch
) -> None:
    data = pickle.dumps(_policy(**{field: LEGACY}))
    monkeypatch.setattr(authorization, "_release_rejects_legacy", lambda: True)
    with raises(HydraException, match=f"LEGACY is not supported for {field}"):
        pickle.loads(data)  # nosec B301


def test_strict_adds_to_other_policies(field: str) -> None:
    with _policy(**{field: ["pkg://a"]}), AuthorizationPolicy.strict():
        assert _effective_policy().granted(field) == ("pkg://default", "pkg://a")
        with _policy(**{field: ["pkg://b"]}):
            assert "pkg://b" in _effective_policy().granted(field)
    with _policy(**{field: UNSAFE}), AuthorizationPolicy.strict():
        assert _effective_policy().granted(field) is UNSAFE


def test_unsafe_disable_all_checks() -> None:
    authorization._start_invocation()
    policy = AuthorizationPolicy.unsafe_disable_all_checks()
    with warns(UserWarning, match="All authorization checks of Hydra are off"):
        policy.__enter__()
    try:
        effective = _effective_policy()
        assert all(effective.granted(field) is UNSAFE for field in FIELDS)
        assert effective.legacy_plugin_discovery is True
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with policy:  # once per run
                pass
    finally:
        policy.__exit__()
    assert _effective_policy().granted(FIELDS[0]) is LEGACY


@mark.parametrize("shortcut", ["strict", "unsafe_disable_all_checks"])
def test_shortcuts_can_be_copied_and_shown(shortcut: str) -> None:
    policy = getattr(AuthorizationPolicy, shortcut)()
    copied = pickle.loads(pickle.dumps(policy))  # nosec B301
    assert type(copied) is AuthorizationPolicy
    assert repr(copied) == repr(policy)
    assert "allowed_plugins=" in repr(policy)
    assert "registered" not in repr(policy)


def test_unsafe_warning_as_error_leaves_no_policy() -> None:
    authorization._start_invocation()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with raises(UserWarning):
            with AuthorizationPolicy.unsafe_disable_all_checks():
                raise AssertionError("The block must not run")
    assert _effective_policy().granted(FIELDS[0]) is LEGACY


def test_describe_policy(monkeypatch: MonkeyPatch) -> None:
    class Registered:
        pass

    row = _GRANT_FIELDS["allowed_plugins"]._replace(defaults=("official",))
    monkeypatch.setitem(_GRANT_FIELDS, "allowed_plugins", row)
    typed = authorization._CommandLineGrant("typed")
    with AuthorizationPolicy(allowed_plugins=["mine"], execution_whitelist=UNSAFE):
        policy = _effective_policy((Registered,))
        policy = policy._replace(allowed_plugins=(*policy.allowed_plugins, typed))
    assert _describe_policy(policy).splitlines() == [
        "allowed_search_path_entries: warns only",
        "allowed_plugins: checked",
        "  official (default)",
        "  mine (Python)",
        "  typed (command line)",
        f"  {__name__}:{Registered.__qualname__} (Python)",
        "execution_whitelist: off",
        "legacy_plugin_discovery: not set",
    ]
    with AuthorizationPolicy(allowed_plugins=replace([])):
        lines = _describe_policy(_effective_policy()).splitlines()
    assert lines[1:3] == ["allowed_plugins: checked", "  nothing is allowed"]


def test_info_authorization_reads_no_config_or_plugin(tmp_path: Path) -> None:
    script = tmp_path / "app.py"
    script.write_text(
        "import hydra\n"
        "from hydra.authorization import AuthorizationPolicy\n"
        "policy = AuthorizationPolicy(allowed_search_path_entries=['pkg://mine'])\n"
        "@hydra.main(config_path='missing', config_name='x', authorization=policy)\n"
        "def app(cfg):\n    raise AssertionError\n"
        "app()\n"
    )
    out, _ = run_python_script(
        [str(script), "--authorize-plugin", "not_installed", "--info", "authorization"]
    )
    assert out.splitlines() == [
        "allowed_search_path_entries: checked",
        "  pkg://mine (Python)",
        "allowed_plugins: checked",
        "  not_installed (command line)",
        "execution_whitelist: warns only",
        "legacy_plugin_discovery: not set",
    ]
