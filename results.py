"""Reconcile explicit final scores by fixture ID and by a conservative archive match."""
import json
import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, parse_qs, urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from feed import get, final_scores

MSK = timezone(timedelta(hours=3))
ARCHIVE = 'https://mayscor.ru/api/matches.php?sport=football&date='
MYSCORE = 'https://myscore.club/api/sport/football/'
log = logging.getLogger('astra')
CARD_LIMIT = 8
DAY_LIMIT = 3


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
            if abs(int(g['time'])-ticket['start'])>900:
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


def source_error(exc):
    """Useful source diagnostics without exposing URLs, tokens or response bodies."""
    if isinstance(exc, HTTPError):
        return f'HTTP {exc.code}'
    reason = exc.reason if isinstance(exc, URLError) else exc
    return type(reason).__name__


def myscore_fetch(date):
    """The public site uses POST {"date":"YYYY-MM-DD"} for a read-only calendar."""
    req = Request(MYSCORE, data=json.dumps({'date':date.isoformat()}).encode(),
                  headers={'User-Agent':'Mozilla/5.0','Accept':'application/json',
                           'Content-Type':'text/plain;charset=UTF-8'})
    with urlopen(req, timeout=12) as res:
        data = res.read(12_000_001)
    if len(data)>12_000_000:
        raise ValueError('archive too large')
    leagues = json.loads(data)
    if not isinstance(leagues,list) or any(
            not isinstance(g,dict) or not isinstance(g.get('games'),list) for g in leagues):
        raise ValueError('archive format')
    # Never accept a silent redirect to today's calendar for an older date.
    dates = {str(g.get('liveDatetime',''))[:10] for league in leagues
             for g in league['games'] if isinstance(g,dict) and g.get('liveDatetime')}
    if dates and date.isoformat() not in dates:
        raise ValueError('archive date mismatch')
    return leagues


def myscore_match(ticket,leagues,now):
    """Unique ordered teams and kickoff; only explicit, numeric final scores.

    The list contains no regulation/extra-time split. Skip cup/knockout
    competitions rather than treating an extra-time total as 90 minutes.
    """
    if not ticket['start'] or now-ticket['start']<95*60:
        return None
    names = {tuple(map(normalize,json.loads(ticket[field]))) for field in ('teams','eng')}
    found = {}
    for league in leagues:
        if not isinstance(league,dict):
            continue
        for g in league.get('games') or []:
            if not isinstance(g,dict):
                continue
            try:
                start = int(g['start_time'])
                if abs(start-ticket['start'])>900 or day(start)!=day(ticket['start']):
                    continue
                pairs = {tuple(map(normalize,g[key])) for key in ('teams','teamsOriginal')
                         if isinstance(g.get(key),list) and len(g[key])==2
                         and all(isinstance(v,str) and v for v in g[key])}
                if not pairs.intersection(names) or not g.get('id'):
                    continue
                name = normalize(' '.join(str(v or '') for v in (
                    league.get('leagueName'),g.get('tournamentName'))))
                knockout = re.search(r'кубок|кубка|плей офф|плейофф|cup|copa|knockout|playoff|play off|пенальти|суперкуб|финал',name)
                score = g.get('score') or {}
                values = [score.get('team_home'),score.get('team_away')]
                ok = (str(g.get('status','')).strip().casefold() in ('завершен','завершён')
                      and not knockout and not any(g.get(k) for k in ('extraTime','penalties','isOvertime'))
                      and all(type(v) in (str,int) and re.fullmatch('[0-9]{1,2}',str(v)) for v in values))
                result = tuple(map(int,values)) if ok else None
                if g['id'] in found and result!=found[g['id']]:
                    return None
                found[g['id']] = result
            except (ValueError,TypeError,KeyError,AttributeError):
                continue
    return next(iter(found.values())) if len(found)==1 else None


def card_url(live_url,game):
    parts = urlsplit(live_url)
    query = parse_qs(parts.query)
    # Exact query form verified for gameEvents; the list has a different group.
    params = dict(cfView='3',fcountry=query.get('fcountry',['1'])[0],gameId=game,gr='285',
                  lng=query.get('lng',['ru'])[0],ref=query.get('ref',['1'])[0])
    return parts._replace(path='/service-api/main-live-feed/v3/gameEvents',
                          query=urlencode(params),fragment='').geturl()


def card_result(payload, ticket):
    # gameEvents may return the game directly or under a data/game wrapper.
    if isinstance(payload,dict) and 'id' not in payload:
        payload = payload.get('data',payload.get('game'))
    if isinstance(payload,dict) and 'id' not in payload:
        payload = payload.get('game')
    if not isinstance(payload,dict) or str(payload.get('id'))!=str(ticket['game']):
        return None
    if (payload.get('sport') or {}).get('id',1)!=1:
        return None
    if payload.get('gameTypeId') or payload.get('mainGameId') not in (None,0,payload['id']):
        return None
    start = int(payload.get('startTs') or 0)
    if start and ticket['start'] and abs(start-ticket['start'])>900:
        return None
    return final_scores(payload)


def rotate(lab,key,items,limit):
    """Fair, persistent round-robin: an inaccessible old fixture cannot block newer ones."""
    if not items:
        return []
    with lab.db() as db:
        row = db.execute('SELECT v FROM meta WHERE k=?',(key,)).fetchone()
        last = json.loads(row[0]) if row else None
    items = sorted(items)
    split = next((i for i,k in enumerate(items) if last is None or k>last),0)
    chosen = (items[split:]+items[:split])[:limit]
    lab.meta(key,chosen[-1])
    return chosen


def reconcile(lab,now,fetch=get,live_url=None,fetch_myscore=None):
    tickets = {str(t['game']):t for t in lab.pending()
               if now-(t['start'] or t.get('opened') or now)>=95*60}
    solved, attempts, success = set(), 0, 0
    if live_url:
        for game in rotate(lab,'reconcile_card_cursor',list(tickets),CARD_LIMIT):
            ticket = tickets[game]
            attempts+=1
            try:
                result = card_result(fetch(card_url(live_url,game)),ticket)
                success+=1
                if result and lab.final(game,result[0],now,'gameEvents · FT',first=result[1]):
                    solved.add(game)
            except Exception as exc:
                log.warning('Сверка карточки матча %s недоступна: %s',game,source_error(exc))
    by_day={}
    for game,ticket in tickets.items():
        start=ticket['start']
        if start:
            offset=(day(start)-day(now)).days
            by_day.setdefault(offset,[]).append(ticket)
    # Store absolute dates, not relative offsets that change at midnight.
    offsets = {day(now).toordinal()+offset:offset for offset in by_day}
    for date in rotate(lab,'reconcile_archive_cursor',list(offsets),DAY_LIMIT):
        offset = offsets[date]
        calendar_day = datetime.fromordinal(date).date()
        remaining = [t for t in by_day[offset] if str(t['game']) not in solved]
        if not remaining:
            continue
        if fetch_myscore is not None:
            attempts+=1
            try:
                leagues=fetch_myscore(calendar_day)
                if not isinstance(leagues,list):
                    raise ValueError('archive format')
                success+=1
                count=0
                for ticket in remaining:
                    score=myscore_match(ticket,leagues,now)
                    if score is not None and lab.final(ticket['game'],score,now,'Myscore.club · FT'):
                        solved.add(str(ticket['game']))
                        count+=1
                log.info('Myscore.club: %s · лиг %d · сверено матчей %d',calendar_day,len(leagues),count)
            except Exception as exc:
                log.warning('Myscore.club за %s недоступен: %s',calendar_day,source_error(exc))
            remaining = [t for t in remaining if str(t['game']) not in solved]
        if not remaining:
            continue
        attempts+=1
        try:
            games=fetch(ARCHIVE+str(offset))
            if not isinstance(games,list):
                raise ValueError('archive format')
            success+=1
        except Exception as exc:
            log.warning('Архив Mayscor за %s недоступен: %s',calendar_day,source_error(exc))
            continue
        for ticket in remaining:
            score=match(ticket,games,now)
            if score is not None and lab.final(ticket['game'],score,now,'Mayscor'):
                solved.add(str(ticket['game']))
    if attempts and not success:
        raise RuntimeError('No result source available')
    return len(solved)
