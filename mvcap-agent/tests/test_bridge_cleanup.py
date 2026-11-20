import asyncio
from types import SimpleNamespace

from livekit import rtc

import transfer
from agent import Receptionist
from transfer import TransferResult

SIP = rtc.ParticipantKind.PARTICIPANT_KIND_SIP
AGENT = rtc.ParticipantKind.PARTICIPANT_KIND_AGENT


class FakeRoom:
    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler


class FakeCtx:
    def __init__(self):
        self.room = FakeRoom()
        self.deleted = 0

    async def delete_room(self):
        self.deleted += 1


def leg(kind, identity="leg"):
    return SimpleNamespace(kind=kind, identity=identity)


def watch(monkeypatch):
    ctx = FakeCtx()
    monkeypatch.setattr(transfer, "get_job_context", lambda: ctx)

    async def run(*participants):
        transfer._end_room_when_a_leg_leaves()
        for p in participants:
            ctx.room.handlers["participant_disconnected"](p)
        await asyncio.sleep(0)

    return ctx, run


def test_room_ends_when_the_office_leg_hangs_up(monkeypatch):
    ctx, run = watch(monkeypatch)
    asyncio.run(run(leg(SIP, "transfer-caller")))
    assert ctx.deleted == 1


def test_room_ends_when_the_caller_hangs_up_first(monkeypatch):
    ctx, run = watch(monkeypatch)
    asyncio.run(run(leg(SIP, "caller")))
    assert ctx.deleted == 1


def test_a_non_phone_participant_leaving_does_not_end_the_room(monkeypatch):
    ctx, run = watch(monkeypatch)
    asyncio.run(run(leg(AGENT)))
    assert ctx.deleted == 0


class FakeSession:
    def __init__(self):
        self.shutdowns = []

    def shutdown(self, *, drain=True):
        self.shutdowns.append(drain)


def receptionist():
    bot = Receptionist.__new__(Receptionist)
    bot._session = FakeSession()
    return bot


def test_agent_stops_listening_after_a_bridge(monkeypatch):
    bot = receptionist()
    monkeypatch.setattr(Receptionist, "session", property(lambda self: self._session))
    bot._stop_listening(TransferResult(True, bridged=True))
    assert bot._session.shutdowns == [False]


def test_agent_keeps_listening_after_a_blind_transfer_or_dry_run(monkeypatch):
    bot = receptionist()
    monkeypatch.setattr(Receptionist, "session", property(lambda self: self._session))
    bot._stop_listening(TransferResult(True))
    bot._stop_listening(TransferResult(True, dry_run=True))
    assert bot._session.shutdowns == []
