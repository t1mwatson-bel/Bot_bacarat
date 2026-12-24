import os
import socket
import ssl
import unittest
from unittest.mock import patch
from urllib.error import URLError, HTTPError
from urllib.parse import urlsplit

from bot import diagnostic, live_source
from feed import DEFAULT_URL


class SourceTests(unittest.TestCase):
    def test_select_feed(self):
        with patch.dict(os.environ, {'LIVE_URL': '   '}):
            self.assertEqual(live_source()[0], DEFAULT_URL)
        with patch.dict(os.environ, {'LIVE_URL': ' "https://feed.example/" '}):
            url, host, source = live_source()
            self.assertEqual(host, 'feed.example')
            self.assertEqual(source, 'LIVE_URL')
            self.assertEqual(urlsplit(url).path, urlsplit(DEFAULT_URL).path)
            self.assertEqual(urlsplit(url).query, urlsplit(DEFAULT_URL).query)
        with patch.dict(os.environ, {'LIVE_URL': r'https://feed.example/game?a=1\&b=2'}):
            self.assertEqual(live_source()[0], 'https://feed.example/game?a=1&b=2')

    def test_bad_input(self):
        for url in ('file:///test','https://user:token@private.example','no protocol'):
            with patch.dict(os.environ, {'LIVE_URL': url}):
                with self.assertRaises(ValueError):
                    live_source()

    def test_errors_hide_credentials(self):
        for error, label in [
            (socket.gaierror(socket.EAI_NONAME, 'SECRET'), 'DNS'),
            (socket.gaierror(socket.EAI_AGAIN, 'SECRET'), 'временный'),
            (ssl.SSLCertVerificationError('SECRET'), 'TLS'),
            (TimeoutError('SECRET'), 'Таймаут'),
            (ConnectionRefusedError('SECRET'), 'отклонил'),
            (ConnectionResetError('SECRET'), 'сброшено'),
            ('SECRET', 'URLError'),
        ]:
            text = diagnostic(URLError(error))
            self.assertIn(label, text)
            self.assertNotIn('SECRET', text)
        self.assertEqual(diagnostic(HTTPError('SECRET',403,'SECRET',{},None)), 'HTTP 403')
