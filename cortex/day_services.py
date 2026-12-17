"""Day preparation, provenance, health and cost accounting, scoped to the owner."""
import hashlib
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
from sqlalchemy import func, and_, or_
from cortex.extensions import db
from cortex.models import FollowUp, MailboxAccount, MailMessage, Memory, CalendarEvent, AuditEvent
from cortex.day_models import DayItemReview, DayItemHistory, DayBriefingRun, DayApiUsage, DayPreferences, DaySyncAttempt

ZONE = ZoneInfo("Africa/Luanda")


def utcnow():
    return datetime.now(timezone.utc)


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def local_day():
    return utcnow().astimezone(ZONE).date()


def is_cortex_report(message):
    subject = message.subject or ""
    body = message.body_text or ""
    return bool(re.match(r"^(?:Preparação do dia|CEO Briefing Diário|Atualização CEO — (?:10:30|14:00|16:00)|Revisão executiva semanal) — ", subject)) and any(marker in body for marker in ("Versão completa guardada no Cortex como memória privada.", "Guardado no Cortex como memória privada."))


def report_expression():
    subject = func.coalesce(MailMessage.subject, "")
    body = func.coalesce(MailMessage.body_text, "")
    labels = ("Preparação do dia", "CEO Briefing Diário", "Atualização CEO — 10:30", "Atualização CEO — 14:00", "Atualização CEO — 16:00", "Revisão executiva semanal")
    return and_(or_(*(subject.like(label + " — %") for label in labels)), or_(body.contains("Versão completa guardada no Cortex como memória privada."), body.contains("Guardado no Cortex como memória privada.")))


def eligible_mail_query(query):
    return query.filter(~report_expression())


def automatic_report_ids(user_id):
    return (db.session.query(MailMessage.id).join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id)
            .filter(MailboxAccount.user_id == user_id, report_expression()))


def display_time(value):
    return aware(value).astimezone(ZONE).strftime("%d/%m/%Y %H:%M") if value else "Sem registo"


def review_data(review):
    if review is None:
        return {"state": "unconfirmed", "mode": None, "version": 0}
    return {"state": review.state, "mode": review.mode, "responsible": review.responsible,
            "note": review.note, "deferred_until": str(review.deferred_until) if review.deferred_until else None,
            "focus_date": str(review.focus_date) if review.focus_date else None,
            "reviewed_at": aware(review.reviewed_at).isoformat(), "version": review.version}


def update_review(user_id, item_id, action, version, *, until=None, responsible="", note=None):
    item = FollowUp.query.filter_by(id=item_id, user_id=user_id).first()
    if item is None:
        raise LookupError("Assunto não encontrado.")
    review = DayItemReview.query.filter_by(follow_up_id=item_id, user_id=user_id).first()
    if (review.version if review else 0) != version:
        raise ValueError("O assunto mudou noutra janela. Atualize a página.")
    if action not in {"open", "completed", "waiting", "delegated", "deferred", "focus", "unfocus", "note"}:
        raise ValueError("Ação inválida.")
    if action == "note" and review is None:
        raise ValueError("Confirme primeiro o estado do assunto para guardar o seguimento.")
    if action == "deferred" and (until is None or until <= local_day()):
        raise ValueError("Escolha uma data posterior a hoje para voltar a rever o assunto.")
    if action == "delegated" and not responsible.strip():
        raise ValueError("Indique quem fica responsável pelo acompanhamento.")
    if action == "focus":
        if item.status != "open" or (review and review.state == "deferred" and review.deferred_until and review.deferred_until > local_day()):
            raise ValueError("Reabra o assunto antes de o escolher para hoje.")
    if action=='focus':
        from cortex.attention import plan_for
        plan=plan_for(user_id,item_id)
        if plan and plan.kind!='action': raise ValueError("Este assunto não é uma ação pessoal; revê primeiro o plano de acompanhamento.")
    before = review_data(review)
    if review is None:
        review = DayItemReview(user_id=user_id, follow_up_id=item_id, state="open", mode="waiting" if item.category in {"waiting", "stale"} else "mine")
        db.session.add(review)
    if action in {"open", "completed", "deferred", "waiting", "delegated"}:
        review.state = action if action in {"completed", "deferred"} else "open"
        review.deferred_until = until if action == "deferred" else None
        if action in {"open", "waiting", "delegated"}:
            review.mode = {"open": "mine", "waiting": "waiting", "delegated": "delegated"}[action]
        review.responsible = responsible.strip()[:120] if action == "delegated" else (review.responsible or "")
        if note is not None:
            review.note = note.strip()[:1000]
        item.status = "completed" if action == "completed" else "open"
        if action in {"waiting", "delegated"}:
            item.category = "waiting"
        elif action == "open":
            item.category = "todo"
        if action in {"completed", "deferred"}:
            review.focus_date = None
    elif action == "note":
        if note is not None:
            review.note = note.strip()[:1000]
    elif action == "focus":
        review.focus_date = local_day()
    else:
        review.focus_date = None
    review.reviewed_at = utcnow()
    item.updated_at = review.reviewed_at
    db.session.flush()
    db.session.add(DayItemHistory(user_id=user_id, follow_up_id=item_id,
                                before_json=json.dumps(before, ensure_ascii=False),
                                after_json=json.dumps(review_data(review), ensure_ascii=False)))
    db.session.add(AuditEvent(user_id=user_id, event_type=f"day_item_{action}"))
    db.session.commit()
    return review


def review_context(user_id):
    rows = DayItemReview.query.filter_by(user_id=user_id).all()
    result = {}
    for row in rows:
        result[row.follow_up_id] = review_data(row)
    return result


def snapshot(user_id):
    reviews = review_context(user_id)
    items = FollowUp.query.filter_by(user_id=user_id).order_by(FollowUp.updated_at.desc(), FollowUp.id.desc()).limit(500).all()
    result = {}
    for item in items:
        origin = (MailMessage.query.join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id)
                  .filter(MailboxAccount.user_id == user_id, MailMessage.id == item.source_message_id).first()) if item.source_message_id else None
        if origin is not None and is_cortex_report(origin) and item.id not in reviews:
            continue
        result[str(item.id)] = {"title": item.title, "state": item.status, "category": item.category,
                               "due": str(item.due_at) if item.due_at else None,
                               "updated": str(item.updated_at), "review": reviews.get(item.id)}
    return result


def changes_since_last(user_id, current=None):
    previous = DayBriefingRun.query.filter_by(user_id=user_id, kind="daily").filter(DayBriefingRun.memory_id.isnot(None)).order_by(DayBriefingRun.id.desc()).first()
    result = {"baseline": display_time(previous.started_at) if previous else None, "new": [], "changed": [], "completed": [], "replies": []}
    if previous:
        old = json.loads(previous.snapshot_json or "{}")
        for item_id, value in (current if current is not None else snapshot(user_id)).items():
            if item_id not in old:
                result["new"].append({"id": item_id, "title": value["title"]})
            elif value != old[item_id]:
                target = "completed" if value["state"] == "completed" and old[item_id]["state"] != "completed" else "changed"
                result[target].append({"id": item_id, "title": value["title"]})
    baseline = aware(previous.started_at) if previous else None
    if baseline:
        source_ids = [row[0] for row in db.session.query(FollowUp.source_message_id).filter(FollowUp.user_id == user_id, FollowUp.source_message_id.isnot(None)).all()]
        sources = MailMessage.query.join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id).filter(MailboxAccount.user_id == user_id, MailMessage.id.in_(source_ids)).all() if source_ids else []
        identifiers = {s.message_id for s in sources if s.message_id}
        replies = (MailMessage.query.join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id)
                   .filter(MailboxAccount.user_id == user_id, MailMessage.sent_at > baseline, MailMessage.in_reply_to.in_(identifiers))
                   .order_by(MailMessage.sent_at.desc()).limit(10).all()) if identifiers else []
        result["replies"] = [{"id": r.id, "subject": r.subject, "at": display_time(r.sent_at), "note": "Resposta identificada; confirmar conteúdo e estado."} for r in replies]
    return result


def account_health(user_id):
    health = []
    for account in MailboxAccount.query.filter_by(user_id=user_id, is_active=True).all():
        latest = DaySyncAttempt.query.filter_by(user_id=user_id, account_id=account.id).order_by(DaySyncAttempt.id.desc()).first()
        success = DaySyncAttempt.query.filter_by(user_id=user_id, account_id=account.id, success=True).order_by(DaySyncAttempt.id.desc()).first()
        fresh = success is not None and utcnow() - aware(success.completed_at) <= timedelta(hours=3)
        state = "Por verificar" if not latest else ("Falha recente" if not latest.success else ("Atualizado por lotes" if fresh else "Desatualizado"))
        health.append({"label": account.label, "state": state, "ok": bool(latest and latest.success and fresh), "last_success": display_time(success.completed_at) if success else "Ainda sem medição", "error": latest.error_code if latest and not latest.success else None})
    return health


def sync_monitored(implementation, account):
    try:
        folders, imported = implementation(account)
    except Exception as exc:
        db.session.rollback()
        db.session.add(DaySyncAttempt(user_id=account.user_id, account_id=account.id, success=False, error_code=type(exc).__name__[:80]))
        db.session.commit()
        raise
    db.session.add(DaySyncAttempt(user_id=account.user_id, account_id=account.id, success=True, folders=folders, imported=imported))
    db.session.commit()
    return folders, imported


# Purposes with their own daily USD caps; they stay out of the live token limit.
SEPARATE_BUDGET_PURPOSES = {"memory_batch", "attachment_ai", "entity_profile"}


def usage_summary(user_id):
    now = utcnow().astimezone(ZONE)
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    q = DayApiUsage.query.filter_by(user_id=user_id).filter(DayApiUsage.created_at >= month)
    rows = q.all()
    preferences = db.session.get(DayPreferences, user_id)
    spend = sum(row.estimated_usd or 0 for row in rows)
    warning = preferences.monthly_warning_usd if preferences else 0
    return {"requests": len(rows), "input": sum(r.input_tokens for r in rows), "output": sum(r.output_tokens for r in rows),
            # Batch reading has its own daily USD cap (CORTEX_BATCH_DAILY_USD); keep it out of the live token limit.
            "day_tokens": sum(r.input_tokens + r.output_tokens for r in rows if aware(r.created_at) >= day and r.purpose not in SEPARATE_BUDGET_PURPOSES),
            "estimated_usd": spend, "unknown_costs": sum(r.status == "success" and r.estimated_usd is None for r in rows),
            "failures": sum(r.status == "failed" for r in rows), "warning_usd": warning,
            "warn": bool(warning and spend >= warning * .8),
            "daily_limit": preferences.background_daily_tokens if preferences else 0,
            "since": display_time(min((r.created_at for r in rows), default=None))}


# Public OpenAI tariffs in USD per 1M tokens: (input, cached input, output).
# Source: https://developers.openai.com/api/docs/pricing (checked 2026-12-17).
# Flex and Batch cost half the standard rate on the models that offer them.
MODEL_PRICES = {
    "gpt-5.6-sol": (5.00, 0.50, 30.00),
    "gpt-5.6-terra": (2.00, 0.20, 12.00),
    "gpt-5.6-luna": (0.20, 0.02, 1.20),
    "gpt-6.2-sol": (2.00, 0.10, 10.00),
    "gpt-6.1-terra": (1.00, 0.05, 5.00),
    "gpt-6-luna": (0.10, 0.01, 0.50),
}
MODEL_ALIASES = {"gpt-5.6": "gpt-5.6-sol"}
FLEX_MODELS = {"gpt-5.6-sol", "gpt-5.6-luna", "gpt-6.1-terra", "gpt-6-luna"}
DISCOUNTED_TIERS = {"flex", "batch"}
# Tariffs change: after this day costs count as unknown and background
# learning pauses until the table above is checked again.
PRICES_VERIFIED_UNTIL = "2027-06-30"


def price_key(model):
    """Map a returned model name (possibly with a date suffix) to the tariff table."""
    name = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", str(model or "").strip().lower())
    name = MODEL_ALIASES.get(name, name)
    return name if name in MODEL_PRICES else None


def estimate_cost(model, usage, service_tier=None):
    key = price_key(model)
    if key is None or local_day().isoformat() > PRICES_VERIFIED_UNTIL:
        return None
    tier = (service_tier or "default").lower()
    if tier in DISCOUNTED_TIERS:
        if key not in FLEX_MODELS:
            return None
        tier_factor = .5
    elif tier in {"default", "standard", "auto"}:
        tier_factor = 1
    else:
        return None
    rate_in, rate_cached, rate_out = MODEL_PRICES[key]
    incoming = max(0, int(usage.get("input_tokens", 0)))
    outgoing = max(0, int(usage.get("output_tokens", 0)))
    details = usage.get("input_tokens_details") or {}
    cached = min(incoming, max(0, int(details.get("cached_tokens", 0))))
    written = details.get("cache_write_tokens", 0)
    if not isinstance(written, (int, float)):
        return None
    written = min(incoming - cached, max(0, int(written)))
    # Long prompts (over 272K input tokens) are billed at higher rates; stay conservative.
    factor_in, factor_out = (2, 1.5) if incoming > 272000 else (1, 1)
    cost = ((incoming - cached) * rate_in * factor_in + cached * rate_cached * factor_in
            + outgoing * rate_out * factor_out) / 1000000
    return cost * tier_factor


def tracked_response(payload, user_id, purpose):
    if user_id is None:
        raise RuntimeError("api_owner_missing")
    from cortex.model_safety import safe_payload
    payload = safe_payload(payload)
    if purpose in {"followups", "memory"}:
        from cortex.learning_controls import managed_learning_call
        with managed_learning_call(payload,user_id,purpose) as bounded:
            return _tracked_response(bounded,user_id,purpose)
    return _tracked_response(payload,user_id,purpose)


def _tracked_response(payload, user_id, purpose):
    if user_id is None:
        raise RuntimeError("api_owner_missing")
    usage_before = usage_summary(user_id)
    if purpose in {"followups", "memory"} and usage_before["daily_limit"] and usage_before["day_tokens"] >= usage_before["daily_limit"]:
        raise RuntimeError("background_budget_reached")
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("api_key_missing")
    # The public entry point has applied the source trust boundary before budget reservation.
    safe_payload = dict(payload)
    safe_payload["store"] = False
    safe_payload.setdefault("max_output_tokens", 8000)
    model = str(safe_payload.get("model", ""))[:100]
    request = Request("https://api.openai.com/v1/responses", data=json.dumps(safe_payload).encode("utf-8"), headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, method="POST")
    try:
        # Flex requests queue on the provider side and can take several minutes.
        with urlopen(request, timeout=600 if safe_payload.get("service_tier") == "flex" else 120) as response:
            result = json.load(response)
    except (HTTPError, URLError, TimeoutError) as exc:
        code = f"http_{exc.code}" if isinstance(exc, HTTPError) else "connection_or_timeout"
        if isinstance(exc, HTTPError):
            try:
                detail = json.loads(exc.read()).get("error", {})
                candidate = detail.get("code") or detail.get("type")
                if candidate in {"insufficient_quota", "rate_limit_exceeded", "credit_balance_exhausted", "organization_spend_limit_exceeded", "project_spend_limit_exceeded", "organization_usage_limit_exceeded", "slow_down", "invalid_api_key", "model_not_found"}:
                    code = candidate
            except Exception:
                pass
        db.session.add(DayApiUsage(user_id=user_id, purpose=purpose, model=model, status="failed", error_code=code))
        db.session.commit()
        raise RuntimeError(code) from exc
    usage = result.get("usage") or {}
    details = usage.get("input_tokens_details") or {}
    actual_model = str(result.get("model") or model)
    cost = estimate_cost(actual_model, usage, result.get("service_tier") or safe_payload.get("service_tier"))
    db.session.add(DayApiUsage(user_id=user_id, purpose=purpose, model=actual_model[:100], status="success", input_tokens=int(usage.get("input_tokens", 0)), cached_tokens=int(details.get("cached_tokens", 0)), output_tokens=int(usage.get("output_tokens", 0)), estimated_usd=cost))
    db.session.commit()
    if result.get("status") not in {None, "completed"}:
        raise RuntimeError("api_incomplete_response")
    from cortex.model_safety import text_response_only
    try:
        return text_response_only(result)
    except RuntimeError:
        db.session.add(AuditEvent(user_id=user_id,event_type='ai_model_action_blocked'))
        db.session.commit()
        raise


def preparation_context(user_id, current_snapshot=None):
    if user_id is None:
        return "Preparação indisponível: utilizador não identificado."
    reviews = {r.follow_up_id: review_data(r) for r in DayItemReview.query.filter_by(user_id=user_id).order_by(DayItemReview.reviewed_at.desc()).limit(60).all()}
    human_updates = [{"titulo": row.title, "declaracao_e_interpretacao": row.body[:2500], "registado_em": display_time(row.created_at)}
                     for row in Memory.query.filter_by(user_id=user_id).filter(Memory.tags.like('matter-input:%')).order_by(Memory.id.desc()).limit(30).all()]
    scheduled_reviews = [{"assunto_id": item.id, "titulo": item.title, "rever_em": str(review.deferred_until), "nota": review.note, "modo": review.mode}
                         for item, review in db.session.query(FollowUp, DayItemReview)
                         .join(DayItemReview, and_(DayItemReview.follow_up_id == FollowUp.id, DayItemReview.user_id == user_id))
                         .filter(FollowUp.user_id == user_id, FollowUp.status != 'completed', DayItemReview.state == 'deferred',
                                 DayItemReview.deferred_until <= local_day()).order_by(DayItemReview.deferred_until.asc()).limit(50).all()]
    from cortex.focus_engine import suggestion_context
    from cortex.attention import attention_context
    return json.dumps({"referencia": utcnow().astimezone(ZONE).isoformat(),
                       "planos_de_acompanhamento": attention_context(user_id), "atualizacoes_humanas_do_portal": human_updates, "revisoes_agendadas_chegadas": scheduled_reviews,
                       "focos_propostos": suggestion_context(user_id), "confirmacoes_humanas": reviews, "mudancas": changes_since_last(user_id, current_snapshot),
                       "correio": account_health(user_id), "agenda": "Apenas compromissos registados no Cortex; não comprova sincronização de calendários externos.",
                       "custos": usage_summary(user_id)}, ensure_ascii=False)


FAILURE_EXPLANATIONS = {
    "credit_balance_exhausted": ("a conta OpenAI ficou sem saldo.",
                                 "carregar saldo em platform.openai.com > Settings > Billing e depois carregar em Atualizar preparação no Cortex."),
    "insufficient_quota": ("a conta OpenAI ficou sem saldo ou sem quota.",
                           "carregar saldo em platform.openai.com > Settings > Billing e depois carregar em Atualizar preparação no Cortex."),
    "organization_spend_limit_exceeded": ("foi atingido o limite de gasto mensal definido na OpenAI.",
                                          "aumentar o limite em platform.openai.com > Settings > Limits."),
    "project_spend_limit_exceeded": ("foi atingido o limite de gasto do projeto na OpenAI.",
                                     "aumentar o limite do projeto em platform.openai.com > Settings > Limits."),
    "organization_usage_limit_exceeded": ("foi atingido o limite de utilização da conta OpenAI.",
                                          "rever os limites em platform.openai.com > Settings > Limits."),
    "rate_limit_exceeded": ("a OpenAI recusou temporariamente por excesso de pedidos.",
                            "nada, por agora: o Cortex volta a tentar até às 07:15. Se não chegar, use Atualizar preparação."),
    "http_429": ("a OpenAI recusou temporariamente por excesso de pedidos.",
                 "nada, por agora: o Cortex volta a tentar até às 07:15. Se não chegar, use Atualizar preparação."),
    "connection_or_timeout": ("a OpenAI não respondeu a tempo.",
                              "nada, por agora: o Cortex volta a tentar até às 07:15. Se não chegar, use Atualizar preparação."),
    "api_key_missing": ("a chave da API OpenAI não está configurada no servidor.",
                        "definir OPENAI_API_KEY no ficheiro .env do Cortex."),
    "invalid_api_key": ("a chave da API OpenAI foi recusada.",
                        "criar uma chave nova em platform.openai.com > API keys e atualizar OPENAI_API_KEY no .env."),
    "model_not_found": ("o modelo configurado não existe ou não está disponível nesta conta.",
                        "rever OPENAI_MODEL no ficheiro .env do Cortex."),
}


def failure_explanation(error_code):
    """Plain-language cause and next step for a failed preparation."""
    if error_code in FAILURE_EXPLANATIONS:
        return FAILURE_EXPLANATIONS[error_code]
    if error_code and error_code.startswith("http_5"):
        return ("o serviço da OpenAI teve uma falha temporária.",
                "nada, por agora: o Cortex volta a tentar até às 07:15. Se não chegar, use Atualizar preparação.")
    return ("erro interno do Cortex.",
            "abrir Cortex > Preparar o dia e, se repetir, verificar data/briefing.log no servidor.")


def failure_alert(run):
    """At most one content-free failure notice per owner and local day."""
    from types import SimpleNamespace
    from cortex.models import User
    from cortex.notifications import send_briefing_email
    midnight = datetime.combine(local_day(), datetime.min.time(), ZONE).astimezone(timezone.utc)
    existing = DayBriefingRun.query.filter_by(user_id=run.user_id).filter(DayBriefingRun.alert_sent_at >= midnight).first()
    if existing:
        return
    user = db.session.get(User, run.user_id)
    if not user:
        return
    try:
        cause, action = failure_explanation(run.error_code)
        body = ("Não foi possível gerar a preparação do dia.\n\n"
                f"Causa: {cause}\n"
                f"O que fazer: {action}\n\n"
                f"Código técnico: {run.error_code or 'desconhecido'}\n\n"
                "A informação anterior pode estar desatualizada. Abra Cortex > Preparar o dia para consultar "
                "o estado do serviço e os assuntos registados. Nenhuma tarefa foi marcada como concluída.")
        send_briefing_email(user, SimpleNamespace(title="Cortex — preparação do dia indisponível", body=body))
        run.alert_sent_at = utcnow()
        db.session.commit()
    except Exception:
        db.session.rollback()


def mark_delivery(user_id, memory_id, success):
    if not memory_id:
        return
    run = DayBriefingRun.query.filter_by(user_id=user_id, memory_id=memory_id).order_by(DayBriefingRun.id.desc()).first()
    if run:
        run.status = "sent" if success else "delivery_failed"
        run.error_code = None if success else "smtp_delivery_failed"
        run.completed_at = utcnow()
        db.session.commit()
