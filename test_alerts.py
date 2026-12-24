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
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab = Lab(Path(tmp.name)/'db')

    def push(self, now=NOW):
        return alerts.deliver(self.lab,'test','test',now)

    @patch('alerts.send_text')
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

    @patch('alerts.send_text')
    def test_no_old_signals(self, send):
        self.lab.tick([parse(fixture())], NOW)
        alerts.initialize(self.lab)
        self.assertFalse(self.push())
        self.lab.tick([parse(dict(fixture(),id=102,mainGameId=102))], NOW)
        self.assertFalse(self.push(NOW+121))
        send.assert_not_called()

    @patch('alerts.send_text',side_effect=[TimeoutError(),None])
    def test_retry(self, send):
        alerts.initialize(self.lab)
        self.lab.tick([parse(fixture())], NOW)
        with self.assertRaises(TimeoutError):
            self.push()
        self.assertTrue(self.push())
        self.assertFalse(self.push())
