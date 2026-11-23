"""After a blind (REFER) transfer is accepted, the room is deleted at once; never before, never on failure."""

import asyncio
from types import SimpleNamespace

import pytest

import transfer
from agent import Receptionist
from dataset import Target
from store import load_snapshot
from transfer import TransferResult

PHONE = Target("phone", "+19012456492")


class FakeSip:
    def __init__(self, error=None):
        self.error, self.calls = error, []

    async def transfer_sip_participant(self, request):
        self.calls.append(request)
        if self.error:
            raise self.error


class FakeCtx:
    def __init__(self, sip, delete_error=None):
        self.api = SimpleNamespace(sip=sip)
        self.room = SimpleNamespace(name="call-test")
        self.events, self.delete_error = [], delete_error
        sip.events = self.events

    async def delete_room(self):
        self.events.append("delete_room")
        if self.delete_error:
            raise self.delete_error


@pytest.fixture
def ds():
    return load_snapshot()


def refer(monkeypatch, ds, sip, ctx=None):
    ctx = ctx or FakeCtx(sip)
    monkeypatch.setattr(transfer, "get_job_context", lambda: ctx)
    caller = SimpleNamespace(identity="sip_caller")
    return asyncio.run(transfer._refer(ds, PHONE, caller)), ctx


def test_an_accepted_refer_is_reported_as_blind(monkeypatch, ds):
    result, _ = refer(monkeypatch, ds, FakeSip())
    assert result.ok and result.blind and not result.bridged


def test_a_failed_refer_is_not_blind(monkeypatch, ds):
    result, ctx = refer(monkeypatch, ds, FakeSip(error=RuntimeError("boom")))
    assert not result.ok and not result.blind
    assert ctx.events == []  # nothing deleted: the caller is still on the line


def test_the_dry_run_and_bridge_results_are_not_blind():
    assert not TransferResult(True, dry_run=True).blind
    assert not TransferResult(True, bridged=True).blind


def test_end_room_deletes_the_room(monkeypatch):
    ctx = FakeCtx(FakeSip())
    monkeypatch.setattr(transfer, "get_job_context", lambda: ctx)
    asyncio.run(transfer.end_room())
    assert ctx.events == ["delete_room"]


def test_end_room_never_raises_if_the_room_is_already_gone(monkeypatch):
    ctx = FakeCtx(FakeSip(), delete_error=RuntimeError("room not found"))
    monkeypatch.setattr(transfer, "get_job_context", lambda: ctx)
    asyncio.run(transfer.end_room())  # must not raise
    assert ctx.events == ["delete_room"]


def test_end_room_without_a_job_context_does_nothing(monkeypatch):
    monkeypatch.setattr(transfer, "get_job_context", lambda: None)
    asyncio.run(transfer.end_room())


# ---------------------------------------------------------------- the agent's side
@pytest.fixture
def bot(monkeypatch, ds):
    bot = Receptionist.__new__(Receptionist)
    bot.ds, bot.log, bot.events = ds, None, []
    monkeypatch.setattr(
        bot, "_note", lambda outcome, target=None: bot.events.append(f"note:{outcome}")
    )
    monkeypatch.setattr(bot, "_stop_listening", lambda result: None)

    async def end():
        bot.events.append("end_room")

    monkeypatch.setattr("agent.end_room", end)
    return bot


def run_transfer(monkeypatch, bot, result):
    async def fake(ds, target):
        return result

    monkeypatch.setattr("agent.transfer_call", fake)
    asyncio.run(bot._transfer(PHONE))


def test_the_room_is_deleted_after_a_blind_transfer_and_after_the_outcome_is_noted(
    monkeypatch, bot
):
    run_transfer(monkeypatch, bot, TransferResult(True, blind=True))
    assert bot.events == ["note:transferred", "end_room"]


def test_the_room_is_not_deleted_after_a_bridge_or_a_dry_run(monkeypatch, bot):
    run_transfer(monkeypatch, bot, TransferResult(True, bridged=True))
    run_transfer(monkeypatch, bot, TransferResult(True, dry_run=True))
    assert "end_room" not in bot.events


def test_the_room_is_not_deleted_when_the_transfer_failed(monkeypatch, bot):
    async def fail_over(reason):
        bot.events.append("fail_over")

    monkeypatch.setattr(bot, "_fail_over", fail_over)
    run_transfer(monkeypatch, bot, TransferResult(False, reason="busy"))
    assert bot.events == ["note:transfer_failed", "fail_over"]


def test_a_blind_transfer_to_the_human_fallback_also_deletes_the_room(monkeypatch, bot):
    async def fake(ds, target):
        return TransferResult(True, blind=True)

    monkeypatch.setattr("agent.transfer_call", fake)
    asyncio.run(bot._fail_over("busy"))
    assert bot.events == ["note:escalated", "end_room"]
