"""Send one test credit alert email, to check the Gmail app password before relying on it.

    ALERT_SMTP_USER=sender@gmail.com ALERT_SMTP_PASSWORD='app password' \\
        uv run python scripts/send_test_alert.py [elevenlabs|gemini]

The address comes from the `alert_email_to` setting. This only sends the email; it does not touch the
shared alert state, so a real alert is still sent when a provider really runs out.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import alerts
from supabase_client import get_supabase


def main(provider: str) -> None:
    row = (
        get_supabase()
        .table("settings")
        .select("value")
        .eq("key", "alert_email_to")
        .execute()
        .data
    )
    alerts.configure(row[0]["value"] if row else None, "test message")
    if not alerts._configured():
        sys.exit(
            "Set ALERT_SMTP_USER and ALERT_SMTP_PASSWORD, and the alert_email_to setting."
        )
    message = alerts.build_test_message(provider, "sent from a laptop")
    alerts._send(message)
    print(f"sent a test email to {message['To']}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "elevenlabs")
