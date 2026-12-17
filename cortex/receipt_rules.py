"""Explicit private receipt rules, deterministic ledger and execution history."""
import hashlib,json,os,re,subprocess,sys,uuid,time
from datetime import datetime,date,timedelta,timezone
from decimal import Decimal,InvalidOperation
from email.utils import getaddresses
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from flask import Blueprint,abort,current_app,render_template,request,url_for
from flask_login import current_user,login_required
from sqlalchemy import func
from cortex.extensions import db
from cortex.read_receipts import ReadReceiptRecord
from cortex.models import MailMessage,MailboxAccount,MailAttachment,AuditEvent

rules_bp=Blueprint('rules',__name__)
def stamp():return datetime.now(timezone.utc).replace(tzinfo=None)

class CortexRule(db.Model):
    __tablename__='cortex_rules'
    id=db.Column(db.String(32),primary_key=True,default=lambda:uuid.uuid4().hex)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    key=db.Column(db.String(100),nullable=False)
    kind=db.Column(db.String(40),nullable=False)
    name=db.Column(db.String(180),nullable=False)
    summary=db.Column(db.Text,nullable=False)
    config_json=db.Column(db.Text,nullable=False,default='{}')
    enabled=db.Column(db.Boolean,nullable=False,default=True)
    version=db.Column(db.Integer,nullable=False,default=1)
    created_at=db.Column(db.DateTime,nullable=False,default=stamp)
    __table_args__=(db.UniqueConstraint('user_id','key',name='uq_cortex_rule_owner_key'),)

class RuleRevision(db.Model):
    __tablename__='cortex_rule_revisions'
    id=db.Column(db.Integer,primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    rule_id=db.Column(db.String(32),db.ForeignKey('cortex_rules.id'),nullable=False,index=True)
    version=db.Column(db.Integer,nullable=False)
    at=db.Column(db.DateTime,nullable=False,default=stamp)
    snapshot_json=db.Column(db.Text,nullable=False)

class RuleExecution(db.Model):
    __tablename__='cortex_rule_executions'
    id=db.Column(db.String(32),primary_key=True,default=lambda:uuid.uuid4().hex)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    rule_id=db.Column(db.String(32),db.ForeignKey('cortex_rules.id'),nullable=False,index=True)
    started_at=db.Column(db.DateTime,nullable=False,default=stamp)
    finished_at=db.Column(db.DateTime)
    state=db.Column(db.String(24),nullable=False,default='running')
    result_json=db.Column(db.Text,nullable=False,default='{}')

class ReceiptDocument(db.Model):
    __tablename__='receipt_documents'
    id=db.Column(db.Integer,primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    rule_id=db.Column(db.String(32),db.ForeignKey('cortex_rules.id'),nullable=False,index=True)
    reference=db.Column(db.String(100),nullable=False)
    receipt_day=db.Column(db.Date,nullable=False,index=True)
    customer=db.Column(db.String(300),nullable=False)
    customer_code=db.Column(db.String(100),nullable=False)
    amount_minor=db.Column(db.BigInteger,nullable=False)
    currency=db.Column(db.String(3),nullable=False)
    attachment_id=db.Column(db.Integer,db.ForeignKey('mail_attachments.id'),nullable=False)
    source_sha256=db.Column(db.String(64),nullable=False)
    evidence_json=db.Column(db.Text,nullable=False)
    created_at=db.Column(db.DateTime,nullable=False,default=stamp)
    __table_args__=(db.UniqueConstraint('rule_id','reference',name='uq_receipt_rule_reference'),)

class ReceiptMail(db.Model):
    __tablename__='receipt_mail_processing'
    id=db.Column(db.Integer,primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    rule_id=db.Column(db.String(32),db.ForeignKey('cortex_rules.id'),nullable=False,index=True)
    message_id=db.Column(db.Integer,db.ForeignKey('mail_messages.id'),nullable=False,index=True)
    state=db.Column(db.String(24),nullable=False,default='review')
    documents_json=db.Column(db.Text,nullable=False,default='[]')
    error=db.Column(db.String(300),nullable=False,default='')
    processed_at=db.Column(db.DateTime,nullable=False,default=stamp)
    marked_at=db.Column(db.DateTime)
    __table_args__=(db.UniqueConstraint('rule_id','message_id',name='uq_receipt_rule_message'),)

class Fields(HTMLParser):
    """Read named fields from the supported Crystal HTML; never execute HTML."""
    def __init__(self):super().__init__(convert_charrefs=True);self.stack=[];self.fields={};self.skip=0
    def handle_starttag(self,tag,attrs):
        if tag in ('style','script'):self.skip+=1
        if tag=='div':self.stack.append((dict(attrs).get('id'),[]))
    def handle_endtag(self,tag):
        if tag=='div' and self.stack:
            key,parts=self.stack.pop()
            if key and parts:self.fields.setdefault(key,[]).append(' '.join(parts))
        if tag in ('style','script'):self.skip=max(0,self.skip-1)
    def handle_data(self,text):
        if self.skip or not self.stack or not self.stack[-1][0]:return
        text=' '.join(text.split())
        if text:self.stack[-1][1].append(text)

def amount(text):
    text=' '.join(text.split())
    if not re.fullmatch(r'(?:\d{1,3}(?:[ .]\d{3})+|\d+),\d{2}',text):raise ValueError('Formato do montante não reconhecido.')
    return int(Decimal(text.replace(' ','').replace('.','').replace(',','.'))*100)

def parse_receipt(payload,subject):
    if len(payload)>8*1024*1024:raise ValueError('Anexo demasiado grande para validação automática.')
    text=payload.decode('utf-8-sig',errors='strict');parser=Fields();parser.feed(text)
    fields={key:parts[0] if len(set(parts))==1 else '__AMBIGUOUS__' for key,parts in parser.fields.items()}
    if re.search(r'\banulad[oa]\b',text,re.I):raise ValueError('Possível recibo anulado: requer revisão.')
    ref=re.fullmatch(r'\s*RC\s+(RC[\w.-]+/\d+)\s*',subject,re.I)
    if not ref:raise ValueError('Referência do assunto não reconhecida.')
    reference=ref[1].upper()
    if fields.get('Documento1')!='Recibo emitido RC '+reference:raise ValueError('A referência do anexo não coincide com o email.')
    if fields.get('Field22')!='AKZ' or fields.get('Field40')!='Total Recebido (AKZ)':raise ValueError('Moeda ou total do recibo não confirmados.')
    customer=fields.get('Field12','');customer_code=fields.get('CodEntidade1','')
    if not customer or len(customer)>300 or not re.fullmatch(r'\d{1,30}',customer_code):raise ValueError('Cliente não confirmado no anexo.')
    receipt_day=date.fromisoformat(fields.get('DataDoc3',''))
    total=amount(fields.get('Field41',''))
    declared=re.search(r'no valor total de ([\d .]+,\d{2})\s*\(',fields.get('Field26',''))
    if not declared or amount(declared[1])!=total or total<=0:raise ValueError('Os totais do recibo não coincidem ou não são positivos.')
    return dict(reference=reference,receipt_day=receipt_day,customer=customer,customer_code=customer_code,amount_minor=total,currency='AKZ')

def candidates(rule):
    config=json.loads(rule.config_json)
    account=MailboxAccount.query.filter_by(id=config['account_id'],user_id=rule.user_id,is_active=True).first()
    if account is None:raise ValueError('Conta definida na regra indisponível.')
    # No fixed 40-email window. All matching imported messages since rule coverage start.
    start=datetime.combine(date.fromisoformat(config['from_day'])-timedelta(days=1),datetime.min.time())
    rows=MailMessage.query.filter(MailMessage.mailbox_account_id==account.id,MailMessage.sent_at>=start,MailMessage.subject.ilike('RC%')).order_by(MailMessage.id).all()
    target=config['recipient'].casefold();result=[]
    for m in rows:
        if not re.match(r'^\s*RC\b',m.subject or '',re.I):continue
        if re.search(r'(?:^|[./])(sent(?: messages)?|drafts?|trash|junk|spam)(?:$|[./])',m.folder,re.I):continue
        addresses={a.casefold() for _,a in getaddresses([m.recipients or '',m.cc or ''])}
        if target in addresses:result.append(m)
    return result

def kick_receipts(owner,account_id=None):
    query=CortexRule.query.filter_by(user_id=owner,enabled=True).filter(CortexRule.kind.in_(['receipts','read_receipts']))
    rules=query.all()
    if account_id is not None:rules=[r for r in rules if r.kind=='read_receipts' or json.loads(r.config_json).get('account_id')==account_id]
    if not rules:return
    root=Path(current_app.root_path);db.session.commit()
    try:subprocess.Popen([sys.executable,str(root/'receipt_worker.py'),str(int(owner))],cwd=root,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=True,start_new_session=os.name!='nt')
    except OSError:current_app.logger.error('Receipt worker could not start; receipts remain pending')

def process_rule(rule,mark=True):
    from cortex.attachment_text import _attachment_path
    from cortex.mail_actions import connection,account_for,set_seen
    from cortex.day_services import local_day
    owner,rule_id,config=rule.user_id,rule.id,json.loads(rule.config_json)
    execution=RuleExecution(user_id=owner,rule_id=rule_id);db.session.add(execution);db.session.commit();execution_id=execution.id
    counted=marked=review=0;client=None
    try:
        rows=candidates(rule);message_ids=[m.id for m in rows];db.session.commit()
        for message_id in message_ids:
            m=MailMessage.query.join(MailboxAccount).filter(MailMessage.id==message_id,MailboxAccount.user_id==owner,MailboxAccount.id==config['account_id']).one()
            prior=ReceiptMail.query.filter_by(user_id=owner,rule_id=rule_id,message_id=m.id).first()
            if prior and prior.state=='marked':continue
            if prior is None:prior=ReceiptMail(user_id=owner,rule_id=rule_id,message_id=m.id);db.session.add(prior)
            try:
                attachments=MailAttachment.query.filter_by(mail_message_id=m.id).all()
                if not attachments:raise ValueError('Email sem anexo de recibo disponível.')
                parsed=[]
                for a in attachments:
                    if not (a.filename or '').lower().endswith(('.html','.htm')):raise ValueError('Formato do anexo ainda não validado; requer revisão.')
                    payload=Path(_attachment_path(a.storage_key)).read_bytes()
                    if hashlib.sha256(payload).hexdigest()!=a.sha256:raise ValueError('O anexo não passou a verificação de integridade.')
                    data=parse_receipt(payload,m.subject)
                    if data['receipt_day']>local_day():raise ValueError('Data futura no recibo: requer revisão.')
                    parsed.append((a,data))
                documents=[];new_count=0
                # Validate all attachments before changing totals or marking the message.
                for a,data in parsed:
                    existing=ReceiptDocument.query.filter_by(user_id=owner,rule_id=rule_id,reference=data['reference']).first()
                    if existing and any(getattr(existing,k)!=v for k,v in data.items()):raise ValueError('Recibo repetido com dados diferentes: requer revisão.')
                for a,data in parsed:
                    document=ReceiptDocument.query.filter_by(user_id=owner,rule_id=rule_id,reference=data['reference']).first()
                    if document is None:
                        document=ReceiptDocument(user_id=owner,rule_id=rule_id,attachment_id=a.id,source_sha256=a.sha256,evidence_json=json.dumps(dict(parser='crystal-html-v1',source_message_id=m.id,attachment_id=a.id,sha256=a.sha256),ensure_ascii=False),**data)
                        db.session.add(document);db.session.flush();new_count+=1
                    documents.append(document.id)
                prior.documents_json=json.dumps(sorted(set(documents)));prior.state='validated';prior.error='';prior.processed_at=stamp()
                # Durable ledger first. Remote marking never precedes confirmed accounting.
                db.session.commit()
                counted+=new_count
                if mark:
                    info=SimpleNamespace(uid=m.uid,message_id=m.message_id,folder=m.folder)
                    account_id=m.mailbox_account_id;already_seen='\\Seen' in (m.flags or '').split();db.session.commit()
                    if not already_seen:
                        if client is None:
                            account=account_for(owner,account_id)
                            account_info=SimpleNamespace(id=account.id,user_id=owner,host=account.host,port=account.port,username=account.username,password_ciphertext=account.password_ciphertext,password_env=account.password_env)
                            db.session.commit();client=connection(account_info)
                        before,after=set_seen(client,info,True)
                        m=MailMessage.query.filter_by(id=message_id,mailbox_account_id=account_id).one();m.flags=after
                    prior=ReceiptMail.query.filter_by(user_id=owner,rule_id=rule_id,message_id=message_id).one()
                    prior.state='marked';prior.marked_at=stamp();marked+=1;db.session.commit()
            except Exception as exc:
                db.session.rollback()
                prior=ReceiptMail.query.filter_by(user_id=owner,rule_id=rule_id,message_id=message_id).first()
                if prior is None:prior=ReceiptMail(user_id=owner,rule_id=rule_id,message_id=message_id);db.session.add(prior)
                prior.state='review';prior.error=str(exc)[:300] if isinstance(exc,ValueError) else 'Falha de processamento: '+type(exc).__name__;prior.processed_at=stamp();review+=1;db.session.commit()
        execution=db.session.get(RuleExecution,execution_id);execution.state='review' if review else 'done';execution.finished_at=stamp();execution.result_json=json.dumps(dict(checked=len(message_ids),new_receipts=counted,marked=marked,review=review));db.session.commit()
    except Exception as exc:
        db.session.rollback();execution=db.session.get(RuleExecution,execution_id);execution.state='failed';execution.finished_at=stamp();execution.result_json=json.dumps(dict(error_code=type(exc).__name__));db.session.commit();raise
    finally:
        if client:
            try:client.logout()
            except Exception:pass
    return execution_id

def run_receipts(owner):
    import fcntl
    folder=Path(current_app.root_path)/'tmp';folder.mkdir(exist_ok=True)
    with (folder/f'receipts-worker-{int(owner)}.lock').open('a') as lock:
        os.chmod(lock.name,0o600)
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        for run in RuleExecution.query.filter_by(user_id=owner,state='running').all():run.state='interrupted';run.finished_at=stamp()
        db.session.commit()
        for rule in CortexRule.query.filter_by(user_id=owner,enabled=True).filter(CortexRule.kind.in_(['receipts','read_receipts'])).all():
            if rule.kind=='read_receipts':
                from cortex.read_receipts import process_read_receipts
                process_read_receipts(rule)
            else:process_rule(rule)

def money(value):return f'{Decimal(value)/100:,.2f}'.replace(',',' ').replace('.',',')+' AKZ'

def summary(rule,today=None):
    from cortex.day_services import local_day
    today=today or local_day();yesterday=today-timedelta(days=1);config=json.loads(rule.config_json)
    first=today.replace(day=1)
    # Daily briefing totals cover the month of the previous day, including month rollover.
    first=yesterday.replace(day=1)
    query=ReceiptDocument.query.filter_by(user_id=rule.user_id,rule_id=rule.id)
    daily=query.filter_by(receipt_day=yesterday).all()
    monthly=query.filter(ReceiptDocument.receipt_day>=first,ReceiptDocument.receipt_day<=yesterday).all()
    large=sorted([r for r in daily if r.amount_minor>int(config['threshold_minor'])],key=lambda r:(-r.amount_minor,r.customer,r.reference))
    messages=candidates(rule);ids=[m.id for m in messages]
    states={r.message_id:r for r in ReceiptMail.query.filter_by(user_id=rule.user_id,rule_id=rule.id).filter(ReceiptMail.message_id.in_(ids)).all()} if ids else {}
    pending=[m for m in messages if m.id not in states or states[m.id].state not in ('validated','marked')]
    return dict(day=yesterday,month=first,daily_total=sum(r.amount_minor for r in daily),monthly_total=sum(r.amount_minor for r in monthly),daily_count=len(daily),large=large,pending=pending,checked=len(messages),states=states)

def briefing_section(owner,today=None):
    lines=[]
    for rule in CortexRule.query.filter_by(user_id=owner,kind='receipts',enabled=True).all():
        s=summary(rule,today);config=json.loads(rule.config_json)
        lines.extend(['','## Recebimentos por recibos — '+s['day'].strftime('%d/%m/%Y'),
            '**Dia anterior:** '+money(s['daily_total'])+' · '+str(s['daily_count'])+' recibos.',
            '**Acumulado do mês até esse dia:** '+money(s['monthly_total'])+'.',
            '**Recibos do dia anterior superiores a '+money(config['threshold_minor'])+':**'])
        lines.extend('- '+r.customer+' — '+money(r.amount_minor)+' · '+r.reference for r in s['large'])
        if not s['large']:lines.append('Nenhum nos recibos confirmados desse dia.')
        lines.append('Por data do recibo. Valores documentados no correio importado; não equivalem a confirmação bancária independente.')
        if s['pending']:lines.append('Cobertura incompleta: '+str(len(s['pending']))+' emails da regra por validar; totais provisórios.')
        lines.append('Conferir a regra e as execuções no separador Regras.')
    return '\n'.join(lines)

def catalog_search_text(value):
    import unicodedata
    return ''.join(c for c in unicodedata.normalize('NFD',value.casefold()) if unicodedata.category(c)!='Mn')

def catalog_meta(rule):
    config=json.loads(rule.config_json or '{}')
    meta=config.get('_catalog',{})
    return dict(theme=meta.get('theme','Outras regras'),status=meta.get('status','defined'),
        source=meta.get('source',''),check=meta.get('check',''),order=meta.get('order',999),audit=meta.get('audit',{}))

def import_catalog(owner,payload):
    """Register policies only. No mail, calendar, case or processing action is run."""
    entries=payload.get('rules',[])
    if not isinstance(entries,list) or not 1<=len(entries)<=200:raise ValueError('Invalid rule catalog')
    keys=[r['key'] for r in entries]
    if len(set(keys))!=len(keys):raise ValueError('Repeated catalog key')
    created=updated=0
    for order,entry in enumerate(entries):
        if entry['status'] not in ('verified','defined','partial','blocked','example'):raise ValueError('Invalid verification state')
        if entry['key']=='receipt-existing':
            matches=CortexRule.query.filter_by(user_id=owner,kind='receipts').all()
            if len(matches)!=1:raise ValueError('Receipt rule must be identified without ambiguity')
            rule=matches[0]
        else:
            key=entry['key'] if entry.get('existing') else 'policy:'+entry['key']
            rule=CortexRule.query.filter_by(user_id=owner,key=key).first()
        fresh=rule is None
        if fresh:
            rule=CortexRule(user_id=owner,key=key,kind='reference',name=entry['name'],summary=entry['summary'],config_json='{}')
            db.session.add(rule);db.session.flush()
        config=json.loads(rule.config_json or '{}')
        config['_catalog']=dict(theme=str(entry['category'])[:120],status=entry['status'],source=str(entry['source'])[:2000],check=str(entry['check'])[:2000],order=order)
        encoded=json.dumps(config,ensure_ascii=False,sort_keys=True)
        changed=fresh or rule.name!=entry['name'] or rule.summary!=entry['summary'] or json.loads(rule.config_json or '{}')!=config
        if not changed:continue
        if not fresh:rule.version+=1
        rule.name=str(entry['name'])[:180];rule.summary=str(entry['summary'])[:10000];rule.config_json=encoded
        db.session.add(RuleRevision(user_id=owner,rule_id=rule.id,version=rule.version,
            snapshot_json=json.dumps(dict(name=rule.name,summary=rule.summary,config=config,enabled=rule.enabled,kind=rule.kind),ensure_ascii=False)))
        created+=int(fresh);updated+=int(not fresh)
    db.session.add(AuditEvent(user_id=owner,event_type='rules_catalog_registered'))
    db.session.commit()
    return dict(created=created,updated=updated,total=CortexRule.query.filter_by(user_id=owner).count())

@rules_bp.get('/regras')
@login_required
def index():
    rules=CortexRule.query.filter_by(user_id=current_user.id).all()
    entries=[dict(rule=rule,meta=catalog_meta(rule)) for rule in rules]
    entries.sort(key=lambda e:(e['meta']['order'],e['rule'].name.casefold()))
    counts={state:sum(e['meta']['status']==state for e in entries) for state in ('verified','defined','partial','blocked','example')}
    q=request.args.get('q','').strip()[:200];state=request.args.get('state','all')
    if state not in ('all','verified','defined','partial','blocked','example'):state='all'
    groups={}
    for entry in entries:
        rule,meta=entry['rule'],entry['meta']
        if state!='all' and meta['status']!=state:continue
        if q and catalog_search_text(q) not in catalog_search_text(' '.join([rule.name,rule.summary,meta['source'],meta['theme'],json.dumps(meta['audit'],ensure_ascii=False)])):continue
        groups.setdefault(meta['theme'],[]).append(entry)
    accounts=MailboxAccount.query.filter_by(user_id=current_user.id,is_active=True).order_by(MailboxAccount.label).all()
    return render_template('rules.html',groups=groups,total=len(entries),shown=sum(len(v) for v in groups.values()),counts=counts,q=q,state=state,accounts=accounts,active_nav='rules')


@rules_bp.get('/regras/<ident>')
@login_required
def detail(ident):
    rule=CortexRule.query.filter_by(id=ident,user_id=current_user.id).first_or_404()
    pickup_records=[]
    if rule.kind=='pickup_notice_read':
        from cortex.pickup_notices import PickupNotice
        pickup_records=(db.session.query(PickupNotice,MailMessage).join(MailMessage,MailMessage.id==PickupNotice.message_id).join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id).filter(PickupNotice.user_id==current_user.id,PickupNotice.rule_id==ident,MailboxAccount.user_id==current_user.id).order_by(PickupNotice.attempted_at.desc()).limit(20).all())
    on_notice_records=[]
    if rule.kind=='on_notice_read':
        from cortex.on_notice_read import OnNoticeRead
        on_notice_records=(db.session.query(OnNoticeRead,MailMessage).join(MailMessage,MailMessage.id==OnNoticeRead.message_id).join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id).filter(OnNoticeRead.user_id==current_user.id,OnNoticeRead.rule_id==ident,MailboxAccount.user_id==current_user.id).order_by(OnNoticeRead.attempted_at.desc()).limit(20).all())
    executions=RuleExecution.query.filter_by(user_id=current_user.id,rule_id=ident).order_by(RuleExecution.started_at.desc()).limit(15).all()
    revisions=RuleRevision.query.filter_by(user_id=current_user.id,rule_id=ident).order_by(RuleRevision.version.desc()).all()
    return render_template('rule_detail.html',rule=rule,meta=catalog_meta(rule),config=json.loads(rule.config_json),s=summary(rule) if rule.kind=='receipts' else None,
        pickup_records=pickup_records,on_notice_records=on_notice_records,
        read_receipt_records=(db.session.query(ReadReceiptRecord,MailMessage).join(MailMessage,MailMessage.id==ReadReceiptRecord.message_id).join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id).filter(ReadReceiptRecord.user_id==current_user.id,ReadReceiptRecord.rule_id==ident,MailboxAccount.user_id==current_user.id).order_by(ReadReceiptRecord.updated_at.desc()).limit(20).all()) if rule.kind=='read_receipts' else [],
        info_records=__import__('cortex.info_read',fromlist=['recent_records']).recent_records(current_user.id,ident) if rule.kind=='info_read' else [],
        accounts=MailboxAccount.query.filter_by(user_id=current_user.id,is_active=True).order_by(MailboxAccount.label).all(),
        executions=[(r,json.loads(r.result_json)) for r in executions],revisions=revisions,revision_data={r.id:json.loads(r.snapshot_json) for r in revisions},money=money,active_nav='rules')
