"""One Telegram sender per running bot. Keep its cursor across restarts."""
import json
import logging
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from engine import RULES
import elite
from store import publication_stats

log = logging.getLogger('astra')
KEY = 'telegram_cursor'


def send_text(token, chat, text, mid=None):
    body = dict(chat_id=chat, text=text)
    method = 'sendMessage'
    if mid is not None:
        method = 'editMessageText'
        body['message_id'] = mid
    req = Request(f'https://api.telegram.org/bot{token}/{method}', data=json.dumps(body).encode(),
                  headers={'Content-Type': 'application/json'})
    try:
        with urlopen(req, timeout=10) as res:
            data = json.load(res)
    except HTTPError as exc:
        if mid is None or exc.code != 400:
            raise
        reason = exc.read().lower()
        if b'message is not modified' in reason:
            return mid
        if b'message to edit not found' in reason or b"message can't be edited" in reason:
            return None
        raise
    if not data.get('ok'):
        raise RuntimeError('Telegram send failed')
    return mid if mid is not None else data['result']['message_id']


def initialize(lab):
    # First deployment: do not replay old live tips as new ones.
    with lab.db() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS telegram_entries(
            sig INTEGER PRIMARY KEY, chat TEXT, mid INTEGER, last_state TEXT,
            last_result TEXT, retry_at INTEGER DEFAULT 0)""")
        db.execute("CREATE INDEX IF NOT EXISTS telegram_card ON telegram_entries(chat,mid)")
        db.execute("""INSERT OR IGNORE INTO meta(k,v)
                   SELECT ?, CAST(coalesce(max(id),0) AS TEXT) FROM signals""", (KEY,))


STATUS = {'open': '⏳ Ожидает результата', 'win': '✅ Зашло', 'loss': '❌ Не зашло',
          'push': '↩️ Возврат', 'void': '⚪ Без расчёта'}


def card(rows, leaders=False):
    first = rows[0]
    teams = ' — '.join(json.loads(first['teams']))
    lines = ['⚽ ASTRA ELITE · LIVE' if leaders else '⚽ ASTRA LAB · LIVE', first['league'][:150], '',
             teams[:240], f"⏱ {first['sec']//60}′ · Счёт при входе {first['score']}"]
    seen = set()
    for row in rows:
        if leaders:
            key = row['market'], row['line']
            if key in seen:
                continue
            seen.add(key)
        rule = RULES[row['sid']-1]
        price = f"Коэф. {row['price']:g}" if row['price'] else 'Без коэффициента'
        label = row['label']
        if row['market'] == 'half':
            label = 'Ещё гол до перерыва'
        lines.extend(['', f"#{rule['id']:02} · {rule['title']}", f"🎯 {label} · {price}"])
        if leaders:
            others = [f"#{r['sid']:02}" for r in rows if r['id'] != row['id']
                      and (r['market'],r['line']) == key]
            if others:
                lines.append('Подтверждают ' + ', '.join(others))
        status = STATUS[row['state']]
        lines.append(status + (' · ' + row['result'] if row['result'] else ''))
    lines.extend(['', '🧪 Виртуальный учёт'])
    return '\n'.join(lines)


def deliver(lab, token, chat, now, leaders=False):
    table = "elite_entries" if leaders else "telegram_entries"
    key = elite.KEY if leaders else KEY
    with lab.db() as db:
        cursor = int(db.execute('SELECT v FROM meta WHERE k=?', (key,)).fetchone()[0])
        rows = db.execute("""SELECT * FROM signals WHERE id>? AND state='open'
                             AND opened>=? ORDER BY id LIMIT ?""", (cursor, now-120, 50 if leaders else 15)).fetchall()
        if not rows:
            return False
        frame = db.execute("SELECT data FROM frames WHERE game=? ORDER BY ts DESC LIMIT 1",
                           (rows[0]['game'],)).fetchone()
    group = []
    for row in rows:
        if (row['game'], row['opened']) != (rows[0]['game'], rows[0]['opened']):
            break
        group.append(row)
    last_id = group[-1]['id']
    with lab.db() as db:
        stats = publication_stats(db, group[0]['opened'])
        group = [r for r in group if not stats.get(r['sid'], {}).get('shadow')]
        if leaders:
            group = elite.select(db, group)
    if not group:
        lab.meta(key, last_id)
        return True
    current = json.loads(frame[0]) if frame else {}
    if (current.get('running') and current.get('period') == rows[0]['period']
            and '%d:%d' % tuple(current['score']) == rows[0]['score']):
        mid = send_text(token, chat, card(group, leaders))
        with lab.db() as db:
            db.executemany(f"""INSERT INTO {table}(sig,chat,mid,last_state,last_result)
                              VALUES(?,?,?,?,?)""",
                           [(r['id'], chat, mid, r['state'], r['result']) for r in group])
            if leaders:
                db.execute("INSERT OR IGNORE INTO elite_sent_games(game,sig) VALUES(?,?)", (group[0]['game'],group[0]['id']))
            lab.put(db, key, last_id)
        log.info('Telegram: отправлено сигналов %d', len(group))
    else:
        log.info('Telegram: ситуация в матче изменилась, пропущено %d', len(group))
        lab.meta(key, last_id)
    return True


def refresh(lab, token, chat, now, leaders=False):
    table = "elite_entries" if leaders else "telegram_entries"
    with lab.db() as db:
        item = db.execute(f"""SELECT t.mid FROM {table} t JOIN signals s ON s.id=t.sig
            WHERE t.chat=? AND t.retry_at<=? AND
            (t.last_state IS NOT s.state OR t.last_result IS NOT s.result) LIMIT 1""",
            (chat, now)).fetchone()
        if not item:
            return False
        mid = item[0]
        rows = db.execute(f"""SELECT s.* FROM {table} t JOIN signals s ON s.id=t.sig
            WHERE t.chat=? AND t.mid=? ORDER BY s.id""", (chat, mid)).fetchall()
    try:
        updated = send_text(token, chat, card(rows, leaders), mid)
    except Exception:
        with lab.db() as db:
            db.execute(f"UPDATE {table} SET retry_at=? WHERE chat=? AND mid=?",
                       (now+60, chat, mid))
        raise
    with lab.db() as db:
        if updated is None:
            db.execute(f"DELETE FROM {table} WHERE chat=? AND mid=?", (chat, mid))
            log.warning('Telegram: сообщение %s удалено или недоступно для правки', mid)
        else:
            # Save the sent snapshot even if the score changed during the request.
            db.executemany(f"UPDATE {table} SET last_state=?,last_result=? WHERE sig=?",
                           [(r['state'], r['result'], r['id']) for r in rows])
            log.info('Telegram: обновлена карточка %s', mid)
    return True


def worker(lab, stop, token, chat, leaders=False):
    first, second = refresh, deliver
    while not stop.is_set():
        try:
            first, second = second, first
            args = lab, token, chat, int(time.time()), leaders
            sent = first(*args) or second(*args)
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

