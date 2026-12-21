"""Owner rules for "for information" emails: mark as read as soon as they arrive, or move junk to spam.

The owner lists senders (address or @domain) and/or subject phrases. A matching unread
inbox email is marked as read on the IMAP server at the first sync after it arrives
(owner decision, 21/12/2026). Marking does not touch Cortex's own reading: the email
stays queued and its content still goes into memory afterwards.
Every mark is verified on the server and recorded; the morning briefing lists them.

A rule with mode "junk" instead moves matching inbox emails (phishing, spam) to the
account's spam folder, without waiting for semantic reading. Moving is reversible.
"""
import json
import time
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses
from types import SimpleNamespace

from flask import abort, flash, redirect, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import and_, exists, or_, select

from cortex.extensions import db
from cortex.models import AuditEvent, MailboxAccount, MailMessage, Memory
from cortex.receipt_rules import CortexRule, RuleExecution, RuleRevision, rules_bp

KIND = "info_read"
RECENT_DAYS = 30
THEME = "Correio só para conhecimento"


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class InfoReadRecord(db.Model):
    __tablename__ = "info_read_records"
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey("mail_messages.id"), primary_key=True)
    rule_id = db.Column(db.String(32), db.ForeignKey("cortex_rules.id"), nullable=False, index=True)
    state = db.Column(db.String(24), nullable=False, default="marked")  # marked, already_read, moved, review
    error_code = db.Column(db.String(160), nullable=False, default="")
    attempted_at = db.Column(db.DateTime, nullable=False, default=now)
    marked_at = db.Column(db.DateTime, index=True)


def _lines(value, limit=100):
    items = []
    for raw in str(value or "").replace(",", "\n").replace(";", "\n").splitlines():
        item = raw.strip().casefold()
        if item and item not in items:
            items.append(item[:200])
    return items[:limit]


def parse_config(form, accounts):
    senders = _lines(form.get("senders"))
    subjects = _lines(form.get("subjects"))
    if not senders and not subjects:
        raise ValueError("Indica pelo menos um remetente ou uma frase do assunto.")
    for sender in senders:
        if "@" not in sender or " " in sender:
            raise ValueError(f"Remetente inválido: {sender}. Usa o endereço completo ou @dominio.")
    chosen = [int(a) for a in form.getlist("account_ids") if a.isdigit() and int(a) in accounts]
    if not chosen:
        raise ValueError("Escolhe pelo menos uma conta de correio.")
    mode = form.get("mode", "read")
    if mode not in ("read", "junk"):
        raise ValueError("Ação inválida.")
    return dict(senders=senders, subjects=subjects, account_ids=chosen, mode=mode)


def matches(config, message):
    """Sender rule and subject rule; when both are given, both must hold."""
    senders = config.get("senders") or []
    subjects = config.get("subjects") or []
    if senders:
        found = [a.casefold() for _, a in getaddresses([message.sender or ""]) if a]
        if len(found) != 1:
            return False
        address = found[0]
        if not any(address == s or (s.startswith("@") and address.endswith(s)) for s in senders):
            return False
    if subjects:
        subject = (message.subject or "").casefold()
        if not any(s in subject for s in subjects):
            return False
    return bool(senders or subjects)


def _summary(config):
    parts = []
    if config.get("senders"):
        parts.append("Remetentes: " + ", ".join(config["senders"]))
    if config.get("subjects"):
        parts.append("Assunto contém: " + ", ".join(config["subjects"]))
    if config.get("mode") == "junk":
        return ("Move para a pasta de spam, sem ler para a memória, cada email da caixa de entrada que cumpra esta regra. "
                "O email não é apagado e pode ser recuperado na pasta de spam. " + " · ".join(parts))
    return ("Marca como lido, na caixa de entrada, cada email que cumpra esta regra, "
            "assim que chega (o Cortex lê-o para a memória a seguir). " + " · ".join(parts))


def _save(rule, owner, name, config, fresh):
    meta = json.loads(rule.config_json or "{}").get("_catalog") or dict(theme=THEME, status="defined", source="Definida pelo utilizador na página Regras.", check="Conferir a lista de emails marcados nesta página e o resumo no briefing da manhã.", order=0)
    config = dict(config, _catalog=meta)
    if not fresh:
        rule.version += 1
    rule.name = name[:180] or "Correio só para conhecimento"
    rule.summary = _summary(config)
    rule.config_json = json.dumps(config, ensure_ascii=False, sort_keys=True)
    db.session.add(RuleRevision(user_id=owner, rule_id=rule.id, version=rule.version, snapshot_json=json.dumps(
        dict(name=rule.name, summary=rule.summary, config=config, enabled=rule.enabled, kind=rule.kind), ensure_ascii=False)))
    db.session.add(AuditEvent(user_id=owner, event_type="info_read_rule_saved"))
    db.session.commit()


def owner_accounts(owner):
    return {a.id: a for a in MailboxAccount.query.filter_by(user_id=owner, is_active=True).all()}


@rules_bp.post("/regras/lidos/nova")
@login_required
def info_read_create():
    accounts = owner_accounts(current_user.id)
    try:
        config = parse_config(request.form, accounts)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("rules.index"))
    import uuid
    rule = CortexRule(user_id=current_user.id, key="info-read:" + uuid.uuid4().hex[:12], kind=KIND,
                      name="", summary="", config_json="{}", enabled=True)
    db.session.add(rule)
    db.session.flush()
    _save(rule, current_user.id, request.form.get("name", "").strip(), config, True)
    return redirect(url_for("rules.detail", ident=rule.id))


@rules_bp.post("/regras/<ident>/lidos")
@login_required
def info_read_update(ident):
    rule = CortexRule.query.filter_by(id=ident, user_id=current_user.id, kind=KIND).first_or_404()
    if request.form.get("action") == "toggle":
        rule.enabled = not rule.enabled
        rule.version += 1
        db.session.add(AuditEvent(user_id=current_user.id, event_type="info_read_rule_" + ("enabled" if rule.enabled else "paused")))
        db.session.commit()
        return redirect(url_for("rules.detail", ident=ident))
    try:
        config = parse_config(request.form, owner_accounts(current_user.id))
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("rules.detail", ident=ident))
    _save(rule, current_user.id, request.form.get("name", "").strip() or rule.name, config, False)
    return redirect(url_for("rules.detail", ident=ident))


def recent_records(owner, rule_id, limit=30):
    return (db.session.query(InfoReadRecord, MailMessage).join(MailMessage, MailMessage.id == InfoReadRecord.message_id)
            .filter(InfoReadRecord.user_id == owner, InfoReadRecord.rule_id == rule_id)
            .order_by(InfoReadRecord.attempted_at.desc()).limit(limit).all())


def _candidates(owner, rule, config, limit, days=RECENT_DAYS):
    done = exists(select(InfoReadRecord.message_id).where(InfoReadRecord.user_id == owner, InfoReadRecord.message_id == MailMessage.id,
                                                         InfoReadRecord.state.in_(["marked", "already_read", "moved"])))
    retry = exists(select(InfoReadRecord.message_id).where(InfoReadRecord.user_id == owner, InfoReadRecord.message_id == MailMessage.id,
                                                          InfoReadRecord.state == "review", InfoReadRecord.attempted_at > now() - timedelta(hours=24)))
    query = (db.session.query(MailMessage).join(MailboxAccount, MailboxAccount.id == MailMessage.mailbox_account_id)
             .filter(MailboxAccount.user_id == owner, MailboxAccount.is_active.is_(True), MailboxAccount.id.in_(config.get("account_ids", [])),
                     MailMessage.folder == MailboxAccount.inbox_folder, ~done, ~retry))
    if days:
        # Recent mail only on every sync: keeps the query fast (sent_at is indexed) on a large mailbox.
        # Mail without a Date header (e.g. the scanner's emails) has no sent_at: always in the window.
        query = query.filter(or_(MailMessage.sent_at >= now() - timedelta(days=days), MailMessage.sent_at.is_(None)))
    if config.get("mode") != "junk":
        # Information mail: marked as soon as it arrives, if still unread. Reading for memory goes on regardless.
        query = query.filter(or_(MailMessage.flags.is_(None), ~MailMessage.flags.contains("\\Seen")))
    if config.get("subjects") and not config.get("senders"):
        query = query.filter(or_(*[MailMessage.subject.ilike("%" + s.replace("%", "") + "%") for s in config["subjects"]]))
    if config.get("senders"):
        query = query.filter(or_(*[MailMessage.sender.ilike("%" + s.replace("%", "") + "%") for s in config["senders"]]))
    rows = query.order_by(MailMessage.sent_at.desc(), MailMessage.id.desc()).limit(limit * 4).all()
    return [m for m in rows if matches(config, m)][:limit]


def run(owner, max_messages=60, max_seconds=40, days=RECENT_DAYS):
    """Mark matching unread emails as read on the server (or move junk). Returns totals.

    days=None is the full sweep of the inbox, whatever the email's age (maintenance worker):
    it only marks as read; junk rules keep to recent mail."""
    from cortex.mail_actions import connection, move_message, set_seen
    totals = dict(checked=0, marked=0, already_read=0, moved=0, review=0)
    for rule in CortexRule.query.filter_by(user_id=owner, kind=KIND, enabled=True).all():
        config = json.loads(rule.config_json or "{}")
        if days is None and config.get("mode") == "junk":
            continue
        messages = _candidates(owner, rule, config, max_messages, days)
        if not messages:
            continue
        # Each rule gets its own time for the server work. Before, the time spent finding the
        # candidates of earlier rules counted too, so a rule could stop before its first email.
        started = time.monotonic()
        execution = RuleExecution(user_id=owner, rule_id=rule.id)
        db.session.add(execution)
        db.session.commit()
        result = dict(checked=0, marked=0, already_read=0, moved=0, review=0)
        junk = config.get("mode") == "junk"
        clients = {}
        try:
            for message in messages:
                if time.monotonic() - started >= max_seconds:
                    break
                record = db.session.get(InfoReadRecord, (owner, message.id)) or InfoReadRecord(user_id=owner, message_id=message.id, rule_id=rule.id)
                db.session.add(record)
                record.rule_id = rule.id
                record.attempted_at = now()
                result["checked"] += 1
                try:
                    account = MailboxAccount.query.filter_by(id=message.mailbox_account_id, user_id=owner, is_active=True).one()
                    if account.id not in clients:
                        clients[account.id] = connection(account)
                    info = SimpleNamespace(uid=message.uid, message_id=message.message_id, folder=message.folder,
                                           sender=message.sender, subject=message.subject, sent_at=message.sent_at)
                    if junk:
                        target = junk_folder(account.id)
                        if not target:
                            raise ValueError("no_spam_folder")
                        outcome = move_message(clients[account.id], info, target)
                        record.state = "moved"
                        record.error_code = "" if outcome == "moved" else outcome
                        record.marked_at = now()
                        result["moved"] += 1
                        db.session.commit()
                        continue
                    before, after = set_seen(clients[account.id], info, True)
                    message.flags = after
                    record.state = "already_read" if "\\Seen" in before.split() else "marked"
                    record.marked_at = now()
                    record.error_code = ""
                    result[record.state] += 1
                except Exception as exc:
                    db.session.rollback()
                    record = db.session.get(InfoReadRecord, (owner, message.id)) or InfoReadRecord(user_id=owner, message_id=message.id, rule_id=rule.id)
                    db.session.add(record)
                    record.attempted_at = now()
                    record.state = "review"
                    record.error_code = (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)[:160]
                    result["review"] += 1
                db.session.commit()
            execution = db.session.get(RuleExecution, execution.id)
            execution.state = "review" if result["review"] else "done"
            execution.finished_at = now()
            execution.result_json = json.dumps(result)
            if result["marked"]:
                db.session.add(AuditEvent(user_id=owner, event_type="info_read_marked"))
            db.session.commit()
        finally:
            for client in clients.values():
                try:
                    client.logout()
                except Exception:
                    pass
        for key, value in result.items():
            totals[key] += value
    return totals


def junk_folder(account_id):
    from cortex.models import MailboxFolder
    rows = MailboxFolder.query.filter_by(mailbox_account_id=account_id, is_selectable=True).all()
    flagged = [f.remote_name for f in rows if (f.special_use or "") == "junk"]
    named = [f.remote_name for f in rows if f.remote_name.rsplit(f.delimiter or ".", 1)[-1].casefold() in ("spam", "junk")]
    return (flagged or named or [None])[0]


def _memory_hint(owner, message_id):
    memory = (Memory.query.filter_by(user_id=owner).filter(Memory.body.contains(f"email #{message_id};"))
              .order_by(Memory.id).first())
    return memory.title if memory else ""


def briefing_section(owner, hours=24, per_rule=12):
    """Morning summary of what the rules marked as read in the last day."""
    since = now() - timedelta(hours=hours)
    lines = []
    for rule in CortexRule.query.filter_by(user_id=owner, kind=KIND).all():
        junk = json.loads(rule.config_json or "{}").get("mode") == "junk"
        rows = (db.session.query(InfoReadRecord, MailMessage).join(MailMessage, MailMessage.id == InfoReadRecord.message_id)
                .filter(InfoReadRecord.user_id == owner, InfoReadRecord.rule_id == rule.id,
                        InfoReadRecord.state == ("moved" if junk else "marked"), InfoReadRecord.marked_at >= since)
                .order_by(MailMessage.sent_at.desc()).all())
        review = InfoReadRecord.query.filter(InfoReadRecord.user_id == owner, InfoReadRecord.rule_id == rule.id,
                                             InfoReadRecord.state == "review", InfoReadRecord.attempted_at >= since).count()
        if not rows and not review:
            continue
        if not lines:
            lines += ["", "## Emails marcados como lidos pelo Cortex (últimas 24 h)"]
        lines.append(f"**{rule.name}:** {len(rows)} " + ("email" if len(rows) == 1 else "emails") + ((" movido" if len(rows) == 1 else " movidos") + " para spam" if junk else "")
                     + (f" · {review} por conferir (mantidos na caixa de entrada)" if review else "") + ".")
        if junk:
            continue  # Spam is listed only as a count.
        for record, message in rows[:per_rule]:
            sender = (getaddresses([message.sender or ""])[0][0] or getaddresses([message.sender or ""])[0][1] or "?")
            hint = _memory_hint(owner, message.id)
            lines.append(f"- {sender} — {message.subject or '(sem assunto)'}" + (f" → {hint}" if hint else ""))
        if len(rows) > per_rule:
            lines.append(f"- … e mais {len(rows) - per_rule}. Lista completa na regra, no separador Regras.")
    own_rules = bool(lines)
    automatic = _automatic_rules_lines(owner, since)
    if automatic:
        if not lines:
            lines += ["", "## Emails marcados como lidos pelo Cortex (últimas 24 h)"]
        lines += automatic
    if own_rules:
        lines.append("As tuas regras marcam estes emails assim que chegam; o Cortex lê-os na mesma para a memória.")
    return "\n".join(lines)


def _automatic_rules_lines(owner, since):
    """The specialised rules (ON notices, receipts, pickups, read receipts) in one short summary."""
    lines = []
    try:
        from cortex.on_notice_read import OnNoticeRead
        marked = OnNoticeRead.query.filter(OnNoticeRead.user_id == owner, OnNoticeRead.state == "marked", OnNoticeRead.marked_at >= since).all()
        kept = OnNoticeRead.query.filter(OnNoticeRead.user_id == owner, OnNoticeRead.state == "kept", OnNoticeRead.attempted_at >= since).all()
        if marked or kept:
            refs = [json.loads(r.evidence_json or "{}").get("reference") for r in marked]
            refs = [x for x in refs if x]
            text = f"**Avisos de ON:** {len(marked)} marcados como lidos após registo"
            if refs:
                text += " (" + ", ".join(refs[:12]) + ("…" if len(refs) > 12 else "") + ")"
            if kept:
                text += f"; {len(kept)} mantidos por ler por terem valor igual ou acima do limite"
            lines.append(text + ".")
    except Exception:
        db.session.rollback()
    try:
        from cortex.receipt_rules import ReceiptMail
        count = ReceiptMail.query.filter(ReceiptMail.user_id == owner, ReceiptMail.state == "marked", ReceiptMail.marked_at >= since).count()
        if count:
            lines.append(f"**Recibos (RC):** {count} marcados como lidos; os valores estão no resumo de recebimentos.")
    except Exception:
        db.session.rollback()
    try:
        from cortex.pickup_notices import PickupNotice
        rows = (db.session.query(PickupNotice, MailMessage).join(MailMessage, MailMessage.id == PickupNotice.message_id)
                .filter(PickupNotice.user_id == owner, PickupNotice.state == "marked", PickupNotice.marked_at >= since).all())
        if rows:
            names = [(m.subject or "").replace("RE: ", "").replace("ACESSO DE CLIENTE", "").strip() for _, m in rows]
            lines.append(f"**Levantamentos (motorista/viatura):** {len(rows)} marcados como lidos" + (" — " + ", ".join(n for n in names[:10] if n) if names else "") + ".")
    except Exception:
        db.session.rollback()
    try:
        from cortex.html_cleanup import briefing_line
        line = briefing_line(owner, since)
        if line:
            lines.append(line)
    except Exception:
        db.session.rollback()
    try:
        from cortex.read_receipts import ReadReceiptRecord
        count = ReadReceiptRecord.query.filter(ReadReceiptRecord.user_id == owner, ReadReceiptRecord.state == "confirmed", ReadReceiptRecord.updated_at >= since).count()
        if count:
            lines.append(f"**Confirmações de leitura (\"Lida:\"):** {count} marcadas como lidas.")
    except Exception:
        db.session.rollback()
    return lines
