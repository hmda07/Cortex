"""Group owned follow-ups by the requested contact without inventing an executor."""
import re,hashlib,unicodedata
from email.utils import getaddresses

def normal(value):
    return ' '.join(''.join(c for c in unicodedata.normalize('NFKD',str(value or '').casefold()) if not unicodedata.combining(c)).split())

def label(value):
    value=' '.join(str(value or '').split())
    name=next((n for n,a in getaddresses([value]) if n and '@' in a),'')
    value=name or value
    if '|' in value:
        left,right=[p.strip() for p in value.split('|',1)]
        value=right if (len(left.split())<=1 or re.search(r'\b(banco|brokers|seguros|lda|ltd)\b',normal(left))) and len(right.split())>=2 else left
    value=re.split(r'\s+[—–]\s+|\s*/\s*|;',value,1)[0].strip(' ,\"\'')
    value=re.sub(r'^(?:dr\.?|dra\.?|sr\.?|sra\.?|eng\.?)\s+','',value,flags=re.I)
    if not value or normal(value) in ('por confirmar','nao identificado','nao identificada','responsavel por confirmar','resposta / execucao','nao disponivel','nao','servico','grupo','vendedor indicado','por identificar'):return 'Por identificar'
    return value[:120]

def addresses(value):
    return [(label(name) if name else address,address.casefold()) for name,address in getaddresses([str(value or '')]) if '@' in address]

def key(value):return hashlib.sha256(normal(value).encode()).hexdigest()[:16]

def actor(raw,source,own,registry=None):
    own={email.casefold() for email in own};registry=registry or {};text=label(raw)
    own_names={normal(registry.get(email,'')) for email in own}
    own_first={name.split()[0] for name in own_names if name}
    if normal(text) in own_names or normal(text) in own_first or normal(raw) in own or any(email in own for name,email in addresses(raw)):text='Por identificar'
    # A list of copied participants is not proof of a single requested executor.
    if len(addresses(raw))!=1 and (',' in text or re.search(r'\s+(?:e|and)\s+',text,flags=re.I)):return dict(key=key('unknown'),name='Por identificar',email='',confirmed=False)
    people=[]
    if source:
        people=addresses(source.sender)+addresses(source.recipients)
    people=[(registry.get(email,name),email) for name,email in people if email not in own]
    # An explicit name may be expanded only by an unambiguous participant of this case.
    exact=[p for p in people if normal(p[0])==normal(text) or p[1]==normal(raw)]
    partial=[p for p in people if len(text.split())==1 and normal(p[0]).split()[:1]==[normal(text)]]
    matched={email:name for name,email in (exact or partial)}
    raw_addresses=addresses(raw) if text!='Por identificar' else []
    if raw_addresses:matched.update({email:registry.get(email,name) for name,email in raw_addresses if email not in own})
    if not matched and len(text.split())>=2:
        known={email:name for email,name in registry.items() if email not in own and normal(name)==normal(text)}
        if len(known)==1:matched=known
    outgoing=bool(source and own & {a for n,a in addresses(source.sender)})
    recipients={email:registry.get(email,name) for name,email in addresses(source.recipients if source else '') if email not in own}
    generic=text=='Por identificar' or bool(re.search(r'\b(banco|equipa|operacoes|financeiro|seguros|brokers|hotel|bookings|lda|ltd)\b',normal(text))) or normal(text) in {normal(n) for n in own}
    if not matched and generic and outgoing and len(recipients)==1:matched=recipients
    if len(matched)==1:
        email,name=next(iter(matched.items()));return dict(key=key(email),name=name,email=email,confirmed=True)
    if len(matched)>1:return dict(key=key('unknown'),name='Por identificar',email='',confirmed=False)
    if text=='Por identificar':return dict(key=key('unknown'),name=text,email='',confirmed=False)
    return dict(key=key('name:'+normal(text)),name=text,email='',confirmed=len(text.split())>=2 and not generic)

def registry_for(rows,own):
    result={}
    for row in rows:
        source=row[2]
        if not source:continue
        for name,email in addresses(source.sender)+addresses(source.recipients):
            if name!=email and len(name)>len(result.get(email,'')):result[email]=name
    return result

def contact_registry(user_id):
    from sqlalchemy import select
    from cortex.extensions import db
    from cortex.models import FollowUp,MailMessage,MailboxAccount
    result={}
    sources=(db.session.query(MailMessage.sender,MailMessage.recipients).join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id)
        .filter(MailboxAccount.user_id==user_id,MailMessage.id.in_(select(FollowUp.source_message_id).where(FollowUp.user_id==user_id))).all())
    for row in sources:
        for name,email in addresses(row.sender)+addresses(row.recipients):
            if name!=email and len(name)>len(result.get(email,'')):result[email]=name
    return result

def group_cards(cards):
    """The same person-first hierarchy is used in both email alternatives."""
    groups={}
    for card in cards:
        name=label(card.get('Responsável',''));ident=normal(name)
        group=groups.setdefault(ident,dict(name=name,cards=[]));group['cards'].append(card)
    return sorted(groups.values(),key=lambda g:(g['name']=='Por identificar',normal(g['name'])))

def progress(user_id,item_id,contact,source):
    from sqlalchemy import and_,or_,func
    from cortex.extensions import db
    from cortex.models import MailMessage,MailboxAccount
    from cortex.cases import case_sources
    from cortex.day_services import aware,ZONE
    accounts=MailboxAccount.query.filter_by(user_id=user_id).all()
    own={a.casefold() for account in accounts for n,a in getaddresses([account.email_address or '',account.username or '']) if '@' in a}
    output=dict(requested_at=None,last_request_at=None,last_response_at=None,response_state='Estado da resposta por confirmar',request_confirmed=False)
    if not contact['confirmed']:return output
    sources=case_sources(user_id,item_id)
    if not sources:return output
    conditions=[MailMessage.id.in_([s.id for s in sources])]
    for s in sources:
        if s.message_id:conditions.append(or_(MailMessage.in_reply_to==s.message_id,MailMessage.references.contains(s.message_id,autoescape=True)))
        refs=re.findall(r'<[^<>\s]+>',(s.in_reply_to or '')+' '+(s.references or ''))
        if refs:conditions.append(MailMessage.message_id.in_(refs))
    needle=contact['email'] or contact['name']
    needle='%'+needle.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
    target=or_(MailMessage.sender.ilike(needle,escape='\\'),MailMessage.recipients.ilike(needle,escape='\\'))
    rows=(db.session.query(MailMessage.id,MailMessage.sender,MailMessage.recipients,MailMessage.subject,MailMessage.sent_at,MailMessage.created_at,func.substr(MailMessage.body_text,1,2200).label('text'))
        .join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id).filter(MailboxAccount.user_id==user_id,or_(*conditions),target)
        .order_by(MailMessage.sent_at.desc(),MailMessage.id.desc()).limit(40).all())
    requests=[];responses=[]
    def matches(value):
        return any(email==contact['email'] if contact['email'] else normal(name)==normal(contact['name']) for name,email in addresses(value))
    for m in rows:
        stamp=aware(m.sent_at or m.created_at)
        sender={email for name,email in addresses(m.sender)}
        # Read receipts, delivery reports and automatic absences are not a substantive response.
        automatic=bool(re.match(r'(?i)^(?:read:|lid[oa]:|le[ií]d[oa]:|entregue:|delivered:|delivery status notification|undeliverable:|n[aã]o entregue:|resposta autom[aá]tica|automatic reply|out of office)',m.subject or ''))
        if matches(m.sender) and not automatic:responses.append(stamp)
        head=re.split(r'(?im)^\s*(?:De:|From:|-----.*Original|Em .{10,100}escreveu:)',m.text or '')[0]
        request_words=bool(re.search(r'(?i)\b(podes|podem|solicito|solicitamos|por favor|aguardo|aguardamos|ponto de situa[çc][aã]o|previs[aã]o|agrade[çc]o.{0,35}(?:confirm|inform|envi))\b',head))
        original=bool(source and m.id==source.id)
        if sender & own and matches(m.recipients) and (request_words or original):requests.append(stamp)
    if requests:
        stamp=aware(source.sent_at or source.created_at) if source else None
        if stamp:
            if own & {email for name,email in addresses(source.sender)}:requests=[d for d in requests if d>=stamp] or requests
            else:
                earlier=[d for d in requests if d<=stamp]
                if earlier:requests=[d for d in requests if d>=max(earlier)]
        first=min(requests);last=max(requests);response=max(responses) if responses else None
        output.update(requested_at=first.astimezone(ZONE).date(),last_request_at=last.astimezone(ZONE).date(),request_confirmed=True)
        if response:output['last_response_at']=response.astimezone(ZONE).date()
        if response and response>=last:output['response_state']='Resposta recebida · desfecho por confirmar'
        elif len(rows)<40:output['response_state']='Sem resposta identificada ao último pedido'
    elif responses:
        output.update(last_response_at=max(responses).astimezone(ZONE).date(),response_state='Mensagem recebida · desfecho por confirmar')
    return output

def organise(user_id,cards,rows,expanded,page,person_filter=''):
    from cortex.models import MailboxAccount
    from cortex.day_services import local_day
    accounts=MailboxAccount.query.filter_by(user_id=user_id).all()
    own={a.casefold() for account in accounts for n,a in getaddresses([account.email_address or '',account.username or '']) if '@' in a}
    company_names={normal(account.label) for account in accounts}
    registry=contact_registry(user_id)
    for email,name in registry_for(rows,own).items():
        if len(name)>len(registry.get(email,'')):registry[email]=name
    by_id={row[0].id:row for row in rows};groups={}
    for card in cards:
        row=by_id[card['id']]
        raw=(row[4].responsible if row[4] and row[4].human else '') or (row[1].responsible if row[1] else '') or card.get('who') or (row[4].responsible if row[4] else '')
        if normal(raw) in company_names:raw=''
        contact=actor(raw,row[2],own,registry)
        group=groups.setdefault(contact['key'],dict(key=contact['key'],name=contact['name'],cards=[],current=0))
        card['person']=contact;group['cards'].append(card)
        if not card.get('_later'):group['current']+=1
    all_groups=sorted(groups.values(),key=lambda g:(g['name']=='Por identificar',not g['current'],min((c['_priority'] for c in g['cards']),default=0),g['name'].casefold()))
    options=[dict(key=g['key'],name=g['name'],total=len(g['cards'])) for g in sorted(all_groups,key=lambda g:normal(g['name']))]
    if person_filter:all_groups=[g for g in all_groups if g['key']==person_filter]
    case_total=sum(len(g['cards']) for g in all_groups)
    total_people=len(all_groups);offset=(page-1)*20 if expanded else 0
    selected=all_groups[offset:offset+(20 if expanded else 4)]
    for group in selected:
        all_cards=group['cards'];visible=all_cards if person_filter else all_cards[:2]
        group.update(total=len(all_cards),more=len(all_cards)>len(visible),cards=visible)
        for c in visible:
            row=by_id[c['id']];c['progress']=progress(user_id,c['id'],c['person'],row[2])
            p=c['progress'];c['hint']=('Pedido de '+p['requested_at'].strftime('%d/%m') if p['requested_at'] else 'Data do pedido por confirmar')
            c['reason']=p['response_state']
            c['reply_hint']='Última resposta: '+p['last_response_at'].strftime('%d/%m') if p['last_response_at'] else ''
            if c.get('review_on'):c['hint']+=' · rever '+c['review_on'].strftime('%d/%m')
            if c.get('_later'):c['reason']+=' · controlo futuro'
    return dict(groups=selected,people_options=options,people_total=total_people,rows=[c for g in selected for c in g['cards']],total=case_total,
                more=not person_filter and (total_people>len(selected) or any(g['more'] for g in selected)),
                previous=expanded and page>1,next=expanded and offset+20<total_people)

def email_progress(card,user_id):
    """Read-only metadata for an existing, owned case. No new tasks or AI calls."""
    from cortex.models import FollowUp,MailMessage,MailboxAccount
    from cortex.attention import AttentionPlan
    from cortex.cases import root_id
    match=re.fullmatch(r'#(\d+)',card.get('Caso Cortex',''))
    if not match:return card
    item=FollowUp.query.filter_by(user_id=user_id,id=root_id(user_id,int(match[1]))).first()
    if not item:return card
    accounts=MailboxAccount.query.filter_by(user_id=user_id).all()
    source=MailMessage.query.filter(MailMessage.id==item.source_message_id,MailMessage.mailbox_account_id.in_([a.id for a in accounts])).first() if item.source_message_id else None
    own={a.casefold() for account in accounts for n,a in getaddresses([account.email_address or '',account.username or '']) if '@' in a}
    plan=AttentionPlan.query.filter_by(user_id=user_id,follow_up_id=item.id).first()
    raw=plan.responsible if plan and plan.human and plan.responsible else card.get('Responsável','')
    contact=actor(raw,source,own,contact_registry(user_id))
    info=progress(user_id,item.id,contact,source)
    result=dict(card);result['Responsável']=contact['name']
    if info['requested_at']:result['Pedido em']=info['requested_at'].strftime('%d/%m/%Y')
    if info['last_request_at'] and info['last_request_at']!=info['requested_at']:result['Último seguimento']=info['last_request_at'].strftime('%d/%m/%Y')
    if info['last_response_at']:result['Última resposta']=info['last_response_at'].strftime('%d/%m/%Y')
    result['Estado de resposta']=info['response_state']
    return result


def summary(user_id,cards,rows):
    """Small actionable selection, never fill with arbitrary old waiting cases."""
    from cortex.day_services import local_day
    from datetime import timedelta
    from cortex.models import MailboxAccount
    today=local_day();by_id={row[0].id:row for row in rows}
    own={a.casefold() for account in MailboxAccount.query.filter_by(user_id=user_id).all() for n,a in getaddresses([account.email_address or '',account.username or '']) if '@' in a}
    registry=contact_registry(user_id);eligible=[]
    for c in cards:
        if c.get('_later'):continue
        item,review,source,account,plan=by_id[c['id']]
        high=item.priority=='high'
        control=bool(c.get('review_on') and c['review_on']<=today)
        deadline=bool(c.get('due') and today<=c['due']<=today+timedelta(days=3))
        if not (c.get('proposal') or high or control or deadline):continue
        c=dict(c)
        c['_summary_rank']=(not c.get('proposal'),not high,not deadline,not control,c['_priority'],-c['_stamp'].timestamp())
        c['summary_reason']=c['reason'] if c.get('proposal') and c.get('reason') else ('Prioridade alta registada.' if high else 'Prazo próximo registado.' if deadline else 'Data de controlo atingida; verificar o desfecho.')
        eligible.append(c)
    selected=sorted(eligible,key=lambda c:c['_summary_rank'])[:3]
    for c in selected:
        row=by_id[c['id']]
        raw=(row[4].responsible if row[4] and row[4].human else '') or (row[1].responsible if row[1] else '') or c.get('who')
        contact=actor(raw,row[2],own,registry);p=progress(user_id,c['id'],contact,row[2])
        c['person']=contact;c['progress']=p
        c['hint']=contact['name']+(' · pedido de '+p['requested_at'].strftime('%d/%m') if p['requested_at'] else '')
        c['reply_hint']='Última resposta: '+p['last_response_at'].strftime('%d/%m') if p['last_response_at'] else ''
        c['reason']=c['summary_reason']+' '+p['response_state']
    return dict(rows=selected,total=len(cards),relevant=len(eligible),more=True)

def briefing_focus(body):
    """The live waiting summary replaces the saved waiting list on prepare-day."""
    lines=[];skip_level=None
    for line in str(body or '').splitlines():
        heading=re.match(r'^\s*(#{1,6})\s+(.+)',line)
        if heading:
            level=len(heading[1]);title=normal(heading[2].replace('**',''))
            if skip_level is not None and level<=skip_level:skip_level=None
            if title in ('a aguardar','pedidos e acompanhamentos','rever e acompanhar','aguardar respostas'):
                skip_level=level
        if skip_level is None:lines.append(line)
    return '\n'.join(lines)
