"""Bounded football result reconciliation from the provider's results archive."""
import logging
import re
from collections import defaultdict
from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from results import MSK, day, normalize, rotate, ticket_names, team_relation, source_error

log=logging.getLogger('astra')
BASE='https://5loqqm9qao6y.top/service-api/result/web/api'
MIN_AGE=120*60
FALLBACK_AGE=180*60
GAME_LIMIT=6
OLD_DAY_LIMIT=1
SCORE=re.compile(r'\s*(\d{1,2}):(\d{1,2})\s*\(\s*(\d{1,2}):(\d{1,2})\s*,\s*(\d{1,2}):(\d{1,2})\s*\)\s*')


def calendar_url(date,champ=None):
    start=int(datetime.combine(date,time.min,MSK).timestamp())
    end=int(datetime.combine(date+timedelta(days=1),time.min,MSK).timestamp())
    params=dict(dateFrom=start,dateTo=end,lng='ru',ref=1)
    if champ is None:
        params['sportIds']=1
        path='/v2/champs'
    else:
        # The provider validates the observed query ordering: champId first.
        # The same parameters with champId last returned HTTP 400 in production.
        params={'champId':champ, **params}
        path='/v3/games'
    return BASE+path+'?'+urlencode(params)


def complete_items(payload):
    if not isinstance(payload,dict) or not isinstance(payload.get('items'),list):
        raise ValueError('archive format')
    if type(payload.get('count')) is not int or payload['count']!=len(payload['items']):
        raise ValueError('archive incomplete')
    return payload['items']


def numeric_id(x):
    return int(x) if str(x).isdigit() and int(x)>0 else None


def champ_for(ticket,champs):
    """Use a unique exact league name, with the stored league ID as disambiguation."""
    name=normalize(ticket.get('league') or '')
    known=numeric_id(ticket.get('champ_id'))
    good=[c for c in champs if isinstance(c,dict) and c.get('sportId')==1
          and numeric_id(c.get('id')) and isinstance(c.get('name'),str)]
    names={numeric_id(c['id']) for c in good if name and normalize(c['name'])==name}
    if known in names:
        return known
    if len(names)==1:
        return next(iter(names))
    # Do not silently use a league with an unrelated name based solely on a numeric ID.
    return None


def result_score(game):
    """Accept only the demonstrated two regulation halves, with consistent totals."""
    if (game.get('gameTypeName') or game.get('gameVidName') or game.get('dopInfo')
        or any(game.get(k) for k in ('extraTime','penalties','isOvertime','isCancelled','isCanceled','isAbandoned'))):
        return None
    status=game.get('status')
    if status is not None and str(status).strip().casefold() not in ('3','finished','ft','завершен','завершён'):
        return None
    m=SCORE.fullmatch(str(game.get('score','')))
    if not m:
        return None
    a,b,c,d,e,f=map(int,m.groups())
    if (a,b)!=(c+e,d+f):
        return None
    return (a,b),(c,d)


def score_consistent(ticket,score):
    """A secondary source must not erase a goal from the last observed score."""
    last=re.fullmatch(r'(\d+):(\d+)',str(ticket.get('last_score') or ''))
    return not last or all(x>=y for x,y in zip(score,map(int,last.groups())))


def identify(ticket,games,champ):
    """Return (status, archive ID, result, exact ID); never resolve ambiguity by guess."""
    names=ticket_names(ticket)
    exact_id=numeric_id(ticket.get('game'))
    found={}
    direct=[]
    invalid_direct=False
    for g in games:
        if not isinstance(g,dict):
            continue
        gid=numeric_id(g.get('id'))
        if not gid:
            continue
        direct_id=gid==exact_id
        valid_meta=(g.get('sportId')==1 and numeric_id(g.get('champId'))==champ
                    and type(g.get('dateStart')) is int
                    and abs(g['dateStart']-ticket['start'])<=900
                    and all(isinstance(g.get(k),str) and g[k] for k in ('opp1','opp2')))
        if not valid_meta:
            invalid_direct |= direct_id
            continue
        pair=[normalize(g[k]) for k in ('opp1','opp2')]
        grades=[max((team_relation(n,pair[i]) for n in names[i]),default=0) for i in range(2)]
        if direct_id:
            # Matching ID is strong evidence, but incompatible identities are not accepted.
            if min(grades)<1:
                invalid_direct=True
                continue
        elif grades!=[2,2] or g['dateStart']!=ticket['start']:
            # Different IDs: both ordered names and the exact kickoff must agree.
            continue
        score=result_score(g)
        if gid in found and found[gid]!=score:
            return 'ambiguous',None,None,False
        found[gid]=score
        if direct_id:
            direct.append(gid)
    if invalid_direct:
        return 'conflict',None,None,False
    if len(set(direct))==1:
        gid=direct[0]
    elif len(found)==1:
        gid=next(iter(found))
    elif found:
        return 'ambiguous',None,None,False
    else:
        return 'not_found',None,None,False
    score=found[gid]
    if score is None:
        return 'unconfirmed',gid,None,gid==exact_id
    if gid!=exact_id and not score_consistent(ticket,score[0]):
        return 'conflict',gid,None,False
    return 'matched',gid,score,gid==exact_id


def eligible(lab,tickets,now):
    with lab.db() as db:
        r=db.execute("SELECT v FROM meta WHERE k='live'").fetchone()
        last=db.execute("SELECT v FROM meta WHERE k='last'").fetchone()
    import json
    active={str(x['id']) for x in json.loads(r[0])} if r and last and now-int(json.loads(last[0]))<=180 else set()
    return {k:t for k,t in tickets.items() if t.get('start') and now-t['start']>=MIN_AGE
            and k not in active and not (t.get('last_seen') and now-t['last_seen']<=180 and not t.get('ended'))}


def reconcile_native(lab,tickets,now,fetch):
    """Prioritize recent dates, rotate old dates and league requests, no fan-out."""
    ready=eligible(lab,tickets,now)
    by_day=defaultdict(list)
    for t in ready.values():
        by_day[day(t['start']).isoformat()].append(t)
    recent={day(now).isoformat(),(day(now)-timedelta(days=1)).isoformat()}
    dates=sorted(set(by_day)&recent,reverse=True)
    dates+=rotate(lab,'native_old_day_cursor',sorted(set(by_day)-recent),OLD_DAY_LIMIT)
    attempts=success=0
    solved=set()
    fallback=set()
    groups={}
    conflicts=0
    blocked=set()
    stopped=False
    errors=[]
    for date in dates:
        if stopped:
            break
        attempts+=1
        try:
            champs=complete_items(fetch(calendar_url(datetime.fromisoformat(date).date())))
            success+=1
        except Exception as exc:
            err=source_error(exc)
            errors.append(err)
            log.warning('1xBet архив чемпионатов %s: %s',date,err)
            fallback.update(str(t['game']) for t in by_day[date])
            # On a server denial, do not try other URLs of the same provider this cycle.
            if err in ('HTTP 401','HTTP 403','HTTP 429'):
                stopped=True
                fallback.update(ready)
            continue
        for t in by_day[date]:
            cid=champ_for(t,champs)
            if cid is None:
                fallback.add(str(t['game']))
                continue
            groups.setdefault(f'{date}|{cid}',[]).append(t)
    if not stopped:
        current=[k for k in groups if k.split('|')[0] in recent]
        old=[k for k in groups if k not in current]
        nr=min(len(current),GAME_LIMIT if not old else GAME_LIMIT-2)
        no=min(len(old),GAME_LIMIT-nr)
        nr=min(len(current),GAME_LIMIT-no)
        selected=rotate(lab,'native_recent_group_cursor',current,nr) if nr else []
        if no:
            selected+=rotate(lab,'native_old_group_cursor',old,no)
        for key in selected:
            date,cid=key.split('|')
            cid=int(cid)
            attempts+=1
            try:
                games=complete_items(fetch(calendar_url(datetime.fromisoformat(date).date(),cid)))
                success+=1
            except Exception as exc:
                err=source_error(exc)
                errors.append(err)
                log.warning('1xBet архив матчей %s / %s: %s',date,cid,err)
                fallback.update(str(t['game']) for t in groups[key])
                if err in ('HTTP 401','HTTP 403','HTTP 429'):
                    fallback.update(ready)
                    break
                continue
            assigned=defaultdict(list)
            # Include all pending tickets in this group when guarding reused IDs.
            for t in groups[key]:
                game=str(t['game'])
                code,aid,result,direct=identify(t,games,cid)
                if code=='matched':
                    assigned[aid].append((t,result,direct))
                elif code=='not_found':
                    fallback.add(game)
                else:
                    blocked.add(game)
                    conflicts+=1
                    log.info('1xBet архив: матч %s · %s',game,code)
            for aid,entries in assigned.items():
                exact=[e for e in entries if e[2]]
                if len(entries)>1:
                    keep=exact if len(exact)==1 else []
                    blocked.update(str(e[0]['game']) for e in entries if e not in keep)
                    conflicts+=len(entries)-len(keep)
                    entries=keep
                for t,result,direct in entries:
                    game=str(t['game'])
                    if lab.final(game,result[0],now,'1xBet · FT',first=result[1]):
                        solved.add(game)
                        log.info('1xBet архив: LIVE ID %s → архив ID %s · %s',game,aid,result[0])
    fallback={k for k in fallback-solved-blocked if k in ready and now-ready[k]['start']>=FALLBACK_AGE}
    report=dict(time=now,eligible=len(ready),requests=attempts,successful=success,
                settled=len(solved),fallback=len(fallback),conflicts=conflicts,errors=errors)
    lab.meta('native_archive',report)
    log.info('1xBet архив: %s',report)
    return solved,fallback,attempts,success
