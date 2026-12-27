"""Adapter for games1x2 and grouped gameEvents captures."""
import json
import math
import re
from urllib.request import Request, urlopen

DEFAULT_URL = ("https://1xlite-15988.pro/service-api/main-live-feed/v3/games1x2"
               "?cfView=3&count=40&fcountry=1&gr=2336&grMode=4&lng=ru&ref=1")
FIELDS = {93:'xg', 45:'attacks', 58:'danger', 29:'pos', 59:'on', 60:'off',
          47:'saves', 70:'corners', 71:'red', 96:'cross'}
EXCLUDE = re.compile(r'женщ|\(ж\)|women|feminin|ladies|girls|\(w\)|кибер|esoccer|e-football|virtual|виртуал|мини-футбол|futsal|beach soccer|пляжн', re.I)


def get(url):
    req = Request(url, headers={'User-Agent':'Mozilla/5.0', 'Accept':'application/json'})
    with urlopen(req, timeout=12) as res:
        data = res.read(12_000_001)
    if len(data) > 12_000_000:
        raise ValueError('feed too large')
    return json.loads(data)


def number(value):
    try:
        n = float(str(value).replace(',', '.'))
        if math.isfinite(n) and n >= 0:
            return n
    except (ValueError, TypeError):
        pass
    return None


def prices(game):
    result = {}
    if game.get('isBlocked') or game.get('isSuspended'):
        return result

    def walk(items, group=None):
        for e in items or []:
            if isinstance(e, list):
                walk(e, group)
                continue
            if not isinstance(e, dict) or any(e.get(k) for k in ('blocked','isBlocked','isSuspended','isDisabled')):
                continue
            g = e.get('groupId', group)
            if 'events' in e:
                walk(e['events'], g)
            if g != 17 or e.get('type') not in (9,10):
                continue
            line, cf = number(e.get('parameter')), number(e.get('cf'))
            if line is None or line <= 0 or line*2 % 1 or cf is None or cf <= 1:
                continue
            pair = result.setdefault(str(line), {})
            pair['over' if e['type']==9 else 'under'] = cf
            if e.get('isCenter'):
                pair['center'] = True
    walk(game.get('eventGroups'))
    walk(game.get('events'))
    return result


def period_score(scores, n):
    for p in scores.get('periodScores') or []:
        if p.get('period') == n:
            x, y = number(p.get('scoreOpp1')), number(p.get('scoreOpp2'))
            if x is not None and y is not None and x.is_integer() and y.is_integer():
                return [int(x),int(y)]
    # Some real gameEvents responses omit numeric zero values but provide
    # periodScoresStr explicitly (e.g. "0-0,1-2").
    value = scores.get('periodScoresStr')
    if isinstance(value,str):
        parts = value.split(',')
        if 1 <= n <= len(parts):
            m = re.fullmatch(r'\s*(\d+)\s*[-:]\s*(\d+)\s*',parts[n-1])
            if m:
                return list(map(int,m.groups()))


def finished(game, scores):
    line = str(scores.get('statusLineStr','')).lower().strip()
    return (scores.get('isFinished') is True or game.get('isFinished') is True
            or line in ('матч завершен','матч завершён','матч окончен','матч закончен','конец матча','finished','full time','fulltime','ft','завершен','завершён'))


def final_scores(game):
    """Only explicit regulation-time evidence; never infer FT from a stopped timer."""
    scores = game.get('scores') or {}
    period = scores.get('currentPeriod')
    first, second = period_score(scores,1), period_score(scores,2)
    if first is not None and second is not None and (
            period in (3,4,5) or finished(game,scores)):
        return tuple(a+b for a,b in zip(first,second)), first
    if finished(game,scores) and period == 2:
        m = re.fullmatch(r'(\d+)\s*[-:]\s*(\d+)',str(scores.get('fullScore','')))
        if m:
            return tuple(map(int,m.groups())), first
    return None


def parse(game):
    if (game.get('sport') or {}).get('id') != 1 or not game.get('id'):
        return
    if game.get('mainGameId') not in (None,0,game['id']) or game.get('gameTypeId'):
        return
    liga = game.get('liga') or {}
    teams = [game.get('opponent'+i) or {} for i in '12']
    names = [t.get('fullName') or t.get('fullNameEng') for t in teams]
    eng = [t.get('fullNameEng') or '' for t in teams]
    if not all(names) or EXCLUDE.search(' '.join(names+eng+[liga.get('name') or '',liga.get('nameEng') or ''])):
        return
    scores = game.get('scores') or {}
    timer = scores.get('timer') or {}
    sec = timer.get('timeSec')
    period = scores.get('currentPeriod')
    m = re.fullmatch(r'(\d+)\s*[-:]\s*(\d+)',str(scores.get('fullScore','')))
    ended = finished(game,scores)
    if not m:
        return
    if type(sec) != int or sec < 0:
        if not ended:
            return
        sec = 0
    values = {}
    for stat in (scores.get('tabloStats') or {}).get('0',[]):
        key = FIELDS.get(stat.get('id'))
        pair = [number(stat.get(k)) for k in ('s1','s2')]
        if key and None not in pair:
            values[key] = pair
    start = int(game.get('startTs') or 0)
    pause = bool(scores.get('isBreak'))
    running = timer.get('timeRun') is True and not pause and not ended and period in (1,2)
    if game.get('isBlocked') or game.get('isSuspended'):
        running = False
    raw_champ=liga.get('id') or game.get('champId')
    champ_id=int(raw_champ) if str(raw_champ).isdigit() and int(raw_champ)>0 else None
    return dict(id=str(game['id']), start=start, teams=names, eng=eng, champ_id=champ_id,
                league=liga.get('name') or liga.get('nameEng') or 'Футбол',
                score=list(map(int,m.groups())), sec=sec, period=period,
                first=period_score(scores,1), second=period_score(scores,2),
                stats=values, odds=prices(game), updated=int(game.get('updateTs') or 0),
                running=running, pause=pause, ended=ended)


def read_games(payload):
    if isinstance(payload,dict):
        payload = payload.get('games',payload.get('data'))
    if not isinstance(payload,list):
        raise ValueError('unexpected feed')
    rows = {}
    for game in payload:
        try:
            row = parse(game)
            if row:
                rows[row['id']] = row
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue
    if payload and not rows:
        raise ValueError('no readable football matches')
    return list(rows.values())

