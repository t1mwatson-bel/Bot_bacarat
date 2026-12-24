"""Conservative scheduled reconciliation with the Mayscor football archive."""
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from feed import get

MSK = timezone(timedelta(hours=3))
ARCHIVE = 'https://mayscor.ru/api/matches.php?sport=football&date='


def day(stamp):
    return datetime.fromtimestamp(stamp, MSK).date()


def normalize(value):
    name = unicodedata.normalize('NFKD',value.casefold())
    name = ''.join(c for c in name if not unicodedata.combining(c))
    name = ' '.join(re.findall('[а-яa-z0-9]+',name))
    return re.sub(r'^(?:фк|fc) | (?:фк|fc)$','',name)


def match(ticket,games,now):
    names = {tuple(map(normalize,json.loads(ticket[field]))) for field in ('teams','eng')}
    found = {}
    for g in games:
        if not isinstance(g,dict) or g.get('blockType')!='match':
            continue
        try:
            if abs(int(g['time'])-ticket['start'])>300:
                continue
            pair = tuple(normalize(g['command'+k+'_name']) for k in 'AB')
            if not all(pair) or pair not in names or not g.get('id'):
                continue
            end = int(g.get('endTime') or 0)
            score = tuple(str(g.get('command'+k+'_score')) for k in 'AB')
            ok = (str(g.get('status'))=='3' and int(g['time']) < end <= now
                  and end-int(g['time'])<=130*60
                  and not any(g.get(k) for k in ('extraTime','penalties','isOvertime'))
                  and all(re.fullmatch('[0-9]{1,2}',v) for v in score))
            result = tuple(map(int,score)) if ok else None
            if g['id'] in found and result!=found[g['id']]:
                return None
            found[g['id']] = result
        except (ValueError,TypeError,KeyError,AttributeError):
            continue
    return next(iter(found.values())) if len(found)==1 else None


def reconcile(lab,now,fetch=get):
    by_day={}
    for ticket in lab.pending():
        start=ticket['start']
        if start and 95*60<=now-start<=52*3600:
            offset=(day(start)-day(now)).days
            by_day.setdefault(offset,[]).append(ticket)
    solved=0
    for offset,tickets in by_day.items():
        games=fetch(ARCHIVE+str(offset))
        if not isinstance(games,list):
            raise ValueError('archive format')
        for ticket in tickets:
            score=match(ticket,games,now)
            if score is not None:
                lab.final(ticket['game'],score,now,'Mayscor')
                solved+=1
    return solved
