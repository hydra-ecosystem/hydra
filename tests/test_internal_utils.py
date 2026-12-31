# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import ntpath
import os
import sys
from typing import Any, Callable

from omegaconf import DictConfig, OmegaConf
from pytest import MonkeyPatch, mark, param, raises

from hydra._internal import utils
from hydra._internal.utils import get_args
from tests import data


@mark.parametrize(
    "matrix,expected",
    [
        ([["a"]], [1]),
        ([["a", "bb"]], [1, 2]),
        ([["a", "bb"], ["aa", "b"]], [2, 2]),
        ([["a"], ["aa", "b"]], [2, 1]),
        ([["a", "aa"], ["bb"]], [2, 2]),
        ([["a"]], [1]),
        ([["a"]], [1]),
        ([["a"]], [1]),
    ],
)
def test_get_column_widths(matrix: Any, expected: Any) -> None:
    assert utils.get_column_widths(matrix) == expected


@mark.parametrize(
    "config, expected",
    [
        param(OmegaConf.create({"_target_": "foo"}), "foo", id="ObjectConf:target"),
    ],
)
def test_get_class_name(config: DictConfig, expected: Any) -> None:
    assert utils._get_cls_name(config) == expected


@mark.parametrize(
    "task_function, expected_file, expected_module",
    [
        param(data.foo, None, "tests.data", id="function"),
        param(data.foo_main_module, data.__file__, None, id="function-main-module"),
        param(data.Bar, None, "tests.data", id="class"),
        param(data.bar_instance, None, "tests.data", id="class_inst"),
        param(data.bar_instance_main_module, None, None, id="class_inst-main-module"),
    ],
)
def test_detect_calling_file_or_module_from_task_function(
    task_function: Callable[..., None],
    expected_file: str | None,
    expected_module: str | None,
) -> None:
    file, module = utils.detect_calling_file_or_module_from_task_function(task_function)
    assert file == expected_file
    assert module == expected_module


@mark.parametrize(
    "args, expected_overrides, expected_multirun",
    [
        param(
            ["--multirun", "task=1", "db=mysql"],
            ["task=1", "db=mysql"],
            True,
            id="multirun-first",
        ),
        param(
            ["task=1", "db=mysql", "--multirun"],
            ["task=1", "db=mysql"],
            True,
            id="multirun-last",
        ),
        param(
            ["task=1", "--multirun", "db=mysql"],
            ["task=1", "db=mysql"],
            True,
            id="multirun-between-overrides",
        ),
        param(
            ["task=1", "-m", "db=mysql"],
            ["task=1", "db=mysql"],
            True,
            id="short-flag-between-overrides",
        ),
        param(
            ["task=1", "db=mysql"],
            ["task=1", "db=mysql"],
            False,
            id="no-multirun",
        ),
    ],
)
def test_get_args_override_ordering(
    args: Any, expected_overrides: Any, expected_multirun: bool
) -> None:
    parsed = get_args(args)
    assert parsed.overrides == expected_overrides
    assert parsed.multirun == expected_multirun


def test_get_args_rejects_unknown_option() -> None:
    with raises(SystemExit):
        get_args(["task=1", "--bad-flag", "db=mysql"])


def test_authorize_plugin_flags_merge_in_first_occurrence_order() -> None:
    from hydra._internal.authorization import _effective_policy

    args = get_args(
        [
            "--authorize-plugin",
            " a , b",
            "--authorize-plugin",
            "b,c",
            "--authorize-plugin=a",
        ]
    )
    with utils._invocation_policy(args):
        assert _effective_policy().allowed_plugins[-3:] == ("a", "b", "c")


@mark.parametrize("value", ["a,,b", "", " , "])
def test_authorize_plugin_rejects_empty_selectors(value: str) -> None:
    with raises(SystemExit):
        get_args(["--authorize-plugin", value])


def test_config_search_path_resolves_caller_and_pins_files(tmp_path: Any) -> None:
    calling_file = str(tmp_path / "app.py")
    sources = utils.resolve_config_search_path(
        ["caller://conf", f"file://{tmp_path}", "pkg://my.pkg"], calling_file, None
    )
    assert sources == [
        f"file://{tmp_path / 'conf'}",
        f"file://{tmp_path}",
        "pkg://my.pkg",
    ]
    assert utils.resolve_config_search_path(None, calling_file, None) == []
    assert utils.resolve_config_search_path([], calling_file, None) == []


@mark.parametrize(
    ("entries", "message"),
    [
        ("pkg://a", "sequence"),
        (["relative/dir"], "URI"),
        (["file://relative"], "absolute"),
        (["caller:///abs"], "relative caller path"),
        ([7], "URI string"),
    ],
)
def test_config_search_path_rejects_invalid_entries(entries: Any, message: str) -> None:
    from hydra.errors import HydraException

    with raises(HydraException, match=message):
        utils.resolve_config_search_path(entries, "/x/app.py", None)


@mark.skipif(sys.platform != "win32", reason="Windows file URIs")
@mark.parametrize("entry", ["file:///C:/conf", "file://C:/conf", "file:///c:\\conf"])
def test_windows_file_uri_forms(entry: str) -> None:
    from hydra._internal.authorization import _source_key

    [source] = utils.resolve_config_search_path([entry], None, None)
    assert _source_key(source) == "file://c:\\conf"


@mark.parametrize(
    "entry", ["caller://C:conf", "caller://D:conf", "caller://\\\\server\\share\\conf"]
)
def test_caller_source_refuses_a_windows_drive(
    entry: str, monkeypatch: MonkeyPatch
) -> None:
    from hydra.errors import HydraException

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(os, "path", ntpath)
    with raises(HydraException, match="requires a relative caller path"):
        utils.resolve_config_search_path([entry], "C:\\app\\app.py", None)


@mark.parametrize("entry", ["caller://", "caller://conf"])
def test_caller_source_needs_a_caller(entry: str) -> None:
    from hydra.errors import HydraException

    with raises(HydraException, match="the calling code is not in a file"):
        utils.resolve_config_search_path([entry], None, None)


def test_public_authorization_module_aliases_internal_objects() -> None:
    import hydra
    from hydra import authorization
    from hydra._internal import authorization as internal

    assert hydra.authorization is authorization
    for name in authorization.__all__:
        assert getattr(authorization, name) is getattr(internal, name)


def test_public_authorization_names_are_not_instantiable_targets() -> None:
    from hydra.errors import InstantiationException
    from hydra.utils import instantiate

    target = "hydra.authorization.AuthorizationPolicy"
    with raises(InstantiationException):
        instantiate({"_target_": target}, _execution_whitelist_=target)
