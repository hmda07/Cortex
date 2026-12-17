from flask import Blueprint, abort, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import or_

from cortex.extensions import db
from cortex.models import Memory, MemoryRevision

memory_bp = Blueprint("memories", __name__)

@memory_bp.route("/memories", methods=["GET", "POST"])
@login_required
def index():
    if request.method == "POST":
        title = request.form.get("title", "").strip()[:180]
        body = request.form.get("body", "").strip()
        tags = request.form.get("tags", "").strip()[:300]
        if title and body:
            db.session.add(Memory(user_id=current_user.id, title=title, body=body, tags=tags))
            db.session.commit()
        return redirect(url_for("memories.index"))
    query = request.args.get("q", "").strip()
    archived = request.args.get("archived") == "1"
    memories = Memory.query.filter_by(user_id=current_user.id, is_archived=archived)
    if query:
        match = f"%{query}%"
        memories = memories.filter(or_(Memory.title.ilike(match), Memory.body.ilike(match), Memory.tags.ilike(match)))
    return render_template("memories.html", memories=memories.order_by(Memory.updated_at.desc()).all(), query=query, archived=archived)

@memory_bp.post("/memories/<int:memory_id>/delete")
@login_required
def delete(memory_id: int):
    memory = db.get_or_404(Memory, memory_id)
    if memory.user_id != current_user.id:
        abort(404)
    memory.is_archived = True
    db.session.commit()
    return redirect(url_for("memories.index"))

@memory_bp.post('/memories/<int:memory_id>/restore')
@login_required
def restore(memory_id):
    memory = Memory.query.filter_by(id=memory_id, user_id=current_user.id).first_or_404()
    memory.is_archived = False
    db.session.commit()
    return redirect(url_for('memories.index', archived='1'))

@memory_bp.get('/memories/<int:memory_id>/history')
@login_required
def history(memory_id):
    memory = Memory.query.filter_by(id=memory_id, user_id=current_user.id).first_or_404()
    import json
    rows = MemoryRevision.query.filter_by(memory_id=memory_id, user_id=current_user.id).order_by(MemoryRevision.id.desc()).all()
    return render_template('memory_history.html', memory=memory, revisions=[dict(at=r.created_at, **json.loads(r.snapshot_json)) for r in rows])
