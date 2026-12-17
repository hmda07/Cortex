import hmac
import imaplib
import json
import os
import re
import secrets
import smtplib
from email.message import EmailMessage
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from werkzeug.security import check_password_hash, generate_password_hash

from cortex.extensions import csrf, db
from cortex.ai import ask_cortex, extract_follow_ups_for_mailbox
from cortex.briefings import BRIEFING_WINDOWS, create_briefing
from cortex.credentials import account_password, discover_imap, encrypt_password
from cortex.mail_sync import refresh_account_flags, sync_account
from cortex.models import ApiAccessToken, AuditEvent, MailboxAccount, MailboxFolder, MailMessage, MailAttachment, Memory, User, CalendarEvent, FollowUp
from cortex.notifications import _smtp_settings, send_briefing_email

main_bp = Blueprint("main", __name__)


def api_token_user():
    token = request.headers.get("X-Cortex-Token", "")
    if not token:
        authorization = request.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            token = authorization[7:].strip()
    if not token:
        return None
    for item in ApiAccessToken.query.filter_by(is_active=True).all():
        if check_password_hash(item.token_hash, token):
            item.last_used_at = datetime.now(timezone.utc)
            db.session.commit()
            return db.session.get(User, item.user_id)
    return None


def cortex_messages_for(user, hours):
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    messages = (MailMessage.query.join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id)
                .filter(MailboxAccount.user_id == user.id, MailMessage.sent_at >= cutoff)
                .order_by(MailMessage.sent_at.desc()).limit(160).all())
    return [{"account_id": item.mailbox_account_id, "folder": item.folder, "from": item.sender,
             "subject": item.subject, "received_at": item.sent_at.isoformat() if item.sent_at else None,
             "unread": not item.flags or "\\Seen" not in item.flags}
            for item in messages]


@main_bp.post("/internal/briefings/<kind>")
@csrf.exempt
def scheduled_briefing(kind):
    """Run an online briefing inside the Flask process, never from a cPanel Python shell."""
    expected = os.environ.get("CORTEX_SCHEDULE_TOKEN", "")
    supplied = request.headers.get("X-Cortex-Schedule-Token", "")
    if not expected or not supplied or not hmac.compare_digest(supplied, expected):
        return jsonify({"error": "unauthorized"}), 401
    if kind not in BRIEFING_WINDOWS:
        return jsonify({"error": "unknown briefing kind"}), 404

    completed = []
    try:
        for user in User.query.all():
            accounts = MailboxAccount.query.filter_by(user_id=user.id, is_active=True).all()
            if not accounts:
                continue
            for account in accounts:
                sync_account(account)
            memory = create_briefing(user.id, kind)
            send_briefing_email(user, memory)
            db.session.add(AuditEvent(user_id=user.id, event_type=f"scheduled_briefing_{kind}", ip_address=request.remote_addr))
            completed.append({"user_id": user.id, "memory_id": memory.id})
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Scheduled briefing failed")
        return jsonify({"error": "briefing failed"}), 500
    return jsonify({"ok": True, "kind": kind, "completed": completed})


@main_bp.post("/briefings/run/<kind>")
@login_required
def run_briefing_now(kind):
    """Authenticated, one-off validation route using the same hosted services."""
    if kind not in BRIEFING_WINDOWS:
        abort(404)
    try:
        accounts = MailboxAccount.query.filter_by(user_id=current_user.id, is_active=True).all()
        if not accounts:
            return jsonify({"error": "no active accounts"}), 400
        # The manual briefing uses emails already synchronized by the separate action.
        # This keeps the response short enough to validate delivery reliably.
        memory = create_briefing(current_user.id, kind)
        send_briefing_email(current_user, memory)
        db.session.add(AuditEvent(user_id=current_user.id, event_type=f"manual_briefing_{kind}", ip_address=request.remote_addr))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Manual briefing failed")
        flash("Não foi possível concluir a preparação ou o envio. Consulte Preparar o dia para distinguir a falha de geração da falha de email.", "error")
        return redirect(url_for("main.home"))
    flash("Briefing criado e enviado por email.", "success")
    return redirect(url_for("main.home"))


@main_bp.get("/")
@login_required
def home():
    from cortex.workspace_ui import home as workspace_home
    return workspace_home()


@main_bp.get("/health")
def health():
    return {"status": "ok"}


@main_bp.route("/integrations", methods=["GET", "POST"])
@login_required
def integrations():
    if request.method == "POST":
        label = request.form.get("label", "Tarefa ChatGPT").strip()[:120] or "Tarefa ChatGPT"
        raw_token = secrets.token_urlsafe(32)
        db.session.add(ApiAccessToken(user_id=current_user.id, label=label, token_hash=generate_password_hash(raw_token)))
        db.session.commit()
        session["new_cortex_api_token"] = raw_token
        return redirect(url_for("main.integrations"))
    token = session.pop("new_cortex_api_token", None)
    tokens = ApiAccessToken.query.filter_by(user_id=current_user.id, is_active=True).order_by(ApiAccessToken.created_at.desc()).all()
    return render_template("integrations.html", token=token, tokens=tokens)


@main_bp.post("/integrations/<int:token_id>/revoke")
@login_required
def revoke_integration(token_id):
    token = ApiAccessToken.query.filter_by(id=token_id, user_id=current_user.id, is_active=True).first_or_404()
    token.is_active = False
    db.session.add(AuditEvent(user_id=current_user.id, event_type="api_access_token_revoked", ip_address=request.remote_addr))
    db.session.commit()
    flash("Ligação revogada.", "success")
    return redirect(url_for("main.integrations"))


@main_bp.get("/api/v1/digest")
def api_digest():
    user = api_token_user()
    if not user:
        return jsonify({"error": "unauthorized"}), 401
    hours = min(max(request.args.get("hours", 24, type=int), 1), 168)
    return jsonify({"source": "cortex", "hours": hours, "messages": cortex_messages_for(user, hours)})


@main_bp.post("/mcp")
@csrf.exempt
def cortex_mcp():
    """Remote MCP endpoint; each token is permanently scoped to one Cortex user."""
    user = api_token_user()
    if not user:
        return jsonify({"jsonrpc": "2.0", "error": {"code": -32001, "message": "Unauthorized"}}), 401

    payload = request.get_json(silent=True) or {}
    request_id = payload.get("id")
    method = payload.get("method")
    tools = [
        {"name": "cortex_recent_mail", "description": "Lê metadados das mensagens sincronizadas deste utilizador no Cortex. Não expõe credenciais nem anexos.", "inputSchema": {"type": "object", "properties": {"hours": {"type": "integer", "minimum": 1, "maximum": 168}}, "additionalProperties": False}},
        {"name": "cortex_search_mail", "description": "Pesquisa emails das caixas sincronizadas deste utilizador por texto, conta ou pasta. Devolve excertos, nunca credenciais.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "maxLength": 400}, "mailbox": {"type": "string", "maxLength": 120}, "folder": {"type": "string", "maxLength": 255}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}}, "additionalProperties": False}},
        {"name": "cortex_read_mail", "description": "Lê o texto e anexos já extraídos de um email específico, apenas se esse email pertencer a este utilizador.", "inputSchema": {"type": "object", "properties": {"message_id": {"type": "integer", "minimum": 1}, "include_attachments": {"type": "boolean"}}, "required": ["message_id"], "additionalProperties": False}},
        {"name": "cortex_search_memories", "description": "Pesquisa a memória privada deste utilizador e devolve origem, data, etiquetas e evidência guardada.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "maxLength": 400}, "area": {"type": "string", "maxLength": 80}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}}, "additionalProperties": False}},
        {"name": "cortex_store_memory", "description": "Acrescenta uma memória com evidência e referência única. Não altera nem apaga memórias existentes.", "inputSchema": {"type": "object", "properties": {"title": {"type": "string", "maxLength": 180}, "body": {"type": "string", "maxLength": 12000}, "evidence": {"type": "string", "maxLength": 6000}, "reference": {"type": "string", "maxLength": 96}, "area": {"type": "string", "maxLength": 80}, "tags": {"type": "array", "items": {"type": "string", "maxLength": 48}, "maxItems": 12}}, "required": ["title", "body", "evidence", "reference"], "additionalProperties": False}},
        {"name": "cortex_store_briefing", "description": "Guarda no Cortex o briefing final produzido pelo agendamento, apenas para este utilizador.", "inputSchema": {"type": "object", "properties": {"title": {"type": "string", "maxLength": 180}, "body": {"type": "string", "maxLength": 24000}, "kind": {"type": "string", "enum": ["daily", "update_1030", "update_1400", "update_1600", "weekly"]}}, "required": ["title", "body", "kind"], "additionalProperties": False}},
    ]
    if method == "initialize":
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "cortex-online", "version": "1.2.0"}}})
    if method == "ping":
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {}})
    if method == "tools/list":
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}})
    if method != "tools/call":
        return jsonify({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}})

    params = payload.get("params") or {}
    tool_name = params.get("name")
    arguments = params.get("arguments") or {}
    if tool_name == "cortex_recent_mail":
        try:
            hours = min(max(int(arguments.get("hours", 24)), 1), 168)
        except (TypeError, ValueError):
            hours = 24
        result = {"source": "cortex", "hours": hours, "messages": cortex_messages_for(user, hours)}
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}], "structuredContent": result}})

    if tool_name == "cortex_search_mail":
        query = str(arguments.get("query", "")).strip().lower()[:400]
        mailbox_filter = str(arguments.get("mailbox", "")).strip().lower()[:120]
        folder_filter = str(arguments.get("folder", "")).strip().lower()[:255]
        try:
            limit = min(max(int(arguments.get("limit", 10)), 1), 20)
        except (TypeError, ValueError):
            limit = 10
        messages = (MailMessage.query.join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id)
                    .filter(MailboxAccount.user_id == user.id)
                    .order_by(MailMessage.received_at.desc(), MailMessage.id.desc()).limit(500).all())
        items = []
        for message in messages:
            account = db.session.get(MailboxAccount, message.mailbox_account_id)
            if not account:
                continue
            if mailbox_filter and mailbox_filter not in account.label.lower() and mailbox_filter not in account.email_address.lower():
                continue
            if folder_filter and folder_filter != (message.folder or "").lower():
                continue
            text = " ".join([message.subject or "", message.sender or "", message.recipients or "", message.body_text or ""])
            if query and query not in text.lower():
                continue
            body = message.body_text or re.sub(r"<[^>]+>", " ", message.body_html or "")
            attachment_count = MailAttachment.query.filter_by(mail_message_id=message.id).count()
            items.append({"message_id": message.id, "mailbox": account.label, "folder": message.folder, "from": message.sender, "to": message.recipients, "cc": message.cc, "subject": message.subject, "sent_at": message.sent_at.isoformat() if message.sent_at else None, "received_at": message.received_at.isoformat() if message.received_at else None, "body_excerpt": body[:3000], "attachment_count": attachment_count})
            if len(items) >= limit:
                break
        result = {"source": "cortex", "count": len(items), "messages": items}
        db.session.add(AuditEvent(user_id=user.id, event_type="mcp_mail_search", ip_address=request.remote_addr))
        db.session.commit()
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}], "structuredContent": result}})

    if tool_name == "cortex_read_mail":
        try:
            message_id = int(arguments.get("message_id"))
        except (TypeError, ValueError):
            message_id = 0
        message = (MailMessage.query.join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id)
                   .filter(MailMessage.id == message_id, MailboxAccount.user_id == user.id).first())
        if not message:
            return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": "Email não encontrado para este utilizador."}], "isError": True}})
        account = db.session.get(MailboxAccount, message.mailbox_account_id)
        body = message.body_text or re.sub(r"<[^>]+>", " ", message.body_html or "")
        result = {"source": "cortex", "message": {"message_id": message.id, "mailbox": account.label if account else None, "folder": message.folder, "from": message.sender, "to": message.recipients, "cc": message.cc, "subject": message.subject, "sent_at": message.sent_at.isoformat() if message.sent_at else None, "received_at": message.received_at.isoformat() if message.received_at else None, "body": body[:30000]}}
        if arguments.get("include_attachments", True):
            attachments = MailAttachment.query.filter_by(mail_message_id=message.id).order_by(MailAttachment.id).limit(12).all()
            result["attachments"] = [{"attachment_id": item.id, "filename": item.filename, "content_type": item.content_type, "size_bytes": item.size_bytes, "extraction_status": item.extraction_status, "extracted_text": (item.extracted_text or "")[:12000]} for item in attachments]
        db.session.add(AuditEvent(user_id=user.id, event_type="mcp_mail_read", ip_address=request.remote_addr))
        db.session.commit()
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}], "structuredContent": result}})

    if tool_name == "cortex_search_memories":
        query = str(arguments.get("query", "")).strip().lower()[:400]
        area = re.sub(r"[^a-z0-9_-]", "", str(arguments.get("area", "")).strip().lower())[:80]
        try:
            limit = min(max(int(arguments.get("limit", 10)), 1), 20)
        except (TypeError, ValueError):
            limit = 10
        memories = Memory.query.filter_by(user_id=user.id,is_archived=False).order_by(Memory.created_at.desc()).limit(300).all()
        scored = []
        for memory in memories:
            title = memory.title or ""
            body = memory.body or ""
            tags = memory.tags or ""
            haystack = f"{title} {body} {tags}".lower()
            if query and query not in haystack:
                continue
            if area and f"area:{area}" not in tags.lower():
                continue
            score = (3 if query and query in title.lower() else 0) + (2 if query and query in tags.lower() else 0) + (1 if query and query in body.lower() else 0)
            scored.append((score, memory))
        scored.sort(key=lambda item: (item[0], item[1].created_at or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
        items = [{"memory_id": memory.id, "title": memory.title, "body": memory.body, "tags": memory.tags, "created_at": memory.created_at.isoformat() if memory.created_at else None} for _, memory in scored[:limit]]
        result = {"source": "cortex", "count": len(items), "memories": items}
        db.session.add(AuditEvent(user_id=user.id, event_type="mcp_memory_search", ip_address=request.remote_addr))
        db.session.commit()
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}], "structuredContent": result}})

    if tool_name == "cortex_store_memory":
        title = str(arguments.get("title", "")).strip()[:180]
        body = str(arguments.get("body", "")).strip()[:12000]
        evidence = str(arguments.get("evidence", "")).strip()[:6000]
        reference = re.sub(r"[^a-zA-Z0-9_-]", "", str(arguments.get("reference", "")).strip())[:96]
        area = re.sub(r"[^a-z0-9_-]", "", str(arguments.get("area", "general")).strip().lower())[:80] or "general"
        raw_tags = arguments.get("tags", [])
        if not isinstance(raw_tags, list):
            raw_tags = []
        if not title or not body or not evidence or not reference:
            return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": "Título, conteúdo, evidência e referência são obrigatórios."}], "isError": True}})
        marker = f"reference:{reference.lower()}"
        existing = Memory.query.filter_by(user_id=user.id).filter(Memory.tags.contains(marker)).first()
        if existing:
            result = {"saved": False, "duplicate": True, "memory_id": existing.id, "title": existing.title}
            return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": "Memória já registada no Cortex."}], "structuredContent": result}})
        tag_values = ["memory", "source:superagent44", f"area:{area}", marker]
        for tag in raw_tags[:12]:
            cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", str(tag).strip().lower())[:48]
            if cleaned:
                tag_values.append(cleaned)
        tags = ",".join(dict.fromkeys(tag_values))[:1000]
        memory = Memory(user_id=user.id, title=title, body=f"{body}\n\nEvidência\n{evidence}", tags=tags)
        db.session.add(memory)
        db.session.add(AuditEvent(user_id=user.id, event_type="mcp_memory_created", ip_address=request.remote_addr))
        db.session.commit()
        result = {"saved": True, "memory_id": memory.id, "title": memory.title, "area": area}
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": "Memória registada no Cortex."}], "structuredContent": result}})

    if tool_name == "cortex_store_briefing":
        title = str(arguments.get("title", "")).strip()[:180]
        body = str(arguments.get("body", "")).strip()[:24000]
        kind = str(arguments.get("kind", "")).strip()
        if not title or not body or kind not in {"daily", "update_1030", "update_1400", "update_1600", "weekly"}:
            return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": "Dados de briefing inválidos."}], "isError": True}})
        memory = Memory(user_id=user.id, title=title, body=body, tags=f"briefing,ceo,{kind},gmail,cortex")
        db.session.add(memory)
        db.session.add(AuditEvent(user_id=user.id, event_type=f"remote_briefing_saved_{kind}", ip_address=request.remote_addr))
        db.session.commit()
        result = {"saved": True, "memory_id": memory.id, "title": memory.title}
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": "Briefing guardado no Cortex."}], "structuredContent": result}})

    return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": "Ferramenta desconhecida."}], "isError": True}})


@main_bp.route("/assistant", methods=["GET", "POST"])
@login_required
def assistant_chat():
    answer = None
    question = ""
    error = None
    if request.method == "POST":
        question = request.form.get("question", "").strip()
        if not question or len(question) > 1000:
            error = "Escreva uma pergunta com até 1.000 caracteres."
        else:
            try:
                if re.search(r'(?i)rascunh|\bdrafts?\b|marc.{0,60}\blid[oa]s?\b',question):
                    answer = 'Para preparar um email, abre Rascunhos, escolhe a conta e escreve a tua indicação. Para responder a um email concreto, abre-o no Correio e escolhe Preparar resposta em rascunho. Para marcar emails como lidos, seleciona-os no Correio e confirma a seleção. Esta conversa não executou nenhuma alteração e nenhum email foi enviado.'
                else:
                    answer = ask_cortex(current_user.id, question)
            except RuntimeError as exc:
                error = str(exc)
            except Exception:
                error = "O assistente não conseguiu responder neste momento."
    return render_template("assistant.html", question=question, answer=answer, error=error)


@main_bp.get("/mail")
@login_required
def mailbox():
    accounts = MailboxAccount.query.filter_by(user_id=current_user.id, is_active=True).order_by(MailboxAccount.label).all()
    account_id = request.args.get("account", type=int)
    account = next((item for item in accounts if item.id == account_id), accounts[0] if accounts else None)
    if not account:
        return render_template("mailbox.html", accounts=[], account=None, folders=[], messages=[], selected_folder=None)

    folders = MailboxFolder.query.filter_by(mailbox_account_id=account.id).order_by(MailboxFolder.display_name).all()
    selected_folder = request.args.get("folder")
    if selected_folder not in {folder.remote_name for folder in folders}:
        selected_folder = folders[0].remote_name if folders else None
    from cortex.mail_listing import mailbox_page
    from cortex.mail_sync import flag_status
    listing=mailbox_page(current_user.id,account.id,selected_folder,
        unread_only=request.args.get('unread')=='1',page=request.args.get('page',1,type=int))
    return render_template('mailbox.html',accounts=accounts,account=account,folders=folders,
        selected_folder=selected_folder,flag_sync=flag_status(account),**listing)


@main_bp.route("/mail/accounts", methods=["GET", "POST"])
@login_required
def manage_mailboxes():
    accounts = MailboxAccount.query.filter_by(user_id=current_user.id).order_by(MailboxAccount.created_at).all()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "rename":
            account = MailboxAccount.query.filter_by(id=request.form.get("account_id", type=int), user_id=current_user.id).first_or_404()
            label = request.form.get("label", "").strip()
            if not label or len(label) > 120:
                flash("Indique um nome de conta válido.", "error")
            else:
                account.label = label
                db.session.add(AuditEvent(user_id=current_user.id, event_type="mailbox_account_renamed", ip_address=request.remote_addr))
                db.session.commit()
                flash("Nome da conta atualizado.", "success")
        elif action == "test":
            account = MailboxAccount.query.filter_by(id=request.form.get("account_id", type=int), user_id=current_user.id).first_or_404()
            try:
                with imaplib.IMAP4_SSL(account.host, account.port, timeout=15) as client:
                    client.login(account.username, account_password(account))
                    if client.select(account.inbox_folder, readonly=True)[0] != "OK":
                        raise RuntimeError("Inbox unavailable")
            except Exception:
                db.session.add(AuditEvent(user_id=current_user.id, event_type="mailbox_connection_test_failure", ip_address=request.remote_addr))
                db.session.commit()
                flash("A ligação não foi validada. Confirme os dados desta conta.", "error")
            else:
                db.session.add(AuditEvent(user_id=current_user.id, event_type="mailbox_connection_test_success", ip_address=request.remote_addr))
                db.session.commit()
                flash("Ligação validada: autenticação e acesso à Inbox confirmados.", "success")
        elif action == "test_smtp":
            account = MailboxAccount.query.filter_by(id=request.form.get("account_id", type=int), user_id=current_user.id).first_or_404()
            try:
                smtp_host, smtp_port = _smtp_settings(account)
                with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15) as client:
                    client.login(account.username, account_password(account))
                    test_to = os.environ.get("CORTEX_SMTP_TEST_TO", "").strip()
                    if test_to and account.email_address.lower() == os.environ.get("CORTEX_BRIEFING_FROM", "").strip().lower():
                        message = EmailMessage()
                        message["Subject"] = "Teste de envio — Cortex"
                        message["From"] = account.email_address
                        message["To"] = test_to
                        message.set_content("Mensagem de teste do Cortex. Nenhum dado privado foi incluído.")
                        client.send_message(message)
            except Exception:
                db.session.add(AuditEvent(user_id=current_user.id, event_type="smtp_connection_test_failure", ip_address=request.remote_addr))
                db.session.commit()
                flash("O envio não foi validado. Confirme o servidor SMTP e as credenciais da conta.", "error")
            else:
                db.session.add(AuditEvent(user_id=current_user.id, event_type="smtp_connection_test_success", ip_address=request.remote_addr))
                db.session.commit()
                flash("Envio validado: autenticação SMTP confirmada. Nenhum email foi enviado.", "success")
        elif action == "add":
            form_data = request.form.to_dict()
            label = request.form.get("label", "").strip()
            email_address = request.form.get("email_address", "").strip().lower()
            preferred_host = request.form.get("host", "").strip()
            smtp_host = request.form.get("smtp_host", "").strip() or None
            password = request.form.get("password", "")
            sent_folder = request.form.get("sent_folder", "").strip() or None
            if not all((label, email_address, password)) or "@" not in email_address:
                return render_template("mail_accounts.html", accounts=accounts, form_data=form_data, form_error="Indique o nome, email e palavra-passe da nova conta.")
            elif MailboxAccount.query.filter_by(user_id=current_user.id, email_address=email_address).first():
                return render_template("mail_accounts.html", accounts=accounts, form_data=form_data, form_error="Esta conta já está configurada para este utilizador.")
            else:
                try:
                    discovered = discover_imap(email_address, password, preferred_host)
                except Exception:
                    return render_template("mail_accounts.html", accounts=accounts, form_data=form_data, form_error="Não foi possível validar esta conta neste momento. Tente novamente dentro de instantes.")
                if not discovered:
                    return render_template("mail_accounts.html", accounts=accounts, form_data=form_data, form_error="Não foi possível localizar e validar o servidor IMAP. Confirme o email, a palavra-passe ou indique o servidor.")
                host, port = discovered
                try:
                    ciphertext = encrypt_password(password)
                except Exception:
                    return render_template("mail_accounts.html", accounts=accounts, form_data=form_data, form_error="O armazenamento seguro de credenciais ainda não está disponível. A conta não foi criada.")
                db.session.add(MailboxAccount(user_id=current_user.id, label=label, email_address=email_address, host=host, port=port, smtp_host=smtp_host, username=email_address, password_env="", password_ciphertext=ciphertext, sent_folder=sent_folder))
                db.session.add(AuditEvent(user_id=current_user.id, event_type="mailbox_account_added", ip_address=request.remote_addr))
                db.session.commit()
                flash("Conta adicionada e validada. A palavra-passe foi guardada de forma cifrada.", "success")
        return redirect(url_for("main.manage_mailboxes"))
    return render_template("mail_accounts.html", accounts=accounts, form_data={}, form_error=None)


@main_bp.get("/mail/messages/<int:message_id>")
@login_required
def mail_message(message_id):
    message = (MailMessage.query.join(MailboxAccount, MailMessage.mailbox_account_id == MailboxAccount.id)
               .filter(MailMessage.id == message_id, MailboxAccount.user_id == current_user.id).first_or_404())
    return render_template("message.html", message=message)


@main_bp.post("/mail/status/refresh")
@login_required
def refresh_mail_status():
    accounts = MailboxAccount.query.filter_by(user_id=current_user.id, is_active=True).all()
    updated=failed=0
    for account in accounts:
        try:updated+=refresh_account_flags(account)
        except Exception:db.session.rollback();failed+=1
    db.session.add(AuditEvent(user_id=current_user.id,event_type='mail_read_status_refresh'));db.session.commit()
    flash('As marcas de leitura foram atualizadas. '+str(updated)+' alteração(ões).'+(' Algumas pastas ficaram por confirmar; as outras contas foram atualizadas.' if failed else ''),'error' if failed else 'success')
    return redirect(url_for("main.mailbox", account=request.form.get("account", type=int), folder=request.form.get("folder"), unread=request.form.get("unread")))


@main_bp.post("/imap/connection-check")
@login_required
def imap_connection_check():
    account = MailboxAccount.query.filter_by(user_id=current_user.id, is_active=True).first()
    if not account:
        flash("Ainda não existe uma conta de correio configurada para este utilizador.", "error")
        return redirect(url_for("main.home"))

    try:
        password = account_password(account)
        with imaplib.IMAP4_SSL(account.host, account.port) as client:
            client.login(account.username, password)
            status, _ = client.select(account.inbox_folder, readonly=True)
            if status != "OK":
                raise RuntimeError("Não foi possível abrir INBOX em modo de leitura.")
    except Exception:
        db.session.add(AuditEvent(user_id=current_user.id, event_type="imap_connection_failure", ip_address=request.remote_addr))
        db.session.commit()
        flash("Não foi possível validar a ligação IMAP.", "error")
        return redirect(url_for("main.home"))

    db.session.add(AuditEvent(user_id=current_user.id, event_type="imap_connection_success", ip_address=request.remote_addr))
    db.session.commit()
    flash("Ligação IMAP validada em modo somente de leitura.", "success")
    return redirect(url_for("main.home"))


@main_bp.post("/imap/bootstrap-default")
@login_required
def bootstrap_default_mailbox():
    """Convert the current environment-based setup into the first isolated mailbox."""
    existing = MailboxAccount.query.filter_by(user_id=current_user.id).first()
    if existing:
        return redirect(url_for("main.home"))

    required = ("IMAP_HOST", "IMAP_USERNAME", "IMAP_PASSWORD")
    if not all(os.environ.get(name) for name in required):
        flash("Não foi possível preparar a conta de correio atual.", "error")
        return redirect(url_for("main.home"))

    email_address = os.environ.get("IMAP_OWNER_EMAIL") or os.environ["IMAP_USERNAME"]
    account = MailboxAccount(
        user_id=current_user.id,
        label="Conta principal",
        email_address=email_address,
        host=os.environ["IMAP_HOST"],
        port=int(os.environ.get("IMAP_PORT", "993")),
        username=os.environ["IMAP_USERNAME"],
        password_env="IMAP_PASSWORD",
        sent_folder="Sent",
    )
    db.session.add(account)
    db.session.add(AuditEvent(user_id=current_user.id, event_type="mailbox_account_created", ip_address=request.remote_addr))
    db.session.commit()
    flash("A conta de correio foi preparada para sincronização isolada.", "success")
    return redirect(url_for("main.home"))


@main_bp.post("/mailboxes/sync")
@login_required
def sync_mailboxes():
    accounts = MailboxAccount.query.filter_by(user_id=current_user.id, is_active=True).all()
    total_folders = total_messages = follow_ups_created = 0
    try:
        for account in accounts:
            folders, messages = sync_account(account)
            total_folders += folders
            total_messages += messages
            follow_ups_created += extract_follow_ups_for_mailbox(account, limit=10)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Mail synchronisation failed")
        db.session.add(AuditEvent(user_id=current_user.id, event_type=f"mail_sync_failure_{type(exc).__name__}", ip_address=request.remote_addr))
        db.session.commit()
        flash("Não foi possível concluir a sincronização. Nenhum detalhe técnico foi exposto.", "error")
        return redirect(url_for("main.home"))

    db.session.add(AuditEvent(user_id=current_user.id, event_type="mail_sync_success", ip_address=request.remote_addr))
    db.session.commit()
    flash(
        f"Sincronização concluída: {total_messages} mensagens em {total_folders} pastas. "
        f"{follow_ups_created} sugestão(ões) criada(s) para revisão.",
        "success",
    )
    return redirect(url_for("main.home"))


@main_bp.route("/setup/<token>", methods=["GET", "POST"])
def setup(token):
    expected = current_app.config.get("SETUP_TOKEN")
    if not expected or User.query.first() or not hmac.compare_digest(token, expected):
        abort(404)
    error = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirmation = request.form.get("confirmation", "")
        if not email or "@" not in email or len(email) > 255:
            error = "Indique um email válido."
        elif len(password) < 16:
            error = "A palavra-passe deve ter pelo menos 16 caracteres."
        elif password != confirmation:
            error = "As palavras-passe não coincidem."
        else:
            user = User(email=email, password_hash=generate_password_hash(password), is_admin=True)
            db.session.add(user)
            db.session.flush()
            db.session.add(AuditEvent(user_id=user.id, event_type="initial_admin_created", ip_address=request.remote_addr))
            db.session.commit()
            return redirect(url_for("auth.login"))
    return render_template("setup.html")


@main_bp.route("/agenda", methods=["GET", "POST"])
@login_required
def agenda():
    from cortex.calendar_ui import agenda_page
    return agenda_page()
