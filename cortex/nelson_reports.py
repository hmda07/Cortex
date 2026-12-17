"""Strict parser for complete PRIMAVERA sales summaries; decimal arithmetic only."""
import re
import unicodedata
from datetime import datetime
from decimal import Decimal


def normal(text):
    return ''.join(c for c in unicodedata.normalize('NFKD',text.casefold()) if not unicodedata.combining(c))


NUMBER=r'-?(?:\d{1,3}(?:[ .\u00a0]\d{3})+|\d+),\d{2}'


def money(text):
    return Decimal(text.replace(' ','').replace('\u00a0','').replace('.','').replace(',','.'))


def display(value):
    return format(value,',.2f').replace(',','_').replace('.',',').replace('_',' ')


def sales_summary(text, company, start, until):
    norm=normal(text)
    if 'documentos emitidos de vendas' not in norm or 'valores em akz' not in norm:
        return None
    header=re.search(r'([^\n]+)\nDocumentos Emitidos de Vendas',text,re.I)
    if not header or normal(company) not in normal(header.group(1)):
        return None
    ranges=set(re.findall(r'\((\d{2}/\d{2}/\d{4})\s+at[eé]\s+(\d{2}/\d{2}/\d{4})\)',text,re.I))
    if len(ranges)!=1:
        return None
    a,b=next(iter(ranges))
    first=datetime.strptime(a,'%d/%m/%Y').date();last=datetime.strptime(b,'%d/%m/%Y').date()
    if first!=start or not first<=last<=until:
        return None
    pages=[(int(a),int(b)) for a,b in re.findall(r'P[aá]g\.\s*(\d+)/(\d+)',text,re.I)]
    if not pages or len({b for _,b in pages})!=1 or len(pages)!=pages[0][1] or {a for a,_ in pages}!=set(range(1,pages[0][1]+1)):
        return None
    doc_types=set(re.findall(r'(?<![A-Z])([A-Z]{2,4})\s+\d{4}[A-Z]/\d+',text))
    if not doc_types or not doc_types<={'FA','FR','NC'}:
        return None
    groups={};general=None;quotes=[]
    for line in text.splitlines():
        label=' '.join(normal(line).split())
        if label.startswith('total factura/recibo '): key='FR'
        elif label.startswith('total factura '): key='FA'
        elif label.startswith('total nota credito '): key='NC'
        elif 'total geral' in label: key='GENERAL'
        else: continue
        values=[money(v) for v in re.findall(NUMBER,line)]
        if len(values)!=6 or (key in groups) or (key=='GENERAL' and general is not None):
            return None
        if key=='GENERAL':general=values
        else:groups[key]=values
        quotes.append(line)
    if general is None or set(groups)!=doc_types:
        return None
    if any(sum((v[i] for v in groups.values()),Decimal(0))!=general[i] for i in range(6)):
        return None
    # The supported extraction has a zero fourth field; unfamiliar layouts fail closed.
    if general[3]!=0 or general[0]-general[2]+general[1]+general[5]!=general[4]:
        return None
    return dict(start=first.isoformat(),until=last.isoformat(),currency='AKZ',
                total=display(general[4]),vat=display(general[1]),without_vat=display(general[4]-general[1]),
                credits=display(groups.get('NC',[Decimal(0)]*6)[4]),pages=pages[0][1],quote='\n'.join(quotes))
