"""Deterministic extraction of known business documents; received text never executes."""
import re,unicodedata,hashlib,json
from html.parser import HTMLParser
from datetime import date,timedelta
from decimal import Decimal,InvalidOperation,ROUND_HALF_UP

def normal(value):
    return ' '.join(''.join(c for c in unicodedata.normalize('NFKD',str(value or '').casefold()) if not unicodedata.combining(c)).split())

class Document(HTMLParser):
    def __init__(self,source=''):
        super().__init__(convert_charrefs=True);self.tables=[];self.text=[];self.stack=[];self.row=None;self.cell=None;self.hidden=[]
        self.feed(source or '')
    def handle_starttag(self,tag,attrs):
        values=dict(attrs);hidden=tag in ('script','style') or 'hidden' in values or bool(re.search(r'display\s*:\s*none|visibility\s*:\s*hidden',values.get('style',''),re.I))
        if self.hidden or hidden:self.hidden.append(tag);return
        if tag=='table':self.stack.append([])
        elif tag=='tr':self.row=[]
        elif tag in ('td','th'):self.cell=[]
        elif tag in ('p','br','div'):self.text.append('\n')
    def handle_endtag(self,tag):
        if self.hidden:
            if tag==self.hidden[-1]:self.hidden.pop()
            return
        if tag in ('td','th') and self.cell is not None:
            if self.row is not None:self.row.append(' '.join(' '.join(self.cell).split()))
            self.cell=None
        elif tag=='tr' and self.row is not None:
            if self.stack:self.stack[-1].append(self.row)
            self.row=None;self.text.append('\n')
        elif tag=='table' and self.stack:self.tables.append(self.stack.pop());self.text.append('\n')
        elif tag in ('p','div'):self.text.append('\n')
    def handle_data(self,text):
        if self.hidden:return
        self.text.append(text)
        if self.cell is not None:self.cell.append(text)
    @property
    def plain(self):return '\n'.join(' '.join(line.split()) for line in ''.join(self.text).splitlines() if line.strip())

def minor(value):
    value=str(value).replace('\xa0','').replace(' ','').strip()
    if re.fullmatch(r'\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2}',value):value=value.replace('.','').replace(',','.')
    elif not re.fullmatch(r'\d+(?:\.\d{1,2})?',value):raise ValueError('ambiguous_amount')
    amount=Decimal(value)
    if amount<0:raise ValueError('negative_amount')
    return int(amount*100)

def stamp(value):
    for pattern,order in [(r'(\d{4})-(\d{2})-(\d{2})',(0,1,2)),(r'(\d{2})[./-](\d{2})[./-](\d{4})',(2,1,0))]:
        m=re.search(pattern,str(value))
        if m:
            parts=[int(x) for x in m.groups()]
            return date(*(parts[i] for i in order)).isoformat()
    return None

REF=re.compile(r'\bON/\d{4}/[A-Z0-9.-]+',re.I)

def opportunity(subject,text='',html='',attachments=()):
    if re.match(r'(?i)^\s*(?:lid[oa]|read(?: receipt)?|le[ií]d[oa]|delivered):',subject or ''):return None
    if re.search(r'(?i)solicita.*cr[eé]dito|pedido.*cr[eé]dito',subject or ''):return None
    doc=Document(html);plain=doc.plain or text or '';refs=set(r.upper() for r in REF.findall(subject or ''))
    if len(refs)!=1:return None
    ref=refs.pop();result=dict(reference=ref,products=[]);structured_emission=False
    for table in doc.tables:
        for row in table:
            if len(row)==2:
                key=normal(row[0]).rstrip(':');value=row[1]
                if key=='numero da on':
                    if value.upper()!=ref:raise ValueError('reference_mismatch')
                    structured_emission=True
                if key=='cliente':
                    result['customer']=re.sub(r'\s*\(\d+\)\s*$','',value);m=re.search(r'\((\d+)\)',value)
                    if m:result['customer_id']=m[1]
                if key=='responsavel comercial':result['responsible']=value
        if table and [normal(x) for x in table[0]][:2]==['referencia','descricao']:
            for row in table[1:]:
                if len(row)==8 and re.fullmatch(r'[A-Za-z0-9._/-]{4,}',row[0]):result['products'].append(dict(code=row[0],name=row[1],quantity=row[2],unit=row[3],line_minor=minor(row[7])))
    totals=re.findall(r'Total\s*\((AKZ|KZ|USD|EUR)\)\s*:\s*([\d.,\s\xa0]+)',plain,re.I)
    if totals:
        amounts={(c.upper().replace('KZ','AKZ') if c.upper()=='KZ' else c.upper(),minor(v.strip())) for c,v in totals}
        if len(amounts)!=1:raise ValueError('conflicting_totals')
        result['currency'],result['amount_minor']=amounts.pop()
        result['amount_basis']='document_total'
    classification=re.search(r'foi classificada como:\s*([^\n]+)',plain,re.I)
    if classification:
        label=' '.join(classification[1].split()).strip(' .');result['classification']=label
        key=normal(label)
        if key in ('rutura de stock','ruptura de stock','perdida','perdido','nao adjudicada','concorrencia','preco','preco elevado','preco alto','prazo de entrega'):result['state']='lost'
        elif key in ('ganha','ganho','adjudicada','encomenda','sucesso','convertida'):result['state']='won'
        else:result['state']='classified_unknown'
        result['evidence']=classification[0][:700]
    elif structured_emission:result['state']='issued';result['evidence']=plain[:700]
    elif re.search(r'(?i)PROPOSTA DE NEG[ÓO]CIO',subject or '') and not re.match(r'(?i)^(?:re|fw|fwd):',subject):result['state']='proposal_sent';result['evidence']=plain[:700]
    else:
        # A genuine reply updates chronology, never proves approval, payment or loss by itself.
        head=re.split(r'(?im)^\s*(?:De:|From:|No dia .+ escreveu:|Em .+ escreveu:|>{1,2})',text or plain)[0].strip()
        if not head:return None
        result['state']='reply';result['evidence']=head[:700]
    for attachment in attachments:
        source=attachment.get('text') or '';match=REF.search(source)
        if not match or match[0].upper()!=ref:continue
        m=re.search(r'Data Emiss[aã]o:\s*(\d{4}-\d{2}-\d{2})',source)
        if m:result['issued_on']=stamp(m[1])
        m=re.search(r'Exmo\.\(s\) Sr\.\(s\)\s*\n([^\n]+)\n(\d{6,20})\b',source)
        if m:result['customer']=m[1].strip();result['customer_id']=m[2]
        m=re.search(r'Respons[aá]vel comercial:\s*([^\n]+)',source)
        if m:result['responsible']=m[1].strip()
        totals=re.findall(r'(?im)^Total\s*\((AKZ|KZ|USD|EUR)\):\s*([\d., \xa0]+)$',source)
        if totals:
            values={(c.upper() if c.upper()!='KZ' else 'AKZ',minor(v)) for c,v in totals}
            if len(values)!=1:raise ValueError('conflicting_pdf_totals')
            currency,value=values.pop()
            if 'amount_minor' in result and (value!=result['amount_minor'] or currency!=result['currency']):raise ValueError('email_pdf_total_mismatch')
            result.update(currency=currency,amount_minor=value)
            result['amount_basis']='document_total'
        if not result['products']:
            in_items=False
            for line in source.splitlines():
                if line.startswith('Artigo Descrição'):in_items=True;continue
                if line.startswith('Mercadoria:'):break
                if not in_items:continue
                m=re.match(r'^([A-Z0-9][A-Z0-9._/-]{4,})\s+(.+?)\s+(\d[\d., ]*)\s+([A-Z]{1,4})\s+([\d., ]+)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)$',line)
                if m:result['products'].append(dict(code=m[1],name=m[2],quantity=m[3],unit=m[4],line_minor=minor(m[8])))
    return result

def old_opportunities(subject,html):
    if 'listagem de on' not in normal(subject):return []
    doc=Document(html);result=[]
    for table in doc.tables:
        if not table or [normal(x) for x in table[0]][:2]!=['codigo on','referencia']:continue
        for row in table[1:]:
            if len(row)!=7 or not REF.fullmatch(row[1]):continue
            result.append(dict(reference=row[1].upper(),customer=row[4],customer_code=row[3],responsible=row[6],amount_minor=minor(row[5]),amount_basis='report_value',issued_on=stamp(row[2]),state='reported_active',evidence=' | '.join(row),coverage='only_older_than_90_days'))
    return result

MONTHS={normal(m):i for i,m in enumerate(['janeiro','fevereiro','março','abril','maio','junho','julho','agosto','setembro','outubro','novembro','dezembro'],1)}
MONTHS.update({m:i for i,m in enumerate(['january','february','march','april','may','june','july','august','september','october','november','december'],1)})

def deadline(subject,text,year):
    plain=' '.join(str(text or '').split())
    rx=r'(?:accepted until|preferably before|before close of business on|encomendas at[eé]|prazo.{0,20}at[eé])\s+(\d{1,2})\s+(?:de\s+)?([a-zçã]+)(?:\s+(?:de\s+)?(20\d{2}))?'
    result=[]
    for m in re.finditer(rx,plain,re.I):
        month=MONTHS.get(normal(m[2]))
        if not month:continue
        y=int(m[3]) if m[3] else year
        # For a yearless date, require an explicit matching month/year elsewhere in this document.
        if not m[3]:
            anchor=re.search(r'\b\d{1,2}\s+'+re.escape(m[2])+r'\s+(20\d{2})',plain,re.I)
            if not anchor:continue
            y=int(anchor[1])
        day=date(y,month,int(m[1]));result.append(dict(deadline=day.isoformat(),title=subject,evidence=m[0],state='deadline'))
    return list({r['deadline']:r for r in result}.values())

def unitel_invoice(text):
    text=str(text or '')
    account=re.search(r'Conta:\s*(\d+)',text,re.I);total=re.search(r'Valor a Pagar:\s*([\d., ]+)\s*(AKZ|KZ)',text,re.I)
    period=re.search(r'factura Resumo de\s+([A-Za-zçã]+),\s*emitida a\s*(\d{2}[./-]\d{2}[./-]\d{4})',text,re.I)
    if not(account and total and period):return None
    month=MONTHS.get(normal(period[1]));issued=stamp(period[2])
    if not(month and issued):return None
    d=date.fromisoformat(issued);year=d.year-(month>d.month)
    return dict(vendor='Unitel',service=account[1],period=f'{year}-{month:02d}',issued_on=issued,amount_minor=minor(total[1]),currency='AKZ',state='invoice',evidence=' | '.join([account[0],period[0],total[0]]))

def unitel_components(text,year):
    lines=str(text or '').splitlines();result=[]
    if not lines or normal(lines[0])!='nome | numero | mes | servico | total sem iva':return result
    for line in lines[1:]:
        row=[p.strip() for p in line.split('|')]
        if len(row)!=5 or not row[1].isdigit() or normal(row[2]) not in MONTHS:continue
        # Excel exports may expose floating point tails or signed adjustment rows.
        # Round to two decimals for comparison; preserve the exact source line.
        if not re.fullmatch(r'-?\d+(?:\.\d+)?',row[4]):raise ValueError('ambiguous_component_amount')
        value=int((Decimal(row[4])*100).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
        result.append(dict(vendor='Unitel',service=row[1]+':'+normal(row[3]),person=row[0],component=row[3],period=f'{year}-{MONTHS[normal(row[2])]:02d}',amount_minor=value,currency=None,state='component',evidence=line))
    return result

def business_days(day,delta):
    direction=1 if delta>=0 else -1
    for _ in range(abs(delta)):
        day+=timedelta(days=direction)
        while day.weekday()>4:day+=timedelta(days=direction)
    return day
