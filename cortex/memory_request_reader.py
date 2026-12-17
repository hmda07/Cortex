"""Literal search across all active memories, always scoped to the owner."""
from sqlalchemy import or_, case
from cortex.models import Memory, User
from cortex.extensions import db


def read_memories(owner, phrase):
    if db.session.get(User,owner) is None:
        raise LookupError('owner_missing')
    literal=phrase.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')
    pattern='%'+literal+'%'
    match_title=Memory.title.ilike(pattern,escape='\\')
    rows=(Memory.query.filter(Memory.user_id==owner,Memory.is_archived.is_(False))
          .filter(or_(match_title,Memory.body.ilike(pattern,escape='\\'),Memory.tags.ilike(pattern,escape='\\')))
          .order_by(case((match_title,0),else_=1),Memory.updated_at.desc(),Memory.id.desc()).limit(5).all())
    result=[]
    for memory in rows:
        body=memory.body or ''
        pos=body.casefold().find(phrase.casefold())
        start=max(0,pos-160) if pos>=0 else 0
        excerpt=body[start:start+1200]
        result.append(dict(id=memory.id,title=memory.title,excerpt=excerpt,truncated=bool(start or len(body)>start+1200),updated_at=memory.updated_at.isoformat() if memory.updated_at else '',retrieval='literal'))
    db.session.remove()
    return result
