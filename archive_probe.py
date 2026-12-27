"""One-shot, read-only diagnostic of the supplied 1xBet results examples.

No authentication headers, cookies, guessed endpoints, retry or settlement.
A successful probe proves these specific archive IDs, not general availability.
"""
import json
import logging
from urllib.error import HTTPError

from feed import get
from results import normalize

log = logging.getLogger('astra')
BASE = 'https://5loqqm9qao6y.top/service-api/result/web/api'
START = 1798380000
EXAMPLES = (
    (782902419, ('Ковентри Сити', 'Челси'),
     BASE+'/v3/games?champId=88637&dateFrom=1798302000&dateTo=1798388400&lng=ru&ref=1'),
    (782902148, ('Ареццо', 'Виченца Кальчо'),
     BASE+'/v1/search?dateFrom=1798302000&dateTo=1798388400&ref=1&text=%D0%B8%D1%82%D0%B0%D0%BB%D0%B8%D1%8F'),
)


def pairs(value):
    try:
        v = json.loads(value)
        if isinstance(v,list) and len(v)==2 and all(isinstance(s,str) for s in v):
            return tuple(map(normalize,v))
    except (TypeError, ValueError):
        pass
    return ()


def local_fixtures(lab, expected, teams):
    """Match the historical example by independently stored names and kickoff."""
    names=tuple(map(normalize,teams))
    with lab.db() as db:
        rows=db.execute("""SELECT game,start,teams,score,state,result FROM signals
                       WHERE start BETWEEN ? AND ? OR game=?""",
                       (START-900,START+900,str(expected))).fetchall()
    matching=[r for r in rows if r['start'] is not None
              and abs(r['start']-START)<=900 and pairs(r['teams'])==names]
    ids=sorted({str(r['game']) for r in matching if r['game'] is not None})
    state=('match' if ids==[str(expected)] else 'ambiguous' if len(ids)>1
           else 'mismatch' if ids else 'not_found')
    return dict(local_ids=ids,local_signals=len(matching),id_check=state,
                saved_scores=sorted({r['score'] for r in matching if r['score']}),
                saved_results=sorted({r['result'] for r in matching if r['result']}))


def archive_fixture(payload, expected, teams):
    """Search the observed archive shape (including nested championships)."""
    if not isinstance(payload,(dict,list)):
        return dict(archive_status='invalid_json_shape')
    stack=[payload]
    hits=[]
    while stack:
        x=stack.pop()
        if isinstance(x,dict):
            if str(x.get('id'))==str(expected) and ('opp1' in x or 'opp2' in x):
                hits.append(x)
            stack.extend(x.values())
        elif isinstance(x,list):
            stack.extend(x)
    if not hits:
        return dict(archive_status='not_found')
    names=tuple(map(normalize,teams))
    scores=set()
    for x in hits:
        if (not all(isinstance(x.get(k),str) for k in ('opp1','opp2','score'))
            or tuple(normalize(x[k]) for k in ('opp1','opp2'))!=names
            or type(x.get('dateStart')) is not int or x['dateStart']!=START
            or x.get('sportId',1)!=1):
            return dict(archive_status='identity_conflict')
        scores.add(x['score'])
    if len(scores)!=1 or not next(iter(scores)).strip():
        return dict(archive_status='ambiguous_score')
    return dict(archive_status='found',archive_score=next(iter(scores)))


def run(lab,fetch=get):
    """At most two GETs on startup; stop network probing on the first failure."""
    cases=[]
    stopped=False
    for expected,teams,url in EXAMPLES:
        row=dict(expected_id=expected,teams=list(teams))
        try:
            row.update(local_fixtures(lab,expected,teams))
        except Exception as exc:
            row.update(id_check='db_error',db_error=type(exc).__name__)
        if stopped:
            row['archive_status']='skipped_after_error'
        else:
            try:
                payload=fetch(url)
                row.update(archive_fixture(payload,expected,teams))
            except Exception as exc:
                row.update(archive_status='request_error',
                           error=f'HTTP {exc.code}' if isinstance(exc,HTTPError) else type(exc).__name__)
                stopped=True
        row['verified']=(row.get('id_check')=='match' and row.get('archive_status')=='found')
        log.info('ARCHIVE_PROBE %s',json.dumps(row,ensure_ascii=False))
        cases.append(row)
    result=dict(status='complete',cases=cases,verified=sum(r['verified'] for r in cases),
                read_only=True)
    log.info('ARCHIVE_PROBE итог: %d/%d подтверждены; расчёты не изменены',
             result['verified'],len(cases))
    return result
