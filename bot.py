"""ASTRA LAB • BotHost entry point. Public HTTP read-only, no betting API."""
import json
import logging
import os
import signal
import multiprocessing
import socket
import ssl
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
import alerts
import elite

from feed import DEFAULT_URL, read_games, get
from results import MSK, reconcile, myscore_fetch
from store import Lab

log=logging.getLogger('astra')
PAGE=Path(__file__).with_name('index.html')


def stamp():
    return int(time.time())


def diagnostic(exc):
    # Do not log the exception text: it can contain a signed URL or Telegram token.
    if isinstance(exc, HTTPError):
        return f'HTTP {exc.code}'
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, socket.gaierror):
        if reason.errno == socket.EAI_AGAIN:
            return 'DNS: временный сбой разрешения имени'
        return f'DNS: домен не разрешается (код {reason.errno})'
    if isinstance(reason, ssl.SSLCertVerificationError):
        return f'TLS: сертификат не прошёл проверку (код {getattr(reason, "verify_code", None)})'
    if isinstance(reason, ssl.SSLError):
        return 'TLS: ошибка защищённого соединения'
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return 'Таймаут подключения или чтения'
    if isinstance(reason, ConnectionRefusedError):
        return 'Сервер отклонил соединение'
    if isinstance(reason, ConnectionResetError):
        return 'Соединение сброшено'
    if isinstance(reason, OSError):
        return f'Сетевая ошибка (errno {reason.errno})'
    if isinstance(exc, URLError):
        return 'URLError: источник недоступен'
    if isinstance(exc, json.JSONDecodeError):
        return 'Вместо JSON получен другой ответ'
    return type(exc).__name__


def live_source():
    raw = os.getenv('LIVE_URL', '').strip().strip('"\'').strip()
    url = (raw or DEFAULT_URL).replace(r'\&', '&').replace('&amp;', '&')
    parts = urlsplit(url)
    if (parts.scheme not in ('http', 'https') or not parts.hostname
            or parts.username is not None or any(c.isspace() for c in url)):
        raise ValueError('LIVE_URL')
    # A gameInfo URL identifies the current provider, not a subscription to one fixture.
    base = urlsplit(DEFAULT_URL)
    card_path = base.path.rsplit('/', 1)[0] + '/gameInfo'
    if parts.path.rstrip('/') == card_path:
        url = parts._replace(path=base.path, query=base.query, fragment='').geturl()
        return url, parts.hostname, 'LIVE_URL (gameInfo → games1x2)'
    if parts.path in ('', '/') and not parts.query and not parts.fragment:
        url = parts._replace(path=base.path, query=base.query).geturl()
    return url, parts.hostname, 'LIVE_URL' if raw else 'встроенный адрес'


def digest(report):
    board=report['board']
    count=sum(x['open'] for x in board)
    ranked=sorted((x for x in board if not x['shadow']),
                  key=lambda r:r['confirmedForwardROI'],reverse=True)
    lines=['⚽ ASTRA LAB · '+datetime.fromtimestamp(report['now'],MSK).strftime('%d.%m %H:%M МСК'),
           f"В эфире {len(report['meta'].get('live',[]))} матчей · открыто {count}",
           f"Все исходы: ✅ {sum(x['win'] for x in board)} · ❌ {sum(x['loss'] for x in board)} · возвраты {sum(x['push'] for x in board)}",
           f"Только сбор истории: {sum(bool(x.get('shadow')) for x in board)} стратегий",
           f"Рассчитано с ценой {sum(x['priced'] for x in board)}"]
    if report['meta'].get('error'):
        lines.append('Лента недоступна')
    lines.append(f"Лиг в отборе {sum(not x['reason'] for x in report['leagues'])}")
    if not report['archiveReady']:
        lines.append('Пауза публикаций до успешной сверки')
    lines+=['Прошли отбор стратегий · проверочная выборка' if ranked else 'Идёт сбор выборки']
    for x in ranked[:5]:
        lines.append(f"#{x['id']:02} {x['title']} · {x['confirmedForwardN']} · ROI {x['confirmedForwardROI']:+.1f}%")
    lines.append('Виртуальный учёт')
    return '\n'.join(lines)


def telegram(lab,now):
    token=os.getenv('BOT_TOKEN','').strip()
    chat=os.getenv('ASTRA_CHAT_ID','').strip()
    if not token or not chat:
        return
    report=lab.report(now)
    hour=now//3600
    if report['meta'].get('digest')==hour:
        return
    alerts.send_text(token, chat, digest(report))
    lab.meta('digest',hour)


def scanner(lab,stop):
    try:
        url, host, source = live_source()
    except ValueError:
        message = 'Некорректный LIVE_URL. Укажите адрес с https:// и перезапустите бота'
        log.error(message)
        lab.meta('error',message)
        return
    log.info('Источник ленты: %s, домен %s', source, host)
    period=max(15,int(os.getenv('POLL_SECONDS','30')))
    while not stop.is_set():
        try:
            rows=read_games(get(url))
            count=lab.tick(rows,stamp())
            log.info('Лента: матчей %d, новых сигналов %d',len(rows),count)
        except Exception as exc:
            err=diagnostic(exc)
            log.warning('Лента: %s. Проверьте LIVE_URL',err)
            lab.meta('error',err)
        stop.wait(period)


def archive_cycle(lab):
    now = stamp()
    lab.expire(now)
    solved = reconcile(lab,now,live_url=live_source()[0],fetch_myscore=myscore_fetch,fetch_native=get)
    lab.meta('archive',dict(time=stamp(),error='',solved=solved))


def supervised_cycle(lab, stop):
    # A stalled HTTP read must not disable settlement until the next deployment.
    job = multiprocessing.get_context('spawn').Process(target=archive_cycle,args=(lab,),daemon=True)
    job.start()
    try:
        deadline = time.monotonic()+480
        while job.is_alive():
            if stop.is_set():
                return
            if time.monotonic() >= deadline:
                raise TimeoutError('archive')
            job.join(1)
        if job.exitcode != 0:
            raise RuntimeError('archive')
    finally:
        if job.is_alive():
            job.kill()
        job.join()
        job.close()


def service(lab,stop):
    while not stop.is_set():
        try:
            supervised_cycle(lab,stop)
        except Exception as exc:
            log.warning('Сверка: %s',diagnostic(exc))
            try:
                lab.meta('archive',dict(time=stamp(),error=diagnostic(exc)))
            except Exception:
                log.error('Не удалось записать статус сверки')
        if stop.is_set():
            return
        try:
            telegram(lab,stamp())
        except Exception as exc:
            log.warning('Сводка Telegram: %s',diagnostic(exc))
        stop.wait(300)


class Server(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=True


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        path=self.path.split('?')[0]
        if path=='/':
            content='text/html'
            body=PAGE.read_bytes()
        elif path in ('/api/state','/health'):
            content='application/json'
            report=self.server.lab.report(stamp())
            if path=='/health':
                m=report['meta']
                report=dict(ok=True,strategies=len(report['board']),last=m.get('last'),
                            archiveReady=report["archiveReady"],feed_ok=not m.get('error') and stamp()-m.get('last',0)<180)
            else:
                report['elite']=elite.summary(self.server.lab)
            report['native_archive']=report.get('meta',{}).get('native_archive') if path!='/health' else m.get('native_archive')
            body=json.dumps(report,ensure_ascii=False,allow_nan=False).encode()
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header('Content-Type',content+'; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'")
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    lab=Lab(os.getenv('ASTRA_DB') or 'data/astra.sqlite3')
    log.info('Сверка сохранённых матчей: изменений %d', lab.recover(stamp()))
    stop=threading.Event()
    with Server(('0.0.0.0',int(os.getenv('PORT','3000'))),Handler) as server:
        server.lab=lab
        server.timeout=1
        for signum in (signal.SIGTERM,signal.SIGINT):
            signal.signal(signum,lambda *_:stop.set())
        token = os.getenv('BOT_TOKEN', '').strip()
        chat = os.getenv('ASTRA_CHAT_ID', '').strip()
        if token and chat:
            alerts.initialize(lab)
            threading.Thread(target=alerts.worker, args=(lab,stop,token,chat), daemon=True).start()
            log.info('Telegram: LIVE-сигналы и часовая сводка включены')
        target = os.getenv('ASTRA_ELITE_CHAT_ID', '').strip()
        if token and target:
            if target.lower() == chat.lower():
                log.warning('ASTRA ELITE отключён: совпадают каналы')
            else:
                elite.initialize(lab)
                threading.Thread(target=alerts.worker, args=(lab,stop,token,target,True), daemon=True).start()
                log.info('ASTRA ELITE включён')
        for job in (scanner,service):
            threading.Thread(target=job,args=(lab,stop),daemon=True).start()
        log.info('ASTRA LAB · 54 стратегии · порт %d · виртуальный режим',server.server_port)
        while not stop.is_set():
            server.handle_request()


if __name__=='__main__':
    main()

