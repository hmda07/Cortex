"""Private, bounded questions raised by actual gaps; user answers are attributed."""
import hashlib
import json
import time
import uuid
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
from cortex.assistant_probe_store import connect


def setup(path):
    with connect(path) as con:
        con.execute('''CREATE TABLE IF NOT EXISTS knowledge_questions (
          id TEXT PRIMARY KEY, owner INTEGER NOT NULL, dedup TEXT NOT NULL,
          prompt TEXT NOT NULL, context TEXT NOT NULL, created REAL NOT NULL,
          state TEXT NOT NULL DEFAULT 'open', answer TEXT NOT NULL DEFAULT '',
          memory_id INTEGER, UNIQUE(owner,dedup))''')


def ask(path,owner,key,prompt,context):
    setup(path)
    if not prompt.strip():return
    with connect(path) as con:
        if con.execute("SELECT count(*) FROM knowledge_questions WHERE owner=? AND state='open'",(owner,)).fetchone()[0]>=5:return
        con.execute('INSERT OR IGNORE INTO knowledge_questions(id,owner,dedup,prompt,context,created) VALUES (?,?,?,?,?,?)',
                    (uuid.uuid4().hex,owner,hashlib.sha256(key.encode()).hexdigest(),prompt[:700],context[:3000],time.time()))


def questions(path,owner):
    setup(path)
    with connect(path) as con:
        return [dict(r) for r in con.execute("SELECT * FROM knowledge_questions WHERE owner=? AND state='open' ORDER BY created LIMIT 5",(owner,))]


def save_answer(path,owner,ident,answer,writer):
    answer=answer.strip()
    if not 1<=len(answer)<=3000:raise ValueError('invalid_answer')
    setup(path)
    with connect(path) as con:
        con.execute('BEGIN IMMEDIATE')
        row=con.execute('SELECT * FROM knowledge_questions WHERE id=? AND owner=?',(ident,owner)).fetchone()
        if row is None:raise ValueError('unknown_question')
        row=dict(row)
        if row['state']=='answered':return row['memory_id']
        memory_id=writer(owner,row,answer)
        con.execute("UPDATE knowledge_questions SET state='answered',answer=?,memory_id=? WHERE id=? AND owner=? AND state='open'",(answer,memory_id,ident,owner))
    return memory_id



def write_user_memory(owner,row,answer):
    from cortex.extensions import db
    from cortex.models import Memory
    marker='conversation-answer:'+row['id']
    previous=Memory.query.filter_by(user_id=owner).filter(Memory.tags.contains(marker)).first()
    if previous:return previous.id
    stamp=datetime.now(timezone.utc).isoformat(timespec='seconds')
    body='Informação declarada pelo utilizador em '+stamp+'.\nPergunta: '+row['prompt']+'\nResposta: '+answer+'\nContexto: '+row['context']+'\nOrigem: conversa privada no Cortex. Esta declaração não é uma validação independente de documentos ou valores e não substitui conhecimento anterior.'
    memory=Memory(user_id=owner,title='Esclarecimento do utilizador — '+row['prompt'][:110],body=body,tags='user-stated,conversation,'+marker)
    db.session.add(memory);db.session.commit()
    return memory.id


def history(path,owner,reference):
    from cortex.memory_request_store import recent
    rows=[r for r in recent(path,owner) if r['submitted']<reference and r['state']=='done'][:3]
    return [dict(question=r['question'],answer=r.get('answer','')[:1500],understood=r.get('understood','')) for r in reversed(rows)]


def seed_report_gaps(path):
    """Derive questions from completed, validated report results; no AI or new claims."""
    from pathlib import Path
    if not Path(path).exists():return
    setup(path)
    with connect(path) as con:
        exists=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_jobs'").fetchone()
        if not exists:return
        rows=con.execute("SELECT owner,question,submitted,result_json FROM memory_jobs WHERE state='done' AND mode='natural' ORDER BY submitted DESC LIMIT 20").fetchall()
    for row in rows:
        payload=json.loads(row['result_json'])
        if not isinstance(payload,dict):continue
        for source in payload.get('sources',[]):
            report=source.get('verified_summary')
            if not report:continue
            today=datetime.fromtimestamp(row['submitted'],ZoneInfo('Africa/Luanda')).date().isoformat()
            if report['until']<today:
                prompt='A fonte de faturação que encontrei termina em '+report['until']+'. Tens um relatório mais recente ou confirmas que este é o último disponível?'
                ask(path,row['owner'],'report-gap:'+source['key']+':'+report['until'],prompt,'Pedido: '+row['question']+'; fonte: '+source['title']+'; cobertura até '+report['until']+'.')
