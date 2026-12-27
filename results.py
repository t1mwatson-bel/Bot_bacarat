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


# Strict identity is preferred. The tolerance below is intentionally small:
# one spelling edit, an exact opponent, and tighter kickoff/league context.
_TEAM_GROUP = re.compile(
    r'(?:^| )(?:u ?[0-9]{1,2}|[0-9]+|ii|iii|iv|b|c|w|ж|жен|женщины|'
    r'women|woman|ladies|reserves?|резерв[ы]?|дубль|мол|молодежь|женская|женские|youth|academy|академия)(?= |$)'
)
_LEAGUE_WORDS = {'чемпионат','чемпионата','championship','football','футбол'}
_LEAGUE_ALIASES = {'россии':'россия','англии':'англия','италии':'италия',
    'франции':'франция','германии':'германия','испании':'испания','португалии':'португалия',
    'бельгии':'бельгия','нидерландов':'нидерланды','туниса':'тунис','египта':'египет',
    'катара':'катар','эфиопии':'эфиопия','турции':'турция','алжира':'алжир',
    'шотландии':'шотландия','греции':'греция','польши':'польша','бразилии':'бразилия',
    'аргентины':'аргентина'}
_CYR = dict(zip('абвгдежзиклмнопрстуфхцчшщъыьэюя',
    ('a','b','v','g','d','e','zh','z','i','k','l','m','n','o','p','r','s','t','u','f','kh','ts','ch','sh','shch','','y','','e','yu','ya')))


def transliterate(name):
    return ''.join(_CYR.get(c,c) for c in name)


def variants(value):
    if not isinstance(value,str):
        return set()
    name = normalize(value)
    return {name} if name else set()


def team_groups(name):
    return tuple(sorted(_TEAM_GROUP.findall(name)))


def one_edit(a,b):
    """One insertion/deletion/replacement or adjacent transposition."""
    if a==b:
        return True
    if abs(len(a)-len(b))>1:
        return False
    if len(a)==len(b):
        diff=[i for i,(x,y) in enumerate(zip(a,b)) if x!=y]
        return len(diff)==1 or (len(diff)==2 and diff[1]==diff[0]+1
            and a[diff[0]]==b[diff[1]] and a[diff[1]]==b[diff[0]])
    if len(a)>len(b):
        a,b=b,a
    i=next((i for i,(x,y) in enumerate(zip(a,b)) if x!=y),len(a))
    return a[i:]==b[i+1:]


def team_relation(a,b):
    """2 = exact, 1 = tightly bounded variant, 0 = different."""
    if not a or not b:
        return 0
    if a==b:
        return 2
    if team_groups(a)!=team_groups(b) or re.findall(r"[0-9]+",a)!=re.findall(r"[0-9]+",b):
        return 0
    # Ignore spacing only for substantial names; never fuzzy-match short codes.
    x,y=a.replace(' ',''),b.replace(' ','')
    if min(len(x),len(y))<5:
        return 0
    if x==y or one_edit(x,y):
        return 1
    # Cross-script transliteration is allowed only if its spelling is exact.
    if bool(re.search('[а-я]',a)) != bool(re.search('[а-я]',b)):
        if transliterate(x)==transliterate(y):
            return 1
    return 0


def ticket_names(ticket):
    sides=[set(),set()]
    for field in ('teams','eng'):
        pair=json.loads(ticket.get(field) or '[]')
        if isinstance(pair,list) and len(pair)==2:
            for i,n in enumerate(pair):
                sides[i].update(variants(n))
    return sides


def league_relation(ticket,source_leagues):
    """True for comparable leagues, False for a known conflict, None if absent."""
    def words(value):
        return {_LEAGUE_ALIASES.get(w,w) for w in normalize(value).split() if w not in _LEAGUE_WORDS} if isinstance(value,str) else set()
    raw=ticket.get('league')
    expected=words(raw)
    options=[(words(v),v) for v in source_leagues if words(v)]
    if not expected or not options:
        return None
    return any((expected<=v or v<=expected) and team_groups(normalize(raw))==team_groups(normalize(label))
               for v,label in options)


def fixture_relation(ticket,pairs,start,source_leagues=()):
    if not ticket.get('start') or abs(start-ticket['start'])>900:
        return 0
    names=ticket_names(ticket)
    sides=[set(),set()]
    for pair in pairs:
        if isinstance(pair,(tuple,list)) and len(pair)==2:
            for i,n in enumerate(pair):
                sides[i].update(variants(n))
    grades=[max((team_relation(a,b) for a in names[i] for b in sides[i]),default=0)
            for i in range(2)]
    if grades==[2,2]:
        return 2
    # One exact opponent is mandatory, including for a transliterated name.
    if sorted(grades)!=[1,2]:
        return 0
    league=league_relation(ticket,source_leagues)
    if league is False or abs(start-ticket['start'])>(900 if league is True else 300):
        return 0
    return 1


def archive_leagues(game):
    return [game.get(k) for k in ('leagueName','league_name','league',
        'championship_name','champ_name','tournamentName','tournament_name')]


def match(ticket,games,now):
    found = {}
    fuzzy = set()
    for g in games:
        if not isinstance(g,dict) or g.get('blockType')!='match':
            continue
        try:
            pair = tuple(g['command'+k+'_name'] for k in 'AB')
            grade = fixture_relation(ticket,[pair],int(g['time']),archive_leagues(g))
            if not g.get('id') or not grade:
                continue
            if grade==1:
                fuzzy.add(g['id'])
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
    return unique_result(ticket,found,fuzzy,'Mayscor')


def unique_result(ticket,found,fuzzy,source):
    if len(found)!=1:
        if len(found)>1:
            log.info('%s: неоднозначная сверка матча %s · кандидатов %d',source,ticket.get('game'),len(found))
        return None
    game,score=next(iter(found.items()))
    if score is not None and game in fuzzy:
        log.info('%s: сверка с допуском в названии · матч %s · архив ID %s',
                 source,ticket.get('game'),game)
    return score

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
    found = {}
    fuzzy = set()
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
                pairs = [g.get(key) for key in ('teams','teamsOriginal')]
                grade=fixture_relation(ticket,pairs,start,
                        [league.get('leagueName'),g.get('tournamentName')])
                if not g.get('id') or not grade:
                    continue
                if grade==1:
                    fuzzy.add(g['id'])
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
    return unique_result(ticket,found,fuzzy,'Myscore.club')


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


def reconcile(lab,now,fetch=get,live_url=None,fetch_myscore=None,fetch_native=None):
    tickets = {str(t['game']):t for t in lab.pending()
               if now-(t['start'] or t.get('opened') or now)>=95*60}
    solved, attempts, success = set(), 0, 0
    if fetch_native is not None:
        from native_archive import reconcile_native, score_consistent, FALLBACK_AGE
        solved, fallback, attempts, success = reconcile_native(lab,tickets,now,fetch_native)
        # No secondary lookup before the primary archive has been tried. Legacy
        # records without a kickoff cannot use the calendar, so keep card fallback.
        tickets={k:t for k,t in tickets.items() if k in fallback or
                 (not t.get('start') and now-(t.get('opened') or now)>=FALLBACK_AGE)}
    def secondary_ok(ticket,score):
        if score is None:
            return False
        if fetch_native is not None and not score_consistent(ticket,score):
            log.info('Резервная сверка: счёт ниже последнего LIVE · матч %s',ticket['game'])
            return False
        return True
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
                    if secondary_ok(ticket,score) and lab.final(ticket['game'],score,now,'Myscore.club · FT'):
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
            if secondary_ok(ticket,score) and lab.final(ticket['game'],score,now,'Mayscor'):
                solved.add(str(ticket['game']))
    if attempts and not success:
        raise RuntimeError('No result source available')
    return len(solved)
