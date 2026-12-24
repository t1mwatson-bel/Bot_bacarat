"""One Telegram sender per running bot. Keep its cursor across restarts."""
import json
import logging
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from engine import RULES

log = logging.getLogger('astra')
KEY = 'telegram_cursor'


def send_text(token, chat, text):
    payload = json.dumps(dict(chat_id=chat, text=text)).encode()
    req = Request(f'https://api.telegram.org/bot{token}/sendMessage', data=payload,
                  headers={'Content-Type': 'application/json'})
    with urlopen(req, timeout=10) as res:
        if not json.load(res).get('ok'):
            raise RuntimeError('Telegram send failed')


def initialize(lab):
    # First deployment: do not replay old live tips as new ones.
    with lab.db() as db:
        db.execute("""INSERT OR IGNORE INTO meta(k,v)
                   SELECT ?, CAST(coalesce(max(id),0) AS TEXT) FROM signals""", (KEY,))


def card(rows):
    first = rows[0]
    teams = ' — '.join(json.loads(first['teams']))
    lines = ['⚽ ASTRA LAB · LIVE', first['league'][:150], '',
             teams[:240], f"⏱ {first['sec']//60}′ · Счёт {first['score']}"]
    for row in rows:
        rule = RULES[row['sid']-1]
        price = f"Коэф. {row['price']:g}" if row['price'] else 'Без коэффициента'
        label = row['label']
        if row['market'] == 'half':
            label = 'Ещё гол до перерыва'
        lines.extend(['', f"#{rule['id']:02} · {rule['title']}", f"🎯 {label} · {price}"])
    lines.extend(['', '🧪 Виртуальный учёт'])
    return '\n'.join(lines)


def deliver(lab, token, chat, now):
    with lab.db() as db:
        cursor = int(db.execute('SELECT v FROM meta WHERE k=?', (KEY,)).fetchone()[0])
        rows = db.execute("""SELECT * FROM signals WHERE id>? AND state='open'
                             AND opened>=? ORDER BY id LIMIT 15""", (cursor, now-120)).fetchall()
        if not rows:
            return False
        frame = db.execute("SELECT data FROM frames WHERE game=? ORDER BY ts DESC LIMIT 1",
                           (rows[0]['game'],)).fetchone()
    group = []
    for row in rows:
        if (row['game'], row['opened']) != (rows[0]['game'], rows[0]['opened']):
            break
        group.append(row)
    current = json.loads(frame[0]) if frame else {}
    if (current.get('running') and current.get('period') == rows[0]['period']
            and '%d:%d' % tuple(current['score']) == rows[0]['score']):
        send_text(token, chat, card(group))
        log.info('Telegram: отправлено сигналов %d', len(group))
    else:
        log.info('Telegram: ситуация в матче изменилась, пропущено %d', len(group))
    lab.meta(KEY, group[-1]['id'])
    return True


def worker(lab, stop, token, chat):
    while not stop.is_set():
        try:
            sent = deliver(lab, token, chat, int(time.time()))
            stop.wait(3.2 if sent else 2)
        except HTTPError as exc:
            delay = 15
            if exc.code == 429:
                try:
                    delay = max(delay, int(json.load(exc)['parameters']['retry_after']))
                except (KeyError, ValueError, TypeError, OSError):
                    delay = 60
            log.warning('Сигналы Telegram: HTTP %s', exc.code)
            stop.wait(delay)
        except Exception as exc:
            log.warning('Сигналы Telegram: %s', type(exc).__name__)
            stop.wait(15)
