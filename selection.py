"""Read-only publication policy. All shadow signals still settle in Lab."""
import json

MIN_N, MIN_FORWARD, MIN_LEAGUE = 60, 30, 10


def archive_ready(meta, now):
    a = meta.get('archive') or {}
    return not a.get('error') and 0 <= now - (a.get('time') or 0) <= 900 and bool(a.get('time'))


def selection(db, before=None):
    query = """SELECT sid,league,game,state,stake,pnl,forward FROM signals
        WHERE state IN ('win','loss') AND live_result=0 AND price>1 AND stake>0
        AND pnl IS NOT NULL AND closed IS NOT NULL AND game IS NOT NULL"""
    if before is not None:
        query += ' AND closed < ?'
    totals, leagues = {}, {}
    for sid, league, game, state, stake, pnl, forward in db.execute(
            query, () if before is None else (before,)):
        t = totals.setdefault(sid, [0]*7)
        t[0] += 1
        t[1] += state == 'win'
        t[2] += stake
        t[3] += pnl
        if forward:
            t[4] += 1
            t[5] += stake
            t[6] += pnl
        if league and league.strip() and league != 'Футбол':
            pair = leagues.setdefault(league, {}).setdefault(game, [0,0])
            pair[0] += pnl
            pair[1] += stake
    stats = {sid: strategy(*t) for sid,t in totals.items()}
    for name, games in leagues.items():
        returns = [p/s for p,s in games.values()]
        n = len(returns)
        roi = 100*sum(returns)/n
        rate = 100*sum(r>0 for r in returns)/n
        reason = ('Мало матчей' if n < MIN_LEAGUE else
                  'ROI ≤ 0' if roi <= 0 else
                  'Прибыльных матчей < 50%' if rate < 50 else '')
        leagues[name] = dict(name=name, games=n, roi=roi, rate=rate, reason=reason)
    return stats, leagues


def strategy(n=0,wins=0,stake=0,pnl=0,fn=0,fs=0,fp=0):
    roi = 100*pnl/stake if stake else None
    rate = 100*wins/n if n else None
    check = 100*fp/fs if fs else None
    reason = ('Мало решений' if n < MIN_N else 'Мало проверочных исходов' if fn < MIN_FORWARD else
              'Проходимость < 50%' if rate < 50 else 'ROI < 3%' if roi < 3 else
              'ROI проверки ≤ 0' if check <= 0 else '')
    return dict(shadow=bool(reason), reason=reason, confirmedN=n, confirmedRate=rate,
                confirmedROI=roi, confirmedForwardN=fn, confirmedForwardROI=check)


def eligible(db, group, now):
    row = db.execute("SELECT v FROM meta WHERE k='archive'").fetchone()
    if not row or not archive_ready({'archive':json.loads(row[0])}, now):
        return []
    stats, leagues = selection(db, group[0]['opened'])
    return [s for s in group if s['price'] and s['price']>1 and s['stake']>0
            and s['sid'] in stats and not stats[s['sid']]['shadow']
            and s['league'] in leagues and not leagues[s['league']]['reason']]
