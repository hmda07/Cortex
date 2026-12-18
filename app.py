from flask import Flask
from sqlalchemy import inspect, text

from cortex.config import Config
from cortex.extensions import csrf, db, limiter, login_manager
from cortex.models import AuditEvent, User
from cortex.auth.routes import auth_bp
from cortex.main.routes import main_bp
from cortex.memories.routes import memory_bp
from cortex.dayprep import day_bp
from cortex.workspace_ui import workspace_bp
from cortex.mail_actions import mail_actions_bp
from cortex.operations import operations_bp
from cortex.receipt_rules import rules_bp
import cortex.info_read  # noqa: F401  (registers the info-read rule routes and table)
import cortex.html_cleanup  # noqa: F401  (registers the HTML cleanup rule toggle)


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.from_object(Config)

    db.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)
    login_manager.init_app(app)

    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(memory_bp)
    app.register_blueprint(day_bp)
    app.register_blueprint(workspace_bp)
    app.register_blueprint(mail_actions_bp)
    app.register_blueprint(operations_bp)
    app.register_blueprint(rules_bp)
    from cortex.business_watches import business_bp
    app.register_blueprint(business_bp)
    from cortex.assistant_probe import probe_bp
    app.register_blueprint(probe_bp)
    from cortex.people import people_bp
    app.register_blueprint(people_bp)
    import cortex.attachment_ai  # noqa: F401  (registers the attachment AI jobs table)

    @app.after_request
    def apply_security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'self'; form-action 'self'; "
            "frame-ancestors 'none'; style-src 'self' 'unsafe-inline'"
        )
        return response

    with app.app_context():
        db.create_all()
        _upgrade_sqlite_schema()

    return app


def _upgrade_sqlite_schema() -> None:
    """Small, repeatable schema upgrades for existing Cortex installations."""
    if db.engine.dialect.name == 'sqlite':
        db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_mail_messages_account_folder_received ON mail_messages (mailbox_account_id, folder, sent_at DESC, id DESC)'))
        db.session.commit()
    memory_columns = {c['name'] for c in inspect(db.engine).get_columns('memories')}
    if 'is_archived' not in memory_columns:
        db.session.execute(text('ALTER TABLE memories ADD COLUMN is_archived BOOLEAN NOT NULL DEFAULT 0'))
        db.session.commit()
    preference_columns={c["name"] for c in inspect(db.engine).get_columns("day_preferences")}
    if "background_daily_usd" not in preference_columns:
        db.session.execute(text('ALTER TABLE day_preferences ADD COLUMN background_daily_usd FLOAT NOT NULL DEFAULT 0'))
    if "learning_resume_at" not in preference_columns:
        db.session.execute(text('ALTER TABLE day_preferences ADD COLUMN learning_resume_at DATETIME'))
    db.session.commit()
    columns = {
        "cc": "TEXT", "bcc": "TEXT", "in_reply_to": "VARCHAR(998)",
        "references": "TEXT", "body_html": "TEXT", "raw_storage_key": "VARCHAR(512)",
        "flags": "VARCHAR(500)", "size_bytes": "INTEGER",
    }
    existing = {column["name"] for column in inspect(db.engine).get_columns("mail_messages")}
    for name, definition in columns.items():
        if name not in existing:
            db.session.execute(text(f'ALTER TABLE mail_messages ADD COLUMN "{name}" {definition}'))
    account_columns = {column["name"] for column in inspect(db.engine).get_columns("mailbox_accounts")}
    if "password_ciphertext" not in account_columns:
        db.session.execute(text('ALTER TABLE mailbox_accounts ADD COLUMN "password_ciphertext" TEXT'))
    if "smtp_host" not in account_columns:
        db.session.execute(text('ALTER TABLE mailbox_accounts ADD COLUMN "smtp_host" VARCHAR(255)'))
    if "smtp_port" not in account_columns:
        db.session.execute(text('ALTER TABLE mailbox_accounts ADD COLUMN "smtp_port" INTEGER DEFAULT 465'))
    attachment_columns = {column["name"] for column in inspect(db.engine).get_columns("mail_attachments")}
    for name, definition in {"extracted_text": "TEXT", "extraction_status": "VARCHAR(40) DEFAULT 'pending'"}.items():
        if name not in attachment_columns:
            db.session.execute(text(f'ALTER TABLE mail_attachments ADD COLUMN "{name}" {definition}'))
    db.session.commit()


application = create_app()
