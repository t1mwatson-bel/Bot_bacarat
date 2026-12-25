"""One observation per strategy per fixture. No inference from missing stats."""
import json
import operator
import re
from pathlib import Path

RULES = [json.loads(p.read_text(encoding='utf-8')) for p in sorted(
    Path(__file__).with_name('strategies').glob('*.json'))]
assert [r['id'] for r in RULES] == list(range(1,51))
# Keep the original entry conditions and line selection, but quote the other side.
for sid, original in enumerate((37,39,43,45),51):
    base = RULES[original-1]
    RULES.append(dict(base, id=sid, title='Зеркало №%02d · %s' % (original,base['title']),
                      group='Зеркальные стратегии', mirror_of=original,
                      market='over' if base['market']=='under' else 'goal'))
OPS = {'>=':operator.ge, '<=':operator.le, '=':operator.eq}
MARKETS = {'goal':'Ещё гол', 'no':'Без гола до конца', 'half':'Гол до перерыва',
           'corner':'Угловой за 10 мин', 'over':'ТБ матча', 'under':'ТМ матча'}


def compile_rule(rule):
    conditions = []
    for expr in rule['conditions']:
        field, op, threshold = re.fullmatch(r'([a-zA-Z0-9]+)(>=|<=|=)(-?[0-9.]+)',expr).groups()
        conditions.append((field, OPS[op], float(threshold)))
    return conditions


CONDITIONS = {r['id']:compile_rule(r) for r in RULES}


def totals(row):
    a,b = row['score']
    pairs = row['stats']
    d = {k:sum(v) for k,v in pairs.items()}
    d.update(goals=a+b,diff=abs(a-b))
    if 'pos' in pairs:
        d['dom'] = max(pairs['pos'])
    for k in ('danger','on','xg'):
        if k in pairs:
            d['both'+k.capitalize()] = min(pairs[k])
    if 'on' in d and 'off' in d:
        d['shots'] = d['on'] + d['off']
    if 'xg' in d:
        d['gap'] = d['xg']-d['goals']
        if d.get('shots'):
            d['quality'] = d['xg']/d['shots']
    if row['period']==2 and row['first']:
        d['second'] = d['goals']-sum(row['first'])
    return d


def main_line(row):
    lines = row['odds']
    valid = [k for k in lines if float(k)>sum(row['score']) and 'over' in lines[k] and 'under' in lines[k]]
    if valid:
        return min(valid,key=lambda k:(not lines[k].get('center'),abs(lines[k]['over']-lines[k]['under'])))


def features(row, history):
    base = totals(row)
    data = base.copy()
    window = [h for h in history if h['period']==row['period'] and h['running']]
    for minutes in (5,10):
        if not window:
            break
        target = row['sec'] - minutes*60
        old = min(window,key=lambda h:abs(h['sec']-target))
        if abs(old['sec']-target)>45:
            continue
        before = totals(old)
        for k in ('danger','attacks','cross','on','off','goals','xg','shots','corners'):
            if k in base and k in before and base[k]>=before[k]:
                data[k+str(minutes)] = round(base[k]-before[k],5)
        if minutes!=5 or old['score']!=row['score']:
            continue
        if data['diff'] and 'danger' in row['stats'] and 'danger' in old['stats']:
            i = int(row['score'][0]>row['score'][1])
            data['behind5'] = row['stats']['danger'][i] - old['stats']['danger'][i]
        k = main_line(row)
        if k and k==main_line(old):
            now, prev = row['odds'][k],old['odds'][k]
            data['fall5'] = round((prev['over']-now['over'])/prev['over'],5)
            data['rise5'] = -data['fall5']
            data['underFall5'] = round((prev['under']-now['under'])/prev['under'],5)
    return data


def pick(rule,row,d):
    kind = RULES[rule['mirror_of']-1]['market'] if rule.get('mirror_of') else rule['market']
    minute = row['sec']//60
    low, high = rule['minutes']
    if not low<=minute<=high or not row['running'] or not row['stats']:
        return
    if row['period']==1 and minute>=45 or row['period']==2 and minute<45:
        return
    if kind=='half' and row['period']!=1:
        return
    if not all(k in d and op(d[k],n) for k,op,n in CONDITIONS[rule['id']]):
        return
    reason = {k:round(d[k],3) for k,_,_ in CONDITIONS[rule['id']]}
    if kind=='corner':
        if 'corners' not in d or (row['period']==1 and row['sec']>=35*60):
            return
        return ('corner', d['corners']+0.5, None, 'Угловой за 10 мин', reason)
    if kind=='half':
        return ('half', d['goals']+0.5, None, 'Гол до перерыва', reason)
    side = 'under' if kind in ('under','no') else 'over'
    if kind in ('over','under'):
        line = main_line(row)
        if not line:
            return
    else:
        line = str(d['goals']+0.5)
    if rule.get('mirror_of'):
        side = 'over' if side=='under' else 'under'
    price = row['odds'].get(line,{}).get(side)
    if rule.get('mirror_of') and not price:
        return  # Do not simulate a mirror without its own offered quote.
    label = ('ТБ ' if side=='over' else 'ТМ ')+f'{float(line):g}'
    return (side,float(line),price,label,reason)

