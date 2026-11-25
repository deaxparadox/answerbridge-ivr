"""The record of one call: who called, what they asked for, how it ended, and what was said.

One row per phone call in public.calls, keyed by the LiveKit session ID (the RM_... ID the client sees
in Agent Insights). The row is written when the call starts (outcome `in_progress`, so a call that never
finishes stays visible) and rewritten when the session ends and again when the call really ends, with the
transcript and the reason the session closed. The client's own columns, `reviewed` and `notes`, are never
sent, so the agent cannot overwrite a review.
A failed write is logged and never affects the call.
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from supabase_client import get_supabase

logger = logging.getLogger("mvcap-agent")

SAVE_TIMEOUT_SECONDS = 8  # the end-of-call write must never hold up the shutdown
TOOL_RESULT_LIMIT = 300  # characters of a tool's result kept in the transcript
# Why the agent session closed -> what happened to the call, when nothing else says so.
OUTCOME_BY_CLOSE_REASON = {
    "participant_disconnected": "caller_hung_up",
    "error": "error",
}


def outcome_for(close_reason: str | None) -> str:
    """The outcome of a call that never reached a transfer or an end of its own.

    Only a session closed because the caller left counts as a hang-up; anything else (an error, a
    redeploy, a missing report) is reported as such instead of as a hang-up."""
    return OUTCOME_BY_CLOSE_REASON.get((close_reason or "").lower(), "unknown")


def _iso(timestamp: float | None) -> str | None:
    if not timestamp:
        return None
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="milliseconds")


def _json_or_text(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def transcript_from_history(items: list[Any]) -> list[dict]:
    """The conversation as a plain list: what the caller and the agent said, and the tools the agent used.

    Spoken lines are {at, role: user|assistant, text, interrupted?}. A tool the agent called is
    {at, role: tool, name, args, result, error?}. Instructions and empty items are left out."""
    entries: list[dict] = []
    calls: dict[str, dict] = {}
    for item in items:
        kind = getattr(item, "type", None)
        if kind == "message":
            text = item.text_content
            if item.role not in ("user", "assistant") or not text:
                continue
            entry = {"at": _iso(item.created_at), "role": item.role, "text": text}
            if item.interrupted:
                entry["interrupted"] = True
            entries.append(entry)
        elif kind == "function_call":
            entry = {
                "at": _iso(item.created_at),
                "role": "tool",
                "name": item.name,
                "args": _json_or_text(item.arguments),
            }
            calls[item.call_id] = entry
            entries.append(entry)
        elif kind == "function_call_output":
            entry = calls.get(item.call_id)
            if entry is None:
                entry = {"at": _iso(item.created_at), "role": "tool", "name": item.name}
                entries.append(entry)
            entry["result"] = str(item.output or "")[:TOOL_RESULT_LIMIT]
            if item.is_error:
                entry["error"] = True
    return entries


@dataclass
class CallLog:
    caller_id: str | None
    room_name: str
    session_id: str | None = (
        None  # LiveKit room session ID (RM_...); the table's primary key
    )
    job_id: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    request_type: str = "none"
    keywords: list[str] = field(default_factory=list)
    people: list[str] = field(default_factory=list)
    outcome: str = "in_progress"
    transfer_target: str | None = None
    close_reason: str | None = None
    user_turns: int | None = None
    transcript: list[dict] | None = None
    errors: dict | None = None
    tts_chars_cached: int = (
        0  # characters played from stored audio instead of synthesized
    )
    tts_chars_live: int | None = None

    @property
    def key(self) -> str:
        """The row's primary key. The room session ID; the room name and start if LiveKit gave none."""
        return self.session_id or f"{self.room_name}-{int(self.started_at.timestamp())}"

    def keyword(self, keyword: str) -> None:
        if keyword not in self.keywords:
            self.keywords.append(keyword)
        if self.request_type == "none":
            self.request_type = "keyword"

    def person(self, name: str) -> None:
        if name not in self.people:
            self.people.append(name)
        if self.request_type == "none":
            self.request_type = "directory"

    def finish(self, outcome: str, target: str | None = None) -> None:
        self.outcome = outcome
        if target:
            self.transfer_target = target

    def attach_report(self, report: dict, transcript: list[dict]) -> None:
        """Keep what the session report says about the call: why it closed, and what was said."""
        reason = str(report.get("close_reason") or "")
        self.close_reason = reason.removeprefix("CR_").lower() or None
        self.user_turns = report.get("user_turns")
        self.errors = report.get("errors")
        self.transcript = transcript
        # Everything the agent said that was not played from the cache was synthesized (and paid for).
        spoken = sum(len(e["text"]) for e in transcript if e.get("role") == "assistant")
        self.tts_chars_live = max(0, spoken - self.tts_chars_cached)

    def row(self, ended_at: datetime | None = None) -> dict:
        ended_at = ended_at or datetime.now(UTC)
        outcome = (
            outcome_for(self.close_reason)
            if self.outcome == "in_progress"
            else self.outcome
        )
        row = {
            "session_id": self.key,
            "job_id": self.job_id,
            "started_at": self.started_at.isoformat(),
            "ended_at": ended_at.isoformat(),
            "duration_seconds": max(
                0, round((ended_at - self.started_at).total_seconds())
            ),
            "caller_id": self.caller_id,
            "request_type": self.request_type,
            "keywords": self.keywords,
            "people": self.people,
            "outcome": outcome,
            "transfer_target": self.transfer_target,
            "room_name": self.room_name,
        }
        # Only once the session report has been read: an earlier write must not blank them.
        if self.close_reason is not None or self.transcript is not None:
            row.update(
                close_reason=self.close_reason,
                user_turns=self.user_turns,
                transcript=self.transcript,
                errors=self.errors,
                tts_chars_cached=self.tts_chars_cached,
                tts_chars_live=self.tts_chars_live,
            )
        return row

    def start_row(self) -> dict:
        """The row written when the call begins: nothing has happened yet, so it is in progress."""
        return {
            "session_id": self.key,
            "job_id": self.job_id,
            "started_at": self.started_at.isoformat(),
            "ended_at": self.started_at.isoformat(),
            "duration_seconds": 0,
            "caller_id": self.caller_id,
            "request_type": "none",
            "outcome": "in_progress",
            "room_name": self.room_name,
        }

    async def _write(self, row: dict, *, keep_existing: bool = False) -> None:
        def write() -> None:
            get_supabase().table("calls").upsert(
                row,
                on_conflict="session_id",
                ignore_duplicates=keep_existing,
                returning="minimal",
                default_to_null=False,
            ).execute()

        await asyncio.wait_for(asyncio.to_thread(write), SAVE_TIMEOUT_SECONDS)

    async def start(self) -> None:
        """Write the in-progress row. It never replaces a row that already holds the finished call."""
        try:
            await self._write(self.start_row(), keep_existing=True)
        except Exception:
            logger.exception("could not write the start of the call record")

    async def save(self) -> None:
        """Write the finished call: the outcome, the real end of the call, and what was said."""
        row = self.row()
        try:
            await self._write(row)
            logger.info(
                "call logged: %s",
                {k: row[k] for k in ("request_type", "outcome")}
                | {"close_reason": self.close_reason, "turns": self.user_turns},
            )
        except Exception:
            logger.exception("could not save the call record")
