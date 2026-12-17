"""Scheduled requests. Idle runs avoid loading Flask and the AI integration."""
from pathlib import Path
from cortex.assistant_probe_store import run
from cortex.memory_request_store import pending,process
if __name__=='__main__':
    path=Path(__file__).resolve().parent/'data'/'assistant-probe.sqlite'
    import fcntl
    path.parent.mkdir(exist_ok=True)
    lock=(path.parent/'nelson-worker.lock').open('a')
    import os
    os.chmod(lock.name,0o600)
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:raise SystemExit(0)
    completed=run(path)
    if completed:print('ASSISTANT_PROBE_COMPLETED',completed)
    from cortex.nelson_questions import seed_report_gaps
    seed_report_gaps(path)
    if pending(path):
        from app import application
        from cortex.memory_request_reader import read_memories
        from cortex.nelson_natural import answer_question
        def dispatch(owner,question,reference,mode):
            return answer_question(owner,question,reference) if mode=='natural' else read_memories(owner,question)
        with application.app_context():completed=process(path,dispatch,with_reference=True)
        seed_report_gaps(path)
        if completed:print('NELSON_REQUEST_COMPLETED',completed)
