"""Nightly rule: drop the HTML copy of emails that Cortex has already read into memory.

HTML is about three quarters of the database. Once an email is fully read (cortex_reading
state 'read'), its visible text is enough: the text the reader used is kept in body_text,
so the reading digests do not change and nothing is read (or paid) twice.

Never touched: emails newer than the rule's age limit, and every email that a business
rule, receipt, ON notice, pickup notice or case still points to (they parse the HTML).
The attachments and the original on the mail server are not changed.
SQLite reuses the freed space for new data; the file itself only shrinks after a VACUUM.
"""
import json
import time
from datetime import datetime, timedelta, timezone

from flask import redirect, url_for
from flask_login import current_user, login_required
from sqlalchemy import exists, select

from cortex.extensions import db
from cortex.models import AuditEvent, FollowUp, MailboxAccount, MailMessage
from cortex.receipt_rules import CortexRule, RuleExecution, rules_bp

KIND = "html_cleanup"
KEY = "html-cleanup:nightly"
THEME = "Manutenção do Cortex"
DEFAULTS = dict(older_than_days=30, batch=500, max_seconds=900)


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def summary(config):
    return ("Todas as noites, apaga a cópia HTML dos emails com mais de {d} dias que o Cortex já leu para a memória, "
            "guardando o texto visível. Não toca em emails usados por regras de negócio, recibos, avisos de ON, "
            "levantamentos ou casos, nem no correio do servidor.").format(d=config.get("older_than_days", 30))


def _protected():
    """Emails whose HTML is still parsed by another rule."""
    from cortex.business_watches import BusinessSource
    from cortex.cases import CaseEvidence
    from cortex.on_notice_read import OnNoticeRead
    from cortex.pickup_notices import PickupNotice
    from cortex.receipt_rules import ReceiptMail
    tables = [(BusinessSource, BusinessSource.message_id), (CaseEvidence, CaseEvidence.message_id),
              (OnNoticeRead, OnNoticeRead.message_id), (PickupNotice, PickupNotice.message_id),
              (ReceiptMail, ReceiptMail.message_id), (FollowUp, FollowUp.source_message_id)]
    return [exists(select(column).where(column == MailMessage.id)) for _, column in tables]


def candidates(owner, config, limit):
    from cortex.read_pipeline import CortexReading
    cutoff = now() - timedelta(days=int(config.get("older_than_days", 30)))
    query = (db.session.query(MailMessage.id)
             .join(MailboxAccount, MailboxAccount.id == MailMessage.mailbox_account_id)
             .join(CortexReading, (CortexReading.message_id == MailMessage.id) & (CortexReading.user_id == owner))
             .filter(MailboxAccount.user_id == owner, CortexReading.state == "read", MailMessage.body_html.isnot(None),
                     MailMessage.sent_at < cutoff, ~MailMessage.subject.ilike("%ON/%"), ~MailMessage.subject.ilike("%LISTAGEM DE ON%")))
    for clause in _protected():
        query = query.filter(~clause)
    return [row.id for row in query.order_by(MailMessage.id).limit(limit).all()]


def clean(message):
    """Keep the exact text the reader used, then drop the HTML. Returns the bytes freed."""
    from cortex.read_pipeline import body_text
    if not message.body_html:
        return 0
    freed = len(message.body_html.encode("utf-8", errors="replace"))
    if not (message.body_text and message.body_text.strip()):
        message.body_text = body_text(message)
    message.body_html = None
    return freed


def run(owner, max_seconds=None):
    rule = CortexRule.query.filter_by(user_id=owner, kind=KIND, enabled=True).first()
    if rule is None:
        return None
    config = dict(DEFAULTS, **{k: v for k, v in json.loads(rule.config_json or "{}").items() if k in DEFAULTS})
    deadline = time.monotonic() + (max_seconds or int(config["max_seconds"]))
    execution = RuleExecution(user_id=owner, rule_id=rule.id)
    db.session.add(execution)
    db.session.commit()
    result = dict(cleaned=0, freed_mb=0.0)
    freed = 0
    try:
        while time.monotonic() < deadline:
            ids = candidates(owner, config, int(config["batch"]))
            if not ids:
                break
            for mid in ids:
                freed += clean(db.session.get(MailMessage, mid))
                result["cleaned"] += 1
            db.session.commit()  # Short transactions: the app and the sync keep using the database.
        result["freed_mb"] = round(freed / 1048576, 1)
        execution = db.session.get(RuleExecution, execution.id)
        execution.state = "done"
        execution.finished_at = now()
        execution.result_json = json.dumps(result)
        if result["cleaned"]:
            db.session.add(AuditEvent(user_id=owner, event_type="html_cleanup_done"))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        execution = db.session.get(RuleExecution, execution.id)
        execution.state = "failed"
        execution.finished_at = now()
        execution.result_json = json.dumps(dict(result, freed_mb=round(freed / 1048576, 1), error_code=type(exc).__name__))
        db.session.commit()
        raise
    return result


def briefing_line(owner, since):
    rows = (RuleExecution.query.join(CortexRule, CortexRule.id == RuleExecution.rule_id)
            .filter(RuleExecution.user_id == owner, CortexRule.kind == KIND, RuleExecution.finished_at >= since,
                    RuleExecution.state == "done").all())
    cleaned = sum(json.loads(r.result_json or "{}").get("cleaned", 0) for r in rows)
    freed = sum(json.loads(r.result_json or "{}").get("freed_mb", 0) for r in rows)
    if not cleaned:
        return ""
    return f"**Limpeza da base de dados:** HTML retirado de {cleaned} emails já lidos ({freed:.1f} MB); o texto ficou guardado."


@rules_bp.post("/regras/<ident>/limpeza")
@login_required
def html_cleanup_toggle(ident):
    rule = CortexRule.query.filter_by(id=ident, user_id=current_user.id, kind=KIND).first_or_404()
    rule.enabled = not rule.enabled
    rule.version += 1
    db.session.add(AuditEvent(user_id=current_user.id, event_type="html_cleanup_" + ("enabled" if rule.enabled else "paused")))
    db.session.commit()
    return redirect(url_for("rules.detail", ident=ident))
