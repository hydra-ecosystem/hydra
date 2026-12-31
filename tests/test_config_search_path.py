# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import ntpath
import os
from os.path import realpath
from typing import Any

from pytest import mark

from hydra._internal.config_search_path_impl import ConfigSearchPathImpl
from hydra._internal.utils import compute_search_path_dir
from hydra.core.config_search_path import SearchPathElement, SearchPathQuery


def create_search_path(base_list: list[tuple[str, str]]) -> ConfigSearchPathImpl:
    csp = ConfigSearchPathImpl()
    csp.config_search_path = [SearchPathElement(x[0], x[1]) for x in base_list]
    return csp


def to_tuples_list(
    search_path: ConfigSearchPathImpl,
) -> list[tuple[str | None, str | None]]:
    return [(x.provider, x.path) for x in search_path.config_search_path]


@mark.parametrize(
    "input_list, reference, expected_idx",
    [
        ([], ("", ""), -1),
        ([("a", "10")], ("a", None), 0),
        ([("a", "10"), ("b", "20"), ("a", "30")], ("a", None), 2),
        ([("a", "10"), ("b", "20"), ("a", "30")], ("b", None), 1),
        ([("a", "10"), ("b", "20"), ("a", "30")], ("a", "10"), 0),
    ],
)
def test_find_last_match(
    input_list: list[tuple[str, str]], reference: str, expected_idx: int
) -> None:
    csp = create_search_path(input_list)
    assert (
        csp.find_last_match(SearchPathQuery(reference[0], reference[1])) == expected_idx
    )


@mark.parametrize(
    "input_list, reference, expected_idx",
    [
        ([], ("", ""), -1),
        ([("a", "10")], ("a", None), 0),
        ([("a", "10"), ("b", "20"), ("a", "30")], ("a", None), 0),
        ([("a", "10"), ("b", "20"), ("a", "30")], ("b", None), 1),
        ([("a", "10"), ("b", "20"), ("a", "30")], ("a", "10"), 0),
    ],
)
def test_find_first_match(
    input_list: list[tuple[str, str]], reference: str, expected_idx: int
) -> None:
    csp = create_search_path(input_list)
    sp = SearchPathQuery(reference[0], reference[1])
    assert csp.find_first_match(sp) == expected_idx


@mark.parametrize(
    "base_list, provider, path, anchor_provider, result_list",
    [
        # appending to an empty list
        ([], "foo", "/path", None, [("foo", "/path")]),
        # appending to a non empty list
        ([("f1", "/p1")], "f2", "/p2", None, [("f1", "/p1"), ("f2", "/p2")]),
        # appending after an anchor at key 0
        (
            [("f1", "A"), ("f2", "B")],
            "f3",
            "B",
            SearchPathQuery(None, "A"),
            [("f1", "A"), ("f3", "B"), ("f2", "B")],
        ),
        # appending after an anchor at the end of the list
        (
            [("f1", "A"), ("f2", "B")],
            "f3",
            "B",
            SearchPathQuery(None, "B"),
            [("f1", "A"), ("f2", "B"), ("f3", "B")],
        ),
        # appending after a non existent anchor
        (
            [],
            "new_provider",
            "/path",
            "unregister_provider",
            [("new_provider", "/path")],
        ),
    ],
)
def test_append(
    base_list: list[tuple[str, str]],
    provider: str,
    path: str,
    anchor_provider: SearchPathQuery,
    result_list: list[tuple[str, str]],
) -> None:
    csp = create_search_path(base_list)
    csp.append(provider=provider, path=path, anchor=anchor_provider)
    assert to_tuples_list(csp) == result_list


@mark.parametrize(
    "base_list, provider, path, anchor_provider, result_list",
    [
        # prepending to an empty list
        ([], "foo", "/path", None, [("foo", "/path")]),
        # prepending to a full list
        (
            [("foo", "/path")],
            "foo2",
            "/path2",
            None,
            [("foo2", "/path2"), ("foo", "/path")],
        ),
        # prepending in front of an anchor at key 0
        (
            [("foo", "/path")],
            "foo2",
            "/path2",
            SearchPathQuery("foo", "/path"),
            [("foo2", "/path2"), ("foo", "/path")],
        ),
        # prepending in front of an anchor at key 1
        (
            [("foo", "/path"), ("foo2", "/path2")],
            "foo3",
            "/path3",
            SearchPathQuery("foo2", "/path2"),
            [("foo", "/path"), ("foo3", "/path3"), ("foo2", "/path2")],
        ),
        # prepending in front of a none existing anchor results in prepending to the head of the list
        ([], "foo2", "/path2", "does not exist", [("foo2", "/path2")]),
    ],
)
def test_prepend(
    base_list: list[tuple[str, str]],
    provider: str,
    path: str,
    anchor_provider: SearchPathQuery,
    result_list: list[tuple[str, str]],
) -> None:
    csp = create_search_path(base_list)
    csp.prepend(provider=provider, path=path, anchor=anchor_provider)
    assert to_tuples_list(csp) == result_list


@mark.parametrize(
    "calling_file, calling_module, config_path, expected",
    [
        ("foo.py", None, None, None),
        ("foo/bar.py", None, None, None),
        ("foo/bar.py", None, "conf", realpath("foo/conf")),
        ("foo/bar.py", None, "../conf", realpath("conf")),
        ("foo/bar.py", None, realpath("conf"), realpath("conf")),
        ("c:/foo/bar.py", None, "conf", realpath("c:/foo/conf")),
        ("c:/foo/bar.py", None, "../conf", realpath("c:/conf")),
        (None, "module", None, "pkg://"),
        (None, "package.module", None, "pkg://package"),
        (None, "package.module", "conf", "pkg://package/conf"),
        # This is an unusual one. this behavior is intentional.
        (None, "package.module", "../conf", "pkg://conf"),
        (None, "package1.rename_package_to.module", "../conf", "pkg://package1/conf"),
        # prefer directory
        (
            "foo",
            "package1.rename_package_to.module",
            "../conf",
            realpath(os.path.join(os.getcwd(), "../conf")),
        ),
        (None, "package.module", "pkg://some/conf", "pkg://some/conf"),
    ],
)
def test_compute_search_path_dir(
    calling_file: str, calling_module: str, config_path: str, expected: str
) -> None:
    res = compute_search_path_dir(calling_file, calling_module, config_path)
    assert res == expected


@mark.parametrize(
    "spelling, equivalent",
    [
        ("conf/../conf", "conf"),
        ("file://conf", "conf"),
        ("pkg://a/b/", "pkg://a.b"),
        ("pkg://a.b.", "pkg://a.b"),
        ("structured://", "structured://"),
        ("custom://Body", "custom://Body"),
    ],
)
def test_source_key_normalizes_equivalent_spellings(
    spelling: str, equivalent: str
) -> None:
    from hydra._internal.authorization import _source_key

    assert _source_key(spelling) == _source_key(equivalent)


@mark.parametrize(
    "path",
    [
        "bad\0path",
        "pkg://a..b",
        "pkg://.a",
        "pkg://a\\b",
        "structured://foo/bar",
        "structured://a\\b",
    ],
)
def test_source_key_rejects_malformed_sources(path: str) -> None:
    from pytest import raises

    from hydra._internal.authorization import _source_key
    from hydra.errors import ConfigCompositionException

    with raises(ConfigCompositionException, match="Invalid config source"):
        _source_key(path)


def test_source_key_keeps_case_and_distinct_custom_bodies() -> None:
    from hydra._internal.authorization import _source_key

    assert _source_key("custom://Body") != _source_key("custom://body")
    assert _source_key("structured://a") != _source_key("structured://")


def test_source_key_rejects_windows_drive_relative_paths(monkeypatch: Any) -> None:
    from pytest import raises

    from hydra._internal import authorization
    from hydra.errors import ConfigCompositionException

    monkeypatch.setattr(authorization.os, "name", "nt")
    with raises(ConfigCompositionException, match="Invalid config source"):
        authorization._source_key("C:conf")
    authorization._source_key("C:/conf")


def test_windows_file_uri_spellings_name_one_source(monkeypatch: Any) -> None:
    from hydra._internal import authorization
    from hydra._internal.utils import resolve_config_source
    from hydra.authorization import AuthorizationPolicy

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(os, "path", ntpath)
    assert authorization._source_key("file:///C:/folder") == (
        authorization._source_key("file://C:/folder")
    )
    for grant in ("file:///C:/folder", "file://C:/folder"):
        with AuthorizationPolicy(allowed_search_path_entries=[grant]):
            [granted] = authorization._effective_policy().allowed_search_path_entries
        for spelling in ("file:///C:/folder", "file://C:/folder"):
            assert granted == authorization._source_key(spelling)
    assert resolve_config_source("x", "file:///C:/folder", None, None) == (
        "file://C:/folder"
    )


def test_config_dir_is_a_trusted_cli_selection(tmp_path: Any) -> None:
    from hydra.test_utils.test_utils import run_python_script

    (tmp_path / "conf").mkdir()
    (tmp_path / "conf" / "config.yaml").write_text("x: 1\n")
    app = tmp_path / "app.py"
    app.write_text(
        "import hydra\n"
        "from hydra._internal.authorization import AuthorizationPolicy, replace\n"
        "@hydra.main(config_path=None, config_name='config')\n"
        "def main(cfg):\n    print('x=', cfg.x)\n"
        "with AuthorizationPolicy(allowed_search_path_entries=replace([])):\n"
        "    main()\n"
    )
    out, _ = run_python_script(
        [
            str(app),
            f"--config-dir={tmp_path / 'conf'}",
            "hydra.run.dir=" + str(tmp_path),
        ]
    )
    assert "x= 1" in out


def test_source_grants_are_canonical_at_capture(tmp_path: Any) -> None:
    from pytest import raises

    from hydra._internal import authorization
    from hydra._internal.authorization import AuthorizationPolicy
    from hydra.errors import ConfigCompositionException

    entries = ["pkg://a/b/", f"file://{tmp_path}/a/../conf/"]
    with AuthorizationPolicy(allowed_search_path_entries=entries):
        granted = authorization._effective_policy().allowed_search_path_entries
    assert granted == ("pkg://a.b", authorization._source_key(str(tmp_path / "conf")))
    with raises(ConfigCompositionException, match="Invalid config source"):
        AuthorizationPolicy(allowed_search_path_entries=["pkg://a..b"])
    with raises(ConfigCompositionException, match="Invalid config source"):
        authorization._source_key("structured://a..b")
