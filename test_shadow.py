import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import alerts
import elite
from feed import parse
from store import Lab, publication_stats
from test_lab import NOW, fixture


class ShadowTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab = Lab(Path(tmp.name)/'db')
        alerts.initialize(self.lab)
        elite.initialize(self.lab)

    def history(self, sid=15):
        with self.lab.db() as db:
            db.executemany("""INSERT INTO signals(game,sid,closed,state,stake,price,pnl,forward)
                VALUES (?,?,?,?,100,2,?,?)""",
                [(str(i+10000),sid,NOW-1,'win' if i%30<14 else 'loss',
                  100 if i%30<14 else -100,int(i>=30)) for i in range(60)])

    def test_confirmed_only_and_return(self):
        self.history()
        with self.lab.db() as db:
            self.assertTrue(publication_stats(db)[15]['shadow'])
            self.assertFalse(publication_stats(db,NOW-1))
            for col in ('live_result=1','price=NULL','stake=0',"state='void'",'forward=0'):
                db.execute('SAVEPOINT one')
                db.execute('UPDATE signals SET '+col+' WHERE id=60')
                self.assertFalse(publication_stats(db)[15]['shadow'])
                db.execute('ROLLBACK TO one')
                db.execute('RELEASE one')
            db.execute("UPDATE signals SET state='win', pnl=100 WHERE id=60")
            self.assertFalse(publication_stats(db)[15]['shadow'])

    @patch('alerts.send_text',return_value=123)
    def test_mixed(self,send):
        self.history()
        self.lab.tick([parse(fixture(16))], NOW)
        self.assertTrue(self.lab.report(NOW)['board'][14]['shadow'])
        self.assertTrue(alerts.deliver(self.lab,'test','test',NOW))
        self.assertNotIn('#15',send.call_args.args[2])
        self.assertIn('#16',send.call_args.args[2])
        self.assertFalse(alerts.deliver(self.lab,'test','test',NOW))

    @patch('alerts.send_text')
    def test_both_cursors_and_history(self,send):
        self.history()
        self.lab.tick([parse(fixture(16))], NOW)
        with self.lab.db() as db:
            db.execute("DELETE FROM signals WHERE sid!=15")
        for leaders in (True,False):
            self.assertTrue(alerts.deliver(self.lab,'test','test',NOW,leaders))
            self.assertFalse(alerts.deliver(self.lab,'test','test',NOW,leaders))
        send.assert_not_called()
        self.assertEqual(self.lab.report(NOW)['board'][14]['open'],1)
