"""The daily email starts with business, expenses, receipts and supplier deadlines."""
import re

OPENING=('Negócios em cima da mesa','Despesas a acompanhar','Recebimentos','Prazos de fornecedores')

def category(heading):
    if heading in ('Análise das ON','Negócios em cima da mesa'):return OPENING[0]
    if heading in ('Despesas','Despesas a acompanhar'):return OPENING[1]
    if re.fullmatch(r'Recebimentos(?: por recibos)?(?:\s*[—–-]\s*.*)?',heading):return OPENING[2]
    if heading=='Prazos de fornecedores':return OPENING[3]
    return None

def opening_sections(body):
    before=str(body or '').split('\nDados consultados',1)[0]
    headings=list(re.finditer(r'(?m)^## (.+?)\s*$',before));found={}
    for i,m in enumerate(headings):
        name=category(m[1])
        if not name:continue
        content=before[m.end():headings[i+1].start() if i+1<len(headings) else len(before)].strip()
        content=re.sub(r'(?m)^Cobertura destas análises:.*(?:\n|$)','',content).strip()
        if name==OPENING[2] and re.search(r'\d{2}/\d{2}/\d{4}',m[1]):content='Dia '+re.search(r'\d{2}/\d{2}/\d{4}',m[1])[0]+'\n'+content
        found.setdefault(name,[]).append(content)
    return [(name,'\n\n'.join(found[name])) for name in OPENING if name in found]

def reorder_body(body):
    body=str(body or '');sections=opening_sections(body)
    if not sections:return body
    before,sep,footer=body.partition('\nDados consultados')
    headings=list(re.finditer(r'(?m)^## (.+?)\s*$',before));parts=[];end=0
    for i,m in enumerate(headings):
        if category(m[1]):
            parts.append(before[end:m.start()]);end=headings[i+1].start() if i+1<len(headings) else len(before)
    parts.append(before[end:]);rest=''.join(parts).strip()
    m=re.search(r'(?m)^## ',rest)
    intro,remaining=(rest[:m.start()].strip(),rest[m.start():].strip()) if m else (rest,'')
    result='\n\n'.join(p for p in [intro,*['## '+name+'\n\n'+text for name,text in sections],remaining] if p)
    return result+(sep+footer if sep else '')

def replace_opening(body,new_opening):
    before,sep,footer=str(body or '').partition('\nDados consultados')
    headings=list(re.finditer(r'(?m)^## (.+?)\s*$',before));parts=[];end=0
    for i,m in enumerate(headings):
        if category(m[1]):parts.append(before[end:m.start()]);end=headings[i+1].start() if i+1<len(headings) else len(before)
    parts.append(before[end:]);rest=''.join(parts).strip()
    return reorder_body(rest+'\n\n'+new_opening+(sep+footer if sep else ''))
