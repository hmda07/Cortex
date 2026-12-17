"""Private worker entry point; no browser or public endpoint required."""
import sys
from app import application
from flask_login import login_user
from cortex.extensions import db
from cortex.models import User
from cortex.operations import run

if __name__=='__main__':
    owner=int(sys.argv[1])
    with application.test_request_context('/'):
        user=db.session.get(User,owner)
        if user is None:raise SystemExit(1)
        login_user(user)
        db.session.commit()
        run(owner)
