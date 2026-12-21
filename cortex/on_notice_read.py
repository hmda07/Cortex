"""Owner-authorized ON notice read marks, after committed document validation."""
import hashlib,json,re,time
from datetime import datetime,timedelta,timezone
from email.utils import getaddresses
from types import SimpleNamespace
from sqlalchemy import and_,or_,exists,select,func
from cortex.extensions import db
from cortex.models import MailMessage,MailAttachment,MailboxAccount,AuditEvent
from cortex.receipt_rules import CortexRule,RuleExecution
from cortex.business_watch_parse import opportunity,REF

def now():return datetime.now(timezone.utc).replace(tzinfo=None)

class OnNoticeRead(db.Model):
    __tablename__='on_notice_read'
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),primary_key=True)
    message_id=db.Column(db.Integer,db.ForeignKey('mail_messages.id'),primary_key=True)
    rule_id=db.Column(db.String(32),db.ForeignKey('cortex_rules.id'),nullable=False)
    state=db.Column(db.String(24),nullable=False,default='checking')
    error_code=db.Column(db.String(120),nullable=False,default='')
    evidence_json=db.Column(db.Text,nullable=False,default='{}')
    source_digest=db.Column(db.String(64),nullable=False,default='')
    attempted_at=db.Column(db.DateTime,nullable=False,default=now)
    marked_at=db.Column(db.DateTime)
    before_flags=db.Column(db.String(500),nullable=False,default='')
    after_flags=db.Column(db.String(500),nullable=False,default='')

class KeepUnread(ValueError):
    """Valid notice that the owner's rule says to keep unread (e.g. amount at or above the limit)."""


def notice(subject):
    text=str(subject or '').strip()
    for kind,pattern in [('issued',r'[^:\r\n]{1,120}\s+API\s*-\s*(ON/\d{4}/[A-Z0-9.-]+)'),('classification',r'[^:\r\n]{1,120}\s*-\s*CLASSIFICA[ÇC][ÃA]O DA ON:\s*(ON/\d{4}/[A-Z0-9.-]+)')]:
        m=re.fullmatch(pattern,text,re.I)
        if m:return kind,m[1].upper()
    return None

def digest(message,attachments):
    values=[message.subject,message.sender,message.body_text,message.body_html,[(a.id,a.sha256,a.extraction_status,a.extracted_text) for a in attachments]]
    return hashlib.sha256(json.dumps(values,ensure_ascii=False,sort_keys=True).encode()).hexdigest()

def validated(owner,message,rule,extract=True):
    from cortex.business_watches import BusinessSource,BusinessObservation,BusinessEntity,profiles,profile_token,consume
    config=json.loads(rule.config_json)
    if not rule.enabled or rule.user_id!=owner or rule.kind!='on_notice_read':raise ValueError('rule_not_authorized')
    account=MailboxAccount.query.filter_by(id=message.mailbox_account_id,user_id=owner,is_active=True).first()
    if not account or account.id not in config.get('account_ids',[]) or message.folder!=account.inbox_folder:raise ValueError('account_not_authorized')
    senders=[address.casefold() for _,address in getaddresses([message.sender or ''])]
    if len(senders)!=1 or senders[0] not in config.get('issuer_addresses',[]):raise ValueError('sender_not_authorized')
    kind_ref=notice(message.subject)
    if not kind_ref:raise ValueError('not_automatic_notice')
    kind,reference=kind_ref;active=profiles(owner)
    source=db.session.get(BusinessSource,(owner,message.id))
    if source is None or source.state!='done' or source.policy_token!=profile_token(active):raise ValueError('registration_not_ready')
    attachments=MailAttachment.query.filter_by(mail_message_id=message.id).order_by(MailAttachment.id).all()
    pdfs=[a for a in attachments if (a.filename or '').lower().endswith('.pdf')]
    # A complete structured email is evidence too; validate every PDF when present.
    if len(pdfs)>8 or any(not (a.filename or '').lower().endswith(('.pdf','.png','.jpg','.jpeg','.gif')) for a in attachments):raise ValueError('unexpected_attachment')
    if extract and any(not a.extracted_text and a.extraction_status in ('queued','parser_unavailable') for a in pdfs):
        from cortex.attachment_text import extract_pending_attachments_for_account
        extract_pending_attachments_for_account(account,limit=8,message_ids=[message.id]);db.session.expire_all()
        attachments=MailAttachment.query.filter_by(mail_message_id=message.id).order_by(MailAttachment.id).all()
        pdfs=[a for a in attachments if (a.filename or '').lower().endswith('.pdf')]
    for a in pdfs:
        if a.extraction_status!='extracted' or not a.extracted_text:raise ValueError('pdf_not_read')
        if {r.upper() for r in REF.findall(a.extracted_text)}!={reference}:raise ValueError('pdf_reference_mismatch')
    parsed=opportunity(message.subject,message.body_text or '',message.body_html or '',[dict(name=a.filename,text=a.extracted_text or '') for a in pdfs])
    if not parsed or parsed['reference']!=reference:raise ValueError('notice_reference_mismatch')
    if (kind=='issued' and parsed['state']!='issued') or (kind=='classification' and parsed['state'] not in ('won','lost','classified_unknown')):raise ValueError('notice_type_mismatch')
    if any(not parsed.get(k) for k in ['customer','responsible','products']):raise ValueError('notice_fields_missing')
    if parsed.get('currency') not in ('AKZ','EUR','USD') or parsed.get('amount_basis')!='document_total' or not isinstance(parsed.get('amount_minor'),int) or parsed['amount_minor']<0:raise ValueError('notice_total_missing')
    if any(not p.get('code') or not p.get('name') or not p.get('quantity') or not p.get('unit') for p in parsed['products']):raise ValueError('notice_products_missing')
    # Owner limit: only notices below this AKZ total are marked as read; others stay unread for attention.
    limit=config.get('maximum_akz_minor')
    if limit is not None and (parsed['currency']!='AKZ' or parsed['amount_minor']>=int(limit)):raise KeepUnread('above_threshold')
    # Re-register newly extracted PDF details using the existing owner-scoped importer.
    # All evidence must be committed before any IMAP action.
    _,partial=consume(owner,message,active)
    if partial:raise ValueError('registration_incomplete')
    db.session.flush()
    observations=(db.session.query(BusinessObservation,BusinessEntity).join(BusinessEntity,BusinessEntity.id==BusinessObservation.entity_id)
      .filter(BusinessObservation.user_id==owner,BusinessObservation.source_id==message.id,BusinessEntity.user_id==owner,BusinessEntity.account_id==account.id,BusinessEntity.kind=='opportunities',BusinessEntity.key==reference).all())
    matched=[]
    for obs,entity in observations:
        stored=json.loads(obs.data_json)
        if stored.get('verified_issuer') and all(stored.get(k)==v for k,v in parsed.items()):matched.append((obs.id,entity.id))
    if not matched:raise ValueError('committed_evidence_missing')
    return digest(message,attachments),dict(reference=reference,kind=kind,rule_version=rule.version,observation_ids=[x[0] for x in matched],entity_id=matched[-1][1],pdf_ids=[a.id for a in pdfs])

def run(owner,max_messages=20,max_seconds=20):
    """Invoked only under the business worker's per-owner exclusive lock."""
    from cortex.business_watches import BusinessSource,profiles,profile_token,publish_knowledge
    from cortex.mail_actions import connection,set_seen
    rules=CortexRule.query.filter_by(user_id=owner,kind='on_notice_read',enabled=True).all()
    totals=dict(checked=0,marked=0,already_read=0,review=0,kept=0)
    started=time.monotonic()
    for rule in rules:
        config=json.loads(rule.config_json);rule_id=rule.id
        prior=exists(select(OnNoticeRead.message_id).where(OnNoticeRead.user_id==owner,OnNoticeRead.message_id==MailMessage.id,or_(OnNoticeRead.state.in_(['marked','already_read','kept']),and_(OnNoticeRead.state=='review',OnNoticeRead.attempted_at>now()-timedelta(hours=24),func.json_extract(OnNoticeRead.evidence_json,'$.review_rule_version')==rule.version),and_(OnNoticeRead.state=='checking',OnNoticeRead.attempted_at>now()-timedelta(minutes=30)))))
        ids=[r.id for r in (db.session.query(MailMessage.id).join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id).join(BusinessSource,and_(BusinessSource.message_id==MailMessage.id,BusinessSource.user_id==owner))
          .filter(MailboxAccount.user_id==owner,MailboxAccount.is_active.is_(True),MailboxAccount.id.in_(config.get('account_ids',[])),MailMessage.folder==MailboxAccount.inbox_folder,BusinessSource.state=='done',BusinessSource.policy_token==profile_token(profiles(owner)),~prior,
            or_(MailMessage.subject.ilike('% API - ON/%'),MailMessage.subject.ilike('%CLASSIFICA% DA ON:%')))
          .order_by(MailMessage.id.desc()).limit(max_messages).all())]
        if not ids:continue
        execution=RuleExecution(user_id=owner,rule_id=rule_id);db.session.add(execution);db.session.commit();execution_id=execution.id
        result=dict(checked=0,marked=0,already_read=0,review=0,kept=0);clients={}
        try:
            for mid in ids:
                if time.monotonic()-started>=max_seconds:break
                record=db.session.get(OnNoticeRead,(owner,mid))
                if record is None:record=OnNoticeRead(user_id=owner,message_id=mid,rule_id=rule_id);db.session.add(record)
                record.state='checking';record.attempted_at=now();db.session.commit();result['checked']+=1
                try:
                    message=MailMessage.query.join(MailboxAccount).filter(MailMessage.id==mid,MailboxAccount.user_id==owner).one()
                    proof,evidence=validated(owner,message,rule)
                    record=db.session.get(OnNoticeRead,(owner,mid));record.source_digest=proof;record.evidence_json=json.dumps(evidence,ensure_ascii=False);record.state='validated';record.error_code='';db.session.commit()
                    # Reload committed evidence and rule. Source text can never grant permission.
                    message=db.session.get(MailMessage,mid);record=db.session.get(OnNoticeRead,(owner,mid));rule=db.session.get(CortexRule,rule_id)
                    attachments=MailAttachment.query.filter_by(mail_message_id=mid).order_by(MailAttachment.id).all()
                    if not rule.enabled or rule.user_id!=owner or rule.version!=json.loads(record.evidence_json)['rule_version'] or digest(message,attachments)!=record.source_digest:raise ValueError('source_or_rule_changed')
                    account=MailboxAccount.query.filter_by(user_id=owner,id=message.mailbox_account_id,is_active=True).one()
                    if account.id not in json.loads(rule.config_json).get('account_ids',[]):raise ValueError('rule_scope_changed')
                    info=SimpleNamespace(uid=message.uid,message_id=message.message_id,folder=message.folder,sender=message.sender,subject=message.subject,sent_at=message.sent_at);aid=account.id
                    account_info=SimpleNamespace(id=aid,user_id=owner,host=account.host,port=account.port,username=account.username,password_ciphertext=account.password_ciphertext,password_env=account.password_env)
                    db.session.commit()
                    if aid not in clients:clients[aid]=connection(account_info)
                    before,after=set_seen(clients[aid],info,True)
                    message=MailMessage.query.filter_by(id=mid,mailbox_account_id=aid).one();message.flags=after
                    record=db.session.get(OnNoticeRead,(owner,mid));record.state='already_read' if '\\Seen' in before.split() else 'marked';record.marked_at=now();record.before_flags=before;record.after_flags=after
                    db.session.add(AuditEvent(user_id=owner,event_type='on_notice_marked_read'));db.session.commit();result['already_read' if '\\Seen' in before.split() else 'marked']+=1
                except KeepUnread as exc:
                    db.session.rollback();record=db.session.get(OnNoticeRead,(owner,mid));record.state='kept';record.error_code=str(exc)[:120];db.session.commit();result['kept']=result.get('kept',0)+1
                except Exception as exc:
                    db.session.rollback();record=db.session.get(OnNoticeRead,(owner,mid));record.state='review';record.error_code=str(exc)[:120] if isinstance(exc,ValueError) else type(exc).__name__;details=json.loads(record.evidence_json or '{}');details['review_rule_version']=rule.version;record.evidence_json=json.dumps(details,ensure_ascii=False);db.session.commit();result['review']+=1
            publish_knowledge(owner)
            execution=db.session.get(RuleExecution,execution_id);execution.state='review' if result['review'] else 'done';execution.finished_at=now();execution.result_json=json.dumps(result);db.session.commit()
        except Exception:
            db.session.rollback();execution=db.session.get(RuleExecution,execution_id);execution.state='failed';execution.finished_at=now();execution.result_json=json.dumps(dict(**result,error_code='on_notice_read_failed'));db.session.commit();raise
        finally:
            for client in clients.values():
                try:client.logout()
                except Exception:pass
        for k,v in result.items():totals[k]+=v
    return totals
