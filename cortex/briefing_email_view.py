"""A conservative, table-based HTML email with a complete plain-text alternative."""
import html,json,os,re
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from cortex.briefing_priority import opening_sections

SECTION_NAMES=('Intervir hoje','A aguardar','Antecipar')

def display_day(value):
    try:return date.fromisoformat(value).strftime('%d/%m/%Y')
    except (TypeError,ValueError):return value

def brief(value,maximum):
    value=' '.join(str(value or '').split())
    return value if len(value)<=maximum else value[:maximum-1].rsplit(' ',1)[0]+'…'

def control_text(card):
    value=card.get('Condição de alerta','')
    value=re.sub(r'^(?:voltar a )?alertar se[\s,]*','',value,flags=re.I)
    day=display_day(card.get('Próximo controlo') or card.get('Próximo controlo proposto') or '')
    if day:
        short_day=day[:5]
        value=re.sub(r'^(?:(?:no|após o) controlo (?:de|do dia) |até |em |no dia )'+re.escape(short_day)+r'(?:/\d{4})?[\s,]*','',value,flags=re.I)
    return brief(value,160)

def legacy_html(value):
    lines=[]
    for line in str(value or '').splitlines():
        full_list=re.fullmatch(r'Lista completa de produtos:\s*(https://\S+)',line)
        allowed=public_url() if full_list else ''
        if full_list and allowed and full_list[1].startswith(allowed+'/regras/analises/opportunities?'):
            lines.append('<p style="margin:8px 0"><a href="'+html.escape(full_list[1],quote=True)+'" style="color:#176b64">Ver lista completa de produtos →</a></p>')
            continue
        heading=re.match(r'^\s*(#{1,6})\s+(.*)$',line)
        text=heading[2] if heading else re.sub(r'^\s*[-*]\s+','',line)
        text=html.escape(text,quote=True)
        text=re.sub(r'\*\*(.+?)\*\*',r'<strong>\1</strong>',text)
        if heading:lines.append('<h2 style="font-size:18px;margin:19px 0 8px;color:#183847">'+text+'</h2>')
        elif text:lines.append('<p style="margin:8px 0;line-height:1.6">'+text+'</p>')
    return ''.join(lines)


def on_groups(body):
    """Keep each ON and its product context in a single email block."""
    groups=[]
    for line in str(body or '').splitlines():
        clean=line.strip()
        if not clean:continue
        if clean.startswith('- '):groups.append([clean])
        elif groups and isinstance(groups[-1],list) and (clean.startswith('**Produtos:**') or clean.startswith('Lista completa de produtos:')):
            groups[-1].append(clean)
        else:groups.append(clean)
    return groups

def opening_html(name,body):
    if name!='Negócios em cima da mesa':return legacy_html('## '+name+'\n'+body)
    parts=[legacy_html('## '+name)]
    for group in on_groups(body):
        if isinstance(group,str):parts.append(legacy_html(group));continue
        parts.append('<table role="presentation" data-on-card="1" width="100%" cellspacing="0" cellpadding="0" style="margin:9px 0;border:1px solid #dce5eb;border-radius:7px;background:#fff"><tr><td style="padding:5px 12px">'+legacy_html('\n'.join(group))+'</td></tr></table>')
    return ''.join(parts)

def opening_plain(name,body):
    if name!='Negócios em cima da mesa':return re.sub(r'(?m)^#{1,6} ', '', body).replace('**','')
    return '\n\n'.join(('\n'.join([group[0]]+['  '+line for line in group[1:]]) if isinstance(group,list) else group).replace('**','') for group in on_groups(body))

def public_url():
    from flask import current_app,has_app_context
    value=(current_app.config.get('CORTEX_PUBLIC_URL','') if has_app_context() else '') or os.environ.get('CORTEX_PUBLIC_URL','')
    if not value:
        try:value=json.loads((Path(__file__).resolve().parent.parent/'instance/briefing_email.json').read_text(encoding='utf-8')).get('public_url','')
        except (OSError,ValueError,TypeError):value=''
    parts=urlsplit(str(value))
    return str(value).rstrip('/') if parts.scheme=='https' and parts.netloc and not parts.username and not parts.password and not parts.query and not parts.fragment else ''

def parse(body):
    sections={name:[] for name in SECTION_NAMES};footer=[];section=None;card=None;in_footer=False
    if not str(body).startswith('Preparação executiva · Cortex'):return None
    for line in body.splitlines()[2:]:
        line=line.strip()
        if line=='Dados consultados':in_footer=True;card=None;continue
        if in_footer:
            if line:footer.append(line)
            continue
        if line.startswith('## '):section=line[3:] if line[3:] in sections else None;card=None;continue
        if line.startswith('### ') and section:
            card={'title':line[4:]};sections[section].append(card);continue
        if card is not None and ': ' in line:
            key,value=line.split(': ',1);card[key]=value
    return sections,footer

def target(card,base):
    if not base:return '', ''
    match=re.fullmatch(r'#(\d+)',card.get('Caso Cortex',''))
    if match:return base+'/assuntos/'+match[1],'Abrir assunto'
    match=re.fullmatch(r'#(\d+)',card.get('Evento Cortex',''))
    if match:return base+'/agenda','Abrir agenda'
    match=re.search(r'email #(\d+)',card.get('Fonte',''))
    return (base+'/mail/messages/'+match[1],'Ver origem') if match else (base+'/prepare-day','Abrir no Cortex')

def business_text(briefing):
    match=re.search(r'(?ms)^## Análise das ON.*?(?=^## Recebimentos por recibos|^Dados consultados|\Z)',briefing.body or '')
    return match[0].strip() if match else ''


def receipt_text(briefing):
    match=re.search(r'(?ms)^## Recebimentos por recibos.*?(?=^Dados consultados|\Z)',briefing.body or '')
    return match[0].strip() if match else ''


def plain_text(briefing,base=''):
    parsed=parse(briefing.body or '')
    if not parsed:return None
    sections,footer=parsed
    if getattr(briefing,'user_id',None):
        from cortex.awaited_people import email_progress
        sections['A aguardar']=[email_progress(c,briefing.user_id) for c in sections['A aguardar'][:3]]
    lines=[briefing.title,'']
    for name,body in opening_sections(briefing.body):
        lines += [name.upper(),opening_plain(name,body),'']
    for name,cards in sections.items():
        if not cards:continue
        lines+=[name.upper()]
        if name=='A aguardar':
            from cortex.awaited_people import group_cards
            ordered=[]
            for group in group_cards(cards):
                ordered.append(dict(_person=group['name'],_total=len(group['cards'])));ordered.extend(group['cards'])
            cards=ordered
        for c in cards:
            if '_person' in c:
                lines+=['',c['_person']+' · '+str(c['_total'])+' assunto(s)'];continue
            lines+=['',c['title'],c.get('Empresa','')+' · '+c.get('Responsável','Por confirmar')]
            for key in ('Pedido em','Último seguimento','Última resposta','Estado de resposta','Último desenvolvimento','Porque agora','Próximo passo','Condição de alerta','Próximo controlo','Próximo controlo proposto','Estado','Fonte'):
                if c.get(key):lines.append(key+': '+str(display_day(c[key]) if key.startswith('Próximo controlo') else c[key]))
            link,label=target(c,base)
            if link:lines.append(label+': '+link)
        lines.append('')
    if not any(sections.values()):lines.append('Sem intervenções ou controlos úteis validados nesta seleção. Os restantes assuntos continuam no Cortex.')

    if footer:lines+=['DADOS CONSULTADOS']+footer
    if base:lines+=['','Todos os pedidos por pessoa: '+base+'/aguardar']
    lines+=['','Versão completa guardada no Cortex como memória privada.']
    return '\n'.join(lines)

def render_html(briefing,base='',palette=None,fallback_text=None):
    palette=palette or {};parsed=parse(briefing.body or '');escape=lambda s:html.escape(str(s or ''),quote=True)
    sections,footer=parsed if parsed else ({},[])
    if parsed and getattr(briefing,'user_id',None):
        from cortex.awaited_people import email_progress
        sections['A aguardar']=[email_progress(c,briefing.user_id) for c in sections['A aguardar'][:3]]
    counts=[len(sections.get(name,[])) for name in SECTION_NAMES]
    summary=' · '.join([f'{counts[0]} '+('decisão' if counts[0]==1 else 'decisões'),f'{counts[1]} '+('acompanhamento' if counts[1]==1 else 'acompanhamentos'),f'{counts[2]} '+('antecipação' if counts[2]==1 else 'antecipações')])
    title_match=re.match(r'^(.*?) [—–] (\d{2}/\d{2}/\d{4} \d{2}:\d{2})$',str(briefing.title))
    heading=title_match[1] if title_match else briefing.title
    date_line=title_match[2]+' · Angola' if title_match else ''
    content=[]
    opening=opening_sections(briefing.body) if parsed else []
    for name,body in opening:
        content.append('<tr><td style="padding:10px 24px 12px;font-size:13px;color:#334b5c">'+opening_html(name,body)+'</td></tr>')
    for index,(name,cards) in enumerate(sections.items()):
        if not cards:continue
        color=('#176b64','#5f6f80','#93642e')[index]
        content.append(f'<tr><td style="padding:24px 24px 10px"><h2 style="margin:0;font-size:19px;line-height:1.4;color:{color}">{escape(name)}</h2></td></tr>')
        if name=='A aguardar':
            from cortex.awaited_people import group_cards
            ordered=[]
            for group in group_cards(cards):
                ordered.append(dict(_person=group['name'],_total=len(group['cards'])));ordered.extend(group['cards'])
            cards=ordered
        for c in cards:
            if '_person' in c:
                content.append('<tr><td style="padding:8px 24px 9px;font-size:15px;color:#234852"><strong>'+escape(c['_person'])+'</strong><span style="font-size:11px;color:#6b7f8b"> · '+str(c['_total'])+' '+('assunto' if c['_total']==1 else 'assuntos')+'</span></td></tr>');continue
            badges=[]
            for company in c.get('Empresa','Origem por identificar').split(' / '):
                origin_color=palette.get(company,'#526779');origin_color=origin_color if re.fullmatch(r'#[0-9a-fA-F]{6}',origin_color) else '#526779'
                badges.append(f'<span style="display:inline-block;padding:3px 7px;margin:0 5px 4px 0;border:1px solid {origin_color};border-radius:4px;color:{origin_color};font-size:11px;font-weight:700">{escape(company)}</span>')
            if c.get('Estado')=='por confirmar':badges.append('<span style="font-size:10px;color:#84672f">Estado por confirmar</span>')
            details=f'<p style="margin:5px 0 0;font-size:12px;color:#5d7080">{escape(brief(c.get("Responsável","Por confirmar"),120))}</p>'
            if name=='A aguardar':
                dates=['Pedido '+c['Pedido em']] if c.get('Pedido em') else []
                if c.get('Último seguimento'):dates.append('Seguimento '+c['Último seguimento'])
                if c.get('Última resposta'):dates.append('Resposta '+c['Última resposta'])
                if c.get('Estado de resposta','').startswith('Sem resposta'):dates.append('Sem resposta identificada')
                details='<p style="margin:5px 0 0;font-size:11px;color:#657b85">'+escape(' · '.join(dates))+'</p>' if dates else ''
            details+=f'<p style="margin:8px 0 0;font-size:14px;line-height:1.5;color:#334b5c">{escape(brief(c.get("Último desenvolvimento",""),190))}</p>'
            if name!='A aguardar' and c.get('Porque agora'):details+=f'<p style="margin:7px 0 0;font-size:13px;line-height:1.5;color:#536b7b"><strong>Porque agora:</strong> {escape(c["Porque agora"])}</p>'
            if name!='A aguardar' or not c.get('Condição de alerta'):details+=f'<p style="margin:10px 0 0;padding-top:9px;border-top:1px solid #edf1f4;font-size:14px;line-height:1.5;color:#203e4a"><strong>Próximo passo:</strong> {escape(c.get("Próximo passo",""))}</p>'
            control_key='Próximo controlo proposto' if c.get('Próximo controlo proposto') else 'Próximo controlo'
            control_day=display_day(c.get(control_key,''))
            if name=='A aguardar' and c.get('Condição de alerta'):
                label=('Controlo proposto' if control_key.endswith('proposto') else 'Controlo')+(' · '+str(control_day) if control_day else '')
                details+=f'<p style="margin:8px 0 0;font-size:12px;line-height:1.5;color:#5e7281"><strong>{escape(label)}:</strong> alertar se {escape(control_text(c))}</p>'
            elif control_day:details+=f'<p style="margin:6px 0 0;font-size:12px;color:#5e7281"><strong>{escape(control_key)}:</strong> {escape(control_day)}</p>'
            link,label=target(c,base)
            if link:details+=f'<p style="margin:13px 0 0"><a href="{escape(link)}" style="display:inline-block;padding:8px 12px;border:1px solid #cbdeda;border-radius:5px;color:#176b64;text-decoration:none;font-size:12px;font-weight:700">{escape(label)} &#8594;</a></p>'
            title=c['title']
            for company in c.get('Empresa','').split(' / '):title=re.sub(r'^'+re.escape(company)+r'\s*[—–-]\s*','',title,flags=re.I)
            content.append('<tr><td style="padding:0 24px 12px"><table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:separate;background:#ffffff;border:1px solid #dce5eb;border-radius:8px"><tr><td style="padding:17px">'+''.join(badges)+f'<h3 style="margin:3px 0 0;font-size:17px;line-height:1.4;color:#183847">{escape(title)}</h3>'+details+'</td></tr></table></td></tr>')
    if parsed and not any(sections.values()):content.append('<tr><td style="padding:24px;color:#536b7b;font-size:14px;line-height:1.6">Sem intervenções ou controlos úteis validados nesta seleção. Os restantes assuntos continuam no Cortex.</td></tr>')
    if not parsed:content.append('<tr><td style="padding:24px;font-size:14px;line-height:1.6;color:#334b5c">'+legacy_html(fallback_text or briefing.body)+'</td></tr>')

    if footer:content.append('<tr><td style="padding:18px 24px 8px;border-top:1px solid #dde6eb;font-size:11px;line-height:1.6;color:#6b7f8c"><strong>Dados consultados</strong><br>'+ '<br>'.join(escape(x) for x in footer)+'</td></tr>')
    open_cortex=f'<a href="{escape(base+"/aguardar")}" style="color:#176b64;text-decoration:underline">Ver todos os pedidos por pessoa</a><br><a href="{escape(base+"/prepare-day")}" style="color:#176b64;text-decoration:underline">Abrir preparação no Cortex</a><br>' if base else ''
    return '''<!doctype html><html lang="pt"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>'''+escape(briefing.title)+'''</title><style>@media only screen and (max-width:600px){.outer{padding:8px!important}.header{padding:22px 18px!important}.email-title{font-size:24px!important}}body{margin:0!important}table{mso-table-lspace:0;mso-table-rspace:0}a{word-break:break-word}</style></head><body style="margin:0;background:#f1f5f7;font-family:Arial,Helvetica,sans-serif;-webkit-text-size-adjust:100%"><div style="display:none;font-size:1px;line-height:1px;max-height:0;max-width:0;opacity:0;overflow:hidden;mso-hide:all">'''+escape(summary if parsed else briefing.title)+'''</div><table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f1f5f7"><tr><td class="outer" align="center" style="padding:24px 12px"><!--[if mso]><table role="presentation" width="660"><tr><td><![endif]--><table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:660px;margin:0 auto;background:#f7fafb;border:1px solid #dce5eb;border-radius:10px"><tr><td class="header" style="padding:25px 24px;background:#153b43;color:#ffffff;border-radius:9px 9px 0 0"><p style="margin:0 0 10px;font-size:12px;font-weight:700;letter-spacing:3px;color:#b9d5d5">CORTEX</p><h1 class="email-title" style="margin:0;font-size:27px;line-height:1.3;color:#ffffff">'''+escape(heading)+'''</h1><p style="margin:7px 0 0;font-size:13px;line-height:1.5;color:#d7e6e7">'''+escape(date_line)+'''</p></td></tr>'''+('<tr><td style="padding:15px 24px 0;font-size:13px;line-height:1.6;color:#365464">'+escape(summary)+'</td></tr>' if parsed and not opening else '')+''.join(content)+'<tr><td style="padding:16px 24px 24px;font-size:11px;line-height:1.7;color:#6f8390">'+open_cortex+'Versão completa guardada no Cortex como memória privada.<br>As ligações exigem entrada na tua conta.</td></tr></table><!--[if mso]></td></tr></table><![endif]--></td></tr></table></body></html>'

