"""Owner-scoped attention plans: execution deadlines are not intervention dates."""
from datetime import date, timedelta
import json
from email.utils import getaddresses
from sqlalchemy import and_, or_, select, event
from sqlalchemy.engine import Engine
import sqlite3

@event.listens_for(Engine,'connect')
def attention_sqlite_timeout(connection,record):
    if isinstance(connection,sqlite3.Connection):
        connection.execute('PRAGMA busy_timeout=30000')
from cortex.extensions import db
from cortex.models import FollowUp, MailMessage, MailboxAccount, Memory, AuditEvent
from cortex.day_models import DayItemHistory, DayItemReview
from cortex.day_services import local_day, utcnow, aware, ZONE

KINDS = {'action':'Ação tua', 'watch':'Em acompanhamento', 'information':'Para conhecimento', 'past':'No histórico'}


class AttentionPlan(db.Model):
    __tablename__ = 'attention_plans'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    follow_up_id = db.Column(db.Integer, db.ForeignKey('follow_ups.id'), nullable=False, unique=True)
    kind = db.Column(db.String(24), nullable=False)
    review_on = db.Column(db.Date, nullable=True, index=True)
    responsible = db.Column(db.String(120), nullable=False, default='')
    condition = db.Column(db.String(500), nullable=False, default='')
    reason = db.Column(db.String(1000), nullable=False, default='')
    human = db.Column(db.Boolean, nullable=False, default=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


def plan_data(plan):
    if not plan: return None
    return dict(kind=plan.kind, label=KINDS.get(plan.kind, plan.kind),
                review_on=plan.review_on.isoformat() if plan.review_on else None,
                responsible=plan.responsible, condition=plan.condition, reason=plan.reason,
                human=plan.human, updated_at=plan.updated_at.isoformat())


def plan_for(user_id, item_id):
    return AttentionPlan.query.filter_by(user_id=user_id, follow_up_id=item_id).first()


def plan_exists(*conditions):
    return select(AttentionPlan.id).where(AttentionPlan.user_id==FollowUp.user_id,
        AttentionPlan.follow_up_id==FollowUp.id, *conditions).exists()


def suppressed(today=None):
    today = today or local_day()
    return plan_exists(or_(AttentionPlan.kind.in_(['information','past']),
        and_(AttentionPlan.kind=='watch', AttentionPlan.review_on>today)))


def focus_allowed():
    # Review of third-party execution belongs in follow-up, not in executive focuses.
    return and_(~plan_exists(AttentionPlan.kind.in_(['watch','information','past'])),
        ~plan_exists(AttentionPlan.kind=='action',AttentionPlan.review_on>local_day()))


def due_condition(today=None):
    return plan_exists(AttentionPlan.kind.in_(['watch','action']), AttentionPlan.review_on<= (today or local_day()))


def business_days_before(day, count=1):
    while count:
        day -= timedelta(days=1)
        if day.weekday()<5: count -= 1
    return day


def proposed_review(kind,base,due,priority,proposed=None):
    """Prepare personal decisions and documented risk; routine execution remains watched."""
    if kind not in ('action','watch'):return None
    if due and (kind=='action' or priority=='high'):
        early=max(base,business_days_before(due,2 if priority=='high' else 1))
        return min(proposed,early) if proposed else early
    return proposed or (due+timedelta(days=1) if due else base+timedelta(days=3))


def save_plan(user_id, item_id, kind, review_on=None, responsible='', condition='', reason='', human=True, commit=True):
    item = FollowUp.query.filter_by(id=item_id,user_id=user_id).first()
    if item is None: raise LookupError('Assunto não encontrado.')
    if kind not in KINDS: raise ValueError('Tipo de acompanhamento inválido.')
    if isinstance(review_on,str): review_on=date.fromisoformat(review_on) if review_on else None
    if kind=='watch' and review_on is None: raise ValueError('Indica quando voltar a verificar.')
    if review_on and not date(2000,1,1)<=review_on<=local_day()+timedelta(days=3660):
        raise ValueError('Data de verificação inválida.')
    plan=plan_for(user_id,item_id)
    if plan and plan.human and not human: return plan
    before=plan_data(plan)
    if plan is None:
        plan=AttentionPlan(user_id=user_id,follow_up_id=item_id);db.session.add(plan)
    plan.kind=kind;plan.review_on=review_on if kind in ('watch','action') else None
    plan.responsible=str(responsible or '')[:120];plan.condition=str(condition or '')[:500]
    plan.reason=str(reason or '')[:1000];plan.human=human;plan.updated_at=utcnow()
    review=DayItemReview.query.filter_by(user_id=user_id,follow_up_id=item_id).first()
    if review and kind!='action': review.focus_date=None
    db.session.flush()
    after=plan_data(plan)
    db.session.add(DayItemHistory(user_id=user_id,follow_up_id=item_id,
        before_json=json.dumps({'attention':before},ensure_ascii=False),
        after_json=json.dumps({'attention':after,'note':plan.reason},ensure_ascii=False)))
    db.session.add(AuditEvent(user_id=user_id,event_type='attention_plan_human' if human else 'attention_plan_inferred'))
    if human:
        db.session.add(Memory(user_id=user_id,title=('Acompanhamento: '+item.title)[:180],
            tags=f'attention-input:{item_id}',body=json.dumps(dict(assunto_id=item_id,
            origem='Correção explícita do utilizador no portal',**after),ensure_ascii=False)))
    if commit: db.session.commit()
    return plan


def personal_commitment(source):
    import re
    text=(source.body_text or '').split('\n>')[0]
    text=re.split(r'(?im)^(?:De:|From:|On .*wrote:|Em .*escreveu:)',text)[0][:3000]
    return bool(re.search(r'\b(?:vou|irei|comprometo-me a|fico de)\s+(?:enviar|preparar|analisar|decidir|aprovar|confirmar|tratar|verificar|entregar|responder)',text,re.I))


def infer_plan(user_id,item,source,kind=None,review_on=None,responsible='',condition=''):
    """Scheduling is proposed, never a claim of non-completion or human approval."""
    if plan_for(user_id,item.id): return
    account=MailboxAccount.query.filter_by(user_id=user_id,id=source.mailbox_account_id).first() if source else None
    if source and not account: return
    own={a.casefold() for _,a in getaddresses([account.email_address or '',account.username or ''])} if account else set()
    outgoing=bool(own & {a.casefold() for _,a in getaddresses([source.sender or ''])}) if source else False
    today=local_day()
    base=aware(source.sent_at or source.created_at).astimezone(ZONE).date() if source else today
    due=aware(item.due_at).astimezone(ZONE).date() if item.due_at else None
    if kind not in KINDS: kind='watch' if item.category in ('waiting','stale') or outgoing else 'action'
    if outgoing and kind=='action' and not personal_commitment(source):kind='watch'
    try: proposed=date.fromisoformat(str(review_on)) if review_on else None
    except ValueError: proposed=None
    if proposed and not base-timedelta(days=14)<=proposed<=today+timedelta(days=3660): proposed=None
    reason='Plano inferido; data de verificação proposta, não prazo acordado.'
    if due and (kind=='action' or item.priority=='high'):
        reason+=' Controlo antecipado para preparar a decisão ou verificar risco; margem calculada de segunda a sexta, sem calendário de feriados.'
    proposed=proposed_review(kind,base,due,item.priority,proposed)
    if kind=='watch' and not responsible and outgoing: responsible=source.recipients or ''
    save_plan(user_id,item.id,kind,proposed,responsible,condition or 'Verificar se existe resposta, conclusão ou impedimento antes de lembrar.',reason,False,False)


def attention_context(user_id):
    rows=(db.session.query(AttentionPlan,FollowUp).join(FollowUp,and_(FollowUp.id==AttentionPlan.follow_up_id,
        FollowUp.user_id==user_id)).filter(AttentionPlan.user_id==user_id)
        .order_by(AttentionPlan.human.desc(),AttentionPlan.updated_at.desc()).limit(200).all())
    entries=[]
    for p,item in rows:
        entry=dict(assunto_id=item.id,titulo=item.title,source_id=item.source_message_id,
            estado=item.status,**plan_data(p))
        origin=MailMessage.query.join(MailboxAccount).filter(MailboxAccount.user_id==user_id,MailMessage.id==item.source_message_id).first() if item.source_message_id else None
        account=MailboxAccount.query.filter_by(user_id=user_id,id=origin.mailbox_account_id).first() if origin else None
        entry['origem']=account.label if account else 'Origem por identificar'
        entry['verificar_agora']=bool(p.review_on and p.review_on<=local_day() and item.status!='completed' and p.kind in ('action','watch'))
        if entry['verificar_agora'] and item.source_message_id:
            source=MailMessage.query.join(MailboxAccount).filter(MailboxAccount.user_id==user_id,MailMessage.id==item.source_message_id).first()
            from cortex.cases import related_messages
            entry['respostas_para_verificar']=[dict(r,excerpt=r['excerpt'][:600]) for r in related_messages(user_id,item.id,limit=3)]
        entries.append(entry)
    return entries


def message_attention(records,user_id):
    """Attach authoritative plan metadata even when raw mail bypasses pending lists."""
    ids=[m.id for m in records]
    return {str(item.source_message_id):dict(assunto_id=item.id,estado=item.status,**plan_data(p))
        for p,item in db.session.query(AttentionPlan,FollowUp).join(FollowUp,FollowUp.id==AttentionPlan.follow_up_id)
        .filter(AttentionPlan.user_id==user_id,FollowUp.user_id==user_id,FollowUp.source_message_id.in_(ids)).all()}


def origin_scope(user_id):
    from flask import has_request_context,request,g
    if not has_request_context(): return None
    if getattr(g,'attention_all_origins',False):return None
    selected=getattr(g,'attention_scope',None) or request.args.get('account',type=int)
    if selected and MailboxAccount.query.filter_by(user_id=user_id,id=selected,is_active=True).first():return selected
    return None


def scoped_report(body,user_id):
    """Only render the selected source block; archived mixed reports stay labelled."""
    selected=origin_scope(user_id)
    account=MailboxAccount.query.filter_by(user_id=user_id,id=selected).first() if selected else None
    if not account:return body
    lines=body.splitlines();headers=[i for i,line in enumerate(lines) if line.startswith('## Origem: ')]
    if not headers:return 'Esta versão foi gerada antes da separação por origem. Atualiza a preparação para obter blocos separados; a versão anterior mantém-se no histórico.'
    result=[]
    for index,start in enumerate(headers):
        if lines[start].strip()=='## Origem: '+account.label:
            end=headers[index+1] if index+1<len(headers) else len(lines)
            result.extend(lines[start:end])
    return '\n'.join(result) or 'Sem assuntos nesta origem na preparação guardada.'
