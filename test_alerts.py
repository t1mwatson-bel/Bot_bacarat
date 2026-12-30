import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import alerts
from test_lab import NOW, fixture
from feed import parse
from store import Lab


class AlertsTest(unittest.TestCase):
    def setUp(self):
        # Exercise legacy routing/edit behaviour independently of the new entry gate.
        gate = patch('alerts.eligible', side_effect=lambda db, group, now: group)
        gate.start()
        self.addCleanup(gate.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab = Lab(Path(tmp.name)/'db')

    def push(self, now=NOW):
        return alerts.deliver(self.lab,'test','test',now)

    @patch('alerts.send_text', return_value=123)
    def test_group_and_restart(self, send):
        alerts.initialize(self.lab)
        self.lab.tick([parse(fixture(16))], NOW)
        self.assertTrue(self.push())
        text = send.call_args.args[2]
        for word in ('Синие — Зелёные', 'Без коэффициента', '1.95', '#16', '#15'):
            self.assertIn(word, text)
        self.lab = Lab(self.lab.path)
        alerts.initialize(self.lab)
        self.assertFalse(self.push())
        send.assert_called_once()

    @patch('alerts.send_text', return_value=123)
    def test_no_old_signals(self, send):
        self.lab.tick([parse(fixture())], NOW)
        alerts.initialize(self.lab)
        self.assertFalse(self.push())
        self.lab.tick([parse(dict(fixture(),id=102,mainGameId=102))], NOW)
        self.assertFalse(self.push(NOW+121))
        send.assert_not_called()

    @patch('alerts.send_text',side_effect=[TimeoutError(),123])
    def test_retry(self, send):
        alerts.initialize(self.lab)
        self.lab.tick([parse(fixture())], NOW)
        with self.assertRaises(TimeoutError):
            self.push()
        self.assertTrue(self.push())
        self.assertFalse(self.push())

    @patch('alerts.send_text', return_value=123)
    def test_edit_after_restart_and_var(self, send):
        alerts.initialize(self.lab)
        self.lab.tick([parse(fixture(16))], NOW)
        self.push()
        self.lab = Lab(self.lab.path)
        alerts.initialize(self.lab)
        self.lab.tick([parse(fixture(17,'2-1'))], NOW+60)
        args = self.lab, 'test', 'test'
        self.assertTrue(alerts.refresh(*args, NOW+60))
        _, _, text, mid = send.call_args.args
        self.assertEqual(mid, 123)
        self.assertIn('✅ Зашло', text)
        self.assertIn('⏳ Ожидает', text)
        self.assertFalse(alerts.refresh(*args, NOW+61))
        self.lab.tick([parse(fixture(18,'1-1'))], NOW+120)
        self.assertTrue(alerts.refresh(*args, NOW+120))
        self.assertNotIn('✅', send.call_args.args[2])
        self.assertEqual(send.call_args.args[3], 123)

    @patch('alerts.send_text', return_value=456)
    def test_loss_retry(self, send):
        alerts.initialize(self.lab)
        self.lab.tick([parse(fixture(16))], NOW)
        self.push()
        with self.lab.db() as db:
            db.execute("UPDATE signals SET state='loss', result='1:1' WHERE market='half'")
        args = self.lab, 'test', 'test'
        send.side_effect = [TimeoutError(), 456]
        with self.assertRaises(TimeoutError):
            alerts.refresh(*args, NOW)
        self.assertFalse(alerts.refresh(*args, NOW+1))
        self.assertTrue(alerts.refresh(*args, NOW+60))
        self.assertIn('❌ Не зашло · 1:1', send.call_args.args[2])
        self.assertFalse(alerts.refresh(*args, NOW+61))
