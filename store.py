import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from engine import RULES, features, pick

BANK, STAKE, TRAIN = 10000, 100, 30
TTL = 48*3600


class Lab:
    def __init__(self,path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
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
            """)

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
    def finish(db,s,actual,description,now):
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
        db.execute("""UPDATE signals SET state=?,closed=?,result=?,pnl=?
                    WHERE id=? AND state='open'""",(state,now,description,pnl,s['id']))

    def expire(self,now):
        with self.db() as db:
            db.execute("DELETE FROM frames WHERE ts<?",(now-1000,))
            db.execute("""UPDATE signals SET state='void',closed=?,result='Нет подтверждения за 48 ч'
                       WHERE state='open' AND opened<=?""",(now,now-TTL))

    def final(self,game,score,now,source):
        with self.db() as db:
            for s in db.execute("""SELECT * FROM signals WHERE game=? AND state='open'
                                AND market IN ('over','under')""",(game,)).fetchall():
                self.finish(db,s,sum(score),f'{score[0]}:{score[1]} · {source}',now)

    def settle_live(self,db,row,now):
        for s in db.execute("SELECT * FROM signals WHERE game=? AND state='open'",(row['id'],)).fetchall():
            if json.loads(s['teams'])!=row['teams']:
                continue
            if s['market']=='half':
                if row['first'] and (row['period']==2 or row['pause'] and row['sec']>=2700):
                    a,b=row['first']
                    self.finish(db,s,a+b,f'{a}:{b} · 1-й тайм',now)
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
            elif row['ended'] and row['period']==2 and row['sec']>=5400:
                a,b=row['score']
                self.finish(db,s,a+b,f'{a}:{b} · FT',now)
            elif row['period'] in (3,4,5) and row['first'] and row['second']:
                total=[a+b for a,b in zip(row['first'],row['second'])]
                self.finish(db,s,sum(total),f'{total[0]}:{total[1]} · 90 мин',now)

    def tick(self,rows,now):
        fresh = []
        new = 0
        with self.db() as db:
            for row in rows:
                if row['updated'] and not -90<=now-row['updated']<=180:
                    continue
                game=row['id']
                history=[json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM frames WHERE game=? AND ts>=? ORDER BY ts",(game,now-900))]
                prev=history[-1] if history else None
                if prev and (prev['teams']!=row['teams'] or prev['updated']>row['updated']):
                    continue
                self.settle_live(db,row,now)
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
            self.put(db,'live',fresh)
            self.put(db,'last',now)
            self.put(db,'error','' if fresh or not rows else 'Нет свежих данных')
        return new

    def pending(self):
        with self.db() as db:
            return [dict(s) for s in db.execute("""SELECT game,start,teams,eng FROM signals
                     WHERE state='open' AND market IN ('over','under') GROUP BY game""")]

    def report(self,now):
        with self.db() as db:
            meta={k:json.loads(v) for k,v in db.execute('SELECT k,v FROM meta')}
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
                count=r['win']+r['loss']
                r['rate']=100*r['win']/count if count else None
                r['roi']=100*r['profit']/(STAKE*r['priced']) if r['priced'] else None
                r['forwardROI']=100*r['forwardP']/(STAKE*r['forwardN']) if r['forwardN'] else None
            recent=[dict(s) for s in db.execute("""SELECT id,sid,opened,teams,sec,score,label,
                    price,state,result,pnl,evidence FROM signals ORDER BY id DESC LIMIT 100""")]
        if now-meta.get('last',0)>180:
            meta['live']=[]
        return dict(now=now,board=board,recent=recent,meta=meta)
