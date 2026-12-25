import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import alerts
import elite
from test_lab import NOW, fixture
from feed import parse
from store import Lab


class EliteTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab = Lab(Path(tmp.name)/'db')
        alerts.initialize(self.lab)
        elite.initialize(self.lab)

    @patch('alerts.send_text', return_value=7)
    def test_channels(self, send):
        self.lab.tick([parse(fixture(16))], NOW)
        with self.lab.db() as db:
            db.execute("DELETE FROM signals WHERE id<>(SELECT min(id) FROM signals)")
            db.execute("UPDATE signals SET sid=3,price=1.95,stake=100,market='over',line=2.5,label='ТБ 2.5'")
            for sid, price in [(5,1.95),(26,None),(9,2.1)]:
                db.execute("""INSERT INTO signals(game,sid,opened,teams,league,sec,period,score,market,line,label,price,stake)
                    SELECT game,?,opened,teams,league,sec,period,score,market,line,label,?,100 FROM signals WHERE sid=3""",(sid,price))
        args = self.lab,'token'
        alerts.deliver(*args,'lab',NOW)
        alerts.deliver(*args,'second',NOW,True)
        msg = send.call_args.args[2]
        self.assertIn('#09',send.call_args_list[0].args[2])
        self.assertIn('ELITE',msg)
        self.assertIn('#03',msg)
        self.assertIn('#05',msg)
        self.assertNotIn('#26',msg)
        self.assertNotIn('#09',msg)
        self.assertEqual(msg.count('ТБ 2.5'),1)
        elite.initialize(self.lab)
        self.assertFalse(alerts.deliver(*args,'second',NOW,True))
        with self.lab.db() as db:
            db.execute("UPDATE signals SET state='win',result='2:1'")
        for chat,mode in [('second',True),('lab',False)]:
            self.assertTrue(alerts.refresh(*args,chat,NOW,mode))
            self.assertEqual(send.call_args.args[1],chat)
            self.assertIn('✅',send.call_args.args[2])
            self.assertEqual(send.call_args.args[3],7)

    def test_rotation(self):
        with self.lab.db() as db:
            def add(sid,n,state='win'):
                db.executemany("""INSERT INTO signals(sid,closed,state,stake,price,pnl)
                    VALUES(?,1,?,100,2,?)""",[(sid,state,100 if state=='win' else -100)]*n)
            add(9,129)
            self.assertFalse(elite.allowed(db,9,2))
            add(9,1)
            self.assertTrue(elite.allowed(db,9,2))
            add(9,15,'loss')
            self.assertFalse(elite.allowed(db,9,2))
            add(9,130)
            self.assertTrue(elite.allowed(db,9,2))
            add(3,5,'loss')
            self.assertFalse(elite.allowed(db,3,2))
            add(5,30)
            self.assertFalse(elite.allowed(db,5,2))
