import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_lab import NOW, fixture
from feed import parse
from store import Lab
from bot import digest


class LiveSettlement(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab=Lab(Path(tmp.name)/'lab.db')

    def frame(self,minute,score,**kwargs):
        now=NOW+(minute-16)*60
        row=dict(parse(fixture(minute,score)),updated=now,**kwargs)
        self.lab.tick([row],now)
        return now

    def get(self,sid):
        with self.lab.db() as db:
            return dict(db.execute('SELECT * FROM signals WHERE sid=?',(sid,)).fetchone())

    def test_two_strategies_same_match(self):
        self.frame(16,'0-0')
        self.frame(34,'0-0')
        self.assertEqual(self.get(17)['state'],'open')
        now=self.frame(36,'1-0',running=False)
        for sid in (16,17):
            self.assertEqual(self.get(sid)['state'],'win')
            self.assertEqual(self.get(sid)['pnl'],0)
        report=self.lab.report(now)
        self.assertIn('✅ '+str(sum(r['win'] for r in report['board'])),digest(report))
        self.frame(37,'0-0')
        self.assertEqual(self.get(17)['state'],'open')
        self.frame(46,'0-1',first=[0,0])
        self.assertEqual(self.get(17)['state'],'loss')

    def test_score_already_nonzero(self):
        self.frame(16,'1-0')
        self.frame(18,'1-0')
        self.assertEqual(self.get(16)['state'],'open')
        self.frame(19,'1-1')
        self.assertEqual(self.get(16)['state'],'win')

    def test_second_half_does_not_count_for_first(self):
        self.frame(16,'0-0')
        self.frame(53,'1-0')
        self.assertEqual(self.get(16)['state'],'open')
        self.frame(54,'1-0',second=[1,0])
        self.assertEqual(self.get(16)['state'],'loss')

    def test_over_under_and_correction(self):
        self.frame(32,'1-1')
        with self.lab.db() as db:
            db.execute("UPDATE signals SET market='under' WHERE sid=8")
        self.frame(35,'2-1')
        self.assertEqual(self.get(15)['state'],'open')
        self.frame(37,'2-2')
        self.assertEqual(self.get(15)['pnl'],95)
        self.assertEqual(self.get(8)['pnl'],-100)
        self.frame(38,'2-1')
        self.assertEqual(self.get(15)['pnl'],0)
        self.assertEqual(self.get(8)['state'],'open')
        self.frame(50,'2-2')
        self.frame(51,'2-2')
        self.assertEqual(self.lab.report(NOW)['board'][14]['bank'],10095)
        self.lab.final('101',(2,1),NOW+7200,'test')
        self.assertEqual(self.get(15)['pnl'],-100)

    def test_upgrade_replay(self):
        self.frame(16,'0-0')
        with patch.object(self.lab,'settle_live'):
            now=self.frame(18,'0-1')
        self.lab=Lab(self.lab.path)
        self.assertEqual(self.get(16)['state'],'open')
        self.lab.recover(now+15)
        self.assertEqual(self.get(16)['state'],'win')
        self.assertEqual(self.lab.recover(now+20),0)

    def test_half_time_without_period_breakdown(self):
        self.frame(16,'0-0')
        self.frame(45,'0-0',pause=True,running=False)
        self.assertEqual(self.get(16)['state'],'loss')

    def test_existing_database(self):
        self.frame(16,'0-0')
        with self.lab.db() as db:
            if __import__('sqlite3').sqlite_version_info < (3,35,0):
                self.skipTest("DROP COLUMN requires SQLite 3.35")
            db.execute("ALTER TABLE signals DROP COLUMN live_result")
        self.lab=Lab(self.lab.path)
        self.frame(17,'1-0')
        self.assertEqual(self.get(16)['state'],'win')

    def test_archive_nil_nil(self):
        self.frame(16,'0-0')
        self.lab.final('101',(0,0),NOW+7200,'test')
        self.assertEqual(self.get(16)['state'],'loss')
