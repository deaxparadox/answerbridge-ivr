"""Silent callers are asked once if they are there, then the call ends (2026-11-25: 38% of minutes)."""

import asyncio
from types import SimpleNamespace

import idle


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


class FakeSession:
    def __init__(self):
        self.handlers = {}

    def on(self, name, handler):
        self.handlers[name] = handler

    def emit(self, name, event=None):
        self.handlers[name](event)


def run(script, prompt_after=5.0, hangup_after=3.0):
    """Drive the watch: `script` is called with (clock, session, said) and advances time as it likes."""
    said = []
    clock, session = Clock(), FakeSession()

    async def prompt():
        said.append("prompt")

    async def hang():
        said.append("hangup")

    async def main():
        watch = idle.IdleWatch(session, prompt, hang, prompt_after, hangup_after, clock)
        watch.CHECK = 0
        idle.CHECK_SECONDS = 0.001
        watch.start()
        await script(clock, session, said)
        watch.stop()

    asyncio.run(main())
    return said


async def settle():
    await asyncio.sleep(0.02)


def state(name):
    return SimpleNamespace(new_state=name)


def test_silence_is_asked_about_then_ends_the_call():
    async def script(clock, session, said):
        clock.now = 6
        await settle()
        assert said == ["prompt"]
        await settle()
        assert said == ["prompt"]  # the question has only just been said
        clock.now = 8
        await settle()
        assert said == ["prompt"]  # 2 s since the question
        clock.now = 9.5
        await settle()
        assert said == ["prompt", "hangup"]

    run(script)


def test_nothing_is_counted_while_the_agent_is_busy():
    async def script(clock, session, said):
        session.emit(
            "agent_state_changed", state("thinking")
        )  # a tool, such as a transfer
        clock.now = 600
        await settle()
        assert said == []

    run(script)


def test_the_caller_speaking_starts_the_count_again():
    async def script(clock, session, said):
        clock.now = 4
        session.emit("user_input_transcribed", SimpleNamespace())
        clock.now = 8
        await settle()
        assert said == []  # 4 s since the caller last spoke
        clock.now = 10
        await settle()
        assert said == ["prompt"]
        session.emit("agent_state_changed", state("speaking"))
        session.emit("user_input_transcribed", SimpleNamespace())  # they answered
        clock.now = 11
        session.emit("agent_state_changed", state("listening"))
        clock.now = 30
        await settle()
        assert said == ["prompt", "prompt"]  # asked afresh, not hung up on

    run(script)


def test_a_closed_session_stops_the_watch():
    async def script(clock, session, said):
        session.emit("close")
        clock.now = 100
        await settle()
        assert said == []

    run(script)


def test_a_failing_prompt_does_not_raise():
    said = []
    clock, session = Clock(), FakeSession()

    async def prompt():
        raise RuntimeError("voice down")

    async def hang():
        said.append("hangup")

    async def main():
        idle.CHECK_SECONDS = 0.001
        watch = idle.IdleWatch(session, prompt, hang, 5, 3, clock)
        watch.start()
        clock.now = 6
        await settle()
        assert watch._task.done()
        watch.stop()

    asyncio.run(main())
    assert said == []


def test_settings_are_read_safely():
    assert not idle.enabled(None) and not idle.enabled("false") and idle.enabled(True)
    assert idle.seconds("30", 25) == 30
    assert (
        idle.seconds(None, 25) == 25
        and idle.seconds(-4, 25) == 25
        and idle.seconds("x", 25) == 25
    )
