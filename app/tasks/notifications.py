"""
ARQ Background Tasks — Email Notifications
==========================================
These run in a separate worker process (see docker-compose.yml: worker service).
Called via background_tasks.add_task() from API endpoints.
"""
import logging
from typing import Optional

import aiosmtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from arq.connections import RedisSettings

from app.core.config import settings

logger = logging.getLogger(__name__)


# ── Email helper ──────────────────────────────────────────────────────────────

async def send_email(to: str, subject: str, html_body: str) -> None:
    """Send a single email via SMTP (Amazon SES or any SMTP provider)."""
    if not settings.SMTP_HOST:
        logger.warning("SMTP not configured — email skipped: %s", subject)
        return

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = f"{settings.EMAIL_FROM_NAME} <{settings.EMAIL_FROM}>"
    msg["To"]      = to
    msg.attach(MIMEText(html_body, "html"))

    try:
        await aiosmtplib.send(
            msg,
            hostname=settings.SMTP_HOST,
            port=settings.SMTP_PORT,
            username=settings.SMTP_USER,
            password=settings.SMTP_PASSWORD,
            use_tls=False,
            start_tls=True,
        )
        logger.info("Email sent to %s: %s", to, subject)
    except Exception as e:
        logger.error("Failed to send email to %s: %s", to, e)


def _base_template(content: str) -> str:
    return f"""
    <html><body style="font-family:Arial,sans-serif;max-width:600px;margin:auto;padding:20px">
      <div style="background:#1B2A4A;padding:16px;border-radius:8px 8px 0 0">
        <h2 style="color:white;margin:0">PO Approval System</h2>
      </div>
      <div style="border:1px solid #ddd;border-top:none;padding:24px;border-radius:0 0 8px 8px">
        {content}
        <hr style="margin:24px 0;border:none;border-top:1px solid #eee">
        <p style="color:#888;font-size:12px">
          This is an automated notification from the PO Approval System.<br>
          Please do not reply to this email.
        </p>
      </div>
    </body></html>
    """


# ── Notification tasks ────────────────────────────────────────────────────────

async def send_approval_request_email(ctx, po_id: str, level: int) -> None:
    """
    Notify the L{level} approver that a PO is waiting for their action.
    ctx is required by ARQ — it passes job context as first argument.
    """
    logger.info("NOTIFY: PO %s is waiting for L%d approval", po_id, level)
    # TODO: wire up DB query + send_email() once DB is running


async def send_status_update_email(ctx, po_id: str, action: str,
                                   new_status: str) -> None:
    """Notify the requester of a status change on their PO."""
    action_messages = {
        "approve": ("approved ✓", "#16A34A"),
        "reject":  ("rejected ✗", "#DC2626"),
        "return":  ("returned for your attention", "#B45309"),
    }
    label, color = action_messages.get(action, (action, "#1B2A4A"))
    logger.info("NOTIFY: PO %s has been %s", po_id, label)
    # TODO: wire up DB query + send_email() once DB is running


async def send_reminder_email(ctx, po_id: str, level: int,
                              hours_overdue: int) -> None:
    """SLA reminder — sent when an approval is overdue."""
    logger.info(
        "REMINDER: PO %s has been waiting for L%d approval for %d hours",
        po_id, level, hours_overdue
    )


# ── Redis settings helper ─────────────────────────────────────────────────────

def _parse_redis_settings(url: str) -> RedisSettings:
    """Convert redis://host:port URL string into ARQ RedisSettings object."""
    url = url.replace("redis://", "")
    if "@" in url:
        _, url = url.split("@", 1)
    host, port = url.split(":") if ":" in url else (url, "6379")
    return RedisSettings(host=host, port=int(port))


# ── ARQ Worker Settings ───────────────────────────────────────────────────────

class WorkerSettings:
    """ARQ worker configuration."""
    functions = [
        send_approval_request_email,
        send_status_update_email,
        send_reminder_email,
    ]
    redis_settings = _parse_redis_settings(settings.REDIS_URL)  # ← fixed attribute name
    max_jobs = 10
    job_timeout = 300