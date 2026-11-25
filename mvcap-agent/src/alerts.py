"""An email when a paid provider runs out of credit.

ElevenLabs (the voice) and Gemini (the AI model and the backup voice) stop working when their credit
is used up, and nobody watches the calls. When one of them reports that, the agent emails the owner
once. Only a depleted balance counts: other failures, and Gemini's daily request limit, send nothing.

Each call is its own process, so "already emailed" lives in Supabase (table `provider_alerts`, one row
per provider): the first failure claims the row and sends the email, later failures from any call find
it claimed and stay quiet, and the first successful request afterwards releases it. A claim older than
RENOTIFY_DAYS is treated as released, so a missed recovery cannot silence the alert for good.
Sending goes over Gmail's SMTP server with an app password (LiveKit secrets ALERT_SMTP_USER and
ALERT_SMTP_PASSWORD). It runs in the background and a failure here never touches a call.
"""

import asyncio
import json
import logging
import os
import smtplib
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any
from zoneinfo import ZoneInfo

from supabase_client import get_supabase

logger = logging.getLogger("alerts")

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465  # implicit TLS
SMTP_TIMEOUT_SECONDS = 15
DB_TIMEOUT_SECONDS = 8
RENOTIFY_DAYS = 7
PROBE_INTERVAL_SECONDS = 120  # at most one check of a provider per process in this time
PROBE_TIMEOUT_SECONDS = 8
ELEVENLABS_URL = "https://api.elevenlabs.io/v1"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
OFFICE_ZONE = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class Provider:
    name: str
    effect: str  # what callers get while it is out
    fix_url: str
    fix: str


PROVIDERS = {
    "elevenlabs": Provider(
        "ElevenLabs",
        "The backup voices take over (Gemini, then LiveKit), so calls still work, but the voice "
        "changes and lines that are not stored in the audio cache are spoken by the backup.",
        "https://elevenlabs.io/app/subscription",
        "Add credits or upgrade the plan",
    ),
    "gemini": Provider(
        "Gemini",
        "The AI model falls back to LiveKit's model and the backup voice to LiveKit's voice, so "
        "calls still work, but replies may be slower or sound different.",
        "https://aistudio.google.com/",
        "Add prepaid credit or enable billing in Google AI Studio",
    ),
}

_recipient: str | None = None
_call: str | None = None
_reported: set[str] = set()  # providers this process has already reported
_recovered: set[str] = set()  # providers this process has already seen working
_tasks: set[asyncio.Task] = set()
_next_probe: dict[str, float] = {}


def configure(recipient: str | None, call: str | None = None) -> None:
    """The address to email (from the `alert_email_to` setting) and the call this process handles."""
    global _recipient, _call
    _recipient, _call = recipient or None, call


def is_credit_error(provider: str, error: BaseException | str | None) -> bool:
    """True when the provider says its credit is used up. A daily request limit is not."""
    text, status, seen = [], None, 0
    current = error
    while current is not None and seen < 5:  # the real reason is often a wrapped cause
        text.append(str(current))
        text.append(str(getattr(current, "body", "") or ""))
        status = status or getattr(current, "status_code", None)
        current = getattr(current, "__cause__", None)
        seen += 1
    lowered = " ".join(text).lower()
    if provider == "elevenlabs":
        return (
            status == 402
            or "quota_exceeded" in lowered
            or "credits remaining" in lowered
            or "payment_required" in lowered
        )
    if provider == "gemini":
        return (
            status == 402
            or "prepayment" in lowered
            or "credits are depleted" in lowered
        )
    return False


def _configured() -> bool:
    return bool(
        _recipient
        and os.environ.get("ALERT_SMTP_USER")
        and os.environ.get("ALERT_SMTP_PASSWORD")
    )


def build_message(
    provider: str, part: str, detail: str, when: datetime
) -> EmailMessage:
    info = PROVIDERS[provider]
    local = when.astimezone(OFFICE_ZONE)
    message = EmailMessage()
    message["Subject"] = f"MVCAP phone assistant: {info.name} credit is used up"
    message["From"] = os.environ.get("ALERT_SMTP_USER", "")
    message["To"] = _recipient or ""
    message.set_content(
        f"{info.name} has run out of credit ({part}).\n\n"
        f"When: {local:%A %d %B %Y, %I:%M %p} Eastern\n"
        f"What callers get now: {info.effect}\n"
        f"To fix: {info.fix}: {info.fix_url}\n\n"
        f"What {info.name} said:\n{detail[:600]}\n\n"
        f"Call that hit it: {_call or 'unknown'}\n\n"
        "You will not get another email about this until the credit is back and runs out again "
        f"(or after {RENOTIFY_DAYS} days if it stays out).\n"
    )
    return message


def _send(message: EmailMessage) -> None:
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(
        SMTP_HOST, SMTP_PORT, context=context, timeout=SMTP_TIMEOUT_SECONDS
    ) as server:
        server.login(os.environ["ALERT_SMTP_USER"], os.environ["ALERT_SMTP_PASSWORD"])
        server.send_message(message)


def _claim(provider: str, detail: str, now: datetime) -> bool:
    """Mark the provider as out of credit. True only for the one caller that changed the row."""
    stale = (now - timedelta(days=RENOTIFY_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = (
        get_supabase()
        .table("provider_alerts")
        .update(
            {
                "status": "depleted",
                "notified_at": now.isoformat(),
                "detail": detail[:500],
                "updated_at": now.isoformat(),
            }
        )
        .eq("provider", provider)
        .or_(f"status.neq.depleted,notified_at.lt.{stale}")
        .execute()
        .data
    )
    return bool(rows)


def _release(provider: str) -> None:
    get_supabase().table("provider_alerts").update(
        {"status": "ok", "updated_at": datetime.now(UTC).isoformat()}
    ).eq("provider", provider).eq("status", "depleted").execute()


async def _in_thread(function, *args: Any, timeout: float) -> Any:
    return await asyncio.wait_for(asyncio.to_thread(function, *args), timeout)


async def notify_depleted(provider: str, part: str, detail: str) -> bool:
    """Email once that the provider's credit is used up. True if an email was sent."""
    if provider in _reported:
        return False
    _reported.add(provider)
    if not _configured():
        logger.warning(
            "%s credit is used up, but alert email is not configured", provider
        )
        _reported.discard(provider)  # try again once it is
        return False
    _recovered.discard(provider)  # so the next success releases the claim
    now = datetime.now(UTC)
    try:
        if not await _in_thread(
            _claim, provider, detail, now, timeout=DB_TIMEOUT_SECONDS
        ):
            return False  # another call already sent it
    except Exception:
        logger.exception("could not record the %s credit alert", provider)
        _reported.discard(provider)
        return False
    try:
        await _in_thread(
            _send,
            build_message(provider, part, detail, now),
            timeout=SMTP_TIMEOUT_SECONDS + 5,
        )
        logger.warning("emailed: %s credit is used up", provider)
        return True
    except Exception:
        logger.exception("could not send the %s credit alert", provider)
        try:  # not delivered: free the claim so the next failure tries again
            await _in_thread(_release, provider, timeout=DB_TIMEOUT_SECONDS)
        except Exception:
            logger.exception("could not release the %s alert claim", provider)
        _reported.discard(provider)
        return False


async def note_recovered(provider: str) -> None:
    """The provider answered a request, so a later out-of-credit is a new event."""
    if provider in _recovered:
        return
    _recovered.add(provider)
    _reported.discard(provider)  # a failure after this is a new event
    try:
        await _in_thread(_release, provider, timeout=DB_TIMEOUT_SECONDS)
    except Exception:
        logger.exception("could not clear the %s credit alert", provider)
        _recovered.discard(provider)


def build_test_message(provider: str, source: str) -> EmailMessage:
    """The alert as it would look, marked as a test, for checking that mail gets through."""
    message = build_message(
        provider,
        "this is only a test",
        f"TEST ({source}): no credit has actually run out.",
        datetime.now(UTC),
    )
    message.replace_header("Subject", "TEST: " + message["Subject"])
    return message


def _claim_test() -> bool:
    """Clear the `alert_test` setting (empty = off); True only for the one call that found it set."""
    rows = (
        get_supabase()
        .table("settings")
        .update({"value": None})
        .eq("key", "alert_test")
        .not_.is_("value", "null")
        .execute()
        .data
    )
    return bool(rows)


async def send_test(requested: Any) -> bool:
    """If the `alert_test` setting names a provider, send one test alert from this live agent.

    It checks that mail gets out of LiveKit's servers without a provider having to run dry. The first
    call to see the setting clears it and sends; it touches none of the real alert state."""
    provider = str(requested or "").strip().lower()
    if provider not in PROVIDERS or not _configured():
        return False
    try:
        if not await _in_thread(_claim_test, timeout=DB_TIMEOUT_SECONDS):
            return False
        await _in_thread(
            _send,
            build_test_message(provider, "sent by the live agent"),
            timeout=SMTP_TIMEOUT_SECONDS + 5,
        )
        logger.warning("emailed: test alert for %s", provider)
        return True
    except Exception:
        logger.exception("could not send the test alert")
        return False


def request_test(requested: Any) -> None:
    """Start send_test in the background; never delays or breaks a call."""
    if requested:
        _spawn(send_test(requested))


def _spawn(coro) -> None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


class _Reply:
    """A provider's answer to a check, shaped like the errors is_credit_error reads."""

    def __init__(self, status_code: int, body: str) -> None:
        self.status_code, self.body = status_code, body

    def __str__(self) -> str:
        return self.body


def _ask(url: str, headers: dict[str, str], body: dict) -> _Reply:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"content-type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT_SECONDS) as reply:
            return _Reply(reply.status, reply.read(2000).decode(errors="replace"))
    except urllib.error.HTTPError as error:
        return _Reply(error.code, error.read(2000).decode(errors="replace"))


def elevenlabs_probe(
    voice_id: str,
    model: str,
    api_key: str | None = None,
    base_url: str = ELEVENLABS_URL,
) -> Callable[[], str | None]:
    """A check that asks ElevenLabs for three characters of speech: a used-up balance is refused
    with `quota_exceeded`. The voice plugin itself only reports "connection closed", never why."""

    def probe() -> str | None:
        reply = _ask(
            f"{base_url}/text-to-speech/{voice_id}?output_format=mp3_22050_32",
            {"xi-api-key": api_key or os.environ.get("ELEVEN_API_KEY", "")},
            {"text": "Hi.", "model_id": model},
        )
        return reply.body if is_credit_error("elevenlabs", reply) else None

    return probe


def gemini_probe(
    model: str, api_key: str | None = None, base_url: str = GEMINI_URL
) -> Callable[[], str | None]:
    """A check that asks Gemini for one token: a used-up prepaid balance is refused with a 402."""

    def probe() -> str | None:
        reply = _ask(
            f"{base_url}/models/{model}:generateContent",
            {"x-goog-api-key": api_key or os.environ.get("GOOGLE_API_KEY", "")},
            {
                "contents": [{"parts": [{"text": "Hi"}]}],
                "generationConfig": {"maxOutputTokens": 1},
            },
        )
        return reply.body if is_credit_error("gemini", reply) else None

    return probe


async def diagnose(
    provider: str, part: str, error: Any, probe: Callable[[], str | None]
) -> bool:
    """A request failed without saying why: ask the provider, and email if its credit is gone."""
    now = time.monotonic()
    if provider in _reported or now < _next_probe.get(provider, 0):
        return False
    _next_probe[provider] = now + PROBE_INTERVAL_SECONDS
    try:
        reason = await _in_thread(probe, timeout=PROBE_TIMEOUT_SECONDS + 2)
    except Exception:
        logger.exception("could not check the %s balance", provider)
        return False
    if not reason:
        return False  # the balance is fine: an ordinary failure, nothing to report
    return await notify_depleted(provider, part, f"{reason}\n(request error: {error})")


def report_error(provider: str, part: str, error: BaseException | str | None) -> None:
    """Called when a provider request fails. Emails if (and only if) the credit is used up."""
    if provider not in PROVIDERS or not is_credit_error(provider, error):
        return
    _spawn(notify_depleted(provider, part, str(error)))


def watch(
    instance: Any,
    provider: str,
    part: str,
    probe: Callable[[], str | None] | None = None,
) -> None:
    """Listen to a voice or AI model object for out-of-credit errors, and for it working again.

    An error that names the credit is reported at once. Any other failure triggers the `probe`, a
    small request that asks the provider whether its credit is gone (at most one per two minutes)."""

    def on_error(event: Any) -> None:
        error = getattr(event, "error", event)
        if provider in PROVIDERS and is_credit_error(provider, error):
            _spawn(notify_depleted(provider, part, str(error)))
        elif probe is not None and provider in PROVIDERS:
            _spawn(diagnose(provider, part, error, probe))

    def on_metrics(metrics: Any) -> None:
        worked = (
            getattr(metrics, "audio_duration", 0)
            or getattr(metrics, "completion_tokens", 0)
        ) > 0
        if worked:
            _spawn(note_recovered(provider))

    instance.on("error", on_error)
    instance.on("metrics_collected", on_metrics)
