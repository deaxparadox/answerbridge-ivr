"""Cached audio for fixed lines: ElevenLabs is paid once per line, and the cache can never silence a call."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent
import ttscache
from calllog import CallLog
from store import load_snapshot
from ttscache import TtsCache

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

RATE = 22050


class FakeStore:
    def __init__(self, objects=None, down=False):
        self.objects = dict(objects or {})
        self.down = down
        self.uploads = []

    def download(self, name):
        if self.down:
            raise RuntimeError("storage unreachable")
        return self.objects.get(name)

    def upload(self, name, data):
        self.uploads.append(name)
        self.objects[name] = data


class FakeVoice:
    sample_rate = RATE

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def synthesize(self, text, conn_options=None):
        self.calls.append(text)
        if self.fail:
            raise RuntimeError("quota_exceeded")

        async def events():
            for part in (b"\x01\x00" * 1000, b"\x02\x00" * 500):
                yield SimpleNamespace(frame=SimpleNamespace(data=memoryview(part)))

        return events()


def make(store=None, voice=None, voice_id="voice-1", model="eleven_flash_v2_5"):
    return TtsCache(voice or FakeVoice(), voice_id, model, store or FakeStore())


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- the key
def test_the_key_changes_with_the_text_the_voice_the_model_and_the_sample_rate():
    base = make().key("Hello.")
    assert make().key("Hello.") == base
    assert make().key("Hello!") != base
    assert make(voice_id="voice-2").key("Hello.") != base
    assert make(model="eleven_turbo_v2_5").key("Hello.") != base
    other_rate = make(voice=FakeVoice())
    other_rate.voice.sample_rate = 24000
    assert other_rate.key("Hello.") != base


# ---------------------------------------------------------------- finding the audio
def test_a_stored_line_is_played_without_synthesizing_anything():
    voice = FakeVoice()
    cache = make(voice=voice)
    cache.store.objects[cache.key("Hello.")] = b"stored"
    assert run(cache.audio("Hello.")) == b"stored"
    assert voice.calls == []


def test_a_line_that_is_not_stored_is_synthesized_once_and_then_stored():
    async def go():
        voice, store = FakeVoice(), FakeStore()
        cache = make(store=store, voice=voice)
        first = await cache.audio("Hello.")
        await asyncio.sleep(0)  # let the background upload finish
        await asyncio.gather(*cache._background)
        second = await cache.audio("Hello.")
        return voice, store, cache, first, second

    voice, store, cache, first, second = run(go())
    assert first == second == b"\x01\x00" * 1000 + b"\x02\x00" * 500
    assert voice.calls == ["Hello."]  # the second request came from memory
    assert store.uploads == [cache.key("Hello.")]


def test_two_requests_for_the_same_new_line_synthesize_it_once():
    async def go():
        voice = FakeVoice()
        cache = make(voice=voice)
        await asyncio.gather(cache.audio("Hello."), cache.audio("Hello."))
        return voice

    assert run(go()).calls == ["Hello."]


def test_an_unreachable_store_means_speak_live_and_spend_no_credits():
    voice = FakeVoice()
    cache = make(store=FakeStore(down=True), voice=voice)
    assert run(cache.audio("Hello.")) is None
    assert voice.calls == []


def test_a_voice_that_cannot_render_means_speak_live():
    cache = make(voice=FakeVoice(fail=True))
    assert run(cache.audio("Hello.")) is None


def test_a_slow_store_is_cut_off(monkeypatch):
    import time

    class Slow(FakeStore):
        def download(self, name):
            time.sleep(0.5)

    monkeypatch.setattr(ttscache, "DOWNLOAD_TIMEOUT_SECONDS", 0.05)
    assert run(make(store=Slow()).audio("Hello.")) is None


def test_warming_only_reads_and_never_synthesizes():
    async def go():
        voice = FakeVoice()
        cache = make(voice=voice)
        cache.warm(["Hello.", ""])
        await asyncio.sleep(0.05)
        return voice

    assert run(go()).calls == []


# ---------------------------------------------------------------- playing it
def test_the_audio_is_replayed_in_short_frames_that_add_up_to_the_whole_line():
    cache = make()
    data = b"\x01\x00" * (RATE // 2)  # half a second

    async def collect():
        return [f async for f in cache.frames(data)]

    frames = run(collect())
    assert len(frames) == 5
    assert sum(f.samples_per_channel for f in frames) == RATE // 2
    assert all(f.sample_rate == RATE and f.num_channels == 1 for f in frames)


class FakeSession:
    def __init__(self):
        self.said = []

    async def say(self, text, **options):
        self.said.append((text, options))


def test_a_cached_line_is_said_with_its_audio_and_counted():
    cache = make()
    cache.store.objects[cache.key("Hello.")] = b"\x01\x00" * 100
    session, log = FakeSession(), CallLog(caller_id=None, room_name="r")
    run(ttscache.say(session, cache, "Hello.", log))
    ((text, options),) = session.said
    assert (
        text == "Hello."
        and "audio" in options
        and options["allow_interruptions"] is False
    )
    assert log.tts_chars_cached == len("Hello.")


def test_without_a_cache_or_when_it_fails_the_line_is_said_the_normal_way():
    session, log = FakeSession(), CallLog(caller_id=None, room_name="r")
    run(ttscache.say(session, None, "Hello.", log))
    run(ttscache.say(session, make(store=FakeStore(down=True)), "Again.", log))
    assert [t for t, _ in session.said] == ["Hello.", "Again."]
    assert all("audio" not in o for _, o in session.said)
    assert log.tts_chars_cached == 0


# ---------------------------------------------------------------- the switch
@pytest.mark.parametrize(
    ("value", "on"),
    [
        (True, True),
        ("true", True),
        ("On", True),
        (False, False),
        (None, False),
        ("", False),
        ("no", False),
    ],
)
def test_the_cache_is_off_unless_clearly_switched_on(value, on):
    assert ttscache.enabled(value) is on


def test_without_elevenlabs_keys_there_is_no_cache(monkeypatch):
    monkeypatch.delenv("ELEVEN_API_KEY", raising=False)
    assert ttscache.build_cache("eleven_flash_v2_5") is None


# ---------------------------------------------------------------- the receptionist uses it
def test_the_tools_speak_through_the_cache(monkeypatch):
    cache, session = make(), FakeSession()
    receptionist = agent.Receptionist(load_snapshot())
    receptionist.cache = cache
    spoken = []

    async def fake_say(sess, used_cache, text, log=None):
        spoken.append((sess, used_cache, text))

    monkeypatch.setattr(ttscache, "say", fake_say)
    monkeypatch.setattr(agent.Receptionist, "session", property(lambda self: session))
    run(receptionist._say(["One moment while I transfer you."]))
    assert spoken == [(session, cache, "One moment while I transfer you.")]


# ---------------------------------------------------------------- what the pre-render script covers
def test_the_fixed_lines_cover_the_greeting_the_reprompts_and_every_confirmation():
    import prerender_tts

    ds = load_snapshot()
    lines = prerender_tts.fixed_lines(ds)
    assert len(lines) == len(set(lines))
    assert ds.setting("greeting") in lines
    assert ds.setting("goodbye_message") in lines
    assert any(
        line.startswith("Would you like me to connect you with") for line in lines
    )
    receptionist = agent.Receptionist(ds)
    assert receptionist._keyword_reprompt(1) in lines
    assert receptionist._keyword_reprompt(5) in lines


# ---------------------------------------------------------------- the greeting that was spoken live (2026-11-25)
def test_a_read_only_warm_up_does_not_stop_a_later_caller_from_rendering_a_missing_line():
    async def go():
        voice = FakeVoice()
        cache = make(voice=voice)
        cache.warm(["Hello."])  # starts a read-only lookup; the line is not stored
        data = await cache.audio("Hello.")  # joins it, then must still render
        return voice, data

    voice, data = run(go())
    assert data and voice.calls == ["Hello."]


def test_a_read_that_fails_quickly_is_tried_once_more():
    class Flaky(FakeStore):
        def __init__(self, objects):
            super().__init__(objects)
            self.reads = 0

        def download(self, name):
            self.reads += 1
            if self.reads == 1:
                raise RuntimeError("connection reset")
            return super().download(name)

    cache = make(store=Flaky({}))
    cache.store.objects[cache.key("Hello.")] = b"stored"
    assert run(cache.audio("Hello.")) == b"stored"
    assert cache.store.reads == 2


def test_a_failed_read_through_a_warm_up_still_speaks_live_and_spends_nothing():
    async def go():
        voice = FakeVoice()
        cache = make(store=FakeStore(down=True), voice=voice)
        cache.warm(["Hello."])
        return voice, await cache.audio("Hello.")

    voice, data = run(go())
    assert data is None and voice.calls == []


def test_every_lookup_says_what_happened(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="ttscache")
    cache = make()
    run(cache.audio("Hello."))  # miss, rendered
    run(cache.audio("Hello."))  # memory
    messages = " | ".join(r.getMessage() for r in caplog.records)
    assert "miss: rendered" in messages and "hit (memory)" in messages


def test_clearing_the_store_removes_every_line():
    class Files:
        def __init__(self):
            self.names = [f"{i}.pcm" for i in range(5)]

        def list(self, path, options):
            return [{"name": n} for n in self.names]

        def remove(self, names):
            self.names = [n for n in self.names if n not in names]

    store = ttscache.SupabaseStore()
    files = Files()
    store._files = lambda: files
    assert store.clear() == 5
