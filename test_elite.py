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

    def history(self, db, sid, n=5, state='win', live=0, closed=NOW-1):
        db.executemany("""INSERT INTO signals(sid,closed,state,stake,price,pnl,live_result)
                    VALUES(?,?,?,100,2,?,?)""",[(sid,closed,state,100 if state=='win' else -100,live)]*n)

    def candidates(self, db, rows):
        db.executemany("""INSERT INTO signals(game,sid,opened,market,line,price,stake)
                    VALUES('test',?,?,?,?,2,100)""",[(sid,NOW,market,line) for sid,market,line in rows])
        return db.execute("SELECT * FROM signals WHERE game='test' ORDER BY id").fetchall()

    @patch('alerts.send_text', return_value=7)
    def test_channels(self, send):
        # Exercise legacy routing/edit behaviour independently of the new entry gate.
        gate = patch('alerts.eligible', side_effect=lambda db, group, now: group)
        gate.start()
        self.addCleanup(gate.stop)
        self.lab.tick([parse(fixture(16))], NOW)
        with self.lab.db() as db:
            db.execute("DELETE FROM signals WHERE id<>(SELECT min(id) FROM signals)")
            db.execute("UPDATE signals SET sid=3,price=1.95,stake=100,market='over',line=2.5,label='ТБ 2.5'")
            for sid, price in [(5,1.95),(46,1.95),(26,None),(9,2.1)]:
                db.execute("""INSERT INTO signals(game,sid,opened,teams,league,sec,period,score,market,line,label,price,stake)
                    SELECT game,?,opened,teams,league,sec,period,score,market,line,label,?,100 FROM signals WHERE sid=3""",(sid,price))
            for sid in (3,5,46):
                self.history(db,sid)
        args = self.lab,'token'
        alerts.deliver(*args,'lab',NOW)
        alerts.deliver(*args,'second',NOW,True)
        msg = send.call_args.args[2]
        self.assertIn('#09',send.call_args_list[0].args[2])
        self.assertIn('ELITE',msg)
        self.assertIn('#03',msg)
        self.assertIn('#05',msg)
        self.assertIn('#46',msg)
        self.assertNotIn('#26',msg)
        self.assertNotIn('#09',msg)
        self.assertEqual(msg.count('ТБ 2.5'),1)
        self.assertEqual(elite.summary(self.lab)['total'],1)
        self.assertEqual(elite.summary(self.lab)['open'],1)
        elite.initialize(self.lab)
        self.assertFalse(alerts.deliver(*args,'second',NOW,True))
        with self.lab.db() as db:
            db.execute("UPDATE signals SET state='win',result='2:1' WHERE game IS NOT NULL")
        self.assertEqual(elite.summary(self.lab)['rate'],100.0)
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

    def test_no_same_family_and_no_different_lines(self):
        with self.lab.db() as db:
            for sid in (3,5,46): self.history(db,sid)
            group = self.candidates(db,[(3,'over',2.5),(5,'over',2.5),(46,'over',3.5)])
            self.assertEqual(elite.select(db,group),[])

    def test_no_provisional_history_or_future_outcomes(self):
        with self.lab.db() as db:
            self.history(db,3)
            self.history(db,46,live=1)
            self.history(db,46,closed=NOW+1)
            group = self.candidates(db,[(3,'over',2.5),(46,'over',2.5)])
            self.assertEqual(elite.select(db,group),[])
            self.history(db,46,n=5,state='loss')
            self.assertEqual(elite.select(db,group),[])

    def test_no_opposite_directions(self):
        with self.lab.db() as db:
            for sid in (3,46,26): self.history(db,sid)
            group = self.candidates(db,[(3,'over',2.5),(46,'over',2.5),(26,'under',2.5)])
            self.assertEqual(elite.select(db,group),[])

    def test_best_one_line_and_persistent_match_limit(self):
        with self.lab.db() as db:
            for sid,n in ((3,5),(46,10),(5,5),(26,10)): self.history(db,sid,n)
            group = self.candidates(db,[(3,'over',2.5),(46,'over',2.5),(5,'over',3.5),(26,'over',3.5)])
            picked=elite.select(db,group)
            self.assertEqual(len(picked),2)
            self.assertEqual(len({r['line'] for r in picked}),1)
            db.execute("INSERT INTO elite_sent_games(game) VALUES('test')")
        elite.initialize(self.lab)
        with self.lab.db() as db:
            self.assertEqual(elite.select(db,group),[])

    def test_migration_from_old_elite_cards(self):
        with self.lab.db() as db:
            group=self.candidates(db,[(3,'over',2.5)])
            db.execute("INSERT INTO elite_entries(sig,chat,mid) VALUES(?, 'elite', 123)",(group[0]['id'],))
        elite.initialize(self.lab)
        with self.lab.db() as db:
            self.assertTrue(db.execute("SELECT 1 FROM elite_sent_games WHERE game='test'").fetchone())

    def test_summary_excludes_live_and_old_cards(self):
        with self.lab.db() as db:
            group=self.candidates(db,[(3,'over',2.5),(46,'over',2.5)])
            db.execute("INSERT INTO elite_sent_games(game,sig) VALUES('test',?)",(group[0]['id'],))
            db.execute("INSERT INTO elite_sent_games(game) VALUES('old')")
            db.execute("UPDATE signals SET state='win',live_result=1 WHERE game='test'")
        self.assertEqual(elite.summary(self.lab)['total'],1)
        self.assertEqual(elite.summary(self.lab)['provisional'],1)
        self.assertIsNone(elite.summary(self.lab)['rate'])
        with self.lab.db() as db:
            db.execute("UPDATE signals SET state='loss',live_result=0 WHERE game='test'")
        self.assertEqual(elite.summary(self.lab)['rate'],0)
        self.assertEqual(elite.summary(self.lab)['loss'],1)
