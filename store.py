import logging
import os
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from engine import RULES, features, pick

BANK, STAKE, TRAIN = 10000, 100, 30
TTL = 48*3600
TIMEOUT_RESULT = "Нет подтверждения за 48 ч"


def publication_stats(db, before=None):
    """Only final priced results available at the time of the decision."""
    out = {}
    cutoff = ' AND closed < ?' if before is not None else ''
    for sid, n, stake, pnl, fn, fs, fp in db.execute("""
        SELECT sid, count(*), sum(stake), sum(pnl),
               sum(CASE WHEN forward=1 THEN 1 ELSE 0 END),
               sum(CASE WHEN forward=1 THEN stake ELSE 0 END),
               sum(CASE WHEN forward=1 THEN pnl ELSE 0 END)
        FROM signals WHERE price>1 AND stake>0 AND live_result=0
        AND state IN ('win','loss','push') AND closed IS NOT NULL AND pnl IS NOT NULL
        """ + cutoff + " GROUP BY sid", () if before is None else (before,)):
        roi = 100*pnl/stake
        check = 100*fp/fs if fs else None
        shadow = (n >= 60 and fn >= 30 and roi < 0 and check < 0
                  and min(roi, check) <= -5)
        out[sid] = dict(shadow=shadow, confirmedN=n, confirmedROI=roi,
                        confirmedForwardN=fn, confirmedForwardROI=check)
    return out


class Lab:
    def __init__(self,path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        if self.path.is_file():
            for suffix in ('.before-mirrors.bak','.before-myscore.bak','.before-elite-filter.bak','.before-fuzzy-results.bak','.before-native-archive.bak'):
                backup = self.path.with_name(self.path.name+suffix)
                if not backup.exists():
                    temp = backup.with_name(backup.name+'.tmp')
                    with closing(sqlite3.connect(self.path,timeout=10)) as src:
                        with closing(sqlite3.connect(temp,timeout=10)) as dst:
                            src.backup(dst)
                    os.replace(temp,backup)
                    logging.info('Резервная копия SQLite создана: %s',backup.name)
        with self.db() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS frames(
              game TEXT, ts INTEGER, data TEXT, PRIMARY KEY(game,ts));
            CREATE INDEX IF NOT EXISTS frame_time ON frames(ts);
            CREATE TABLE IF NOT EXISTS signals(
              id INTEGER PRIMARY KEY, game TEXT, sid INTEGER, opened INTEGER, start INTEGER,
              teams TEXT, eng TEXT, league TEXT, sec INTEGER, period INTEGER, score TEXT,
              market TEXT, line REAL, label TEXT, price REAL, stake INTEGER,
              evidence TEXT, forward INTEGER, state TEXT DEFAULT 'open', closed INTEGER,
              result TEXT, pnl REAL DEFAULT 0, UNIQUE(game,sid));
            CREATE INDEX IF NOT EXISTS active ON signals(state,game);
            CREATE INDEX IF NOT EXISTS strategy ON signals(sid,closed);
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS fixture_archive(
              game TEXT PRIMARY KEY, champ_id INTEGER, last_score TEXT,
              last_seen INTEGER, ended INTEGER NOT NULL DEFAULT 0);
            """)
            if 'live_result' not in {r[1] for r in db.execute("PRAGMA table_info(signals)")}:
                db.execute("ALTER TABLE signals ADD COLUMN live_result INTEGER NOT NULL DEFAULT 0")
            # Older deployments can have provisional events saved before the live_result column.
            db.execute("UPDATE signals SET live_result=1 WHERE live_result=0 AND state IN ('win','loss') AND result LIKE '% · LIVE'")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path,timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    @staticmethod
    def put(db,k,v):
        db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',(k,json.dumps(v,ensure_ascii=False)))

    def meta(self,k,v):
        with self.db() as db:
            self.put(db,k,v)

    @staticmethod
    def finish(db,s,actual,description,now,live=False):
        if actual is None:
            state = 'void'
        elif actual == s['line']:
            state = 'push'
        else:
            win = (actual>s['line']) != (s['market']=='under')
            state = 'win' if win else 'loss'
        pnl = 0
        if s['stake']:
            if state=='win':
                pnl = round(s['stake']*(s['price']-1),2)
            elif state=='loss':
                pnl = -s['stake']
        changed = db.execute("""UPDATE signals SET state=?,closed=?,result=?,pnl=?,live_result=?
                    WHERE id=? AND (state='open' OR live_result=1 OR (state='void' AND result='Нет подтверждения за 48 ч'))""",
                    (state,now if s['state']=='open' or s['state']!=state or (s['live_result'] and not live) else s['closed'],
                     description,pnl,int(live),s['id']))
        if changed.rowcount:
            logging.info("Расчёт #%s · стратегия %s · %s · %s · %s",
                         s['id'],s['sid'],s['label'],state,description)

    def settle_goals(self,db,s,score,now,source,final):
        a,b = score
        if final:
            self.finish(db,s,a+b,f'{a}:{b} · {source}',now)
        elif a+b > s['line']:
            if not s['live_result']:
                self.finish(db,s,a+b,f'{a}:{b} · LIVE',now,live=True)
        elif s['live_result']:
            # A disallowed goal must also reverse the previous virtual P&L.
            db.execute("""UPDATE signals SET state='open',closed=NULL,result=NULL,pnl=0,live_result=0
                          WHERE id=? AND live_result=1""",(s['id'],))
            logging.info("Коррекция счёта: сигнал #%s снова открыт",s['id'])

    def expire(self,now):
        with self.db() as db:
            db.execute("DELETE FROM frames WHERE ts<?",(now-1000,))
            db.execute("""UPDATE signals SET state='void',closed=?,result='Нет подтверждения за 48 ч'
                       WHERE state='open' AND opened<=?""",(now,now-TTL))

    def final(self,game,score,now,source,first=None):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for s in db.execute("""SELECT * FROM signals WHERE game=? AND (state='open' OR live_result=1 OR (state='void' AND result='Нет подтверждения за 48 ч'))
                                AND market IN ('over','under','half')""",(game,)).fetchall():
                if s['market']=='half':
                    half = first if first is not None else (score if sum(score)==0 else None)
                    if half is not None:
                        self.settle_goals(db,s,half,now,source+' · 1-й тайм',True)
                else:
                    self.settle_goals(db,s,score,now,source,True)

            return db.total_changes

    def recover(self,now):
        # Replay the latest retained snapshot for each still-open fixture.
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            frames=db.execute("""SELECT max(ts),data FROM frames WHERE ts BETWEEN ? AND ?
                     AND game IN (SELECT game FROM signals WHERE state='open' AND market!='corner')
                     GROUP BY game""",(now-1000,now)).fetchall()
            for ts,data in frames:
                self.settle_live(db,json.loads(data),ts,replay=True)
            return db.total_changes

    def settle_live(self,db,row,now,replay=False):
        for s in db.execute("SELECT * FROM signals WHERE game=? AND (state='open' OR live_result=1 OR (state='void' AND result='Нет подтверждения за 48 ч' AND market IN ('over','under','half') AND ?))",(row['id'],int(row['ended']))).fetchall():
            if replay and (s['market']=='corner' or s['live_result'] or now<=s['opened']):
                continue
            if json.loads(s['teams'])!=row['teams']:
                continue
            if now < s['opened'] or (row['period']==s['period'] and row['sec']<s['sec'] and not row['ended']):
                continue
            if s['market']=='half':
                at_break = row['pause'] and 2700<=row['sec']<3600 and row['period'] in (1,2)
                if row['period']==1 and not at_break:
                    self.settle_goals(db,s,row['score'],now,'1-й тайм',False)
                elif at_break or row['ended'] or row['period'] in (2,3,4,5):
                    first = row['first']
                    if first is None and (at_break or (row['period']==2 and sum(row['score'])==0)):
                        first = row['score']
                    if first is None and row['period']==2 and row['second']:
                        first = [a-b for a,b in zip(row['score'],row['second'])]
                    if first is not None and min(first)>=0:
                        self.settle_goals(db,s,first,now,'1-й тайм',True)
            elif s['market']=='corner':
                elapsed=row['sec']-s['sec']
                if elapsed<0 or row['period']!=s['period'] or elapsed>690:
                    self.finish(db,s,None,'Нет непрерывной статистики',now)
                    continue
                count=row['stats'].get('corners')
                if count is None:
                    continue
                count=sum(count)
                if count<s['line']-0.5:
                    self.finish(db,s,None,'Коррекция угловых',now)
                elif (elapsed<=600 and count>s['line']) or (elapsed>=600 and count<s['line']):
                    self.finish(db,s,count,f'Угловых {int(count)}',now)
                elif elapsed>600:
                    self.finish(db,s,None,'Время углового неизвестно',now)
            elif row['period'] in (1,2) and not row['ended']:
                self.settle_goals(db,s,row['score'],now,'LIVE',False)
            elif row['ended'] and row['first'] is not None and row['second'] is not None:
                total=[a+b for a,b in zip(row['first'],row['second'])]
                self.finish(db,s,sum(total),f'{total[0]}:{total[1]} · 90 мин',now)
            elif row['ended'] and row['period']==2:
                a,b=row['score']
                self.finish(db,s,a+b,f'{a}:{b} · FT',now)
            elif row['period'] in (3,4,5) and row['first'] and row['second']:
                total=[a+b for a,b in zip(row['first'],row['second'])]
                self.finish(db,s,sum(total),f'{total[0]}:{total[1]} · 90 мин',now)

    def tick(self,rows,now):
        fresh = []
        new = 0
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in rows:
                if not row['ended'] and row['updated'] and not -90<=now-row['updated']<=180:
                    continue
                game=row['id']
                history=[json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM frames WHERE game=? AND ts>=? ORDER BY ts",(game,now-900))]
                prev=history[-1] if history else None
                if prev and (prev['teams']!=row['teams'] or (not row['ended'] and prev['updated']>row['updated'])):
                    continue
                self.settle_live(db,row,now)
                # Retain the latest accepted score even after short-lived frames expire.
                if db.execute("SELECT 1 FROM signals WHERE game=? LIMIT 1",(game,)).fetchone():
                    self.remember_fixture(db,row,now)
                db.execute("INSERT OR REPLACE INTO frames VALUES (?,?,?)",
                           (game,now,json.dumps(row,ensure_ascii=False)))
                if row['ended']:
                    continue
                fresh.append(row)
                if not row['running'] or (prev and row['sec']<=prev['sec']):
                    continue
                d=features(row,history)
                seen={r[0] for r in db.execute("SELECT sid FROM signals WHERE game=?",(game,))}
                for rule in RULES:
                    sid=rule['id']
                    if sid in seen:
                        continue
                    signal=pick(rule,row,d)
                    if not signal:
                        continue
                    market,line,price,label,reason=signal
                    amount=STAKE if price else 0
                    available,done=db.execute("""SELECT ?+coalesce(sum(pnl),0)-
                      coalesce(sum(CASE WHEN state='open' THEN stake ELSE 0 END),0),
                      count(CASE WHEN stake>0 AND state IN ('win','loss','push') THEN 1 END)
                      FROM signals WHERE sid=?""",(BANK,sid)).fetchone()
                    if amount>available:
                        continue
                    cur=db.execute("""INSERT OR IGNORE INTO signals
                      (game,sid,opened,start,teams,eng,league,sec,period,score,market,line,label,
                       price,stake,evidence,forward) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (game,sid,now,row['start'],json.dumps(row['teams'],ensure_ascii=False),
                       json.dumps(row['eng']),row['league'],row['sec'],row['period'],
                       '%d:%d'%tuple(row['score']),market,line,label,price,amount,
                       json.dumps(reason),int(done>=TRAIN)))
                    new+=cur.rowcount
                    if cur.rowcount and not seen:
                        self.remember_fixture(db,row,now)
                        seen.add(sid)
            self.put(db,'live',fresh)
            self.put(db,'last',now)
            self.put(db,'error','' if fresh or not rows else 'Нет свежих данных')
        return new

    @staticmethod
    def remember_fixture(db,row,now):
        db.execute("""INSERT INTO fixture_archive(game,champ_id,last_score,last_seen,ended)
                   VALUES(?,?,?,?,?) ON CONFLICT(game) DO UPDATE SET
                   champ_id=coalesce(excluded.champ_id,fixture_archive.champ_id),
                   last_score=excluded.last_score,last_seen=excluded.last_seen,ended=excluded.ended
                   WHERE excluded.last_seen>=fixture_archive.last_seen""",
                   (row['id'],row.get('champ_id'),'%d:%d'%tuple(row['score']),now,int(row['ended'])))

    def pending(self):
        with self.db() as db:
            return [dict(s) for s in db.execute("""SELECT s.game,s.start,s.teams,s.eng,s.league,min(s.opened) AS opened,
                     f.champ_id,f.last_seen,f.ended,
                     coalesce(f.last_score,(SELECT t.score FROM signals t WHERE t.game=s.game
                        ORDER BY t.opened DESC,t.id DESC LIMIT 1)) AS last_score
                     FROM signals s LEFT JOIN fixture_archive f ON f.game=s.game
                     WHERE (s.state='open' OR s.live_result=1 OR (s.state='void' AND s.result='Нет подтверждения за 48 ч'))
                     AND s.market IN ('over','under','half')
                     GROUP BY s.game""")]

    def report(self,now):
        with self.db() as db:
            meta={k:json.loads(v) for k,v in db.execute('SELECT k,v FROM meta')}
            stats=publication_stats(db)
            board=[dict(**r,bank=BANK,peak=BANK,draw=0,win=0,loss=0,push=0,void=0,
                        open=0,reserved=0,priced=0,profit=0,forwardN=0,forwardP=0)
                   for r in RULES]
            for s in db.execute("SELECT sid,state,pnl,stake,forward FROM signals ORDER BY closed,id"):
                r=board[s['sid']-1]
                state=s['state']
                r[state]+=1
                if state=='open':
                    r['reserved']+=s['stake']
                if not s['stake'] or state in ('open','void'):
                    continue
                r['priced']+=1
                r['profit']+=s['pnl']
                r['bank']=BANK+r['profit']
                r['peak']=max(r['peak'],r['bank'])
                r['draw']=max(r['draw'],100*(1-r['bank']/r['peak']))
                if s['forward']:
                    r['forwardN']+=1
                    r['forwardP']+=s['pnl']
            for r in board:
                r.update(stats.get(r['id'], dict(shadow=False, confirmedN=0, confirmedROI=None,
                                                 confirmedForwardN=0, confirmedForwardROI=None)))
                count=r['win']+r['loss']
                r['rate']=100*r['win']/count if count else None
                r['roi']=100*r['profit']/(STAKE*r['priced']) if r['priced'] else None
                r['forwardROI']=100*r['forwardP']/(STAKE*r['forwardN']) if r['forwardN'] else None
            recent=[dict(s) for s in db.execute("""SELECT id,sid,opened,teams,sec,score,label,
                    price,state,result,pnl,evidence FROM signals ORDER BY id DESC LIMIT 100""")]
        if now-meta.get('last',0)>180:
            meta['live']=[]
        return dict(now=now,board=board,recent=recent,meta=meta)

