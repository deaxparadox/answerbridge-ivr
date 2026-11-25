"""Cached audio for the lines the agent says word for word, so ElevenLabs is paid once per line.

Most of what the agent says is fixed wording from the client's script (the greeting, the keyword
answers, the transfer lines). Each such line is synthesized once, stored in Supabase Storage as raw
audio, and played back with `session.say(text, audio=...)` on every later call. A line that is not
stored yet is synthesized, stored and played; a line that cannot be fetched or synthesized is spoken
the normal way, so the cache can never leave a caller without a voice.

The key holds the model, voice, sample rate and the exact text, so changing any of them simply stops
reusing the old audio. Switched by the `tts_cache_enabled` setting.
"""

import asyncio
import hashlib
import logging
import os
import time
from collections.abc import AsyncIterator
from typing import Any, Protocol

from livekit import rtc
from livekit.agents import APIConnectOptions

import alerts

logger = logging.getLogger("ttscache")

BUCKET = "tts-cache"
DOWNLOAD_TIMEOUT_SECONDS = (
    2.0  # a slow store must not delay the greeting; speak it live instead
)
RENDER_TIMEOUT_SECONDS = 6.0
MAX_IN_MEMORY = 400  # lines kept in memory for the life of the process
CHUNK_SECONDS = (
    0.1  # audio is replayed in short frames, so an interruption can cut it cleanly
)
BYTES_PER_SAMPLE = 2  # 16-bit mono PCM


class ObjectStore(Protocol):
    def download(self, name: str) -> bytes | None:
        """The stored object, or None if there is none. Any other failure raises."""

    def upload(self, name: str, data: bytes) -> None: ...


class SupabaseStore:
    def __init__(self, bucket: str = BUCKET) -> None:
        self.bucket = bucket

    def _files(self):
        from supabase_client import get_supabase

        return get_supabase().storage.from_(self.bucket)

    def download(self, name: str) -> bytes | None:
        try:
            return self._files().download(name)
        except Exception as error:
            text = str(error).lower()
            status = str(getattr(error, "status", ""))
            if status == "404" or "not found" in text or "not_found" in text:
                return None
            raise

    def clear(self) -> int:
        """Delete every stored line; returns how many were removed."""
        removed = 0
        while names := [f["name"] for f in self._files().list("", {"limit": 1000})]:
            self._files().remove(names)
            removed += len(names)
        return removed

    def upload(self, name: str, data: bytes) -> None:
        self._files().upload(
            name, data, {"content-type": "audio/pcm", "upsert": "true"}
        )


class TtsCache:
    def __init__(
        self,
        voice: Any,
        voice_id: str,
        model: str,
        store: ObjectStore | None = None,
    ) -> None:
        self.voice = (
            voice  # an elevenlabs.TTS (anything with sample_rate and synthesize)
        )
        self.voice_id = voice_id
        self.model = model
        self.store = store or SupabaseStore()
        self._memory: dict[str, bytes] = {}
        self._pending: dict[str, asyncio.Task] = {}
        self._rendering: dict[str, asyncio.Task] = {}
        self._background: set[asyncio.Task] = set()

    @property
    def sample_rate(self) -> int:
        return self.voice.sample_rate

    def key(self, text: str) -> str:
        raw = f"elevenlabs|{self.model}|{self.voice_id}|{self.sample_rate}|{text}"
        return hashlib.sha256(raw.encode()).hexdigest() + ".pcm"

    async def audio(self, text: str, *, render: bool = True) -> bytes | None:
        """The audio of `text`: from memory, then from storage, then (if `render`) freshly made.

        None means "speak it the normal way". Callers asking for the same line share one read, and a
        read-only warm-up never decides for a later caller that a line has to be spoken live."""
        key, name = self.key(text), text[:40]
        if key in self._memory:
            logger.info("tts cache hit (memory): %d characters %r", len(text), name)
            return self._memory[key]
        task = self._pending.get(key)
        if task is None:
            task = asyncio.create_task(self._read(key, name))
            self._pending[key] = task
            task.add_done_callback(lambda _: self._pending.pop(key, None))
        data, failed = await task
        if data:
            return data
        if failed:
            # Not "missing": do not spend credits on a store that is just unreachable.
            logger.warning("tts cache: store unreachable for %r; speaking live", name)
            return None
        if not render:
            logger.info("tts cache miss (not stored yet): %r", name)
            return None
        rendering = self._rendering.get(key)
        if rendering is None:
            rendering = asyncio.create_task(self._render_and_store(key, text))
            self._rendering[key] = rendering
            rendering.add_done_callback(lambda _: self._rendering.pop(key, None))
        return await rendering

    def warm(self, texts: list[str]) -> None:
        """Start fetching lines the call will need first, so they are in memory by the time they are said."""
        for text in texts:
            if text:
                task = asyncio.ensure_future(self.audio(text, render=False))
                self._background.add(task)
                task.add_done_callback(self._background.discard)

    async def _read(self, key: str, name: str) -> tuple[bytes | None, bool]:
        """One read from storage: (audio, False), (None, False) if not stored, (None, True) if it failed."""
        started = time.monotonic()
        for attempt in (1, 2):
            try:
                stored = await asyncio.wait_for(
                    asyncio.to_thread(self.store.download, key),
                    DOWNLOAD_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                logger.warning("tts cache: read of %r timed out", name)
                return None, True
            except Exception as error:
                logger.warning(
                    "tts cache: read of %r failed (attempt %d): %s",
                    name,
                    attempt,
                    error,
                )
                continue  # a quick failure is worth one more try
            if stored:
                logger.info(
                    "tts cache hit (storage): %r %d KB in %.2fs",
                    name,
                    len(stored) // 1024,
                    time.monotonic() - started,
                )
                return self._remember(key, stored), False
            return None, False
        return None, True

    async def _render_and_store(self, key: str, text: str) -> bytes | None:
        started = time.monotonic()
        try:
            data = await asyncio.wait_for(
                self._synthesize(text), RENDER_TIMEOUT_SECONDS
            )
        except Exception as error:
            logger.warning("tts cache: could not render %r; speaking live", text[:40])
            alerts.report_error("elevenlabs", "the voice", error)
            return None
        if not data:
            return None
        logger.info(
            "tts cache miss: rendered %d characters in %.2fs and stored %r",
            len(text),
            time.monotonic() - started,
            text[:40],
        )
        self._remember(key, data)
        task = asyncio.create_task(self._save(key, data))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return data

    def _remember(self, key: str, data: bytes) -> bytes:
        if len(self._memory) >= MAX_IN_MEMORY:
            self._memory.pop(next(iter(self._memory)))
        self._memory[key] = data
        return data

    async def _synthesize(self, text: str) -> bytes:
        frames = []
        # No retries: a voice that is out of credit must fail at once, not make the caller wait.
        stream = self.voice.synthesize(
            text, conn_options=APIConnectOptions(max_retry=0, timeout=5.0)
        )
        async for event in stream:
            frames.append(bytes(event.frame.data))
        return b"".join(frames)

    async def _save(self, key: str, data: bytes) -> None:
        try:
            await asyncio.to_thread(self.store.upload, key, data)
        except Exception:
            logger.warning("tts cache: could not store %s", key[:12], exc_info=True)

    async def store_line(self, text: str, data: bytes) -> None:
        """Used by the pre-render script, which waits for the upload."""
        await asyncio.to_thread(self.store.upload, self.key(text), data)

    async def has(self, text: str) -> bool:
        try:
            return bool(await asyncio.to_thread(self.store.download, self.key(text)))
        except Exception:
            return False

    async def render(self, text: str) -> bytes:
        return await self._synthesize(text)

    def frames(self, data: bytes) -> AsyncIterator[rtc.AudioFrame]:
        size = int(self.sample_rate * CHUNK_SECONDS) * BYTES_PER_SAMPLE

        async def generate() -> AsyncIterator[rtc.AudioFrame]:
            for start in range(0, len(data), size):
                chunk = data[start : start + size]
                yield rtc.AudioFrame(
                    data=chunk,
                    sample_rate=self.sample_rate,
                    num_channels=1,
                    samples_per_channel=len(chunk) // BYTES_PER_SAMPLE,
                )

        return generate()


def build_cache(model: str) -> "TtsCache | None":
    """The cache for the ElevenLabs voice, or None when ElevenLabs is not configured."""
    from livekit.plugins import elevenlabs

    api_key, voice_id = (
        os.environ.get("ELEVEN_API_KEY"),
        os.environ.get("ELEVEN_VOICE_ID"),
    )
    if not (api_key and voice_id):
        return None
    voice = elevenlabs.TTS(voice_id=voice_id, model=model)
    alerts.watch(
        voice, "elevenlabs", "the voice", alerts.elevenlabs_probe(voice_id, model)
    )
    return TtsCache(voice, voice_id, model)


def enabled(value: Any) -> bool:
    """The `tts_cache_enabled` setting. Off unless it is clearly on, so a missing setting changes nothing."""
    return value is True or str(value).strip().lower() in {"true", "on", "yes", "1"}


async def say(
    session: Any, cache: "TtsCache | None", text: str, log: Any = None
) -> Any:
    """Speak `text` word for word, from the cache when it can, otherwise the normal way."""
    data = None
    if cache is not None:
        try:
            data = await cache.audio(text)
        except Exception:
            logger.exception("tts cache failed; speaking live")
    if data:
        if log is not None:
            log.tts_chars_cached += len(text)
        return await session.say(
            text, audio=cache.frames(data), allow_interruptions=False
        )
    return await session.say(text, allow_interruptions=False)
