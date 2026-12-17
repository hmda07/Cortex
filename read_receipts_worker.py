"""Run the authorized read-receipt rule independently of the browser."""
import sys,fcntl,os
from pathlib import Path
from app import application
from cortex.extensions import db
from cortex.models import User
from cortex.receipt_rules import CortexRule,RuleExecution,stamp
from cortex.read_receipts import process_read_receipts
if __name__=='__main__':
    with application.app_context():
        owner=int(sys.argv[1]);assert db.session.get(User,owner) is not None
        folder=Path(application.root_path)/'tmp';folder.mkdir(exist_ok=True)
        db.session.commit()
        with (folder/f'receipts-worker-{owner}.lock').open('a') as lock:
            os.chmod(lock.name,0o600);fcntl.flock(lock,fcntl.LOCK_EX)
            for run in RuleExecution.query.join(CortexRule,CortexRule.id==RuleExecution.rule_id).filter(RuleExecution.user_id==owner,RuleExecution.state=='running',CortexRule.user_id==owner,CortexRule.kind=='read_receipts').all():
                run.state='interrupted';run.finished_at=stamp()
            db.session.commit()
            for rule in CortexRule.query.filter_by(user_id=owner,kind='read_receipts',enabled=True).all():process_read_receipts(rule)
