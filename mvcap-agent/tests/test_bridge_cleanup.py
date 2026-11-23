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
        self.remote_participants = {}  # identity -> participant, as in the real room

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

    async def run(*participants, known=()):
        transfer._end_room_when_a_leg_leaves(known)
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


def test_a_bridge_with_both_legs_present_keeps_the_room(monkeypatch):
    ctx, run = watch(monkeypatch)
    ctx.room.remote_participants = {
        "caller": leg(SIP, "caller"),
        "office": leg(SIP, "office"),
    }
    asyncio.run(run(known=["caller", "office"]))
    assert ctx.deleted == 0


def test_room_ends_if_the_caller_hung_up_before_the_watch_started(monkeypatch):
    """The caller gave up while the office rang: the other leg must not be left in an empty call."""
    ctx, run = watch(monkeypatch)
    ctx.room.remote_participants = {"office": leg(SIP, "office")}
    asyncio.run(run(known=["caller", "office"]))
    assert ctx.deleted == 1


def test_room_ends_if_the_office_leg_hung_up_before_the_watch_started(monkeypatch):
    ctx, run = watch(monkeypatch)
    ctx.room.remote_participants = {"caller": leg(SIP, "caller")}
    asyncio.run(run(known=["caller", "office"]))
    assert ctx.deleted == 1


def test_a_leg_that_never_showed_up_is_not_treated_as_a_leg_that_left(monkeypatch):
    """The safety rule: not seeing the transfer leg yet must never end a call that is working."""
    ctx, run = watch(monkeypatch)
    ctx.room.remote_participants = {"caller": leg(SIP, "caller")}
    asyncio.run(run(known=["caller"]))
    assert ctx.deleted == 0


def test_without_known_legs_the_watch_only_reacts_to_events(monkeypatch):
    ctx, run = watch(monkeypatch)
    asyncio.run(run())
    assert ctx.deleted == 0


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


# ---------------------------------------------------------------- the whole bridge flow
class FakeSip:
    def __init__(self, ctx, appears_after=0.0):
        self.ctx, self.appears_after = ctx, appears_after
        self.tasks = []  # keeps the late join alive until it runs

    async def create_sip_participant(self, request):
        async def join():
            await asyncio.sleep(self.appears_after)
            self.ctx.room.remote_participants[request.participant_identity] = (
                SimpleNamespace(
                    kind=SIP, identity=request.participant_identity, attributes={}
                )
            )

        if self.appears_after:
            self.tasks.append(asyncio.ensure_future(join()))
        else:
            await join()


def bridge(monkeypatch, appears_after=0.0, caller_stays=True, visible_seconds=0.3):
    from dataset import Target
    from store import load_snapshot

    ctx = FakeCtx()
    ctx.api = SimpleNamespace(sip=FakeSip(ctx, appears_after))
    ctx.room.name = "call-test"
    caller = SimpleNamespace(kind=SIP, identity="sip_caller", attributes={})
    if caller_stays:
        ctx.room.remote_participants["sip_caller"] = caller
    monkeypatch.setattr(transfer, "get_job_context", lambda: ctx)
    monkeypatch.setenv("LIVEKIT_SIP_OUTBOUND_TRUNK", "ST_test")
    monkeypatch.setattr(transfer, "LEG_VISIBLE_SECONDS", visible_seconds)

    async def go():
        result = await transfer._bridge(
            load_snapshot(), Target("phone", "+19012456492"), caller
        )
        await asyncio.sleep(0.05)
        return result

    return asyncio.run(go()), ctx


def test_a_normal_bridge_is_left_alone(monkeypatch):
    result, ctx = bridge(monkeypatch)
    assert result.ok and result.bridged
    assert ctx.deleted == 0


def test_a_transfer_leg_that_shows_up_late_does_not_end_a_working_call(monkeypatch):
    result, ctx = bridge(monkeypatch, appears_after=0.15)
    assert result.ok and ctx.deleted == 0


def test_a_transfer_leg_that_never_shows_up_does_not_end_the_call(monkeypatch):
    result, ctx = bridge(monkeypatch, appears_after=5, visible_seconds=0.05)
    assert result.ok and ctx.deleted == 0


def test_the_caller_hanging_up_during_the_dial_ends_the_room(monkeypatch):
    result, ctx = bridge(monkeypatch, caller_stays=False)
    assert result.ok and ctx.deleted == 1
