"""An email when ElevenLabs or Gemini credit is used up, once, and never for anything else."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

import agent
import alerts


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- what counts as "out of credit"
class ApiError(Exception):
    def __init__(self, message, status_code=None, body=None):
        super().__init__(message)
        self.status_code, self.body = status_code, body


ELEVEN_OUT = ApiError(
    "Unauthorized",
    401,
    {
        "detail": {
            "status": "quota_exceeded",
            "message": "This request exceeds your quota of 40000. You have 0 credits remaining.",
        }
    },
)


@pytest.mark.parametrize(
    ("provider", "error", "expected"),
    [
        ("elevenlabs", ELEVEN_OUT, True),
        ("elevenlabs", ApiError("payment required", 402), True),
        ("elevenlabs", ApiError("too many concurrent requests", 429, {"detail": {"status": "too_many_concurrent_requests"}}), False),
        ("elevenlabs", ApiError("server error", 500), False),
        ("elevenlabs", ConnectionError("could not connect"), False),
        ("gemini", ApiError("prepayment credits are depleted", 402), True),
        ("gemini", ApiError("Your prepayment credits are depleted. Go to AI Studio", 429), True),
        # the voice's 100-requests-a-day limit is not a depleted balance
        ("gemini", ApiError("You exceeded your current quota. RequestsPerDay", 429, {"status": "RESOURCE_EXHAUSTED"}), False),
        ("gemini", ApiError("deadline exceeded", 504), False),
        ("gemini", None, False),
        ("other", ELEVEN_OUT, False),
    ],
)  # fmt: skip
def test_only_a_used_up_balance_counts(provider, error, expected):
    assert alerts.is_credit_error(provider, error) is expected


def test_the_reason_inside_a_wrapped_error_is_found():
    outer = RuntimeError("connection error")
    outer.__cause__ = ELEVEN_OUT
    assert alerts.is_credit_error("elevenlabs", outer)


# ---------------------------------------------------------------- the shared state in Supabase
class FakeAlertsTable:
    """provider_alerts as Postgres would answer the two updates the module makes."""

    def __init__(self):
        self.rows = {
            p: {"status": "ok", "notified_at": None} for p in ("elevenlabs", "gemini")
        }

    def table(self, name):
        assert name == "provider_alerts"
        return self

    def update(self, values):
        self._values, self._filters, self._or = values, {}, None
        return self

    def eq(self, column, value):
        self._filters[column] = value
        return self

    def or_(self, expression):
        self._or = expression
        return self

    def execute(self):
        changed = []
        for provider, row in self.rows.items():
            if self._filters.get("provider") not in (None, provider):
                continue
            if "status" in self._filters and row["status"] != self._filters["status"]:
                continue
            if self._or:
                stale = self._or.split("notified_at.lt.")[1]
                older = row["notified_at"] is None or row[
                    "notified_at"
                ] < datetime.fromisoformat(stale.replace("Z", "+00:00"))
                if not (row["status"] != "depleted" or older):
                    continue
            row["status"] = self._values["status"]
            if "notified_at" in self._values:
                row["notified_at"] = datetime.fromisoformat(self._values["notified_at"])
            changed.append(provider)
        return SimpleNamespace(data=[{"provider": p} for p in changed])


@pytest.fixture
def mail(monkeypatch):
    db = FakeAlertsTable()
    sent = []
    monkeypatch.setattr(alerts, "get_supabase", lambda: db)
    monkeypatch.setattr(alerts, "_send", sent.append)
    monkeypatch.setenv("ALERT_SMTP_USER", "alerts@example.com")
    monkeypatch.setenv("ALERT_SMTP_PASSWORD", "app-password")
    alerts.configure("owner@example.com", "call-abc")
    alerts._reported.clear()
    alerts._recovered.clear()
    yield SimpleNamespace(db=db, sent=sent)
    alerts.configure(None, None)
    alerts._reported.clear()
    alerts._recovered.clear()


def new_process():
    alerts._reported.clear()
    alerts._recovered.clear()


def test_the_first_failure_sends_one_email(mail):
    assert run(alerts.notify_depleted("elevenlabs", "the voice", "0 credits remaining"))
    assert len(mail.sent) == 1 and mail.db.rows["elevenlabs"]["status"] == "depleted"
    assert mail.sent[0]["To"] == "owner@example.com"


def test_later_failures_in_the_same_call_and_in_other_calls_send_nothing_more(mail):
    run(alerts.notify_depleted("elevenlabs", "the voice", "x"))
    assert not run(
        alerts.notify_depleted("elevenlabs", "the voice", "x")
    )  # same process
    new_process()  # another call, which reads the shared row
    assert not run(alerts.notify_depleted("elevenlabs", "the voice", "x"))
    assert len(mail.sent) == 1


def test_each_provider_has_its_own_alert(mail):
    run(alerts.notify_depleted("elevenlabs", "the voice", "x"))
    assert run(alerts.notify_depleted("gemini", "the AI model", "x"))
    assert len(mail.sent) == 2


def test_after_the_provider_works_again_the_next_depletion_sends_a_new_email(mail):
    run(alerts.notify_depleted("elevenlabs", "the voice", "x"))
    new_process()
    run(alerts.note_recovered("elevenlabs"))
    assert mail.db.rows["elevenlabs"]["status"] == "ok"
    new_process()
    assert run(alerts.notify_depleted("elevenlabs", "the voice", "x"))
    assert len(mail.sent) == 2


def test_a_recovery_in_a_process_that_never_failed_changes_nothing(mail):
    run(alerts.note_recovered("elevenlabs"))
    assert mail.db.rows["elevenlabs"]["status"] == "ok" and mail.sent == []


def test_a_claim_older_than_a_week_is_treated_as_missed_recovery(mail):
    run(alerts.notify_depleted("gemini", "the AI model", "x"))
    mail.db.rows["gemini"]["notified_at"] = datetime.now(UTC) - timedelta(days=8)
    new_process()
    assert run(alerts.notify_depleted("gemini", "the AI model", "x"))
    assert len(mail.sent) == 2


def test_an_email_that_cannot_be_sent_frees_the_claim_so_the_next_failure_tries_again(
    mail, monkeypatch
):
    def broken(message):
        raise OSError("smtp unreachable")

    monkeypatch.setattr(alerts, "_send", broken)
    assert not run(alerts.notify_depleted("elevenlabs", "the voice", "x"))
    assert mail.db.rows["elevenlabs"]["status"] == "ok"
    monkeypatch.setattr(alerts, "_send", mail.sent.append)
    assert run(alerts.notify_depleted("elevenlabs", "the voice", "x"))
    assert len(mail.sent) == 1


def test_without_mail_settings_nothing_is_claimed_or_sent(mail, monkeypatch):
    monkeypatch.delenv("ALERT_SMTP_PASSWORD")
    assert not run(alerts.notify_depleted("elevenlabs", "the voice", "x"))
    assert (
        mail.db.rows["elevenlabs"]["status"] == "ok"
    )  # so it can still be sent once set up


def test_a_database_failure_never_raises_into_the_call(mail, monkeypatch):
    def down():
        raise RuntimeError("supabase is down")

    monkeypatch.setattr(alerts, "get_supabase", down)
    assert not run(alerts.notify_depleted("elevenlabs", "the voice", "x"))
    run(alerts.note_recovered("elevenlabs"))  # does not raise either


# ---------------------------------------------------------------- the email
def test_the_email_says_who_when_what_callers_get_and_how_to_fix_it(mail):
    when = datetime(2026, 11, 26, 15, 14, tzinfo=UTC)
    message = alerts.build_message(
        "elevenlabs", "the voice", "0 credits remaining", when
    )
    body = message.get_content()
    assert message["Subject"] == "MVCAP phone assistant: ElevenLabs credit is used up"
    assert "10:14 AM Eastern" in body and "Thursday 26 November 2026" in body
    assert "https://elevenlabs.io/app/subscription" in body
    assert "0 credits remaining" in body and "call-abc" in body
    assert "will not get another email" in body


def test_a_long_provider_message_is_cut(mail):
    message = alerts.build_message(
        "gemini", "the AI model", "z" * 5000, datetime.now(UTC)
    )
    assert len(message.get_content()) < 2000


# ---------------------------------------------------------------- wiring
class Emitter:
    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler


def test_a_credit_error_event_from_a_watched_voice_sends_the_email(mail):
    async def go():
        voice = Emitter()
        alerts.watch(voice, "elevenlabs", "the voice")
        voice.handlers["error"](SimpleNamespace(error=ELEVEN_OUT))
        await asyncio.gather(*alerts._tasks)

    run(go())
    assert len(mail.sent) == 1


def test_other_errors_from_a_watched_provider_send_nothing(mail):
    async def go():
        model = Emitter()
        alerts.watch(model, "gemini", "the AI model")
        model.handlers["error"](
            SimpleNamespace(error=ApiError("deadline exceeded", 504))
        )
        model.handlers["error"](
            SimpleNamespace(error=ApiError("RequestsPerDay", 429, "RESOURCE_EXHAUSTED"))
        )
        await asyncio.sleep(0.05)

    run(go())
    assert mail.sent == [] and not alerts._tasks


def test_a_request_that_works_releases_the_claim(mail):
    async def go():
        await alerts.notify_depleted("gemini", "the AI model", "x")
        new_process()
        model = Emitter()
        alerts.watch(model, "gemini", "the AI model")
        model.handlers["metrics_collected"](SimpleNamespace(completion_tokens=12))
        await asyncio.gather(*alerts._tasks)

    run(go())
    assert mail.db.rows["gemini"]["status"] == "ok"


def test_metrics_of_a_request_that_produced_nothing_do_not_count_as_working(mail):
    async def go():
        await alerts.notify_depleted("gemini", "the AI model", "x")
        new_process()
        model = Emitter()
        alerts.watch(model, "gemini", "the AI model")
        model.handlers["metrics_collected"](SimpleNamespace(completion_tokens=0))
        await asyncio.sleep(0.05)

    run(go())
    assert mail.db.rows["gemini"]["status"] == "depleted"


def test_the_agent_watches_every_paid_provider(monkeypatch):
    watched = []
    monkeypatch.setattr(
        alerts,
        "watch",
        lambda inst, provider, part, probe=None: watched.append(
            (provider, part, probe is not None)
        ),
    )
    monkeypatch.setenv("ELEVEN_API_KEY", "x")
    monkeypatch.setenv("ELEVEN_VOICE_ID", "v")
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    agent.build_tts()
    agent.build_llm()
    assert ("elevenlabs", "the voice", True) in watched
    assert ("gemini", "the backup voice", True) in watched
    assert ("gemini", "the AI model", True) in watched


# ---------------------------------------------------------------- asking the provider why (the plugin never says)
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, HTTPServer  # noqa: E402

from aiohttp import web  # noqa: E402
from livekit.agents import APIConnectOptions  # noqa: E402
from livekit.agents.utils import http_context  # noqa: E402
from livekit.plugins import elevenlabs  # noqa: E402

ELEVEN_QUOTA = (
    '{"detail":{"status":"quota_exceeded","message":"You have 0 credits remaining"}}'
)
GEMINI_DEPLETED = (
    '{"error":{"code":402,"message":"Your prepayment credits are depleted."}}'
)
GEMINI_DAILY = '{"error":{"code":429,"message":"RequestsPerDay exceeded","status":"RESOURCE_EXHAUSTED"}}'


@pytest.fixture
def api():
    """A local stand-in for a provider's HTTP API; set .status and .body to choose its answer."""
    state = SimpleNamespace(status=200, body="{}", seen=[])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state.seen.append((self.path, dict(self.headers)))
            self.rfile.read(int(self.headers.get("content-length", 0)))
            self.send_response(state.status)
            self.end_headers()
            self.wfile.write(state.body.encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()


def test_the_elevenlabs_check_reports_a_refused_balance_and_nothing_else(api):
    probe = alerts.elevenlabs_probe("voice-1", "eleven_flash_v2_5", "key", api.url)
    api.status, api.body = 401, ELEVEN_QUOTA
    assert "quota_exceeded" in probe()
    path, headers = api.seen[-1]
    assert path.startswith("/text-to-speech/voice-1") and headers["Xi-Api-Key"] == "key"
    api.status, api.body = 200, "audio"
    assert probe() is None  # the balance is fine
    api.status, api.body = 422, '{"detail":"bad request"}'
    assert probe() is None  # a malformed check is not an empty balance
    api.status, api.body = 429, '{"detail":{"status":"too_many_concurrent_requests"}}'
    assert probe() is None


def test_the_gemini_check_reports_a_depleted_balance_but_not_the_daily_limit(api):
    probe = alerts.gemini_probe("gemini-3.5-flash", "key", api.url)
    api.status, api.body = 402, GEMINI_DEPLETED
    assert "depleted" in probe()
    assert api.seen[-1][0] == "/models/gemini-3.5-flash:generateContent"
    api.status, api.body = 429, GEMINI_DAILY
    assert probe() is None
    api.status, api.body = 200, "{}"
    assert probe() is None


@pytest.fixture
def fresh_probe_clock():
    alerts._next_probe.clear()
    yield
    alerts._next_probe.clear()


def test_a_failure_that_names_no_reason_triggers_one_check_and_an_email_if_the_credit_is_gone(
    mail, fresh_probe_clock
):
    async def go():
        voice = Emitter()
        alerts.watch(voice, "elevenlabs", "the voice", lambda: ELEVEN_QUOTA)
        generic = SimpleNamespace(
            error=RuntimeError("no audio frames were pushed for text: Hello")
        )
        voice.handlers["error"](generic)
        voice.handlers["error"](generic)  # a second error in the same breath
        await asyncio.gather(*alerts._tasks)

    run(go())
    assert len(mail.sent) == 1
    assert "quota_exceeded" in mail.sent[0].get_content()


def test_a_failure_with_a_healthy_balance_sends_nothing(mail, fresh_probe_clock):
    async def go():
        voice = Emitter()
        alerts.watch(voice, "elevenlabs", "the voice", lambda: None)
        voice.handlers["error"](SimpleNamespace(error=RuntimeError("timeout")))
        await asyncio.gather(*alerts._tasks)

    run(go())
    assert mail.sent == []


def test_the_check_runs_at_most_once_in_the_interval_and_not_after_a_report(
    mail, fresh_probe_clock
):
    calls = []

    def probe():
        calls.append(1)
        return None

    async def go():
        voice = Emitter()
        alerts.watch(voice, "elevenlabs", "the voice", probe)
        for _ in range(3):
            voice.handlers["error"](SimpleNamespace(error=RuntimeError("x")))
            await asyncio.gather(*alerts._tasks)

    run(go())
    assert len(calls) == 1


def test_a_check_that_cannot_run_never_raises_into_the_call(mail, fresh_probe_clock):
    def broken():
        raise OSError("network down")

    async def go():
        voice = Emitter()
        alerts.watch(voice, "gemini", "the AI model", broken)
        voice.handlers["error"](SimpleNamespace(error=RuntimeError("x")))
        await asyncio.gather(*alerts._tasks)

    run(go())
    assert mail.sent == []


# The real ElevenLabs plugin against a fake ElevenLabs that refuses the request the way an empty account
# does. The plugin reports only "connection closed", never the reason: this is the case that matters.
def test_the_real_plugin_failing_on_an_empty_account_ends_in_an_email(
    mail, fresh_probe_clock
):
    async def refuse_http(request):
        return web.Response(
            status=401, text=ELEVEN_QUOTA, content_type="application/json"
        )

    async def refuse_socket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for _ in ws:
            await ws.send_json({"error": "quota_exceeded", "contextId": "x"})
            break
        await ws.close()
        return ws

    async def go():
        app = web.Application()
        app.router.add_post("/v1/text-to-speech/{voice}", refuse_http)
        app.router.add_post("/v1/text-to-speech/{voice}/stream", refuse_http)
        app.router.add_get(
            "/v1/text-to-speech/{voice}/multi-stream-input", refuse_socket
        )
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1"
        try:
            async with http_context.open():
                voice = elevenlabs.TTS(
                    voice_id="v", api_key="k", model="eleven_flash_v2_5", base_url=base
                )
                alerts.watch(
                    voice,
                    "elevenlabs",
                    "the voice",
                    alerts.elevenlabs_probe("v", "eleven_flash_v2_5", "k", base),
                )
                stream = voice.stream(
                    conn_options=APIConnectOptions(max_retry=0, timeout=3)
                )
                stream.push_text("Hello there.")
                stream.end_input()
                with pytest.raises(Exception):  # noqa: B017
                    async for _ in stream:
                        pass
                for _ in range(40):
                    await asyncio.sleep(0.1)
                    if alerts._tasks:
                        await asyncio.gather(*alerts._tasks)
                        break
        finally:
            await runner.cleanup()

    run(go())
    assert len(mail.sent) == 1
    assert "credit is used up" in mail.sent[0]["Subject"]
    assert "quota_exceeded" in mail.sent[0].get_content()


# ---------------------------------------------------------------- a test email from the live agent
class FakeSettings:
    """The `alert_test` row: None is off (SQL null), a provider name is a pending test."""

    def __init__(self, value):
        self.value = value or None

    def table(self, name):
        assert name == "settings"
        return self

    def update(self, values):
        self._new = values["value"]
        return self

    def eq(self, column, value):
        return self

    @property
    def not_(self):
        return self

    def is_(self, column, value):
        assert value == "null"
        return self

    def execute(self):
        if self.value is None:
            return SimpleNamespace(data=[])
        self.value = self._new
        return SimpleNamespace(data=[{"key": "alert_test"}])


def test_the_test_setting_sends_one_marked_email_and_clears_itself(mail, monkeypatch):
    settings = FakeSettings("elevenlabs")
    monkeypatch.setattr(alerts, "get_supabase", lambda: settings)
    assert run(alerts.send_test("elevenlabs"))
    assert not run(alerts.send_test("elevenlabs"))  # the next call finds it cleared
    assert settings.value is None and len(mail.sent) == 1
    assert mail.sent[0]["Subject"].startswith("TEST: ")
    assert "sent by the live agent" in mail.sent[0].get_content()


@pytest.mark.parametrize("value", ["", None, "somebody", False])
def test_an_empty_or_unknown_test_setting_does_nothing(mail, monkeypatch, value):
    monkeypatch.setattr(alerts, "get_supabase", lambda: FakeSettings(value or ""))
    assert not run(alerts.send_test(value))
    assert mail.sent == []


def test_a_test_email_never_touches_the_real_alert_state(mail, monkeypatch):
    monkeypatch.setattr(alerts, "get_supabase", lambda: FakeSettings("gemini"))
    run(alerts.send_test("gemini"))
    assert mail.db.rows["gemini"]["status"] == "ok"


def test_a_gemini_credit_error_from_the_keyword_helper_sends_the_gemini_alert(
    monkeypatch,
):
    import agent

    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    detector = agent.build_keyterm_llm()
    sent = []
    monkeypatch.setattr(alerts, "_spawn", lambda coro: (coro.close(), sent.append(1)))
    error = SimpleNamespace(
        error=Exception("402: your prepayment credits are depleted")
    )
    detector.emit("error", error)
    assert sent
