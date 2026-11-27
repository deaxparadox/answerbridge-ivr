"""On 2026-11-23 ElevenLabs ran out of credits and Gemini hit its daily limit: every call was silent.
The agent must always have a last-resort voice, and must pass a caller to a person if no voice works."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from livekit.agents import llm, stt, tts

import agent
from agent import Receptionist
from dataset import Target
from store import load_snapshot


# ---------------------------------------------------------------- the voice list
def voices(adapter):
    """The module of each voice, in order, e.g. livekit.plugins.elevenlabs.tts."""
    return [type(v).__module__ for v in adapter._tts_instances]


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv("ELEVEN_API_KEY", "x")
    monkeypatch.setenv("ELEVEN_VOICE_ID", "v")
    monkeypatch.setenv("GOOGLE_API_KEY", "g")


def test_the_voice_list_ends_with_livekit_inference_so_it_never_runs_out_of_voices(
    keys,
):
    adapter = agent.build_tts()
    assert isinstance(adapter, tts.FallbackAdapter)
    names = voices(adapter)
    assert "elevenlabs" in names[0]
    assert "google" in names[1]
    assert "inference" in names[-1]
    assert len(names) == 3


def test_without_elevenlabs_or_gemini_keys_livekit_inference_still_speaks(monkeypatch):
    for key in ("ELEVEN_API_KEY", "ELEVEN_VOICE_ID", "GOOGLE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    assert "inference" in type(agent.build_tts()).__module__


def test_only_one_retry_per_voice_so_a_broken_voice_costs_the_caller_little(keys):
    assert agent.build_tts()._max_retry_per_tts == 1


# ---------------------------------------------------------------- when no voice works
@pytest.fixture
def bot(monkeypatch):
    bot = Receptionist.__new__(Receptionist)
    bot.ds, bot.log, bot.events = load_snapshot(), None, []
    monkeypatch.setattr(
        bot,
        "_note",
        lambda outcome, target=None: bot.events.append(("note", outcome, str(target))),
    )
    monkeypatch.setattr(
        bot, "_stop_listening", lambda result: bot.events.append(("stop", None, None))
    )

    async def end_room():
        bot.events.append(("end_room", None, None))

    async def hang_up():
        bot.events.append(("hang_up", None, None))

    monkeypatch.setattr("agent.end_room", end_room)
    monkeypatch.setattr("agent.hang_up", hang_up)
    return bot


def transfers(monkeypatch, bot, ok=True, blind=True):
    sent = []

    async def fake(ds, target):
        sent.append(target)
        return SimpleNamespace(
            ok=ok, blind=blind, bridged=False, dry_run=False, reason="busy"
        )

    monkeypatch.setattr("agent.transfer_call", fake)
    return sent


def test_a_caller_with_no_voice_is_passed_to_the_human_number_without_a_word(
    monkeypatch, bot
):
    sent = transfers(monkeypatch, bot)

    async def no_speech(parts):
        raise AssertionError("nothing can be spoken when no voice works")

    monkeypatch.setattr(bot, "_say", no_speech)
    asyncio.run(bot.voice_failed())
    human = Target("phone", bot.ds.setting("human_fallback_number"))
    assert sent == [human]
    assert [e[0] for e in bot.events] == ["note", "stop", "end_room"]
    assert bot.events[0][1] == "escalated"


def test_the_hand_over_happens_once_however_many_errors_follow(monkeypatch, bot):
    sent = transfers(monkeypatch, bot)

    async def run():
        await bot.voice_failed()
        await bot.voice_failed()
        await bot.voice_failed()

    asyncio.run(run())
    assert len(sent) == 1


def test_if_the_hand_over_fails_the_call_is_ended_rather_than_left_silent(
    monkeypatch, bot
):
    transfers(monkeypatch, bot, ok=False)
    asyncio.run(bot.voice_failed())
    assert ("hang_up", None, None) in bot.events
    assert bot.events[0][1] == "transfer_failed"


def test_without_a_human_number_the_call_is_ended_not_left_silent(monkeypatch, bot):
    bot.ds.settings["human_fallback_number"] = None
    sent = transfers(monkeypatch, bot)
    asyncio.run(bot.voice_failed())
    assert sent == [] and ("hang_up", None, None) in bot.events


# ---------------------------------------------------------------- which errors count
def error_event(error):
    return SimpleNamespace(error=error)


def tts_error(recoverable):
    return tts.TTSError(
        timestamp=time.time(),
        label="fallback",
        error=RuntimeError("all TTSs failed"),
        recoverable=recoverable,
    )


def run_handler(bot, event):
    async def go():
        task = agent.on_voice_error(bot, event)
        if task:
            await task
        return task

    return asyncio.run(go())


def test_an_unrecoverable_voice_error_triggers_the_hand_over(monkeypatch, bot):
    sent = transfers(monkeypatch, bot)
    assert run_handler(bot, error_event(tts_error(recoverable=False))) is not None
    assert len(sent) == 1


def test_a_recoverable_voice_error_is_left_to_livekits_own_retries(monkeypatch, bot):
    sent = transfers(monkeypatch, bot)
    assert run_handler(bot, error_event(tts_error(recoverable=True))) is None
    assert sent == []


def test_other_kinds_of_error_do_not_hand_the_caller_over(monkeypatch, bot):
    sent = transfers(monkeypatch, bot)
    llm_error = llm.LLMError(
        timestamp=time.time(), label="x", error=RuntimeError("x"), recoverable=False
    )
    stt_error = stt.STTError(
        timestamp=time.time(), label="x", error=RuntimeError("x"), recoverable=False
    )
    assert run_handler(bot, error_event(llm_error)) is None
    assert run_handler(bot, error_event(stt_error)) is None
    assert sent == []


def test_keyterm_detection_runs_on_the_clients_own_gemini_key(monkeypatch):
    """Left to the SDK it runs on LiveKit's Gemma model, billed by LiveKit."""
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    detector = agent.build_keyterm_llm()
    assert "google" in type(detector).__module__
    assert detector.model == "gemini-3.5-flash-lite"
    monkeypatch.delenv("GOOGLE_API_KEY")
    assert agent.build_keyterm_llm() is None
