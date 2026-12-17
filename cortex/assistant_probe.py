"""Authenticated browser test; GET never processes jobs."""
import uuid
from datetime import datetime, timezone
from pathlib import Path
from flask import Blueprint, abort, current_app, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from cortex.assistant_probe_store import recent, submit

probe_bp = Blueprint('assistant_probe', __name__)


def store_path():
    return current_app.config.get('ASSISTANT_PROBE_PATH', Path(current_app.root_path) / 'data' / 'assistant-probe.sqlite')


@probe_bp.route('/assistant/teste', methods=['GET','POST'])
@login_required
def index():
    if request.method == 'POST':
        try:
            ident = str(uuid.UUID(request.form.get('submission_id',''), version=4))
            submit(store_path(), int(current_user.id), ident)
        except (ValueError, TypeError, AttributeError):
            abort(400)
        return redirect(url_for('assistant_probe.index'), code=303)
    rows = recent(store_path(), int(current_user.id))
    for row in rows:
        for key in ('submitted','finished'):
            row[key+'_label'] = datetime.fromtimestamp(row[key], timezone.utc).isoformat(timespec='seconds') if row[key] else ''
    response = current_app.make_response(render_template('assistant_probe.html', rows=rows, submission_id=str(uuid.uuid4()), active_nav='assistant'))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@probe_bp.app_context_processor
def person_context():
    from flask import g
    def get_name():
        if not current_user.is_authenticated:
            return 'Cortex'
        if not hasattr(g,'cortex_person_name'):
            from cortex.memory_request_store import person_name
            g.cortex_person_name=person_name(store_path(),int(current_user.id))
        return g.cortex_person_name
    return dict(cortex_person_name=get_name)


@probe_bp.route('/conversar', methods=['GET','POST'])
@login_required
def conversation():
    from cortex.memory_request_store import enqueue, recent as memory_recent, person_name
    from zoneinfo import ZoneInfo
    owner=int(current_user.id)
    error=None
    if request.method=='POST':
        try:
            action=request.form.get('action','')
            if action=='name':
                person_name(store_path(),owner,request.form.get('name',''))
            elif action=='answer_knowledge':
                from cortex.nelson_questions import save_answer,write_user_memory
                save_answer(store_path(),owner,request.form.get('question_id',''),request.form.get('answer',''),write_user_memory)
            elif action=='search':
                enqueue(store_path(),owner,request.form.get('submission_id',''),request.form.get('question',''),mode='natural')
                launch_question_worker()
            else:
                abort(400)
        except ValueError as exc:
            error='A fila está cheia. Aguarda a conclusão dos pedidos anteriores.' if str(exc)=='queue_full' else 'Confirma o nome ou o assunto indicado e tenta novamente.'
        else:
            return redirect(url_for('assistant_probe.conversation'),code=303)
    from cortex.nelson_questions import questions
    knowledge_questions=questions(store_path(),owner)
    jobs=memory_recent(store_path(),owner)
    for job in jobs:
        for key in ('submitted','finished'):
            job[key+'_label']=datetime.fromtimestamp(job[key],ZoneInfo('Africa/Luanda')).strftime('%d/%m/%Y %H:%M:%S') if job[key] else ''
    response=current_app.make_response(render_template('memory_conversation.html',person=person_name(store_path(),owner),jobs=jobs,knowledge_questions=knowledge_questions,submission_id=str(uuid.uuid4()),error=error,active_nav='assistant'))
    response.headers['Cache-Control']='private, no-store'
    return response


@probe_bp.get('/conversar/fontes/anexo/<int:attachment_id>')
@login_required
def attachment_source(attachment_id):
    from cortex.models import MailAttachment,MailMessage,MailboxAccount
    row=(MailAttachment.query.join(MailMessage,MailAttachment.mail_message_id==MailMessage.id)
        .join(MailboxAccount,MailMessage.mailbox_account_id==MailboxAccount.id)
        .filter(MailAttachment.id==attachment_id,MailboxAccount.user_id==current_user.id).first_or_404())
    response=current_app.make_response(render_template('nelson_source.html',source=row,active_nav='assistant'))
    response.headers['Cache-Control']='private, no-store'
    return response


def launch_question_worker():
    import subprocess,sys,os
    try:
        subprocess.Popen([sys.executable,str(Path(current_app.root_path)/'assistant_probe_worker.py')],cwd=current_app.root_path,
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            close_fds=True,start_new_session=os.name!='nt')
    except OSError:
        current_app.logger.error('Nelson worker could not start; durable queue retained for scheduled recovery')
