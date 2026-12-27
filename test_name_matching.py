"""Regression tests for archive matching, with no external network."""
import json
import tempfile
import unittest
from pathlib import Path

from feed import parse
from results import match, myscore_match, normalize, team_relation, reconcile
from store import Lab, TTL
from test_lab import NOW, fixture


class NameMatching(unittest.TestCase):
    def setUp(self):
        self.row=parse(fixture())
        self.start=self.row['start']
        self.now=NOW+7200
        self.ticket=dict(game='101',start=self.start,league='Чемпионат России. Премьер-лига',
            teams=json.dumps(['Спартак Москва','Локомотив']),
            eng=json.dumps(['Spartak Moscow','Lokomotiv']))
        self.g=dict(id=123,teams=['Спартак Масква','Локомотив'],start_time=self.start,
                    status='Завершен',score={'team_home':0,'team_away':1})
        self.league='Россия. Премьер-лига'

    def my(self,*games,league=None):
        return myscore_match(self.ticket,[dict(leagueName=self.league if league is None else league,
                            games=list(games))],self.now)

    def test_normalization_and_minor_variants(self):
        self.assertEqual(normalize('Йокерит'),normalize('Иокерит'))
        for a,b in [('Спартак Москва','Спартак Масква'),('Локомотив','Локмотив'),
                    ('Локомотив','Локко мотив'),('Локомотив','Локмоотив'),
                    ('Локомотив','Lokomotiv')]:
            self.assertGreater(team_relation(normalize(a),normalize(b)),0,(a,b))
        self.assertEqual(team_relation(normalize('ФК Спартак Москва'),normalize('Спартак Москва')),2)

    def test_single_typo_on_either_side(self):
        self.assertEqual(self.my(self.g),(0,1))
        self.assertEqual(self.my(dict(self.g,teams=['Спартак Москва','Локмотив'])),(0,1))

    def test_mixed_language(self):
        self.assertEqual(self.my(dict(self.g,teams=['Spartak Moscow','Локомотив'])),(0,1))
        self.assertEqual(self.my(dict(self.g,teams=['Спартак Масква','Lokomotiv'])),(0,1))

    def test_requires_exact_opponent(self):
        self.assertIsNone(self.my(dict(self.g,teams=['Спартак Масква','Локмотив'])))
        self.assertIsNone(self.my(dict(self.g,teams=['Спартак Масква','Динамо'])))
        self.assertIsNone(self.my(dict(self.g,teams=['Локомотив','Спартак Масква'])))

    def test_reserves_women_youth_and_short_codes(self):
        for suffix in (' 2','2',' II',' B',' U19',' U-21',' Women',' Ж',' резерв'):
            self.assertEqual(team_relation(normalize('Спартак'),normalize('Спартак'+suffix)),0,suffix)
        self.assertEqual(team_relation('abc','abd'),0)
        self.assertEqual(team_relation('u19 спартак','u21 спартак'),0)
        self.assertEqual(team_relation('спартак b','спартак c'),0)

    def test_time_and_league(self):
        self.assertEqual(self.my(dict(self.g,start_time=self.start+600)),(0,1))
        self.assertIsNone(self.my(dict(self.g,start_time=self.start+901)))
        self.assertIsNone(self.my(self.g,league='Англия. Премьер-лига'))
        self.assertIsNone(self.my(self.g,league='Россия. Премьер-лига Women'))
        self.assertEqual(self.my(self.g,league=''),(0,1))
        self.assertIsNone(self.my(dict(self.g,start_time=self.start+301),league=''))

    def test_ambiguity_even_if_one_candidate_not_finished(self):
        exact=dict(self.g,id=456,teams=['Спартак Москва','Локомотив'])
        self.assertIsNone(self.my(self.g,exact))
        self.assertIsNone(self.my(self.g,dict(exact,status='LIVE')))
        self.assertIsNone(self.my(dict(self.g,status='LIVE')))
        self.assertIsNone(self.my(dict(self.g,extraTime=True)))
        self.assertIsNone(self.my(dict(self.g,score={'team_home':None,'team_away':1})))

    def test_mayscor_typo_and_conflict(self):
        g=dict(id='a',blockType='match',time=self.start,endTime=self.start+7000,
               commandA_name='Спартак Масква',commandB_name='Локомотив',
               commandA_score='0',commandB_score='1',status='3')
        self.assertEqual(match(self.ticket,[g],self.now),(0,1))
        self.assertIsNone(match(self.ticket,[dict(g,time=self.start+301)],self.now))
        self.assertIsNone(match(self.ticket,[g,dict(g,id='b',status='2')],self.now))

    def test_recover_expired_loss_and_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab=Lab(Path(tmp)/'db')
            lab.tick([self.row],NOW)
            with lab.db() as db:
                db.execute('UPDATE signals SET teams=?,eng=?,league=?',
                           (self.ticket['teams'],self.ticket['eng'],self.ticket['league']))
            now=NOW+TTL+100
            lab.expire(now)
            lab=Lab(lab.path)
            self.assertTrue(lab.path.with_name('db.before-fuzzy-results.bak').exists())
            def archive(date):
                return [dict(leagueName=self.league,games=[self.g])]
            self.assertEqual(reconcile(lab,now,lambda url:[],fetch_myscore=archive),1)
            r=lab.report(now)['board'][14]
            self.assertEqual((r['loss'],r['bank']),(1,9900))
            self.assertEqual(reconcile(lab,now+300,lambda url:[],fetch_myscore=archive),0)
