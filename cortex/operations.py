"""Durable, owner-scoped saved updates. No AI work is performed in requests."""
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
from flask import Blueprint, current_app, jsonify, render_template, url_for, request, g
from flask_login import current_user, login_required, login_user
from cortex.extensions import db, limiter
from cortex.models import User, Memory
from cortex.day_models import DayItemHistory

operations_bp=Blueprint('operations',__name__)
def now():return datetime.now(timezone.utc).replace(tzinfo=None)

class SavedOperation(db.Model):
    __tablename__='saved_operations'
    id=db.Column(db.String(32),primary_key=True,default=lambda:uuid.uuid4().hex)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    history_id=db.Column(db.Integer,db.ForeignKey('day_item_history.id'),nullable=False,unique=True)
    predecessor_id=db.Column(db.String(32),db.ForeignKey('saved_operations.id'))
    state=db.Column(db.String(24),nullable=False,default='queued',index=True)
    created_at=db.Column(db.DateTime,nullable=False,default=now)
    started_at=db.Column(db.DateTime)
    finished_at=db.Column(db.DateTime)
    result_json=db.Column(db.Text,nullable=False,default='{}')

class OperationLog(db.Model):
    __tablename__='operation_logs'
    id=db.Column(db.Integer,primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    operation_id=db.Column(db.String(32),db.ForeignKey('saved_operations.id'),nullable=False,index=True)
    at=db.Column(db.DateTime,nullable=False,default=now)
    event=db.Column(db.String(40),nullable=False)
    detail=db.Column(db.String(500),nullable=False,default='')

class RequestLog(db.Model):
    __tablename__='operation_requests'
    id=db.Column(db.String(32),primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('users.id'),nullable=False,index=True)
    at=db.Column(db.DateTime,nullable=False,default=now)
    endpoint=db.Column(db.String(120),nullable=False)
    status=db.Column(db.Integer,nullable=False)
    elapsed_ms=db.Column(db.Integer,nullable=False)

@operations_bp.before_app_request
def start_request():
    g.operation_started=time.monotonic()
    g.operation_reference=uuid.uuid4().hex

@operations_bp.after_app_request
def record_request(response):
    # Metadata only: no forms, passwords, cookies, tokens, bodies or query strings.
    if current_user.is_authenticated and request.method=='POST' and request.endpoint and not request.endpoint.startswith('auth.'):
        try:
            db.session.add(RequestLog(id=g.operation_reference,user_id=current_user.id,
                endpoint=request.endpoint[:120],status=response.status_code,
                elapsed_ms=max(0,int((time.monotonic()-g.operation_started)*1000))))
            db.session.commit()
            response.headers['X-Cortex-Operation']=g.operation_reference
        except Exception:
            db.session.rollback()
            current_app.logger.error('Operation request metadata could not be recorded')
    return response

def log(op,event,detail=''):
    db.session.add(OperationLog(user_id=op.user_id,operation_id=op.id,event=event,detail=detail[:500]))

def enqueue(owner,history_id):
    history=DayItemHistory.query.filter_by(id=history_id,user_id=owner).first()
    if history is None:raise LookupError('Unknown saved update')
    op=SavedOperation.query.filter_by(user_id=owner,history_id=history_id).first()
    if op:return op
    op=SavedOperation(user_id=owner,history_id=history_id)
    prior=(SavedOperation.query.join(DayItemHistory,SavedOperation.history_id==DayItemHistory.id)
        .filter(SavedOperation.user_id==owner,DayItemHistory.user_id==owner,
            DayItemHistory.follow_up_id==history.follow_up_id,SavedOperation.state.in_(['queued','running']))
        .order_by(SavedOperation.created_at.desc(),SavedOperation.history_id.desc()).first())
    if prior:
        earlier=DayItemHistory.query.filter_by(id=prior.history_id,user_id=owner).one()
        if json.loads(earlier.after_json).get('expected_version')==json.loads(history.after_json).get('expected_version'):
            op.predecessor_id=prior.id
    db.session.add(op);db.session.flush();log(op,'saved','Texto e operação guardados. Aguarda processamento.')
    return op

def kick(owner):
    """Launch an independent worker; flock below guarantees one worker per owner."""
    if not current_app.config.get('OPERATIONS_LAUNCH',True):return
    root=Path(current_app.root_path)
    try:
        subprocess.Popen([sys.executable,str(root/'background_worker.py'),str(int(owner))],
            cwd=str(root),stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,close_fds=True,start_new_session=os.name!='nt')
    except OSError:
        current_app.logger.error('Saved update worker could not start; inputs remain queued')

def apply(op):
    from cortex.workspace_ui import base_query, _apply_saved_update
    from cortex.models import FollowUp
    history=DayItemHistory.query.filter_by(id=op.history_id,user_id=op.user_id).one()
    data=json.loads(history.after_json)
    row=base_query(op.user_id).filter(FollowUp.id==history.follow_up_id).first()
    memory=Memory.query.filter_by(user_id=op.user_id,id=data.get('memory_id')).first()
    if row is None or memory is None or not memory.tags.startswith(f'matter-input:{history.follow_up_id}:'):
        return dict(ok=False,message='Texto guardado. O assunto precisa de revisão.')
    if data.get('input_status')=='interpretado':return dict(ok=True,message='Atualização já interpretada.')
    expected=data.get('expected_version');before=json.loads(history.before_json)
    if expected!=(row[1].version if row[1] else 0) and op.predecessor_id:
        prior=SavedOperation.query.filter_by(id=op.predecessor_id,user_id=op.user_id,state='done').first()
        prior_result=json.loads(prior.result_json) if prior else {}
        if prior_result.get('version')==(row[1].version if row[1] else 0) and not prior_result.get('completed'):
            from cortex.day_services import review_data
            expected=prior_result['version'];before=review_data(row[1]);data['applied_expected_version']=expected
    if expected!=(row[1].version if row[1] else 0):
        result=dict(ok=False,message='Texto guardado. O assunto mudou entretanto; revê a atualização.')
    else:
        result=_apply_saved_update(row,data['input_text'],expected,memory.id,
            before,date.fromisoformat(data['reference_day']))
    history=DayItemHistory.query.filter_by(id=op.history_id,user_id=op.user_id).one()
    data['input_status']='interpretado' if result['ok'] else 'interpretação não aplicada'
    history.after_json=json.dumps(data,ensure_ascii=False)
    db.session.commit()
    return result

def run(owner,dispatch=apply):
    # Hosting is Linux. This lock is released by the OS even after a crash.
    import fcntl
    root=Path(current_app.root_path);folder=root/'tmp';folder.mkdir(exist_ok=True)
    with (folder/f'updates-worker-{int(owner)}.lock').open('a') as lock:
        os.chmod(lock.name,0o600)
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        # Interrupted jobs are retained for review, never blindly reapplied.
        for op in SavedOperation.query.filter_by(user_id=owner,state='running').all():
            op.state='review';op.finished_at=now()
            op.result_json=json.dumps(dict(ok=False,message='Processamento interrompido. Texto preservado; revê antes de repetir.'))
            log(op,'interrupted','O processo anterior terminou sem confirmar o resultado. Não foi repetido.')
        db.session.commit()
        idle=0;deadline=time.monotonic()+540
        while time.monotonic()<deadline:
            op=SavedOperation.query.filter_by(user_id=owner,state='queued').order_by(SavedOperation.created_at,SavedOperation.history_id).first()
            if op is None:
                db.session.commit();idle+=1
                if idle>=3:return
                time.sleep(.3);continue
            idle=0;ident=op.id
            changed=SavedOperation.query.filter_by(id=ident,user_id=owner,state='queued').update(dict(state='running',started_at=now()),synchronize_session=False)
            if not changed:db.session.rollback();continue
            db.session.expire_all();op=db.session.get(SavedOperation,ident)
            log(op,'started','Interpretação iniciada em segundo plano.');db.session.commit()
            try:result=dispatch(op)
            except Exception as exc:
                db.session.rollback()
                # Only the exception class is recorded: never secrets or mail contents.
                result=dict(ok=False,message='Texto guardado. Não foi possível concluir a interpretação.',error_code=type(exc).__name__)
            op=SavedOperation.query.filter_by(id=ident,user_id=owner).one()
            op.state='done' if result.get('ok') else 'review';op.finished_at=now();op.result_json=json.dumps(result,ensure_ascii=False)
            log(op,'completed' if result.get('ok') else 'review',result.get('message',''))
            db.session.commit();db.session.remove()

@operations_bp.get('/operacoes/estado')
@limiter.limit('120 per minute', override_defaults=True)
@login_required
def status():
    owner=current_user.id
    rows=SavedOperation.query.filter_by(user_id=owner).order_by(SavedOperation.created_at.desc()).limit(30).all()
    output=[dict(id=o.id,state=o.state,result=json.loads(o.result_json),url=url_for('operations.detail',ident=o.id)) for o in rows]
    queued=any(o.state=='queued' for o in rows)
    running=any(o.state=='running' for o in rows)
    interrupted=any(o.state=='running' and o.started_at and o.started_at<now()-timedelta(minutes=15) for o in rows)
    db.session.commit()
    if (queued and not running) or interrupted:kick(owner)
    response=jsonify(operations=output);response.headers['Cache-Control']='private, no-store';return response

@operations_bp.get('/operacoes/<ident>')
@login_required
def detail(ident):
    op=SavedOperation.query.filter_by(id=ident,user_id=current_user.id).first_or_404()
    history=DayItemHistory.query.filter_by(id=op.history_id,user_id=current_user.id).first_or_404()
    events=OperationLog.query.filter_by(operation_id=ident,user_id=current_user.id).order_by(OperationLog.id).all()
    return render_template('operation_log.html',operation=op,events=events,
        result=json.loads(op.result_json),matter_id=history.follow_up_id,active_nav='activity')

@operations_bp.get('/operacoes')
@login_required
def logs():
    page=max(1,min(request.args.get('page',1,type=int),100000))
    rows=SavedOperation.query.filter_by(user_id=current_user.id).order_by(SavedOperation.created_at.desc()).paginate(page=page,per_page=30,error_out=False)
    requests=RequestLog.query.filter_by(user_id=current_user.id).order_by(RequestLog.at.desc()).limit(40).all()
    return render_template('operation_logs.html',operations=rows,requests=requests,active_nav='activity')
