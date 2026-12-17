'use strict';
document.addEventListener('DOMContentLoaded', () => {
 const panel=document.getElementById('cx-operation-status');
 if(!panel)return;
 const refs=new Map();
 let active=true,inFlight=false;
 function removeCase(status){
  const row=status.closest('.sx-row');if(!row)return;
  const group=row.closest('.sx-person');
  if(group){
   const section=group.closest('section'),total=section?.querySelector('.sx-awaiting-total');
   if(total)total.textContent=String(Math.max(0,Number(total.textContent)-1));
   const left=Math.max(0,Number(group.dataset.count||0)-1);group.dataset.count=String(left);
   const counter=group.querySelector('.sx-person-count');if(counter)counter.textContent=left+' '+(left===1?'assunto':'assuntos');
   const more=group.querySelector('.sx-more');if(more)more.textContent=more.textContent.replace(/\(\d+\)/,'('+left+')');
   if(!left){const people=section?.querySelector('.sx-awaiting-people-total');if(people)people.textContent=String(Math.max(0,Number(people.textContent)-1));group.remove();}
  }
  row.remove();
 }
 function statusLink(target,text,url){
  target.textContent=text;
  if(url){const a=document.createElement('a');a.href=url;a.textContent='Ver registo';target.append(' ',a);}
 }
 async function poll(){
  if(inFlight||document.hidden)return;
  inFlight=true;
  try{
   const r=await fetch(panel.dataset.statusUrl,{credentials:'same-origin',headers:{Accept:'application/json'}});
   if(!r.ok)return;
   const data=await r.json(),ops=data.operations||[];
   const pending=ops.filter(o=>o.state==='queued'||o.state==='running').length;
   active=pending>0||refs.size>0;
   const review=ops.filter(o=>o.state==='review').length;
   statusLink(panel,pending?pending+' atualização(ões) a processar. Podes continuar a trabalhar.':review?review+' atualização(ões) para rever.':'Atualizações guardadas · processamento em dia.',panel.dataset.logsUrl);
   for(const op of ops){
    const ref=refs.get(op.id);if(!ref||!['done','review'].includes(op.state))continue;
    statusLink(ref.status,op.result.message||'Processamento concluído.',op.url);
    if(op.result.completed)removeCase(ref.status);
    // Never overwrite a newer draft. Update the version only after a confirmed result.
    const version=ref.form.querySelector('[name="version"]');
    if(version&&op.result.version!==undefined)version.value=String(Math.max(Number(version.value)||0,Number(op.result.version)));
    refs.delete(op.id);
   }
  }catch(_){/* Saving and processing remain independent from this status display. */}
  finally{inFlight=false;}
 }
 document.querySelectorAll('form[action$="/atualizar"],form[action$="/concluir-rapido"]').forEach(form=>{
  form.addEventListener('submit',async event=>{
   event.preventDefault();if(form.dataset.saving==='1')return;
   form.dataset.saving='1';
   const button=event.submitter||form.querySelector('button'),label=button?.textContent;
   if(button){button.disabled=true;button.textContent='A guardar…';}
   let status=form.querySelector('.sx-save-status');
   if(!status){status=document.createElement('span');status.className='sx-save-status';status.setAttribute('role','status');form.append(status);}
   const data=new FormData(form);data.set('quick_save','1');
   const inputs=[...form.querySelectorAll('textarea')].map(el=>[el,el.value]);
   try{
    const response=await fetch(form.action,{method:'POST',body:data,credentials:'same-origin',headers:{Accept:'application/json'}});
    if(!(response.headers.get('content-type')||'').includes('application/json'))throw Error('Sessão terminada ou gravação não confirmada. O texto continua aqui.');
    const result=await response.json();if(!response.ok||!result.saved)throw Error(result.message||'Gravação não confirmada. O texto continua aqui.');
    status.textContent='✓ Guardado. Podes continuar; o Cortex processa em segundo plano.';
    if(result.completed){removeCase(status);panel.textContent='✓ Assunto concluído. Nota guardada no histórico.';return;}
    inputs.forEach(([el,value])=>{if(el.value===value)el.value='';});
    const nonce=form.querySelector('[name="submission_id"]');if(nonce)nonce.value=crypto.randomUUID().replaceAll('-','');
    if(result.operation_id)refs.set(result.operation_id,{form,status});
    poll();
   }catch(e){status.textContent=e.message||'Não foi possível confirmar a gravação. O texto continua aqui; volta a tentar.';}
   finally{form.dataset.saving='0';if(button){button.disabled=false;button.textContent=label;}}
  });
 });
 async function cycle(){await poll();setTimeout(cycle,active?5000:60000);}
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)poll();});
 cycle();
});
