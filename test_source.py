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

    def test_card_selects_list_on_the_same_host(self):
        for host in ('1xlite-15988.pro', 'new.example'):
            card = (f'https://{host}/service-api/main-live-feed/v3/gameInfo'
                    '?fcountry=1&gameId=782159842&gr=285&lng=ru&ref=1')
            with patch.dict(os.environ, {'LIVE_URL': card}):
                url, domain, _ = live_source()
                self.assertEqual(domain, host)
                self.assertEqual(url, f'https://{host}/service-api/main-live-feed/v3/games1x2'
                                 '?cfView=3&count=40&fcountry=1&gr=2336&grMode=4&lng=ru&ref=1')
                self.assertNotIn('gameId', url)

    def test_explicit_list_keeps_custom_filters(self):
        feed = 'https://feed.example/service-api/main-live-feed/v3/games1x2?count=80&ref=7'
        with patch.dict(os.environ, {'LIVE_URL': feed}):
            self.assertEqual(live_source()[0], feed)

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
