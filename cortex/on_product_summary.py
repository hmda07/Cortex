"""Compact product context copied from the registered ON document."""
def product_summary(products,limit=3):
    valid=[p for p in (products or []) if isinstance(p,dict) and (p.get('name') or p.get('code'))]
    if not valid:return 'Produtos por confirmar no documento.',0
    parts=[]
    for p in valid[:limit]:
        name=' '.join(str(p.get('name') or ('Artigo '+str(p['code'])+' (designação por confirmar)')).split())
        if len(name)>130:name=name[:127].rstrip()+'…'
        quantity=p.get('quantity');unit=p.get('unit')
        if quantity not in (None,''):
            amount=' '.join(str(quantity).split())+' '+(' '.join(str(unit).split()) if unit else '(unidade por confirmar)')
        else:amount='quantidade por confirmar'
        parts.append(name+' — '+amount)
    remaining=max(0,len(valid)-limit)
    return '; '.join(parts)+(' · mais '+str(remaining)+' artigo(s)' if remaining else ''),remaining
