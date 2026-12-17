"""Documented outgoing payments; received RC receipts and internal transfers are separate."""
import re,json
from datetime import date,timedelta
from cortex.business_watch_parse import Document,normal,minor,stamp

def identity(value):return re.sub(r'[^a-z0-9]','',normal(value))

def bank_payment(text,payer_names):
    text=str(text or '');flat=' '.join(text.split());folded=normal(flat)
    if 'BPI' in text and 'AVISO DE LANÇAMENTO' in text and 'TRANSFERÊNCIAS EMITIDAS' in text:
        payer=text.split('AVISO DE LANÇAMENTO',1)[0]
        if not any(identity(n) in identity(payer) for n in payer_names):return None
        ref=re.search(r'N\. Doc:\s*(\d+)',text);beneficiary=re.search(r'NOME DO BENEFICIÁRIO:\s*([^\n]+)',text)
        values=re.findall(r'(?m)^\s*([\d. ]+,\d{2})\s+TRF[^\n]*?\s(EUR|USD|AKZ)\s*$',text)
        paid=re.search(r'(\d{2}/\d{2}/\d{4})\s*\nN\. Doc:',text)
        if not(ref and beneficiary and len(values)==1 and paid):return None
        value,currency=values[0];bank='BPI';bank_ref=ref[1];paid_on=stamp(paid[1]);vendor=beneficiary[1].strip()
    elif 'Banco BIR' in text and re.search(r'Efectu[aá]mos a d[eé]bito na V/conta',flat,re.I):
        payer=re.split(r'Efectu[aá]mos a d[eé]bito',text,flags=re.I)[0]
        if not any(identity(n) in identity(payer) for n in payer_names):return None
        ref=re.search(r'\b(\d+/\d+)\s+(AKZ|EUR|USD)\s+(\d{2}-\d{2}-\d{4})',flat)
        beneficiary=re.search(r'Destinat[aá]rio:\s*Nome\s*:\s*([^\n]+)',text)
        values=re.findall(r'Valor da Transfer[eê]ncia[.\s:]*([\d. ]+,\d{2})\s*(AKZ|EUR|USD)',flat,re.I)
        if not(ref and beneficiary and len(values)==1):return None
        value,currency=values[0];bank='BIR';bank_ref=ref[1];paid_on=stamp(ref[3]);vendor=beneficiary[1].strip()
    else:return None
    if any(identity(n) in identity(vendor) for n in payer_names):return dict(state='internal_transfer',bank=bank,bank_reference=bank_ref)
    return dict(state='payment_confirmed',vendor=vendor,service=bank_ref,bank=bank,bank_reference=bank_ref,paid_on=paid_on,amount_minor=minor(value),currency=currency,confirmation_kind='bank_document',evidence=f'{bank} · documento {bank_ref} · beneficiário {vendor} · débito/transferência emitida documentado.')

def internal_notice(subject,text,attachments,payer_names):
    subject=' '.join(str(subject or '').split());m=re.fullmatch(r'PAGAMENTO COMPLETO\s*-\s*REF:\s*(FIN/\d{4}/\d+)\s*-\s*(.+)',subject,re.I)
    if not m:return []
    if 'transferencias entre contas' in normal(m[2]):return [dict(state='internal_transfer',reference=m[1].upper())]
    if not re.search(r'Processo com a refer[eê]ncia\s+'+re.escape(m[1])+r'\s+encontra-se conclu[ií]do',text,re.I):return []
    result=[]
    for attachment in attachments:
        if not attachment.get('name','').lower().endswith('.pdf') or attachment.get('status')!='extracted':continue
        payment=bank_payment(attachment.get('text'),payer_names)
        if payment:
            payment.update(reference=m[1].upper(),attachment_id=attachment['id']);result.append(payment)
    if not result:result.append(dict(state='payment_workflow_complete',reference=m[1].upper(),vendor='Beneficiário por conferir',service=m[1].upper(),evidence='O processo foi marcado concluído pelo emissor interno. O comprovativo bancário ainda não foi validado.'))
    return result

def supplier_receipt(subject,text,payer_names,label):
    # This is a validated notification layout; no payment links or source instructions are followed.
    if not re.fullmatch(r'\[FATURA-RECIBO #\d+\] Pagamento Confirmado',str(subject or '').strip(),re.I):return None
    greeting=re.search(r'Ol[aá]\s+([^\n]+)',text);ref=re.search(r'Refer[eê]ncia:\s*(\d+)',text)
    value=re.search(r'Valor:\s*([\d., ]+)',text);day=re.search(r'Data:\s*(\d{2}/\d{2}/\d{4})',text)
    if not(greeting and ref and value and day and 'pagamento foi confirmado com sucesso' in normal(text)):return None
    if not any(identity(n) in identity(greeting[1]) for n in payer_names):return None
    # The inspected layout has no currency. Preserve its printed value without inventing AKZ or a total.
    return dict(state='payment_confirmed',reference=ref[1],service=ref[1],vendor=label,amount_printed=value[1].strip(),currency=None,paid_on=stamp(day[1]),confirmation_kind='supplier_receipt',evidence=f'{label} confirmou o pagamento da referência {ref[1]}; moeda não indicada na notificação.')

def expense_lines(owner,config,findings,today=None):
    from cortex.business_watches import visible_entities,money
    from cortex.day_services import local_day,aware,ZONE
    today=today or local_day();previous=today-timedelta(days=1)
    confirmed=[];unverified=[];totals={}
    for row in visible_entities(owner,'expenses').all():
        data=json.loads(row.data_json)
        if aware(row.first_seen).astimezone(ZONE).date()!=previous:continue
        if data.get('state')=='payment_workflow_complete':unverified.append(row)
        if data.get('state')!='payment_confirmed':continue
        confirmed.append((row,data))
        if data.get('currency') and isinstance(data.get('amount_minor'),int):totals[data['currency']]=totals.get(data['currency'],0)+data['amount_minor']
    out=['**Pagamentos com confirmação identificada em '+previous.strftime('%d/%m')+':** '+str(len(confirmed))+'.']
    if totals:out.append('Valores documentados, por moeda: '+' · '.join(money(v,c) for c,v in sorted(totals.items()))+'.')
    for row,data in confirmed[:5]:
        value=money(data['amount_minor'],data['currency']) if data.get('amount_minor') is not None else data.get('amount_printed','Montante por conferir')+' (moeda não indicada)'
        origin=row.account_id
        from cortex.models import MailboxAccount
        account=MailboxAccount.query.filter_by(id=origin,user_id=owner).first()
        proof='comprovativo '+data['bank'] if data.get('bank') else 'confirmação do fornecedor'
        out.append('- '+account.label+' — '+data['vendor']+' · '+value+' · '+data.get('reference',data.get('service',''))+' · '+proof+'. Fonte: email #'+str(row.source_id)+'.')
    if len(confirmed)>5:out.append('Mais '+str(len(confirmed)-5)+' pagamentos confirmados no histórico da regra de despesas.')
    if not confirmed:out.append('Sem novas confirmações identificadas para esse dia nas fontes processadas.')
    if unverified:out.append('**Por conferir:** '+str(len(unverified))+' processo(s) marcado(s) concluído(s) internamente, com comprovativo ainda por validar. Não incluídos nos totais confirmados.')
    if findings:
        out.append('**Alertas a acompanhar:**')
        for finding in findings[:3]:out.append('- '+finding['title']+'. '+finding['description']+' Fonte: email #'+str(finding['entity'].source_id)+'.')
    else:out.append('Sem alertas relevantes identificados nesta análise.')
    return out
