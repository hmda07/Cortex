"""Explicit opt-in rule for positive MDNs; this module cannot send email."""
import hashlib,json,re
from datetime import datetime,timezone
from email import message_from_bytes,policy
from types import SimpleNamespace
from cortex.extensions import db
from cortex.models import MailMessage,MailboxAccount,MailboxFolder

MAX_BYTES=262144
def now():return datetime.now(timezone.utc).replace(tzinfo=None)

class ReadReceiptRecord(db.Model):
    __tablename__='read_receipt_records'
    id=db.Column(db.Integer,primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    rule_id=db.Column(db.String(32),db.ForeignKey('cortex_rules.id'),nullable=False,index=True)
    message_id=db.Column(db.Integer,db.ForeignKey('mail_messages.id'),nullable=False,index=True)
    state=db.Column(db.String(24),nullable=False)
    evidence_json=db.Column(db.Text,nullable=False,default='{}')
    before_flags=db.Column(db.String(500),nullable=False,default='')
    after_flags=db.Column(db.String(500),nullable=False,default='')
    error_code=db.Column(db.String(100),nullable=False,default='')
    updated_at=db.Column(db.DateTime,nullable=False,default=now)
    __table_args__=(db.UniqueConstraint('rule_id','message_id',name='uq_read_receipt_rule_message'),)

def identify(raw,expected_message_id):
    if not raw or len(raw)>MAX_BYTES:raise ValueError('mdn_size_limit')
    message=message_from_bytes(raw,policy=policy.default)
    if not expected_message_id or str(message.get('Message-ID','')).strip()!=expected_message_id.strip():raise ValueError('mdn_identity_mismatch')
    if message.get_content_type()!='multipart/report' or str(message.get_param('report-type') or '').casefold()!='disposition-notification':return None
    parts=[p for p in message.iter_parts() if p.get_content_type()=='message/disposition-notification']
    if len(parts)!=1:return None
    blocks=parts[0].get_payload()
    if not isinstance(blocks,list) or len(blocks)!=1:return None
    block=blocks[0]
    if len(block.get_all('Disposition',[]))!=1 or len(block.get_all('Final-Recipient',[]))!=1:return None
    disposition=str(block.get('Disposition','')).strip()
    if not re.fullmatch(r'(?:manual-action|automatic-action)\s*/\s*MDN-sent-(?:manually|automatically)\s*;\s*displayed',disposition,re.I):return None
    recipient=str(block.get('Final-Recipient','')).strip()
    if not re.fullmatch(r'rfc822\s*;\s*[^\s<>;@]+@[^\s<>;@]+',recipient,re.I):return None
    # Original-Message-ID is optional in MDNs; real clients may omit it.
    return dict(type='positive_mdn',disposition=disposition,final_recipient=recipient,
        original_message_id=str(block.get('Original-Message-ID','')).strip()[:998],sha256=hashlib.sha256(raw).hexdigest())

def allowed_folder(name,special=None):
    if (special or '').lower() in ('sent','drafts','trash','junk','spam'):return False
    return not re.search(r'(?:^|[./])(sent(?: messages)?|drafts?|trash|junk|spam|deleted items)(?:$|[./])',name,re.I)

def fetch_mdn(client,uid,expected):
    status,data=client.uid('FETCH',str(uid),'(UID RFC822.SIZE BODY.PEEK[HEADER])')
    parts=[x for x in data or [] if isinstance(x,tuple) and isinstance(x[0],bytes) and re.search(rb'\bUID\s+'+str(uid).encode()+rb'\b',x[0])]
    if status!='OK' or len(parts)!=1:raise ValueError('mdn_header_unavailable')
    head,raw=parts[0];size=re.search(rb'\bRFC822.SIZE\s+(\d+)',head)
    if not size or int(size[1])>MAX_BYTES:raise ValueError('mdn_size_limit')
    message=message_from_bytes(raw,policy=policy.default)
    if not expected or str(message.get('Message-ID','')).strip()!=expected.strip():raise ValueError('mdn_identity_mismatch')
    if message.get_content_type()!='multipart/report' or str(message.get_param('report-type') or '').casefold()!='disposition-notification':return None
    status,data=client.uid('FETCH',str(uid),'(UID BODY.PEEK[])')
    parts=[x for x in data or [] if isinstance(x,tuple) and isinstance(x[0],bytes) and re.search(rb'\bUID\s+'+str(uid).encode()+rb'\b',x[0])]
    if status!='OK' or len(parts)!=1:raise ValueError('mdn_body_unavailable')
    return identify(parts[0][1],expected)

def process_read_receipts(rule):
    from cortex.receipt_rules import CortexRule,RuleExecution
    from cortex.mail_actions import connection,quoted,set_seen
    from cortex.mail_sync import _folder_details
    owner,rule_id=rule.user_id,rule.id
    if rule.kind!='read_receipts' or not rule.enabled:raise ValueError('read_receipt_rule_not_authorized')
    execution=RuleExecution(user_id=owner,rule_id=rule_id);db.session.add(execution);db.session.commit();execution_id=execution.id
    counts=dict(checked=0,identified=0,marked=0,ignored=0,review=0,awaiting_import=0,accounts=0)
    ids=[a.id for a in MailboxAccount.query.filter_by(user_id=owner,is_active=True).order_by(MailboxAccount.id).all()]
    for account_id in ids:
        account=MailboxAccount.query.filter_by(id=account_id,user_id=owner,is_active=True).one()
        account_info=SimpleNamespace(host=account.host,port=account.port,username=account.username,password_ciphertext=account.password_ciphertext,password_env=account.password_env)
        db.session.commit();client=None
        try:
            client=connection(account_info);counts['accounts']+=1
            status,listed=client.list()
            if status!='OK':raise ValueError('mdn_folder_list_unavailable')
            folders=set()
            for item in listed or []:
                details=_folder_details(item)
                if details and details[3] and allowed_folder(details[0],details[2]):folders.add(details[0])
            for folder in sorted(folders):
                if not CortexRule.query.filter_by(id=rule_id,user_id=owner,enabled=True,kind='read_receipts').first():break
                db.session.commit()
                if client.select(quoted(folder),readonly=True)[0]!='OK':counts['review']+=1;continue
                status,data=client.uid('SEARCH',None,'UNSEEN','HEADER','Content-Type','"disposition-notification"')
                if status!='OK':counts['review']+=1;continue
                uids={int(x) for x in (data[0] or b'').split()}
                # Confirm ambiguous previous STORE results safely; Seen is idempotent.
                pending=(db.session.query(MailMessage.uid).join(ReadReceiptRecord,ReadReceiptRecord.message_id==MailMessage.id)
                    .filter(ReadReceiptRecord.user_id==owner,ReadReceiptRecord.rule_id==rule_id,ReadReceiptRecord.state=='validated',MailMessage.mailbox_account_id==account_id,MailMessage.folder==folder).all())
                uids.update(uid for uid, in pending);db.session.commit()
                for uid in sorted(uids):
                    message=MailMessage.query.join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id).filter(MailboxAccount.user_id==owner,MailboxAccount.is_active.is_(True),MailMessage.mailbox_account_id==account_id,MailMessage.folder==folder,MailMessage.uid==uid).first()
                    if message is None:counts['awaiting_import']+=1;db.session.commit();continue
                    message_id=message.id;info=SimpleNamespace(uid=message.uid,folder=message.folder,message_id=message.message_id,sender=message.sender,subject=message.subject,sent_at=message.sent_at)
                    record=ReadReceiptRecord.query.filter_by(rule_id=rule_id,user_id=owner,message_id=message_id).first()
                    if record is None:
                        record=ReadReceiptRecord(rule_id=rule_id,user_id=owner,message_id=message_id,state='checking');db.session.add(record)
                    db.session.commit();counts['checked']+=1
                    try:
                        proof=fetch_mdn(client,uid,info.message_id)
                        record=ReadReceiptRecord.query.filter_by(rule_id=rule_id,user_id=owner,message_id=message_id).one()
                        if proof is None:
                            record.state='ignored';record.updated_at=now();counts['ignored']+=1;db.session.commit();continue
                        proof.update(source_uid=uid,source_folder=folder,source_message_id=info.message_id)
                        record.state='validated';record.evidence_json=json.dumps(proof,ensure_ascii=False);record.error_code='';record.updated_at=now();db.session.commit();counts['identified']+=1
                        # Recheck the opt-in immediately before the external write.
                        active=CortexRule.query.filter_by(id=rule_id,user_id=owner,enabled=True,kind='read_receipts').first() is not None
                        db.session.commit()
                        if not active:break
                        before,after=set_seen(client,info,True)
                        message=MailMessage.query.filter_by(id=message_id,mailbox_account_id=account_id).one();message.flags=after
                        record=ReadReceiptRecord.query.filter_by(rule_id=rule_id,user_id=owner,message_id=message_id).one()
                        record.state='confirmed';record.before_flags=before;record.after_flags=after;record.updated_at=now();db.session.commit();counts['marked']+=1
                    except Exception as exc:
                        db.session.rollback();record=ReadReceiptRecord.query.filter_by(rule_id=rule_id,user_id=owner,message_id=message_id).one()
                        # A validated proof survives an uncertain remote result and can be reconciled.
                        if record.state!='validated':record.state='review'
                        record.error_code=str(exc)[:100] if isinstance(exc,ValueError) else type(exc).__name__;record.updated_at=now();db.session.commit();counts['review']+=1
                    finally:
                        # set_seen selects read-write; the next fetch still uses PEEK and exact identity.
                        db.session.commit()
        except Exception as exc:
            db.session.rollback();counts['review']+=1
            counts.setdefault('error_codes',[]).append(type(exc).__name__)
        finally:
            if client:
                try:client.logout()
                except Exception:pass
    execution=db.session.get(RuleExecution,execution_id);execution.state='review' if counts['review'] else 'done';execution.finished_at=now();execution.result_json=json.dumps(counts,ensure_ascii=False);db.session.commit()
    return execution_id
