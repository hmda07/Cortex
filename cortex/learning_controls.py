"""Owner-scoped incremental analysis and conservative automatic-learning spend guard."""
from contextlib import contextmanager
from datetime import datetime, time, timezone
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import os
from pathlib import Path
import threading
from sqlalchemy import and_, exists, func, select
from cortex.extensions import db
from cortex.models import AuditEvent, FollowUp, MailboxAccount, MailMessage, MailAttachment
from cortex.day_models import DayApiUsage, DayPreferences, FollowUpAnalysis, LearningChargeHold, SemanticInputCache, SemanticMessageProcessing
from cortex.day_services import aware, estimate_cost, local_day, utcnow, ZONE

LEARNING_PURPOSES={'memory','followups'}
FINANCIAL_ERRORS={'credit_balance_exhausted','insufficient_quota','organization_spend_limit_exceeded','project_spend_limit_exceeded','organization_usage_limit_exceeded'}
PAUSE_CODES=FINANCIAL_ERRORS|{'learning_daily_budget_reached','learning_price_unverified','learning_usage_unpriced','learning_credit_paused','background_budget_reached'}
_mutexes={}
_mutex_guard=threading.Lock()


@contextmanager
def _lock(key):
    with _mutex_guard:mutex=_mutexes.setdefault(key,threading.RLock())
    with mutex:
        if os.name=='nt':
            # Local tests use Windows. Production Passenger uses process-safe flock.
            yield
            return
        import fcntl
        directory=Path(__file__).resolve().parents[1]/'data/learning-locks'
        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        descriptor=os.open(directory/(key+'.lock'),os.O_CREAT|os.O_RDWR,0o600)
        with os.fdopen(descriptor,'a') as handle:
            fcntl.flock(handle,fcntl.LOCK_EX)
            yield


def mailbox_analysis_lock(account):
    return _lock(f'account-{int(account.user_id)}-{int(account.id)}')


def source_digest(message):
    values=[message.subject or '',message.sender or '',str(message.sent_at or ''),(message.body_text or '').replace('\x00',' ')[:700]]
    return hashlib.sha256(json.dumps(values,ensure_ascii=False).encode('utf-8')).hexdigest()


def select_followup_records(account,limit):
    done=exists(select(FollowUpAnalysis.id).where(FollowUpAnalysis.user_id==account.user_id,FollowUpAnalysis.account_id==account.id,
                  FollowUpAnalysis.message_id==MailMessage.id,FollowUpAnalysis.is_current.is_(True)))
    has_task=exists(select(FollowUp.id).where(FollowUp.user_id==account.user_id,FollowUp.source_message_id==MailMessage.id))
    from cortex.day_services import eligible_mail_query
    query=eligible_mail_query(MailMessage.query.filter_by(mailbox_account_id=account.id).filter(~done,~has_task).order_by(MailMessage.sent_at.desc(),MailMessage.id.desc()))
    chosen=[];batch={}
    for message in query.limit(max(1,min(limit,10))*5).all():
        digest=source_digest(message)
        cached=FollowUpAnalysis.query.filter_by(user_id=account.user_id,account_id=account.id,source_hash=digest,is_current=True).first()
        if cached:
            db.session.add(FollowUpAnalysis(user_id=account.user_id,account_id=account.id,message_id=message.id,source_hash=digest,is_current=True,outcome='reused'))
        elif digest in batch:
            batch[digest]._followup_aliases.append(message)
        else:
            message._followup_aliases=[];batch[digest]=message;chosen.append(message)
        if len(chosen)>=max(1,min(limit,10)):break
    # Duplicate-copy records require no model call and preserve the original source.
    db.session.commit()
    return chosen


def mark_followup_analysis(account,records):
    for message in records:
        for item in [message]+getattr(message,'_followup_aliases',[]):
            db.session.add(FollowUpAnalysis(user_id=account.user_id,account_id=account.id,message_id=item.id,
                                          source_hash=source_digest(item),is_current=True,outcome='analyzed' if item.id==message.id else 'reused'))


def semantic_digest(message):
    attachments=MailAttachment.query.filter_by(mail_message_id=message.id).order_by(MailAttachment.sha256,MailAttachment.filename).all()
    content=[message.subject or '',message.sender or '',message.recipients or '',str(message.sent_at or ''),
             (message.body_text or '').replace('\x00',' ')[:5000],
             [(a.filename or '',a.sha256 or '',(a.extracted_text or '')[:16000]) for a in attachments if a.extracted_text]]
    return hashlib.sha256(json.dumps(content,ensure_ascii=False).encode('utf-8')).hexdigest()


def select_semantic_records(account,limit):
    from cortex.day_services import eligible_mail_query
    processed=exists(select(SemanticMessageProcessing.mail_message_id).where(SemanticMessageProcessing.user_id==account.user_id,
                     SemanticMessageProcessing.mailbox_account_id==account.id,SemanticMessageProcessing.mail_message_id==MailMessage.id))
    query=eligible_mail_query(MailMessage.query.filter_by(mailbox_account_id=account.id).filter(~processed).order_by(MailMessage.sent_at,MailMessage.id))
    chosen=[];batch={}
    for message in query.limit(max(1,min(limit,10))*5).all():
        digest=semantic_digest(message)
        if SemanticInputCache.query.filter_by(user_id=account.user_id,account_id=account.id,source_hash=digest).first():
            db.session.add(SemanticMessageProcessing(user_id=account.user_id,mailbox_account_id=account.id,mail_message_id=message.id))
        elif digest in batch:batch[digest]._semantic_aliases.append(message)
        else:
            message._semantic_aliases=[];batch[digest]=message;chosen.append(message)
        if len(chosen)>=max(1,min(limit,10)):break
    db.session.commit()
    return chosen


def mark_semantic_cache(account,records):
    for message in records:
        digest=semantic_digest(message)
        if not SemanticInputCache.query.filter_by(user_id=account.user_id,account_id=account.id,source_hash=digest).first():
            db.session.add(SemanticInputCache(user_id=account.user_id,account_id=account.id,source_hash=digest))
        for alias in getattr(message,'_semantic_aliases',[]):
            db.session.add(SemanticMessageProcessing(user_id=account.user_id,mailbox_account_id=account.id,mail_message_id=alias.id))


def invalidate_followup_analysis(message):
    # Keep previous processing history when newly imported content changes.
    rows=FollowUpAnalysis.query.filter_by(account_id=message.mailbox_account_id,message_id=message.id,is_current=True).all()
    owner=MailboxAccount.query.filter_by(id=message.mailbox_account_id).first()
    for row in rows:
        if owner and row.user_id==owner.user_id:row.is_current=False


def _micros(value):
    return int((Decimal(str(value))*1000000).to_integral_value(rounding=ROUND_CEILING))


def learning_status(user_id):
    start=datetime.combine(local_day(),time(),ZONE).astimezone(timezone.utc)
    rows=DayApiUsage.query.filter(DayApiUsage.user_id==user_id,DayApiUsage.purpose.in_(LEARNING_PURPOSES),DayApiUsage.created_at>=start).all()
    preferences=DayPreferences.query.filter_by(user_id=user_id).populate_existing().first()
    cap=preferences.background_daily_usd if preferences else 0
    spent=sum(_micros(r.estimated_usd) for r in rows if r.estimated_usd is not None)
    held=db.session.query(func.coalesce(func.sum(LearningChargeHold.amount_microusd),0)).filter_by(user_id=user_id,day=local_day(),active=True).scalar()
    unknown=any(r.status=='success' and r.estimated_usd is None for r in rows)
    failure=DayApiUsage.query.filter(DayApiUsage.user_id==user_id,DayApiUsage.created_at>=start,DayApiUsage.status=='failed',DayApiUsage.error_code.in_(FINANCIAL_ERRORS)).order_by(DayApiUsage.id.desc()).first()
    success=DayApiUsage.query.filter(DayApiUsage.user_id==user_id,DayApiUsage.status=='success',DayApiUsage.created_at>=start).order_by(DayApiUsage.id.desc()).first()
    resume=preferences.learning_resume_at if preferences else None
    credit_pause=bool(failure and not (success and aware(success.created_at)>aware(failure.created_at)) and not (resume and aware(resume)>aware(failure.created_at)))
    reason=''
    if cap and spent+held>=_micros(cap):reason='learning_daily_budget_reached'
    elif cap and unknown:reason='learning_usage_unpriced'
    elif credit_pause:reason='learning_credit_paused'
    if cap and not reason:
        pause=AuditEvent.query.filter_by(user_id=user_id,event_type='learning_paused_daily_budget_reached').filter(AuditEvent.created_at>=start).order_by(AuditEvent.id.desc()).first()
        if pause and (not preferences.updated_at or aware(pause.created_at)>=aware(preferences.updated_at)):
            reason='learning_daily_budget_reached'
    return dict(limit_usd=cap,spent_usd=spent/1000000,held_usd=held/1000000,requests=len(rows),unknown=unknown,
                paused=bool(reason),reason=reason,day=local_day().isoformat(),remaining_usd=max(0,( _micros(cap)-spent-held)/1000000) if cap else None)


def _pause_audit(user_id,reason):
    start=datetime.combine(local_day(),time(),ZONE).astimezone(timezone.utc)
    event='learning_paused_'+reason.replace('learning_','')[:50]
    preferences=db.session.get(DayPreferences,user_id)
    if preferences and preferences.updated_at:start=max(start,aware(preferences.updated_at))
    if not AuditEvent.query.filter_by(user_id=user_id,event_type=event).filter(AuditEvent.created_at>=start).first():
        db.session.add(AuditEvent(user_id=user_id,event_type=event));db.session.commit()


def request_upper_cost(payload):
    model=str(payload.get('model',''))
    # Deliberately conservative: serialized UTF-8 bytes as the input-token bound,
    # plus protocol margin, and the full allowed output. Cache writes use the
    # verified maximum standard input rate. This is an application guard, not
    # a replacement for the provider's invoice or account controls.
    incoming=len(json.dumps(payload,ensure_ascii=False).encode('utf-8'))+4096
    outgoing=int(payload.get('max_output_tokens',8000))
    cost=estimate_cost(model,{'input_tokens':incoming,'input_tokens_details':{'cache_write_tokens':incoming},'output_tokens':outgoing})
    return None if cost is None else _micros(cost)


@contextmanager
def managed_learning_call(payload,user_id,purpose):
    bounded=dict(payload);bounded['store']=False
    bounded['max_output_tokens']=min(max(1,int(bounded.get('max_output_tokens',8000))),8000)
    with _lock(f'budget-{int(user_id)}'):
        status=learning_status(user_id)
        if status['paused']:
            _pause_audit(user_id,status['reason']);raise RuntimeError(status['reason'])
        hold=None
        if status['limit_usd']:
            if bounded.get('tools') or bounded.get('service_tier') not in (None,'default','standard'):
                raise RuntimeError('learning_price_unverified')
            upper=request_upper_cost(bounded)
            if upper is None:
                _pause_audit(user_id,'learning_price_unverified');raise RuntimeError('learning_price_unverified')
            if upper>_micros(status['remaining_usd']):
                _pause_audit(user_id,'learning_daily_budget_reached');raise RuntimeError('learning_daily_budget_reached')
            hold=LearningChargeHold(user_id=user_id,day=local_day(),purpose=purpose,amount_microusd=upper,active=True)
            db.session.add(hold);db.session.commit()
        try:
            yield bounded
        except Exception as exc:
            db.session.rollback()
            # Explicit rejected requests can release the reservation. A timeout
            # or interruption may already have incurred a charge: keep its hold.
            if hold and (str(exc) in FINANCIAL_ERRORS or str(exc) in {'http_400','http_401','http_403','http_404','http_422','http_429','api_key_missing','rate_limit_exceeded','slow_down','invalid_api_key','model_not_found'}):
                row=db.session.get(LearningChargeHold,hold.id);row.active=False;db.session.commit()
            raise
        else:
            if hold:
                row=db.session.get(LearningChargeHold,hold.id);row.active=False;db.session.commit()
