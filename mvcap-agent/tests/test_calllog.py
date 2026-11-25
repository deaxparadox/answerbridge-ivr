import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from livekit.agents import llm

import agent
import calllog
from calllog import CallLog, outcome_for, transcript_from_history

START = datetime(2026, 11, 17, 9, 0, 0, tzinfo=UTC)

# Every column the agent may send. `reviewed` and `notes` belong to the client and are never in this set.
COLUMNS = {
    "session_id", "job_id", "started_at", "ended_at", "duration_seconds", "caller_id",
    "request_type", "keywords", "people", "outcome", "transfer_target", "room_name",
    "close_reason", "user_turns", "transcript", "errors", "tts_chars_cached", "tts_chars_live",
}  # fmt: skip


def make() -> CallLog:
    return CallLog(
        caller_id="+19375551234",
        room_name="call-abc",
        session_id="RM_test123",
        job_id="AJ_test",
        started_at=START,
    )


# ---------------------------------------------------------------- the basics
def test_a_call_with_no_request_is_type_none_and_has_no_outcome_yet():
    row = make().row(START + timedelta(seconds=12))
    assert row["request_type"] == "none"
    assert row["duration_seconds"] == 12
    # nothing finished it and no session report was read: not reported as a hang-up
    assert row["outcome"] == "unknown"


def test_keyword_call_records_the_keyword_once():
    log = make()
    log.keyword("Attorney")
    log.keyword("Attorney")
    log.finish("transferred", "extension:157")
    row = log.row(START + timedelta(seconds=75))
    assert row["request_type"] == "keyword"
    assert row["keywords"] == ["Attorney"]
    assert row["transfer_target"] == "extension:157"
    assert row["outcome"] == "transferred"
    assert row["duration_seconds"] == 75
    assert row["caller_id"] == "+19375551234"


def test_directory_call_records_the_person():
    log = make()
    log.person("Daniel Franks")
    assert log.row()["request_type"] == "directory"
    assert log.row()["people"] == ["Daniel Franks"]


def test_the_first_request_decides_the_type():
    log = make()
    log.keyword("Fox Run")
    log.person("Daniel Franks")
    assert log.row()["request_type"] == "keyword"


# ---------------------------------------------------------------- the key
def test_the_row_is_keyed_by_the_livekit_session_id():
    assert make().row()["session_id"] == "RM_test123"


def test_without_a_session_id_the_room_name_and_start_make_the_key():
    log = CallLog(caller_id=None, room_name="call-abc", started_at=START)
    assert log.row()["session_id"] == f"call-abc-{int(START.timestamp())}"


# ---------------------------------------------------------------- columns
def test_a_finished_row_has_only_columns_the_table_has_and_never_the_clients_review_columns():
    log = make()
    log.attach_report(
        {"close_reason": "CR_PARTICIPANT_DISCONNECTED", "user_turns": 2}, []
    )
    row = log.row()
    assert set(row) == COLUMNS
    assert "reviewed" not in row and "notes" not in row


def test_a_row_written_before_the_report_leaves_the_report_columns_alone():
    """So an early write can never blank a transcript that a later or earlier write stored."""
    row = make().row()
    assert not {
        "close_reason",
        "user_turns",
        "transcript",
        "errors",
        "tts_chars_cached",
        "tts_chars_live",
    } & set(row)


def test_the_start_row_is_in_progress_and_has_no_review_columns():
    row = make().start_row()
    assert row["outcome"] == "in_progress" and row["duration_seconds"] == 0
    assert row["session_id"] == "RM_test123" and row["ended_at"] == row["started_at"]
    assert set(row) <= COLUMNS


# ---------------------------------------------------------------- why a call ended
@pytest.mark.parametrize(
    ("reason", "outcome"),
    [
        ("participant_disconnected", "caller_hung_up"),
        ("error", "error"),
        ("job_shutdown", "unknown"),
        ("user_initiated", "unknown"),
        ("task_completed", "unknown"),
        (None, "unknown"),
        ("", "unknown"),
    ],
)
def test_the_outcome_when_nothing_else_finished_the_call(reason, outcome):
    assert outcome_for(reason) == outcome


def test_only_a_session_closed_by_the_caller_leaving_is_a_hang_up():
    log = make()
    log.attach_report(
        {"close_reason": "CR_PARTICIPANT_DISCONNECTED", "user_turns": 0}, []
    )
    assert log.row()["outcome"] == "caller_hung_up"
    assert log.row()["close_reason"] == "participant_disconnected"
    assert log.row()["user_turns"] == 0  # the caller never said anything


def test_a_session_that_closed_on_an_error_is_an_error_not_a_hang_up():
    log = make()
    log.attach_report({"close_reason": "CR_ERROR", "errors": {"llm": 1}}, [])
    assert log.row()["outcome"] == "error" and log.row()["errors"] == {"llm": 1}


def test_an_explicit_outcome_is_never_replaced_by_the_close_reason():
    log = make()
    log.finish("transferred", "extension:102")
    log.attach_report({"close_reason": "CR_PARTICIPANT_DISCONNECTED"}, [])
    assert log.row()["outcome"] == "transferred"


# ---------------------------------------------------------------- the transcript
def history():
    return [
        llm.ChatMessage(role="system", content=["You are the receptionist."]),
        llm.ChatMessage(role="assistant", content=["Hello. How may I help you?"]),
        llm.ChatMessage(role="user", content=["I got a letter from PIP"]),
        llm.FunctionCall(call_id="c1", name="handle_request", arguments='{"keyword": "Utility Assistance"}'),
        llm.FunctionCallOutput(call_id="c1", name="handle_request", output='{"result": "asked"}', is_error=False),
        llm.ChatMessage(role="assistant", content=["Is your gas or electric service disconnected?"], interrupted=True),
        llm.ChatMessage(role="user", content=[""]),
    ]  # fmt: skip


def test_the_transcript_has_what_was_said_in_order_and_leaves_out_instructions_and_empty_turns():
    lines = transcript_from_history(history())
    assert [(e["role"], e.get("text") or e.get("name")) for e in lines] == [
        ("assistant", "Hello. How may I help you?"),
        ("user", "I got a letter from PIP"),
        ("tool", "handle_request"),
        ("assistant", "Is your gas or electric service disconnected?"),
    ]


def test_a_tool_call_carries_its_arguments_and_its_result_on_one_line():
    tool = transcript_from_history(history())[2]
    assert tool["args"] == {"keyword": "Utility Assistance"}
    assert tool["result"] == '{"result": "asked"}'


def test_an_interrupted_line_is_marked_and_every_line_has_a_timestamp():
    lines = transcript_from_history(history())
    assert lines[3]["interrupted"] is True and "interrupted" not in lines[0]
    assert all(e["at"].startswith("20") for e in lines)


def test_a_long_tool_result_is_cut_and_a_failed_tool_is_marked():
    items = [
        llm.FunctionCall(call_id="c9", name="find_person", arguments="not json"),
        llm.FunctionCallOutput(
            call_id="c9", name="find_person", output="x" * 1000, is_error=True
        ),
    ]
    (tool,) = transcript_from_history(items)
    assert len(tool["result"]) == calllog.TOOL_RESULT_LIMIT
    assert tool["error"] is True and tool["args"] == "not json"


def test_an_empty_history_gives_an_empty_transcript():
    assert transcript_from_history([]) == []


# ---------------------------------------------------------------- writing to the database
class FakeTable:
    def __init__(self):
        self.calls = []

    def upsert(self, row, **options):
        self.calls.append((row, options))
        return self

    def execute(self):
        return None


@pytest.fixture
def table(monkeypatch):
    fake = FakeTable()
    monkeypatch.setattr(
        calllog, "get_supabase", lambda: SimpleNamespace(table=lambda name: fake)
    )
    return fake


def test_the_start_row_never_replaces_a_row_that_already_exists(table):
    asyncio.run(make().start())
    ((row, options),) = table.calls
    assert (
        options["ignore_duplicates"] is True and options["on_conflict"] == "session_id"
    )
    assert row["outcome"] == "in_progress"


def test_the_finished_row_replaces_the_row_with_the_same_session_id(table):
    log = make()
    log.finish("ended")
    asyncio.run(log.save())
    ((row, options),) = table.calls
    assert (
        options["ignore_duplicates"] is False and options["on_conflict"] == "session_id"
    )
    assert row["outcome"] == "ended"


def test_a_failed_write_is_swallowed_so_the_call_is_never_affected(monkeypatch):
    def boom():
        raise RuntimeError("supabase is down")

    monkeypatch.setattr(calllog, "get_supabase", boom)
    asyncio.run(make().start())
    asyncio.run(make().save())  # neither raises


def test_a_write_that_hangs_is_cut_off(monkeypatch, table):
    monkeypatch.setattr(calllog, "SAVE_TIMEOUT_SECONDS", 0.05)

    def slow():
        import time

        time.sleep(0.5)
        return SimpleNamespace(table=lambda name: table)

    monkeypatch.setattr(calllog, "get_supabase", slow)
    asyncio.run(
        make().save()
    )  # returns after the timeout instead of waiting for the database


# ---------------------------------------------------------------- the session-end hook in the agent
def fake_report(items, close_reason="CR_PARTICIPANT_DISCONNECTED", user_turns=1):
    return SimpleNamespace(
        chat_history=SimpleNamespace(items=items),
        to_dict=lambda **kwargs: {
            "close_reason": close_reason,
            "user_turns": user_turns,
            "errors": {},
        },
    )


def test_the_session_end_hook_saves_the_transcript_and_the_close_reason(
    monkeypatch, table
):
    log = make()
    agent._CALL_LOGS["AJ_test"] = log
    ctx = SimpleNamespace(
        job=SimpleNamespace(id="AJ_test"),
        make_session_report=lambda: fake_report(history()),
    )
    asyncio.run(agent.save_session_report(ctx))
    ((row, _),) = table.calls
    assert (
        row["close_reason"] == "participant_disconnected"
        and row["outcome"] == "caller_hung_up"
    )
    assert [e["role"] for e in row["transcript"]] == [
        "assistant",
        "user",
        "tool",
        "assistant",
    ]
    agent._CALL_LOGS.pop("AJ_test", None)


def test_the_session_end_hook_does_nothing_without_a_phone_caller(table):
    ctx = SimpleNamespace(
        job=SimpleNamespace(id="AJ_console"), make_session_report=lambda: 1 / 0
    )
    asyncio.run(agent.save_session_report(ctx))
    assert table.calls == []


def test_a_report_that_cannot_be_read_still_saves_the_call(monkeypatch, table):
    log = make()
    log.finish("transferred", "extension:102")
    agent._CALL_LOGS["AJ_test"] = log

    def broken():
        raise RuntimeError("Cannot prepare report, no AgentSession was found")

    ctx = SimpleNamespace(job=SimpleNamespace(id="AJ_test"), make_session_report=broken)
    asyncio.run(agent.save_session_report(ctx))
    ((row, _),) = table.calls
    assert row["outcome"] == "transferred" and "transcript" not in row
    agent._CALL_LOGS.pop("AJ_test", None)
