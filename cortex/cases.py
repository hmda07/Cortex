"""One actionable case; supplier requests and answers remain linked evidence."""
from datetime import timedelta
import json,re,unicodedata
from sqlalchemy import select,or_,and_
from cortex.extensions import db
from cortex.models import FollowUp,MailMessage,MailboxAccount,MailAttachment,AuditEvent
from cortex.day_models import DayItemHistory
from email.utils import getaddresses
from cortex.day_services import utcnow,aware

class OriginDisplay(db.Model):
    __tablename__='origin_display'
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),primary_key=True)
    account_id=db.Column(db.Integer,db.ForeignKey('mailbox_accounts.id'),primary_key=True)
    color=db.Column(db.String(7),nullable=False)

def origin_color(user_id,account_id):
    row=OriginDisplay.query.filter_by(user_id=user_id,account_id=account_id).first()
    return row.color if row and re.fullmatch(r'#[0-9a-fA-F]{6}',row.color) else '#64748b'

def origin_view(user_id):
    """The same owner-scoped display rules are shared by every Cortex page."""
    from markupsafe import Markup,escape
    accounts=MailboxAccount.query.filter_by(user_id=user_id).order_by(MailboxAccount.id).all()
    colors={a.id:origin_color(user_id,a.id) for a in accounts}
    by_id={a.id:a for a in accounts};source_map=None
    def color(ident):
        try:return colors.get(int(ident),'#64748b')
        except (TypeError,ValueError):return '#64748b'
    def badge(ident):
        try:account=by_id.get(int(ident))
        except (TypeError,ValueError):account=None
        if not account:return Markup('')
        return Markup('<span class="cx-origin" data-origin-id="{}" style="--origin-color:{}">{}</span>').format(account.id,color(account.id),escape(account.label))
    def heading(value):
        text=str(value or '');name=re.sub(r'^origem:\s*','',text.strip().lstrip('#').replace('**','').strip(),flags=re.I)
        found=[a for a in accounts if a.label.casefold()==name.casefold()]
        return badge(found[0].id) if len(found)==1 else escape(text)
    def memory_badge(memory):
        nonlocal source_map
        match=re.search(r'(?:^|,)scope:mailbox:(\d+)(?:,|$)',memory.tags or '')
        if match:return badge(match[1])
        match=re.match(r'(?:(?:attention-input|human-case-correction):(\d+)$|matter-input:(\d+):[A-Za-z0-9-]+$)',memory.tags or '')
        if not match:return Markup('')
        if source_map is None:
            source_map=dict(db.session.query(FollowUp.id,MailMessage.mailbox_account_id)
                .join(MailMessage,MailMessage.id==FollowUp.source_message_id)
                .join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id)
                .filter(FollowUp.user_id==user_id,MailboxAccount.user_id==user_id).all())
        return badge(source_map.get(int(match[1] or match[2])))
    return dict(cortex_origin_color=color,cortex_origin_badge=badge,cortex_origin_name=heading,cortex_origin_heading=heading,cortex_memory_origin=memory_badge)

class MatterLink(db.Model):
    __tablename__='matter_links'
    id=db.Column(db.Integer,primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    parent_id=db.Column(db.Integer,db.ForeignKey('follow_ups.id'),nullable=False,index=True)
    child_id=db.Column(db.Integer,db.ForeignKey('follow_ups.id'),nullable=False,unique=True)
    reason=db.Column(db.String(1000),nullable=False)
    created_at=db.Column(db.DateTime(timezone=True),nullable=False,default=utcnow)

class CaseEvidence(db.Model):
    __tablename__='case_evidence'
    id=db.Column(db.Integer,primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    parent_id=db.Column(db.Integer,db.ForeignKey('follow_ups.id'),nullable=False,index=True)
    message_id=db.Column(db.Integer,db.ForeignKey('mail_messages.id'),nullable=False,index=True)
    note=db.Column(db.Text,nullable=False,default='')
    created_at=db.Column(db.DateTime(timezone=True),nullable=False,default=utcnow)
    __table_args__=(db.UniqueConstraint('user_id','parent_id','message_id',name='uq_case_email'),)

def member_exists(user_id):
    return select(MatterLink.id).where(MatterLink.user_id==user_id,MatterLink.child_id==FollowUp.id).exists()

def root_id(user_id,item_id):
    row=MatterLink.query.filter_by(user_id=user_id,child_id=item_id).first()
    return row.parent_id if row else item_id

def link_matters(user_id,parent_id,child_ids,reason):
    ids=set(child_ids)|{parent_id}
    items={r.id:r for r in FollowUp.query.filter(FollowUp.user_id==user_id,FollowUp.id.in_(ids)).all()}
    if len(items)!=len(ids) or parent_id in child_ids:raise ValueError('Assuntos inválidos.')
    if root_id(user_id,parent_id)!=parent_id:raise ValueError('Escolhe o assunto principal.')
    for child in child_ids:
        if MatterLink.query.filter_by(user_id=user_id,parent_id=child).first():raise ValueError('O componente já tem outros assuntos associados.')
        old=MatterLink.query.filter_by(child_id=child).first()
        if old:
            if old.user_id!=user_id or old.parent_id!=parent_id:raise ValueError('Componente já associado.')
            continue
        db.session.add(MatterLink(user_id=user_id,parent_id=parent_id,child_id=child,reason=reason[:1000]))
        db.session.add(DayItemHistory(user_id=user_id,follow_up_id=child,before_json=json.dumps({'state':items[child].status}),
            after_json=json.dumps({'state':'case_component','parent_id':parent_id,'note':reason},ensure_ascii=False)))
    db.session.add(AuditEvent(user_id=user_id,event_type='case_members_linked'));db.session.flush()

def add_evidence(user_id,parent_id,message_id,note):
    parent=FollowUp.query.filter_by(user_id=user_id,id=parent_id).first()
    message=MailMessage.query.join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id).filter(MailMessage.id==message_id,MailboxAccount.user_id==user_id).first()
    if not parent or not message:raise ValueError('Origem inválida.')
    if not CaseEvidence.query.filter_by(user_id=user_id,parent_id=parent_id,message_id=message_id).first():
        db.session.add(CaseEvidence(user_id=user_id,parent_id=parent_id,message_id=message_id,note=note[:5000]))

def case_data(user_id,parent_id):
    children=(db.session.query(FollowUp,MailMessage,MailboxAccount).join(MatterLink,and_(MatterLink.child_id==FollowUp.id,MatterLink.user_id==user_id))
        .outerjoin(MailMessage,and_(MailMessage.id==FollowUp.source_message_id,MailMessage.mailbox_account_id.in_(select(MailboxAccount.id).where(MailboxAccount.user_id==user_id)))).outerjoin(MailboxAccount,and_(MailboxAccount.id==MailMessage.mailbox_account_id,MailboxAccount.user_id==user_id))
        .filter(MatterLink.parent_id==parent_id,FollowUp.user_id==user_id).all())
    evidence=(db.session.query(CaseEvidence,MailMessage,MailboxAccount).join(MailMessage,MailMessage.id==CaseEvidence.message_id)
        .join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id).filter(CaseEvidence.user_id==user_id,CaseEvidence.parent_id.in_({parent_id}|{r.child_id for r in MatterLink.query.filter_by(user_id=user_id,parent_id=parent_id).all()}),MailboxAccount.user_id==user_id)
        .order_by(MailMessage.sent_at.desc()).all())
    responses={}
    for item,original,origin in children:
        if not original or not origin:continue
        own={a.casefold() for _,a in getaddresses([origin.email_address or '',origin.username or ''])}
        recipients={a.casefold().split('@')[-1] for _,a in getaddresses([original.recipients or '']) if '@' in a}
        found=[]
        for record,source,account in evidence:
            sender={a.casefold() for _,a in getaddresses([source.sender or ''])}
            if sender & own:continue
            chain=bool(original.message_id and original.message_id in ((source.in_reply_to or '')+' '+(source.references or '')))
            same_domain=bool(recipients & {a.split('@')[-1] for a in sender if '@' in a})
            if chain or same_domain:found.append((record,source,account))
        if found:responses[item.id]=found
    return dict(children=children,evidence=evidence,responses=responses)

def apply_case_update(user_id,parent_id,message,update,digest):
    """Only new explicit evidence may advance a confirmed phase; never revive a closed case."""
    if not update:return
    from datetime import date
    from cortex.attention import AttentionPlan,save_plan,plan_data
    from cortex.day_services import local_day
    parent=FollowUp.query.filter_by(user_id=user_id,id=parent_id).one()
    plan=AttentionPlan.query.filter_by(user_id=user_id,follow_up_id=parent_id).first()
    stamp=aware(message.sent_at or message.created_at)
    if parent.status=='completed' or stamp>utcnow()+timedelta(minutes=10) or plan and stamp<=aware(plan.updated_at):return
    event='case_phase_'+digest[:40]
    if AuditEvent.query.filter_by(user_id=user_id,event_type=event).first():return
    try:day=date.fromisoformat(str(update.get('review_on')))
    except (ValueError,TypeError):day=local_day()
    if not local_day()<=day<=local_day()+timedelta(days=366):day=local_day()
    before=dict(title=parent.title,plan=plan_data(plan))
    reason='Atualização proposta pelo Cortex a partir do email #'+str(message.id)+': '+update['next_step']+' | Evidência: '+update['evidence']
    # A newer explicit event satisfies the waiting condition; preserve the old human plan in history.
    if plan and plan.human:
        db.session.add(DayItemHistory(user_id=user_id,follow_up_id=parent_id,before_json=json.dumps(before,ensure_ascii=False,default=str),after_json=json.dumps(dict(state='phase_for_review',note=reason),ensure_ascii=False)))
        db.session.add(AuditEvent(user_id=user_id,event_type=event))
        return
    save_plan(user_id,parent_id,update['kind'],day,condition='Verificar esta nova evidência e confirmar o próximo passo.',reason=reason,human=False,commit=False)
    parent.title=update['next_step'][:180]
    db.session.add(DayItemHistory(user_id=user_id,follow_up_id=parent_id,before_json=json.dumps(before,ensure_ascii=False,default=str),after_json=json.dumps(dict(state='phase_proposed',title=parent.title,note=reason),ensure_ascii=False)))
    db.session.add(AuditEvent(user_id=user_id,event_type=event))

def _words(text):
    text=''.join(c for c in unicodedata.normalize('NFKD',text.casefold()) if not unicodedata.combining(c))
    return set(re.findall(r'[a-z0-9][a-z0-9./-]{3,}',text))

def _message_refs(message):
    return set(re.findall(r'<[^<>\s]+>',(message.in_reply_to or '')+' '+(message.references or '')))


def case_sources(user_id,parent_id):
    ids={parent_id}|{r.child_id for r in MatterLink.query.filter_by(user_id=user_id,parent_id=parent_id).all()}
    message_ids={r.source_message_id for r in FollowUp.query.filter(FollowUp.user_id==user_id,FollowUp.id.in_(ids)).all() if r.source_message_id}
    message_ids.update(r.message_id for r in CaseEvidence.query.filter(CaseEvidence.user_id==user_id,CaseEvidence.parent_id.in_(ids)).all())
    return MailMessage.query.join(MailboxAccount).filter(MailboxAccount.user_id==user_id,MailMessage.id.in_(message_ids)).all() if message_ids else []


def related_messages(user_id,parent_id,limit=20):
    """Check the entire owned case, including replies to supplier/component evidence."""
    sources=case_sources(user_id,parent_id)
    if not sources:return []
    conditions=[MailMessage.id.in_([m.id for m in sources])]
    for m in sources:
        if m.message_id:
            conditions.append(and_(MailMessage.mailbox_account_id==m.mailbox_account_id,
                or_(MailMessage.in_reply_to==m.message_id,MailMessage.references.contains(m.message_id,autoescape=True))))
    rows=MailMessage.query.join(MailboxAccount).filter(MailboxAccount.user_id==user_id,or_(*conditions)).order_by(MailMessage.sent_at.desc(),MailMessage.id.desc()).limit(limit).all()
    return [dict(id=m.id,sender=m.sender,date=str(m.sent_at or m.created_at),excerpt=(m.body_text or '')[:1800],
        received_at=str(m.created_at),scope='Fonte relacionada; verificar o ponto concreto antes de concluir ou cobrar.') for m in rows]


def case_candidates(user_id,message):
    """Exact thread retrieval comes first; no age/word gate may lose a brief reply."""
    from cortex.attention import AttentionPlan
    from cortex.day_models import DayItemReview
    account=MailboxAccount.query.filter_by(user_id=user_id,id=message.mailbox_account_id).first()
    if not account:return []
    refs=_message_refs(message)
    linked_sources=MailMessage.query.join(MailboxAccount).filter(MailboxAccount.user_id==user_id,
        MailMessage.mailbox_account_id==message.mailbox_account_id,
        or_(MailMessage.message_id.in_(refs),MailMessage.id==message.id)).all()
    source_ids={m.id for m in linked_sources}
    thread_ids={root_id(user_id,r.id) for r in FollowUp.query.filter(FollowUp.user_id==user_id,FollowUp.source_message_id.in_(source_ids)).all()}
    thread_ids.update(r.parent_id for r in CaseEvidence.query.filter(CaseEvidence.user_id==user_id,CaseEvidence.message_id.in_(source_ids)).all())
    words=_words((message.subject or '')+' '+(message.body_text or '')[:6000])
    useful=sorted([w for w in words if any(c.isdigit() for c in w) or len(w)>7])[:40]
    conditions=[FollowUp.id.in_(thread_ids)]
    conditions.extend(or_(FollowUp.title.contains(w,autoescape=True),FollowUp.details.contains(w,autoescape=True)) for w in useful)
    query=FollowUp.query.filter(FollowUp.user_id==user_id,~member_exists(user_id),or_(*conditions))
    results=[]
    # Thread candidates cannot be displaced by recently edited, unrelated metadata.
    rows=query.order_by(FollowUp.id.in_(thread_ids).desc(),FollowUp.updated_at.desc()).limit(100).all()
    generic={'aguardar','aguardo','resposta','proposta','cliente','fornecedor','pedido','preco','cotacao','confirmacao','confirmar','envio','enviado','fornecimento','pagamento','entrega','unidades','seguimento','assunto','informacao','analise','processo','novembro','outubro','fevereiro','setembro','dezembro','segunda','terca','quarta','quinta','sexta','precisa','necessario','solicitou','responder','atualizacao'}
    for item in rows:
        sources=case_sources(user_id,item.id)
        same_origin=any(m.mailbox_account_id==message.mailbox_account_id for m in sources)
        if not same_origin:continue
        common=words&_words(item.title+' '+(item.details or '')+' '+' '.join(m.subject or '' for m in sources))
        anchors=sorted(w for w in common if any(c.isdigit() for c in w) and any(c.isalpha() for c in w))
        semantic=sorted(w for w in common if w not in generic and len(w)>=5 and any(c.isalpha() for c in w))
        if not anchors and len(semantic)>=3:anchors=semantic[:6]
        chain=item.id in thread_ids
        if not chain and not anchors:continue
        plan=AttentionPlan.query.filter_by(user_id=user_id,follow_up_id=item.id).first()
        review=DayItemReview.query.filter_by(user_id=user_id,follow_up_id=item.id).first()
        results.append(dict(id=item.id,title=item.title,context=(item.details or '')[:1200],state=item.status,
            human_update=review.note if review else '',confirmed_plan=plan.reason if plan and plan.human else '',
            anchors=anchors,thread=chain,related_sources=[dict(id=m.id,subject=m.subject,date=str(m.sent_at)) for m in sources[-8:]]))
    return results[:12]


def match_candidate(candidate_id,confidence,candidates):
    try:ident=int(candidate_id);confidence=float(confidence)
    except (TypeError,ValueError):return None
    row=next((r for r in candidates if r['id']==ident),None)
    return ident if row and (row['thread'] or row['anchors']) and .97<=confidence<=1 else None


def case_history(user_id,parent_id):
    """The original records stay immutable; their updates share one case timeline."""
    ids={parent_id}|{r.child_id for r in MatterLink.query.filter_by(user_id=user_id,parent_id=parent_id).all()}
    owned={f.id:f for f in FollowUp.query.filter(FollowUp.user_id==user_id,FollowUp.id.in_(ids)).all()}
    records=DayItemHistory.query.filter(DayItemHistory.user_id==user_id,DayItemHistory.follow_up_id.in_(owned)).order_by(DayItemHistory.created_at.desc(),DayItemHistory.id.desc()).all()
    result=[]
    for h in records:
        try:before,after=json.loads(h.before_json),json.loads(h.after_json)
        except (ValueError,TypeError):before,after={},{}
        result.append(dict(at=h.created_at,before=before,after=after,source_item_id=h.follow_up_id,source_title=owned[h.follow_up_id].title,component=h.follow_up_id!=parent_id))
    return result


def known_case_for_source(user_id,message):
    """Reuse an explicitly unified case when this exact email is already owned evidence.

    A shared subject, company or thread alone cannot close or absorb another obligation.
    Multi-topic sources with more than one case deliberately remain ambiguous.
    """
    if not MailboxAccount.query.filter_by(user_id=user_id,id=message.mailbox_account_id).first():return None
    ids={root_id(user_id,f.id) for f in FollowUp.query.filter_by(user_id=user_id,source_message_id=message.id).all()}
    ids.update(root_id(user_id,r.parent_id) for r in CaseEvidence.query.filter_by(user_id=user_id,message_id=message.id).all())
    if len(ids)!=1:return None
    parent=ids.pop()
    if not FollowUp.query.filter_by(user_id=user_id,id=parent).first():return None
    return parent if MatterLink.query.filter_by(user_id=user_id,parent_id=parent).first() else None
