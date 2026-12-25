"""Eligibility from settled, priced outcomes only."""
from math import sqrt

from engine import RULES
from store import BANK

SEEDS = {3, 5, 26, 46}
KEY = 'elite_cursor'
MIN_CONFIRMED = 5


def initialize(lab):
    with lab.db() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS elite_entries(
            sig INTEGER PRIMARY KEY, chat TEXT, mid INTEGER, last_state TEXT,
            last_result TEXT, retry_at INTEGER DEFAULT 0)""")
        db.execute("CREATE INDEX IF NOT EXISTS elite_card ON elite_entries(chat,mid)")
        # Store a published fixture separately from its Telegram card. A deleted
        # card must never make that fixture eligible for another prediction.
        db.execute("CREATE TABLE IF NOT EXISTS elite_sent_games(game TEXT PRIMARY KEY, sig INTEGER)")
        db.execute("""INSERT OR IGNORE INTO elite_sent_games(game)
                    SELECT DISTINCT s.game FROM elite_entries e JOIN signals s ON e.sig=s.id
                    WHERE s.game IS NOT NULL""")
        for key in (KEY, 'elite_start'):
            db.execute("""INSERT OR IGNORE INTO meta(k,v)
                       SELECT ?, CAST(coalesce(max(id),0) AS TEXT) FROM signals""", (key,))


def qualifies(rows):
    if len(rows) < 100:
        return False
    balance = peak = BANK
    for r in rows:
        balance += r['pnl']
        peak = max(peak, balance)
        if balance < .85 * peak:
            return False
    return (sum(r['state']=='win' for r in rows) >= .65*len(rows)
            and balance-BANK >= .05*sum(r['stake'] for r in rows)
            and sum(r['pnl'] for r in rows[-30:]) > 0)


def confirmed_history(db, sid, opened):
    return db.execute("""SELECT id,state,stake,pnl FROM signals WHERE sid=?
        AND closed<? AND live_result=0 AND price>1 AND stake>0 AND state IN ('win','loss')
        ORDER BY closed DESC,id DESC LIMIT 130""", (sid, opened)).fetchall()[::-1]


def allowed(db, sid, opened, rows=None):
    if rows is None:
        rows = confirmed_history(db, sid, opened)
    if len(rows)==130 and qualifies(rows[:100]) and qualifies(rows):
        return True
    if sid not in SEEDS:
        return False
    start = int(db.execute("SELECT v FROM meta WHERE k='elite_start'").fetchone()[0])
    new = [r for r in rows if r['id'] > start]
    return len(rows)<130 and len(new)<30 and (len(new)<5 or (sum(r['pnl'] for r in new)>0 and sum(r['state']=='win' for r in new)>=.65*len(new)))


def strength(rows):
    # Conservative ranking, not a probability that the next match will win.
    n = len(rows)
    p = sum(r['state'] == 'win' for r in rows) / n
    z = 1.96
    return (p + z*z/(2*n) - z*sqrt((p*(1-p)+z*z/(4*n))/n)) / (1+z*z/n)


def select(db, group):
    if not group:
        return []
    game = group[0]['game']
    if db.execute("SELECT 1 FROM elite_sent_games WHERE game=?", (game,)).fetchone():
        return []
    candidates = {}
    for r in group:
        if r['game'] != game or r['market'] not in ('over', 'under'):
            continue
        if not (r['price'] and r['price']>1 and r['stake']):
            continue
        hist = confirmed_history(db, r['sid'], r['opened'])
        if len(hist) < MIN_CONFIRMED or not allowed(db,r['sid'],r['opened'],hist):
            continue
        # Do not let an unvalidated seed count as confirmation. Only final rows
        # strictly preceding this signal are used, not provisional LIVE wins.
        if sum(h['state']=='win' for h in hist) < .65*len(hist) or sum(h['pnl'] for h in hist) <= 0:
            continue
        k = r['market'], r['line']
        candidates.setdefault(k, []).append((r, strength(hist)))
    # Opposite directions from eligible strategies indicate disagreement.
    if len({k[0] for k in candidates}) != 1:
        return []
    ranked = []
    for k, entries in candidates.items():
        families = {RULES[r['sid']-1]['group'] for r, _ in entries}
        if len(families) < 2:
            continue
        # Prefer broad agreement, then lower-bound historical win rate. Do not
        # treat several similar rules in one family as independent votes.
        entries.sort(key=lambda e: (-e[1], e[0]['sid']))
        scores = [max(v for r,v in entries if RULES[r['sid']-1]['group']==family)
                  for family in families]
        ranked.append((len(families), min(scores), sum(scores)/len(scores), -k[1], entries))
    if not ranked:
        return []
    best = max(ranked, key=lambda group: group[:4])
    return sorted((r for r,_ in best[-1]), key=lambda r: r['id'])


def summary(lab):
    """One observation per newly published fixture; never mix old ELITE or LIVE wins."""
    with lab.db() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='elite_sent_games'").fetchone():
            return None
        counts = dict(total=0, win=0, loss=0, open=0, provisional=0, push=0, void=0)
        for r in db.execute("""SELECT s.state,s.live_result FROM elite_sent_games e
                            JOIN signals s ON e.sig=s.id WHERE e.sig IS NOT NULL"""):
            counts['total'] += 1
            counts['provisional' if r['live_result'] else r['state']] += 1
        n = counts['win'] + counts['loss']
        counts['rate'] = 100*counts['win']/n if n else None
        return counts
