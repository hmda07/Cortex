"""A read-only executive overview: act, await, anticipate. One owned case, one place."""
from datetime import timedelta,datetime,time,timezone
from email.utils import getaddresses
from uuid import uuid4
from flask import request,has_request_context
from sqlalchemy import and_,or_,func
from sqlalchemy.orm import Load
from cortex.extensions import db
from cortex.models import FollowUp,MailMessage,MailboxAccount,CalendarEvent
from cortex.day_models import DayItemReview
from cortex.attention import AttentionPlan,origin_scope
from cortex.day_services import local_day,aware,ZONE,account_health

def short(value,maximum=145):
 text=' '.join(str(value or '').split())
 return text if len(text)<=maximum else text[:maximum-1].rsplit(' ',1)[0]+'…'

def person(value):
 value=str(value or '').strip()
 if not value:return ''
 names=[(name or address).split('|')[0].strip(" '\"") for name,address in getaddresses([value]) if name or address]
 return short(', '.join(names) or value,100)

def day_label(day,today):
 if not day:return ''
 return 'hoje' if day==today else 'amanhã' if day==today+timedelta(days=1) else day.strftime('%d/%m')

def _case(row,proposal=None):
 item,review,source,account,plan=row
 p=proposal or {}
 who=person((plan.responsible if plan and plan.human else '') or (review.responsible if review else '') or p.get('responsible') or (plan.responsible if plan else ''))
 return dict(key='case:'+str(item.id),id=item.id,title=short(item.title),account_id=account.id if account else None,
     version=review.version if review else 0,submission_id=uuid4().hex,who=who,review_on=plan.review_on if plan else (review.deferred_until if review and review.deferred_until else None),
     due=aware(item.due_at).astimezone(ZONE).date() if item.due_at else None,
     requested=aware(source.sent_at or source.created_at).astimezone(ZONE).date() if source else None,
     reason='',hint='',kind='case',human=bool(plan and plan.human),proposal=bool(proposal),
     _priority=0,_stamp=aware(item.updated_at or item.created_at))

def dashboard_data(user_id,waiting_page=False,compact_waiting=False):
 from cortex.workspace_ui import base_query
 from cortex.focus_engine import panel_data
 today=local_day();selected=origin_scope(user_id)
 query=base_query(user_id).outerjoin(AttentionPlan,and_(AttentionPlan.follow_up_id==FollowUp.id,AttentionPlan.user_id==user_id)).add_entity(AttentionPlan)
 query=query.filter(FollowUp.status!='completed',or_(DayItemReview.id.is_(None),DayItemReview.state!='completed'),
     or_(AttentionPlan.id.is_(None),~AttentionPlan.kind.in_(['information','past'])))
 if selected:query=query.filter(MailboxAccount.id==selected)
 query=query.options(Load(MailMessage).load_only(MailMessage.id,MailMessage.sender,MailMessage.recipients,MailMessage.mailbox_account_id,MailMessage.sent_at,MailMessage.created_at),
     Load(MailboxAccount).load_only(MailboxAccount.id,MailboxAccount.label),
     Load(DayItemReview).load_only(DayItemReview.id,DayItemReview.version,DayItemReview.state,DayItemReview.mode,DayItemReview.focus_date,DayItemReview.deferred_until,DayItemReview.responsible,DayItemReview.reviewed_at),
     Load(AttentionPlan).load_only(AttentionPlan.id,AttentionPlan.kind,AttentionPlan.review_on,AttentionPlan.responsible,AttentionPlan.human))
 rows=query.order_by(FollowUp.updated_at.desc(),FollowUp.id.desc()).all();by_id={r[0].id:r for r in rows}
 panel=panel_data(user_id,limit=None)
 model={c['item'].id:c['proposal'] for c in panel['suggestions']}
 model_order={c['item'].id:index for index,c in enumerate(panel['suggestions'])}
 buckets={'intervir':[],'aguardar':[],'antecipar':[]}
 for row in rows:
  item,review,source,account,plan=row;p=model.get(item.id)
  deferred=bool(review and review.state=='deferred' and review.deferred_until and review.deferred_until>today)
  protected=bool(plan and plan.human and plan.review_on and plan.review_on>today)
  waiting=bool(plan and plan.kind=='watch' or review and review.mode in ('waiting','delegated') or item.category in ('waiting','stale'))
  c=_case(row,p)
  if waiting:
   c['hint']='A aguardar '+(c['who'] or 'resposta / execução')
   if c['review_on']:c['hint']+=' · rever '+day_label(c['review_on'],today)
   elif c['requested']:c['hint']+=' · pedido de '+c['requested'].strftime('%d/%m')
  explicit=bool(not deferred and not protected and (not plan or plan.kind=='action') and
      (plan and plan.human and plan.kind=='action' or review and (review.focus_date==today or review.mode=='mine')))
  if explicit:
   c['reason']='Escolhido por ti.';c['_priority']=-100;buckets['intervir'].append(c);continue
  if p and not deferred and not protected:
   role=p.get('intervention_type','personal_decision')
   if role=='personal_decision':
    c['hint']='A tua resposta ou decisão'
    if p.get('responsible'):c['hint']+=' · '+person(p['responsible'])
    c['title']=short(p.get('personal_action') or p.get('next_action') or item.title)
    c['reason']=short(p.get('intervention_reason') or p.get('why'),175)
    c['_priority']=model_order[item.id];buckets['intervir'].append(c);continue
   if role=='risk_prevention':
    c['title']=short(p.get('personal_action') or item.title);c['reason']=short(p.get('intervention_reason') or p.get('why'),160)
    c['hint']='Prazo registado '+c['due'].strftime('%d/%m') if c['due'] else 'Preparação proposta pelo Cortex'
    c['_priority']=model_order[item.id];buckets['antecipar'].append(c);continue
   # A reminder to follow up belongs with awaited work, not with personal execution.
   c['title']=short(p.get('waiting_for') or item.title)
   c['hint']='A aguardar '+(c['who'] or 'resposta / execução')
   if c['review_on']:c['hint']+=' · rever '+day_label(c['review_on'],today)
   c['reason']=short(p.get('why'),135);c['_priority']=model_order[item.id]-50
   buckets['aguardar'].append(c);continue
  if waiting:
   c['_later']=bool(deferred or protected or c['review_on'] and c['review_on']>today)
   buckets['aguardar'].append(c);continue
  if not deferred and plan and plan.kind=='action' and c['due'] and today<c['due']<=today+timedelta(days=14):
   c['hint']='Prazo registado '+c['due'].strftime('%d/%m')
   if c['review_on']:c['hint']+=' · rever '+day_label(c['review_on'],today)
   c['reason']='Preparar antes do prazo; confirmar o estado ao abrir o assunto.'
   c['_priority']=50;buckets['antecipar'].append(c)
 if not selected:
  start=datetime.combine(today,time(),ZONE).astimezone(timezone.utc)
  for event in CalendarEvent.query.filter_by(user_id=user_id,is_completed=False).filter(CalendarEvent.starts_at>=start,CalendarEvent.starts_at<start+timedelta(days=8)).order_by(CalendarEvent.starts_at).all():
   stamp=aware(event.starts_at).astimezone(ZONE)
   buckets['antecipar'].append(dict(key='event:'+str(event.id),id=event.id,kind='event',title=short(event.title),account_id=None,
       hint=day_label(stamp.date(),today).capitalize()+' · '+stamp.strftime('%H:%M'),reason='Compromisso registado na agenda.',
       due=stamp.date(),_priority=20,_stamp=aware(event.starts_at)))
 buckets['intervir'].sort(key=lambda c:(c['_priority'],-c['_stamp'].timestamp()))
 buckets['aguardar'].sort(key=lambda c:(c.get('_later',False),c['_priority'],-c['_stamp'].timestamp()))
 buckets['antecipar'].sort(key=lambda c:(c.get('due') or today+timedelta(days=366),c['_priority']))
 requested_view=request.args.get('view','') if has_request_context() else ''
 expanded='aguardar' if waiting_page else requested_view if requested_view in buckets else ''
 page=max(1,min(request.args.get('page',1,type=int) or 1,100000)) if has_request_context() else 1
 sections=[]
 for key,title,description,limit in [('intervir','Onde intervir','Decisões e respostas que dependem de ti.',3),('aguardar','O que estou a aguardar','Pedidos feitos à equipa e a outras pessoas.',4),('antecipar','O que devo antecipar','Preparar compromissos e evitar urgências.',4)]:
  if key=='aguardar':
   from cortex.awaited_people import organise,summary
   if expanded==key:
    person_filter=request.args.get('person','') if has_request_context() else ''
    grouped=organise(user_id,buckets[key],rows,True,page,person_filter)
   elif compact_waiting:grouped=dict(rows=[],total=len(buckets[key]),more=True)
   else:grouped=summary(user_id,buckets[key],rows)
   sections.append(dict(key=key,title='A aguardar' if expanded!=key else 'A aguardar · por pessoa',description='Pedidos com maior prioridade ou controlo já devido.' if expanded!=key else 'Todos os pedidos e acompanhamentos, organizados por pessoa.',page=page,**grouped))
   continue
  all_rows=buckets[key]
  current=[c for c in all_rows if not c.get('_later')] if key=='aguardar' and expanded!=key else all_rows
  offset=(page-1)*25 if expanded==key else 0
  visible=current[offset:offset+(25 if expanded==key else limit)]
  sections.append(dict(key=key,title=title,description=description,rows=visible,total=len(all_rows),
      more=len(all_rows)>len(visible),page=page,previous=expanded==key and page>1,next=expanded==key and offset+25<len(all_rows)))
 return dict(waiting_page=waiting_page,today=today,sections=sections,expanded=expanded,selected_company=selected,
     service_warning=any(not h['ok'] for h in account_health(user_id)))

def proposal_for(user_id,item_id):
 from cortex.focus_engine import panel_data
 return next((c['proposal'] for c in panel_data(user_id,limit=None)['suggestions'] if c['item'].id==item_id),None)


