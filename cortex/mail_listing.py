"""Bounded mailbox lists: headers only, owner scoped, two batched reading queries."""
from types import SimpleNamespace
from sqlalchemy import and_
from cortex.extensions import db
from cortex.models import MailMessage,MailboxAccount
from cortex.mail_sync import MailRemotePresence
from cortex.read_pipeline import _reading_rows,reading_state_view

PAGE_SIZE=50

def reading_states(user_id,ids):
    if not ids:return {}
    owned={ident for ident, in db.session.query(MailMessage.id).join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id)
        .filter(MailboxAccount.user_id==user_id,MailMessage.id.in_(ids)).all()}
    query,state=_reading_rows(user_id,active_only=False)
    values=dict(query.filter(MailMessage.id.in_(owned)).with_entities(MailMessage.id,state).all()) if owned else {}
    return {ident:(reading_state_view(values[ident]) if ident in values else
        dict(state='excluded',label='Relatório do Cortex',detail='Fora da aprendizagem para evitar analisar os próprios relatórios.') if ident in owned else
        dict(state='unavailable',label='Origem indisponível',detail='')) for ident in ids}

def mailbox_page(user_id,account_id,folder,unread_only=False,page=1):
    try:page=max(1,min(100000,int(page or 1)))
    except (ValueError,TypeError):page=1
    messages=[];has_next=False
    if folder:
        # Selecting scalar headers makes it impossible for templates to load whole bodies accidentally.
        query=db.session.query(MailMessage.id,MailMessage.mailbox_account_id,MailMessage.subject,MailMessage.sender,
            MailMessage.sent_at,MailMessage.created_at,MailMessage.flags).join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id)
        query=query.filter(MailboxAccount.user_id==user_id,MailboxAccount.is_active.is_(True),MailMessage.mailbox_account_id==account_id,MailMessage.folder==folder)
        absent=db.session.query(MailRemotePresence.message_id).filter(MailRemotePresence.user_id==user_id,
            MailRemotePresence.account_id==account_id,MailRemotePresence.message_id==MailMessage.id,MailRemotePresence.present.is_(False)).exists()
        query=query.filter(~absent)
        if unread_only:query=query.filter(MailMessage.flags.is_(None)|(~MailMessage.flags.contains('\\Seen')))
        rows=query.order_by(MailMessage.sent_at.desc(),MailMessage.id.desc()).offset((page-1)*PAGE_SIZE).limit(PAGE_SIZE+1).all()
        has_next=len(rows)>PAGE_SIZE
        messages=[SimpleNamespace(**row._asdict(),is_unread='\\Seen' not in (row.flags or '').split()) for row in rows[:PAGE_SIZE]]
    states=reading_states(user_id,[m.id for m in messages])
    return dict(messages=messages,page=page,has_next=has_next,has_previous=page>1,unread_only=unread_only,
        cortex_mail_state=lambda m:states[m.id])
