import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import alerts
import elite
import bot
from feed import parse
from selection import selection, eligible, strategy
from store import Lab
from test_lab import NOW, fixture


class SelectionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab = Lab(Path(tmp.name)/'db')
        alerts.initialize(self.lab)
        elite.initialize(self.lab)
        self.lab.meta('archive',dict(time=NOW-1,error=''))

    def seed(self,sid=15,wins=18,league='Лига 1'):
        with self.lab.db() as db:
            db.executemany("""INSERT INTO signals(game,sid,league,closed,state,stake,price,pnl,forward)
                VALUES (?,?,?,?,?,100,2,?,?)""",
                [(str(i+10000),sid,league,NOW-1,'win' if i%30<wins else 'loss',
                  100 if i%30<wins else -100,int(i>=30)) for i in range(60)])

    def test_cutoffs_and_return(self):
        self.seed()
        with self.lab.db() as db:
            self.assertFalse(selection(db)[0][15]['shadow'])
            self.assertFalse(selection(db,NOW-1)[0])
            for col in ('live_result=1','price=NULL','stake=0',"state='void'","state='push'",'forward=0'):
                db.execute('SAVEPOINT one')
                db.execute('UPDATE signals SET '+col+' WHERE id=60')
                self.assertTrue(selection(db)[0][15]['shadow'])
                db.execute('ROLLBACK TO one')
                db.execute('RELEASE one')
            db.execute("UPDATE signals SET state='loss',pnl=-100 WHERE id BETWEEN 31 AND 34")
            self.assertTrue(selection(db)[0][15]['shadow'])
            db.execute("UPDATE signals SET state='win',pnl=100 WHERE id BETWEEN 31 AND 34")
            self.assertFalse(selection(db)[0][15]['shadow'])

    def test_positive_both_samples(self):
        self.assertFalse(strategy(60,33,6000,60,30,3000,10)['shadow'])
        self.assertTrue(strategy(60,33,6000,0,30,3000,10)['shadow'])
        self.assertTrue(strategy(60,33,6000,60,30,3000,0)['shadow'])
        self.assertTrue(strategy(60,29,6000,60,30,3000,10)['shadow'])

    def test_leagues(self):
        self.seed()
        self.seed(16,0)
        with self.lab.db() as db:
            _, leagues=selection(db)
            self.assertEqual(leagues['Лига 1']['games'],60)
            self.assertTrue(leagues['Лига 1']['reason'])
            db.execute("UPDATE signals SET league='Малая' WHERE id<10")
            self.assertTrue(selection(db)[1]['Малая']['reason'])

    def test_fail_closed(self):
        self.seed()
        row=dict(sid=15,league='Лига 1',opened=NOW,price=2,stake=100)
        with self.lab.db() as db:
            self.assertEqual(eligible(db,[row],NOW),[row])
            for changes in [dict(price=None),dict(league='Новая'),dict(sid=16),dict(price=1)]:
                self.assertFalse(eligible(db,[dict(row,**changes)],NOW))
            self.assertFalse(eligible(db,[row],NOW+900))
            self.lab.put(db,'archive',dict(time=NOW,error='error'))
            self.assertFalse(eligible(db,[row],NOW))

    @patch('alerts.send_text',return_value=123)
    def test_mixed_and_refresh(self,send):
        self.seed()
        self.lab.tick([parse(fixture(16))], NOW)
        self.assertTrue(alerts.deliver(self.lab,'test','test',NOW))
        self.assertIn('#15',send.call_args.args[2])
        self.assertNotIn('#16',send.call_args.args[2])
        self.assertFalse(alerts.deliver(self.lab,'test','test',NOW))
        self.lab.meta('archive',{})
        self.lab.final('101',(1,1),NOW+200,'FT')
        self.assertTrue(alerts.refresh(self.lab,'test','test',NOW+200))

    @patch('alerts.send_text')
    def test_both_cursors_and_history(self,send):
        self.seed(wins=12)
        self.lab.tick([parse(fixture(16))], NOW)
        for leaders in (True,False):
            self.assertTrue(alerts.deliver(self.lab,'test','test',NOW,leaders))
            self.assertFalse(alerts.deliver(self.lab,'test','test',NOW,leaders))
        send.assert_not_called()
        self.assertEqual(self.lab.report(NOW)['board'][14]['open'],1)

    def test_watchdog(self):
        from threading import Event
        with patch('bot.multiprocessing.get_context') as ctx, patch('bot.time.monotonic',side_effect=[0,481]):
            job=ctx.return_value.Process.return_value
            with self.assertRaises(TimeoutError):
                bot.supervised_cycle(self.lab,Event())
            job.kill.assert_called_once()
            job.join.assert_called_once()
        bot.supervised_cycle(self.lab,Event())
        self.assertTrue(self.lab.report(bot.stamp())['archiveReady'])
