"""Monday "Cortex" section of the morning briefing: what Cortex itself did last week."""
from datetime import timedelta

from sqlalchemy import func

from cortex.extensions import db
from cortex.day_services import local_day, utcnow

GROUPS = (
    ("Briefing, focos e assistente", None),
    ("Leitura de emails novos", {"memory", "followups"}),
    ("Leitura do histórico (lotes)", {"memory_batch"}),
    ("Anexos lidos pela IA", {"attachment_ai"}),
    ("Fichas de pessoas e empresas", {"entity_profile"}),
)


def _usd(value):
    return f"{value:.2f} USD" if value >= 0.1 or not value else f"{value:.3f} USD"


def section(user_id, today=None):
    """Return the markdown section, or '' when it is not Monday."""
    today = today or local_day()
    if today.weekday() != 0:
        return ""
    from cortex.day_models import DayApiUsage
    from cortex.read_pipeline import CortexReading
    since = utcnow() - timedelta(days=7)
    rows = (db.session.query(DayApiUsage.purpose, func.coalesce(func.sum(DayApiUsage.estimated_usd), 0),
                             func.sum(DayApiUsage.status == "failed"),
                             func.sum((DayApiUsage.status == "success") & DayApiUsage.estimated_usd.is_(None)))
            .filter(DayApiUsage.user_id == user_id, DayApiUsage.created_at >= since)
            .group_by(DayApiUsage.purpose).all())
    by_purpose = {purpose: (float(usd or 0), int(failed or 0), int(unpriced or 0)) for purpose, usd, failed, unpriced in rows}
    known = set().union(*(group for _, group in GROUPS if group))
    lines = ["", "## Cortex — resumo da semana"]
    total = 0.0
    spend = []
    for label, group in GROUPS:
        purposes = [p for p in by_purpose if (p in group if group else p not in known)]
        value = sum(by_purpose[p][0] for p in purposes)
        total += value
        if value:
            spend.append(f"{label}: {_usd(value)}")
    lines.append(f"- Gasto estimado em IA nos últimos 7 dias: {_usd(total)}" + (" (" + "; ".join(spend) + ")" if spend else "") + ".")
    unpriced = sum(v[2] for v in by_purpose.values())
    failed = sum(v[1] for v in by_purpose.values())
    if unpriced:
        lines.append(f"- {unpriced} pedido(s) sem custo conhecido: o total acima pode estar abaixo do real.")
    if failed:
        lines.append(f"- {failed} pedido(s) à IA falharam (saldo, limite ou serviço ocupado); os pedidos em atraso voltam a ser tentados.")

    counts = dict(db.session.query(CortexReading.state, func.count()).filter(CortexReading.user_id == user_id)
                  .group_by(CortexReading.state).all())
    read_week = CortexReading.query.filter(CortexReading.user_id == user_id, CortexReading.state == "read",
                                           CortexReading.completed_at >= since).count()
    remaining = sum(v for k, v in counts.items() if k != "read")
    pace = f"; ao ritmo desta semana faltam cerca de {round(remaining / read_week * 7)} dias" if read_week and remaining else ""
    lines.append(f"- Emails lidos integralmente esta semana: {read_week}. Por ler: {remaining}"
                 + (f" ({counts.get('blocked', 0)} com impedimento)" if counts.get("blocked") else "") + pace + ".")

    from cortex.attachment_ai import AttachmentAiJob, summary as attachment_summary
    transcribed = AttachmentAiJob.query.filter(AttachmentAiJob.user_id == user_id, AttachmentAiJob.state == "done",
                                               AttachmentAiJob.updated_at >= since).count()
    files = attachment_summary(user_id)
    waiting = files.get("ai_queued", 0)
    unreadable = files.get("unreadable", 0)
    if transcribed or waiting or unreadable:
        lines.append(f"- Anexos lidos pela IA esta semana: {transcribed}; à espera: {waiting}; impossíveis de abrir (rar, vídeo, demasiado grandes): {unreadable}.")

    from cortex.receipt_rules import CortexRule, RuleExecution
    bad = (db.session.query(CortexRule.name, func.count(RuleExecution.id))
           .join(CortexRule, CortexRule.id == RuleExecution.rule_id)
           .filter(RuleExecution.user_id == user_id, RuleExecution.state.in_(("failed", "interrupted")),
                   RuleExecution.started_at >= since.replace(tzinfo=None))
           .group_by(CortexRule.name).all())
    if bad:
        lines.append("- Regras com falhas: " + "; ".join(f"{name} ({n}x)" for name, n in bad) + ". Conferir em Regras.")
    else:
        lines.append("- Regras: nenhuma execução falhou esta semana.")

    from cortex.people import CortexEntity
    profiles = CortexEntity.query.filter(CortexEntity.user_id == user_id, CortexEntity.profile.isnot(None)).count()
    people = CortexEntity.query.filter(CortexEntity.user_id == user_id, CortexEntity.kind == "person", CortexEntity.sent_count > 0).count()
    if people:
        lines.append(f"- Pessoas e empresas: {people} pessoas com quem trocaste emails; {profiles} fichas escritas.")
    return "\n".join(lines)
