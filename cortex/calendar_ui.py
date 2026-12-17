"""Calendar views over appointments and the existing owner-scoped reminder records."""
import calendar
import re
import unicodedata
from datetime import date, datetime, time, timedelta, timezone

MONTHS = ('Janeiro', 'Fevereiro', 'Março', 'Abril', 'Maio', 'Junho', 'Julho',
          'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro')


def add_months(day, count):
    year, month = divmod(day.year * 12 + day.month - 1 + count, 12)
    return day.replace(year=year, month=month + 1,
                       day=min(day.day, calendar.monthrange(year, month + 1)[1]))


def explicit_reminder_date(text, today):
    """Only resolve one unambiguous future reminder instruction; otherwise defer to interpretation."""
    text = ''.join(c for c in unicodedata.normalize('NFD', text.casefold())
                   if unicodedata.category(c) != 'Mn')
    intent = re.search(r'\b(?:recorda|relembra|lembra)(?:r)?[ -]me\b|\b(?:voltar a|volta a) (?:rever|analisar|lembrar)\b', text)
    if not intent or re.search(r'\bnao\b', text[:intent.start()]):
        return None
    # A stated time must go through the richer interpreter, never silently discard it.
    if re.search(r'\b\d{1,2}(?::\d{2}|h\d{0,2})\b|\bas \d|\bhoje\b', text):
        return None
    numbers = {'um': 1, 'uma': 1, 'dois': 2, 'duas': 2, 'tres': 3,
               'quatro': 4, 'cinco': 5, 'seis': 6, 'sete': 7,
               'oito': 8, 'nove': 9, 'dez': 10}
    matches = re.findall(r'\bdaqui a\s+(\d+|um|uma|dois|duas|tres|quatro|cinco|seis|sete|oito|nove|dez)\s+(dias?|semanas?|mes(?:es)?|anos?)\b', text)
    if len(matches) != 1:
        return None
    raw, unit = matches[0]
    amount = int(raw) if raw.isdigit() else numbers[raw]
    if not 1 <= amount <= 3660:
        return None
    try:
        result = (add_months(today, amount * (12 if unit.startswith('ano') else 1))
                  if unit.startswith(('mes', 'ano')) else
                  today + timedelta(days=amount * (7 if unit.startswith('semana') else 1)))
    except (ValueError, OverflowError):
        return None
    return result if today < result <= today + timedelta(days=3660) else None



def matter_reminders(user_id, first, last):
    """One live calendar entry per matter: no duplicated event or invented time."""
    from sqlalchemy import and_,or_
    from cortex.extensions import db
    from cortex.models import FollowUp,MailMessage,MailboxAccount
    from cortex.day_models import DayItemReview
    from cortex.attention import AttentionPlan
    from cortex.day_services import aware
    from cortex.cases import member_exists,origin_color
    rows=(db.session.query(FollowUp,DayItemReview,AttentionPlan,MailboxAccount)
        .outerjoin(DayItemReview,and_(DayItemReview.follow_up_id==FollowUp.id,DayItemReview.user_id==user_id))
        .outerjoin(AttentionPlan,and_(AttentionPlan.follow_up_id==FollowUp.id,AttentionPlan.user_id==user_id))
        .outerjoin(MailMessage,and_(MailMessage.id==FollowUp.source_message_id,
            MailMessage.mailbox_account_id.in_(db.select(MailboxAccount.id).where(MailboxAccount.user_id==user_id))))
        .outerjoin(MailboxAccount,and_(MailboxAccount.id==MailMessage.mailbox_account_id,MailboxAccount.user_id==user_id))
        .filter(FollowUp.user_id==user_id,~member_exists(user_id),FollowUp.status!='completed',
                or_(DayItemReview.id.is_(None),DayItemReview.state!='completed'),
                or_(and_(AttentionPlan.kind.in_(['action','watch']),AttentionPlan.review_on>=first,AttentionPlan.review_on<last),
                    and_(DayItemReview.state=='deferred',DayItemReview.deferred_until>=first,DayItemReview.deferred_until<last))).all())
    result=[]
    for item,review,plan,account in rows:
        if plan and plan.kind in ('information','past'):continue
        day=plan.review_on if plan else None
        if review and review.state=='deferred' and review.deferred_until and (not plan or aware(review.reviewed_at)>aware(plan.updated_at)):
            day=review.deferred_until
        if not day or not first<=day<last:continue
        human=bool(plan.human) if plan else True
        responsible=plan.responsible if plan else review.responsible
        condition=plan.condition if plan else ''
        reason=plan.reason if plan else review.note
        notes='\n'.join(part for part in [
            ('Acompanhar: '+responsible) if responsible else '',
            ('Condição de alerta: '+condition) if condition else '',reason or '',
            ('Prazo original preservado: '+aware(item.due_at).strftime('%d/%m/%Y')) if item.due_at else ''] if part)
        result.append(dict(kind='reminder',title=item.title,at='',day=day,notes=notes,id=item.id,
            origin=account.label if account else 'Origem por identificar',color=origin_color(user_id,account.id) if account else '#64748b',
            label='Definido por ti' if human else 'Proposto pelo Cortex',link=None))
    return sorted(result,key=lambda e:(e['day'],e['origin'].casefold(),e['title'].casefold(),e['id']))


def agenda_page():
    from flask import abort, flash, redirect, render_template, request, url_for
    from flask_login import current_user
    from sqlalchemy import and_
    from cortex.extensions import db
    from cortex.models import AuditEvent, CalendarEvent, FollowUp
    from cortex.day_models import DayItemReview
    from cortex.day_services import ZONE, aware, local_day

    today = local_day()
    try:
        selected = date.fromisoformat(request.args.get('day', today.isoformat()))
        if not 1901 <= selected.year <= 2099:
            raise ValueError()
    except (ValueError, TypeError):
        selected = today
    view = request.args.get('view', 'month')
    if view not in ('month', 'day'):
        view = 'month'
    form = request.form
    if request.method == 'POST':
        if form.get('action') == 'complete':
            event = CalendarEvent.query.filter_by(id=form.get('event_id', type=int), user_id=current_user.id).first()
            if event is None:
                abort(404)
            event.is_completed = True
            db.session.add(AuditEvent(user_id=current_user.id, event_type='calendar_event_completed'))
            db.session.commit()
            flash('Compromisso concluído.', 'success')
            return redirect(url_for('main.agenda', day=selected.isoformat(), view=view))
        try:
            title = form.get('title', '').strip()
            starts = datetime.fromisoformat(form.get('starts_at', ''))
            if not title or len(title) > 220 or not 1901 <= starts.year <= 2099:
                raise ValueError('Indica um compromisso e uma data válidos.')
            if starts.tzinfo is None:
                starts = starts.replace(tzinfo=ZONE)
            recurrence = form.get('recurrence', 'none')
            if recurrence not in ('none', 'daily', 'weekly', 'monthly'):
                raise ValueError('Repetição inválida.')
            dates = [starts]
            if recurrence != 'none':
                until = date.fromisoformat(form.get('repeat_until', ''))
                if not starts.date() <= until <= starts.date() + timedelta(days=3660):
                    raise ValueError('Indica uma data final de repetição válida, até dez anos.')
                count = 1
                while True:
                    next_day = (add_months(starts.date(), count) if recurrence == 'monthly' else
                                starts.date() + timedelta(days=count * (7 if recurrence == 'weekly' else 1)))
                    if next_day > until:
                        break
                    if len(dates) >= 366:
                        raise ValueError('Cria no máximo 366 ocorrências de cada vez.')
                    dates.append(datetime.combine(next_day, starts.timetz()))
                    count += 1
            for start in dates:
                db.session.add(CalendarEvent(user_id=current_user.id, title=title,
                    starts_at=start.astimezone(timezone.utc), notes=form.get('notes', '').strip()[:2000]))
            db.session.add(AuditEvent(user_id=current_user.id, event_type='calendar_event_created'))
            db.session.commit()
            flash('Compromisso guardado.' if len(dates) == 1 else f'{len(dates)} compromissos guardados.', 'success')
            return redirect(url_for('main.agenda', day=starts.date().isoformat(), view=view))
        except (ValueError, OverflowError) as exc:
            db.session.rollback()
            flash(str(exc) or 'Indica um compromisso e uma data/hora válidos.', 'error')

    weeks = calendar.Calendar(firstweekday=0).monthdatescalendar(selected.year, selected.month)
    first, last = weeks[0][0], weeks[-1][-1] + timedelta(days=1)
    lower = datetime.combine(first, time(), ZONE).astimezone(timezone.utc)
    upper = datetime.combine(last, time(), ZONE).astimezone(timezone.utc)
    entries = {day: [] for week in weeks for day in week}
    events = CalendarEvent.query.filter_by(user_id=current_user.id, is_completed=False).filter(
        CalendarEvent.starts_at >= lower, CalendarEvent.starts_at < upper).order_by(CalendarEvent.starts_at, CalendarEvent.id).all()
    for event in events:
        at = aware(event.starts_at).astimezone(ZONE)
        entries[at.date()].append(dict(kind='event', title=event.title, at=at.strftime('%H:%M'),
            notes=event.notes, id=event.id, link=None))
    for reminder in matter_reminders(current_user.id,first,last):
        reminder['link']=url_for('workspace.matter',item_id=reminder['id'])
        entries[reminder['day']].append(reminder)
    from cortex.business_watches import reminders as business_reminders
    for reminder in business_reminders(current_user.id,first,last):entries[reminder['day']].append(reminder)
    for items in entries.values():
        items.sort(key=lambda e: (e['at'] != '', e['at'], e['title'].casefold()))
    previous = (selected - timedelta(days=1)) if view == 'day' else add_months(selected.replace(day=1), -1)
    following = (selected + timedelta(days=1)) if view == 'day' else add_months(selected.replace(day=1), 1)
    from cortex.cases import origin_color
    from cortex.models import MailboxAccount
    legend=[dict(label=a.label,color=origin_color(current_user.id,a.id)) for a in MailboxAccount.query.filter_by(user_id=current_user.id,is_active=True).order_by(MailboxAccount.id).all()]
    return render_template('calendar_agenda.html',origin_legend=legend, active_nav='agenda', today=today, selected=selected,
        view=view, weeks=weeks, entries=entries, selected_entries=entries.get(selected, []),
        month_title=f'{MONTHS[selected.month-1]} {selected.year}', previous=previous, following=following,
        form=form, total=sum(len(items) for d, items in entries.items() if d.month == selected.month))
