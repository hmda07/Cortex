"""Delivery of private Cortex briefings by email."""

import os
import re
import smtplib
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from cortex.credentials import account_password
from cortex.models import MailboxAccount, User


MAX_DELIVERY_CHARS = 9000


def _smtp_settings(account):
    """Use an explicitly configured SMTP host, or safely infer the common pair."""
    if account.smtp_host:
        return account.smtp_host, account.smtp_port or 465
    if account.host == "imap.gmail.com":
        return "smtp.gmail.com", 465
    if account.host.startswith("imap."):
        return f"smtp.{account.host[5:]}", 465
    return account.host, 465


def _briefing_recipients(user):
    """Use a private deployment setting, falling back to the workspace owner."""
    configured = os.environ.get("CORTEX_BRIEFING_TO", "") if User.query.count() == 1 else ""
    recipients = [address.strip() for address in configured.split(",") if address.strip()]
    return recipients or [user.email]


def _delivery_text(briefing):
    """Keep the stored memory complete, but send a compact, mail-safe digest."""
    from cortex.briefing_email_view import plain_text,public_url
    structured=plain_text(briefing,public_url())
    if structured is not None:return structured
    value = (briefing.body or "").replace("\x00", " ")
    value = re.sub(r"https?://\S+|www\.\S+", "[ligação removida]", value, flags=re.IGNORECASE)
    value = re.sub(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", "[endereço registado]", value, flags=re.IGNORECASE)
    value = re.sub(r"(?m)^\s*#{1,6}\s+", "", value).replace("**", "")
    value = re.sub(r"\n{3,}", "\n\n", value).strip()
    if len(value) > MAX_DELIVERY_CHARS:
        value = value[:MAX_DELIVERY_CHARS].rsplit("\n", 1)[0] + "\n\n[Resumo encurtado no email; versão completa guardada no Cortex.]"
    return value + "\n\n---\nVersão completa guardada no Cortex como memória privada."


def send_briefing_email(user, briefing):
    """Send a private briefing only to explicitly configured recipients."""
    sender_email = os.environ.get("CORTEX_BRIEFING_FROM", "").strip().lower()
    sender = MailboxAccount.query.filter_by(user_id=user.id, is_active=True, email_address=sender_email).first() if sender_email else None
    if sender is None:
        sender = (MailboxAccount.query.filter_by(user_id=user.id, is_active=True)
                  .order_by(MailboxAccount.created_at).first())
    if not sender:
        raise RuntimeError("Não existe uma conta de envio configurada.")

    message = EmailMessage()
    message["Subject"] = briefing.title
    message["From"] = sender.email_address
    message["To"] = ", ".join(_briefing_recipients(user))
    message["Date"] = formatdate(localtime=True)
    sender_domain = sender.email_address.rpartition("@")[2]
    message["Message-ID"] = make_msgid(domain=sender_domain or None)
    message["Reply-To"] = sender.email_address
    message["X-Cortex-Report"] = "daily-briefing"
    message.set_content(_delivery_text(briefing), charset="utf-8")
    from cortex.briefing_email_view import render_html,public_url
    from cortex.cases import origin_color
    palette={a.label:origin_color(user.id,a.id) for a in MailboxAccount.query.filter_by(user_id=user.id).all()}
    message.add_alternative(render_html(briefing,public_url(),palette,fallback_text=_delivery_text(briefing)),subtype='html',charset='utf-8')

    try:
        smtp_host, smtp_port = _smtp_settings(sender)
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30) as client:
            client.login(sender.username, account_password(sender))
            client.send_message(message)
    except smtplib.SMTPDataError as exc:
        raise RuntimeError(f"O servidor de email recusou o conteúdo do briefing ({exc.smtp_code}).") from exc
    except Exception as exc:
        raise RuntimeError("Não foi possível enviar o briefing por email.") from exc


_send_briefing_implementation = send_briefing_email


def send_briefing_email(user, briefing):
    from cortex.day_services import mark_delivery
    try:
        result = _send_briefing_implementation(user, briefing)
    except Exception:
        mark_delivery(user.id, getattr(briefing, "id", None), False)
        raise
    mark_delivery(user.id, getattr(briefing, "id", None), True)
    return result

