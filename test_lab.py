import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from bot import digest, telegram
from engine import CONDITIONS, RULES, features, pick
from feed import parse, prices, read_games
from results import match, reconcile
from store import Lab, TTL

NOW=1798027200


def fixture(minute=32,score='1-1'):
    return {'sport':{'id':1},'id':101,'mainGameId':101,'startTs':NOW-1920,
            'opponent1':{'fullName':'Синие'},'opponent2':{'fullName':'Зелёные'},
            'liga':{'name':'Лига 1'},'updateTs':NOW,
            'scores':{'timer':{'timeRun':True,'timeSec':minute*60},'fullScore':score,
                      'currentPeriod':1 if minute<46 else 2,
                      'tabloStats':{'0':[{'id':k,'s1':str(a),'s2':str(b)}
                        for k,a,b in [(93,1.3,1.1),(59,3,2),(60,4,3),(58,12,10),
                                      (70,3,2),(45,32,28),(96,8,6),(71,0,0),
                                      (29,61,39),(47,2,1)]]}},
            'events':[{'groupId':17,'type':9,'parameter':3.5,'cf':1.95},
                      {'groupId':17,'type':10,'parameter':3.5,'cf':1.85}]}


class Cases(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'lab.db'
        self.lab=Lab(self.path)

    def signal(self,sid):
        return next(x for x in self.lab.report(NOW)['recent'] if x['sid']==sid)

    def test_strategies(self):
        self.assertEqual(len(set(r['title'] for r in RULES)),54)
        self.assertEqual(len(set(tuple(r['conditions']) for r in RULES[:50])),50)
        for rule in RULES:
            with self.subTest(sid=rule['id']):
                m=rule['minutes'][0]
                row=parse(fixture(m))
                d=features(row,[])
                for k,_,n in CONDITIONS[rule['id']]:
                    d[k]=n
                if rule.get('mirror_of') in (43,45):
                    row['odds'][str(sum(row['score'])+0.5)]={'over':2.1,'under':1.7}
                self.assertIsNotNone(pick(rule,row,d))
                self.assertIsNone(pick(rule,row,{}))
                self.assertIsNone(pick(rule,dict(row,running=False),d))

    def test_feed(self):
        f=fixture()
        self.assertEqual(parse(f)['stats']['xg'],[1.3,1.1])
        self.assertEqual(len(read_games([None,f,dict(f,sport={'id':2})])),1)
        self.assertIsNone(parse(dict(f,liga={'name':'Женщины'})))
        self.assertIsNone(parse(dict(f,mainGameId=200)))
        self.assertEqual(prices({'eventGroups':[{'groupId':17,'events':[f['events']]}]}),prices(f))
        self.assertEqual(prices(dict(f,isBlocked=True)),{})
        self.assertEqual(prices({'events':[dict(f['events'][0],parameter=2.25)]}),{})
        f['scores']['isBreak']=True
        self.assertEqual(self.lab.tick([parse(f)],NOW),0)

    def test_missing_data(self):
        row=parse(fixture())
        self.assertEqual(self.lab.tick([dict(row,stats={})],NOW),0)
        self.assertEqual(self.lab.tick([row],NOW+500),0)
        self.assertNotIn('shots5',features(row,[]))
        self.assertNotIn('shots5',features(row,[dict(row,period=2,sec=row['sec']-300)]))

    def test_price(self):
        r=parse(fixture())
        old=deepcopy(r)
        old['sec']-=300
        old['odds']['3.5']['over']=2.4
        d=features(r,[old])
        self.assertTrue(pick(RULES[35],r,d))
        self.assertNotIn('fall5',features(r,[dict(old,score=[1,0])]))
        old['odds']['4.5']=old['odds'].pop('3.5')
        self.assertNotIn('fall5',features(r,[old]))

    def test_restart_and_banks(self):
        self.lab.tick([parse(fixture(16))],NOW-10)
        row=parse(fixture())
        self.lab.tick([row],NOW)
        self.lab=Lab(self.path)
        self.assertEqual(self.lab.tick([dict(row,sec=row['sec']+30)],NOW+30),0)
        self.assertIsNone(self.signal(16)['price'])
        self.assertEqual(self.signal(15)['price'],1.95)
        self.lab.tick([],NOW+60)
        self.assertEqual(self.signal(15)['state'],'open')
        self.lab.final('101',(2,2),NOW+4000,'test')
        self.lab.final('101',(1,2),NOW+5000,'test')
        report=self.lab.report(NOW+5000)
        self.assertEqual(report['board'][14]['bank'],10095)
        self.assertEqual(report['board'][15]['bank'],10000)
        self.assertEqual(report['board'][14]['roi'],95)
        self.assertIsNone(report['board'][15]['roi'])
        self.assertEqual(report['meta']['live'],[])
        self.assertIn('ASTRA LAB',digest(report))

    def test_integer_push(self):
        f=fixture()
        for e in f['events']:
            e['parameter']=3
        self.lab.tick([parse(f)],NOW)
        self.lab.final('101',(2,1),NOW+4000,'test')
        self.assertEqual(self.signal(15)['state'],'push')
        self.assertEqual(self.signal(15)['pnl'],0)

    def test_archive(self):
        row=parse(fixture())
        self.lab.tick([row],NOW)
        s=self.lab.pending()[0]
        g=dict(id='a',blockType='match',time=str(row['start']),endTime=NOW+4800,
               commandA_name='Синие',commandB_name='Зелёные',commandA_score='1',commandB_score='1',status='3')
        now=NOW+5000
        self.assertIsNone(match(s,[g,dict(g,id='b')],now))
        self.assertIsNone(match(s,[dict(g,status='2')],now))
        self.assertIsNone(match(s,[dict(g,commandB_name='Зелёные U21')],now))
        self.assertIsNone(match(s,[dict(g,time=row['start']+901)],now))
        self.assertEqual(reconcile(self.lab,now,lambda url:[g]),1)
        self.assertEqual(self.signal(15)['pnl'],-100)
        self.assertAlmostEqual(self.lab.report(now)['board'][14]['draw'],1)

    def test_corner_window_and_half(self):
        self.lab.tick([parse(fixture(16))],NOW-10)
        row=parse(fixture(26))
        row['stats']['corners']=[1,1]
        self.lab.tick([row],NOW)
        second=parse(fixture(31))
        self.lab.tick([dict(second,updated=NOW+300)],NOW+300)
        self.assertEqual(self.signal(31)['state'],'open')
        third=parse(fixture(33))
        third['stats']['corners']=[4,2]
        self.lab.tick([dict(third,updated=NOW+420)],NOW+420)
        self.assertEqual(self.signal(31)['state'],'win')
        self.lab.tick([dict(third,updated=NOW+1200,sec=2700,pause=True,
                            running=False,first=[2,1])],NOW+1200)
        self.assertEqual(self.signal(16)['state'],'win')
        self.assertEqual(self.signal(16)['pnl'],0)
        self.lab.expire(NOW+TTL+1500)
        self.assertEqual(self.signal(15)['state'],'void')

    def test_forward_split(self):
        for i in range(31):
            row=dict(parse(fixture()),id=str(i))
            self.lab.tick([row],NOW)
            self.lab.final(str(i),(1,1) if i==30 else (2,2),NOW,'test')
        r=self.lab.report(NOW)['board'][14]
        self.assertEqual(r['forwardN'],1)
        self.assertEqual(r['forwardROI'],-100)
        self.assertEqual(r['priced'],31)

    @patch('alerts.urlopen')
    def test_telegram_opt_in(self,send):
        with patch.dict('os.environ',{'BOT_TOKEN':'dummy','ASTRA_CHAT_ID':''}):
            telegram(self.lab,NOW)
            send.assert_not_called()


if __name__=='__main__':
    unittest.main()

