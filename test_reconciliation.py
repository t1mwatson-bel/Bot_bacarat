import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import alerts
import elite
from engine import RULES, CONDITIONS, features, pick
from feed import parse
from results import reconcile, match, card_url, myscore_match, myscore_fetch, day
from feed import period_score
from store import Lab, TTL
from test_lab import NOW, fixture


class Reconciliation(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab=Lab(Path(tmp.name)/'db')

    def test_expired_loss_and_both_channels(self):
        alerts.initialize(self.lab)
        elite.initialize(self.lab)
        self.lab.tick([parse(fixture())],NOW)
        with self.lab.db() as db:
            sig=db.execute("SELECT id FROM signals WHERE sid=15").fetchone()[0]
            for table, chat in [('telegram_entries','lab'),('elite_entries','elite')]:
                db.execute(f"INSERT INTO {table}(sig,chat,mid,last_state) VALUES(?,?,7,'open')",(sig,chat))
        self.lab.expire(NOW+TTL+100)
        t=self.lab.pending()[0]
        self.assertEqual(t['game'],'101')
        now=NOW+TTL+200
        card=fixture(90,'1-1')
        card['scores']['isFinished']=True
        card['scores'].pop('timer')
        def fetch(url):
            if 'gameEvents' in url:
                return {'data':card}
            raise TimeoutError()
        self.assertEqual(reconcile(self.lab,now,fetch,'https://feed.example/live'),1)
        self.assertEqual(self.lab.report(now)['board'][14]['loss'],1)
        self.assertEqual(self.lab.report(now)['board'][14]['bank'],9900)
        with patch('alerts.send_text',return_value=7) as send:
            for chat,mode in [('lab',False),('elite',True)]:
                self.assertTrue(alerts.refresh(self.lab,'token',chat,now,mode))
                self.assertIn('❌ Не зашло',send.call_args.args[2])
                self.assertEqual(send.call_args.args[3],7)
        self.assertEqual(reconcile(self.lab,now+300,fetch,'https://feed.example/live'),0)

    def test_verified_card_query_and_period_score(self):
        self.assertEqual(card_url('https://feed.example/service-api/main-live-feed/v3/games1x2?gr=2336','101'),
                         'https://feed.example/service-api/main-live-feed/v3/gameEvents?cfView=3&fcountry=1&gameId=101&gr=285&lng=ru&ref=1')
        scores={'periodScores':[{'period':1},{'period':2,'scoreOpp1':1,'scoreOpp2':2}],
                'periodScoresStr':'0-0,1-2'}
        self.assertEqual(period_score(scores,1),[0,0])

    def test_no_final_no_loss(self):
        self.lab.tick([parse(fixture())],NOW)
        card=fixture(90,'1-1')
        card['scores']['timer']['timeRun']=False
        def fetch(url):
            return card if 'gameEvents' in url else []
        now=NOW+7200
        self.assertEqual(reconcile(self.lab,now,fetch,'https://feed.example/live'),0)
        self.assertEqual(self.lab.report(now)['board'][14]['open'],1)
        card['scores']['isFinished']=True
        card['id']=999
        self.assertEqual(reconcile(self.lab,now,fetch,'https://feed.example/live'),0)

    def test_archive_older_than_52_hours(self):
        row=parse(fixture())
        self.lab.tick([row],NOW)
        now=NOW+80*3600
        self.lab.expire(now)
        g=dict(id='a',blockType='match',time=row['start']+500,endTime=row['start']+7000,
               commandA_name='Синие',commandB_name='Зеленые',commandA_score='1',commandB_score='1',status='3')
        self.assertEqual(reconcile(self.lab,now,lambda url:[g]),1)
        self.assertEqual(self.lab.report(now)['board'][14]['loss'],1)

    def test_myscore_reopens_expired_and_settles_without_mayscor(self):
        row=parse(fixture())
        self.lab.tick([row],NOW)
        now=NOW+TTL+100
        self.lab.expire(now)
        g=dict(id=123,teams=['Синие','Зеленые'],start_time=row['start'],
               status='Завершен',score={'team_home':1,'team_away':1})
        leagues=[{'leagueName':'Лига 1','games':[g]}]
        called=[]
        def fetch_myscore(date):
            called.append(date)
            return leagues
        def fail(url):
            raise TimeoutError()
        self.assertEqual(reconcile(self.lab,now,fail,fetch_myscore=fetch_myscore),1)
        self.assertEqual(called,[day(row['start'])])
        r=self.lab.report(now)['board'][14]
        self.assertEqual((r['loss'],r['bank']),(1,9900))
        with self.lab.db() as db:
            s=db.execute("SELECT result FROM signals WHERE sid=15").fetchone()[0]
            self.assertIn('Myscore.club',s)

    def test_myscore_strict_identity_and_explicit_final(self):
        row=parse(fixture())
        self.lab.tick([row],NOW)
        t=self.lab.pending()[0]
        now=NOW+7200
        g=dict(id=123,teams=['Синие','Зеленые'],start_time=row['start'],
               status='Завершен',score={'team_home':0,'team_away':0})
        def get(games,league='Лига 1'):
            return myscore_match(t,[{'leagueName':league,'games':games}],now)
        self.assertEqual(get([g]),(0,0))
        self.assertIsNone(get([dict(g,status=90)]))
        self.assertIsNone(get([dict(g,score={'team_home':None,'team_away':0})]))
        self.assertIsNone(get([dict(g,score={'team_home':False,'team_away':1})]))
        self.assertIsNone(get([dict(g,teams=['Зеленые','Синие'])]))
        self.assertIsNone(get([dict(g,start_time=row['start']+901)]))
        self.assertIsNone(get([g,dict(g,id=124)]))
        self.assertIsNone(get([g],'Кубок'))
        self.assertIsNone(get([dict(g,extraTime=True)]))
        self.assertIsNone(myscore_match(t,[{'games':[g]}],NOW))

    def test_myscore_calendar_post_rejects_wrong_date(self):
        from datetime import date
        class Response:
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,*args): return json.dumps([{'games':[{'liveDatetime':'2026-12-25T10:00:00+03:00'}]}]).encode()
        with patch('results.urlopen',return_value=Response()) as urlopen:
            self.assertTrue(myscore_fetch(date(2026,12,25)))
            req=urlopen.call_args.args[0]
            self.assertEqual(req.get_method(),'POST')
            self.assertEqual(json.loads(req.data),{'date':'2026-12-25'})
            with self.assertRaises(ValueError):
                myscore_fetch(date(2026,12,24))

    def test_myscore_failure_falls_back_to_archive(self):
        row=parse(fixture())
        self.lab.tick([row],NOW)
        g=dict(id='a',blockType='match',time=row['start'],endTime=row['start']+7000,
               commandA_name='Синие',commandB_name='Зеленые',commandA_score='1',commandB_score='1',status='3')
        def unavailable(date):
            raise TimeoutError()
        self.assertEqual(reconcile(self.lab,NOW+7200,lambda url:[g],fetch_myscore=unavailable),1)
        self.assertEqual(self.lab.report(NOW+7200)['board'][14]['loss'],1)

    def test_mirrors(self):
        for sid in range(51,55):
            mirror=RULES[sid-1]
            original=RULES[mirror['mirror_of']-1]
            row=parse(fixture(mirror['minutes'][0]))
            row['odds']['2.5']={'over':2.55,'under':1.48}
            d=features(row,[])
            for k,_,n in CONDITIONS[sid]:
                d[k]=n
            a=pick(original,row,d)
            b=pick(mirror,row,d)
            self.assertEqual((a[0],b[0]),('under','over'))
            self.assertEqual(a[1],b[1])
            self.assertEqual(b[2],row['odds'][str(b[1])]['over'])
            self.assertEqual(a[4],b[4])
            for pair in row['odds'].values():
                pair.pop('over',None)
            self.assertIsNone(pick(mirror,row,d))

    def test_mirror_bank_and_restart(self):
        row=parse(fixture(82))
        row['odds']['2.5']={'over':2.55,'under':1.48}
        d=features(row,[])
        for k,_,n in CONDITIONS[45]:
            d[k]=n
        with patch('store.features',return_value=d):
            self.lab.tick([row],NOW)
        self.lab.final('101',(2,1),NOW+2000,'FT')
        self.lab=Lab(self.lab.path)
        board=self.lab.report(NOW+2000)['board']
        self.assertEqual(board[44]['bank'],9900)
        self.assertEqual(board[53]['bank'],10155)
        self.assertTrue(self.lab.path.with_name('db.before-mirrors.bak').exists())
        self.assertTrue(self.lab.path.with_name('db.before-myscore.bak').exists())

    def test_elite_unconfirmed_and_seed_decline(self):
        elite.initialize(self.lab)
        with self.lab.db() as db:
            db.executemany("INSERT INTO signals(sid,closed,state,stake,price,pnl,live_result) VALUES(?,?,?,?,?,?,?)",
                [(9,1,'win',100,2,100,1)]*130)
            self.assertFalse(elite.allowed(db,9,2))
            db.execute("UPDATE signals SET live_result=0")
            self.assertTrue(elite.allowed(db,9,2))
            # Positive profit alone must not qualify a pilot with sub-65% accuracy.
            db.executemany("INSERT INTO signals(sid,closed,state,stake,price,pnl) VALUES(3,1,?,100,4,?)",
                [('win',300)]*2+[('loss',-100)]*3)
            self.assertFalse(elite.allowed(db,3,2))
