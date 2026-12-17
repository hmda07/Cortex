"""Recent sent briefing history, used to avoid routine repetition."""
import re
from datetime import timedelta
from cortex.extensions import db
from cortex.models import Memory
from cortex.day_models import DayBriefingRun
from cortex.day_services import utcnow,aware,ZONE
from cortex.business_watch_parse import business_days

def mentions(owner,pattern):
    result={}
    rows=(db.session.query(Memory).join(DayBriefingRun,DayBriefingRun.memory_id==Memory.id)
      .filter(Memory.user_id==owner,DayBriefingRun.user_id==owner,DayBriefingRun.kind=='daily',DayBriefingRun.status=='sent',Memory.created_at>=utcnow()-timedelta(days=14))
      .order_by(Memory.created_at.desc()).limit(10).all())
    for memory in rows:
        for ref in re.findall(pattern,memory.body or ''):result.setdefault(str(ref),aware(memory.created_at))
    return result

def routine_repeat(last,changed,today):
    return bool(last and aware(changed)<=last and today<business_days(last.astimezone(ZONE).date(),3))

def choose_opportunities(owner,findings,today):
    history=mentions(owner,r'Fonte: email #(\d+)')
    kept=[]
    for finding in findings:
        row=finding['entity'];data=finding['data'];last=history.get(str(finding.get('source_id',row.source_id)))
        urgent=data.get('state') in ('lost','classified_unknown') and row.source_date.date()>=business_days(today,-2)
        if not urgent and routine_repeat(last,row.source_date,today):continue
        kept.append(finding)
    return kept[:5]
