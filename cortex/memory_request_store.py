"""Durable, owner-scoped, read-only memory requests. No AI or messaging."""
import json
import re
import time
import uuid
from cortex.assistant_probe_store import connect


def setup(path):
    with connect(path) as con:
        con.execute('''CREATE TABLE IF NOT EXISTS memory_jobs (
            id TEXT PRIMARY KEY, owner INTEGER NOT NULL, question TEXT NOT NULL,
            state TEXT NOT NULL, submitted REAL NOT NULL, due REAL NOT NULL,
            started REAL, finished REAL, lease TEXT, attempts INTEGER NOT NULL DEFAULT 0,
            result_json TEXT NOT NULL DEFAULT '[]', error TEXT NOT NULL DEFAULT '')''')
        columns={r[1] for r in con.execute('PRAGMA table_info(memory_jobs)')}
        if 'mode' not in columns:con.execute("ALTER TABLE memory_jobs ADD COLUMN mode TEXT NOT NULL DEFAULT 'literal'")
        con.execute('CREATE INDEX IF NOT EXISTS memory_job_owner ON memory_jobs(owner,submitted)')
        con.execute('CREATE TABLE IF NOT EXISTS person_preferences (owner INTEGER PRIMARY KEY, name TEXT NOT NULL)')


def person_name(path, owner, name=None):
    setup(path)
    with connect(path) as con:
        if name is not None:
            name = ' '.join(name.split())
            if not re.fullmatch(r"[^\W\d_][^\d\W_\s'’-]*(?:[ '’-][^\W\d_]+)*", name, re.UNICODE) or len(name)>40:
                raise ValueError('invalid_name')
            con.execute('INSERT INTO person_preferences(owner,name) VALUES (?,?) ON CONFLICT(owner) DO UPDATE SET name=excluded.name', (owner,name))
        row = con.execute('SELECT name FROM person_preferences WHERE owner=?', (owner,)).fetchone()
        return row['name'] if row else 'Cortex'


def enqueue(path, owner, ident, question, clock=None, mode='literal'):
    if mode not in {'literal','natural'}:raise ValueError('invalid_mode')
    ident=str(uuid.UUID(ident));question=' '.join(question.split())
    if not 3<=len(question)<=400:
        raise ValueError('invalid_question')
    stamp=time.time() if clock is None else clock
    setup(path)
    with connect(path) as con:
        con.execute('BEGIN IMMEDIATE')
        previous=con.execute('SELECT owner,question,mode FROM memory_jobs WHERE id=?',(ident,)).fetchone()
        if previous:
            if previous['owner']!=owner or previous['question']!=question or previous['mode']!=mode:
                raise ValueError('invalid_submission')
            return ident
        pending=con.execute("SELECT count(*) FROM memory_jobs WHERE owner=? AND state IN ('queued','running')",(owner,)).fetchone()[0]
        if pending>=3:
            raise ValueError('queue_full')
        con.execute('INSERT INTO memory_jobs(id,owner,question,state,submitted,due,mode) VALUES (?,?,?,?,?,?,?)', (ident,owner,question,'queued',stamp,stamp+(0 if mode=='natural' else 20),mode))
    return ident


def recent(path, owner):
    setup(path)
    with connect(path) as con:
        rows=[dict(r) for r in con.execute('SELECT * FROM memory_jobs WHERE owner=? ORDER BY submitted DESC LIMIT 12',(owner,))]
    for row in rows:
        payload=json.loads(row['result_json'])
        row['sources']=payload.get('sources',[]) if isinstance(payload,dict) else payload
        row['answer']=payload.get('answer','') if isinstance(payload,dict) else ''
        row['understood']=payload.get('understood','') if isinstance(payload,dict) else ''
    return rows


def pending(path, clock=None):
    setup(path)
    stamp=time.time() if clock is None else clock
    with connect(path) as con:
        return con.execute("SELECT 1 FROM memory_jobs WHERE (state='queued' AND due<=?) OR (state='running' AND started<?) LIMIT 1",(stamp,stamp-300)).fetchone() is not None


def process(path, reader, clock=None, limit=3, with_reference=False):
    setup(path)
    stamp=time.time() if clock is None else clock
    completed=0
    for _ in range(limit):
        lease=uuid.uuid4().hex
        with connect(path) as con:
            con.execute('BEGIN IMMEDIATE')
            if with_reference:
                con.execute("UPDATE memory_jobs SET state='review',error='processing_interrupted',finished=? WHERE state='running' AND mode='natural' AND started<?",(stamp,stamp-300))
            con.execute("UPDATE memory_jobs SET state='queued',lease=NULL WHERE state='running' AND started<? AND attempts<3",(stamp-300,))
            con.execute("UPDATE memory_jobs SET state='review',error='processing_interrupted',finished=? WHERE state='running' AND started<? AND attempts>=3",(stamp,stamp-300))
            row=con.execute("SELECT * FROM memory_jobs WHERE state='queued' AND due<=? ORDER BY submitted LIMIT 1",(stamp,)).fetchone()
            if row is None:
                break
            row=dict(row)
            con.execute("UPDATE memory_jobs SET state='running',lease=?,started=?,attempts=attempts+1 WHERE id=?",(lease,stamp,row['id']))
        try:
            sources=reader(row['owner'],row['question'],row['submitted'],row['mode']) if with_reference else reader(row['owner'],row['question'])
            encoded=json.dumps(sources,ensure_ascii=False)
            state,error='done',''
        except Exception:
            encoded,state,error='[]','review','memory_read_failed'
        with connect(path) as con:
            changed=con.execute("UPDATE memory_jobs SET state=?,result_json=?,error=?,finished=? WHERE id=? AND owner=? AND lease=? AND state='running'",(state,encoded,error,stamp,row['id'],row['owner'],lease)).rowcount
        completed+=changed
    return completed
