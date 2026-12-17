from flask import Blueprint, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from cortex.extensions import db, limiter
from cortex.models import AuditEvent, User

auth_bp = Blueprint("auth", __name__)


def audit(event_type, user_id=None):
    db.session.add(AuditEvent(user_id=user_id, event_type=event_type, ip_address=request.remote_addr))
    db.session.commit()


@auth_bp.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute")
def login():
    if current_user.is_authenticated:
        return redirect(url_for("main.home"))
    error = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email).first()
        if user and user.check_password(password):
            login_user(user, remember=False)
            session.permanent = True
            audit("login_success", user.id)
            return redirect(url_for("main.home"))
        audit("login_failure")
        error = "Credenciais inválidas."
    return render_template("login.html", error=error)


@auth_bp.post("/logout")
@login_required
def logout():
    audit("logout", current_user.id)
    logout_user()
    return redirect(url_for("auth.login"))
