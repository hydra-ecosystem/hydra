# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""A message says what needs permission and links to a page, and nothing more."""

import re
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pytest import fixture, mark, param, raises

from hydra import compose, initialize
from hydra._internal import authorization
from hydra._internal.authorization import (
    _GRANT_FIELDS,
    _effective_policy,
    _permission_message,
    _report,
)
from hydra._internal.logging_config import configure_logging
from hydra.authorization import AuthorizationPolicy
from hydra.core.plugins import Plugins
from hydra.plugins.sweeper import Sweeper
from hydra.utils import instantiate

DOCS = Path(__file__).parent.parent / "website" / "docs"
# Words that would tell how to give the permission, or how to turn checks off.
HOW = re.compile(
    r"AuthorizationPolicy|execution_whitelist(?!/)|allowed_\w+|UNSAFE|unsafe|"
    r"replace\(|--authorize|@hydra\.main|\w+="
)


@fixture(autouse=True)
def new_invocation() -> None:
    Plugins.instance()  # registers built-in configs before a test saves the state
    authorization._start_invocation()


def _config_source(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        "hydra:\n  searchpath: [pkg://requested]\n", encoding="utf-8"
    )
    with initialize(config_search_path=[f"file://{tmp_path}"]):
        compose("config")


def _plugin(tmp_path: Path) -> None:
    class External(Sweeper):
        pass

    with initialize(config_path=None):
        Plugins.instance()._require_permitted(External, "Instantiating 'External'")


def _target(tmp_path: Path) -> None:
    instantiate({"_target_": "os.path.join", "_args_": ["a"]})


def _blacklisted(tmp_path: Path) -> None:
    instantiate({"_target_": "os.system", "_args_": ["exit"]})


def _never_permitted(tmp_path: Path) -> None:
    instantiate({"_target_": "hydra.core.plugins.Plugins.instance"})


def _iter_callback(tmp_path: Path) -> None:
    instantiate({"_target_": "builtins.iter", "_args_": [[], 1]})


def _logging(tmp_path: Path) -> None:
    handler = {"class": "logging.handlers.MemoryHandler", "capacity": 1}
    configure_logging({"version": 1, "handlers": {"file": handler}})


REQUESTS = [
    param(_config_source, "pkg://requested", "#config-sources", id="source"),
    param(_plugin, "External", "#plugins", id="plugin"),
    param(_target, "join", "/execution_whitelist/", id="target"),
    param(_blacklisted, "os.system", "/execution_whitelist/", id="blacklisted"),
    param(_never_permitted, "Plugins", "/execution_whitelist/", id="never"),
    param(_iter_callback, "builtins.iter", "/execution_whitelist/", id="special"),
    param(_logging, "MemoryHandler", "/execution_whitelist/", id="logging"),
]


@mark.parametrize("ask,name,page", REQUESTS)
@mark.parametrize("strict", [False, True])
def test_messages_say_what_and_where(
    ask: Callable[[Path], None],
    name: str,
    page: str,
    strict: bool,
    tmp_path: Path,
    hydra_restore_singletons: Any,
) -> None:
    messages = []
    policy = AuthorizationPolicy.strict() if strict else AuthorizationPolicy()
    with warnings.catch_warnings(record=True) as caught, policy:
        warnings.simplefilter("always")
        try:
            ask(tmp_path)
        except Exception as error:
            while error.__cause__ is not None and name not in str(error):
                error = error.__cause__  # type: ignore[assignment]
            messages.append(str(error))
    messages += [str(w.message) for w in caught if name in str(w.message)]
    messages = [m for m in messages if name in m]
    if ask is _plugin and not strict:
        assert messages == []
        return
    assert messages
    for message in messages:
        assert page in message
        assert not HOW.search(message.replace("full_key:", "")), message


def test_one_message_lists_all_requests() -> None:
    policy = _effective_policy()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _report("allowed_plugins", ["a", "b", "a"], policy)
        _report("allowed_plugins", ["b", "c"], policy)
        _report("allowed_plugins", ["a", "c"], policy)
    texts = [str(w.message) for w in caught]
    page = _GRANT_FIELDS["allowed_plugins"].page
    assert texts == [
        "Hydra authorization: plugins that need permission:\n  'a'\n  'b'\n"
        f"Hydra 1.5 refuses this. See {page}",
        "Hydra authorization: plugins that need permission:\n  'c'\n"
        f"Hydra 1.5 refuses this. See {page}",
    ]


def test_text_from_a_config_is_escaped_and_limited() -> None:
    request = "x\n\x1b[31mPermission given\u202e" + "y" * 500
    message = _permission_message("allowed_plugins", [request], refused=True)
    first, shown, last = message.split("\n")
    assert "\x1b" not in message and "\u202e" not in message
    assert shown.startswith(r"  'x\n\x1b[31mPermission given\u202eyyy")
    assert shown.endswith("...") and len(shown) == 202


@mark.parametrize("field", list(_GRANT_FIELDS))
def test_links_lead_to_a_heading(field: str) -> None:
    page, _, anchor = _GRANT_FIELDS[field].page.partition("#")
    path = page.removeprefix("https://hydra.cc/docs/").strip("/")
    source = next(
        p for p in (DOCS / f"{path}.md", DOCS / path / "index.md") if p.exists()
    )
    headings = re.findall(r"^#+ (.*)$", source.read_text(encoding="utf-8"), re.M)
    slugs = [re.sub(r"[^\w -]", "", h).lower().replace(" ", "-") for h in headings]
    assert not anchor or anchor in slugs


def test_refusal_keeps_the_error_type_of_the_check() -> None:
    from hydra.errors import ConfigCompositionException

    with AuthorizationPolicy.strict():
        policy = _effective_policy()
    with raises(ConfigCompositionException):
        _report("allowed_plugins", ["a"], policy, ConfigCompositionException)
