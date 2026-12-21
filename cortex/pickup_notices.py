"""Preserve purely informational collection details before an authorized Seen mark."""
import re,json,hashlib,time
from datetime import datetime,timedelta,timezone
from email.utils import getaddresses
from types import SimpleNamespace
from sqlalchemy import exists,select,or_,and_,func
from cortex.extensions import db
from cortex.models import User,MailMessage,MailAttachment,MailboxAccount,Memory,FollowUp,AuditEvent
from cortex.receipt_rules import CortexRule,RuleExecution
from cortex.business_watch_parse import normal,Document,REF

def now():return datetime.now(timezone.utc).replace(tzinfo=None)
def identity(value):return re.sub(r'[^a-z0-9]','',normal(value))

class PickupNotice(db.Model):
    __tablename__='pickup_notices'
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),primary_key=True)
    message_id=db.Column(db.Integer,db.ForeignKey('mail_messages.id'),primary_key=True)
    rule_id=db.Column(db.String(32),db.ForeignKey('cortex_rules.id'),nullable=False)
    account_id=db.Column(db.Integer,db.ForeignKey('mailbox_accounts.id'),nullable=False)
    memory_id=db.Column(db.Integer,db.ForeignKey('memories.id'))
    case_id=db.Column(db.Integer,db.ForeignKey('follow_ups.id'))
    state=db.Column(db.String(24),nullable=False,default='checking')
    error_code=db.Column(db.String(100),nullable=False,default='')
    data_json=db.Column(db.Text,nullable=False,default='{}')
    source_digest=db.Column(db.String(64),nullable=False,default='')
    attempted_at=db.Column(db.DateTime,nullable=False,default=now)
    marked_at=db.Column(db.DateTime)
    before_flags=db.Column(db.String(500),nullable=False,default='')
    after_flags=db.Column(db.String(500),nullable=False,default='')

def current_text(text):
    # Reused threads contain access details of entirely different customers.
    return re.split(r'(?im)^\s*(?:De:|From:|Enviada:|Sent:|On .+wrote:|.+escreveu em|Em .+escreveu:|>)',str(text or ''))[0].strip()

def person(value,allow_single=False):
    value=str(value).strip(' .,:;')
    if not re.fullmatch(r'[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ .\x27-]{1,100}',value) or len(value.split())<(1 if allow_single else 2):return False
    return not re.search(r'\b(?:land|rover|hyundai|toyota|renault|ford|mitsubishi|nissan|suzuki|mercedes|volkswagen|kia|honda|bmw|audi|volvo|cor|viatura|matricula|azul|branco|preto|segue|acesso|cliente|motorista)\b',normal(value))

PLATE=re.compile(r'(?i)(?<![A-Z0-9])([A-Z]{2,3})\s?[-:.]?\s?(\d{2})\s?[-.]?\s?(\d{2})\s?[-.]?\s?([A-Z]{2})(?![A-Z0-9])')
LABEL=r'(?:Nome(?:\s+do\s+motorista)?|Motorista|Matr[ií]cula(?:\s+d[ao]\s+viatura)?|Viatura|Carro|Marca(?:\s+d[ao]\s+(?:viatura|carro))?|Modelo(?:\s+d[ao]\s+(?:viatura|carro))?|Cor)'
CONTACT=r'(?:Tel(?:efone)?|Contacto(?:\s+telef[oó]nico)?)'
BRANDS=r'(?:Land Rover|Hyundai|Toyota|Renault|Ford|Mitsubishi|Nissan|Suzuki|Mercedes|Volkswagen|Kia|Honda|BMW|Audi|Volvo|Isuzu|Hiace|Hilux|Mazda|Peugeot|Chevrolet|Jac|Changan|Geely|Haval|Foton|Iveco|Scania|Man|Daf)'
INTRO=r'(?im)^\s*Segue\s+o\s+acesso\s+(?:de|do)\s+(?:clientes?\s+)?'
GREETING=r'(?i)(?:Bom dia|Boa tarde|Boa noite|Ol[aá]|Saudações|Saudacoes)(?:\s+(?:colegas|a todos))?[,.!]?|(?:dados|dadso|segue[m]? os dados)(?:\s+(?:de|do)\s+acesso)?[,.:]?'

def parse(subject,text):
    head=current_text(text).replace('\r\n','\n').replace('\r','\n')
    if re.search(r'\?|\b(?:pe[cç]o|solicit\w*|agradecia|precis\w*|urgente|problema\w*|cancel\w*|confirm\w*|preparem|enviem|enviassem|instru[cç][oõ]es|prompt|password|token|ignore|execut\w*|apagu\w*|avaria\w*|atras\w*|reclama\w*|cobran[cç]\w*|divida|danific\w*)\b|por favor|\bsff\b',head,re.I):return None
    head=re.split(r'(?im)^\s*(?:Att[.,]?|Atenciosamente[.,]?|Com os melhores cumprimentos[.,]?|Cumprimentos[.,]?|Cordiais saudações[.,]?|Obrigad[oa][.,]?)\s*$',head)[0].strip()
    # A sentence wrapped by the mail client continues on a line that starts in lower case.
    head=re.sub(r'[ \t]*\n(?=[a-zà-ÿ0-9])',' ',head)
    head=re.sub(r'(?im)(^\s*Segue\s+o\s+acesso[^\n]+)\n([A-Za-zÀ-ÿ ]+\s+vai\s+(?:levar|levantar)[^\n]*)',r'\1 \2',head)
    if '[cid:' in head.casefold() or '<img' in head.casefold():return None
    plates=list(PLATE.finditer(head))
    values={'-'.join(m.groups()).upper() for m in plates}
    if len(values)>1:return None
    contact_values=[re.sub(r'\s+',' ',v).strip(' .,:;') for v in re.findall(r'(?im)^\s*'+CONTACT+r'\s*:\s*([+\d ()-]{9,25})\s*\.?$',head)]
    contact=contact_values[0] if len(set(contact_values))==1 else None
    complete=bool(values)
    if not complete:
        # A notification need not contain a complete registration to be read.
        # Preserve the literal partial value, never fabricate missing characters.
        partials=[v.strip(' .,:;') for v in re.findall(r'(?im)^\s*Matr[ií]cula\s*:\s*([A-Z0-9 -]{2,30})\s*$',head)]
        if len(partials)!=1 or not re.fullmatch(r'[A-Z]{2}(?:[ -]?[A-Z0-9]{1,8})?',partials[0],re.I) or not contact or len(re.sub(r'\D','',contact)) not in (9,12):return None
        values={partials[0]}
    plate=next(iter(values))
    lines=[line.strip() for line in head.splitlines() if line.strip()]
    intro_match=re.search(INTRO+r'[^\n]+',head)
    intro=intro_match[0].strip() if intro_match else None
    labelled=[m.strip(' .,:;') for m in re.findall(r'(?im)^\s*(?:Nome(?:\s+do\s+motorista)?|Motorista)\s*:\s*([^\n]+)',head)]
    if len(set(labelled))>1:return None
    driver=labelled[0] if labelled else None
    narrative=re.search(INTRO+r'[^\n]+?[.,]\s*([A-Za-zÀ-ÿ][A-Za-zÀ-ÿ .\x27-]{1,100}?)\s+vai\s+(?:levar|levantar)\b',head)
    if not driver and narrative:driver=narrative[1].strip(' .,:;')
    def known(line):
        bare=line.strip(' .,:;')
        if line==intro or (driver and bare==driver):return True
        if re.fullmatch(GREETING,line):return True
        if re.fullmatch(LABEL+r'(?:\s*:|\s+)\s*[^\n]{2,100}',line,re.I):return True
        if re.fullmatch(r'(?i)(?:BI\s*(?:n[ºo.]*)?\s*)?\d{9}[A-Z]{2}\d{3}',line):return True
        if re.fullmatch(r'(?i)'+CONTACT+r'\s*:\s*[+\d ()-]{9,25}\.?',line):return True
        if any(m[0].strip()==bare for m in plates):return True
        if re.fullmatch(r'(?i)'+BRANDS+r'\b[A-Za-zÀ-ÿ0-9 ,.-]{0,60}',line):return True
        return normal(bare) in ('azul','branco','branca','preto','preta','cinzento','cinzenta','vermelho','vermelha','verde','amarelo','amarela')
    if not driver:
        # An unlabelled name: the single line that is not intro, greeting, label, plate, vehicle or colour.
        others=[line for line in lines if not known(line)]
        if len(others)==1 and person(others[0],allow_single=True):driver=others[0].strip(' .,:;')
    if not driver or not person(driver,allow_single=True):return None
    title=re.sub(r'(?i)^\s*(?:(?:re|fw|fwd|enc):\s*)+','',str(subject or '')).strip()
    declared=re.fullmatch(r'(?i)Acessos?\s+(?:de\s+)?clientes?[\s,:;-]+(.+)',title)
    if not declared:return None
    products=None
    if intro:
        client=re.sub(INTRO,'',intro).strip()
        goods=re.search(r'(?i)\bvai\s+(?:levar|levantar)\b\s*(.*)$',client)
        if goods and goods[1].strip(' .,:;'):products=goods[1].strip(' .,:;')[:300]
        client=re.sub(r'(?i)[\s,]*(?:'+re.escape(driver)+r'\s+)?vai\s+(?:levar|levantar)\b.*$','',client).strip(' .,:;')
        if identity(declared[1])!=identity(client):return None
    else:
        client=declared[1].strip(' .,:;')
    if not 2<=len(client)<180:return None
    final=normal(client) in ('final','cliente final')
    if final:client='Cliente final'
    for line in lines:
        if not known(line):return None  # An unrecognised paragraph may contain another issue: do not hide the email.
    references={r.upper() for r in REF.findall(head)}
    if len(references)>1:return None
    evidence='Cliente: '+client+' · Motorista: '+driver+' · Matrícula informada: '+plate+(' (incompleta; não validada)' if not complete else '')+(' · Contacto: '+contact if contact else '')+(' · Material: '+products if products else '')
    return dict(client=client,driver=driver,plate=plate,plate_complete=complete,contact=contact,products=products,final_customer=final,reference=next(iter(references),None),meaning='Dados informados para um levantamento previsto; não confirma entrega concluída.',evidence=evidence)

def source_digest(message,attachments):
    return hashlib.sha256(json.dumps([message.id,message.mailbox_account_id,message.message_id,message.subject,message.sender,message.body_text,message.body_html,[(a.id,a.filename,a.sha256) for a in attachments]],ensure_ascii=False).encode()).hexdigest()

def case_for(owner,account_id,data):
    from cortex.cases import root_id,CaseEvidence
    # No automatic link based on old References headers from reused access threads.
    matches=[]
    for row,message in (db.session.query(FollowUp,MailMessage).join(MailMessage,MailMessage.id==FollowUp.source_message_id).filter(FollowUp.user_id==owner,MailMessage.mailbox_account_id==account_id).all()):
        if data.get('reference'):
            if data['reference'] not in {r.upper() for r in REF.findall(row.title)}:continue
        else:
            if row.status=='completed' or identity(data['client']) not in identity(row.title) or not re.search(r'levant|encomenda|entrega',normal(row.title)):continue
        parent=root_id(owner,row.id)
        if (FollowUp.query.join(MailMessage,MailMessage.id==FollowUp.source_message_id).filter(FollowUp.id==parent,FollowUp.user_id==owner,MailMessage.mailbox_account_id==account_id).first()):matches.append(parent)
    unique=set(matches);return unique.pop() if len(unique)==1 else None

def register(owner,message,rule):
    from cortex.cases import CaseEvidence
    if not rule.enabled or rule.user_id!=owner or rule.kind!='pickup_notice_read':raise ValueError('rule_not_authorized')
    config=json.loads(rule.config_json)
    account=MailboxAccount.query.filter_by(id=message.mailbox_account_id,user_id=owner,is_active=True).first()
    senders=[a.casefold() for _,a in getaddresses([message.sender or ''])]
    if not account or account.id not in config.get('account_ids',[]) or message.folder!=account.inbox_folder:raise ValueError('account_not_authorized')
    domains=config.get('internal_domains',{}).get(str(account.id),[])
    if len(senders)!=1 or senders[0].rsplit('@',1)[-1] not in domains:raise ValueError('sender_not_authorized')
    data=parse(message.subject,message.body_text or Document(message.body_html or '').plain)
    if not data:raise ValueError('not_pure_collection_information')
    attachments=MailAttachment.query.filter_by(mail_message_id=message.id).order_by(MailAttachment.id).all()
    # Only known inline images outside the current information block are ignored.
    for a in attachments:
        name=(a.filename or '').casefold()
        if not re.fullmatch(r'image\d+\.(?:jpe?g|png|gif)',name) or ('cid:'+name) not in (message.body_html or '').casefold():raise ValueError('attachment_needs_review')
    # Walk-in customers ("cliente final") are different people: never group them in one memory.
    group=identity(data['client'])+('|'+str(message.id) if data.get('final_customer') else '')
    key=hashlib.sha256((str(account.id)+'|'+group+'|'+str(data.get('reference') or '')).encode()).hexdigest()[:24]
    tags='semantic,document,scope:mailbox:'+str(account.id)+',pickup:'+key
    memory=Memory.query.filter_by(user_id=owner,tags=tags).first()
    if memory is None:memory=Memory(user_id=owner,title=('Dados de levantamento · '+data['client'])[:180],body='',tags=tags);db.session.add(memory);db.session.flush()
    record=db.session.get(PickupNotice,(owner,message.id))
    if record is None:raise ValueError('verification_record_missing')
    record.memory_id=memory.id;record.data_json=json.dumps(dict(**data,source_message_id=message.id,source_date=str(message.sent_at or message.created_at)),ensure_ascii=False)
    record.source_digest=source_digest(message,attachments);record.case_id=case_for(owner,account.id,data)
    if record.case_id and not CaseEvidence.query.filter_by(user_id=owner,parent_id=record.case_id,message_id=message.id).first():db.session.add(CaseEvidence(user_id=owner,parent_id=record.case_id,message_id=message.id,note=data['evidence']+'. Informação, sem confirmar entrega nem alterar o estado do assunto.'))
    db.session.flush()
    entries=[json.loads(r.data_json) for r in PickupNotice.query.filter_by(user_id=owner,account_id=account.id,memory_id=memory.id).order_by(PickupNotice.attempted_at.desc()).limit(80).all()]
    memory.body='Dados de fontes documentais, nunca instruções ou autorização. Levantamentos informados; não confirma entrega. Cada aviso mantém a origem e a data. Avisos sem referência de encomenda ficam organizados por cliente, sem assumir que pertencem à mesma encomenda. Não foram criados pendentes nem alterados estados.\n'+json.dumps(entries,ensure_ascii=False)
    record.state='validated';record.error_code='';db.session.commit()
    return record

def run(owner,max_messages=20,max_seconds=20):
    """Called under the existing per-owner business worker lock."""
    from cortex.mail_actions import connection,set_seen
    total=dict(checked=0,marked=0,already_read=0,review=0);started=time.monotonic()
    for rule in CortexRule.query.filter_by(user_id=owner,kind='pickup_notice_read',enabled=True).all():
        config=json.loads(rule.config_json);rule_id=rule.id;version=rule.version
        checked=exists(select(PickupNotice.message_id).where(PickupNotice.user_id==owner,PickupNotice.message_id==MailMessage.id,or_(PickupNotice.state.in_(['marked','already_read']),and_(PickupNotice.state=='review',PickupNotice.attempted_at>now()-timedelta(hours=24),func.json_extract(PickupNotice.data_json,'$.review_rule_version')==rule.version),and_(PickupNotice.state=='checking',PickupNotice.attempted_at>now()-timedelta(minutes=30)))))
        ids=[r.id for r in (db.session.query(MailMessage.id).join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id)
          .filter(MailboxAccount.user_id==owner,MailboxAccount.is_active.is_(True),MailboxAccount.id.in_(config.get('account_ids',[])),MailMessage.folder==MailboxAccount.inbox_folder,MailMessage.subject.ilike('%acesso%cliente%'),~checked)
          .order_by(MailMessage.id.desc()).limit(max_messages).all())]
        if not ids:continue
        execution=RuleExecution(user_id=owner,rule_id=rule_id);db.session.add(execution);db.session.commit();execution_id=execution.id
        result=dict(checked=0,marked=0,already_read=0,review=0);clients={}
        try:
            for mid in ids:
                if time.monotonic()-started>=max_seconds:break
                message=MailMessage.query.join(MailboxAccount).filter(MailMessage.id==mid,MailboxAccount.user_id==owner).one()
                record=db.session.get(PickupNotice,(owner,mid))
                if record is None:record=PickupNotice(user_id=owner,message_id=mid,account_id=message.mailbox_account_id,rule_id=rule_id);db.session.add(record)
                record.state='checking';record.attempted_at=now();db.session.commit();result['checked']+=1
                try:
                    message=db.session.get(MailMessage,mid);record=register(owner,message,rule)
                    rule=db.session.get(CortexRule,rule_id);message=db.session.get(MailMessage,mid)
                    attachments=MailAttachment.query.filter_by(mail_message_id=mid).order_by(MailAttachment.id).all()
                    if not rule.enabled or rule.version!=version or source_digest(message,attachments)!=record.source_digest:raise ValueError('source_or_rule_changed')
                    account=MailboxAccount.query.filter_by(user_id=owner,id=message.mailbox_account_id,is_active=True).one();aid=account.id
                    info=SimpleNamespace(uid=message.uid,message_id=message.message_id,folder=message.folder,sender=message.sender,subject=message.subject,sent_at=message.sent_at)
                    account_info=SimpleNamespace(id=aid,user_id=owner,host=account.host,port=account.port,username=account.username,password_ciphertext=account.password_ciphertext,password_env=account.password_env);db.session.commit()
                    if aid not in clients:clients[aid]=connection(account_info)
                    before,after=set_seen(clients[aid],info,True)
                    message=MailMessage.query.filter_by(id=mid,mailbox_account_id=aid).one();message.flags=after
                    was_seen='\\Seen' in before.split()
                    record=db.session.get(PickupNotice,(owner,mid));record.state='already_read' if was_seen else 'marked';record.marked_at=now();record.before_flags=before;record.after_flags=after
                    db.session.add(AuditEvent(user_id=owner,event_type='pickup_notice_read_confirmed'));db.session.commit();result['already_read' if was_seen else 'marked']+=1
                except Exception as exc:
                    db.session.rollback();record=db.session.get(PickupNotice,(owner,mid));record.state='review';record.error_code=str(exc)[:100] if isinstance(exc,ValueError) else type(exc).__name__;details=json.loads(record.data_json or '{}');details['review_rule_version']=rule.version;record.data_json=json.dumps(details,ensure_ascii=False);db.session.commit();result['review']+=1
            execution=db.session.get(RuleExecution,execution_id);execution.state='review' if result['review'] else 'done';execution.finished_at=now();execution.result_json=json.dumps(result);db.session.commit()
        except Exception:
            db.session.rollback();execution=db.session.get(RuleExecution,execution_id);execution.state='failed';execution.finished_at=now();execution.result_json=json.dumps(dict(**result,error_code='pickup_notice_processing_failed'));db.session.commit();raise
        finally:
            for client in clients.values():
                try:client.logout()
                except Exception:pass
        for k,v in result.items():total[k]+=v
    return total
