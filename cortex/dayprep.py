"""Authenticated preparation page; every read and write belongs to its owner."""
from datetime import date, timedelta
import math
import json
import re
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.exc import IntegrityError
from cortex.extensions import db, limiter
from cortex.models import FollowUp, Memory, MailboxAccount, MailMessage, CalendarEvent, AuditEvent
from cortex.day_models import DayItemReview, DayItemHistory, DayBriefingRun, DayPreferences
from cortex.day_services import account_health, aware, changes_since_last, display_time, is_cortex_report, local_day, review_context, update_review, usage_summary, utcnow, ZONE

day_bp = Blueprint("dayprep", __name__)


@day_bp.get("/prepare-day")
@login_required
def prepare():
    today = local_day()
    reviews = {r.follow_up_id: r for r in DayItemReview.query.filter_by(user_id=current_user.id).all()}
    items = FollowUp.query.filter_by(user_id=current_user.id).order_by(FollowUp.updated_at.desc()).limit(200).all()
    cards = []
    for item in items:
        review = reviews.get(item.id)
        hidden = item.status == "completed" or bool(review and review.state == "deferred" and review.deferred_until and review.deferred_until > today)
        if request.args.get("view") != "all" and hidden:
            continue
        source = (MailMessage.query.join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id)
                  .filter(MailboxAccount.user_id == current_user.id, MailMessage.id == item.source_message_id).first()) if item.source_message_id else None
        if source is not None and is_cortex_report(source) and review is None:
            continue
        cards.append({"item": item, "review": review, "source": source,
                      "state": "Concluído" if item.status == "completed" else (f"Adiado até {review.deferred_until.strftime('%d/%m')}" if hidden and review else ("Confirmado por ti" if review else "Estado por confirmar")),
                      "mode": review.mode if review else ("waiting" if item.category in {"waiting", "stale"} else "mine"),
                      "focused": bool(review and review.focus_date == today and not hidden),
                      "version": review.version if review else 0})
    focuses = [c for c in cards if c["focused"]]
    start = utcnow().astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    events = CalendarEvent.query.filter_by(user_id=current_user.id, is_completed=False).filter(CalendarEvent.starts_at >= start, CalendarEvent.starts_at < start + timedelta(days=2)).order_by(CalendarEvent.starts_at.asc()).all()
    history = [{"follow_up_id": r.follow_up_id, "created_at": r.created_at, "before": json.loads(r.before_json), "after": json.loads(r.after_json)} for r in DayItemHistory.query.filter_by(user_id=current_user.id).order_by(DayItemHistory.id.desc()).limit(20).all()]
    latest = DayBriefingRun.query.filter_by(user_id=current_user.id, kind="daily").order_by(DayBriefingRun.id.desc()).first()
    report_run = DayBriefingRun.query.filter_by(user_id=current_user.id, kind="daily").filter(DayBriefingRun.memory_id.isnot(None)).order_by(DayBriefingRun.id.desc()).first()
    report = Memory.query.filter_by(id=report_run.memory_id, user_id=current_user.id).first() if report_run else None
    report_source_ids = {int(value) for value in re.findall(r"email\s+#(\d+)", report.body or "")} if report else set()
    report_sources = {str(source.id): source for source in
        MailMessage.query.join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id)
        .filter(MailboxAccount.user_id == current_user.id, MailMessage.id.in_(report_source_ids)).all()} if report_source_ids else {}
    from cortex.focus_engine import panel_data
    focus_panel = panel_data(current_user.id)
    return render_template("prepare_day.html", focus_panel=focus_panel, focus_origin="prepare", cards=cards, focuses=focuses, events=events, today=today,
                           health=account_health(current_user.id), changes=changes_since_last(current_user.id),
                           usage=usage_summary(current_user.id), latest=latest, report=report, report_run=report_run,
                           history=history, report_sources=report_sources, show_all=request.args.get("view") == "all", display_time=display_time)


@day_bp.post("/prepare-day/items/<int:item_id>")
@login_required
def review_item(item_id):
    try:
        version = int(request.form.get("version", "-1"))
        until = date.fromisoformat(request.form["until"]) if request.form.get("until") else None
        update_review(current_user.id, item_id, request.form.get("action", ""), version,
                      until=until, responsible=request.form.get("responsible", ""), note=request.form.get("note"))
    except LookupError:
        abort(404)
    except (ValueError, StaleDataError, IntegrityError) as exc:
        db.session.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "O assunto mudou noutra janela. Atualize a página e tente novamente.", "error")
    else:
        flash("Estado guardado. A alteração será considerada na próxima preparação do dia.", "success")
    return redirect(url_for("dayprep.prepare", view="all" if request.form.get("show_all") else None))


@day_bp.post("/prepare-day/preferences")
@login_required
def preferences():
    try:
        warning = float(request.form.get("monthly_warning_usd", "0").replace(",", "."))
        tokens = int(request.form.get("background_daily_tokens", "0"))
        if not math.isfinite(warning) or not 0 <= warning <= 1000000 or not 0 <= tokens <= 1000000000:
            raise ValueError
    except ValueError:
        flash("Indique valores válidos, iguais ou superiores a zero.", "error")
    else:
        row = db.session.get(DayPreferences, current_user.id)
        if row is None:
            row = DayPreferences(user_id=current_user.id)
            db.session.add(row)
        row.monthly_warning_usd, row.background_daily_tokens = warning, tokens
        db.session.add(AuditEvent(user_id=current_user.id, event_type="day_preferences_updated"))
        db.session.commit()
        flash("Avisos e limite de aprendizagem guardados.", "success")
    return redirect(url_for("dayprep.prepare"))


@day_bp.post("/prepare-day/preview")
@login_required
@limiter.limit("3 per hour")
def preview():
    from cortex.briefings import create_briefing
    if not MailboxAccount.query.filter_by(user_id=current_user.id, is_active=True).first():
        flash("Ligue uma conta de correio para preparar o dia.", "error")
        return redirect(url_for("dayprep.prepare"))
    try:
        create_briefing(current_user.id, "daily", notify_failure=False)
    except Exception:
        db.session.rollback()
        flash("Não foi possível preparar o dia. Consulte o estado do serviço nesta página.", "error")
    else:
        flash("Preparação guardada para leitura. Não foi enviado email.", "success")
    return redirect(url_for("dayprep.prepare"))


@day_bp.post('/learning/preferences')
@login_required
def learning_preferences():
    try:
        value=float(request.form.get('learning_daily_usd','').replace(',','.'))
        if not math.isfinite(value) or value<0 or value>10000:raise ValueError
    except ValueError:
        flash('Indique um limite diário válido, igual ou superior a zero.','error')
    else:
        row=db.session.get(DayPreferences,current_user.id)
        if row is None:row=DayPreferences(user_id=current_user.id);db.session.add(row)
        row.background_daily_usd=value
        db.session.add(AuditEvent(user_id=current_user.id,event_type='learning_budget_updated'))
        db.session.commit()
        flash('Teto diário de aprendizagem guardado. Não altera pagamentos na OpenAI.','success')
    return redirect(url_for('workspace.settings'))


@day_bp.post('/learning/resume')
@login_required
def learning_resume():
    row=db.session.get(DayPreferences,current_user.id)
    if row is None:row=DayPreferences(user_id=current_user.id);db.session.add(row)
    row.learning_resume_at=utcnow()
    db.session.add(AuditEvent(user_id=current_user.id,event_type='learning_resume_requested'))
    db.session.commit()
    flash('Pausa por saldo reposta para nova tentativa. O teto diário continua a ser respeitado.','success')
    return redirect(url_for('workspace.settings'))
