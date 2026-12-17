"""Private day preparation, with immutable source snapshots and delivery health."""
import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from cortex.ai import generate_cortex_report
from cortex.extensions import db
from cortex.models import MailboxAccount, MailMessage, Memory
from cortex.day_models import DayBriefingRun
from cortex.day_services import account_health, failure_alert, snapshot, usage_summary, utcnow

log = logging.getLogger("cortex.briefing")


@contextmanager
def _timed(stage, timings):
    """Record how long each preparation stage takes, even when it fails."""
    started = time.monotonic()
    try:
        yield
    finally:
        timings.append(f"{stage}={time.monotonic() - started:.1f}s")


BRIEFING_WINDOWS = {
    "daily": (24, "Preparação do dia"),
    "update_1030": (4, "Atualização CEO — 10:30"),
    "update_1400": (4, "Atualização CEO — 14:00"),
    "update_1600": (3, "Atualização CEO — 16:00"),
    "weekly": (168, "Revisão executiva semanal"),
}


def create_briefing(user_id: int, kind: str, notify_failure=True) -> Memory:
    if kind not in BRIEFING_WINDOWS:
        raise ValueError("Tipo de briefing inválido.")
    run = DayBriefingRun(user_id=user_id, kind=kind, status="generating", started_at=utcnow(), snapshot_json=json.dumps(snapshot(user_id),ensure_ascii=False))
    db.session.add(run)
    db.session.commit()
    timings = []
    started = time.monotonic()
    try:
        if kind == "daily":
            from cortex.receipt_rules import run_receipts
            try:
                with _timed("recibos", timings):run_receipts(user_id)
            except Exception:db.session.rollback()
            from cortex.focus_engine import generate_suggestions
            try:
                with _timed("focos", timings):generate_suggestions(user_id)
            except Exception:
                db.session.rollback()
        hours, label = BRIEFING_WINDOWS[kind]
        cutoff = utcnow() - timedelta(hours=hours)
        records = (MailMessage.query.join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id)
                   .filter(MailboxAccount.user_id == user_id, MailMessage.sent_at >= cutoff)
                   .order_by(MailMessage.sent_at.desc(), MailMessage.id.desc()).limit(160).all())
        with _timed("relatorio_ia", timings):
            report = generate_cortex_report(records, kind=kind, hours=hours, user_id=user_id)
        if kind == "daily":
            from cortex.receipt_rules import briefing_section
            from cortex.business_watches import briefing_section as business_briefing
            try:
                with _timed("negocios", timings):report += "\n" + business_briefing(user_id)
            except Exception:
                db.session.rollback();report += "\n\n## Análise das ON\nAnálise indisponível: não equivale a ausência de situações importantes. Conferir Regras."
            try:
                with _timed("recebimentos", timings):report += "\n" + briefing_section(user_id)
            except Exception:
                db.session.rollback()
                report += "\n\n## Recebimentos por recibos\nResumo indisponível: conferir a regra e a cobertura no separador Regras."
            try:
                from cortex.info_read import briefing_section as info_read_briefing
                section = info_read_briefing(user_id)
                if section:report += "\n" + section
            except Exception:
                db.session.rollback()
                report += "\n\n## Emails marcados como lidos pelo Cortex\nResumo indisponível: conferir as regras no separador Regras."
            try:
                from cortex.weekly_summary import section as weekly_cortex
                with _timed("resumo_cortex", timings):
                    section = weekly_cortex(user_id)
                if section:report += "\n" + section
            except Exception:
                db.session.rollback()
        health = account_health(user_id)
        coverage = [f"{item['label']}: {item['state']}; última execução sem erro: {item['last_success']}" for item in health]
        report += "\n\nDados consultados\n" + ("\n".join(coverage) if coverage else "Sem contas ativas.")
        report += "\nCorreio importado por lotes; histórico possivelmente incompleto. Agenda: apenas compromissos registados no Cortex."
        costs = usage_summary(user_id)
        if costs["warn"]:
            report += "\nAviso: o consumo estimado deste mês atingiu 80% do valor de aviso definido. Consulte Dados e consumo no Cortex."
        from cortex.day_services import ZONE
        title = f"{label} — {utcnow().astimezone(ZONE).strftime('%d/%m/%Y %H:%M')}"
        if kind=='daily':
            from cortex.briefing_priority import reorder_body
            report=reorder_body(report)
        memory = Memory(user_id=user_id, title=title, body=report, tags=f"briefing,ceo,{kind},email")
        db.session.add(memory)
        db.session.flush()
        run.memory_id, run.status, run.completed_at = memory.id, "generated", utcnow()
        db.session.commit()
        log.info("Briefing %s generated for owner id=%s in %.1fs (%s).", kind, user_id, time.monotonic() - started, ", ".join(timings))
        return memory
    except Exception as exc:
        db.session.rollback()
        run = db.session.get(DayBriefingRun, run.id)
        run.status, run.completed_at = "failed", utcnow()
        allowed = {"insufficient_quota","rate_limit_exceeded","credit_balance_exhausted","organization_spend_limit_exceeded","project_spend_limit_exceeded","organization_usage_limit_exceeded","connection_or_timeout","http_429","api_incomplete_response","api_empty_text","api_key_missing"}
        allowed |= {"invalid_api_key", "model_not_found"}
        code = str(exc)
        run.error_code = code if code in allowed or re.fullmatch(r"http_\d{3}", code) else type(exc).__name__[:80]
        db.session.commit()
        log.error("Briefing %s failed for owner id=%s after %.1fs (%s), code=%s.", kind, user_id, time.monotonic() - started, ", ".join(timings), run.error_code)
        if notify_failure:
            failure_alert(run)
        raise
