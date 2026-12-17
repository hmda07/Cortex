from datetime import datetime, timezone

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash
from cortex.extensions import db, login_manager


class User(UserMixin, db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class AuditEvent(db.Model):
    __tablename__ = "audit_events"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    event_type = db.Column(db.String(80), nullable=False, index=True)
    ip_address = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class Memory(db.Model):
    __tablename__ = "memories"
    is_archived = db.Column(db.Boolean, nullable=False, default=False, server_default="0")
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    title = db.Column(db.String(180), nullable=False)
    body = db.Column(db.Text, nullable=False)
    tags = db.Column(db.String(300), nullable=False, default="")
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)


class MemoryRevision(db.Model):
    __tablename__ = 'memory_revisions'
    id = db.Column(db.Integer, primary_key=True)
    memory_id = db.Column(db.Integer, db.ForeignKey('memories.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    snapshot_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


from sqlalchemy import event, select
import json

@event.listens_for(Memory, 'before_update')
def preserve_memory_version(mapper, connection, target):
    fields = ('title', 'body', 'tags', 'is_archived')
    previous = connection.execute(select(Memory.__table__).where(Memory.id == target.id)).mappings().one()
    if any(previous[k] != getattr(target, k) for k in fields):
        snapshot = {k: previous[k] for k in fields}
        snapshot['updated_at'] = previous['updated_at'].isoformat()
        connection.execute(MemoryRevision.__table__.insert().values(memory_id=target.id, user_id=previous['user_id'], snapshot_json=json.dumps(snapshot, ensure_ascii=False)))

@event.listens_for(Memory, 'before_delete')
def prevent_memory_loss(mapper, connection, target):
    raise ValueError('As memórias devem ser arquivadas, preservando o histórico.')


class MailboxAccount(db.Model):
    """One read-only mailbox connection, owned by exactly one Cortex user."""

    __tablename__ = "mailbox_accounts"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    label = db.Column(db.String(120), nullable=False)
    email_address = db.Column(db.String(255), nullable=False)
    host = db.Column(db.String(255), nullable=False)
    port = db.Column(db.Integer, nullable=False, default=993)
    smtp_host = db.Column(db.String(255), nullable=True)
    smtp_port = db.Column(db.Integer, nullable=False, default=465)
    username = db.Column(db.String(255), nullable=False)
    password_env = db.Column(db.String(120), nullable=True)
    password_ciphertext = db.Column(db.Text, nullable=True)
    inbox_folder = db.Column(db.String(255), nullable=False, default="INBOX")
    sent_folder = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (db.UniqueConstraint("user_id", "email_address", name="uq_mailbox_accounts_user_email"),)


class MailboxSyncState(db.Model):
    """Per-folder sync cursor; no mailbox can share a cursor with another."""

    __tablename__ = "mailbox_sync_states"
    id = db.Column(db.Integer, primary_key=True)
    mailbox_account_id = db.Column(db.Integer, db.ForeignKey("mailbox_accounts.id"), nullable=False, index=True)
    folder = db.Column(db.String(255), nullable=False)
    last_uid = db.Column(db.Integer, nullable=True)
    last_success_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error_code = db.Column(db.String(80), nullable=True)

    __table_args__ = (db.UniqueConstraint("mailbox_account_id", "folder", name="uq_mailbox_sync_account_folder"),)


class MailboxFolder(db.Model):
    """Every folder discovered from an account, including custom and provider folders."""

    __tablename__ = "mailbox_folders"
    id = db.Column(db.Integer, primary_key=True)
    mailbox_account_id = db.Column(db.Integer, db.ForeignKey("mailbox_accounts.id"), nullable=False, index=True)
    remote_name = db.Column(db.String(512), nullable=False)
    display_name = db.Column(db.String(512), nullable=False)
    delimiter = db.Column(db.String(8), nullable=True)
    special_use = db.Column(db.String(40), nullable=True)
    is_selectable = db.Column(db.Boolean, nullable=False, default=True)
    discovered_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (db.UniqueConstraint("mailbox_account_id", "remote_name", name="uq_mailbox_folder_account_name"),)


class MailMessage(db.Model):
    """Indexed mail metadata. Message content is added only by the later sync step."""

    __tablename__ = "mail_messages"
    id = db.Column(db.Integer, primary_key=True)
    mailbox_account_id = db.Column(db.Integer, db.ForeignKey("mailbox_accounts.id"), nullable=False, index=True)
    folder = db.Column(db.String(255), nullable=False)
    uid = db.Column(db.Integer, nullable=False)
    message_id = db.Column(db.String(998), nullable=True, index=True)
    subject = db.Column(db.String(998), nullable=True)
    sender = db.Column(db.String(998), nullable=True)
    recipients = db.Column(db.Text, nullable=True)
    cc = db.Column(db.Text, nullable=True)
    bcc = db.Column(db.Text, nullable=True)
    in_reply_to = db.Column(db.String(998), nullable=True, index=True)
    references = db.Column(db.Text, nullable=True)
    sent_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)
    received_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)
    body_text = db.Column(db.Text, nullable=True)
    body_html = db.Column(db.Text, nullable=True)
    raw_storage_key = db.Column(db.String(512), nullable=True)
    flags = db.Column(db.String(500), nullable=True)
    size_bytes = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        db.UniqueConstraint("mailbox_account_id", "folder", "uid", name="uq_mail_messages_account_folder_uid"),
        db.Index('ix_mail_messages_account_folder_received', 'mailbox_account_id', 'folder', sent_at.desc(), id.desc()),
    )


class MailAttachment(db.Model):
    """Metadata and protected storage reference for every email attachment."""

    __tablename__ = "mail_attachments"
    id = db.Column(db.Integer, primary_key=True)
    mail_message_id = db.Column(db.Integer, db.ForeignKey("mail_messages.id"), nullable=False, index=True)
    filename = db.Column(db.String(998), nullable=True)
    content_type = db.Column(db.String(255), nullable=True)
    size_bytes = db.Column(db.Integer, nullable=True)
    sha256 = db.Column(db.String(64), nullable=True, index=True)
    storage_key = db.Column(db.String(512), nullable=False)
    extracted_text = db.Column(db.Text, nullable=True)
    extraction_status = db.Column(db.String(40), nullable=False, default="pending")
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class ApiAccessToken(db.Model):
    """A revocable read-only token, bound to exactly one Cortex user."""

    __tablename__ = "api_access_tokens"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    label = db.Column(db.String(120), nullable=False)
    token_hash = db.Column(db.String(255), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    last_used_at = db.Column(db.DateTime(timezone=True), nullable=True)


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


class FollowUp(db.Model):
    """A pending item inferred from a user's approved Cortex sources."""

    __tablename__ = "follow_ups"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    source_message_id = db.Column(db.Integer, db.ForeignKey("mail_messages.id"), nullable=True, index=True)
    source_key = db.Column(db.String(160), nullable=False)
    category = db.Column(db.String(24), nullable=False, default="todo")
    status = db.Column(db.String(24), nullable=False, default="open", index=True)
    priority = db.Column(db.String(16), nullable=False, default="normal")
    title = db.Column(db.String(220), nullable=False)
    details = db.Column(db.Text, nullable=False, default="")
    evidence = db.Column(db.Text, nullable=False, default="")
    due_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)
    last_activity_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)
    confidence = db.Column(db.Float, nullable=False, default=0.5)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (db.UniqueConstraint("user_id", "source_key", name="uq_follow_ups_user_source_key"),)



class CalendarEvent(db.Model):
    __tablename__ = "calendar_events"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    title = db.Column(db.String(220), nullable=False)
    starts_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)
    notes = db.Column(db.Text, nullable=False, default="")
    is_completed = db.Column(db.Boolean, nullable=False, default=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
