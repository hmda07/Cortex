"""Read-only, incremental IMAP synchronisation for a single mailbox account."""

from datetime import datetime,timezone
from email import message_from_bytes
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
import imaplib
import ssl
import sqlite3
from types import SimpleNamespace
from datetime import timedelta
from sqlalchemy import event,or_
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

@event.listens_for(Engine,'connect')
def _mail_sqlite_wait(connection,record):
    if isinstance(connection,sqlite3.Connection):connection.execute('PRAGMA busy_timeout=30000')
import os
import re

from cortex.credentials import account_password
from cortex.extensions import db
from cortex.models import MailAttachment, MailboxFolder, MailboxSyncState, MailMessage

SYNC_BATCH_SIZE = 100


def _text(value):
    if value is None:
        return None
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _date(value):
    if not value:
        return None
    try:
        result = parsedate_to_datetime(value)
        return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        return None


def _body(message):
    plain, html = [], []
    for part in message.walk():
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        try:
            content = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            content = payload.decode("utf-8", errors="replace")
        (html if part.get_content_type() == "text/html" else plain).append(content)
    return "\n".join(plain) or None, "\n".join(html) or None


def _folder_details(item):
    line = item.decode("utf-8", errors="replace") if isinstance(item, bytes) else item
    match = re.search(r'\((?P<flags>[^)]*)\)\s+"(?P<delimiter>[^"]*)"\s+(?P<name>.+)$', line)
    if not match:
        return None
    flags = match.group("flags")
    name = match.group("name").strip('"')
    special = next((flag[1:].lower() for flag in flags.split() if flag.lower() in {"\\sent", "\\drafts", "\\trash", "\\junk", "\\archive", "\\all", "\\flagged", "\\important"}), None)
    return name, match.group("delimiter") or None, special, "\\Noselect" not in flags


MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024


def _sync_attachments(message, record):
    """Store attachment metadata and safe text extracts outside the public web root."""
    stored = 0
    for part in message.walk():
        filename = _text(part.get_filename())
        if not filename:
            continue
        payload = part.get_payload(decode=True) or b""
        digest = __import__("hashlib").sha256(payload).hexdigest()
        attachment = MailAttachment.query.filter_by(mail_message_id=record.id, sha256=digest).first()
        if attachment:
            continue
        content_type = part.get_content_type() or "application/octet-stream"
        storage_key = f"attachments/{record.mailbox_account_id}/{record.id}/{digest}"
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data"))
        path = os.path.join(base_dir, storage_key)
        status, extracted = "queued", None
        if len(payload) > MAX_ATTACHMENT_BYTES:
            status = "skipped_size"
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as output:
                output.write(payload)
        db.session.add(MailAttachment(mail_message_id=record.id, filename=filename[:998], content_type=content_type[:255], size_bytes=len(payload), sha256=digest, storage_key=storage_key, extracted_text=extracted, extraction_status=status))
        stored += 1
    return stored


def sync_account(account):
    """Discover all folders and import the next safe batch from each selectable folder."""
    imported = 0
    folders_seen = 0
    password = account_password(account)
    account=SimpleNamespace(id=account.id,user_id=account.user_id,host=account.host,port=account.port,username=account.username)
    db.session.commit()
    with imaplib.IMAP4_SSL(account.host, account.port,ssl_context=ssl.create_default_context(),timeout=20) as client:
        client.login(account.username, password)
        status, listed = client.list()
        if status != "OK":
            raise RuntimeError("Unable to list mailbox folders")

        for listed_folder in listed:
            details = _folder_details(listed_folder)
            if not details:
                continue
            remote_name, delimiter, special_use, selectable = details
            folder = MailboxFolder.query.filter_by(mailbox_account_id=account.id, remote_name=remote_name).first()
            if not folder:
                folder = MailboxFolder(mailbox_account_id=account.id, remote_name=remote_name, display_name=remote_name)
                db.session.add(folder)
            folder.delimiter, folder.special_use, folder.is_selectable = delimiter, special_use, selectable
            folders_seen += 1
            db.session.commit()
            if not selectable or client.select(remote_name, readonly=True)[0] != "OK":
                continue

            state = MailboxSyncState.query.filter_by(mailbox_account_id=account.id, folder=remote_name).first()
            if not state:
                state = MailboxSyncState(mailbox_account_id=account.id, folder=remote_name, last_uid=0)
                db.session.add(state)
            db.session.commit()
            status, uid_data = client.uid("SEARCH", None, "ALL")
            if status != "OK" or not uid_data or not uid_data[0]:
                continue
            existing_uids = {row[0] for row in MailMessage.query.with_entities(MailMessage.uid).filter_by(mailbox_account_id=account.id, folder=remote_name).all()}
            db.session.commit()
            pending_uids = [item for item in reversed(uid_data[0].split()) if int(item) not in existing_uids]
            uids = list(reversed(pending_uids[:SYNC_BATCH_SIZE]))
            for raw_uid in uids:
                uid = int(raw_uid)
                status, message_data = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if status != "OK" or not message_data or not isinstance(message_data[0], tuple):
                    continue
                message = message_from_bytes(message_data[0][1])
                text, html = _body(message)
                record = MailMessage.query.filter_by(mailbox_account_id=account.id, folder=remote_name, uid=uid).first()
                if not record:
                    record = MailMessage(mailbox_account_id=account.id, folder=remote_name, uid=uid)
                    db.session.add(record)
                    imported += 1
                record.message_id = _text(message.get("Message-ID"))
                previous_analysis_input=(record.subject,record.sender,record.sent_at,record.body_text)
                record.subject = _text(message.get("Subject"))
                record.sender = _text(message.get("From"))
                record.recipients = _text(message.get("To"))
                record.cc = _text(message.get("Cc"))
                record.bcc = _text(message.get("Bcc"))
                record.in_reply_to = _text(message.get("In-Reply-To"))
                record.references = _text(message.get("References"))
                record.sent_at = _date(message.get("Date"))
                record.body_text, record.body_html = text, html
                if previous_analysis_input != (record.subject,record.sender,record.sent_at,record.body_text):
                    from cortex.learning_controls import invalidate_followup_analysis
                    invalidate_followup_analysis(record)
                    from cortex.read_pipeline import invalidate_reading
                    invalidate_reading(record)
                db.session.flush()
                if _sync_attachments(message, record):
                    from cortex.read_pipeline import invalidate_reading
                    invalidate_reading(record)
                state.last_uid = uid
                db.session.commit()
            db.session.commit()
        # Refresh personal read/unread flags over this same IMAP connection.
        # This never changes the Cortex reading queue or makes an AI call.
        refresh_account_flags(account,client=client,listed=listed,strict=False)
    from cortex.read_pipeline import enqueue_owner
    enqueue_owner(account.user_id)
    return folders_seen, imported


class MailRemotePresence(db.Model):
    __tablename__='mail_remote_presence'
    message_id=db.Column(db.Integer,db.ForeignKey('mail_messages.id'),primary_key=True)
    account_id=db.Column(db.Integer,db.ForeignKey('mailbox_accounts.id'),nullable=False,index=True)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    present=db.Column(db.Boolean,nullable=False)
    checked_at=db.Column(db.DateTime(timezone=True),nullable=False)


class MailboxFlagSync(db.Model):
    __tablename__='mailbox_flag_sync'
    account_id=db.Column(db.Integer,db.ForeignKey('mailbox_accounts.id'),primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    attempted_at=db.Column(db.DateTime(timezone=True))
    completed_at=db.Column(db.DateTime(timezone=True))
    last_success_at=db.Column(db.DateTime(timezone=True))
    state=db.Column(db.String(24),nullable=False,default='pending')
    checked=db.Column(db.Integer,nullable=False,default=0)
    changed=db.Column(db.Integer,nullable=False,default=0)


def flag_status(account):
    state=MailboxFlagSync.query.filter_by(account_id=account.id,user_id=account.user_id).first()
    from cortex.day_services import display_time
    return dict(state=state.state if state else 'pending',last_success=display_time(state.last_success_at) if state and state.last_success_at else 'Ainda sem confirmação',checked=state.checked if state else 0,changed=state.changed if state else 0)


def _refresh_selected_flags(client,account,folder):
    # Personal read state needs only two indexed searches, regardless of mailbox size.
    # Preserve every other cached flag and every Cortex analysis state.
    rows=MailMessage.query.with_entities(MailMessage.id,MailMessage.uid,MailMessage.flags).filter_by(mailbox_account_id=account.id,folder=folder).all()
    indexed={p.message_id:p.present for p in db.session.query(MailRemotePresence.message_id,MailRemotePresence.present).join(MailMessage,MailMessage.id==MailRemotePresence.message_id).filter(MailRemotePresence.user_id==account.user_id,MailRemotePresence.account_id==account.id,MailMessage.folder==folder).all()}
    db.session.commit()
    if not rows:return 0,0,False
    status,data=client.uid('SEARCH',None,'ALL')
    if status!='OK':return 0,0,True
    present={int(uid) for block in data or [] if isinstance(block,bytes) for uid in block.split() if uid.isdigit()}
    status,data=client.uid('SEARCH',None,'SEEN')
    if status!='OK':return 0,0,True
    seen={int(uid) for block in data or [] if isinstance(block,bytes) for uid in block.split() if uid.isdigit()}
    updates=[];checked=0;stamp=datetime.now(timezone.utc)
    new_presence=[];old_presence=[]
    for row in rows:
        presence=dict(message_id=row.id,account_id=account.id,user_id=account.user_id,present=row.uid in present,checked_at=stamp)
        if row.id not in indexed:new_presence.append(presence)
        elif indexed[row.id]!=presence['present']:old_presence.append(presence)
        if row.uid not in present:continue
        checked+=1;is_seen=row.uid in seen;old=(row.flags or '').split()
        if row.flags is not None and ('\\Seen' in old)==is_seen:continue
        flags=[value for value in old if value!='\\Seen']
        if is_seen:flags.append('\\Seen')
        updates.append(dict(id=row.id,flags=' '.join(flags)))
    for start in range(0,len(updates),500):
        db.session.bulk_update_mappings(MailMessage,updates[start:start+500]);db.session.commit()
    # Short idempotent writes let memory and UI updates use the database between batches.
    from sqlalchemy.dialects.sqlite import insert
    presence=new_presence+old_presence
    for start in range(0,len(presence),100):
        values=presence[start:start+100]
        statement=insert(MailRemotePresence).values(values)
        statement=statement.on_conflict_do_update(index_elements=['message_id'],set_={name:getattr(statement.excluded,name) for name in ('account_id','user_id','present','checked_at')})
        db.session.execute(statement);db.session.commit()
    return checked,len(updates),False


def refresh_account_flags(account,client=None,listed=None,strict=True):
    """Mirror read state without holding database locks during IMAP calls."""
    from cortex.models import MailboxAccount
    if not MailboxAccount.query.filter_by(id=account.id,user_id=account.user_id,is_active=True).first():raise ValueError('Conta de correio indisponível.')
    own_connection=client is None
    password=account_password(account) if own_connection else None
    info=SimpleNamespace(id=account.id,user_id=account.user_id,host=account.host,port=account.port,username=account.username)
    folders={row[0] for row in db.session.query(MailMessage.folder).filter_by(mailbox_account_id=info.id).distinct().all()}
    state=MailboxFlagSync.query.filter_by(account_id=info.id,user_id=info.user_id).first()
    if state is None:
        db.session.add(MailboxFlagSync(account_id=info.id,user_id=info.user_id))
        try:db.session.commit()
        except IntegrityError:db.session.rollback()
    db.session.commit()
    stamp=datetime.now(timezone.utc);checked=changed=0;failed=False;claimed=False
    try:
        claimed=bool(MailboxFlagSync.query.filter_by(account_id=info.id,user_id=info.user_id).filter(or_(MailboxFlagSync.state!='running',MailboxFlagSync.attempted_at.is_(None),MailboxFlagSync.attempted_at<stamp-timedelta(minutes=15))).update(dict(attempted_at=stamp,state='running'),synchronize_session=False))
        db.session.commit()
        if not claimed:
            if strict:raise RuntimeError('mail_flags_already_running')
            return 0
        if own_connection:
            client=imaplib.IMAP4_SSL(info.host,info.port,ssl_context=ssl.create_default_context(),timeout=20)
            client.login(info.username,password)
        if listed is None:
            status,listed=client.list()
            if status!='OK':raise RuntimeError('mail_flags_list_failed')
        for listed_folder in listed or []:
            details=_folder_details(listed_folder)
            if not details or not details[3] or details[0] not in folders:continue
            folder=details[0];safe='"'+folder.replace('\\','\\\\').replace('"','\\"')+'"'
            if client.select(safe,readonly=True)[0]!='OK':failed=True;continue
            count,changes,partial=_refresh_selected_flags(client,info,folder);checked+=count;changed+=changes;failed=failed or partial
        completed=datetime.now(timezone.utc)
        values=dict(state='partial' if failed else 'confirmed',checked=checked,changed=changed,completed_at=completed)
        if not failed:values['last_success_at']=completed
        MailboxFlagSync.query.filter_by(account_id=info.id,user_id=info.user_id,attempted_at=stamp).update(values,synchronize_session=False);db.session.commit()
    except Exception:
        db.session.rollback()
        if claimed:
            try:
                MailboxFlagSync.query.filter_by(account_id=info.id,user_id=info.user_id,attempted_at=stamp).update(dict(state='failed',checked=checked,changed=changed,completed_at=datetime.now(timezone.utc)),synchronize_session=False);db.session.commit()
            except Exception:db.session.rollback()
        if strict:raise
    finally:
        if own_connection and client:
            try:client.logout()
            except Exception:pass
    if failed and strict:raise RuntimeError('mail_flags_partial')
    return changed


_sync_account_implementation = sync_account


def sync_account(account):
    from cortex.day_services import sync_monitored
    owner,account_id=account.user_id,account.id
    result=sync_monitored(_sync_account_implementation, account)
    try:
        from cortex.receipt_rules import kick_receipts
        kick_receipts(owner,account_id)
    except Exception:
        db.session.rollback()
        from flask import current_app
        current_app.logger.error('Receipt rule dispatch failed; mail sync preserved')
    try:
        from cortex.business_watches import kick as kick_business_watches
        kick_business_watches(owner)
    except Exception:
        db.session.rollback()
        from flask import current_app
        current_app.logger.error('Business analysis dispatch failed; sources retained')
    return result
