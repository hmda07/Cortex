import sys
from app import application
from cortex.models import User
from cortex.extensions import db
from cortex.receipt_rules import run_receipts
if __name__=='__main__':
    with application.app_context():
        owner=int(sys.argv[1]);assert db.session.get(User,owner) is not None
        db.session.commit();run_receipts(owner)
