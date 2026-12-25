"""Eligibility from settled, priced outcomes only."""
from store import BANK

SEEDS = {3, 5, 26, 46}
KEY = 'elite_cursor'


def initialize(lab):
    with lab.db() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS elite_entries(
            sig INTEGER PRIMARY KEY, chat TEXT, mid INTEGER, last_state TEXT,
            last_result TEXT, retry_at INTEGER DEFAULT 0)""")
        db.execute("CREATE INDEX IF NOT EXISTS elite_card ON elite_entries(chat,mid)")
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


def allowed(db, sid, opened):
    rows = db.execute("""SELECT id,state,stake,pnl FROM signals WHERE sid=?
        AND closed<? AND live_result=0 AND price>1 AND stake>0 AND state IN ('win','loss')
        ORDER BY closed DESC,id DESC LIMIT 130""", (sid, opened)).fetchall()[::-1]
    if len(rows)==130 and qualifies(rows[:100]) and qualifies(rows):
        return True
    if sid not in SEEDS:
        return False
    start = int(db.execute("SELECT v FROM meta WHERE k='elite_start'").fetchone()[0])
    new = [r for r in rows if r['id'] > start]
    return len(rows)<130 and len(new)<30 and (len(new)<5 or (sum(r['pnl'] for r in new)>0 and sum(r['state']=='win' for r in new)>=.65*len(new)))


def select(db, group):
    chosen = []
    for r in group:
        if not (r['price'] and r['price']>1 and r['stake'] and allowed(db,r['sid'],r['opened'])):
            continue
        if db.execute("""SELECT 1 FROM elite_entries e JOIN signals s ON e.sig=s.id
                WHERE s.game=? AND s.market=? AND s.line=? LIMIT 1""",
                (r['game'],r['market'],r['line'])).fetchone():
            continue
        chosen.append(r)
    return chosen
