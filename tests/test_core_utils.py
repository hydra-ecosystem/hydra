# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import builtins
import copy
import pickle
import sys
import threading
import traceback
from typing import Any, cast

from omegaconf import OmegaConf, open_dict
from pytest import fixture, importorskip, mark, raises

from hydra._internal.config_loader_impl import ConfigLoaderImpl
from hydra._internal.execution_policy import _get_active_execution_whitelist
from hydra._internal.utils import create_config_search_path
from hydra.core import utils
from hydra.core.hydra_config import HydraConfig
from hydra.types import HydraContext, RunMode


class NonRoundtripError(Exception):
    def __init__(self) -> None:
        super().__init__("non-roundtrip failure")


class NoteDroppingError(Exception):
    def __reduce__(self) -> Any:
        return type(self), self.args


class CausePreservingError(Exception):
    def __reduce__(self) -> Any:
        return type(self), self.args, {"cause": self.__cause__}


class ContextPreservingError(Exception):
    def __reduce__(self) -> Any:
        return type(self), self.args, {"context": self.__context__}


class MessageChangingError(Exception):
    def __reduce__(self) -> Any:
        return type(self), ("changed message",), {"__notes__": self.__notes__}


class ArgsChangingError(Exception):
    def __reduce__(self) -> Any:
        return type(self), (str(self),)


class OverridingTracebackError(Exception):
    def with_traceback(self, tb: Any) -> Any:
        raise RuntimeError("custom with_traceback called")


class RejectingTracebackAssignmentError(Exception):
    def __setattr__(self, name: str, value: Any) -> None:
        if name == "__traceback__":
            raise RuntimeError("custom traceback setter called")
        super().__setattr__(name, value)


class InterruptingReducerError(Exception):
    def __reduce__(self) -> Any:
        raise KeyboardInterrupt("reducer interrupted")


class OneShotReducerError(Exception):
    def __reduce__(self) -> Any:
        calls = getattr(self, "reduce_calls", 0) + 1
        self.reduce_calls = calls
        if calls > 1:
            raise KeyboardInterrupt("reducer called twice")
        return type(self), self.args


class SecondLoadFailureError(Exception):
    load_count = 0

    def __reduce__(self) -> Any:
        return type(self), self.args, {}

    def __setstate__(self, state: Any) -> None:
        type(self).load_count += 1
        if type(self).load_count > 1:
            raise ValueError("second exception load failed")


class InterruptingNotesError(Exception):
    def __getattribute__(self, name: str) -> Any:
        if name == "__notes__":
            raise KeyboardInterrupt("notes unavailable")
        return super().__getattribute__(name)


class InterruptingNoteList(list[str]):
    def __iter__(self) -> Any:
        raise RuntimeError("note iteration unavailable")


class FalseyNoteList(list[Any]):
    def __bool__(self) -> bool:
        return False


def test_accessing_hydra_config(hydra_restore_singletons: Any) -> Any:
    utils.setup_globals()

    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("pkg://hydra.test_utils.configs")
    )
    cfg = config_loader.load_configuration(
        config_name="accessing_hydra_config", run_mode=RunMode.RUN, overrides=[]
    )
    HydraConfig.instance().set_config(cfg)
    with open_dict(cfg):
        del cfg["hydra"]
    assert cfg.job_name == "UNKNOWN_NAME"
    assert cfg.config_name == "accessing_hydra_config"


def test_py_version_resolver(hydra_restore_singletons: Any, monkeypatch: Any) -> Any:
    monkeypatch.setattr(sys, "version_info", (3, 8, 2))
    utils.setup_globals()
    assert OmegaConf.create({"key": "${python_version:}"}).key == "3.8"
    assert OmegaConf.create({"key": "${python_version:major}"}).key == "3"
    assert OmegaConf.create({"key": "${python_version:minor}"}).key == "3.8"
    assert OmegaConf.create({"key": "${python_version:micro}"}).key == "3.8.2"


def test_run_job_reestablishes_execution_whitelist(monkeypatch: Any) -> None:
    expected = ("tests.test_core_utils.Allowed",)
    sentinel = object()

    def fake_run_job(**kwargs: Any) -> object:
        assert _get_active_execution_whitelist() == expected
        return sentinel

    monkeypatch.setattr(utils, "_run_job", fake_run_job)
    hydra_context = HydraContext(
        config_loader=cast(Any, object()),
        callbacks=cast(Any, object()),
        execution_whitelist=expected,
    )

    result = utils.run_job(
        task_function=cast(Any, object()),
        config=OmegaConf.create(),
        job_dir_key="unused",
        job_subdir_key=None,
        hydra_context=hydra_context,
    )

    assert result is sentinel
    assert _get_active_execution_whitelist() is None


def test_job_return_preserves_traceback_after_pickle() -> None:
    job_return = utils.JobReturn(
        overrides=["job=0"],
        status=utils.JobStatus.FAILED,
    )
    try:
        raise ValueError("remote failure")
    except ValueError as error:
        if hasattr(error, "add_note"):
            error.add_note("full_key: foo")
        job_return.return_value = error
        job_return._remote_traceback = utils._serialize_traceback(error.__traceback__)
        expected_traceback = job_return._remote_traceback

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    with raises(ValueError, match="remote failure") as exc_info:
        restored.return_value

    assert exc_info.value.__cause__ is None
    if hasattr(exc_info.value, "add_note"):
        assert exc_info.value.__notes__ == ["full_key: foo"]
    reconstructed = traceback.extract_tb(exc_info.value.__traceback__)
    assert [
        (frame.filename, frame.name, frame.lineno)
        for frame in reconstructed[-len(expected_traceback) :]
    ] == expected_traceback

    formatted = "".join(
        traceback.TracebackException.from_exception(exc_info.value).format()
    )
    assert "test_job_return_preserves_traceback_after_pickle" in formatted
    assert "ValueError: remote failure" in formatted


def test_job_return_bypasses_custom_with_traceback_after_pickle() -> None:
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = OverridingTracebackError("remote failure")
    job_return._remote_traceback = []

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    with raises(OverridingTracebackError, match="remote failure"):
        restored.return_value


@mark.parametrize(
    "error",
    [NonRoundtripError(), ValueError("unpickleable state")],
)
def test_job_return_transports_non_picklable_exception(error: Exception) -> None:
    if isinstance(error, ValueError):
        setattr(error, "callback", threading.Lock())
    error.__cause__ = ValueError("remote cause")
    if hasattr(error, "add_note"):
        error.add_note("full_key: foo")
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error
    job_return._remote_exception_chain = utils._serialize_exception_chain(error)
    job_return._remote_traceback = []
    assert job_return._return_value is error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data
    with raises(RuntimeError, match=rf"Remote .*\.{type(error).__name__}") as exc_info:
        restored.return_value
    assert str(exc_info.value.__cause__) == "remote cause"
    if hasattr(error, "add_note"):
        assert exc_info.value.__notes__ == ["full_key: foo"]


def test_job_return_preserves_exception_with_nan_arg() -> None:
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = ValueError(float("nan"))

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    with raises(ValueError, match="nan"):
        restored.return_value


def test_job_return_drops_non_string_notes() -> None:
    error = ValueError("remote failure")
    setattr(error, "__notes__", ["full_key: foo", {"unsafe": "note"}])
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    assert job_return._return_value is error
    assert error.__notes__ == ["full_key: foo", {"unsafe": "note"}]
    with raises(RuntimeError, match="Remote builtins.ValueError") as exc_info:
        restored.return_value
    assert getattr(exc_info.value, "__notes__", []) == (
        ["full_key: foo"] if hasattr(BaseException, "add_note") else []
    )


@mark.skipif(sys.version_info < (3, 11), reason="Exception notes require Python 3.11")
def test_job_return_preserves_notes_with_custom_reducer() -> None:
    error = NoteDroppingError("remote failure")
    error.add_note("full_key: foo")
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    assert job_return._return_value is error
    with raises(
        RuntimeError, match="Remote tests.test_core_utils.NoteDroppingError"
    ) as exc_info:
        restored.return_value
    assert exc_info.value.__notes__ == ["full_key: foo"]


def test_job_return_drops_non_string_notes_on_custom_chained_cause() -> None:
    cause = ValueError("remote cause")
    setattr(cause, "__notes__", ["full_key: nested", {"unsafe": "note"}])
    error = CausePreservingError("remote failure")
    error.__cause__ = cause
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error
    job_return._remote_traceback = []
    job_return._remote_exception_chain = utils._serialize_exception_chain(error)

    serialized = pickle.dumps(job_return)

    assert b"unsafe" not in serialized
    assert job_return._return_value is error
    restored = pickle.loads(serialized)  # nosec B301: trusted test data
    with raises(
        RuntimeError, match="Remote tests.test_core_utils.CausePreservingError"
    ) as exc_info:
        restored.return_value
    assert getattr(exc_info.value.__cause__, "__notes__", []) == (
        ["full_key: nested"] if hasattr(BaseException, "add_note") else []
    )


@mark.skipif(sys.version_info < (3, 11), reason="Exception notes require Python 3.11")
def test_job_return_preserves_duplicate_notes_in_chained_cause() -> None:
    cause = ValueError("remote cause")
    cause.add_note("detail")
    cause.add_note("detail")
    error = ValueError("remote failure")
    error.__cause__ = cause
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error
    job_return._remote_traceback = []
    job_return._remote_exception_chain = utils._serialize_exception_chain(error)

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    with raises(ValueError, match="remote failure") as exc_info:
        restored.return_value
    assert exc_info.value.__cause__ is not None
    assert exc_info.value.__cause__.__notes__ == ["detail", "detail"]


def test_job_return_preserves_cloudpickle_only_error() -> None:
    cloudpickle = importorskip("cloudpickle")

    class LocalError(Exception):
        pass

    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = LocalError("remote failure")

    restored = cloudpickle.loads(cloudpickle.dumps(job_return))

    assert type(restored._return_value).__name__ == "LocalError"
    assert str(restored._return_value) == "remote failure"


def test_job_return_uses_standard_pickle_for_builtin_error(monkeypatch: Any) -> None:
    cloudpickle = importorskip("cloudpickle")

    def fail_dumps(*args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("cloudpickle should not serialize built-in exceptions")

    monkeypatch.setattr(cloudpickle, "dumps", fail_dumps)
    error = RuntimeError("launcher failure")
    error.__cause__ = ValueError("launcher cause")
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    assert type(restored._return_value) is RuntimeError
    assert str(restored._return_value) == "launcher failure"


@mark.skipif(sys.version_info < (3, 11), reason="Exception notes require Python 3.11")
def test_job_return_preserves_message_with_custom_reducer() -> None:
    error = MessageChangingError("original message")
    error.add_note("full_key: foo")
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    assert job_return._return_value is error
    with raises(RuntimeError, match="original message") as exc_info:
        restored.return_value
    assert exc_info.value.__notes__ == ["full_key: foo"]


def test_job_return_falls_back_when_args_change_without_message_change() -> None:
    error = ArgsChangingError(1, 2)
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    assert job_return._return_value is error
    with raises(RuntimeError, match="Remote tests.test_core_utils.ArgsChangingError"):
        restored.return_value


def test_job_return_drops_non_string_notes_in_suppressed_context() -> None:
    context = ValueError("hidden context")
    setattr(context, "__notes__", ["full_key: hidden", {"unsafe": "note"}])
    error = ContextPreservingError("visible failure")
    error.__context__ = context
    error.__suppress_context__ = True
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error
    job_return._remote_traceback = []
    job_return._remote_exception_chain = utils._serialize_exception_chain(error)

    serialized = pickle.dumps(job_return)

    assert b"unsafe" not in serialized
    restored = pickle.loads(serialized)  # nosec B301: trusted test data
    with raises(RuntimeError, match="visible failure"):
        restored.return_value


def test_job_return_falls_back_when_reducer_raises_base_exception() -> None:
    error = InterruptingReducerError("remote failure")
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    assert job_return._return_value is error
    with raises(
        RuntimeError, match="Remote tests.test_core_utils.InterruptingReducerError"
    ):
        restored.return_value


def test_job_return_does_not_reduce_exception_twice() -> None:
    error = OneShotReducerError("remote failure")
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    assert job_return._return_value is error
    assert error.reduce_calls == 1
    with raises(OneShotReducerError, match="remote failure"):
        restored.return_value


def test_job_return_falls_back_when_second_exception_load_fails() -> None:
    SecondLoadFailureError.load_count = 0
    error = SecondLoadFailureError("remote failure")
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    assert job_return._return_value is error
    assert SecondLoadFailureError.load_count == 2
    with raises(
        RuntimeError, match="Remote tests.test_core_utils.SecondLoadFailureError"
    ):
        restored.return_value


@mark.skipif(sys.version_info < (3, 11), reason="Exception notes require Python 3.11")
def test_job_return_falls_back_when_exception_notes_interrupt() -> None:
    error = InterruptingNotesError("remote failure")
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    assert job_return._return_value is error
    with raises(
        RuntimeError, match="Remote tests.test_core_utils.InterruptingNotesError"
    ):
        restored.return_value


@mark.skipif(sys.version_info < (3, 11), reason="Exception notes require Python 3.11")
def test_job_return_drops_custom_exception_note_list() -> None:
    error = ValueError("remote failure")
    setattr(error, "__notes__", InterruptingNoteList(["safe note"]))
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    with raises(RuntimeError, match="Remote builtins.ValueError") as exc_info:
        restored.return_value
    assert getattr(exc_info.value, "__notes__", []) == []


@mark.skipif(sys.version_info < (3, 11), reason="Exception notes require Python 3.11")
def test_job_return_drops_falsey_custom_exception_note_list() -> None:
    error = ValueError("remote failure")
    setattr(error, "__notes__", FalseyNoteList([{"unsafe": "note"}]))
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    serialized = pickle.dumps(job_return)
    restored = pickle.loads(serialized)  # nosec B301: trusted test data

    assert b"unsafe" not in serialized
    with raises(RuntimeError, match="Remote builtins.ValueError"):
        restored.return_value


def test_job_return_from_older_state_without_remote_traceback_fields() -> None:
    job_return = utils.JobReturn(
        overrides=["job=0"],
        status=utils.JobStatus.FAILED,
    )
    job_return.return_value = ValueError("old failure")
    del job_return.__dict__["_remote_traceback"]
    del job_return.__dict__["_remote_exception_chain"]
    del job_return.__dict__["_remote_exception_group"]

    restored = utils.JobReturn.__new__(utils.JobReturn)
    restored.__setstate__(job_return.__dict__.copy())

    with raises(ValueError, match="old failure"):
        restored.return_value


def test_legacy_serialized_exception_node_without_notes() -> None:
    legacy_node = ("builtins", "ValueError", "old failure", True, [], [], [])
    restored = utils._deserialize_exception_node(cast(Any, legacy_node))
    assert type(restored).__name__ == "ValueError"
    assert str(restored) == "old failure"


def test_job_return_preserves_exception_chain_after_pickle() -> None:
    job_return = utils.JobReturn(
        overrides=["job=0"],
        status=utils.JobStatus.FAILED,
    )
    try:
        try:
            raise ValueError("remote cause")
        except ValueError as cause:
            if hasattr(cause, "add_note"):
                cause.add_note("full_key: nested")
            raise RuntimeError("remote failure") from cause
    except RuntimeError as error:
        job_return.return_value = error
        job_return._remote_traceback = utils._serialize_traceback(error.__traceback__)
        job_return._remote_exception_chain = utils._serialize_exception_chain(error)

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    with raises(RuntimeError, match="remote failure") as exc_info:
        restored.return_value

    cause = exc_info.value.__cause__
    assert cause is not None
    assert type(cause).__name__ == "ValueError"
    if hasattr(cause, "add_note"):
        assert cause.__notes__ == ["full_key: nested"]
    formatted = "".join(
        traceback.TracebackException.from_exception(exc_info.value).format()
    )
    assert "ValueError: remote cause" in formatted
    assert "The above exception was the direct cause" in formatted
    assert "RuntimeError: remote failure" in formatted


@mark.skipif(sys.version_info < (3, 11), reason="ExceptionGroup requires Python 3.11")
def test_job_return_drops_non_string_group_member_notes() -> None:
    exception_group_type = cast(Any, getattr(builtins, "ExceptionGroup"))
    member = ValueError("member failure")
    setattr(member, "__notes__", ["full_key: child", {"unsafe": "note"}])
    error = exception_group_type("remote group", [member])
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error
    job_return._remote_exception_group = utils._serialize_exception_group(error)

    serialized = pickle.dumps(job_return)
    assert b"unsafe" not in serialized
    restored = pickle.loads(serialized)  # nosec B301: trusted test data
    with raises(RuntimeError, match="Remote builtins.ExceptionGroup"):
        restored.return_value


@mark.skipif(sys.version_info < (3, 11), reason="ExceptionGroup requires Python 3.11")
def test_job_return_falls_back_when_group_member_message_changes() -> None:
    exception_group_type = cast(Any, getattr(builtins, "ExceptionGroup"))
    member = MessageChangingError("original message")
    member.add_note("full_key: child")
    error = exception_group_type("remote group", [member])
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error
    job_return._remote_exception_group = utils._serialize_exception_group(error)

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    assert job_return._return_value is error
    with raises(RuntimeError, match="Remote builtins.ExceptionGroup"):
        restored.return_value


@mark.skipif(sys.version_info < (3, 11), reason="ExceptionGroup requires Python 3.11")
def test_job_return_preserves_exception_group_tracebacks_after_pickle() -> None:
    exception_group_type = cast(Any, getattr(builtins, "ExceptionGroup"))

    def member_failure() -> None:
        try:
            raise ValueError("member cause")
        except ValueError as cause:
            raise RuntimeError("member failure") from cause

    job_return = utils.JobReturn(
        overrides=["job=0"],
        status=utils.JobStatus.FAILED,
    )
    try:
        try:
            member_failure()
        except RuntimeError as member:
            nested = exception_group_type("nested group", [member])
            raise exception_group_type("remote group", [nested])
    except Exception as error:
        job_return.return_value = error
        job_return._remote_traceback = utils._serialize_traceback(error.__traceback__)
        job_return._remote_exception_chain = utils._serialize_exception_chain(error)
        job_return._remote_exception_group = utils._serialize_exception_group(error)

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    with raises(exception_group_type, match="remote group") as exc_info:
        restored.return_value

    formatted = "".join(
        traceback.TracebackException.from_exception(exc_info.value).format()
    )
    assert "ValueError: member cause" in formatted
    assert "The above exception was the direct cause" in formatted
    assert "in member_failure" in formatted
    assert "RuntimeError: member failure" in formatted


@mark.skipif(sys.version_info < (3, 11), reason="ExceptionGroup requires Python 3.11")
def test_job_return_bypasses_group_member_traceback_setter() -> None:
    exception_group_type = cast(Any, getattr(builtins, "ExceptionGroup"))
    member = RejectingTracebackAssignmentError("member failure")
    error = exception_group_type("remote group", [member])
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error
    job_return._remote_traceback = []
    job_return._remote_exception_group = utils._serialize_exception_group(error)

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    with raises(exception_group_type, match="remote group"):
        restored.return_value


@mark.skipif(sys.version_info < (3, 11), reason="ExceptionGroup requires Python 3.11")
def test_job_return_preserves_local_exception_group_member() -> None:
    importorskip("cloudpickle")
    exception_group_type = cast(Any, getattr(builtins, "ExceptionGroup"))

    class LocalError(Exception):
        pass

    error = exception_group_type("remote group", [LocalError("member failure")])
    job_return = utils.JobReturn(status=utils.JobStatus.FAILED)
    job_return.return_value = error

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    with raises(exception_group_type, match="remote group") as exc_info:
        restored.return_value
    assert isinstance(exc_info.value.exceptions[0], LocalError)


@mark.skipif(sys.version_info < (3, 11), reason="ExceptionGroup requires Python 3.11")
def test_job_return_preserves_chained_exception_group_after_pickle() -> None:
    exception_group_type = cast(Any, getattr(builtins, "ExceptionGroup"))

    def member_failure() -> None:
        raise ValueError("member failure")

    job_return = utils.JobReturn(
        overrides=["job=0"],
        status=utils.JobStatus.FAILED,
    )
    try:
        try:
            member_failure()
        except ValueError as member:
            raise exception_group_type("cause group", [member])
    except Exception as cause:
        try:
            raise RuntimeError("remote failure") from cause
        except RuntimeError as error:
            job_return.return_value = error
            job_return._remote_traceback = utils._serialize_traceback(
                error.__traceback__
            )
            job_return._remote_exception_chain = utils._serialize_exception_chain(error)

    restored = pickle.loads(pickle.dumps(job_return))  # nosec B301: trusted test data

    with raises(RuntimeError, match="remote failure") as exc_info:
        restored.return_value

    cause = exc_info.value.__cause__
    assert isinstance(cause, exception_group_type)
    formatted = "".join(
        traceback.TracebackException.from_exception(exc_info.value).format()
    )
    assert "ExceptionGroup: cause group" in formatted
    assert "in member_failure" in formatted
    assert "ValueError: member failure" in formatted


def test_run_job_handles_unprintable_chained_exception(
    hydra_restore_singletons: Any, tmp_path: Any
) -> None:
    class BrokenCause(Exception):
        def __str__(self) -> str:
            raise RuntimeError("broken __str__")

    completed = []

    class RecordingCallbacks:
        def on_job_start(self, **kwargs: Any) -> None:
            pass

        def on_job_end(self, **kwargs: Any) -> None:
            completed.append(kwargs["job_return"])

    def task_function(_: Any) -> None:
        try:
            raise BrokenCause()
        except BrokenCause as cause:
            raise ValueError("task failure") from cause

    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("pkg://hydra.test_utils.configs")
    )
    cfg = config_loader.load_configuration(
        config_name="compose",
        run_mode=RunMode.RUN,
        overrides=[f"hydra.run.dir={tmp_path}", "hydra.output_subdir=null"],
    )
    result = utils.run_job(
        task_function=task_function,
        config=cfg,
        job_dir_key="hydra.run.dir",
        job_subdir_key=None,
        hydra_context=HydraContext(
            config_loader=config_loader,
            callbacks=cast(Any, RecordingCallbacks()),
        ),
        configure_logging=False,
    )

    assert result.status is utils.JobStatus.FAILED
    assert completed == [result]

    restored = pickle.loads(pickle.dumps(result))  # nosec B301: trusted test data
    with raises(ValueError, match="task failure") as exc_info:
        restored.return_value

    formatted = "".join(
        traceback.TracebackException.from_exception(exc_info.value).format()
    )
    assert "BrokenCause: <exception message unavailable>" in formatted
    assert "ValueError: task failure" in formatted


def test_run_job_preserves_task_exception_when_error_logging_fails(
    hydra_restore_singletons: Any, tmp_path: Any, monkeypatch: Any
) -> None:
    task_error = RuntimeError("task failure")

    def fail_logging() -> None:
        raise ValueError("error logging failed")

    def fail_flushing() -> None:
        raise ValueError("logger flushing failed")

    monkeypatch.setattr(utils, "_log_job_error_to_file", fail_logging)
    monkeypatch.setattr(utils, "_flush_loggers", fail_flushing)

    def task_function(_: Any) -> None:
        raise task_error

    class RecordingCallbacks:
        def on_job_start(self, **kwargs: Any) -> None:
            pass

        def on_job_end(self, **kwargs: Any) -> None:
            pass

    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("pkg://hydra.test_utils.configs")
    )
    cfg = config_loader.load_configuration(
        config_name="compose",
        run_mode=RunMode.RUN,
        overrides=[f"hydra.run.dir={tmp_path}", "hydra.output_subdir=null"],
    )
    result = utils.run_job(
        task_function=task_function,
        config=cfg,
        job_dir_key="hydra.run.dir",
        job_subdir_key=None,
        hydra_context=HydraContext(
            config_loader=config_loader,
            callbacks=cast(Any, RecordingCallbacks()),
        ),
        configure_logging=False,
    )

    assert result.status is utils.JobStatus.FAILED
    assert result._return_value is task_error
    assert result._remote_traceback
    assert result._remote_exception_chain == []
    with raises(RuntimeError, match="task failure") as exc_info:
        result.return_value
    assert exc_info.value is task_error
    assert any(
        frame.name == "task_function"
        for frame in traceback.extract_tb(task_error.__traceback__)
    )


def test_run_job_calls_job_end_on_system_exit(
    hydra_restore_singletons: Any, tmp_path: Any, monkeypatch: Any
) -> None:
    events = []
    completed = []

    class RecordingCallbacks:
        def on_job_start(self, **kwargs: Any) -> None:
            events.append("start")

        def on_job_end(self, **kwargs: Any) -> None:
            events.append("end")
            completed.append(kwargs["job_return"])

    def task_function(_: Any) -> None:
        raise SystemExit(3)

    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("pkg://hydra.test_utils.configs")
    )
    cfg = config_loader.load_configuration(
        config_name="compose",
        run_mode=RunMode.RUN,
        overrides=[f"hydra.run.dir={tmp_path}", "hydra.output_subdir=null"],
    )

    def fail_flushing() -> None:
        raise ValueError("logger flushing failed")

    monkeypatch.setattr(utils, "_flush_loggers", fail_flushing)
    with raises(SystemExit) as exc_info:
        utils.run_job(
            task_function=task_function,
            config=cfg,
            job_dir_key="hydra.run.dir",
            job_subdir_key=None,
            hydra_context=HydraContext(
                config_loader=config_loader,
                callbacks=cast(Any, RecordingCallbacks()),
            ),
            configure_logging=False,
        )

    assert events == ["start", "end"]
    assert len(completed) == 1
    job_return = completed[0]
    assert job_return.status is utils.JobStatus.FAILED
    assert job_return._return_value is exc_info.value
    assert utils._take_job_return_handoff(exc_info.value) is job_return
    assert not hasattr(exc_info.value, "job_return")
    assert (
        sum(
            frame.name == "_run_job"
            for frame in traceback.extract_tb(exc_info.value.__traceback__)
        )
        == 1
    )


def test_run_job_does_not_handoff_job_return_when_job_end_exits(
    hydra_restore_singletons: Any, tmp_path: Any
) -> None:
    job_end_error = SystemExit(3)
    completed = []

    class ExitingCallbacks:
        def on_job_start(self, **kwargs: Any) -> None:
            pass

        def on_job_end(self, **kwargs: Any) -> None:
            completed.append(kwargs["job_return"])
            raise job_end_error

    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("pkg://hydra.test_utils.configs")
    )
    cfg = config_loader.load_configuration(
        config_name="compose",
        run_mode=RunMode.RUN,
        overrides=[f"hydra.run.dir={tmp_path}", "hydra.output_subdir=null"],
    )

    with raises(SystemExit) as exc_info:
        utils.run_job(
            task_function=lambda _: "completed",
            config=cfg,
            job_dir_key="hydra.run.dir",
            job_subdir_key=None,
            hydra_context=HydraContext(
                config_loader=config_loader,
                callbacks=cast(Any, ExitingCallbacks()),
            ),
            configure_logging=False,
        )

    assert exc_info.value is job_end_error
    assert len(completed) == 1
    assert completed[0].status is utils.JobStatus.COMPLETED
    assert utils._take_job_return_handoff(job_end_error) is None


def test_run_job_propagates_flush_system_exit_after_task_exception(
    hydra_restore_singletons: Any, tmp_path: Any, monkeypatch: Any
) -> None:
    task_error = RuntimeError("task failure")
    flush_error = SystemExit(3)
    events = []
    completed = []

    class RecordingCallbacks:
        def on_job_start(self, **kwargs: Any) -> None:
            events.append("start")

        def on_job_end(self, **kwargs: Any) -> None:
            events.append("end")
            completed.append(kwargs["job_return"])

    def task_function(_: Any) -> None:
        raise task_error

    def fail_flushing() -> None:
        raise flush_error

    monkeypatch.setattr(utils, "_flush_loggers", fail_flushing)
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("pkg://hydra.test_utils.configs")
    )
    cfg = config_loader.load_configuration(
        config_name="compose",
        run_mode=RunMode.RUN,
        overrides=[f"hydra.run.dir={tmp_path}", "hydra.output_subdir=null"],
    )

    with raises(SystemExit) as exc_info:
        utils.run_job(
            task_function=task_function,
            config=cfg,
            job_dir_key="hydra.run.dir",
            job_subdir_key=None,
            hydra_context=HydraContext(
                config_loader=config_loader,
                callbacks=cast(Any, RecordingCallbacks()),
            ),
            configure_logging=False,
        )

    assert exc_info.value is flush_error
    assert events == ["start", "end"]
    assert len(completed) == 1
    job_return = completed[0]
    assert job_return.status is utils.JobStatus.FAILED
    assert job_return._return_value is task_error
    assert utils._take_job_return_handoff(flush_error) is job_return


def test_run_job_preserves_task_keyboard_interrupt_when_flush_exits(
    hydra_restore_singletons: Any, tmp_path: Any, monkeypatch: Any
) -> None:
    task_error = KeyboardInterrupt("task interrupted")
    job_returns = []

    def task_function(_: Any) -> None:
        raise task_error

    class RecordingCallbacks:
        def on_job_start(self, **kwargs: Any) -> None:
            pass

        def on_job_end(self, **kwargs: Any) -> None:
            job_returns.append(kwargs["job_return"])

    def fail_flushing() -> None:
        raise SystemExit(3)

    monkeypatch.setattr(utils, "_flush_loggers", fail_flushing)
    config_loader = ConfigLoaderImpl(
        config_search_path=create_config_search_path("pkg://hydra.test_utils.configs")
    )
    cfg = config_loader.load_configuration(
        config_name="compose",
        run_mode=RunMode.RUN,
        overrides=[f"hydra.run.dir={tmp_path}", "hydra.output_subdir=null"],
    )

    with raises(KeyboardInterrupt) as exc_info:
        utils.run_job(
            task_function=task_function,
            config=cfg,
            job_dir_key="hydra.run.dir",
            job_subdir_key=None,
            hydra_context=HydraContext(
                config_loader=config_loader,
                callbacks=cast(Any, RecordingCallbacks()),
            ),
            configure_logging=False,
        )

    assert exc_info.value is task_error
    assert len(job_returns) == 1
    job_return = job_returns[0]
    assert job_return.status is utils.JobStatus.FAILED
    assert job_return._return_value is task_error
    assert utils._take_job_return_handoff(task_error) is job_return
    frames = traceback.extract_tb(task_error.__traceback__)
    assert any(frame.name == "task_function" for frame in frames)
    assert sum(frame.name == "_run_job" for frame in frames) == 1


def test_run_job_inherits_policy_without_transported_whitelist(
    monkeypatch: Any,
) -> None:
    from hydra._internal.execution_policy import execution_whitelist

    expected = ("tests.test_core_utils.Allowed",)

    def fake_run_job(**kwargs: Any) -> None:
        assert _get_active_execution_whitelist() == expected

    monkeypatch.setattr(utils, "_run_job", fake_run_job)
    hydra_context = HydraContext(
        config_loader=cast(Any, object()), callbacks=cast(Any, object())
    )
    with execution_whitelist(expected):
        utils.run_job(
            task_function=cast(Any, object()),
            config=OmegaConf.create(),
            job_dir_key="unused",
            job_subdir_key=None,
            hydra_context=hydra_context,
        )


def _restricted_state() -> Any:
    from hydra._internal.authorization import AuthorizationPolicy
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton

    # Discover afresh under the policy so its selection travels to workers.
    Singleton._instances.pop(Plugins, None)
    with AuthorizationPolicy(
        allowed_plugins=[],
        allowed_search_path_entries=[],
        legacy_plugin_discovery=False,
    ):
        Plugins.instance().discover()
        state = copy.deepcopy(Singleton.get_state())
    # The bootstrap itself crosses process boundaries with the trusted pickler.
    payload = pickle.dumps(state["authorization_bootstrap"])
    bootstrap = pickle.loads(payload)  # nosec B301: trusted test data
    assert bootstrap == state["authorization_bootstrap"]
    return {**state, "authorization_bootstrap": bootstrap}


def test_worker_context_installs_policy_and_restores_worker(
    hydra_restore_singletons: Any,
) -> None:
    from omegaconf.basecontainer import BaseContainer

    from hydra._internal.authorization import (
        _AUTHORIZATION_FRAMES,
        _effective_policy,
        authorization_worker_context,
    )
    from hydra.core.singleton import Singleton

    state = _restricted_state()
    bootstrap = state["authorization_bootstrap"]
    frames = _AUTHORIZATION_FRAMES.get()
    instances, resolvers = Singleton._instances, BaseContainer._resolvers
    with raises(RuntimeError, match="job failed"):
        with authorization_worker_context(bootstrap):
            assert _effective_policy() == bootstrap.policy
            Singleton.set_state(state)
            assert Singleton._instances is not instances
            raise RuntimeError("job failed")
    assert _AUTHORIZATION_FRAMES.get() == frames
    assert Singleton._instances is instances
    assert BaseContainer._resolvers is resolvers


def test_worker_restore_reuses_parent_selection(
    hydra_restore_singletons: Any, monkeypatch: Any
) -> None:
    from hydra._internal.authorization import authorization_worker_context
    from hydra._internal.core_plugins.basic_launcher import BasicLauncher
    from hydra.core import plugins as plugins_module
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton
    from hydra.plugins.launcher import Launcher

    state = _restricted_state()

    def no_worker_discovery(**kwargs: Any) -> Any:
        raise AssertionError("worker restore must not rediscover plugins")

    monkeypatch.setattr(plugins_module, "entry_points", no_worker_discovery)
    with authorization_worker_context(state["authorization_bootstrap"]):
        Singleton.set_state(state)
        assert Plugins.instance().discover(Launcher) == [BasicLauncher]


def test_set_state_refuses_restricted_snapshot_without_worker_context(
    hydra_restore_singletons: Any,
) -> None:
    from hydra.core.singleton import Singleton
    from hydra.errors import HydraException

    state = _restricted_state()
    with raises(HydraException, match="authorization_worker_context"):
        Singleton.set_state(state)


def test_set_state_refuses_to_drop_a_session_policy(
    hydra_restore_singletons: Any,
) -> None:
    from hydra import initialize
    from hydra._internal.authorization import AuthorizationPolicy, _effective_policy
    from hydra.core.singleton import Singleton
    from hydra.errors import HydraException

    with initialize(authorization=AuthorizationPolicy(allowed_search_path_entries=[])):
        state = copy.deepcopy(Singleton.get_state())
        instances = Singleton._instances
        with raises(HydraException, match="authorization_worker_context"):
            Singleton.set_state(state)
        assert Singleton._instances is instances
        assert _effective_policy().granted("allowed_search_path_entries") == ()


@fixture
def session_policy() -> Any:
    from hydra import initialize
    from hydra._internal.authorization import AuthorizationPolicy, _effective_policy
    from hydra._internal.core_plugins.basic_launcher import BasicLauncher
    from hydra.core.global_hydra import GlobalHydra
    from hydra.core.plugins import Plugins
    from hydra.plugins.launcher import Launcher

    class Before(BasicLauncher):
        pass

    class During(BasicLauncher):
        pass

    checked = AuthorizationPolicy(allowed_search_path_entries=[], allowed_plugins=[])
    with checked:
        Plugins.instance().register(Before)
        session = initialize()
    with session:
        Plugins.instance().register(During)
        yield
        assert {Before, During} <= set(Plugins.instance().discover(Launcher))
        # hydra_restore_singletons has been torn down and kept this session.
        assert _effective_policy().granted("allowed_search_path_entries") == ()
        assert GlobalHydra.instance().is_initialized()
    assert _effective_policy().granted("allowed_search_path_entries") != ()
    assert not GlobalHydra.instance().is_initialized()


def test_restore_fixture_keeps_an_outer_session(
    session_policy: Any, hydra_restore_singletons: Any
) -> None:
    from hydra.core.global_hydra import GlobalHydra

    GlobalHydra.instance().clear()


def test_worker_restore_covers_threads_until_the_job_ends(
    hydra_restore_singletons: Any,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from hydra._internal.authorization import (
        _effective_policy,
        authorization_worker_context,
    )
    from hydra.core.global_hydra import GlobalHydra
    from hydra.core.singleton import Singleton

    def in_thread() -> Any:
        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(_effective_policy).result()

    state = _restricted_state()
    policy = state["authorization_bootstrap"].policy
    before = in_thread()
    assert before != policy
    with authorization_worker_context(state["authorization_bootstrap"]):
        Singleton.set_state(state)
        assert in_thread() == policy
        # A job may clear GlobalHydra; its policy still applies.
        GlobalHydra.instance().clear()
        assert in_thread() == _effective_policy() == policy
    assert in_thread() == before


def test_restore_outside_a_worker_does_not_outlive_its_scope(
    hydra_restore_singletons: Any,
) -> None:
    from hydra._internal.authorization import AuthorizationPolicy, _effective_policy
    from hydra.core.singleton import Singleton

    before = _effective_policy()
    with AuthorizationPolicy(allowed_search_path_entries=[]):
        Singleton.set_state(copy.deepcopy(Singleton.get_state()))
    assert _effective_policy() == before


def test_policies_leave_no_context_state_behind() -> None:
    from contextvars import copy_context

    from hydra._internal.authorization import AuthorizationPolicy

    with AuthorizationPolicy():
        pass
    before = len(copy_context())
    for _ in range(3):
        with AuthorizationPolicy():
            pass
    assert len(copy_context()) == before


def test_restoring_an_earlier_state_ends_a_later_session(
    hydra_restore_singletons: Any,
) -> None:
    from hydra import initialize
    from hydra._internal.authorization import AuthorizationPolicy, _effective_policy
    from hydra.core.global_hydra import GlobalHydra
    from hydra.core.singleton import Singleton

    # hydra_restore_singletons relies on this when a test leaves a session open.
    before = _effective_policy()
    state = copy.deepcopy(Singleton.get_state())
    initialize(authorization=AuthorizationPolicy(allowed_plugins=[]))
    Singleton.set_state(state)
    assert not GlobalHydra.instance().is_initialized()
    assert _effective_policy() == before


def test_authorization_policy_can_be_copied_and_pickled() -> None:
    from hydra._internal.authorization import _effective_policy
    from hydra.authorization import LEGACY, AuthorizationPolicy, replace

    policy = AuthorizationPolicy(
        allowed_search_path_entries=["pkg://a"], allowed_plugins=replace(["p"])
    )
    with policy:
        expected = _effective_policy()
        payload = pickle.dumps(policy)
        restored = pickle.loads(payload)  # nosec B301: trusted test data
    for copied in (restored, copy.copy(policy), copy.deepcopy(policy)):
        assert _effective_policy().allowed_plugins is LEGACY
        with copied:
            assert _effective_policy() == expected


def test_plugin_rediscovery_rebuilds_config_source_schemes(
    hydra_restore_singletons: Any,
) -> None:
    from hydra._internal.sources_registry import SourcesRegistry
    from hydra.core.plugins import Plugins
    from hydra.plugins.config_source import ConfigSource

    class StaleSource(ConfigSource):  # type: ignore[misc]
        @staticmethod
        def scheme() -> str:
            return "stale"

    SourcesRegistry.instance().types["stale"] = StaleSource
    plugins = Plugins.instance()
    plugins._discovery_policy = None
    plugins.discover()
    assert "stale" not in SourcesRegistry.instance().types
    assert {"file", "pkg", "structured"} <= set(SourcesRegistry.instance().types)


def test_discovery_returns_policy_with_registrations_made_during_import(
    hydra_restore_singletons: Any, monkeypatch: Any
) -> None:
    from hydra._internal.core_plugins.basic_launcher import BasicLauncher
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton

    Singleton._instances.pop(Plugins, None)
    plugins = Plugins.instance()
    initialize = plugins._initialize

    def register_during_discovery() -> None:
        initialize()
        plugins._baseline_grants.append(BasicLauncher)

    monkeypatch.setattr(plugins, "_initialize", register_during_discovery)
    policy = plugins._current_policy()
    assert any(c is BasicLauncher for c in policy.registered_plugins)


@mark.parametrize("selector", ["1bad:Plugin", "pkg.mod:not-valid", "pkg..mod:X"])
def test_plugin_selector_parts_must_be_identifiers(
    hydra_restore_singletons: Any, selector: str
) -> None:
    from hydra._internal.authorization import AuthorizationPolicy
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton
    from hydra.errors import HydraException

    Singleton._instances.pop(Plugins, None)
    with AuthorizationPolicy(allowed_plugins=[selector]):
        with raises(HydraException, match="Invalid plugin selector"):
            Plugins.instance().discover()


def test_in_process_worker_accepts_outer_scope_registrations(
    hydra_restore_singletons: Any,
) -> None:
    from hydra._internal.authorization import (
        AuthorizationPolicy,
        authorization_worker_context,
    )
    from hydra._internal.core_plugins.basic_launcher import BasicLauncher
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton

    class ScopedLauncher(BasicLauncher):
        pass

    Singleton._instances.pop(Plugins, None)
    with AuthorizationPolicy(allowed_search_path_entries=[]):
        Plugins.instance().register(ScopedLauncher)
        state = copy.deepcopy(Singleton.get_state())
        # A sequential backend runs the job in the caller's own context.
        with authorization_worker_context(state["authorization_bootstrap"]):
            Singleton.set_state(state)
            assert ScopedLauncher in Plugins.instance().discover()


def test_worker_bootstrap_transports_unsafe_value_per_category(
    hydra_restore_singletons: Any,
) -> None:
    from hydra._internal.authorization import (
        LEGACY,
        UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
        AuthorizationPolicy,
        _effective_policy,
        authorization_worker_context,
    )
    from hydra.core.plugins import Plugins

    with AuthorizationPolicy(
        allowed_search_path_entries=UNSAFE_DISABLE_AUTHORIZATION_CHECKS
    ):
        payload = pickle.dumps(Plugins._worker_bootstrap())
    bootstrap = pickle.loads(payload)  # nosec B301: trusted test data
    with authorization_worker_context(bootstrap):
        policy = _effective_policy()
        assert policy.allowed_search_path_entries is UNSAFE_DISABLE_AUTHORIZATION_CHECKS
        assert policy.allowed_plugins is LEGACY


def test_in_process_restore_accepts_baseline_plugin_grants(
    hydra_restore_singletons: Any,
) -> None:
    from hydra._internal.authorization import AuthorizationPolicy
    from hydra._internal.core_plugins.basic_launcher import BasicLauncher
    from hydra.core.plugins import Plugins
    from hydra.core.singleton import Singleton

    class AppLauncher(BasicLauncher):
        pass

    Singleton._instances.pop(Plugins, None)
    # Registered outside any scope: an application baseline grant.
    Plugins.instance().register(AppLauncher)
    with AuthorizationPolicy(allowed_search_path_entries=[]):
        state = copy.deepcopy(Singleton.get_state())
        Singleton.set_state(state)
