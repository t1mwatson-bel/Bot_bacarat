"""ASTRA LAB • BotHost entry point. Public HTTP read-only, no betting API."""
import json
import logging
import os
import signal
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from feed import DEFAULT_URL, read_games, get
from results import MSK, reconcile
from store import Lab

log=logging.getLogger('astra')
PAGE=Path(__file__).with_name('index.html')


def stamp():
    return int(time.time())


def diagnostic(exc):
    return f'HTTP {exc.code}' if isinstance(exc,HTTPError) else type(exc).__name__


def digest(report):
    board=report['board']
    count=sum(x['open'] for x in board)
    ranked=sorted((x for x in board if x['forwardN']>=10),
                  key=lambda r:r['forwardROI'],reverse=True)
    lines=['⚽ ASTRA LAB · '+datetime.fromtimestamp(report['now'],MSK).strftime('%d.%m %H:%M МСК'),
           f"В эфире {len(report['meta'].get('live',[]))} матчей · открыто {count}",
           f"Рассчитано с ценой {sum(x['priced'] for x in board)}"]
    if report['meta'].get('error'):
        lines.append('Лента недоступна')
    lines+=['Проверка на новых данных' if ranked else 'Идёт сбор выборки']
    for x in ranked[:5]:
        lines.append(f"#{x['id']:02} {x['title']} · {x['forwardN']} · ROI {x['forwardROI']:+.1f}%")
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
    payload=json.dumps(dict(chat_id=chat,text=digest(report))).encode()
    req=Request(f'https://api.telegram.org/bot{token}/sendMessage',data=payload,
                headers={'Content-Type':'application/json'})
    with urlopen(req,timeout=10) as res:
        if json.load(res).get('ok'):
            lab.meta('digest',hour)


def scanner(lab,stop):
    url=os.getenv('LIVE_URL') or DEFAULT_URL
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


def service(lab,stop):
    while not stop.is_set():
        try:
            now=stamp()
            lab.expire(now)
            solved=reconcile(lab,now)
            lab.meta('archive',dict(time=now,error='',solved=solved))
        except Exception as exc:
            log.warning('Сверка: %s',diagnostic(exc))
            lab.meta('archive',dict(time=stamp(),error=diagnostic(exc)))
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
                            feed_ok=not m.get('error') and stamp()-m.get('last',0)<180)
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
    stop=threading.Event()
    with Server(('0.0.0.0',int(os.getenv('PORT','3000'))),Handler) as server:
        server.lab=lab
        server.timeout=1
        for signum in (signal.SIGTERM,signal.SIGINT):
            signal.signal(signum,lambda *_:stop.set())
        for job in (scanner,service):
            threading.Thread(target=job,args=(lab,stop),daemon=True).start()
        log.info('ASTRA LAB · 50 стратегий · порт %d · виртуальный режим',server.server_port)
        while not stop.is_set():
            server.handle_request()


if __name__=='__main__':
    main()
