"""Private day preparation records. Existing source records are never deleted."""
from datetime import datetime, timezone
from cortex.extensions import db


def utcnow():
    return datetime.now(timezone.utc)


class DayItemReview(db.Model):
    __tablename__ = "day_item_reviews"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    follow_up_id = db.Column(db.Integer, db.ForeignKey("follow_ups.id"), nullable=False, unique=True)
    state = db.Column(db.String(24), nullable=False, default="open")
    mode = db.Column(db.String(24), nullable=False, default="mine")
    responsible = db.Column(db.String(120), nullable=False, default="")
    note = db.Column(db.String(1000), nullable=False, default="")
    deferred_until = db.Column(db.Date, nullable=True)
    focus_date = db.Column(db.Date, nullable=True, index=True)
    reviewed_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    version = db.Column(db.Integer, nullable=False, default=1)
    __mapper_args__ = {"version_id_col": version}


class DayItemHistory(db.Model):
    __tablename__ = "day_item_history"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    follow_up_id = db.Column(db.Integer, db.ForeignKey("follow_ups.id"), nullable=False, index=True)
    before_json = db.Column(db.Text, nullable=False)
    after_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class DayBriefingRun(db.Model):
    __tablename__ = "day_briefing_runs"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    kind = db.Column(db.String(32), nullable=False)
    status = db.Column(db.String(32), nullable=False, default="generating")
    memory_id = db.Column(db.Integer, db.ForeignKey("memories.id"), nullable=True, index=True)
    snapshot_json = db.Column(db.Text, nullable=False, default="{}")
    error_code = db.Column(db.String(80), nullable=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    alert_sent_at = db.Column(db.DateTime(timezone=True), nullable=True)


class DayApiUsage(db.Model):
    __tablename__ = "day_api_usage"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    purpose = db.Column(db.String(32), nullable=False)
    model = db.Column(db.String(100), nullable=False)
    input_tokens = db.Column(db.Integer, nullable=False, default=0)
    cached_tokens = db.Column(db.Integer, nullable=False, default=0)
    output_tokens = db.Column(db.Integer, nullable=False, default=0)
    estimated_usd = db.Column(db.Float, nullable=True)
    status = db.Column(db.String(24), nullable=False)
    error_code = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)


class DayPreferences(db.Model):
    __tablename__ = "day_preferences"
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    monthly_warning_usd = db.Column(db.Float, nullable=False, default=0)
    background_daily_tokens = db.Column(db.Integer, nullable=False, default=0)
    background_daily_usd = db.Column(db.Float, nullable=False, default=0)
    learning_resume_at = db.Column(db.DateTime(timezone=True), nullable=True)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class DaySyncAttempt(db.Model):
    __tablename__ = "day_sync_attempts"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    account_id = db.Column(db.Integer, db.ForeignKey("mailbox_accounts.id"), nullable=False, index=True)
    success = db.Column(db.Boolean, nullable=False)
    folders = db.Column(db.Integer, nullable=False, default=0)
    imported = db.Column(db.Integer, nullable=False, default=0)
    error_code = db.Column(db.String(80), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class FocusSuggestionRun(db.Model):
    __tablename__ = "focus_suggestion_runs"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    day = db.Column(db.Date, nullable=False, index=True)
    attempt = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(24), nullable=False)
    candidate_count = db.Column(db.Integer, nullable=False, default=0)
    context_hash = db.Column(db.String(64), nullable=False)
    entries_json = db.Column(db.Text, nullable=False, default="[]")
    error_code = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    __table_args__ = (db.UniqueConstraint("user_id", "day", "attempt", name="uq_focus_generation_attempt"),)


class FocusSuggestionDismissal(db.Model):
    __tablename__ = "focus_suggestion_dismissals"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    follow_up_id = db.Column(db.Integer, db.ForeignKey("follow_ups.id"), nullable=False)
    day = db.Column(db.Date, nullable=False, index=True)
    hidden = db.Column(db.Boolean, nullable=False, default=True)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    __table_args__ = (db.UniqueConstraint("user_id", "follow_up_id", "day", name="uq_focus_dismissal_day"),)


class FollowUpAnalysis(db.Model):
    __tablename__ = "followup_analyses"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    account_id = db.Column(db.Integer, db.ForeignKey("mailbox_accounts.id"), nullable=False, index=True)
    message_id = db.Column(db.Integer, db.ForeignKey("mail_messages.id"), nullable=False, index=True)
    source_hash = db.Column(db.String(64), nullable=False, index=True)
    is_current = db.Column(db.Boolean, nullable=False, default=True)
    outcome = db.Column(db.String(20), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class LearningChargeHold(db.Model):
    __tablename__ = "learning_charge_holds"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    day = db.Column(db.Date, nullable=False, index=True)
    purpose = db.Column(db.String(32), nullable=False)
    amount_microusd = db.Column(db.Integer, nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class SemanticInputCache(db.Model):
    __tablename__ = "semantic_input_cache"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    account_id = db.Column(db.Integer, db.ForeignKey("mailbox_accounts.id"), nullable=False, index=True)
    source_hash = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    __table_args__ = (db.UniqueConstraint("user_id", "account_id", "source_hash", name="uq_semantic_input_cache"),)


class SemanticMessageProcessing(db.Model):
    __tablename__ = "semantic_message_processing"
    user_id = db.Column(db.Integer, primary_key=True)
    mailbox_account_id = db.Column(db.Integer, primary_key=True)
    mail_message_id = db.Column(db.Integer, primary_key=True)
    processed_at = db.Column(db.DateTime, default=utcnow)
