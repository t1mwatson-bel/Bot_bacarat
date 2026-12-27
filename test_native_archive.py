import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from feed import parse
from native_archive import calendar_url, complete_items, identify, result_score
from results import day, reconcile
from store import Lab, TTL
from test_lab import NOW, fixture


class NativeArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'lab.db'
        self.lab=Lab(self.path)
        raw=fixture()
        raw['liga']['id']=88637
        self.row=parse(raw)
        self.lab.tick([self.row],NOW)
        self.now=self.row['start']+121*60
        self.champs=[dict(id=88637,sportId=1,name='Лига 1')]
        self.game=dict(id=101,sportId=1,champId=88637,opp1='Синие',
                       opp2='Зеленые',dateStart=self.row['start'],
                       score='1:1 (1:1,0:0)',dopInfo='',gameTypeName='',gameVidName='')
        self.urls=[]

    def fake(self,games=None,champs=None):
        def fetch(url):
            self.urls.append(url)
            q=parse_qs(urlsplit(url).query)
            if '/champs?' in url:
                self.assertEqual(q['sportIds'],['1'])
                items=self.champs if champs is None else champs
            elif '/games?' in url:
                self.assertEqual(q['champId'],['88637'])
                items=[self.game] if games is None else games
            else:
                self.fail('unexpected URL '+url)
            return dict(count=len(items),items=items)
        return fetch

    def no_secondary(self,*args):
        self.fail('secondary lookup not expected')

    def check(self,fetch=None,now=None):
        return reconcile(self.lab,self.now if now is None else now,self.no_secondary,
                         fetch_myscore=self.no_secondary,fetch_native=fetch or self.fake())

    def signal(self):
        with self.lab.db() as db:
            return dict(db.execute('SELECT * FROM signals WHERE sid=15').fetchone())

    def test_loss_resolves_and_idempotent(self):
        self.assertEqual(self.lab.pending()[0]['champ_id'],88637)
        self.assertEqual(self.check(),1)
        s=self.signal()
        self.assertEqual((s['state'],s['pnl']),('loss',-100))
        self.assertIn('1xBet',s['result'])
        self.assertEqual(self.lab.report(self.now)['board'][14]['bank'],9900)
        self.assertEqual(self.check(now=self.now+300),0)
        self.assertEqual(self.signal(),s)
        self.assertEqual(len(self.urls),2)

    def test_different_id_unique_exact_identity(self):
        self.assertEqual(self.check(self.fake([dict(self.game,id=782902635)])),1)
        self.assertEqual(self.signal()['state'],'loss')

    def test_two_possible_ids_stay_pending(self):
        self.assertEqual(self.check(self.fake([dict(self.game,id=202),dict(self.game,id=203)])),0)
        self.assertEqual(self.signal()['state'],'open')

    def test_exact_id_wins_over_other_id(self):
        self.assertEqual(self.check(self.fake([dict(self.game,id=202,score='3:1 (1:1,2:0)'),self.game])),1)
        self.assertEqual(self.signal()['state'],'loss')

    def test_identity_conflict_blocks_fallback(self):
        self.assertEqual(self.check(self.fake([dict(self.game,opp1='Другие')]),now=self.now+7200),0)
        self.assertEqual(self.signal()['state'],'open')

    def test_not_final_or_inconsistent(self):
        for g in [dict(self.game,score='1:1'),dict(self.game,score='1:1 (0:1,0:0)'),
                  dict(self.game,status='live'),dict(self.game,dopInfo='пенальти'),
                  dict(self.game,score='1:1 (1:1,0:0,0:0)')]:
            self.assertIsNone(result_score(g))
            self.assertEqual(self.check(self.fake([g]),now=self.now+7200),0)
        self.assertEqual(self.signal()['state'],'open')

    def test_no_secondary_when_recent_or_live(self):
        self.assertEqual(self.check(self.fake([])),0)
        fresh=dict(self.row,updated=self.now,sec=90*60)
        self.lab.tick([fresh],self.now)
        self.urls.clear()
        self.assertEqual(self.check(),0)
        self.assertEqual(self.urls,[])

    def test_expired_history_recovered_and_backup(self):
        now=NOW+TTL+100
        self.lab.expire(now)
        self.assertEqual(self.signal()['state'],'void')
        Lab(self.path)
        with sqlite3.connect(str(self.path)+'.before-native-archive.bak') as db:
            self.assertEqual(db.execute('SELECT state FROM signals WHERE sid=15').fetchone()[0],'void')
        self.assertEqual(self.check(now=now),1)
        self.assertEqual(self.signal()['state'],'loss')

    def test_wrong_secondary_score_does_not_settle(self):
        self.lab.tick([dict(self.row,updated=NOW+60,sec=33*60,score=[1,3])],NOW+60)
        self.assertEqual(self.lab.pending()[0]['last_score'],'1:3')
        g=dict(id=99,teams=['Синие','Зеленые'],start_time=self.row['start'],
               status='Завершен',score={'team_home':0,'team_away':3})
        self.assertEqual(reconcile(self.lab,self.now+7200,lambda url:[],
                         fetch_myscore=lambda date:[{'leagueName':'Лига 1','games':[g]}],
                         fetch_native=self.fake([])),0)
        self.assertEqual(self.signal()['live_result'],1)

    def test_calendar_and_bad_payload(self):
        q=parse_qs(urlsplit(calendar_url(day(self.row['start']))).query)
        self.assertEqual(int(q['dateTo'][0])-int(q['dateFrom'][0]),86400)
        self.assertLessEqual(int(q['dateFrom'][0]),self.row['start'])
        self.assertLess(self.row['start'],int(q['dateTo'][0]))
        with self.assertRaises(ValueError):
            complete_items({'count':2,'items':[]})

    def test_games_query_exact_provider_order(self):
        from datetime import date
        url=calendar_url(date(2026,12,26),105759)
        self.assertEqual(url,
            'https://5loqqm9qao6y.top/service-api/result/web/api/v3/games?'
            'champId=105759&dateFrom=1798232400&dateTo=1798318800&lng=ru&ref=1')

    def test_denial_no_retries(self):
        def denied(url):
            self.urls.append(url)
            raise HTTPError(url,403,'denied',{},None)
        with self.assertRaises(RuntimeError):
            self.check(denied)
        self.assertEqual(len(self.urls),1)

    def test_first_half_from_separate_score(self):
        with self.lab.db() as db:
            db.execute("UPDATE signals SET market='half',line=2.5 WHERE sid=15")
        self.game['score']='3:1 (1:1,2:0)'
        self.assertEqual(self.check(),1)
        self.assertEqual(self.signal()['state'],'loss')
        self.assertIn('1-й тайм',self.signal()['result'])


if __name__=='__main__':
    unittest.main()
