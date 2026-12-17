"""Synthetic queue probe only. No mail, AI, credentials or business records."""
import os
from contextlib import contextmanager
import sqlite3
import time
import uuid
from pathlib import Path


@contextmanager
def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    os.chmod(path, 0o600)
    con = sqlite3.connect(path, timeout=3)
    con.row_factory = sqlite3.Row
    con.execute('''CREATE TABLE IF NOT EXISTS probe_jobs (
        id TEXT PRIMARY KEY, owner INTEGER NOT NULL, submitted REAL NOT NULL,
        due REAL NOT NULL, finished REAL, state TEXT NOT NULL,
        sample TEXT NOT NULL, result TEXT NOT NULL DEFAULT '',
        UNIQUE(owner,id))''')
    con.execute('CREATE INDEX IF NOT EXISTS probe_owner ON probe_jobs(owner,submitted)')
    try:
        with con:
            yield con
    finally:
        con.close()


def submit(path, owner, ident, clock=None):
    uuid.UUID(ident, version=4)
    stamp = time.time() if clock is None else clock
    with connect(path) as con:
        con.execute('BEGIN IMMEDIATE')
        prior = con.execute('SELECT id,owner FROM probe_jobs WHERE id=?', (ident,)).fetchone()
        if prior:
            if prior['owner'] != owner:
                raise ValueError('invalid_submission')
            return prior['id']
        pending = con.execute("SELECT id FROM probe_jobs WHERE owner=? AND state='queued'", (owner,)).fetchone()
        if pending:
            return pending['id']
        sample = 'AMOSTRA-' + uuid.uuid4().hex[:12]
        con.execute('INSERT INTO probe_jobs(id,owner,submitted,due,state,sample) VALUES (?,?,?,?,?,?)',
                    (ident,owner,stamp,stamp+20,'queued',sample))
    return ident


def recent(path, owner):
    with connect(path) as con:
        return [dict(r) for r in con.execute('SELECT * FROM probe_jobs WHERE owner=? ORDER BY submitted DESC LIMIT 10', (owner,))]


def run(path, clock=None):
    """One short transaction: a crash rolls back and no external action is replayed."""
    if not Path(path).exists():
        return 0
    stamp = time.time() if clock is None else clock
    with connect(path) as con:
        con.execute('BEGIN IMMEDIATE')
        rows = con.execute("SELECT id,sample FROM probe_jobs WHERE state='queued' AND due<=? ORDER BY submitted LIMIT 20", (stamp,)).fetchall()
        for row in rows:
            result = 'Pedido recuperado e processado no servidor. Amostra confirmada: ' + row['sample']
            con.execute("UPDATE probe_jobs SET state='done',result=?,finished=? WHERE id=? AND state='queued'", (result,stamp,row['id']))
    return len(rows)
