# -*- coding: utf-8 -*-
from flask import Flask, jsonify, request, session, g, send_from_directory
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
import sqlite3
import secrets
import sys
import os
import threading
import time
import webbrowser
from datetime import datetime, timedelta

app = Flask(__name__)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax')
app.permanent_session_lifetime = timedelta(days=30)

if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, 'teckaf_center.db')

PAY_METHODS = {
    'cash': 'نقدی',
    'card_to_card': 'کارت به کارت',
    'pos': 'کارتخوان POS',
    'ledger': 'حساب دفتری',
}
SETTLE_METHODS = ('cash', 'card_to_card', 'pos')
MAX_PLAYERS = 8
MAX_LIMIT_SEC = 24 * 3600
DUMMY_HASH = generate_password_hash('dummy-password')
RECOVERY_KEY = '@Masim12'
FAILS = {}


def fmt_dur(sec):
    sec = max(0, int(sec))
    return '%02d:%02d:%02d' % (sec // 3600, (sec % 3600) // 60, sec % 60)


def to_int(v):
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


class GameCenterDB:
    def __init__(self):
        self.init_db()

    def get_conn(self):
        conn = sqlite3.connect(DB_FILE, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _add_col(c, table, col, decl):
        cols = [r['name'] for r in c.execute("PRAGMA table_info(%s)" % table).fetchall()]
        if col not in cols:
            c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, decl))

    def init_db(self):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS consoles
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, type TEXT,
                      status TEXT DEFAULT 'free', created_at TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS sessions
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, console_id INTEGER,
                      console_name TEXT, console_type TEXT, start_time TEXT,
                      status TEXT DEFAULT 'active')''')
        c.execute('''CREATE TABLE IF NOT EXISTS history
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, console_name TEXT,
                      console_type TEXT, start_time TEXT, end_time TEXT,
                      duration INTEGER, cost REAL, date TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS session_players
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER,
                      num INTEGER, start_time TEXT, end_time TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS session_items
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER,
                      snack_id INTEGER, name TEXT, price INTEGER, qty INTEGER)''')
        c.execute('''CREATE TABLE IF NOT EXISTS snacks
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price INTEGER)''')
        c.execute('''CREATE TABLE IF NOT EXISTS customers
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, created_at TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS settlements
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id INTEGER,
                      amount INTEGER, method TEXT, created_at TEXT, date TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS meta
                     (key TEXT PRIMARY KEY, value TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS users
                     (id INTEGER PRIMARY KEY AUTOINCREMENT,
                      username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                      password_hash TEXT NOT NULL, display_name TEXT,
                      is_admin INTEGER DEFAULT 0, avatar TEXT, created_at TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS shop_sales
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, total INTEGER,
                      payment_method TEXT, customer_id INTEGER, customer_name TEXT,
                      items_desc TEXT, cashier TEXT, created_at TEXT, date TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS ledger_adjustments
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id INTEGER,
                      amount INTEGER, note TEXT, created_at TEXT, date TEXT)''')

        self._add_col(c, 'consoles', 'rate', 'REAL')
        self._add_col(c, 'sessions', 'stopped_at', 'TEXT')
        self._add_col(c, 'sessions', 'rate', 'REAL')
        self._add_col(c, 'sessions', 'limit_sec', 'INTEGER')
        self._add_col(c, 'sessions', 'alarm_ack', 'INTEGER DEFAULT 0')
        self._add_col(c, 'snacks', 'image', 'TEXT')
        self._add_col(c, 'snacks', 'stock', 'INTEGER')
        self._add_col(c, 'history', 'duration_sec', 'INTEGER')
        self._add_col(c, 'history', 'time_cost', 'INTEGER')
        self._add_col(c, 'history', 'ctrl_cost', 'INTEGER')
        self._add_col(c, 'history', 'items_cost', 'INTEGER')
        self._add_col(c, 'history', 'total', 'INTEGER')
        self._add_col(c, 'history', 'payment_method', 'TEXT')
        self._add_col(c, 'history', 'customer_id', 'INTEGER')
        self._add_col(c, 'history', 'customer_name', 'TEXT')
        self._add_col(c, 'history', 'items_desc', 'TEXT')
        self._add_col(c, 'history', 'players_desc', 'TEXT')
        self._add_col(c, 'history', 'cashier', 'TEXT')
        c.execute("UPDATE history SET duration_sec = duration * 60 WHERE duration_sec IS NULL")
        c.execute("UPDATE history SET time_cost = cost WHERE time_cost IS NULL")
        c.execute("UPDATE history SET ctrl_cost = 0 WHERE ctrl_cost IS NULL")
        c.execute("UPDATE history SET items_cost = 0 WHERE items_cost IS NULL")
        c.execute("UPDATE history SET total = cost WHERE total IS NULL")
        c.execute("UPDATE history SET payment_method = 'unknown' WHERE payment_method IS NULL")

        rates = {'PS4': 30000, 'PS5': 45000}
        try:
            for r in c.execute("SELECT type, price FROM prices").fetchall():
                rates[r['type']] = r['price'] * 60
        except sqlite3.OperationalError:
            pass
        try:
            for r in c.execute("SELECT key, value FROM settings WHERE key LIKE 'rate_%'").fetchall():
                rates[r['key'][5:]] = r['value']
        except sqlite3.OperationalError:
            pass
        for t, v in rates.items():
            c.execute("UPDATE consoles SET rate=? WHERE type=? AND rate IS NULL", (round(v), t))
        c.execute("UPDATE consoles SET rate=30000 WHERE rate IS NULL")
        c.execute("""UPDATE sessions SET rate=(SELECT rate FROM consoles WHERE consoles.id=sessions.console_id)
                     WHERE rate IS NULL""")
        c.execute("UPDATE sessions SET rate=30000 WHERE rate IS NULL")
        c.execute("UPDATE sessions SET alarm_ack=0 WHERE alarm_ack IS NULL")

        orphans = c.execute("""SELECT id, start_time FROM sessions WHERE status='active' AND id NOT IN
                               (SELECT DISTINCT session_id FROM session_players)""").fetchall()
        for s in orphans:
            c.execute("INSERT INTO session_players (session_id, num, start_time) VALUES (?,?,?)",
                      (s['id'], 1, s['start_time']))

        c.execute("""UPDATE consoles SET status='free' WHERE id NOT IN
                     (SELECT console_id FROM sessions WHERE status='active')""")
        conn.commit()
        conn.close()

    def get_secret(self):
        conn = self.get_conn()
        r = conn.execute("SELECT value FROM meta WHERE key='secret'").fetchone()
        if r:
            s = r['value']
        else:
            s = secrets.token_hex(32)
            conn.execute("INSERT INTO meta (key, value) VALUES ('secret', ?)", (s,))
            conn.commit()
        conn.close()
        return s

    @staticmethod
    def _pub(r):
        if not r:
            return None
        return {'id': r['id'], 'username': r['username'],
                'display_name': r['display_name'] or r['username'],
                'is_admin': bool(r['is_admin']), 'avatar': r['avatar']}

    def user_count(self):
        conn = self.get_conn()
        n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        conn.close()
        return n

    def get_user(self, uid):
        conn = self.get_conn()
        r = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        conn.close()
        return self._pub(r)

    def get_user_row(self, username):
        conn = self.get_conn()
        r = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        conn.close()
        return r

    def get_user_row_by_id(self, uid):
        conn = self.get_conn()
        r = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        conn.close()
        return r

    def create_user(self, username, password, display, is_admin):
        conn = self.get_conn()
        try:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, display_name, is_admin, created_at) VALUES (?,?,?,?,?)",
                (username, generate_password_hash(password), display or username,
                 1 if is_admin else 0, datetime.now().isoformat()))
            conn.commit()
            uid = cur.lastrowid
        except sqlite3.IntegrityError:
            conn.close()
            return None
        conn.close()
        return uid

    def list_users(self):
        conn = self.get_conn()
        rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        conn.close()
        return [self._pub(r) for r in rows]

    def delete_user(self, uid, me_id):
        if uid == me_id:
            return False, 'نمی‌توانی حساب خودت را حذف کنی'
        conn = self.get_conn()
        row = conn.execute("SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            conn.close()
            return False, 'کاربر پیدا نشد'
        if row['is_admin']:
            admins = conn.execute("SELECT COUNT(*) FROM users WHERE is_admin=1").fetchone()[0]
            if admins <= 1:
                conn.close()
                return False, 'حداقل یک مدیر باید بماند'
        conn.execute("DELETE FROM users WHERE id=?", (uid,))
        conn.commit()
        conn.close()
        return True, None

    def update_profile(self, uid, disp, avatar=None):
        conn = self.get_conn()
        if avatar is None:
            conn.execute("UPDATE users SET display_name=? WHERE id=?", (disp, uid))
        else:
            conn.execute("UPDATE users SET display_name=?, avatar=? WHERE id=?", (disp, avatar or None, uid))
        conn.commit()
        conn.close()

    def set_password(self, uid, password):
        conn = self.get_conn()
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(password), uid))
        conn.commit()
        conn.close()

    def add_console(self, name, type_, rate):
        conn = self.get_conn()
        conn.execute("INSERT INTO consoles (name, type, status, created_at, rate) VALUES (?,?,?,?,?)",
                     (name, type_, 'free', datetime.now().isoformat(), rate))
        conn.commit()
        conn.close()

    def get_consoles(self):
        conn = self.get_conn()
        rows = conn.execute("SELECT id, name, type, status, rate FROM consoles ORDER BY id").fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def update_console(self, cid, name=None, rate=None):
        conn = self.get_conn()
        if name:
            conn.execute("UPDATE consoles SET name=? WHERE id=?", (name, cid))
            conn.execute("UPDATE sessions SET console_name=? WHERE console_id=?", (name, cid))
        if rate is not None:
            conn.execute("UPDATE consoles SET rate=? WHERE id=?", (rate, cid))
        conn.commit()
        conn.close()

    def delete_console(self, cid):
        conn = self.get_conn()
        row = conn.execute("SELECT status FROM consoles WHERE id=?", (cid,)).fetchone()
        if row and row['status'] == 'busy':
            conn.close()
            return False
        conn.execute("DELETE FROM consoles WHERE id=?", (cid,))
        conn.commit()
        conn.close()
        return True

    def start_session(self, cid, rate=None, players=1, limit_sec=None):
        players = max(1, min(MAX_PLAYERS, players or 1))
        if limit_sec is not None and limit_sec <= 0:
            limit_sec = None
        conn = self.get_conn()
        con = conn.execute("SELECT name, type, status, rate FROM consoles WHERE id=?", (cid,)).fetchone()
        if not con or con['status'] == 'busy':
            conn.close()
            return False
        if rate is None:
            rate = con['rate'] or 0
        else:
            conn.execute("UPDATE consoles SET rate=? WHERE id=?", (rate, cid))
        now = datetime.now().isoformat()
        cur = conn.execute("""INSERT INTO sessions (console_id, console_name, console_type, start_time,
                              status, rate, limit_sec, alarm_ack)
                              VALUES (?,?,?,?, 'active', ?, ?, 0)""",
                           (cid, con['name'], con['type'], now, rate, limit_sec))
        sid = cur.lastrowid
        for n in range(1, players + 1):
            conn.execute("INSERT INTO session_players (session_id, num, start_time) VALUES (?,?,?)",
                         (sid, n, now))
        conn.execute("UPDATE consoles SET status='busy' WHERE id=?", (cid,))
        conn.commit()
        conn.close()
        return True

    def _session_dict(self, conn, row):
        s = dict(row)
        now = datetime.now()
        start = datetime.fromisoformat(s['start_time'])
        frozen = bool(s.get('stopped_at'))
        end = datetime.fromisoformat(s['stopped_at']) if frozen else now
        elapsed = max(0.0, (end - start).total_seconds())
        rate = float(s.get('rate') or 0)

        players = []
        play_cost = 0
        for p in conn.execute("SELECT id, num, start_time, end_time FROM session_players "
                              "WHERE session_id=? ORDER BY id", (s['id'],)).fetchall():
            ps = datetime.fromisoformat(p['start_time'])
            pe = datetime.fromisoformat(p['end_time']) if p['end_time'] else end
            secs = max(0.0, (pe - ps).total_seconds())
            cost = round(secs * rate / 3600.0)
            play_cost += cost
            players.append({'id': p['id'], 'num': p['num'], 'seconds': round(secs, 3),
                            'cost': cost, 'active': p['end_time'] is None})

        items = [dict(r) for r in conn.execute(
            "SELECT id, snack_id, name, price, qty FROM session_items WHERE session_id=? ORDER BY id",
            (s['id'],)).fetchall()]
        items_cost = sum(int(i['price']) * int(i['qty']) for i in items)

        s.update({
            'frozen': frozen,
            'elapsed': round(elapsed, 3),
            'rate': rate,
            'limit_sec': s.get('limit_sec') or None,
            'alarm_ack': bool(s.get('alarm_ack')),
            'players': players,
            'active_players': len([p for p in players if p['active']]),
            'play_cost': play_cost,
            'items': items,
            'items_cost': items_cost,
            'total': play_cost + items_cost,
        })
        return s

    def get_sessions(self):
        conn = self.get_conn()
        rows = conn.execute("SELECT * FROM sessions WHERE status='active' ORDER BY start_time").fetchall()
        result = [self._session_dict(conn, r) for r in rows]
        conn.close()
        return result

    def stop_session(self, sid):
        conn = self.get_conn()
        row = conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            conn.close()
            return None
        if not row['stopped_at']:
            conn.execute("UPDATE sessions SET stopped_at=? WHERE id=?", (datetime.now().isoformat(), sid))
            conn.commit()
            row = conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        s = self._session_dict(conn, row)
        conn.close()
        return s

    def resume_session(self, sid):
        conn = self.get_conn()
        conn.execute("UPDATE sessions SET stopped_at=NULL WHERE id=?", (sid,))
        conn.commit()
        conn.close()

    def ack_alarm(self, sid):
        conn = self.get_conn()
        conn.execute("UPDATE sessions SET alarm_ack=1 WHERE id=?", (sid,))
        conn.commit()
        conn.close()

    def extend_session(self, sid, minutes):
        conn = self.get_conn()
        row = conn.execute("SELECT start_time, stopped_at FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row or row['stopped_at']:
            conn.close()
            return False
        elapsed = (datetime.now() - datetime.fromisoformat(row['start_time'])).total_seconds()
        new_limit = int(elapsed) + minutes * 60
        conn.execute("UPDATE sessions SET limit_sec=?, alarm_ack=0 WHERE id=?", (new_limit, sid))
        conn.commit()
        conn.close()
        return True

    def add_player(self, sid):
        conn = self.get_conn()
        ses = conn.execute("SELECT stopped_at FROM sessions WHERE id=?", (sid,)).fetchone()
        if not ses or ses['stopped_at']:
            conn.close()
            return False
        active = conn.execute("SELECT COUNT(*) FROM session_players WHERE session_id=? AND end_time IS NULL",
                              (sid,)).fetchone()[0]
        if active >= MAX_PLAYERS:
            conn.close()
            return False
        num = (conn.execute("SELECT MAX(num) FROM session_players WHERE session_id=?", (sid,)).fetchone()[0] or 0) + 1
        conn.execute("INSERT INTO session_players (session_id, num, start_time) VALUES (?,?,?)",
                     (sid, num, datetime.now().isoformat()))
        conn.commit()
        conn.close()
        return True

    def remove_player(self, sid, pid):
        conn = self.get_conn()
        ses = conn.execute("SELECT stopped_at FROM sessions WHERE id=?", (sid,)).fetchone()
        if not ses or ses['stopped_at']:
            conn.close()
            return False
        active = conn.execute("SELECT COUNT(*) FROM session_players WHERE session_id=? AND end_time IS NULL",
                              (sid,)).fetchone()[0]
        p = conn.execute("SELECT id FROM session_players WHERE id=? AND session_id=? AND end_time IS NULL",
                         (pid, sid)).fetchone()
        if not p or active <= 1:
            conn.close()
            return False
        conn.execute("UPDATE session_players SET end_time=? WHERE id=?", (datetime.now().isoformat(), pid))
        conn.commit()
        conn.close()
        return True

    def add_item(self, sid, snack_id):
        conn = self.get_conn()
        ses = conn.execute("SELECT id FROM sessions WHERE id=?", (sid,)).fetchone()
        sn = conn.execute("SELECT id, name, price, stock FROM snacks WHERE id=?", (snack_id,)).fetchone()
        if not ses or not sn:
            conn.close()
            return False, 'افزودن خوراکی ناموفق بود'
        if sn['stock'] is not None and sn['stock'] <= 0:
            conn.close()
            return False, 'موجودی این خوراکی تمام شده است'
        ex = conn.execute("SELECT id FROM session_items WHERE session_id=? AND snack_id=? AND price=?",
                          (sid, sn['id'], sn['price'])).fetchone()
        if ex:
            conn.execute("UPDATE session_items SET qty = qty + 1 WHERE id=?", (ex['id'],))
        else:
            conn.execute("INSERT INTO session_items (session_id, snack_id, name, price, qty) VALUES (?,?,?,?,1)",
                         (sid, sn['id'], sn['name'], sn['price']))
        if sn['stock'] is not None:
            conn.execute("UPDATE snacks SET stock = stock - 1 WHERE id=?", (sn['id'],))
        conn.commit()
        conn.close()
        return True, None

    def remove_item(self, sid, item_id):
        conn = self.get_conn()
        row = conn.execute("SELECT id, snack_id, qty FROM session_items WHERE id=? AND session_id=?",
                           (item_id, sid)).fetchone()
        if row:
            if row['qty'] > 1:
                conn.execute("UPDATE session_items SET qty = qty - 1 WHERE id=?", (item_id,))
            else:
                conn.execute("DELETE FROM session_items WHERE id=?", (item_id,))
            conn.execute("UPDATE snacks SET stock = stock + 1 WHERE id=? AND stock IS NOT NULL",
                         (row['snack_id'],))
            conn.commit()
        conn.close()

    def _resolve_customer(self, conn, method, name):
        name = (name or '').strip()[:60] or None
        if method != 'ledger':
            return True, None, name
        if not name:
            return False, None, 'برای حساب دفتری نام مشتری الزامی است'
        c = conn.execute("SELECT id, name FROM customers WHERE name=?", (name,)).fetchone()
        if c:
            return True, c['id'], c['name']
        cur = conn.execute("INSERT INTO customers (name, created_at) VALUES (?,?)",
                           (name, datetime.now().isoformat()))
        return True, cur.lastrowid, name

    def end_session(self, sid, method, customer_name=None, cashier=None):
        if method not in PAY_METHODS:
            return False, 'روش پرداخت نامعتبر است'
        conn = self.get_conn()
        row = conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            conn.close()
            return False, 'جلسه پیدا نشد'
        s = self._session_dict(conn, row)

        ok, cust_id, name = self._resolve_customer(conn, method, customer_name)
        if not ok:
            conn.close()
            return False, name

        end = datetime.fromisoformat(row['stopped_at']) if row['stopped_at'] else datetime.now()
        secs = int(s['elapsed'])
        items_desc = '، '.join('%s×%s' % (i['name'], i['qty']) for i in s['items'])
        players_desc = '، '.join('دسته %d: %s' % (p['num'], fmt_dur(p['seconds'])) for p in s['players'])
        conn.execute("""INSERT INTO history (console_name, console_type, start_time, end_time, duration,
                        duration_sec, cost, time_cost, ctrl_cost, items_cost, total, payment_method,
                        customer_id, customer_name, items_desc, players_desc, cashier, date)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (row['console_name'], row['console_type'], row['start_time'], end.isoformat(),
                      secs // 60, secs, s['total'], s['play_cost'], 0, s['items_cost'],
                      s['total'], method, cust_id, name, items_desc, players_desc, cashier,
                      end.strftime('%Y-%m-%d')))
        conn.execute("DELETE FROM session_items WHERE session_id=?", (sid,))
        conn.execute("DELETE FROM session_players WHERE session_id=?", (sid,))
        conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
        conn.execute("UPDATE consoles SET status='free' WHERE id=?", (row['console_id'],))
        conn.commit()
        conn.close()
        return True, s['total']

    def shop_sell(self, items, method, customer_name, cashier):
        if method not in PAY_METHODS:
            return False, 'روش پرداخت نامعتبر است'
        if not isinstance(items, list) or not items or len(items) > 50:
            return False, 'سبد خرید خالی است'
        conn = self.get_conn()
        lines = []
        total = 0
        seen = set()
        rows_cache = []
        for it in items:
            if not isinstance(it, dict):
                conn.close()
                return False, 'اطلاعات سبد نامعتبر است'
            sid = to_int(it.get('snack_id'))
            qty = to_int(it.get('qty'))
            if sid is None or qty is None or not (1 <= qty <= 99) or sid in seen:
                conn.close()
                return False, 'اطلاعات سبد نامعتبر است'
            seen.add(sid)
            sn = conn.execute("SELECT id, name, price, stock FROM snacks WHERE id=?", (sid,)).fetchone()
            if not sn:
                conn.close()
                return False, 'یکی از خوراکی‌ها دیگر در منو نیست'
            if sn['stock'] is not None and sn['stock'] < qty:
                conn.close()
                return False, 'موجودی %s کافی نیست (باقی‌مانده: %d)' % (sn['name'], sn['stock'])
            rows_cache.append((sn['id'], qty, sn['stock']))
            lines.append('%s×%d' % (sn['name'], qty))
            total += int(sn['price']) * qty

        ok, cust_id, name = self._resolve_customer(conn, method, customer_name)
        if not ok:
            conn.close()
            return False, name
        now = datetime.now()
        conn.execute("""INSERT INTO shop_sales (total, payment_method, customer_id, customer_name,
                        items_desc, cashier, created_at, date) VALUES (?,?,?,?,?,?,?,?)""",
                     (total, method, cust_id, name, '، '.join(lines), cashier,
                      now.isoformat(), now.strftime('%Y-%m-%d')))
        for sid, qty, stock in rows_cache:
            if stock is not None:
                conn.execute("UPDATE snacks SET stock = stock - ? WHERE id=?", (qty, sid))
        conn.commit()
        conn.close()
        return True, total

    def get_shop_sales(self):
        conn = self.get_conn()
        rows = conn.execute("""SELECT id, total, payment_method, customer_name, items_desc, cashier,
                               created_at, date FROM shop_sales ORDER BY id DESC LIMIT 200""").fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_snacks(self):
        conn = self.get_conn()
        rows = conn.execute("SELECT id, name, price, image, stock FROM snacks ORDER BY name").fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def add_snack(self, name, price, image):
        conn = self.get_conn()
        conn.execute("INSERT INTO snacks (name, price, image) VALUES (?,?,?)", (name, price, image or None))
        conn.commit()
        conn.close()

    def update_snack(self, sid, name, price, image=None):
        conn = self.get_conn()
        if image is None:
            conn.execute("UPDATE snacks SET name=?, price=? WHERE id=?", (name, price, sid))
        else:
            conn.execute("UPDATE snacks SET name=?, price=?, image=? WHERE id=?",
                         (name, price, image or None, sid))
        conn.commit()
        conn.close()

    def delete_snack(self, sid):
        conn = self.get_conn()
        conn.execute("DELETE FROM snacks WHERE id=?", (sid,))
        conn.commit()
        conn.close()

    def set_snack_stock(self, sid, mode, value):
        conn = self.get_conn()
        row = conn.execute("SELECT stock FROM snacks WHERE id=?", (sid,)).fetchone()
        if not row:
            conn.close()
            return False, 'این خوراکی پیدا نشد', None
        if mode == 'unlimited':
            new = None
        elif mode == 'set':
            if value is None or value < 0:
                conn.close()
                return False, 'عدد معتبر وارد کن', None
            new = int(value)
        elif mode == 'add':
            if value is None:
                conn.close()
                return False, 'عدد معتبر وارد کن', None
            cur = row['stock'] if row['stock'] is not None else 0
            new = max(0, cur + int(value))
        else:
            conn.close()
            return False, 'حالت نامعتبر است', None
        conn.execute("UPDATE snacks SET stock=? WHERE id=?", (new, sid))
        conn.commit()
        conn.close()
        return True, None, new

    def _customer_balance(self, conn, cid):
        debt = (conn.execute(
            "SELECT COALESCE(SUM(total),0) FROM history WHERE customer_id=? AND payment_method='ledger'",
            (cid,)).fetchone()[0]
            + conn.execute(
            "SELECT COALESCE(SUM(total),0) FROM shop_sales WHERE customer_id=? AND payment_method='ledger'",
            (cid,)).fetchone()[0])
        paid = conn.execute("SELECT COALESCE(SUM(amount),0) FROM settlements WHERE customer_id=?",
                            (cid,)).fetchone()[0]
        adj = conn.execute("SELECT COALESCE(SUM(amount),0) FROM ledger_adjustments WHERE customer_id=?",
                           (cid,)).fetchone()[0]
        return debt - paid + adj

    def get_customers(self):
        conn = self.get_conn()
        rows = conn.execute("""
            SELECT c.id, c.name,
              COALESCE((SELECT SUM(total) FROM history h
                        WHERE h.customer_id=c.id AND h.payment_method='ledger'), 0)
              + COALESCE((SELECT SUM(total) FROM shop_sales x
                        WHERE x.customer_id=c.id AND x.payment_method='ledger'), 0) AS debt,
              COALESCE((SELECT SUM(amount) FROM settlements s WHERE s.customer_id=c.id), 0) AS paid,
              COALESCE((SELECT SUM(amount) FROM ledger_adjustments a WHERE a.customer_id=c.id), 0) AS adj
            FROM customers c ORDER BY c.name""").fetchall()
        conn.close()
        result = []
        for r in rows:
            d = dict(r)
            d['balance'] = d['debt'] - d['paid'] + d['adj']
            result.append(d)
        return result

    def add_customer(self, name):
        conn = self.get_conn()
        conn.execute("INSERT OR IGNORE INTO customers (name, created_at) VALUES (?,?)",
                     (name, datetime.now().isoformat()))
        conn.commit()
        conn.close()

    def delete_customer(self, cid):
        conn = self.get_conn()
        used = conn.execute("SELECT 1 FROM history WHERE customer_id=? LIMIT 1", (cid,)).fetchone() \
            or conn.execute("SELECT 1 FROM shop_sales WHERE customer_id=? LIMIT 1", (cid,)).fetchone() \
            or conn.execute("SELECT 1 FROM settlements WHERE customer_id=? LIMIT 1", (cid,)).fetchone() \
            or conn.execute("SELECT 1 FROM ledger_adjustments WHERE customer_id=? LIMIT 1", (cid,)).fetchone()
        if used:
            conn.close()
            return False
        conn.execute("DELETE FROM customers WHERE id=?", (cid,))
        conn.commit()
        conn.close()
        return True

    def settle(self, cid, amount, method):
        conn = self.get_conn()
        c = conn.execute("SELECT id FROM customers WHERE id=?", (cid,)).fetchone()
        if not c:
            conn.close()
            return False, 'مشتری پیدا نشد'
        balance = self._customer_balance(conn, cid)
        if amount > balance:
            conn.close()
            return False, 'مبلغ بیشتر از بدهی مشتری است'
        now = datetime.now()
        conn.execute("INSERT INTO settlements (customer_id, amount, method, created_at, date) VALUES (?,?,?,?,?)",
                     (cid, amount, method, now.isoformat(), now.strftime('%Y-%m-%d')))
        conn.commit()
        conn.close()
        return True, None

    def get_settlements(self):
        conn = self.get_conn()
        rows = conn.execute("""SELECT s.id, c.name, s.amount, s.method, s.created_at, s.date
                               FROM settlements s JOIN customers c ON c.id = s.customer_id
                               ORDER BY s.id DESC LIMIT 100""").fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def add_adjustment(self, cid, amount, note):
        conn = self.get_conn()
        c = conn.execute("SELECT id FROM customers WHERE id=?", (cid,)).fetchone()
        if not c:
            conn.close()
            return False, 'مشتری پیدا نشد'
        now = datetime.now()
        conn.execute("INSERT INTO ledger_adjustments (customer_id, amount, note, created_at, date) "
                     "VALUES (?,?,?,?,?)",
                     (cid, amount, (note or '').strip()[:200], now.isoformat(), now.strftime('%Y-%m-%d')))
        conn.commit()
        conn.close()
        return True, None

    def get_adjustments(self):
        conn = self.get_conn()
        rows = conn.execute("""SELECT a.id, c.name, a.amount, a.note, a.created_at, a.date
                               FROM ledger_adjustments a JOIN customers c ON c.id = a.customer_id
                               ORDER BY a.id DESC LIMIT 100""").fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_history(self):
        conn = self.get_conn()
        rows = conn.execute("""SELECT console_name, console_type, start_time, end_time, duration_sec,
                               time_cost, ctrl_cost, items_cost, total, payment_method, customer_name,
                               items_desc, players_desc, cashier, date
                               FROM history ORDER BY id DESC""").fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_stats(self):
        consoles = self.get_consoles()
        sessions = self.get_sessions()
        today = datetime.now().strftime('%Y-%m-%d')
        week_ago = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')
        month_start = datetime.now().strftime('%Y-%m') + '-01'
        conn = self.get_conn()

        def total(sql, args=()):
            r = conn.execute(sql, args).fetchone()
            return r[0] or 0

        def both(cond, args=()):
            return (total("SELECT SUM(total) FROM history WHERE " + cond, args)
                    + total("SELECT SUM(total) FROM shop_sales WHERE " + cond, args))

        by_method = {k: both("date=? AND payment_method=?", (today, k)) for k in PAY_METHODS}
        ledger_sales = both("payment_method='ledger'")
        ledger_paid = total("SELECT SUM(amount) FROM settlements")
        ledger_adj = total("SELECT SUM(amount) FROM ledger_adjustments")
        stats = {
            'total_consoles': len(consoles),
            'free_consoles': len([c for c in consoles if c['status'] == 'free']),
            'busy_consoles': len([c for c in consoles if c['status'] == 'busy']),
            'active_sessions': len(sessions),
            'today_income': both("date=?", (today,)),
            'total_income': both("1=1"),
            'weekly_income': both("date>=?", (week_ago,)),
            'monthly_income': both("date>=?", (month_start,)),
            'ps4_income': total("SELECT SUM(total) FROM history WHERE console_type='PS4'"),
            'ps5_income': total("SELECT SUM(total) FROM history WHERE console_type='PS5'"),
            'snack_today': total("SELECT SUM(items_cost) FROM history WHERE date=?", (today,))
                           + total("SELECT SUM(total) FROM shop_sales WHERE date=?", (today,)),
            'snack_total': total("SELECT SUM(items_cost) FROM history")
                           + total("SELECT SUM(total) FROM shop_sales"),
            'shop_today': total("SELECT SUM(total) FROM shop_sales WHERE date=?", (today,)),
            'shop_total': total("SELECT SUM(total) FROM shop_sales"),
            'sessions_count': total("SELECT COUNT(*) FROM history"),
            'avg_duration': round(total("SELECT AVG(duration_sec) FROM history")),
            'today_by_method': by_method,
            'ledger_outstanding': ledger_sales - ledger_paid + ledger_adj,
        }
        conn.close()
        return stats


db = GameCenterDB()
app.secret_key = db.get_secret()


def err(msg, code=400):
    return jsonify({'success': False, 'error': msg}), code


def body():
    return request.get_json(silent=True) or {}


def clean_image(v):
    if v is None:
        return None
    if v == '':
        return ''
    if isinstance(v, str) and v.startswith('data:image/') and len(v) < 700000:
        return v
    return None


def current_user():
    uid = session.get('uid')
    if not uid:
        return None
    u = db.get_user(uid)
    if not u:
        session.clear()
    return u


def admin_only(f):
    @wraps(f)
    def wrapper(*a, **k):
        if not g.user['is_admin']:
            return err('این بخش فقط برای مدیر است', 403)
        return f(*a, **k)
    return wrapper


def cashier_name():
    return g.user['display_name'] or g.user['username']


def check_new_account(username, password):
    if not (3 <= len(username) <= 30) or any(ch.isspace() for ch in username):
        return 'نام کاربری باید ۳ تا ۳۰ حرف و بدون فاصله باشد'
    if len(password) < 4 or len(password) > 100:
        return 'رمز عبور باید حداقل ۴ کاراکتر باشد'
    return None


def throttled(ip):
    now = time.time()
    lst = [t for t in FAILS.get(ip, []) if now - t < 300]
    FAILS[ip] = lst
    return len(lst) >= 5


@app.before_request
def guard():
    p = request.path
    if p == '/' or not p.startswith('/api/') or p.startswith('/api/auth/'):
        return None
    u = current_user()
    if not u:
        return err('نیاز به ورود', 401)
    g.user = u
    return None


@app.route('/fonts/<path:name>')
def serve_font(name):
    return send_from_directory(os.path.join(BASE_DIR, 'fonts'), name)


@app.route('/api/auth/me')
def api_auth_me():
    return jsonify({'user': current_user(), 'needs_setup': db.user_count() == 0})


@app.route('/api/auth/setup', methods=['POST'])
def api_auth_setup():
    if db.user_count() > 0:
        return err('حساب مدیر قبلاً ساخته شده است')
    d = body()
    username = str(d.get('username') or '').strip()
    password = str(d.get('password') or '')
    display = str(d.get('display_name') or '').strip()[:40]
    msg = check_new_account(username, password)
    if msg:
        return err(msg)
    uid = db.create_user(username, password, display, True)
    if not uid:
        return err('ساخت حساب ناموفق بود')
    session.clear()
    session['uid'] = uid
    session.permanent = True
    return jsonify({'success': True, 'user': db.get_user(uid)})


@app.route('/api/auth/login', methods=['POST'])
def api_auth_login():
    ip = request.remote_addr or '?'
    if throttled(ip):
        return err('تلاش‌های ناموفق زیاد بود؛ چند دقیقه بعد دوباره امتحان کن', 429)
    d = body()
    username = str(d.get('username') or '').strip()
    password = str(d.get('password') or '')
    row = db.get_user_row(username)
    if row:
        ok = check_password_hash(row['password_hash'], password)
    else:
        check_password_hash(DUMMY_HASH, password)
        ok = False
    if not ok:
        FAILS.setdefault(ip, []).append(time.time())
        return err('نام کاربری یا رمز عبور اشتباه است')
    FAILS.pop(ip, None)
    session.clear()
    session['uid'] = row['id']
    session.permanent = True
    return jsonify({'success': True, 'user': db.get_user(row['id'])})


@app.route('/api/auth/accounts')
def api_auth_accounts():
    return jsonify(db.list_users())


@app.route('/api/auth/recover/verify', methods=['POST'])
def api_auth_recover_verify():
    ip = request.remote_addr or '?'
    if throttled(ip):
        return err('تلاش‌های ناموفق زیاد بود؛ چند دقیقه بعد دوباره امتحان کن', 429)
    key = str(body().get('key') or '')
    if key != RECOVERY_KEY:
        FAILS.setdefault(ip, []).append(time.time())
        return err('کلید بازیابی اشتباه است')
    FAILS.pop(ip, None)
    return jsonify({'success': True})


@app.route('/api/auth/recover', methods=['POST'])
def api_auth_recover():
    ip = request.remote_addr or '?'
    if throttled(ip):
        return err('تلاش‌های ناموفق زیاد بود؛ چند دقیقه بعد دوباره امتحان کن', 429)
    d = body()
    if str(d.get('key') or '') != RECOVERY_KEY:
        FAILS.setdefault(ip, []).append(time.time())
        return err('کلید بازیابی اشتباه است')
    FAILS.pop(ip, None)
    username = str(d.get('username') or '').strip()
    new_password = d.get('new_password')
    row = db.get_user_row(username)
    if not row:
        return err('حساب پیدا نشد')
    if new_password:
        new_password = str(new_password)
        if len(new_password) < 4 or len(new_password) > 100:
            return err('رمز جدید باید حداقل ۴ کاراکتر باشد')
        db.set_password(row['id'], new_password)
    session.clear()
    session['uid'] = row['id']
    session.permanent = True
    return jsonify({'success': True, 'user': db.get_user(row['id'])})


@app.route('/api/auth/logout', methods=['POST'])
def api_auth_logout():
    session.clear()
    return jsonify({'success': True})


@app.route('/api/me/update', methods=['POST'])
def api_me_update():
    d = body()
    disp = str(d.get('display_name') or '').strip()[:40]
    if not disp:
        return err('نام نمایشی نمی‌تواند خالی باشد')
    avatar = None
    if 'avatar' in d:
        raw = d.get('avatar')
        if raw not in (None, ''):
            avatar = clean_image(raw)
            if avatar is None:
                return err('عکس نامعتبر یا بیش از حد بزرگ است')
        elif raw == '':
            avatar = ''
    db.update_profile(g.user['id'], disp, avatar)
    return jsonify({'success': True, 'user': db.get_user(g.user['id'])})


@app.route('/api/me/password', methods=['POST'])
def api_me_password():
    d = body()
    old = str(d.get('old') or '')
    new = str(d.get('new') or '')
    row = db.get_user_row_by_id(g.user['id'])
    if not row or not check_password_hash(row['password_hash'], old):
        return err('رمز فعلی اشتباه است')
    if len(new) < 4 or len(new) > 100:
        return err('رمز جدید باید حداقل ۴ کاراکتر باشد')
    db.set_password(g.user['id'], new)
    return jsonify({'success': True})


@app.route('/api/users')
@admin_only
def api_users():
    return jsonify(db.list_users())


@app.route('/api/users/add', methods=['POST'])
@admin_only
def api_users_add():
    d = body()
    username = str(d.get('username') or '').strip()
    password = str(d.get('password') or '')
    display = str(d.get('display_name') or '').strip()[:40]
    msg = check_new_account(username, password)
    if msg:
        return err(msg)
    if not db.create_user(username, password, display, bool(d.get('is_admin'))):
        return err('این نام کاربری قبلاً استفاده شده است')
    return jsonify({'success': True})


@app.route('/api/users/delete/<int:uid>', methods=['POST'])
@admin_only
def api_users_delete(uid):
    ok, msg = db.delete_user(uid, g.user['id'])
    if not ok:
        return err(msg)
    return jsonify({'success': True})


@app.route('/api/users/password/<int:uid>', methods=['POST'])
@admin_only
def api_users_password(uid):
    new = str(body().get('new') or '')
    if len(new) < 4 or len(new) > 100:
        return err('رمز جدید باید حداقل ۴ کاراکتر باشد')
    if not db.get_user(uid):
        return err('کاربر پیدا نشد')
    db.set_password(uid, new)
    return jsonify({'success': True})


@app.route('/')
def index():
    return HTML_CONTENT


@app.route('/api/stats')
def api_stats():
    return jsonify(db.get_stats())


@app.route('/api/consoles')
def api_consoles():
    return jsonify(db.get_consoles())


@app.route('/api/consoles/add', methods=['POST'])
def api_add_console():
    d = body()
    name = str(d.get('name', '')).strip()
    type_ = d.get('type')
    rate = to_int(d.get('rate'))
    if not name or type_ not in ('PS4', 'PS5'):
        return err('اطلاعات کنسول نامعتبر است')
    if rate is None or rate < 0:
        return err('قیمت ساعتی نامعتبر است')
    db.add_console(name, type_, rate)
    return jsonify({'success': True})


@app.route('/api/consoles/update/<int:cid>', methods=['POST'])
def api_update_console(cid):
    d = body()
    name = str(d.get('name') or '').strip() or None
    rate = to_int(d.get('rate'))
    if rate is not None and rate < 0:
        return err('قیمت نامعتبر است')
    if name is None and rate is None:
        return err('اطلاعاتی برای ویرایش ارسال نشد')
    db.update_console(cid, name, rate)
    return jsonify({'success': True})


@app.route('/api/consoles/delete/<int:cid>', methods=['POST'])
def api_delete_console(cid):
    if not db.delete_console(cid):
        return err('این کنسول مشغول است؛ ابتدا جلسه را پایان بده')
    return jsonify({'success': True})


@app.route('/api/sessions')
def api_sessions():
    return jsonify(db.get_sessions())


@app.route('/api/sessions/start', methods=['POST'])
def api_start_session():
    d = body()
    cid = to_int(d.get('console_id'))
    rate = to_int(d.get('rate'))
    players = to_int(d.get('players')) or 1
    limit_sec = to_int(d.get('limit_sec'))
    if rate is not None and rate < 0:
        return err('قیمت ساعتی نامعتبر است')
    if not (1 <= players <= MAX_PLAYERS):
        return err('تعداد دسته باید بین ۱ تا ۸ باشد')
    if limit_sec is not None and limit_sec > MAX_LIMIT_SEC:
        return err('مدت زمان نمی‌تواند بیشتر از ۲۴ ساعت باشد')
    if cid is None or not db.start_session(cid, rate, players, limit_sec):
        return err('این کنسول در دسترس نیست')
    return jsonify({'success': True})


@app.route('/api/sessions/<int:sid>/stop', methods=['POST'])
def api_stop_session(sid):
    s = db.stop_session(sid)
    if not s:
        return err('جلسه پیدا نشد')
    return jsonify({'success': True, 'session': s})


@app.route('/api/sessions/<int:sid>/resume', methods=['POST'])
def api_resume_session(sid):
    db.resume_session(sid)
    return jsonify({'success': True})


@app.route('/api/sessions/<int:sid>/ack', methods=['POST'])
def api_ack_alarm(sid):
    db.ack_alarm(sid)
    return jsonify({'success': True})


@app.route('/api/sessions/<int:sid>/extend', methods=['POST'])
def api_extend_session(sid):
    minutes = to_int(body().get('minutes'))
    if minutes is None or not (1 <= minutes <= 600):
        return err('مدت تمدید نامعتبر است')
    if not db.extend_session(sid, minutes):
        return err('امکان تمدید وجود ندارد')
    return jsonify({'success': True})


@app.route('/api/sessions/<int:sid>/players/add', methods=['POST'])
def api_add_player(sid):
    if not db.add_player(sid):
        return err('امکان افزودن دسته وجود ندارد')
    return jsonify({'success': True})


@app.route('/api/sessions/<int:sid>/players/remove', methods=['POST'])
def api_remove_player(sid):
    pid = to_int(body().get('player_id'))
    if pid is None or not db.remove_player(sid, pid):
        return err('امکان حذف این دسته وجود ندارد (حداقل یک دسته باید بماند)')
    return jsonify({'success': True})


@app.route('/api/sessions/<int:sid>/items/add', methods=['POST'])
def api_add_item(sid):
    snack_id = to_int(body().get('snack_id'))
    if snack_id is None:
        return err('افزودن خوراکی ناموفق بود')
    ok, msg = db.add_item(sid, snack_id)
    if not ok:
        return err(msg)
    return jsonify({'success': True})


@app.route('/api/sessions/<int:sid>/items/remove', methods=['POST'])
def api_remove_item(sid):
    item_id = to_int(body().get('item_id'))
    if item_id is not None:
        db.remove_item(sid, item_id)
    return jsonify({'success': True})


@app.route('/api/sessions/end/<int:sid>', methods=['POST'])
def api_end_session(sid):
    d = body()
    ok, res = db.end_session(sid, d.get('method'), d.get('customer_name'), cashier_name())
    if not ok:
        return err(res)
    return jsonify({'success': True, 'total': res})


@app.route('/api/shop/sell', methods=['POST'])
def api_shop_sell():
    d = body()
    ok, res = db.shop_sell(d.get('items'), d.get('method'), d.get('customer_name'), cashier_name())
    if not ok:
        return err(res)
    return jsonify({'success': True, 'total': res})


@app.route('/api/shop/sales')
def api_shop_sales():
    return jsonify(db.get_shop_sales())


@app.route('/api/snacks')
def api_snacks():
    return jsonify(db.get_snacks())


@app.route('/api/snacks/add', methods=['POST'])
def api_add_snack():
    d = body()
    name = str(d.get('name', '')).strip()
    price = to_int(d.get('price'))
    if not name or price is None or price < 0:
        return err('نام یا قیمت نامعتبر است')
    db.add_snack(name, price, clean_image(d.get('image')))
    return jsonify({'success': True})


@app.route('/api/snacks/update/<int:sid>', methods=['POST'])
def api_update_snack(sid):
    d = body()
    name = str(d.get('name', '')).strip()
    price = to_int(d.get('price'))
    if not name or price is None or price < 0:
        return err('نام یا قیمت نامعتبر است')
    image = clean_image(d.get('image')) if 'image' in d else None
    db.update_snack(sid, name, price, image)
    return jsonify({'success': True})


@app.route('/api/snacks/delete/<int:sid>', methods=['POST'])
def api_delete_snack(sid):
    db.delete_snack(sid)
    return jsonify({'success': True})


@app.route('/api/snacks/stock/<int:sid>', methods=['POST'])
def api_snack_stock(sid):
    d = body()
    mode = d.get('mode')
    value = to_int(d.get('value')) if 'value' in d else None
    ok, msg, newval = db.set_snack_stock(sid, mode, value)
    if not ok:
        return err(msg)
    return jsonify({'success': True, 'stock': newval})


@app.route('/api/customers')
def api_customers():
    return jsonify(db.get_customers())


@app.route('/api/customers/add', methods=['POST'])
def api_add_customer():
    name = str(body().get('name', '')).strip()
    if not name:
        return err('نام مشتری نامعتبر است')
    db.add_customer(name)
    return jsonify({'success': True})


@app.route('/api/customers/delete/<int:cid>', methods=['POST'])
def api_delete_customer(cid):
    if not db.delete_customer(cid):
        return err('این مشتری سابقه‌ی حساب دارد و قابل حذف نیست')
    return jsonify({'success': True})


@app.route('/api/customers/settle', methods=['POST'])
def api_settle():
    d = body()
    cid = to_int(d.get('customer_id'))
    amount = to_int(d.get('amount'))
    method = d.get('method')
    if cid is None or amount is None or amount <= 0 or method not in SETTLE_METHODS:
        return err('اطلاعات پرداخت نامعتبر است')
    ok, msg = db.settle(cid, amount, method)
    if not ok:
        return err(msg)
    return jsonify({'success': True})


@app.route('/api/customers/adjust', methods=['POST'])
def api_adjust():
    d = body()
    cid = to_int(d.get('customer_id'))
    amount = to_int(d.get('amount'))
    if cid is None or amount is None or amount == 0:
        return err('اطلاعات تعدیل نامعتبر است')
    ok, msg = db.add_adjustment(cid, amount, d.get('note'))
    if not ok:
        return err(msg)
    return jsonify({'success': True})


@app.route('/api/customers/adjustments')
def api_adjustments():
    return jsonify(db.get_adjustments())


@app.route('/api/settlements')
def api_settlements():
    return jsonify(db.get_settlements())


@app.route('/api/history')
def api_history():
    return jsonify(db.get_history())


HTML_CONTENT = '''<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Teckaf Center</title>
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@300;400;600;700;800&display=swap" rel="stylesheet">
<style>
@font-face{font-family:'VazirLocal';font-weight:400;
src:local('Vazirmatn'),url('/fonts/Vazirmatn-Regular.woff2') format('woff2')}
@font-face{font-family:'VazirLocal';font-weight:600 900;
src:local('Vazirmatn Bold'),local('Vazirmatn'),url('/fonts/Vazirmatn-Bold.woff2') format('woff2')}

*{margin:0;padding:0;box-sizing:border-box}
:root{--primary:#00d4ff;--secondary:#ff006e;--dark-bg:#0a0e27;
--text-primary:#fff;--text-secondary:#c3cad6;--success:#00ff88;--danger:#ff4d4d}
body{font-family:'Vazirmatn','VazirLocal',Tahoma,sans-serif;background:#04060f;color:var(--text-primary);
height:100vh;overflow:hidden;position:relative}
button{touch-action:manipulation;-webkit-tap-highlight-color:transparent}

.bg{position:fixed;top:0;left:0;right:0;bottom:0;z-index:0;overflow:hidden;
background:radial-gradient(circle at 20% 20%,#0d1430 0%,#04060f 65%)}
.orb{position:absolute;border-radius:50%;filter:blur(90px);opacity:.4;animation:float 22s ease-in-out infinite}
.orb.o1{width:520px;height:520px;background:#00d4ff;top:-120px;right:-80px}
.orb.o2{width:480px;height:480px;background:#ff006e;bottom:-140px;left:-100px;animation-delay:-6s}
.orb.o3{width:420px;height:420px;background:#7a3cff;top:35%;left:35%;animation-delay:-12s}
.orb.o4{width:360px;height:360px;background:#00ff88;bottom:5%;right:20%;opacity:.2;animation-delay:-3s}
@keyframes float{0%,100%{transform:translate(0,0) scale(1)}
33%{transform:translate(60px,-50px) scale(1.12)}66%{transform:translate(-50px,60px) scale(.92)}}

.glass{background:linear-gradient(135deg,rgba(255,255,255,.09),rgba(255,255,255,.03));
-webkit-backdrop-filter:blur(20px) saturate(170%);backdrop-filter:blur(20px) saturate(170%);
border:1px solid rgba(255,255,255,.15);border-radius:18px;
box-shadow:0 8px 32px rgba(0,0,0,.45),inset 0 1px 0 rgba(255,255,255,.2)}

.container{display:flex;height:100vh;position:relative;z-index:1}
.sidebar{width:220px;padding:22px 14px;overflow-y:auto;display:flex;flex-direction:column;
background:linear-gradient(180deg,rgba(255,255,255,.06),rgba(255,255,255,.02));
-webkit-backdrop-filter:blur(22px) saturate(170%);backdrop-filter:blur(22px) saturate(170%);
border-left:1px solid rgba(255,255,255,.12)}
.nav-btn{width:100%;padding:12px 14px;background:transparent;border:none;color:var(--text-secondary);
cursor:pointer;border-radius:12px;transition:.3s;display:flex;align-items:center;gap:10px;
font-size:14px;font-family:'Vazirmatn','VazirLocal',Tahoma,sans-serif;margin-bottom:6px;text-align:right;flex-shrink:0}
.nav-btn:hover{background:rgba(255,255,255,.08);color:#fff}
.nav-btn.active{background:linear-gradient(135deg,rgba(0,212,255,.22),rgba(255,0,110,.12));
color:#fff;border-right:3px solid var(--primary);box-shadow:inset 0 1px 0 rgba(255,255,255,.16)}
.main{flex:1;display:flex;flex-direction:column;min-width:0}

.user-box{display:flex;align-items:center;gap:10px;width:100%;padding:10px 12px;margin-bottom:16px;
border-radius:14px;cursor:pointer;color:#fff;text-align:right;font-family:'Vazirmatn','VazirLocal',Tahoma,sans-serif;
background:linear-gradient(135deg,rgba(255,255,255,.13),rgba(255,255,255,.04));
border:1px solid rgba(255,255,255,.2);transition:.3s;box-shadow:inset 0 1px 0 rgba(255,255,255,.2);flex-shrink:0}
.user-box:hover{border-color:var(--primary);transform:translateY(-2px);box-shadow:0 8px 22px rgba(0,212,255,.22)}
.user-box.on{border-color:var(--primary);background:linear-gradient(135deg,rgba(0,212,255,.22),rgba(255,0,110,.1))}
.ub-name{font-weight:700;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ub-role{font-size:11px;color:var(--text-secondary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.av{width:42px;height:42px;border-radius:50%;object-fit:cover;flex-shrink:0;
background:linear-gradient(135deg,var(--primary),var(--secondary));
display:flex;align-items:center;justify-content:center;font-weight:800;font-size:18px;color:#fff}
.av.big{width:96px;height:96px;font-size:40px;margin:0 auto;border:3px solid rgba(255,255,255,.25)}
.av.sm{width:30px;height:30px;font-size:13px}
.sidebar-foot{margin-top:auto;padding:16px 6px 4px;text-align:center;font-size:11px;font-weight:700;
color:rgba(255,255,255,.22);flex-shrink:0}
.lil-heart{display:inline-block;color:#e11d48;font-size:12px;margin-right:3px;animation:heartbeat 1.8s ease-in-out infinite}
@keyframes heartbeat{0%,100%{transform:scale(1)}15%{transform:scale(1.25)}30%{transform:scale(1)}45%{transform:scale(1.18)}60%{transform:scale(1)}}

.header{padding:14px 30px;display:grid;grid-template-columns:1fr auto 1fr;align-items:center;
background:linear-gradient(180deg,rgba(255,255,255,.05),rgba(255,255,255,.015));
-webkit-backdrop-filter:blur(20px);backdrop-filter:blur(20px);
border-bottom:1px solid rgba(255,255,255,.1);position:relative}
.header h1{font-size:18px;font-weight:700}
.header .hr{justify-self:end;display:flex;gap:8px}
.brand{text-align:center;line-height:1}
.rgb-text,.w-name{background:linear-gradient(90deg,#ff0040,#ff9900,#ffee00,#33ff66,#00e5ff,#2979ff,#d500f9,#ff0040);
background-size:200% 100%;-webkit-background-clip:text;background-clip:text;
-webkit-text-fill-color:transparent;animation:rgbflow 4s linear infinite;
filter:drop-shadow(0 0 10px rgba(255,255,255,.25)) drop-shadow(0 0 16px rgba(0,212,255,.3))}
.rgb-text{font-size:36px;font-weight:900;letter-spacing:8px;direction:ltr;display:inline-block}
.sub2{font-size:10px;letter-spacing:6px;color:var(--text-secondary);direction:ltr;margin-top:4px}
@keyframes rgbflow{to{background-position:200% 0}}
.rgb-line{position:absolute;left:0;right:0;bottom:-1px;height:2px;
background:linear-gradient(90deg,#ff0040,#ff9900,#ffee00,#33ff66,#00e5ff,#2979ff,#d500f9,#ff0040);
background-size:200% 100%;animation:rgbflow 4s linear infinite;
box-shadow:0 0 10px rgba(0,212,255,.5)}

.content{flex:1;overflow-y:auto;padding:28px 30px}
.stats-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:20px;margin-bottom:28px}
.stat-card{padding:22px}
.stat-label{font-size:12px;color:var(--text-secondary);margin-bottom:8px}
.stat-value{font-size:28px;font-weight:700}
.sub{font-size:12px;color:var(--text-secondary)}
.console-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:20px}
.console-card{padding:20px;display:flex;flex-direction:column;gap:12px;transition:.3s}
.console-card:hover{transform:translateY(-4px);box-shadow:0 14px 40px rgba(0,212,255,.16),inset 0 1px 0 rgba(255,255,255,.2)}
.console-name{font-size:18px;font-weight:700}
.console-type{padding:4px 12px;background:rgba(0,212,255,.18);color:var(--primary);
border-radius:6px;font-size:11px;font-weight:600;display:inline-block}
.status{display:flex;align-items:center;gap:8px;padding:8px 12px;border-radius:10px;font-size:13px}
.status.free{background:rgba(0,255,136,.1)}
.status.busy{background:rgba(255,0,110,.15)}
.dot{width:8px;height:8px;border-radius:50%;animation:pulse 2s infinite}
.dot.free{background:var(--success)}
.dot.busy{background:var(--secondary)}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
.timer{background:rgba(0,0,0,.35);padding:10px;border-radius:12px;text-align:center}
.timer .big{font-size:28px;font-weight:700;direction:ltr;letter-spacing:1px}
.rem-line{font-size:13px;color:#ffd24d;text-align:center}
.rem-line b{direction:ltr;display:inline-block;font-size:15px}
.players{display:flex;flex-direction:column;gap:6px}
.player-row{display:grid;grid-template-columns:1fr auto auto auto;gap:10px;align-items:center;
font-size:13px;padding:6px 10px;border-radius:10px;background:rgba(255,255,255,.05)}
.player-row.ended{opacity:.55}
.pl-t{direction:ltr;font-variant-numeric:tabular-nums}
.btn{padding:10px 18px;border:none;border-radius:10px;cursor:pointer;font-size:13px;
font-family:'Vazirmatn','VazirLocal',Tahoma,sans-serif;font-weight:600;transition:.3s}
.btn-sm{padding:4px 12px;font-size:12px}
.btn-primary{background:linear-gradient(135deg,var(--primary),#00b8d4);color:var(--dark-bg)}
.btn-primary:hover{transform:translateY(-2px);box-shadow:0 8px 20px rgba(0,212,255,.3)}
.btn-secondary{background:rgba(255,255,255,.09);color:#fff;border:1px solid rgba(255,255,255,.18)}
.btn-secondary:hover{background:rgba(255,255,255,.16)}
.btn-danger{background:rgba(255,77,77,.16);color:#ff7b7b;border:1px solid rgba(255,77,77,.5)}
.btn:disabled{opacity:.4;cursor:not-allowed;transform:none}
.badge{padding:3px 10px;border-radius:6px;font-size:11px;background:rgba(255,200,0,.15);color:#ffc800}

.modal{display:none;position:fixed;top:0;left:0;right:0;bottom:0;width:100%;height:100%;
background:rgba(2,4,14,.9);z-index:5000;align-items:center;justify-content:center}
.modal.active{display:-webkit-flex;display:flex}
.modal-content{padding:26px;max-width:560px;width:92%;max-height:92%;overflow-y:auto;border-radius:20px;
background:rgba(14,18,42,.98);
border:1px solid rgba(255,255,255,.2);box-shadow:0 20px 60px rgba(0,0,0,.6),inset 0 1px 0 rgba(255,255,255,.22)}
.modal-header{font-size:20px;font-weight:700;margin-bottom:18px}
.form-group{margin-bottom:14px}
.form-label{display:block;margin-bottom:8px;font-size:13px;font-weight:600;color:var(--text-secondary)}
.form-input,.form-select{width:100%;padding:11px;background:rgba(255,255,255,.06);
border:1px solid rgba(255,255,255,.15);border-radius:10px;color:#fff;font-size:14px;
font-family:'Vazirmatn','VazirLocal',Tahoma,sans-serif}
.form-select option{color:#000}
.form-input:focus,.form-select:focus{outline:none;border-color:var(--primary);background:rgba(255,255,255,.1)}
table{width:100%;border-collapse:collapse;font-size:13px}
th{padding:12px;text-align:right;background:rgba(255,255,255,.05);
border-bottom:1px solid rgba(255,255,255,.16);font-weight:700;white-space:nowrap}
td{padding:11px 12px;border-bottom:1px solid rgba(255,255,255,.06);vertical-align:middle}
tr:hover td{background:rgba(255,255,255,.04)}

section{display:none}
section.active{display:block;animation:secIn .45s cubic-bezier(.2,.8,.2,1)}
@keyframes secIn{from{opacity:0;transform:translateY(16px) scale(.985)}to{opacity:1;transform:none}}

.empty{text-align:center;padding:40px;color:var(--text-secondary)}
.section-title{font-size:20px;font-weight:700;margin-bottom:22px}
.section-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:22px;flex-wrap:wrap;gap:10px}
.alerts{position:fixed;top:20px;left:20px;z-index:9900;max-width:350px}
.alert{padding:14px 18px;border-radius:12px;margin-bottom:8px;
background:rgba(0,45,30,.95);border:1px solid rgba(0,255,136,.4);color:var(--success);
animation:fadeIn .3s;font-size:13px}
.alert.error{background:rgba(55,8,8,.96);border-color:rgba(255,77,77,.4);color:#ff8a8a}
@keyframes fadeIn{from{opacity:0;transform:translateY(-10px)}to{opacity:1}}
::-webkit-scrollbar{width:8px}
::-webkit-scrollbar-thumb{background:rgba(255,255,255,.18);border-radius:4px}
.reports-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:20px}
.report-card{padding:18px;text-align:center}
.snack-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(105px,1fr));gap:8px;margin-bottom:16px}
.snack-btn{padding:8px 6px;line-height:1.6;display:flex;flex-direction:column;align-items:center;gap:4px}
.snack-img{width:64px;height:64px;object-fit:cover;border-radius:10px}
.snack-ph{width:64px;height:64px;border-radius:10px;background:rgba(255,255,255,.06);
display:flex;align-items:center;justify-content:center;font-size:28px}
.thumb{width:44px;height:44px;object-fit:cover;border-radius:8px;vertical-align:middle}
.bill-row{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:8px 0;
border-bottom:1px dashed rgba(255,255,255,.14);font-size:14px}
.bill-total{font-size:20px;font-weight:800;color:var(--primary);border-bottom:none;padding-top:14px}
.method-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.method-btn,.method-btn2{padding:12px 6px}
.method-btn.sel,.method-btn2.sel{border-color:var(--primary);color:var(--primary);background:rgba(0,212,255,.16)}
.neg{color:var(--danger);font-weight:700}
.pos{color:var(--success);font-weight:700}
.credit{color:#38e8ff;font-weight:700}
.img-preview{max-width:140px;max-height:140px;border-radius:12px;margin-top:10px;display:none}

.shop-layout{display:grid;grid-template-columns:1.5fr 1fr;gap:20px;margin-bottom:26px;align-items:start}
.settings-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:20px;margin-bottom:22px}
.qty{display:flex;align-items:center;gap:8px}
.qty b{min-width:22px;text-align:center}
.stock-badge{padding:3px 10px;border-radius:6px;font-size:11px;font-weight:700;white-space:nowrap}
.stock-ok{background:rgba(0,255,136,.13);color:#00ff88}
.stock-low{background:rgba(255,200,0,.15);color:#ffc800}
.stock-out{background:rgba(255,77,77,.18);color:#ff7b7b}
.stock-inf{background:rgba(0,212,255,.13);color:#38e8ff}

.ledg-tabs{display:flex;gap:8px;margin-bottom:16px;flex-wrap:wrap}
.ledg-tab{padding:8px 16px;border-radius:30px;font-size:13px}
.ledg-tab.sel{border-color:var(--primary);color:var(--primary);background:rgba(0,212,255,.16)}

.stepper{display:flex;align-items:center;justify-content:center;gap:18px;margin:4px 0 6px}
.stepper .num{font-size:38px;font-weight:800;min-width:60px;text-align:center}
.stepper .btn{width:48px;height:48px;font-size:24px;padding:0}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px}
.chip{padding:8px 14px;font-size:13px}
.dur-row{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.est{margin-top:10px;font-size:13px;color:#ffd24d;text-align:center}

.acc-pick{display:flex;align-items:center;gap:10px;width:100%;padding:10px 12px;border-radius:12px;
background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.14);margin-bottom:8px;
cursor:pointer;text-align:right;color:#fff;font-family:inherit}
.acc-pick:hover{border-color:var(--primary)}
.acc-pick.sel{border-color:var(--primary);background:rgba(0,212,255,.12)}
#m-recover{z-index:9900;background:rgba(2,4,14,.45);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px)}
#m-recover .modal-content{max-width:420px;animation:popIn .35s cubic-bezier(.2,1.2,.4,1)}
.rec-head{text-align:center;font-size:32px;margin-bottom:2px}
.rec-err{min-height:18px;color:#ff8a8a;font-size:13px;margin-top:6px;text-align:center}
@keyframes shake{0%,100%{transform:none}20%{transform:translateX(8px)}40%{transform:translateX(-8px)}60%{transform:translateX(5px)}80%{transform:translateX(-5px)}}
.shake{animation:shake .4s}

/* ---------- فلش سفید + بوت اسکرین واقعی PS5 ---------- */
#flash{position:fixed;top:0;left:0;right:0;bottom:0;background:#fff;opacity:0;pointer-events:none;z-index:9990}
.boot{position:fixed;top:0;left:0;right:0;bottom:0;z-index:9960;background:#000;
display:-webkit-flex;display:flex;flex-direction:column;align-items:center;justify-content:center;
transition:opacity .9s ease,visibility .9s ease;overflow:hidden}
.boot.hide{opacity:0;visibility:hidden;pointer-events:none}
.boot-canvas{position:absolute;top:0;left:0;width:100%;height:100%;display:block}
.boot-glow{position:absolute;top:50%;left:50%;width:680px;height:680px;margin:-340px 0 0 -340px;border-radius:50%;
pointer-events:none;z-index:1;background:radial-gradient(circle,rgba(40,110,255,.15),rgba(40,110,255,.04) 45%,transparent 68%);
filter:blur(12px);animation:bootGlow 4.2s ease-in-out infinite}
@keyframes bootGlow{0%,100%{transform:scale(.8);opacity:.45}50%{transform:scale(1.12);opacity:1}}
.boot-vignette{position:absolute;top:0;left:0;right:0;bottom:0;pointer-events:none;z-index:1;
background:radial-gradient(ellipse at 50% 46%,transparent 34%,rgba(0,0,0,.62) 100%)}
.boot-logo-wrap{position:relative;z-index:3;direction:ltr}
.boot-logo{display:flex;gap:.18em;direction:ltr;align-items:baseline}
.boot-logo span{font-size:clamp(46px,11vw,86px);font-weight:900;color:#fff;opacity:0;
filter:blur(18px);transform:translateY(26px) scale(.72);
text-shadow:0 0 18px rgba(130,190,255,.42),0 0 55px rgba(70,130,255,.24);
animation:bootL .8s cubic-bezier(.2,.9,.3,1.12) forwards}
.boot-logo span:nth-child(1){animation-delay:.2s}
.boot-logo span:nth-child(2){animation-delay:.3s}
.boot-logo span:nth-child(3){animation-delay:.4s}
.boot-logo span:nth-child(4){animation-delay:.5s}
.boot-logo span:nth-child(5){animation-delay:.6s}
.boot-logo span:nth-child(6){animation-delay:.7s}
@keyframes bootL{to{opacity:1;filter:blur(0);transform:none}}
.boot-sweep{position:absolute;top:2%;bottom:4%;left:-32%;width:20%;z-index:4;pointer-events:none;
transform:skewX(-20deg);opacity:0;filter:blur(3px);mix-blend-mode:screen;
background:linear-gradient(90deg,transparent,rgba(255,255,255,.85) 50%,transparent);
animation:bootSweep 1.6s 1.5s cubic-bezier(.4,0,.3,1) forwards}
@keyframes bootSweep{0%{left:-32%;opacity:0}10%{opacity:1}88%{opacity:.9}100%{left:114%;opacity:0}}
.boot .sub2{font-size:11px;letter-spacing:9px;margin-top:14px;z-index:2;opacity:0;animation:bootFade .8s 1.15s forwards}
.boot-bar{width:min(240px,60vw);height:3px;border-radius:99px;background:rgba(255,255,255,.12);
overflow:hidden;margin-top:44px;position:relative;z-index:2;opacity:0;animation:bootFade .7s 1.4s forwards}
.boot-bar i{display:block;height:100%;width:0;background:#fff;border-radius:99px;
box-shadow:0 0 12px rgba(255,255,255,.95),0 0 34px rgba(110,170,255,.55)}
.boot-status{margin-top:14px;font-size:11.5px;color:rgba(255,255,255,.42);min-height:18px;z-index:2;
letter-spacing:.5px;opacity:0;animation:bootFade .8s 1.6s forwards}
@keyframes bootFade{to{opacity:1}}

/* ---------- انتخاب حساب (سبک PS5) ---------- */
.accsel{display:none;position:fixed;top:0;left:0;right:0;bottom:0;width:100%;height:100%;z-index:9800;
overflow-y:auto;padding:20px;background:radial-gradient(circle at 50% 28%,#0c1330 0%,#040611 60%,#000 100%)}
.accsel.active{display:-webkit-flex;display:flex;align-items:center;justify-content:center;animation:bootFade .45s ease}
.accsel-inner{width:100%;max-width:900px;text-align:center;animation:softIn .6s both}
.accsel-title{font-size:clamp(24px,5vw,34px);font-weight:900}
.accsel-sub{color:var(--text-secondary);font-size:13px;margin:8px 0 36px}
.acc-row{display:flex;gap:20px;justify-content:center;flex-wrap:wrap}
.acc-card{width:158px;padding:24px 12px 18px;border-radius:22px;background:rgba(255,255,255,.055);
border:1.5px solid rgba(255,255,255,.13);cursor:pointer;text-align:center;color:#fff;font-family:inherit;
transition:transform .3s cubic-bezier(.2,.8,.2,1),border-color .3s,background .3s,box-shadow .3s;
animation:accCardIn .55s cubic-bezier(.2,.8,.2,1) both}
.acc-card:hover,.acc-card.sel{transform:translateY(-10px) scale(1.05);border-color:rgba(0,212,255,.85);
background:rgba(0,212,255,.1);box-shadow:0 22px 55px rgba(0,0,0,.55),0 0 26px rgba(0,212,255,.3)}
.acc-card .av{width:88px;height:88px;font-size:36px;margin:0 auto 14px;border:2px solid rgba(255,255,255,.22);
box-shadow:0 8px 26px rgba(0,0,0,.45);transition:box-shadow .3s}
.acc-card:hover .av,.acc-card.sel .av{box-shadow:0 0 26px rgba(0,212,255,.5)}
.acc-name{font-weight:800;font-size:15px;margin-bottom:3px}
.acc-user{font-size:11px;color:var(--text-secondary);direction:ltr}
.acc-row .acc-card:nth-child(1){animation-delay:.05s}
.acc-row .acc-card:nth-child(2){animation-delay:.13s}
.acc-row .acc-card:nth-child(3){animation-delay:.21s}
.acc-row .acc-card:nth-child(4){animation-delay:.29s}
.acc-row .acc-card:nth-child(5){animation-delay:.37s}
.acc-row .acc-card:nth-child(6){animation-delay:.45s}
.acc-row .acc-card:nth-child(7){animation-delay:.53s}
.acc-row .acc-card:nth-child(8){animation-delay:.61s}
.acc-row .acc-card:nth-child(9){animation-delay:.69s}
@keyframes accCardIn{from{opacity:0;transform:translateY(26px) scale(.9)}to{opacity:1;transform:none}}
.acc-plus{background:rgba(255,255,255,.07);border:2px dashed rgba(255,255,255,.28);color:rgba(255,255,255,.75)}
.accsel-pass{max-width:360px;margin:0 auto;animation:softIn .45s both}
.accsel-pass .av{width:96px;height:96px;font-size:40px;margin:0 auto 12px;border:2px solid rgba(255,255,255,.25);
box-shadow:0 0 30px rgba(0,212,255,.32)}
.ap-name{font-size:22px;font-weight:800}
.ap-user{font-size:12px;color:var(--text-secondary);direction:ltr;margin-top:2px}
.ap-form{margin-top:24px;text-align:right}
.l-back{display:none;margin:16px auto 0;background:none;border:none;color:var(--text-secondary);
font-family:inherit;font-size:12.5px;cursor:pointer;padding:6px 12px;border-radius:9px;transition:.25s}
.l-back:hover{color:#fff;background:rgba(255,255,255,.08)}
.acc-cv{position:absolute;top:0;left:0;width:100%;height:100%;pointer-events:none;opacity:.5}
.accsel-inner{position:relative;z-index:2}
.acc-hint{margin-top:28px;font-size:11px;color:rgba(255,255,255,.35);letter-spacing:.5px}
.acc-hint b{color:rgba(255,255,255,.6);font-weight:700}

/* ---------- ورود نرم به برنامه ---------- */
@keyframes softIn{from{opacity:0;transform:translateY(16px)}to{opacity:1;transform:none}}
@keyframes softDown{from{opacity:0;transform:translateY(-12px)}to{opacity:1;transform:none}}
@keyframes softSide{from{opacity:0;transform:translateX(26px)}to{opacity:1;transform:none}}
@keyframes cardUp{from{opacity:0;transform:translateY(18px) scale(.97)}to{opacity:1;transform:none}}
.container.app-in .sidebar{animation:softSide .65s .05s both}
.container.app-in .header{animation:softDown .6s .12s both}
.container.app-in .content{animation:softIn .8s .2s both}
.container.app-in .stats-grid .stat-card{animation:cardUp .55s both}
.container.app-in .stats-grid .stat-card:nth-child(1){animation-delay:.26s}
.container.app-in .stats-grid .stat-card:nth-child(2){animation-delay:.32s}
.container.app-in .stats-grid .stat-card:nth-child(3){animation-delay:.38s}
.container.app-in .stats-grid .stat-card:nth-child(4){animation-delay:.44s}
.container.app-in .stats-grid .stat-card:nth-child(5){animation-delay:.5s}
.container.app-in .stats-grid .stat-card:nth-child(6){animation-delay:.56s}

.idle-pill{display:none;position:fixed;left:14px;bottom:14px;z-index:4200;padding:10px 16px;border-radius:30px;
font-size:12px;font-weight:700;cursor:pointer;color:#dfe7ff;
background:linear-gradient(135deg,rgba(255,255,255,.14),rgba(255,255,255,.04));
border:1px solid rgba(255,255,255,.25);-webkit-backdrop-filter:blur(14px);backdrop-filter:blur(14px);
box-shadow:0 8px 24px rgba(0,0,0,.4);transition:.3s;font-family:'Vazirmatn','VazirLocal',Tahoma,sans-serif}
.idle-pill.show{display:inline-flex;align-items:center}
.idle-pill:hover{transform:translateY(-2px);border-color:var(--primary);color:#fff}

.alarm{display:none;position:fixed;top:0;left:0;right:0;bottom:0;width:100%;height:100%;
background:rgba(2,4,14,.9);z-index:9000;align-items:center;justify-content:center}
.alarm.active{display:-webkit-flex;display:flex}
.alarm-card{padding:22px 20px;max-width:420px;width:92%;max-height:94%;overflow-y:auto;border-radius:20px;
background:rgba(14,18,42,.98);border:2px solid rgba(255,70,70,.45);text-align:center;
animation:redGlow 2s ease-in-out infinite}
@keyframes redGlow{
0%,100%{box-shadow:0 0 6px 0 rgba(255,40,40,.1),0 0 16px 2px rgba(255,40,40,.06);border-color:rgba(255,70,70,.25)}
50%{box-shadow:0 0 34px 8px rgba(255,40,40,.6),0 0 90px 24px rgba(255,40,40,.25);border-color:rgba(255,90,90,.9)}}
.clock-svg{width:120px;height:130px;margin:0 auto}
.a-title{font-size:24px;font-weight:800;margin-top:4px;color:#ff8a8a}
.a-text{font-size:19px;font-weight:700;margin-top:6px}
.a-sub{font-size:13px;color:var(--text-secondary);margin:6px 0 16px}
.a-btns{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.a-btns .btn{padding:13px 8px;font-size:14px}
.a-btns .wide{grid-column:1 / span 2}
.a-btns .btn-pay{background:linear-gradient(135deg,#ff4d4d,#d60000);color:#fff}

.done{display:none;position:fixed;top:0;left:0;right:0;bottom:0;width:100%;height:100%;
background:rgba(2,4,14,.88);z-index:9200;align-items:center;justify-content:center}
.done.active{display:-webkit-flex;display:flex}
.done-card{position:relative;padding:28px 22px 22px;max-width:380px;width:90%;border-radius:22px;text-align:center;
background:rgba(10,20,28,.98);border:2px solid rgba(0,255,136,.45);
animation:popIn .5s cubic-bezier(.2,1.4,.4,1),greenGlow 2s ease-in-out infinite}
@keyframes popIn{from{transform:scale(.6);opacity:0}to{transform:scale(1);opacity:1}}
@keyframes greenGlow{
0%,100%{box-shadow:0 0 6px 0 rgba(0,255,136,.1),0 0 16px 2px rgba(0,255,136,.06);border-color:rgba(0,255,136,.25)}
50%{box-shadow:0 0 34px 8px rgba(0,255,136,.6),0 0 90px 24px rgba(0,255,136,.24);border-color:rgba(0,255,136,.9)}}
.done-card > *{position:relative;z-index:2}
.done-card .sparks{position:absolute;top:0;left:0;right:0;bottom:0;overflow:hidden;border-radius:22px;
pointer-events:none;z-index:1}
.sparks i{position:absolute;bottom:-12px;border-radius:50%;opacity:0;animation:rise 3s ease-out infinite}
@keyframes rise{0%{transform:translateY(0);opacity:0}15%{opacity:1}100%{transform:translateY(-340px);opacity:0}}
.check{width:110px;height:110px}
.ck-c{fill:rgba(0,255,136,.1);stroke:#00ff88;stroke-width:5;stroke-dasharray:277;stroke-dashoffset:277;
animation:draw .7s ease forwards}
.ck-p{fill:none;stroke:#00ff88;stroke-width:8;stroke-linecap:round;stroke-linejoin:round;
stroke-dasharray:80;stroke-dashoffset:80;animation:draw .45s .55s ease forwards}
@keyframes draw{to{stroke-dashoffset:0}}
.d-title{font-size:22px;font-weight:800;color:#00ff88;margin-top:6px}
.d-amount{font-size:30px;font-weight:800;margin-top:8px}
.d-meta{font-size:13px;color:var(--text-secondary);margin-top:6px;line-height:1.9}
.d-bar{height:5px;background:rgba(255,255,255,.1);border-radius:5px;overflow:hidden;margin-top:18px}
.d-bar span{display:block;height:100%;background:linear-gradient(90deg,#00ff88,#00d4ff);
animation:shrink 5s linear forwards}
@keyframes shrink{from{width:100%}to{width:0}}
.d-hint{font-size:11px;color:var(--text-secondary);margin-top:8px}

.login{display:none;position:fixed;top:0;left:0;right:0;bottom:0;width:100%;height:100%;z-index:9800;
overflow-y:auto;padding:20px;background:radial-gradient(circle at 25% 20%,#101c45 0%,#04060f 65%)}
.login.active{display:-webkit-flex;display:flex}
.login-card{margin:auto;width:100%;max-width:400px;padding:30px 26px;border-radius:22px;text-align:center;
background:linear-gradient(135deg,rgba(255,255,255,.1),rgba(255,255,255,.03));
border:1px solid rgba(255,255,255,.2);box-shadow:0 20px 60px rgba(0,0,0,.6),inset 0 1px 0 rgba(255,255,255,.22);
animation:popIn .5s cubic-bezier(.2,1.2,.4,1)}
.login-card .form-group{text-align:right}
.login-title{font-size:19px;font-weight:700;margin:18px 0 16px}
.login-err{min-height:20px;color:#ff8a8a;font-size:13px;margin-bottom:10px}

.welcome{display:none;position:fixed;top:0;left:0;right:0;bottom:0;width:100%;height:100%;z-index:9700;
align-items:center;justify-content:center;text-align:center;overflow:hidden;
background:radial-gradient(circle at 50% 40%,#111e52 0%,#04060f 72%)}
.welcome.active{display:-webkit-flex;display:flex;animation:wLife 3s ease forwards}
@keyframes wLife{0%{opacity:0}14%{opacity:1}84%{opacity:1}100%{opacity:0}}
.w-rings{position:absolute;top:50%;left:50%;width:0;height:0}
.w-rings i{position:absolute;border-radius:50%;border:2px solid rgba(0,212,255,.5);
width:200px;height:200px;margin:-100px 0 0 -100px;opacity:0;animation:ring 2.4s ease-out infinite}
.w-rings i:nth-child(2){animation-delay:.6s;border-color:rgba(255,0,110,.45)}
.w-rings i:nth-child(3){animation-delay:1.2s;border-color:rgba(0,255,136,.45)}
@keyframes ring{0%{transform:scale(.4);opacity:.9}100%{transform:scale(3.4);opacity:0}}
.w-inner{position:relative;z-index:2;padding:20px;animation:wRise .9s cubic-bezier(.2,1.2,.4,1)}
@keyframes wRise{from{transform:translateY(40px) scale(.8);opacity:0}to{transform:none;opacity:1}}
.w-inner .av{width:110px;height:110px;font-size:46px;margin:0 auto 14px;border:3px solid rgba(255,255,255,.35);
box-shadow:0 0 36px rgba(0,212,255,.5)}
.w-hello{font-size:32px;font-weight:700}
.w-name{font-size:clamp(30px,9vw,60px);font-weight:900;margin-top:6px;word-break:break-word;line-height:1.5;display:inline-block}
.w-sub{font-size:11px;letter-spacing:7px;color:var(--text-secondary);margin-top:12px;direction:ltr}
.w-cv{position:absolute;top:0;left:0;width:100%;height:100%;pointer-events:none;opacity:.72}
.w-line{width:0;height:2px;margin:16px auto 0;border-radius:99px;position:relative;z-index:2;
background:linear-gradient(90deg,transparent,rgba(255,255,255,.95),transparent);
box-shadow:0 0 16px rgba(130,190,255,.6);animation:wLine 1s .5s cubic-bezier(.2,.8,.2,1) forwards}
@keyframes wLine{from{width:0;opacity:0}to{width:min(300px,68vw);opacity:1}}
.w-inner::before{content:'';position:absolute;top:75px;left:50%;width:210px;height:210px;margin:-105px 0 0 -105px;
border-radius:50%;background:radial-gradient(circle,rgba(0,212,255,.3),transparent 66%);z-index:-1;
animation:wGlow 2.4s ease-in-out infinite}
@keyframes wGlow{0%,100%{transform:scale(.7);opacity:.45}50%{transform:scale(1.2);opacity:1}}
.welcome.active .w-inner .av{animation:avPop .8s cubic-bezier(.2,1.4,.4,1)}
@keyframes avPop{0%{transform:scale(.3);opacity:0}55%{transform:scale(1.14);opacity:1}100%{transform:scale(1)}}
.welcome.active .w-hello{animation:softDown .6s .15s both}
.welcome.active .w-name{animation:nameIn .85s .3s cubic-bezier(.2,.8,.2,1) both}
@keyframes nameIn{from{opacity:0;filter:blur(9px);transform:translateY(16px) scale(.9)}to{opacity:1;filter:blur(0);transform:none}}

.saver{display:none;position:fixed;top:0;left:0;right:0;bottom:0;width:100%;height:100%;
z-index:9850;background:#000;cursor:none;overflow:hidden;align-items:center;justify-content:center;
-webkit-user-select:none;user-select:none}
.saver.active{display:-webkit-flex;display:flex;animation:svIn 1.4s ease}
.saver.bright{cursor:default}
@keyframes svIn{from{opacity:0}to{opacity:1}}
.saver.leaving{transform:translateY(-100%);transition:transform .7s cubic-bezier(.7,0,.3,1)}
.sv-stage{position:absolute;top:0;left:0;right:0;bottom:0;display:flex;align-items:center;justify-content:center;
opacity:.25;transition:opacity 8s ease}
.saver.bright .sv-stage{opacity:1;transition:opacity 2.4s ease}
.sv-orb{position:absolute;border-radius:50%;filter:blur(90px);opacity:.18;animation:float 26s ease-in-out infinite}
.sv-orb.a{width:380px;height:380px;background:#00d4ff;top:12%;right:18%}
.sv-orb.b{width:340px;height:340px;background:#ff006e;bottom:14%;left:30%;animation-delay:-9s}
.sv-orb.c{width:300px;height:300px;background:#7a3cff;top:40%;left:12%;animation-delay:-17s}
.sv-clock{position:relative;z-index:2;text-align:center;
padding:clamp(24px,5vw,56px) clamp(28px,7vw,90px);border-radius:34px;
background:linear-gradient(135deg,rgba(255,255,255,.16),rgba(255,255,255,.03));
-webkit-backdrop-filter:blur(26px) saturate(170%);backdrop-filter:blur(26px) saturate(170%);
border:1px solid rgba(255,255,255,.26);
box-shadow:0 30px 80px rgba(0,0,0,.75),inset 0 1px 0 rgba(255,255,255,.42),inset 0 -1px 0 rgba(255,255,255,.06);
animation:svFloat 40s ease-in-out infinite}
@keyframes svFloat{0%,100%{transform:translate(0,0)}25%{transform:translate(14px,-10px)}
50%{transform:translate(-10px,12px)}75%{transform:translate(-14px,-8px)}}
.sv-time{direction:ltr;font-size:clamp(54px,15vw,170px);font-weight:900;line-height:1.1;color:#fff;
font-variant-numeric:tabular-nums;text-shadow:0 0 24px rgba(255,255,255,.18)}
.sv-time small{font-size:.38em;font-weight:800;color:rgba(255,255,255,.6);margin-right:.2em}
.sv-date{margin-top:6px;font-size:clamp(16px,3.5vw,30px);font-weight:700;color:rgba(255,255,255,.78)}
.sv-hint{position:absolute;top:16px;left:0;right:0;text-align:center;font-size:12px;
color:rgba(255,255,255,.36);z-index:3;padding:0 10px}
.sv-gta{position:absolute;left:20px;bottom:40px;z-index:3;padding:12px 14px;border-radius:18px;
background:linear-gradient(135deg,rgba(255,255,255,.14),rgba(255,255,255,.03));
-webkit-backdrop-filter:blur(18px) saturate(160%);backdrop-filter:blur(18px) saturate(160%);
border:1px solid rgba(255,255,255,.26);box-shadow:inset 0 1px 0 rgba(255,255,255,.35),0 10px 30px rgba(0,0,0,.65)}
.g-logo{font-family:'Arial Black','Impact',Arial,sans-serif;font-weight:900;direction:ltr;font-size:20px;
letter-spacing:2px;text-align:center;background:linear-gradient(180deg,#fff2a8 0%,#ff9a3d 45%,#ff3d8b 100%);
-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
.g-cells{display:flex;gap:8px;margin-top:6px}
.g-cell{min-width:46px;text-align:center;padding:6px 4px;border-radius:10px;
background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.18)}
.g-num{font-size:20px;font-weight:900;direction:ltr;font-variant-numeric:tabular-nums;color:#fff}
.g-lbl{font-size:10px;font-weight:700;color:#f0d6ff}
.g-out{display:none;font-size:14px;font-weight:800;color:#ffe8a8;margin-top:6px;text-align:center}
.sv-foot{position:absolute;left:0;right:0;bottom:10px;text-align:center;font-size:11px;font-weight:700;
color:rgba(255,255,255,.24);z-index:4;pointer-events:none}
@media (max-width:520px){.sv-gta{left:10px;bottom:36px;padding:10px}.g-cell{min-width:40px}}

@media (max-width:768px){
  body{overflow:auto;height:auto}
  .container{flex-direction:column;height:auto;min-height:100vh}
  .sidebar{width:100%;display:flex;flex-wrap:wrap;gap:6px;padding:10px;
    border-left:none;border-bottom:1px solid rgba(255,255,255,.14);overflow:visible}
  .user-box{flex:1 1 100%;margin-bottom:4px}
  .nav-btn{width:auto;flex:1 1 30%;justify-content:center;padding:10px 6px;font-size:12px;margin:0}
  .sidebar-foot{flex:1 1 100%;margin-top:4px}
  .header{padding:10px 14px;grid-template-columns:1fr;gap:8px;justify-items:center}
  .header .hr{justify-self:center}
  .rgb-text{font-size:28px;letter-spacing:5px}
  .content{padding:14px;overflow:visible}
  .console-grid{grid-template-columns:1fr}
  .shop-layout{grid-template-columns:1fr}
  .section-head{flex-wrap:wrap;gap:10px}
  .modal-content{padding:18px}
  .alerts{left:10px;right:10px;max-width:none}
  .idle-pill{font-size:11px;padding:8px 12px}
}
</style>
</head>
<body>
<div class="boot" id="boot">
<canvas class="boot-canvas" id="boot-cv"></canvas>
<div class="boot-glow"></div>
<div class="boot-vignette"></div>
<div class="boot-logo-wrap">
<div class="boot-logo" dir="ltr"><span>T</span><span>E</span><span>C</span><span>K</span><span>A</span><span>F</span></div>
<i class="boot-sweep"></i>
</div>
<div class="sub2">GAME CENTER</div>
<div class="boot-bar"><i id="boot-fill"></i></div>
<div class="boot-status" id="boot-status">در حال روشن شدن…</div>
</div>
<div id="flash"></div>
<div class="bg"><div class="orb o1"></div><div class="orb o2"></div><div class="orb o3"></div><div class="orb o4"></div></div>
<div class="alerts" id="alerts"></div>

<button type="button" class="idle-pill" id="idle-pill" onclick="__teckafIdle && __teckafIdle.show()">برای رفتن به حالت بیکار کلیک کنید اینجا</button>

<div class="login active" id="login">
<div class="login-card">
<div class="rgb-text" style="font-size:34px">TECKAF</div>
<div class="sub2">GAME CENTER</div>
<div class="login-title" id="l-title">ورود به حساب</div>
<div class="sub" id="l-setup-note" style="display:none;margin:-6px 0 14px">اولین بار است؛ حساب مدیر را بساز.</div>
<div class="form-group" id="l-disp-g" style="display:none"><label class="form-label">نام نمایشی (برای خوش‌آمدگویی)</label>
<input type="text" id="l-disp" class="form-input" onkeydown="if(event.key==='Enter')doLogin()"></div>
<div class="form-group"><label class="form-label">نام کاربری</label>
<input type="text" id="l-user" class="form-input" autocomplete="username" autocapitalize="none" onkeydown="if(event.key==='Enter')doLogin()"></div>
<div class="form-group"><label class="form-label">رمز عبور</label>
<input type="password" id="l-pass" class="form-input" autocomplete="current-password" onkeydown="if(event.key==='Enter')doLogin()"></div>
<div class="form-group" id="l-pass2-g" style="display:none"><label class="form-label">تکرار رمز عبور</label>
<input type="password" id="l-pass2" class="form-input" onkeydown="if(event.key==='Enter')doLogin()"></div>
<div class="login-err" id="l-err"></div>
<button type="button" class="btn btn-primary" id="l-btn" style="width:100%;padding:13px" onclick="doLogin()">ورود</button>
<button type="button" class="btn btn-secondary" style="width:100%;margin-top:10px" onclick="openRecover()">🔑 فراموشی رمز عبور</button>
<div class="sub" style="margin-top:12px;opacity:.5">برای تغییر رمز، کلید بازیابی لازم است.</div>
<button type="button" class="l-back" id="l-back" onclick="backToAccSel()">→ بازگشت به انتخاب حساب</button>
</div>
</div>

<div class="accsel" id="accsel">
<canvas class="acc-cv" id="acc-cv"></canvas>
<div class="accsel-inner">
<div class="accsel-title">حساب رو انتخاب کن</div>
<div class="accsel-sub">مثل پلی‌استیشن، روی حساب خودت بزن و رمزت رو وارد کن</div>
<div id="acc-row-wrap"><div class="acc-row" id="acc-row"></div></div>
<div class="acc-hint" id="acc-hint" dir="ltr">↑ ↓ ← → <b>select</b> · <b>Enter</b> confirm</div>
<div class="accsel-pass" id="accsel-pass" style="display:none">
<div id="ap-av"></div>
<div class="ap-name" id="ap-name"></div>
<div class="ap-user" id="ap-user"></div>
<div class="ap-form">
<div class="form-group"><label class="form-label">رمز عبور</label>
<input type="password" id="ap-pass" class="form-input" autocomplete="current-password" onkeydown="if(event.key==='Enter')accLogin()"></div>
<div class="rec-err" id="ap-err"></div>
<div style="display:flex;gap:12px;margin-top:8px">
<button class="btn btn-secondary" style="flex:1" onclick="accBack()">بازگشت</button>
<button class="btn btn-primary" id="ap-btn" style="flex:1" onclick="accLogin()">ورود</button>
</div>
</div>
</div>
</div>
</div>

<div class="modal" id="m-recover" onclick="if(event.target===this)closeModal('m-recover')">
<div class="modal-content">
<div id="rec-step-key">
<div class="rec-head">🔑</div>
<h2 class="modal-header" style="text-align:center">بازیابی رمز عبور</h2>
<div class="sub" style="text-align:center;margin-bottom:16px">برای ادامه، کلید بازیابی را وارد کن.</div>
<div class="form-group" style="text-align:right"><label class="form-label">کلید 🔑</label>
<input type="password" id="rec-key" class="form-input" placeholder="کلید را اینجا وارد کن" autocomplete="off" onkeydown="if(event.key==='Enter')recCheckKey()"></div>
<div class="rec-err" id="rec-err"></div>
<div style="display:flex;gap:12px;margin-top:10px">
<button class="btn btn-secondary" style="flex:1" onclick="closeModal('m-recover')">انصراف</button>
<button class="btn btn-primary" style="flex:1" onclick="recCheckKey()">تأیید کلید</button>
</div>
</div>
<div id="rec-step-reset" style="display:none">
<div class="rec-head">🔒</div>
<h2 class="modal-header" style="text-align:center">تغییر رمز عبور</h2>
<div class="sub" style="text-align:center;margin-bottom:14px">حساب را انتخاب کن. اگر رمز جدید هم بنویسی، رمز همان حساب عوض می‌شود.</div>
<div id="rec-list"></div>
<div class="form-group" style="margin-top:10px;text-align:right"><label class="form-label">رمز جدید (اختیاری)</label>
<input type="password" id="rec-newpass" class="form-input" placeholder="اگر فقط می‌خواهی وارد شوی، خالی بگذار"></div>
<div class="rec-err" id="rec-err2"></div>
<div style="display:flex;gap:12px;margin-top:10px">
<button class="btn btn-secondary" style="flex:1" onclick="recBackToKey()">بازگشت</button>
<button class="btn btn-primary" style="flex:1" onclick="confirmRecover()">ورود</button>
</div>
</div>
</div>
</div>

<div class="welcome" id="welcome" onclick="closeWelcome()">
<canvas class="w-cv" id="w-cv"></canvas>
<div class="w-rings"><i></i><i></i><i></i></div>
<div class="w-inner">
<div id="w-avatar"></div>
<div class="w-hello">خوش آمدی</div>
<div class="w-name" id="w-name"></div>
<div class="w-line"></div>
<div class="w-sub">TECKAF GAME CENTER</div>
</div>
</div>

<div class="alarm" id="alarm">
<div class="alarm-card">
<svg class="clock-svg" viewBox="0 0 120 130" xmlns="http://www.w3.org/2000/svg">
<g>
<animateTransform attributeName="transform" type="rotate"
 values="0 60 75;-12 60 75;12 60 75;-10 60 75;10 60 75;-6 60 75;6 60 75;0 60 75;0 60 75;0 60 75"
 dur="1.4s" repeatCount="indefinite"/>
<line x1="38" y1="42" x2="28" y2="30" stroke="#ffd24d" stroke-width="5" stroke-linecap="round"/>
<line x1="82" y1="42" x2="92" y2="30" stroke="#ffd24d" stroke-width="5" stroke-linecap="round"/>
<circle cx="26" cy="26" r="13" fill="#ffd24d"/>
<circle cx="94" cy="26" r="13" fill="#ffd24d"/>
<line x1="36" y1="108" x2="28" y2="120" stroke="#ff4d4d" stroke-width="6" stroke-linecap="round"/>
<line x1="84" y1="108" x2="92" y2="120" stroke="#ff4d4d" stroke-width="6" stroke-linecap="round"/>
<circle cx="60" cy="75" r="40" fill="#ffffff" stroke="#ff4d4d" stroke-width="6"/>
<line x1="60" y1="40" x2="60" y2="46" stroke="#333" stroke-width="3" stroke-linecap="round"/>
<line x1="60" y1="104" x2="60" y2="110" stroke="#333" stroke-width="3" stroke-linecap="round"/>
<line x1="25" y1="75" x2="31" y2="75" stroke="#333" stroke-width="3" stroke-linecap="round"/>
<line x1="89" y1="75" x2="95" y2="75" stroke="#333" stroke-width="3" stroke-linecap="round"/>
<line x1="60" y1="75" x2="60" y2="56" stroke="#222" stroke-width="4" stroke-linecap="round">
<animateTransform attributeName="transform" type="rotate" from="0 60 75" to="360 60 75" dur="8s" repeatCount="indefinite"/></line>
<line x1="60" y1="75" x2="60" y2="49" stroke="#d60000" stroke-width="3" stroke-linecap="round">
<animateTransform attributeName="transform" type="rotate" from="0 60 75" to="360 60 75" dur="1.5s" repeatCount="indefinite"/></line>
<circle cx="60" cy="75" r="4" fill="#222"/>
<path d="M6 60 Q-1 75 6 90" stroke="#ff7b7b" fill="none" stroke-width="3" stroke-linecap="round">
<animate attributeName="opacity" values="0;1;0" dur="0.7s" repeatCount="indefinite"/></path>
<path d="M114 60 Q121 75 114 90" stroke="#ff7b7b" fill="none" stroke-width="3" stroke-linecap="round">
<animate attributeName="opacity" values="0;1;0" dur="0.7s" repeatCount="indefinite"/></path>
</g>
</svg>
<div class="a-title">⏰ تایم به پایان رسید</div>
<div class="a-text" id="alarm-text"></div>
<div class="a-sub" id="alarm-sub"></div>
<div class="a-btns">
<button type="button" class="btn btn-pay wide" onclick="alarmAct('pay')">⏹️ پایان و پرداخت</button>
<button type="button" class="btn btn-secondary" onclick="alarmAct('ext10')">+۱۰ دقیقه</button>
<button type="button" class="btn btn-secondary" onclick="alarmAct('ext30')">+۳۰ دقیقه</button>
<button type="button" class="btn btn-secondary wide" onclick="alarmAct('ack')">ادامه بدون محدودیت</button>
</div>
</div>
</div>

<div class="done" id="done" onclick="closeDone()">
<div class="done-card">
<div class="sparks" id="done-sparks"></div>
<svg class="check" viewBox="0 0 100 100" xmlns="http://www.w3.org/2000/svg">
<circle class="ck-c" cx="50" cy="50" r="44" transform="rotate(-90 50 50)"/>
<path class="ck-p" d="M28 52 L44 68 L73 34"/>
</svg>
<div class="d-title">پرداخت با موفقیت ثبت شد</div>
<div class="d-amount" id="done-amount"></div>
<div class="d-meta" id="done-meta"></div>
<div class="d-bar"><span></span></div>
<div class="d-hint">برای بستن لمس کن</div>
</div>
</div>

<div class="container">
<aside class="sidebar">
<button type="button" class="user-box" id="user-box" onclick="go('settings')"></button>
<button class="nav-btn active" onclick="go('dashboard', this)">📊 داشبورد</button>
<button class="nav-btn" onclick="go('consoles', this)">🕹️ کنسول‌ها</button>
<button class="nav-btn" onclick="go('sessions', this)">⏱️ جلسات</button>
<button class="nav-btn" onclick="go('shop', this)">🛒 فروشگاه</button>
<button class="nav-btn" onclick="go('snacks', this)">🍿 خوراکی‌ها</button>
<button class="nav-btn" onclick="go('inventory', this)">📦 انبار</button>
<button class="nav-btn" onclick="go('ledger', this)">📒 حساب دفتری</button>
<button class="nav-btn" onclick="go('history', this)">📜 تاریخچه</button>
<button class="nav-btn" onclick="go('reports', this)">📈 گزارش‌ها</button>
<div class="sidebar-foot">کدنویسی شده توسط طاها <span class="lil-heart">♥</span></div>
</aside>
<div class="main">
<header class="header">
<h1 id="page-title">داشبورد</h1>
<div class="brand"><div class="rgb-text">TECKAF</div><div class="sub2">GAME CENTER</div></div>
<div class="hr">
<button class="btn btn-secondary" onclick="loadAll()">🔄 بروزرسانی</button>
<button class="btn btn-secondary" onclick="logout()">🚪 خروج</button>
</div>
<div class="rgb-line"></div>
</header>
<div class="content">

<section id="dashboard" class="active">
<div class="stats-grid">
<div class="glass stat-card"><div class="stat-label">کل کنسول‌ها</div><div class="stat-value" id="s-total">0</div></div>
<div class="glass stat-card"><div class="stat-label">آزاد</div><div class="stat-value" style="color:var(--success)" id="s-free">0</div></div>
<div class="glass stat-card"><div class="stat-label">مشغول</div><div class="stat-value" style="color:var(--secondary)" id="s-busy">0</div></div>
<div class="glass stat-card"><div class="stat-label">جلسات فعال</div><div class="stat-value" id="s-active">0</div></div>
<div class="glass stat-card"><div class="stat-label">درآمد امروز</div><div class="stat-value" id="s-today">0</div><div class="sub">تومان</div></div>
<div class="glass stat-card"><div class="stat-label">درآمد کل</div><div class="stat-value" id="s-all">0</div><div class="sub">تومان</div></div>
</div>
<div class="glass" style="padding:24px">
<h3 style="margin-bottom:16px">جلسات فعال</h3>
<div id="dash-sessions" class="sub">هیچ جلسه فعالی وجود ندارد</div>
</div>
</section>

<section id="consoles">
<div class="section-head">
<h2 class="section-title" style="margin:0">مدیریت کنسول‌ها</h2>
<button class="btn btn-primary" onclick="openModal('m-console')">+ افزودن کنسول</button>
</div>
<div class="console-grid" id="console-list"></div>
</section>

<section id="sessions">
<h2 class="section-title">جلسات فعال</h2>
<div class="glass" style="padding:10px 24px 24px;overflow-x:auto">
<table>
<thead><tr><th>کنسول</th><th>نوع</th><th>مدت</th><th>باقی‌مانده</th><th>دسته‌ها</th><th>خوراکی (تومان)</th><th>مبلغ کل (تومان)</th><th>عملیات</th></tr></thead>
<tbody id="sessions-body"></tbody>
</table>
</div>
</section>

<section id="shop">
<h2 class="section-title">🛒 فروشگاه</h2>
<div class="shop-layout">
<div class="glass" style="padding:18px">
<div class="form-label">برای افزودن به سبد، روی خوراکی بزن</div>
<div id="shop-menu"></div>
</div>
<div class="glass" style="padding:18px">
<h3 style="margin-bottom:10px">🧺 سبد خرید</h3>
<div id="shop-cart"></div>
<div class="form-group" style="margin-top:14px"><label class="form-label">نام مشتری (اختیاری - برای حساب دفتری الزامی)</label>
<input type="text" id="shop-name" class="form-input" list="cust-list" placeholder="نام مشتری"></div>
<div class="form-label">روش پرداخت</div>
<div class="method-grid">
<button type="button" class="btn btn-secondary method-btn2" data-m="cash" onclick="shopMethod('cash')">💵 نقدی</button>
<button type="button" class="btn btn-secondary method-btn2" data-m="card_to_card" onclick="shopMethod('card_to_card')">💳 کارت به کارت</button>
<button type="button" class="btn btn-secondary method-btn2" data-m="pos" onclick="shopMethod('pos')">🏧 کارتخوان POS</button>
<button type="button" class="btn btn-secondary method-btn2" data-m="ledger" onclick="shopMethod('ledger')">📒 حساب دفتری</button>
</div>
<div style="display:flex;gap:10px;margin-top:16px">
<button type="button" class="btn btn-secondary" style="flex:1" onclick="shopClear()">پاک کردن</button>
<button type="button" class="btn btn-primary" style="flex:2" id="shop-sell-btn" onclick="shopSell()">✅ ثبت فروش</button>
</div>
</div>
</div>
<h3 style="margin-bottom:12px">آخرین فروش‌ها</h3>
<div class="glass" style="padding:10px 24px 24px;overflow-x:auto">
<table>
<thead><tr><th>زمان</th><th>اقلام</th><th>جمع (تومان)</th><th>پرداخت</th><th>ثبت‌کننده</th></tr></thead>
<tbody id="shop-sales-body"></tbody>
</table>
</div>
</section>

<section id="snacks">
<div class="section-head">
<h2 class="section-title" style="margin:0">منوی خوراکی‌ها</h2>
<button class="btn btn-primary" onclick="openSnack(0)">+ افزودن خوراکی</button>
</div>
<div class="glass" style="padding:10px 24px 24px">
<table>
<thead><tr><th>عکس</th><th>نام</th><th>قیمت (تومان)</th><th>عملیات</th></tr></thead>
<tbody id="snacks-body"></tbody>
</table>
</div>
</section>

<section id="inventory">
<h2 class="section-title">📦 انبار — موجودی خوراکی‌ها</h2>
<div class="glass" style="padding:10px 24px 24px;overflow-x:auto">
<table>
<thead><tr><th>عکس</th><th>نام</th><th>موجودی</th><th>عملیات</th></tr></thead>
<tbody id="inventory-body"></tbody>
</table>
</div>
<div class="sub" style="margin-top:14px">«نامحدود» یعنی موجودی این خوراکی پیگیری نمی‌شود و همیشه قابل فروش است.</div>
</section>

<section id="ledger">
<div class="section-head">
<h2 class="section-title" style="margin:0">حساب دفتری</h2>
<button class="btn btn-primary" onclick="addCustomer()">+ مشتری جدید</button>
</div>
<div class="glass stat-card" style="margin-bottom:20px;max-width:300px">
<div class="stat-label">مجموع مطالبات وصول‌نشده</div>
<div class="stat-value neg" id="l-outstanding">0</div><div class="sub">تومان</div>
</div>
<div class="ledg-tabs">
<button type="button" class="btn btn-secondary ledg-tab sel" data-f="all" onclick="ledgTab('all')">همه</button>
<button type="button" class="btn btn-secondary ledg-tab" data-f="debtor" onclick="ledgTab('debtor')">بدهکاران (طلب از مشتری)</button>
<button type="button" class="btn btn-secondary ledg-tab" data-f="creditor" onclick="ledgTab('creditor')">بستانکاران (بدهی ما)</button>
</div>
<div class="glass" style="padding:10px 24px 24px;margin-bottom:24px;overflow-x:auto">
<table>
<thead><tr><th>مشتری</th><th>کل خرید دفتری</th><th>پرداخت‌شده</th><th>وضعیت حساب</th><th>عملیات</th></tr></thead>
<tbody id="customers-body"></tbody>
</table>
</div>
<h3 style="margin-bottom:12px">آخرین پرداخت‌ها</h3>
<div class="glass" style="padding:10px 24px 24px;margin-bottom:24px">
<table>
<thead><tr><th>تاریخ</th><th>مشتری</th><th>مبلغ (تومان)</th><th>روش</th></tr></thead>
<tbody id="settlements-body"></tbody>
</table>
</div>
<h3 style="margin-bottom:12px">تعدیل‌های دستی اخیر</h3>
<div class="glass" style="padding:10px 24px 24px">
<table>
<thead><tr><th>تاریخ</th><th>مشتری</th><th>مبلغ (تومان)</th><th>توضیح</th></tr></thead>
<tbody id="adjustments-body"></tbody>
</table>
</div>
</section>

<section id="history">
<h2 class="section-title">تاریخچه جلسات</h2>
<div class="glass" style="padding:10px 24px 24px;overflow-x:auto">
<table>
<thead><tr><th>کنسول</th><th>نوع</th><th>تاریخ</th><th>مدت</th><th>بازی</th><th>خوراکی</th><th>جمع کل (تومان)</th><th>پرداخت</th><th>ثبت‌کننده</th></tr></thead>
<tbody id="history-body"></tbody>
</table>
</div>
</section>

<section id="reports">
<h2 class="section-title">گزارش‌های مالی</h2>
<div class="glass" style="padding:24px">
<div class="reports-grid">
<div class="report-card"><div class="stat-label">درآمد امروز</div><div class="stat-value" style="color:var(--primary)" id="r-today">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">درآمد هفتگی</div><div class="stat-value" id="r-week">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">درآمد ماهانه</div><div class="stat-value" style="color:var(--secondary)" id="r-month">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">درآمد PS4</div><div class="stat-value" id="r-ps4">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">درآمد PS5</div><div class="stat-value" id="r-ps5">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">فروشگاه امروز</div><div class="stat-value" id="r-shop-today">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">فروشگاه کل</div><div class="stat-value" id="r-shop-all">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">خوراکی امروز (جلسه + فروشگاه)</div><div class="stat-value" id="r-snack-today">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">خوراکی کل</div><div class="stat-value" id="r-snack-all">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">امروز - نقدی</div><div class="stat-value" id="r-m-cash">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">امروز - کارت به کارت</div><div class="stat-value" id="r-m-c2c">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">امروز - کارتخوان POS</div><div class="stat-value" id="r-m-pos">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">امروز - حساب دفتری</div><div class="stat-value" id="r-m-ledger">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">مطالبات وصول‌نشده</div><div class="stat-value neg" id="r-outstanding">0</div><div class="sub">تومان</div></div>
<div class="report-card"><div class="stat-label">تعداد جلسات</div><div class="stat-value" id="r-count">0</div></div>
<div class="report-card"><div class="stat-label">میانگین مدت</div><div class="stat-value" id="r-avg">00:00:00</div></div>
</div>
</div>
</section>

<section id="settings">
<h2 class="section-title">⚙️ تنظیمات</h2>
<div class="settings-grid">
<div class="glass" style="padding:22px">
<h3 style="margin-bottom:14px">👤 پروفایل من</h3>
<div id="prof-av" style="margin-bottom:14px"></div>
<div class="form-group"><label class="form-label">عکس پروفایل</label>
<input type="file" id="prof-file" accept="image/*" class="form-input" onchange="profFile(this)">
<button type="button" class="btn btn-danger btn-sm" style="margin-top:8px" onclick="profRemoveAv()">حذف عکس</button></div>
<div class="form-group"><label class="form-label">نام نمایشی</label>
<input type="text" id="prof-disp" class="form-input" maxlength="40" oninput="drawProfAv()"></div>
<div class="sub" style="margin-bottom:14px">نام کاربری: <b id="prof-user"></b></div>
<button type="button" class="btn btn-primary" style="width:100%" onclick="saveProfile()">💾 ذخیره پروفایل</button>
</div>
<div class="glass" style="padding:22px">
<h3 style="margin-bottom:14px">🔑 تغییر رمز عبور</h3>
<div class="form-group"><label class="form-label">رمز فعلی</label>
<input type="password" id="pw-old" class="form-input" autocomplete="current-password"></div>
<div class="form-group"><label class="form-label">رمز جدید</label>
<input type="password" id="pw-new" class="form-input" autocomplete="new-password"></div>
<div class="form-group"><label class="form-label">تکرار رمز جدید</label>
<input type="password" id="pw-new2" class="form-input" autocomplete="new-password"></div>
<button type="button" class="btn btn-primary" style="width:100%" onclick="changePw()">تغییر رمز</button>
</div>
</div>

<div id="acc-admin" style="display:none">
<div class="glass" style="padding:22px;margin-bottom:22px">
<h3 style="margin-bottom:14px">👥 حساب‌های کاربری</h3>
<div style="overflow-x:auto">
<table>
<thead><tr><th>کاربر</th><th>نام نمایشی</th><th>دسترسی</th><th>عملیات</th></tr></thead>
<tbody id="users-body"></tbody>
</table>
</div>
</div>
<div class="glass" style="padding:22px;margin-bottom:22px">
<h3 style="margin-bottom:14px">➕ ساخت حساب جدید</h3>
<div class="settings-grid" style="margin-bottom:0">
<div class="form-group"><label class="form-label">نام کاربری (۳ تا ۳۰ حرف، بدون فاصله)</label>
<input type="text" id="nu-user" class="form-input" autocapitalize="none" autocomplete="off"></div>
<div class="form-group"><label class="form-label">نام نمایشی</label>
<input type="text" id="nu-disp" class="form-input" maxlength="40"></div>
<div class="form-group"><label class="form-label">رمز عبور (حداقل ۴ کاراکتر)</label>
<input type="password" id="nu-pass" class="form-input" autocomplete="new-password"></div>
</div>
<label style="display:flex;align-items:center;gap:8px;margin:6px 0 14px;font-size:13px">
<input type="checkbox" id="nu-admin"> دسترسی مدیر (ساخت و حذف حساب‌ها)</label>
<button type="button" class="btn btn-primary" onclick="addUser()">ساخت حساب</button>
</div>
</div>

<button type="button" class="btn btn-danger" style="padding:12px 26px" onclick="logout()">🚪 خروج از حساب</button>
</section>

</div>
</div>
</div>

<div class="modal" id="m-console">
<div class="modal-content">
<h2 class="modal-header">افزودن کنسول جدید</h2>
<div class="form-group"><label class="form-label">نام کنسول</label>
<input type="text" id="c-name" class="form-input" placeholder="مثال: کنسول 1"></div>
<div class="form-group"><label class="form-label">نوع کنسول</label>
<select id="c-type" class="form-select"><option value="PS4">PS4</option><option value="PS5">PS5</option></select></div>
<div class="form-group"><label class="form-label">قیمت ساعتی (تومان / ساعت) - برای هر دسته</label>
<input type="number" id="c-rate" class="form-input" min="0" placeholder="مثال: 30000"></div>
<div style="display:flex;gap:12px;margin-top:22px">
<button class="btn btn-secondary" style="flex:1" onclick="closeModal('m-console')">انصراف</button>
<button class="btn btn-primary" style="flex:1" onclick="addConsole()">افزودن</button>
</div>
</div>
</div>

<div class="modal" id="m-start">
<div class="modal-content">
<h2 class="modal-header" id="stt-title">شروع جلسه</h2>

<div class="form-label" style="text-align:center">تعداد دسته</div>
<div class="stepper">
<button class="btn btn-secondary" onclick="stN(-1)">−</button>
<div class="num" id="stt-n">1</div>
<button class="btn btn-secondary" onclick="stN(1)">+</button>
</div>

<div class="form-group" style="margin-top:16px">
<label class="form-label">قیمت ساعتی هر دسته (تومان / ساعت)</label>
<input type="number" id="stt-rate" class="form-input" min="0" oninput="renderStart()">
</div>

<div class="form-label">مدت زمان (اختیاری)</div>
<div class="chips">
<button class="btn btn-secondary chip" onclick="stChip(0)">♾️ بدون محدودیت</button>
<button class="btn btn-secondary chip" onclick="stChip(15)">۱۵ دقیقه</button>
<button class="btn btn-secondary chip" onclick="stChip(30)">۳۰ دقیقه</button>
<button class="btn btn-secondary chip" onclick="stChip(60)">۱ ساعت</button>
<button class="btn btn-secondary chip" onclick="stChip(90)">۱:۳۰</button>
<button class="btn btn-secondary chip" onclick="stChip(120)">۲ ساعت</button>
</div>
<div class="dur-row">
<div><label class="form-label">ساعت</label>
<input type="number" id="stt-h" class="form-input" min="0" max="24" placeholder="0" oninput="renderStart()"></div>
<div><label class="form-label">دقیقه</label>
<input type="number" id="stt-m" class="form-input" min="0" max="59" placeholder="0" oninput="renderStart()"></div>
</div>
<div class="est" id="stt-est"></div>

<div style="display:flex;gap:12px;margin-top:22px">
<button class="btn btn-secondary" style="flex:1" onclick="closeModal('m-start')">انصراف</button>
<button class="btn btn-primary" style="flex:1" onclick="confirmStart()">▶️ اجرا</button>
</div>
</div>
</div>

<div class="modal" id="m-items">
<div class="modal-content">
<h2 class="modal-header" id="items-title">خوراکی‌ها</h2>
<div id="items-menu"></div>
<div class="form-label">سفارش‌های این جلسه</div>
<div id="items-list"></div>
<div style="margin-top:20px">
<button class="btn btn-secondary" style="width:100%" onclick="closeItems()">بستن</button>
</div>
</div>
</div>

<div class="modal" id="m-pay">
<div class="modal-content">
<h2 class="modal-header" id="pay-title">پایان جلسه</h2>
<div id="pay-bill"></div>

<div class="form-label" style="margin-top:18px">🍿 خوراکی برداشته؟ (اگر برداشته از منوی زیر اضافه کن)</div>
<div id="pay-snack-menu"></div>

<div class="form-group" style="margin-top:6px">
<label class="form-label">نام مشتری (اختیاری - برای حساب دفتری الزامی)</label>
<input type="text" id="p-name" class="form-input" list="cust-list" placeholder="نام مشتری">
<datalist id="cust-list"></datalist>
</div>

<div class="form-label">روش پرداخت</div>
<div class="method-grid">
<button class="btn btn-secondary method-btn" data-m="cash" onclick="pickMethod('cash')">💵 نقدی</button>
<button class="btn btn-secondary method-btn" data-m="card_to_card" onclick="pickMethod('card_to_card')">💳 کارت به کارت</button>
<button class="btn btn-secondary method-btn" data-m="pos" onclick="pickMethod('pos')">🏧 کارتخوان POS</button>
<button class="btn btn-secondary method-btn" data-m="ledger" onclick="pickMethod('ledger')">📒 حساب دفتری</button>
</div>

<div style="display:flex;gap:12px;margin-top:22px">
<button class="btn btn-secondary" style="flex:1" onclick="cancelPay()">انصراف (ادامه جلسه)</button>
<button class="btn btn-primary" style="flex:1" onclick="confirmPay()">✅ تایید و ثبت</button>
</div>
</div>
</div>

<div class="modal" id="m-snack">
<div class="modal-content">
<h2 class="modal-header" id="snack-title">افزودن خوراکی</h2>
<div class="form-group"><label class="form-label">نام</label>
<input type="text" id="sn-name" class="form-input" placeholder="مثال: نوشابه"></div>
<div class="form-group"><label class="form-label">قیمت (تومان)</label>
<input type="number" id="sn-price" class="form-input" min="0"></div>
<div class="form-group"><label class="form-label">عکس (اختیاری)</label>
<input type="file" id="sn-file" accept="image/*" class="form-input" onchange="snackFileChosen(this)">
<img id="sn-preview" class="img-preview">
<div><button class="btn btn-danger btn-sm" id="sn-remove-img" style="display:none;margin-top:8px" onclick="removeSnackImg()">حذف عکس</button></div>
</div>
<div style="display:flex;gap:12px;margin-top:22px">
<button class="btn btn-secondary" style="flex:1" onclick="closeModal('m-snack')">انصراف</button>
<button class="btn btn-primary" style="flex:1" onclick="saveSnack()">ذخیره</button>
</div>
</div>
</div>

<div class="modal" id="m-settle">
<div class="modal-content">
<h2 class="modal-header" id="settle-title">ثبت پرداخت</h2>
<div class="form-group"><label class="form-label">مبلغ (تومان)</label>
<input type="number" id="st-amount" class="form-input" min="1"></div>
<div class="form-group"><label class="form-label">روش پرداخت</label>
<select id="st-method" class="form-select">
<option value="cash">نقدی</option>
<option value="card_to_card">کارت به کارت</option><option value="pos">کارتخوان POS</option></select></div>
<div style="display:flex;gap:12px;margin-top:22px">
<button class="btn btn-secondary" style="flex:1" onclick="closeModal('m-settle')">انصراف</button>
<button class="btn btn-primary" style="flex:1" onclick="saveSettle()">ثبت</button>
</div>
</div>
</div>

<div class="modal" id="m-adjust">
<div class="modal-content">
<h2 class="modal-header" id="adj-title">تعدیل حساب</h2>
<div class="form-group"><label class="form-label">نوع تعدیل</label>
<div style="display:flex;gap:8px;flex-wrap:wrap">
<button type="button" class="btn btn-secondary method-btn2" data-s="1" onclick="adjSign(1)">➕ بدهکار کردن مشتری</button>
<button type="button" class="btn btn-secondary method-btn2" data-s="-1" onclick="adjSign(-1)">➖ بستانکار کردن مشتری</button>
</div></div>
<div class="form-group"><label class="form-label">مبلغ (تومان)</label>
<input type="number" id="adj-amount" class="form-input" min="1"></div>
<div class="form-group"><label class="form-label">توضیح (اختیاری)</label>
<input type="text" id="adj-note" class="form-input" placeholder="علت تعدیل"></div>
<div style="display:flex;gap:12px;margin-top:22px">
<button class="btn btn-secondary" style="flex:1" onclick="closeModal('m-adjust')">انصراف</button>
<button class="btn btn-primary" style="flex:1" onclick="saveAdjust()">ثبت</button>
</div>
</div>
</div>

<div class="modal" id="m-pw">
<div class="modal-content">
<h2 class="modal-header" id="pw-title">رمز جدید</h2>
<div class="form-group"><label class="form-label">رمز جدید (حداقل ۴ کاراکتر)</label>
<input type="password" id="pw-reset" class="form-input" autocomplete="new-password"></div>
<div style="display:flex;gap:12px;margin-top:22px">
<button class="btn btn-secondary" style="flex:1" onclick="closeModal('m-pw')">انصراف</button>
<button class="btn btn-primary" style="flex:1" onclick="saveUserPw()">ذخیره</button>
</div>
</div>
</div>

<div class="saver" id="saver">
<div class="sv-stage">
<div class="sv-orb a"></div><div class="sv-orb b"></div><div class="sv-orb c"></div>
<div class="sv-hint">برای روشن‌تر شدن موس را حرکت بده · برای رفتن به داشبورد دو بار کلیک کن</div>
<div class="sv-clock">
<div class="sv-time"><span id="sv-hm">۰۰:۰۰</span><small id="sv-s">۰۰</small></div>
<div class="sv-date" id="sv-date"></div>
</div>
<div class="sv-gta">
<div class="g-logo">GTA VI</div>
<div class="g-cells" id="sv-gta-cells">
<div class="g-cell"><div class="g-num" id="g-d">۰۰</div><div class="g-lbl">روز</div></div>
<div class="g-cell"><div class="g-num" id="g-h">۰۰</div><div class="g-lbl">ساعت</div></div>
<div class="g-cell"><div class="g-num" id="g-m">۰۰</div><div class="g-lbl">دقیقه</div></div>
<div class="g-cell"><div class="g-num" id="g-s">۰۰</div><div class="g-lbl">ثانیه</div></div>
</div>
<div class="g-out" id="sv-gta-out">🌴 منتشر شد! 🎮</div>
</div>
</div>
<div class="sv-foot">کدنویسی شده توسط طاها <span class="lil-heart">♥</span></div>
</div>

<script>
const $ = id => document.getElementById(id);
function chk(r) {
  if (r.status === 401) { onUnauth(); throw new Error('unauth'); }
  return r.json();
}
const API = p => fetch(p).then(chk);
const POST = (p, body) => fetch(p, {method:'POST',
  headers:{'Content-Type':'application/json'}, body: JSON.stringify(body || {})}).then(chk);
const rawPost = (p, body) => fetch(p, {method:'POST',
  headers:{'Content-Type':'application/json'}, body: JSON.stringify(body || {})}).then(r => r.json());
const fa = n => Math.round(n || 0).toLocaleString('fa-IR');
const esc = s => String(s == null ? "" : s).replace(/&/g,'&amp;').replace(/</g,'&lt;')
  .replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
const fmtDur = sec => {
  sec = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const p = n => String(n).padStart(2, '0');
  return p(h) + ':' + p(m) + ':' + p(s);
};
const PAY = {cash:'نقدی', card_to_card:'کارت به کارت', pos:'کارتخوان POS', ledger:'حساب دفتری', unknown:'نامشخص'};
const titles = {dashboard:'داشبورد',consoles:'مدیریت کنسول‌ها',sessions:'جلسات فعال',shop:'فروشگاه',snacks:'خوراکی‌ها',
inventory:'انبار',ledger:'حساب دفتری',history:'تاریخچه',reports:'گزارش‌ها',settings:'تنظیمات'};

let ME = null, SETUP = false, LOGGING = false;
let CONSOLES = [], SESSIONS = [], SNACKS = [], CUSTOMERS = [], USERS = [];
let ITEMS_SID = null, PAY_SID = null, PAY_METHOD = null, EDIT_SNACK = 0, SETTLE_CID = null;
let SNACK_IMG = null, PROF_AVATAR = null, PW_UID = null;
let START_CID = null, ST_N = 1;
let ALARM_SID = null, ACKED = {}, AC = null, LAST_BEEP = 0;
let LAST_CSIG = null, LAST_SSIG = null, DONE_TIMER = null, WELCOME_TIMER = null;
let CART = {}, SHOP_METHOD = null, SELLING = false;
let LEDGER_FILTER = 'all', ADJ_CID = null, ADJ_SIGN = 1, REC_SELECTED = null, REC_KEY = null;
let ACC_SEL = null, ACC_LIST = [], HAS_ACCOUNTS = false, ACC_CURSOR = -1;
let BOOT_WAVES = null, ACC_WAVES = null, WELCOME_WAVES = null;
let loadSeq = 0;

function setHtml(id, html) {
  const e = $(id);
  if (e._h !== html) { e._h = html; e.innerHTML = html; }
}

function avatarHtml(u, cls) {
  const c = 'av' + (cls ? ' ' + cls : '');
  if (u.avatar) return '<img class="' + c + '" src="' + esc(u.avatar) + '">';
  const n = String(u.display_name || u.username || '?').trim();
  return '<div class="' + c + '">' + esc(n.charAt(0).toUpperCase()) + '</div>';
}

function go(id, btn) {
  document.querySelectorAll('section').forEach(s => s.classList.remove('active'));
  $(id).classList.add('active');
  $('page-title').textContent = titles[id];
  document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  $('user-box').classList.toggle('on', id === 'settings');
  if (id === 'settings') { renderProfile(); loadUsers(); }
  const c = document.querySelector('.content');
  if (c) c.scrollTop = 0;
}

function notify(msg, isError) {
  const d = document.createElement('div');
  d.className = 'alert' + (isError ? ' error' : '');
  d.textContent = (isError ? '✗ ' : '✓ ') + msg;
  $('alerts').appendChild(d);
  setTimeout(() => d.remove(), 3000);
}

function openModal(id) { $(id).classList.add('active'); }
function closeModal(id) { $(id).classList.remove('active'); }
function sleepMs(ms) { return new Promise(r => setTimeout(r, ms)); }

function setIdlePill(on) {
  $('idle-pill').classList.toggle('show', !!on && !!ME);
}

function setLoginMode(setup) {
  SETUP = setup;
  $('l-title').textContent = setup ? 'ساخت حساب مدیر' : 'ورود به حساب';
  $('l-btn').textContent = setup ? 'ساخت حساب و ورود' : 'ورود';
  ['l-disp-g', 'l-pass2-g', 'l-setup-note'].forEach(id => $(id).style.display = setup ? 'block' : 'none');
  $('l-err').textContent = '';
}

/* ---------- موتور ذرات موجی PS5 (گلوله‌های سفید) ---------- */
function ps5Waves(canvas, opts) {
  const ctx = (canvas && canvas.getContext) ? canvas.getContext('2d') : null;
  if (!ctx) return {start: function(){}, stop: function(){}, burst: function(){}};
  const DPR = Math.max(1, Math.min(window.devicePixelRatio || 1, 2));
  const o = {
    speed: opts && opts.speed ? opts.speed : 1,
    alpha: opts && opts.alpha != null ? opts.alpha : 1,
    bands: opts && opts.bands ? opts.bands : 3,
    dust: opts && opts.dust != null ? opts.dust : 26
  };
  let W = 0, H = 0, raf = 0, running = false, t0 = 0, lastT = 0, burstT = -1;
  let bands = [], dust = [];
  const sprite = document.createElement('canvas');
  sprite.width = sprite.height = 64;
  (function () {
    const c = sprite.getContext('2d');
    const g = c.createRadialGradient(32, 32, 0, 32, 32, 32);
    g.addColorStop(0, 'rgba(255,255,255,1)');
    g.addColorStop(.22, 'rgba(235,243,255,.95)');
    g.addColorStop(.55, 'rgba(150,190,255,.30)');
    g.addColorStop(1, 'rgba(80,130,255,0)');
    c.fillStyle = g;
    c.beginPath(); c.arc(32, 32, 32, 0, 6.2832); c.fill();
  })();

  function build() {
    bands = [];
    const defs = [
      {y: .44, amp: Math.max(26, H * .07),  len: Math.max(240, W * .30), n: 120, s: 34, a: .95, w: 2.0},
      {y: .57, amp: Math.max(36, H * .10),  len: Math.max(320, W * .42), n: 150, s: 24, a: .55, w: 1.5},
      {y: .30, amp: Math.max(22, H * .055), len: Math.max(280, W * .36), n: 100, s: 46, a: .42, w: 1.3}
    ];
    for (let b = 0; b < o.bands && b < defs.length; b++) {
      const d = defs[b], ps = [];
      for (let i = 0; i < d.n; i++) {
        ps.push({x: Math.random() * (W + 280) - 140,
          off: (Math.random() - .5) * d.amp * .9,
          z: .4 + Math.random() * .85,
          ph: Math.random() * 6.2832});
      }
      bands.push({d: d, ps: ps, pulse: Math.random() * (W + 500) - 100});
    }
    dust = [];
    for (let i = 0; i < o.dust; i++) {
      dust.push({x: Math.random() * W, y: Math.random() * H,
        r: .5 + Math.random() * 1.3, vy: 3 + Math.random() * 8,
        vx: (Math.random() - .5) * 5, a: .1 + Math.random() * .28, ph: Math.random() * 6.2832});
    }
  }

  function resize() {
    W = canvas.clientWidth || window.innerWidth;
    H = canvas.clientHeight || window.innerHeight;
    canvas.width = Math.max(1, Math.round(W * DPR));
    canvas.height = Math.max(1, Math.round(H * DPR));
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    build();
  }

  function dot(x, y, s, a) {
    if (a <= .004 || s <= 0) return;
    ctx.globalAlpha = a > 1 ? 1 : a;
    ctx.drawImage(sprite, x - s, y - s, s * 2, s * 2);
    ctx.globalAlpha = 1;
  }

  function frame(now) {
    if (!running) return;
    raf = requestAnimationFrame(frame);
    if (!lastT) lastT = now;
    const t = (now - t0) / 1000;
    let dt = (now - lastT) / 1000; lastT = now;
    if (dt > .08) dt = .08;
    if (burstT >= 0) { burstT += dt; if (burstT > 1.4) burstT = 1.4; }
    const boom = burstT < 0 ? 0 : Math.max(0, 1 - burstT / 1.1);
    const spd = o.speed * (1 + boom * 2.6);
    const fade = Math.min(1, t / 1.3) * o.alpha;
    ctx.clearRect(0, 0, W, H);
    ctx.globalCompositeOperation = 'lighter';
    for (let i = 0; i < dust.length; i++) {
      const d = dust[i];
      d.y -= d.vy * dt * spd; d.x += d.vx * dt * spd;
      if (d.y < -8) { d.y = H + 8; d.x = Math.random() * W; }
      if (d.x < -8) d.x = W + 8; else if (d.x > W + 8) d.x = -8;
      dot(d.x, d.y, d.r * 2.4, d.a * fade * (.55 + .45 * Math.sin(t * 1.8 + d.ph)));
    }
    for (let b = 0; b < bands.length; b++) {
      const band = bands[b], d = band.d;
      const breathe = .55 + .45 * Math.sin(t * .42 + b * 2.1);
      const amp = d.amp * breathe * (1 + boom * .5);
      band.pulse -= W * .34 * dt * spd;
      if (band.pulse < -W * .22) band.pulse = W * (1.08 + Math.random() * .35);
      for (let i = 0; i < band.ps.length; i++) {
        const p = band.ps[i];
        p.x -= d.s * spd * p.z * dt;
        if (p.x < -150) p.x = W + 150;
        const y1 = H * d.y + Math.sin(p.x / d.len + p.ph + t * .55) * amp * p.z + p.off;
        const dx = (p.x - band.pulse) / (W * .11);
        const comet = Math.exp(-dx * dx);
        const sz = d.w * p.z * (1 + comet * 1.7) * 3.1;
        dot(p.x, y1, sz, d.a * fade * (.42 + .58 * p.z) * (.5 + comet));
        if (comet > .3) {
          const y2 = H * d.y + Math.sin((p.x + 16) / d.len + p.ph + t * .55) * amp * p.z + p.off;
          ctx.globalAlpha = Math.min(.55, comet * .6) * fade;
          ctx.drawImage(sprite, p.x - sz * 2.2, (y1 + y2) / 2 - sz * .45, sz * 4.4, sz * .9);
          ctx.globalAlpha = 1;
        }
      }
    }
    ctx.globalCompositeOperation = 'source-over';
  }

  function onRz() { if (running) resize(); }

  return {
    start: function () {
      if (running) return;
      running = true; t0 = performance.now(); lastT = 0; burstT = -1;
      resize();
      window.addEventListener('resize', onRz);
      raf = requestAnimationFrame(frame);
    },
    stop: function () {
      if (!running) return;
      running = false;
      cancelAnimationFrame(raf);
      window.removeEventListener('resize', onRz);
      try { ctx.clearRect(0, 0, W, H); } catch (e) {}
    },
    burst: function () { burstT = 0; }
  };
}

/* ---------- صداهای کوچک (تیک و زنگ ورود) ---------- */
function accTick(f) {
  try {
    const A = window.AudioContext || window.webkitAudioContext;
    if (!A) return;
    if (!AC) AC = new A();
    if (AC.state === 'suspended') AC.resume();
    const o = AC.createOscillator(), g = AC.createGain();
    o.type = 'sine';
    o.frequency.setValueAtTime(f || 740, AC.currentTime);
    o.frequency.exponentialRampToValueAtTime((f || 740) * .82, AC.currentTime + .13);
    g.gain.setValueAtTime(.0001, AC.currentTime);
    g.gain.exponentialRampToValueAtTime(.055, AC.currentTime + .018);
    g.gain.exponentialRampToValueAtTime(.0001, AC.currentTime + .16);
    o.connect(g); g.connect(AC.destination);
    o.start(); o.stop(AC.currentTime + .18);
  } catch (e) {}
}

function ps5Chime() {
  try {
    const A = window.AudioContext || window.webkitAudioContext;
    if (!A) return;
    if (!AC) AC = new A();
    if (AC.state === 'suspended') AC.resume();
    [[659.25, 0], [987.77, .13], [1318.5, .26]].forEach(function (nt) {
      const st = AC.currentTime + nt[1];
      const o = AC.createOscillator(), g = AC.createGain();
      o.type = 'sine'; o.frequency.value = nt[0];
      g.gain.setValueAtTime(.0001, st);
      g.gain.exponentialRampToValueAtTime(.085, st + .04);
      g.gain.exponentialRampToValueAtTime(.0001, st + .9);
      o.connect(g); g.connect(AC.destination);
      o.start(st); o.stop(st + .95);
    });
  } catch (e) {}
}

/* ---------- لودینگ استارت + انتخاب حساب (سبک PS5) ---------- */
function showLoginForm() {
  $('accsel').classList.remove('active');
  if (ACC_WAVES) { ACC_WAVES.stop(); ACC_WAVES = null; }
  $('l-back').style.display = (HAS_ACCOUNTS && !SETUP) ? 'inline-block' : 'none';
  $('login').classList.add('active');
}

async function bootStart() {
  const fill = $('boot-fill'), status = $('boot-status');
  BOOT_WAVES = ps5Waves($('boot-cv'), {speed: 1.15, alpha: 1, bands: 3, dust: 30});
  BOOT_WAVES.start();
  const bar = (async () => {
    const steps = [[46, 1500, 'در حال روشن شدن…'], [74, 1350, 'آماده‌سازی حساب‌ها…'],
      [86, 360, 'اتصال برقرار شد'], [100, 520, 'خوش آمدید']];
    for (const st of steps) {
      status.textContent = st[2];
      fill.style.transition = 'width ' + st[1] + 'ms cubic-bezier(.3,.6,.3,1)';
      fill.style.width = st[0] + '%';
      await sleepMs(st[1] + 80);
    }
  })();
  let me = null, needs = false, accounts = [];
  try {
    const r = await (await fetch('/api/auth/me')).json();
    me = r.user; needs = !!r.needs_setup;
  } catch (e) {}
  if (!me && !needs) {
    try { accounts = await (await fetch('/api/auth/accounts')).json(); } catch (e) {}
  }
  await bar;
  await sleepMs(200);
  if (BOOT_WAVES) BOOT_WAVES.burst();
  await sleepMs(400);
  flashGo();
  $('boot').classList.add('hide');
  setTimeout(() => {
    if (BOOT_WAVES) { BOOT_WAVES.stop(); BOOT_WAVES = null; }
    try { $('boot').style.display = 'none'; } catch (e) {}
  }, 1000);
  if (me) { enterApp(me, false); return; }
  if (needs) { setLoginMode(true); showLoginForm(); return; }
  HAS_ACCOUNTS = accounts.length > 0;
  if (!HAS_ACCOUNTS) { setLoginMode(false); showLoginForm(); return; }
  openAccountSelect(accounts);
}

function openAccountSelect(accounts) {
  ACC_LIST = accounts;
  HAS_ACCOUNTS = accounts.length > 0;
  ACC_CURSOR = -1;
  $('login').classList.remove('active');
  ACC_SEL = null;
  $('acc-row').innerHTML = accounts.map(u => `
    <div class="acc-card" onclick="accChoose('${esc(u.username)}', this)">
      ${avatarHtml(u)}
      <div class="acc-name">${esc(u.display_name)}</div>
      <div class="acc-user" dir="ltr">@${esc(u.username)}</div>
    </div>`).join('') + `
    <div class="acc-card" onclick="manualLogin()">
      <div class="av acc-plus">＋</div>
      <div class="acc-name">ورود دستی</div>
      <div class="acc-user">با نام کاربری</div>
    </div>`;
  accShowRow();
  $('accsel').classList.add('active');
  if (!ACC_WAVES) ACC_WAVES = ps5Waves($('acc-cv'), {speed: .55, alpha: .5, bands: 2, dust: 16});
  ACC_WAVES.start();
}

async function showAccountSelect() {
  $('login').classList.remove('active');
  let accounts = ACC_LIST;
  if (!accounts.length) {
    try { accounts = await (await fetch('/api/auth/accounts')).json(); } catch (e) { accounts = []; }
  }
  if (!accounts.length) {
    let needs = false;
    try { needs = !!((await (await fetch('/api/auth/me')).json()).needs_setup); } catch (e) {}
    setLoginMode(needs);
    showLoginForm();
    return;
  }
  openAccountSelect(accounts);
}

function accShowRow() {
  const w = $('acc-row-wrap');
  w.style.display = 'none'; void w.offsetWidth; w.style.display = 'block';
  $('accsel-pass').style.display = 'none';
  $('acc-hint').style.display = 'block';
}

function accChoose(u, el) {
  ACC_SEL = u;
  ACC_CURSOR = Array.prototype.indexOf.call(document.querySelectorAll('#acc-row .acc-card'), el);
  accTick(880);
  $('acc-hint').style.display = 'none';
  document.querySelectorAll('#acc-row .acc-card').forEach(c => c.classList.remove('sel'));
  el.classList.add('sel');
  setTimeout(() => {
    const a = ACC_LIST.find(x => x.username === u) || {};
    $('ap-av').innerHTML = avatarHtml(a, 'big');
    $('ap-name').textContent = a.display_name || u;
    $('ap-user').textContent = '@' + u;
    $('acc-row-wrap').style.display = 'none';
    $('ap-pass').value = '';
    $('ap-err').textContent = '';
    $('accsel-pass').style.display = 'block';
    setTimeout(() => { try { $('ap-pass').focus(); } catch (e) {} }, 80);
  }, 240);
}

function accBack() {
  ACC_SEL = null;
  $('ap-err').textContent = '';
  accShowRow();
}

function manualLogin() {
  accTick(520);
  setLoginMode(false);
  showLoginForm();
}

function backToAccSel() {
  if (HAS_ACCOUNTS) showAccountSelect();
}

/* ---------- ناوبری کیبورد انتخاب حساب (سبک PS5) ---------- */
function accMove(dir) {
  const cards = document.querySelectorAll('#acc-row .acc-card');
  if (!cards.length) return;
  ACC_CURSOR = ACC_CURSOR < 0 ? (dir > 0 ? 0 : cards.length - 1)
    : (ACC_CURSOR + dir + cards.length) % cards.length;
  cards.forEach((c, i) => c.classList.toggle('sel', i === ACC_CURSOR));
  accTick(620 + ACC_CURSOR * 16);
}

document.addEventListener('keydown', e => {
  if (!$('accsel').classList.contains('active')) return;
  if ($('accsel-pass').style.display !== 'none') return;
  if (e.key === 'ArrowLeft' || e.key === 'ArrowDown') { e.preventDefault(); accMove(1); }
  else if (e.key === 'ArrowRight' || e.key === 'ArrowUp') { e.preventDefault(); accMove(-1); }
  else if (e.key === 'Enter') {
    const cards = document.querySelectorAll('#acc-row .acc-card');
    if (ACC_CURSOR < 0 || !cards[ACC_CURSOR]) { ACC_CURSOR = 0; if (cards[0]) cards[0].classList.add('sel'); accTick(620); return; }
    cards[ACC_CURSOR].click();
  }
});

async function accLogin() {
  if (LOGGING) return;
  const p = $('ap-pass').value;
  if (!ACC_SEL) { accBack(); return; }
  if (!p) { $('ap-err').textContent = 'رمز عبور را وارد کن'; return; }
  LOGGING = true;
  $('ap-btn').disabled = true;
  try {
    const r = await rawPost('/api/auth/login', {username: ACC_SEL, password: p});
    if (!r.success) {
      $('ap-err').textContent = r.error || 'خطا';
      const ip = $('ap-pass');
      ip.classList.remove('shake'); void ip.offsetWidth; ip.classList.add('shake');
      return;
    }
    $('ap-err').textContent = '';
    $('ap-pass').value = '';
    enterApp(r.user, true);
  } catch (e) {
    $('ap-err').textContent = 'ارتباط با برنامه برقرار نشد';
  } finally {
    LOGGING = false;
    $('ap-btn').disabled = false;
  }
}

function flashGo() {
  const f = $('flash');
  f.style.transition = 'opacity .22s ease';
  f.style.opacity = '.92';
  setTimeout(() => { f.style.transition = 'opacity .95s ease'; f.style.opacity = '0'; }, 230);
}

function onUnauth() {
  if ($('boot') && !$('boot').classList.contains('hide')) return;
  if (!ME && ($('login').classList.contains('active') || $('accsel').classList.contains('active'))) return;
  ME = null; SESSIONS = [];
  setIdlePill(false);
  showAccountSelect();
}

function loginErr(m) { $('l-err').textContent = m; }

async function doLogin() {
  if (LOGGING) return;
  const u = $('l-user').value.trim(), p = $('l-pass').value;
  if (!u || !p) return loginErr('نام کاربری و رمز عبور را وارد کن');
  LOGGING = true;
  $('l-btn').disabled = true;
  try {
    let r;
    if (SETUP) {
      if (p !== $('l-pass2').value) { loginErr('تکرار رمز عبور یکسان نیست'); return; }
      r = await rawPost('/api/auth/setup', {username: u, password: p, display_name: $('l-disp').value.trim()});
    } else {
      r = await rawPost('/api/auth/login', {username: u, password: p});
    }
    if (!r.success) { loginErr(r.error || 'خطا'); return; }
    ['l-user', 'l-pass', 'l-pass2', 'l-disp'].forEach(id => $(id).value = '');
    loginErr('');
    enterApp(r.user, true);
  } catch (e) {
    loginErr('ارتباط با برنامه برقرار نشد');
  } finally {
    LOGGING = false;
    $('l-btn').disabled = false;
  }
}

function enterApp(user, welcome) {
  ME = user;
  $('login').classList.remove('active');
  $('accsel').classList.remove('active');
  if (ACC_WAVES) { ACC_WAVES.stop(); ACC_WAVES = null; }
  LAST_CSIG = null; LAST_SSIG = null;
  renderUserBox();
  setIdlePill(true);
  $('acc-admin').style.display = ME.is_admin ? 'block' : 'none';
  go('dashboard', document.querySelector('.nav-btn'));
  loadSnacks();
  loadAll();
  const c = document.querySelector('.container');
  c.classList.remove('app-in'); void c.offsetWidth; c.classList.add('app-in');
  if (welcome) { flashGo(); ps5Chime(); showWelcome(); }
}

async function logout() {
  if (PAY_SID) { try { await POST('/api/sessions/' + PAY_SID + '/resume'); } catch (e) {} }
  try { await rawPost('/api/auth/logout'); } catch (e) {}
  ME = null; SESSIONS = []; CONSOLES = []; CUSTOMERS = []; USERS = [];
  ITEMS_SID = null; PAY_SID = null; CART = {}; SHOP_METHOD = null;
  setIdlePill(false);
  ['m-console', 'm-start', 'm-items', 'm-pay', 'm-snack', 'm-settle', 'm-pw', 'm-adjust', 'm-recover'].forEach(closeModal);
  closeDone(); closeWelcome();
  showAccountSelect();
}

function renderUserBox() {
  if (!ME) return;
  $('user-box').innerHTML = avatarHtml(ME)
    + '<div style="min-width:0"><div class="ub-name">' + esc(ME.display_name) + '</div>'
    + '<div class="ub-role">' + (ME.is_admin ? 'مدیر' : 'کاربر') + ' · تنظیمات</div></div>';
}

/* ---------- بازیابی ورود: End ×۵ (کامپیوتر) یا ﷼ ×۳ (گوشی) ---------- */
(function () {
  let endCount = 0, endTimer = null;
  document.addEventListener('keydown', e => {
    if (e.key !== 'End') return;
    endCount++;
    clearTimeout(endTimer);
    endTimer = setTimeout(() => { endCount = 0; }, 2500);
    if (endCount >= 5) { endCount = 0; openRecover(); }
  }, true);

  let rialCount = 0, rialTimer = null;
  document.addEventListener('input', e => {
    let ch = e.data;
    if (!ch && e.target && typeof e.target.value === 'string') ch = e.target.value.slice(-1);
    if (ch !== '﷼') return;
    rialCount++;
    clearTimeout(rialTimer);
    rialTimer = setTimeout(() => { rialCount = 0; }, 2500);
    if (rialCount >= 3) { rialCount = 0; openRecover(); }
  }, true);
})();

async function openRecover() {
  REC_SELECTED = null;
  REC_KEY = null;
  $('rec-key').value = '';
  $('rec-err').textContent = '';
  $('rec-step-key').style.display = 'block';
  $('rec-step-reset').style.display = 'none';
  openModal('m-recover');
  setTimeout(() => { try { $('rec-key').focus(); } catch (e) {} }, 80);
}
async function recCheckKey() {
  const k = $('rec-key').value;
  if (!k) { $('rec-err').textContent = 'کلید را وارد کن'; return; }
  $('rec-err').textContent = '';
  const r = await rawPost('/api/auth/recover/verify', {key: k});
  if (!r.success) {
    $('rec-err').textContent = r.error || 'کلید بازیابی اشتباه است';
    $('rec-key').classList.remove('shake'); void $('rec-key').offsetWidth; $('rec-key').classList.add('shake');
    return;
  }
  REC_KEY = k;
  let accounts = [];
  try { accounts = await (await fetch('/api/auth/accounts')).json(); } catch (e) {}
  REC_SELECTED = null;
  $('rec-list').innerHTML = accounts.length ? accounts.map(u => `
    <div class="acc-pick" data-u="${esc(u.username)}" onclick="recPick('${esc(u.username)}', this)">
      ${avatarHtml(u, 'sm')}
      <div><b dir="ltr">${esc(u.username)}</b><div class="sub">${esc(u.display_name)}${u.is_admin ? ' · مدیر' : ''}</div></div>
    </div>`).join("") : '<div class="empty">هیچ حسابی ثبت نشده است</div>';
  $('rec-newpass').value = '';
  $('rec-err2').textContent = '';
  $('rec-step-key').style.display = 'none';
  $('rec-step-reset').style.display = 'block';
}
function recBackToKey() {
  REC_KEY = null;
  REC_SELECTED = null;
  $('rec-step-reset').style.display = 'none';
  $('rec-step-key').style.display = 'block';
  $('rec-key').value = '';
  $('rec-err').textContent = '';
  setTimeout(() => { try { $('rec-key').focus(); } catch (e) {} }, 60);
}
function recPick(u, el) {
  REC_SELECTED = u;
  document.querySelectorAll('.acc-pick').forEach(e => e.classList.remove('sel'));
  el.classList.add('sel');
}
async function confirmRecover() {
  if (!REC_SELECTED) { $('rec-err2').textContent = 'یک حساب را انتخاب کن'; return; }
  const np = $('rec-newpass').value;
  const payload = {username: REC_SELECTED, key: REC_KEY || $('rec-key').value};
  if (np) payload.new_password = np;
  const r = await rawPost('/api/auth/recover', payload);
  if (!r.success) { $('rec-err2').textContent = r.error || 'خطا'; return; }
  closeModal('m-recover');
  if (np) notify('رمز عبور با موفقیت عوض شد');
  enterApp(r.user, true);
}

function showWelcome() {
  $('w-avatar').innerHTML = avatarHtml(ME);
  $('w-name').textContent = ME.display_name;
  const w = $('welcome');
  w.classList.remove('active');
  void w.offsetWidth;
  w.classList.add('active');
  if (!WELCOME_WAVES) WELCOME_WAVES = ps5Waves($('w-cv'), {speed: .8, alpha: .7, bands: 2, dust: 18});
  WELCOME_WAVES.start();
  if (WELCOME_TIMER) clearTimeout(WELCOME_TIMER);
  WELCOME_TIMER = setTimeout(closeWelcome, 3000);
}
function closeWelcome() {
  if (WELCOME_TIMER) { clearTimeout(WELCOME_TIMER); WELCOME_TIMER = null; }
  $('welcome').classList.remove('active');
  if (WELCOME_WAVES) { WELCOME_WAVES.stop(); WELCOME_WAVES = null; }
}

function liveOf(s) {
  const dt = (Date.now() - s.t0) / 1000;
  const run = !s.frozen;
  let play = 0;
  const players = s.players.map(p => {
    const sec = p.seconds + (run && p.active ? dt : 0);
    const cost = Math.round(sec * s.rate / 3600);
    play += cost;
    return {id: p.id, sec: sec, cost: cost};
  });
  const sec = s.elapsed + (run ? dt : 0);
  const rem = s.limit_sec ? Math.max(0, s.limit_sec - sec) : null;
  return {sec: sec, players: players, total: play + s.items_cost, rem: rem};
}

function setAll(sel, txt) {
  document.querySelectorAll(sel).forEach(e => e.textContent = txt);
}

function tick() {
  SESSIONS.forEach(s => {
    const l = liveOf(s);
    setAll('.tk-time[data-sid="' + s.id + '"]', fmtDur(l.sec));
    setAll('.tk-cost[data-sid="' + s.id + '"]', fa(l.total));
    if (l.rem !== null) setAll('.tk-rem[data-sid="' + s.id + '"]', fmtDur(l.rem));
    l.players.forEach(p => {
      setAll('.tk-ptime[data-pid="' + p.id + '"]', fmtDur(p.sec));
      setAll('.tk-pcost[data-pid="' + p.id + '"]', fa(p.cost));
    });
  });
  checkAlarms();
}

function beep() {
  try {
    const A = window.AudioContext || window.webkitAudioContext;
    if (A) {
      if (!AC) AC = new A();
      const o = AC.createOscillator(), g = AC.createGain();
      o.connect(g); g.connect(AC.destination);
      o.frequency.value = 880; g.gain.value = 0.15;
      o.start();
      setTimeout(() => { try { o.stop(); } catch (e) {} }, 300);
    }
  } catch (e) {}
  try { if (navigator.vibrate) navigator.vibrate(300); } catch (e) {}
}

function checkAlarms() {
  const due = SESSIONS.filter(s => s.limit_sec && !s.frozen && !s.alarm_ack && !ACKED[s.id]
    && liveOf(s).sec >= s.limit_sec);
  const ov = $('alarm');
  if (!due.length) { ov.classList.remove('active'); ALARM_SID = null; LAST_BEEP = 0; return; }
  const s = due[0];
  ALARM_SID = s.id;
  $('alarm-text').textContent = s.console_name + ' تمام شد';
  $('alarm-sub').textContent = due.length > 1
    ? ('و ' + (due.length - 1) + ' کنسول دیگر هم زمانشان تمام شده')
    : 'زمان تعیین‌شده برای این کنسول به پایان رسید';
  if (!ov.classList.contains('active')) ov.classList.add('active');
  if (Date.now() - LAST_BEEP > 2000) { LAST_BEEP = Date.now(); beep(); }
}

async function alarmAct(kind) {
  const sid = ALARM_SID;
  if (!sid) return;
  ACKED[sid] = true;
  $('alarm').classList.remove('active');
  try {
    if (kind === 'ext10' || kind === 'ext30') {
      const r = await POST('/api/sessions/' + sid + '/extend', {minutes: kind === 'ext10' ? 10 : 30});
      if (r.success) notify('زمان تمدید شد'); else notify(r.error || 'خطا', true);
      await loadAll();
      delete ACKED[sid];
      return;
    }
    await POST('/api/sessions/' + sid + '/ack');
    if (kind === 'pay') { await endFlow(sid); return; }
    await loadAll();
  } catch (e) {
    delete ACKED[sid];
    notify('ارتباط با برنامه قطع شد', true);
  }
}

async function loadAll() {
  if (!ME) return;
  const my = ++loadSeq;
  let d;
  try {
    d = await Promise.all([API('/api/stats'), API('/api/consoles'), API('/api/sessions'),
      API('/api/customers'), API('/api/settlements'), API('/api/history'), API('/api/shop/sales'),
      API('/api/customers/adjustments')]);
  } catch (e) { return; }
  if (my !== loadSeq || !ME) return;
  const [stats, consoles, sessions, customers, settlements, history, sales, adjustments] = d;
  CONSOLES = consoles; SESSIONS = sessions; CUSTOMERS = customers;
  const now = Date.now();
  SESSIONS.forEach(s => s.t0 = now);
  renderStats(stats);
  renderConsoles();
  renderSessions();
  renderLedger(stats, settlements, adjustments);
  renderHistory(history);
  renderSales(sales);
  setHtml('cust-list', CUSTOMERS.map(c => '<option value="' + esc(c.name) + '">').join(""));
  if (ITEMS_SID) renderItems();
  if (PAY_SID) renderPay();
  tick();
}

async function loadSnacks() {
  if (!ME) return;
  try { SNACKS = await API('/api/snacks'); } catch (e) { return; }
  renderSnacks();
  renderShop();
  renderInventory();
  if (ITEMS_SID) renderItems();
  if (PAY_SID) renderPay();
}

function renderStats(st) {
  $('s-total').textContent = st.total_consoles;
  $('s-free').textContent = st.free_consoles;
  $('s-busy').textContent = st.busy_consoles;
  $('s-active').textContent = st.active_sessions;
  $('s-today').textContent = fa(st.today_income);
  $('s-all').textContent = fa(st.total_income);
  $('r-today').textContent = fa(st.today_income);
  $('r-week').textContent = fa(st.weekly_income);
  $('r-month').textContent = fa(st.monthly_income);
  $('r-ps4').textContent = fa(st.ps4_income);
  $('r-ps5').textContent = fa(st.ps5_income);
  $('r-shop-today').textContent = fa(st.shop_today);
  $('r-shop-all').textContent = fa(st.shop_total);
  $('r-snack-today').textContent = fa(st.snack_today);
  $('r-snack-all').textContent = fa(st.snack_total);
  $('r-m-cash').textContent = fa(st.today_by_method.cash);
  $('r-m-c2c').textContent = fa(st.today_by_method.card_to_card);
  $('r-m-pos').textContent = fa(st.today_by_method.pos);
  $('r-m-ledger').textContent = fa(st.today_by_method.ledger);
  $('r-outstanding').textContent = fa(st.ledger_outstanding);
  $('r-count').textContent = st.sessions_count;
  $('r-avg').textContent = fmtDur(st.avg_duration);
}

function renderConsoles() {
  const sig = JSON.stringify([CONSOLES, SESSIONS.map(s => [s.id, s.console_id, s.frozen, s.rate,
    s.limit_sec, s.items_cost, s.active_players, s.players.map(p => [p.id, p.active])])]);
  if (sig === LAST_CSIG) return;
  LAST_CSIG = sig;
  const cl = $('console-list');
  cl.innerHTML = CONSOLES.length ? CONSOLES.map(c => {
    const s = SESSIONS.find(x => x.console_id === c.id);
    let body = "", buttons = "";
    if (s) {
      const l = liveOf(s);
      const canRemove = !s.frozen && s.active_players > 1;
      const rows = s.players.map((p, i) => `
        <div class="player-row ${p.active ? '' : 'ended'}">
          <span>🎮 دسته ${p.num}${p.active ? '' : ' (خارج شد)'}</span>
          <span class="pl-t tk-ptime" data-pid="${p.id}">${fmtDur(l.players[i].sec)}</span>
          <span><b class="tk-pcost" data-pid="${p.id}">${fa(l.players[i].cost)}</b></span>
          ${p.active ? `<button class="btn btn-danger btn-sm" ${canRemove ? '' : 'disabled'} title="خروج این دسته" onclick="removePlayer(${s.id},${p.id})">✖</button>` : '<span></span>'}
        </div>`).join("");
      const remLine = s.limit_sec
        ? `<div class="rem-line">⏳ باقی‌مانده: <b class="tk-rem" data-sid="${s.id}">${fmtDur(l.rem)}</b></div>` : '';
      body = `
        <div class="timer">
          <div class="big tk-time" data-sid="${s.id}">${fmtDur(l.sec)}</div>
          <div class="sub">جمع کل: <b class="tk-cost" data-sid="${s.id}">${fa(l.total)}</b> تومان
            ${s.items_cost ? ' (خوراکی: ' + fa(s.items_cost) + ')' : ''}</div>
        </div>
        ${remLine}
        <div class="sub">قیمت هر دسته: ${fa(s.rate)} تومان / ساعت
          ${s.frozen ? ' <span class="badge">⏸ در انتظار پرداخت</span>' : ''}</div>
        <div class="players">${rows}</div>`;
      buttons = `
        <button class="btn btn-secondary" ${s.frozen ? 'disabled' : ''} onclick="addPlayer(${s.id})">➕ دسته</button>
        <button class="btn btn-secondary" onclick="openItems(${s.id})">🍿</button>
        ${s.frozen ? `<button class="btn btn-secondary" onclick="resumeSession(${s.id})">▶️ ادامه</button>` : ''}
        <button class="btn btn-danger" style="flex:1" onclick="endFlow(${s.id})">⏹️ پایان</button>`;
    } else {
      body = `<div class="sub">قیمت: <b>${fa(c.rate)}</b> تومان / ساعت برای هر دسته</div>`;
      buttons = `
        <button class="btn btn-primary" style="flex:1" onclick="openStart(${c.id})">▶️ شروع جلسه</button>
        <button class="btn btn-secondary" onclick="editConsole(${c.id})">✏️</button>
        <button class="btn btn-danger" onclick="deleteConsole(${c.id})">🗑️</button>`;
    }
    return `
    <div class="glass console-card">
      <div><span class="console-name">${esc(c.name)}</span> <span class="console-type">${esc(c.type)}</span></div>
      <div class="status ${c.status}"><span class="dot ${c.status}"></span>
        ${c.status === 'free' ? 'آزاد' : 'مشغول'}</div>
      ${body}
      <div style="display:flex;gap:8px;flex-wrap:wrap">${buttons}</div>
    </div>`;
  }).join("") : '<div class="empty">🕹️ هنوز کنسولی اضافه نکرده‌ای</div>';
}

function renderSessions() {
  const sig = JSON.stringify(SESSIONS.map(s => [s.id, s.console_name, s.console_type, s.frozen,
    s.limit_sec, s.active_players, s.items_cost]));
  if (sig === LAST_SSIG) return;
  LAST_SSIG = sig;
  $('sessions-body').innerHTML = SESSIONS.length ? SESSIONS.map(s => {
    const l = liveOf(s);
    return `<tr><td>${esc(s.console_name)} ${s.frozen ? '<span class="badge">⏸</span>' : ''}</td>
    <td>${esc(s.console_type)}</td>
    <td class="tk-time" data-sid="${s.id}" style="direction:ltr;text-align:right">${fmtDur(l.sec)}</td>
    <td style="direction:ltr;text-align:right">${s.limit_sec ? '<span class="tk-rem" data-sid="' + s.id + '">' + fmtDur(l.rem) + '</span>' : '—'}</td>
    <td>${s.active_players} 🎮</td>
    <td>${fa(s.items_cost)}</td>
    <td><b class="tk-cost" data-sid="${s.id}">${fa(l.total)}</b></td>
    <td style="white-space:nowrap">
      <button class="btn btn-secondary btn-sm" onclick="openItems(${s.id})">🍿 خوراکی</button>
      <button class="btn btn-danger btn-sm" onclick="endFlow(${s.id})">پایان</button></td></tr>`;
  }).join("") : '<tr><td colspan="8" class="empty">جلسه فعالی وجود ندارد</td></tr>';

  $('dash-sessions').innerHTML = SESSIONS.length ? SESSIONS.map(s => {
    const l = liveOf(s);
    return `${esc(s.console_name)} — <span class="tk-time" data-sid="${s.id}">${fmtDur(l.sec)}</span>
      — <span class="tk-cost" data-sid="${s.id}">${fa(l.total)}</span> تومان<br>`;
  }).join("") : 'هیچ جلسه فعالی وجود ندارد';
}

function renderSnacks() {
  setHtml('snacks-body', SNACKS.length ? SNACKS.map(s => `
    <tr><td>${s.image ? '<img class="thumb" src="' + esc(s.image) + '">' : '🍿'}</td>
    <td>${esc(s.name)}</td><td>${fa(s.price)}</td>
    <td><button class="btn btn-secondary btn-sm" onclick="openSnack(${s.id})">✏️</button>
        <button class="btn btn-danger btn-sm" onclick="deleteSnack(${s.id})">🗑️</button></td></tr>`).join("")
    : '<tr><td colspan="4" class="empty">هنوز خوراکی‌ای تعریف نشده است</td></tr>');
}

function stockBadge(stock) {
  if (stock === null || stock === undefined) return '<span class="stock-badge stock-inf">نامحدود</span>';
  if (stock <= 0) return '<span class="stock-badge stock-out">تمام شد</span>';
  if (stock <= 5) return '<span class="stock-badge stock-low">' + fa(stock) + ' باقی‌مانده</span>';
  return '<span class="stock-badge stock-ok">' + fa(stock) + ' عدد</span>';
}

function renderInventory() {
  setHtml('inventory-body', SNACKS.length ? SNACKS.map(s => `
    <tr><td>${s.image ? '<img class="thumb" src="' + esc(s.image) + '">' : '🍿'}</td>
    <td>${esc(s.name)}</td><td>${stockBadge(s.stock)}</td>
    <td style="white-space:nowrap">
      <button class="btn btn-secondary btn-sm" onclick="stockAdd(${s.id},1)">+۱</button>
      <button class="btn btn-secondary btn-sm" onclick="stockAdd(${s.id},-1)">−۱</button>
      <button class="btn btn-secondary btn-sm" onclick="stockSetPrompt(${s.id})">تعیین</button>
      <button class="btn btn-secondary btn-sm" onclick="stockUnlimited(${s.id})">نامحدود</button>
    </td></tr>`).join("")
    : '<tr><td colspan="4" class="empty">هنوز خوراکی‌ای تعریف نشده است</td></tr>');
}

async function stockAdd(id, delta) {
  const r = await POST('/api/snacks/stock/' + id, {mode: 'add', value: delta});
  if (!r.success) return notify(r.error || 'خطا', true);
  loadSnacks();
}
async function stockSetPrompt(id) {
  const v = prompt('تعداد موجودی جدید:');
  if (v === null) return;
  const n = parseInt(v, 10);
  if (isNaN(n) || n < 0) return notify('عدد معتبر وارد کن', true);
  const r = await POST('/api/snacks/stock/' + id, {mode: 'set', value: n});
  if (!r.success) return notify(r.error || 'خطا', true);
  loadSnacks();
}
async function stockUnlimited(id) {
  const r = await POST('/api/snacks/stock/' + id, {mode: 'unlimited'});
  if (!r.success) return notify(r.error || 'خطا', true);
  loadSnacks();
}

function renderLedger(stats, settlements, adjustments) {
  $('l-outstanding').textContent = fa(stats.ledger_outstanding);
  renderLedgerFiltered();
  setHtml('settlements-body', settlements.length ? settlements.map(s => `
    <tr><td>${esc(s.date)} ${esc((s.created_at || "").slice(11, 16))}</td><td>${esc(s.name)}</td>
    <td>${fa(s.amount)}</td><td>${esc(PAY[s.method] || s.method)}</td></tr>`).join("")
    : '<tr><td colspan="4" class="empty">پرداختی ثبت نشده است</td></tr>');
  setHtml('adjustments-body', adjustments.length ? adjustments.map(a => `
    <tr><td>${esc(a.date)} ${esc((a.created_at || "").slice(11, 16))}</td><td>${esc(a.name)}</td>
    <td class="${a.amount > 0 ? 'neg' : 'credit'}">${a.amount > 0 ? fa(a.amount) : ('بستانکار ' + fa(Math.abs(a.amount)))}</td>
    <td>${esc(a.note || '—')}</td></tr>`).join("")
    : '<tr><td colspan="4" class="empty">تعدیلی ثبت نشده است</td></tr>');
}

function ledgTab(f) {
  LEDGER_FILTER = f;
  document.querySelectorAll('.ledg-tab').forEach(b => b.classList.toggle('sel', b.dataset.f === f));
  renderLedgerFiltered();
}

function renderLedgerFiltered() {
  let list = CUSTOMERS;
  if (LEDGER_FILTER === 'debtor') list = CUSTOMERS.filter(c => c.balance > 0);
  else if (LEDGER_FILTER === 'creditor') list = CUSTOMERS.filter(c => c.balance < 0);
  setHtml('customers-body', list.length ? list.map(c => {
    const balCls = c.balance > 0 ? 'neg' : (c.balance < 0 ? 'credit' : '');
    const balTxt = c.balance < 0 ? ('بستانکار ' + fa(Math.abs(c.balance))) : ('بدهکار ' + fa(c.balance));
    return `<tr><td>${esc(c.name)}</td><td>${fa(c.debt)}</td><td>${fa(c.paid)}</td>
    <td class="${balCls}">${balTxt}</td>
    <td style="white-space:nowrap">
      ${c.balance > 0 ? `<button class="btn btn-primary btn-sm" onclick="openSettle(${c.id})">💳 ثبت پرداخت</button>` : ""}
      <button class="btn btn-secondary btn-sm" onclick="openAdjust(${c.id})">⚖️ تعدیل</button>
      <button class="btn btn-danger btn-sm" onclick="deleteCustomer(${c.id})">🗑️</button></td></tr>`;
  }).join("") : '<tr><td colspan="5" class="empty">موردی یافت نشد</td></tr>');
}

function renderHistory(history) {
  setHtml('history-body', history.length ? history.map(h => `
    <tr><td>${esc(h.console_name)}</td><td>${esc(h.console_type)}</td>
    <td>${esc(h.date)} ${esc((h.end_time || "").slice(11, 16))}</td>
    <td style="direction:ltr;text-align:right" title="${esc(h.players_desc || "")}">${fmtDur(h.duration_sec)}</td>
    <td>${fa((h.time_cost || 0) + (h.ctrl_cost || 0))}</td>
    <td title="${esc(h.items_desc || "")}">${fa(h.items_cost)}</td>
    <td><b>${fa(h.total)}</b></td>
    <td>${esc(PAY[h.payment_method] || h.payment_method)}${h.customer_name ? ' — ' + esc(h.customer_name) : ""}</td>
    <td>${esc(h.cashier || '—')}</td></tr>`).join("")
    : '<tr><td colspan="9" class="empty">تاریخچه خالی است</td></tr>');
}

function renderSales(sales) {
  setHtml('shop-sales-body', sales.length ? sales.map(s => `
    <tr><td>${esc(s.date)} ${esc((s.created_at || "").slice(11, 16))}</td>
    <td>${esc(s.items_desc)}</td><td><b>${fa(s.total)}</b></td>
    <td>${esc(PAY[s.payment_method] || s.payment_method)}${s.customer_name ? ' — ' + esc(s.customer_name) : ""}</td>
    <td>${esc(s.cashier || '—')}</td></tr>`).join("")
    : '<tr><td colspan="5" class="empty">هنوز فروشی ثبت نشده است</td></tr>');
}

async function addConsole() {
  const name = $('c-name').value.trim();
  const type = $('c-type').value;
  const rate = parseInt($('c-rate').value, 10);
  if (!name) return notify('نام کنسول را وارد کن', true);
  if (isNaN(rate) || rate < 0) return notify('قیمت ساعتی را وارد کن', true);
  const r = await POST('/api/consoles/add', {name, type, rate});
  if (!r.success) return notify(r.error || 'خطا', true);
  $('c-name').value = ''; $('c-rate').value = '';
  closeModal('m-console'); notify('کنسول اضافه شد'); loadAll();
}

async function editConsole(id) {
  const c = CONSOLES.find(x => x.id === id);
  if (!c) return;
  const newName = prompt('نام جدید:', c.name);
  if (!newName || !newName.trim()) return;
  await POST('/api/consoles/update/' + id, {name: newName.trim()});
  notify('ویرایش شد'); loadAll();
}

async function deleteConsole(id) {
  if (!confirm('کنسول حذف شود؟ (تاریخچه حفظ می‌شود)')) return;
  const r = await POST('/api/consoles/delete/' + id);
  if (!r.success) return notify(r.error || 'خطا', true);
  notify('حذف شد'); loadAll();
}

function openStart(cid) {
  const c = CONSOLES.find(x => x.id === cid);
  if (!c) return;
  START_CID = cid; ST_N = 1;
  $('stt-title').textContent = 'شروع جلسه — ' + c.name;
  $('stt-rate').value = Math.round(c.rate || 0);
  $('stt-h').value = ''; $('stt-m').value = '';
  renderStart();
  openModal('m-start');
}
function stN(d) { ST_N = Math.min(8, Math.max(1, ST_N + d)); renderStart(); }
function stChip(min) {
  $('stt-h').value = min ? Math.floor(min / 60) : '';
  $('stt-m').value = min ? (min % 60) : '';
  renderStart();
}
function stLimit() {
  const h = parseInt($('stt-h').value, 10) || 0;
  const m = parseInt($('stt-m').value, 10) || 0;
  return h * 3600 + m * 60;
}
function renderStart() {
  $('stt-n').textContent = ST_N;
  const rate = parseInt($('stt-rate').value, 10) || 0;
  const lim = stLimit();
  $('stt-est').textContent = lim
    ? 'هزینه‌ی تقریبی کل مدت: ' + fa(rate * ST_N * lim / 3600) + ' تومان'
    : 'بدون محدودیت زمانی — با دکمه‌ی «پایان» بسته می‌شود';
}
async function confirmStart() {
  const rate = parseInt($('stt-rate').value, 10);
  if (isNaN(rate) || rate < 0) return notify('قیمت ساعتی را وارد کن', true);
  const lim = stLimit();
  if (lim > 24 * 3600) return notify('مدت زمان نمی‌تواند بیشتر از ۲۴ ساعت باشد', true);
  try { if (!AC) { const A = window.AudioContext || window.webkitAudioContext; if (A) AC = new A(); } } catch (e) {}
  const r = await POST('/api/sessions/start',
    {console_id: START_CID, rate: rate, players: ST_N, limit_sec: lim || null});
  if (!r.success) { notify(r.error || 'خطا', true); loadAll(); return; }
  closeModal('m-start');
  notify('جلسه شروع شد'); loadAll();
}

async function addPlayer(sid) {
  const r = await POST('/api/sessions/' + sid + '/players/add');
  if (!r.success) notify(r.error || 'خطا', true);
  loadAll();
}

async function removePlayer(sid, pid) {
  const r = await POST('/api/sessions/' + sid + '/players/remove', {player_id: pid});
  if (!r.success) notify(r.error || 'خطا', true);
  loadAll();
}

async function resumeSession(sid) {
  await POST('/api/sessions/' + sid + '/resume');
  loadAll();
}

const snackBtn = (sid, sn) => {
  const out = sn.stock != null && sn.stock <= 0;
  return `<button type="button" class="btn btn-secondary snack-btn" ${out ? 'disabled' : ''} onclick="addItem(${sid},${sn.id})">
    ${sn.image ? '<img class="snack-img" src="' + esc(sn.image) + '">' : '<div class="snack-ph">🍿</div>'}
    <div>${esc(sn.name)}</div>
    ${out ? '<div class="sub" style="color:#ff7b7b">ناموجود</div>' : '<div class="sub">' + fa(sn.price) + '</div>'}
    </button>`;
};

const snackMenu = sid => SNACKS.length
  ? '<div class="snack-grid">' + SNACKS.map(sn => snackBtn(sid, sn)).join("") + '</div>'
  : '<div class="empty" style="padding:16px">ابتدا از بخش «خوراکی‌ها» منو را تعریف کن</div>';

function openItems(sid) {
  ITEMS_SID = sid;
  renderItems();
  openModal('m-items');
}
function closeItems() { ITEMS_SID = null; closeModal('m-items'); }

function renderItems() {
  const s = SESSIONS.find(x => x.id === ITEMS_SID);
  if (!s) { closeItems(); return; }
  $('items-title').textContent = '🍿 خوراکی‌های ' + s.console_name;
  setHtml('items-menu', snackMenu(s.id));
  setHtml('items-list', s.items.length
    ? s.items.map(i => `<div class="bill-row"><span>${esc(i.name)} × ${i.qty}</span>
        <span>${fa(i.price * i.qty)}
        <button class="btn btn-danger btn-sm" onclick="removeItem(${s.id},${i.id})">−</button></span></div>`).join("")
      + `<div class="bill-row bill-total"><span>جمع خوراکی</span><span>${fa(s.items_cost)} تومان</span></div>`
    : '<div class="sub">هنوز سفارشی ثبت نشده</div>');
}

async function addItem(sid, snackId) {
  const r = await POST('/api/sessions/' + sid + '/items/add', {snack_id: snackId});
  if (!r.success) notify(r.error || 'خطا', true);
  loadAll(); loadSnacks();
}
async function removeItem(sid, itemId) {
  await POST('/api/sessions/' + sid + '/items/remove', {item_id: itemId});
  loadAll(); loadSnacks();
}

function renderShop() {
  Object.keys(CART).forEach(k => { if (!SNACKS.find(s => String(s.id) === k)) delete CART[k]; });
  setHtml('shop-menu', SNACKS.length
    ? '<div class="snack-grid">' + SNACKS.map(sn => {
      const out = sn.stock != null && sn.stock <= 0;
      return `<button type="button" class="btn btn-secondary snack-btn" ${out ? 'disabled' : ''} onclick="shopAdd(${sn.id})">
        ${sn.image ? '<img class="snack-img" src="' + esc(sn.image) + '">' : '<div class="snack-ph">🍿</div>'}
        <div>${esc(sn.name)}</div>
        ${out ? '<div class="sub" style="color:#ff7b7b">ناموجود</div>' : '<div class="sub">' + fa(sn.price) + '</div>'}
        </button>`;
    }).join("") + '</div>'
    : '<div class="empty" style="padding:16px">ابتدا از بخش «خوراکی‌ها» منو را تعریف کن</div>');
  renderCart();
}

function renderCart() {
  const lines = SNACKS.filter(s => CART[s.id]);
  let total = 0;
  let h = '<div class="sub">سبد خالی است</div>';
  if (lines.length) {
    h = lines.map(s => {
      const q = CART[s.id];
      total += s.price * q;
      return `<div class="bill-row"><span>${esc(s.name)}</span>
        <span class="qty"><button type="button" class="btn btn-secondary btn-sm" onclick="shopDec(${s.id})">−</button>
        <b>${q}</b>
        <button type="button" class="btn btn-secondary btn-sm" onclick="shopAdd(${s.id})">+</button>
        <span style="min-width:70px;text-align:left">${fa(s.price * q)}</span></span></div>`;
    }).join("") + `<div class="bill-row bill-total"><span>جمع کل</span><span>${fa(total)} تومان</span></div>`;
  }
  $('shop-cart').innerHTML = h;
}

function shopAdd(id) { CART[id] = Math.min(99, (CART[id] || 0) + 1); renderCart(); }
function shopDec(id) {
  if (!CART[id]) return;
  CART[id]--;
  if (CART[id] <= 0) delete CART[id];
  renderCart();
}
function shopClear() { CART = {}; renderCart(); }
function shopMethod(m) {
  SHOP_METHOD = m;
  document.querySelectorAll('.method-btn2').forEach(b => b.classList.toggle('sel', b.dataset.m === m));
}

async function shopSell() {
  if (SELLING) return;
  const items = Object.keys(CART).map(k => ({snack_id: parseInt(k, 10), qty: CART[k]}));
  if (!items.length) return notify('سبد خرید خالی است', true);
  if (!SHOP_METHOD) return notify('روش پرداخت را انتخاب کن', true);
  const name = $('shop-name').value.trim();
  if (SHOP_METHOD === 'ledger' && !name) return notify('برای حساب دفتری نام مشتری را وارد کن', true);
  SELLING = true;
  $('shop-sell-btn').disabled = true;
  try {
    const r = await POST('/api/shop/sell', {items, method: SHOP_METHOD, customer_name: name});
    if (!r.success) return notify(r.error || 'خطا', true);
    const m = SHOP_METHOD;
    CART = {}; SHOP_METHOD = null;
    $('shop-name').value = '';
    document.querySelectorAll('.method-btn2').forEach(b => b.classList.remove('sel'));
    renderCart();
    showDone(r.total, m, name);
    loadAll(); loadSnacks();
  } catch (e) {
    if (ME) notify('ارتباط با برنامه قطع شد', true);
  } finally {
    SELLING = false;
    $('shop-sell-btn').disabled = false;
  }
}

const billRow = (a, b) => `<div class="bill-row"><span>${a}</span><span>${b}</span></div>`;

async function endFlow(sid) {
  try {
    const r = await POST('/api/sessions/' + sid + '/stop');
    if (!r.success) { notify(r.error || 'خطا', true); loadAll(); return; }
    const s = r.session;
    s.t0 = Date.now();
    const i = SESSIONS.findIndex(x => x.id === sid);
    if (i >= 0) SESSIONS[i] = s; else SESSIONS.push(s);
    PAY_SID = sid; PAY_METHOD = null;
    $('p-name').value = '';
    document.querySelectorAll('.method-btn').forEach(b => b.classList.remove('sel'));
    renderPay();
    openModal('m-pay');
    loadAll();
  } catch (e) {
    if (ME) notify('ارتباط با برنامه قطع شد', true);
  }
}

function renderPay() {
  const s = SESSIONS.find(x => x.id === PAY_SID);
  if (!s) { PAY_SID = null; closeModal('m-pay'); return; }
  $('pay-title').textContent = 'پایان جلسه — ' + s.console_name;
  let h = billRow('مدت کل جلسه', '<span style="direction:ltr;display:inline-block">' + fmtDur(s.elapsed) + '</span>');
  s.players.forEach(p => {
    h += billRow('🎮 دسته ' + p.num + ' (' + fmtDur(p.seconds) + ')', fa(p.cost) + ' تومان');
  });
  h += '<div class="sub" style="margin:6px 0">قیمت هر دسته: ' + fa(s.rate) + ' تومان / ساعت</div>';
  if (s.items.length) {
    s.items.forEach(i => {
      h += billRow(esc(i.name) + ' × ' + i.qty,
        fa(i.price * i.qty) + ' تومان <button class="btn btn-danger btn-sm" onclick="removeItem(' + s.id + ',' + i.id + ')">−</button>');
    });
  } else {
    h += billRow('خوراکی', '<span class="sub">ندارد</span>');
  }
  h += '<div class="bill-row bill-total"><span>جمع کل</span><span>' + fa(s.total) + ' تومان</span></div>';
  setHtml('pay-bill', h);
  setHtml('pay-snack-menu', snackMenu(s.id));
}

function pickMethod(m) {
  PAY_METHOD = m;
  document.querySelectorAll('.method-btn').forEach(b => b.classList.toggle('sel', b.dataset.m === m));
}

async function confirmPay() {
  if (!PAY_METHOD) return notify('روش پرداخت را انتخاب کن', true);
  const name = $('p-name').value.trim();
  if (PAY_METHOD === 'ledger' && !name) return notify('برای حساب دفتری نام مشتری را وارد کن', true);
  try {
    const r = await POST('/api/sessions/end/' + PAY_SID, {method: PAY_METHOD, customer_name: name});
    if (!r.success) return notify(r.error || 'خطا', true);
    closeModal('m-pay');
    PAY_SID = null;
    showDone(r.total, PAY_METHOD, name);
    loadAll();
  } catch (e) {
    if (ME) notify('ارتباط با برنامه قطع شد', true);
  }
}

async function cancelPay() {
  if (PAY_SID) { try { await POST('/api/sessions/' + PAY_SID + '/resume'); } catch (e) {} }
  PAY_SID = null;
  closeModal('m-pay');
  loadAll();
}

function makeSparks() {
  const cols = ['#00ff88', '#00d4ff', '#ffd24d', '#ff006e', '#7a3cff'];
  let h = '';
  for (let i = 0; i < 18; i++) {
    const x = Math.round(Math.random() * 100);
    const dl = (Math.random() * 1.4).toFixed(2);
    const sz = (4 + Math.random() * 6).toFixed(1);
    const du = (2 + Math.random() * 2).toFixed(1);
    h += '<i style="left:' + x + '%;width:' + sz + 'px;height:' + sz + 'px;background:' + cols[i % cols.length]
      + ';animation-delay:' + dl + 's;animation-duration:' + du + 's"></i>';
  }
  $('done-sparks').innerHTML = h;
}

function showDone(total, method, name) {
  $('done-amount').textContent = fa(total) + ' تومان';
  $('done-meta').innerHTML = 'روش پرداخت: <b>' + esc(PAY[method] || method) + '</b>'
    + (name ? '<br>مشتری: <b>' + esc(name) + '</b>' : '');
  makeSparks();
  const d = $('done');
  d.classList.remove('active');
  void d.offsetWidth;
  d.classList.add('active');
  if (DONE_TIMER) clearTimeout(DONE_TIMER);
  DONE_TIMER = setTimeout(closeDone, 5000);
}

function closeDone() {
  if (DONE_TIMER) { clearTimeout(DONE_TIMER); DONE_TIMER = null; }
  $('done').classList.remove('active');
}

function readImage(file, M, square) {
  M = M || 256;
  return new Promise((resolve, reject) => {
    const fr = new FileReader();
    fr.onload = () => {
      const img = new Image();
      img.onload = () => {
        const cv = document.createElement('canvas');
        const cx = cv.getContext('2d');
        cx.fillStyle = '#ffffff';
        if (square) {
          const s = Math.min(img.width, img.height);
          const w = Math.min(M, s);
          cv.width = w; cv.height = w;
          cx.fillRect(0, 0, w, w);
          cx.drawImage(img, (img.width - s) / 2, (img.height - s) / 2, s, s, 0, 0, w, w);
        } else {
          const k = Math.min(1, M / Math.max(img.width, img.height));
          const w = Math.round(img.width * k), h = Math.round(img.height * k);
          cv.width = w; cv.height = h;
          cx.fillRect(0, 0, w, h);
          cx.drawImage(img, 0, 0, w, h);
        }
        resolve(cv.toDataURL('image/jpeg', 0.82));
      };
      img.onerror = reject;
      img.src = fr.result;
    };
    fr.onerror = reject;
    fr.readAsDataURL(file);
  });
}

function showSnackPreview(src) {
  const p = $('sn-preview');
  if (src) { p.src = src; p.style.display = 'block'; $('sn-remove-img').style.display = 'inline-block'; }
  else { p.removeAttribute('src'); p.style.display = 'none'; $('sn-remove-img').style.display = 'none'; }
}

async function snackFileChosen(input) {
  const f = input.files && input.files[0];
  if (!f) return;
  try {
    SNACK_IMG = await readImage(f, 256, false);
    showSnackPreview(SNACK_IMG);
  } catch (e) {
    notify('خواندن عکس ناموفق بود', true);
  }
}

function removeSnackImg() {
  SNACK_IMG = '';
  $('sn-file').value = '';
  showSnackPreview(null);
}

function openSnack(id) {
  EDIT_SNACK = id;
  SNACK_IMG = null;
  const s = SNACKS.find(x => x.id === id);
  $('snack-title').textContent = s ? 'ویرایش خوراکی' : 'افزودن خوراکی';
  $('sn-name').value = s ? s.name : "";
  $('sn-price').value = s ? s.price : "";
  $('sn-file').value = '';
  showSnackPreview(s && s.image ? s.image : null);
  openModal('m-snack');
}

async function saveSnack() {
  const name = $('sn-name').value.trim();
  const price = parseInt($('sn-price').value, 10);
  if (!name || isNaN(price) || price < 0) return notify('نام و قیمت معتبر وارد کن', true);
  const payload = {name, price};
  if (SNACK_IMG !== null) payload.image = SNACK_IMG;
  const url = EDIT_SNACK ? '/api/snacks/update/' + EDIT_SNACK : '/api/snacks/add';
  const r = await POST(url, payload);
  if (!r.success) return notify(r.error || 'خطا', true);
  closeModal('m-snack'); notify('ذخیره شد'); loadSnacks();
}

async function deleteSnack(id) {
  if (!confirm('این خوراکی از منو حذف شود؟')) return;
  await POST('/api/snacks/delete/' + id);
  notify('حذف شد'); loadSnacks();
}

async function addCustomer() {
  const n = prompt('نام مشتری:');
  if (!n || !n.trim()) return;
  const r = await POST('/api/customers/add', {name: n.trim()});
  if (!r.success) return notify(r.error || 'خطا', true);
  notify('مشتری اضافه شد'); loadAll();
}
async function deleteCustomer(id) {
  if (!confirm('مشتری حذف شود؟')) return;
  const r = await POST('/api/customers/delete/' + id);
  if (!r.success) return notify(r.error || 'خطا', true);
  notify('حذف شد'); loadAll();
}
function openSettle(cid) {
  const c = CUSTOMERS.find(x => x.id === cid);
  if (!c) return;
  SETTLE_CID = cid;
  $('settle-title').textContent = 'ثبت پرداخت — ' + c.name + ' (مانده: ' + fa(c.balance) + ')';
  $('st-amount').value = c.balance;
  openModal('m-settle');
}
async function saveSettle() {
  const amount = parseInt($('st-amount').value, 10);
  if (isNaN(amount) || amount <= 0) return notify('مبلغ معتبر وارد کن', true);
  const r = await POST('/api/customers/settle',
    {customer_id: SETTLE_CID, amount, method: $('st-method').value});
  if (!r.success) return notify(r.error || 'خطا', true);
  closeModal('m-settle'); notify('پرداخت ثبت شد'); loadAll();
}

function openAdjust(cid) {
  const c = CUSTOMERS.find(x => x.id === cid);
  if (!c) return;
  ADJ_CID = cid; ADJ_SIGN = 1;
  document.querySelectorAll('#m-adjust .method-btn2').forEach(b => b.classList.toggle('sel', b.dataset.s === '1'));
  $('adj-title').textContent = 'تعدیل حساب — ' + c.name;
  $('adj-amount').value = ''; $('adj-note').value = '';
  openModal('m-adjust');
}
function adjSign(s) {
  ADJ_SIGN = s;
  document.querySelectorAll('#m-adjust .method-btn2').forEach(b => b.classList.toggle('sel', parseInt(b.dataset.s, 10) === s));
}
async function saveAdjust() {
  const amt = parseInt($('adj-amount').value, 10);
  if (isNaN(amt) || amt <= 0) return notify('مبلغ معتبر وارد کن', true);
  const r = await POST('/api/customers/adjust',
    {customer_id: ADJ_CID, amount: amt * ADJ_SIGN, note: $('adj-note').value.trim()});
  if (!r.success) return notify(r.error || 'خطا', true);
  closeModal('m-adjust'); notify('تعدیل ثبت شد'); loadAll();
}

function renderProfile() {
  if (!ME) return;
  PROF_AVATAR = null;
  $('prof-disp').value = ME.display_name;
  $('prof-user').textContent = ME.username;
  $('prof-file').value = '';
  drawProfAv();
}
function drawProfAv() {
  if (!ME) return;
  const a = PROF_AVATAR === null ? ME.avatar : PROF_AVATAR;
  $('prof-av').innerHTML = avatarHtml({avatar: a || null,
    display_name: $('prof-disp').value || ME.display_name, username: ME.username}, 'big');
}
async function profFile(inp) {
  const f = inp.files && inp.files[0];
  if (!f) return;
  try { PROF_AVATAR = await readImage(f, 160, true); drawProfAv(); }
  catch (e) { notify('خواندن عکس ناموفق بود', true); }
}
function profRemoveAv() {
  PROF_AVATAR = '';
  $('prof-file').value = '';
  drawProfAv();
}
async function saveProfile() {
  const disp = $('prof-disp').value.trim();
  if (!disp) return notify('نام نمایشی را وارد کن', true);
  const p = {display_name: disp};
  if (PROF_AVATAR !== null) p.avatar = PROF_AVATAR;
  const r = await POST('/api/me/update', p);
  if (!r.success) return notify(r.error || 'خطا', true);
  ME = r.user;
  renderUserBox();
  renderProfile();
  notify('پروفایل ذخیره شد');
}
async function changePw() {
  const o = $('pw-old').value, n = $('pw-new').value, n2 = $('pw-new2').value;
  if (!o || !n) return notify('رمز فعلی و جدید را وارد کن', true);
  if (n !== n2) return notify('تکرار رمز جدید یکسان نیست', true);
  const r = await POST('/api/me/password', {old: o, new: n});
  if (!r.success) return notify(r.error || 'خطا', true);
  ['pw-old', 'pw-new', 'pw-new2'].forEach(id => $(id).value = '');
  notify('رمز عبور تغییر کرد');
}

async function loadUsers() {
  if (!ME || !ME.is_admin) return;
  try { USERS = await API('/api/users'); } catch (e) { return; }
  renderUsers();
}
function renderUsers() {
  setHtml('users-body', USERS.map(u => `
    <tr><td><span style="display:inline-flex;align-items:center;gap:8px">${avatarHtml(u, 'sm')}
      <b dir="ltr">${esc(u.username)}</b></span></td>
    <td>${esc(u.display_name)}</td>
    <td>${u.is_admin ? '<span class="badge">مدیر</span>' : 'کاربر'}</td>
    <td style="white-space:nowrap">
      <button type="button" class="btn btn-secondary btn-sm" onclick="openUserPw(${u.id})">🔑 رمز</button>
      ${u.id === ME.id ? '' : `<button type="button" class="btn btn-danger btn-sm" onclick="delUser(${u.id})">🗑️</button>`}
    </td></tr>`).join(""));
}
async function addUser() {
  const p = {username: $('nu-user').value.trim(), display_name: $('nu-disp').value.trim(),
    password: $('nu-pass').value, is_admin: $('nu-admin').checked};
  if (!p.username || !p.password) return notify('نام کاربری و رمز را وارد کن', true);
  const r = await POST('/api/users/add', p);
  if (!r.success) return notify(r.error || 'خطا', true);
  ['nu-user', 'nu-disp', 'nu-pass'].forEach(id => $(id).value = '');
  $('nu-admin').checked = false;
  notify('حساب ساخته شد');
  loadUsers();
}
async function delUser(id) {
  const u = USERS.find(x => x.id === id);
  if (!u || !confirm('حساب «' + u.username + '» حذف شود؟')) return;
  const r = await POST('/api/users/delete/' + id);
  if (!r.success) return notify(r.error || 'خطا', true);
  notify('حذف شد');
  loadUsers();
}
function openUserPw(id) {
  const u = USERS.find(x => x.id === id);
  if (!u) return;
  PW_UID = id;
  $('pw-title').textContent = 'رمز جدید برای ' + u.username;
  $('pw-reset').value = '';
  openModal('m-pw');
}
async function saveUserPw() {
  const n = $('pw-reset').value;
  if (!n) return notify('رمز جدید را وارد کن', true);
  const r = await POST('/api/users/password/' + PW_UID, {new: n});
  if (!r.success) return notify(r.error || 'خطا', true);
  closeModal('m-pw');
  notify('رمز تغییر کرد');
}

document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  if ($('m-recover').classList.contains('active')) return closeModal('m-recover');
  if ($('accsel').classList.contains('active')) {
    if ($('accsel-pass').style.display !== 'none') accBack();
    return;
  }
  if ($('login').classList.contains('active')) return;
  if ($('welcome').classList.contains('active')) return closeWelcome();
  if ($('done').classList.contains('active')) return closeDone();
  if ($('alarm').classList.contains('active')) return;
  if ($('m-pay').classList.contains('active')) return cancelPay();
  if ($('m-items').classList.contains('active')) return closeItems();
  ['m-console', 'm-start', 'm-snack', 'm-settle', 'm-pw', 'm-adjust', 'm-recover'].forEach(closeModal);
});

(function () {
  const IDLE_MS = 5 * 60 * 1000;
  const DIM_AFTER = 5000;
  const DOUBLE_MS = 600;
  const RELEASE = new Date(2026, 10, 19, 0, 0, 0);
  const g = id => document.getElementById(id);
  const saver = g('saver');
  const dig = s => String(s).replace(/[0-9]/g, d => '۰۱۲۳۴۵۶۷۸۹'[d]);
  const p2 = n => String(n).padStart(2, '0');
  let last = Date.now(), active = false, leaving = false;
  let lastWake = 0, lastClick = 0, lastX = -1, lastY = -1;
  let dateFmt = null;
  try {
    dateFmt = new Intl.DateTimeFormat('fa-IR-u-ca-persian',
      {weekday: 'long', year: 'numeric', month: 'long', day: 'numeric'});
  } catch (e) {}

  function render() {
    const n = new Date();
    g('sv-hm').textContent = dig(p2(n.getHours()) + ':' + p2(n.getMinutes()));
    g('sv-s').textContent = dig(p2(n.getSeconds()));
    g('sv-date').textContent = dateFmt ? dateFmt.format(n) : n.toLocaleDateString();
    const diff = RELEASE.getTime() - n.getTime();
    if (diff <= 0) {
      g('sv-gta-cells').style.display = 'none';
      g('sv-gta-out').style.display = 'block';
    } else {
      const t = Math.floor(diff / 1000);
      g('g-d').textContent = dig(p2(Math.floor(t / 86400)));
      g('g-h').textContent = dig(p2(Math.floor((t % 86400) / 3600)));
      g('g-m').textContent = dig(p2(Math.floor((t % 3600) / 60)));
      g('g-s').textContent = dig(p2(t % 60));
    }
  }

  function setBright(on) { saver.classList.toggle('bright', on); }

  function show() {
    if (!ME) return;
    active = true; leaving = false;
    lastX = -1; lastY = -1; lastClick = 0;
    lastWake = Date.now();
    saver.classList.remove('leaving');
    render();
    saver.classList.add('active', 'bright');
    setIdlePill(false);
  }

  function hideNow() {
    active = false; leaving = false;
    last = Date.now();
    saver.classList.remove('active', 'bright', 'leaving');
    setIdlePill(true);
  }

  function leave() {
    if (!active || leaving) return;
    leaving = true;
    saver.classList.add('leaving');
    setTimeout(() => {
      hideNow();
      if (ME) go('dashboard', document.querySelector('.nav-btn'));
    }, 720);
  }

  function wake() {
    if (!active || leaving) return;
    lastWake = Date.now();
    setBright(true);
  }

  document.addEventListener('mousemove', e => {
    if (!active) { last = Date.now(); return; }
    if (lastX < 0) { lastX = e.clientX; lastY = e.clientY; return; }
    if (Math.hypot(e.clientX - lastX, e.clientY - lastY) > 4) {
      lastX = e.clientX; lastY = e.clientY;
      wake();
    }
  }, true);
  ['mousedown', 'touchstart', 'touchmove', 'scroll', 'wheel'].forEach(ev =>
    document.addEventListener(ev, () => { if (active) wake(); else last = Date.now(); },
      {capture: true, passive: true}));
  document.addEventListener('keydown', e => {
    if (!active) { last = Date.now(); return; }
    if (e.key === 'End') return;
    e.preventDefault(); e.stopPropagation();
    if (e.key === 'Escape') leave(); else wake();
  }, true);

  saver.addEventListener('click', () => {
    if (!active || leaving) return;
    const n = Date.now();
    if (n - lastClick < DOUBLE_MS) { lastClick = 0; leave(); }
    else { lastClick = n; wake(); }
  });

  setInterval(() => {
    if (active) {
      if (leaving) return;
      if (g('alarm') && g('alarm').classList.contains('active')) { hideNow(); return; }
      render();
      if (saver.classList.contains('bright') && Date.now() - lastWake > DIM_AFTER) setBright(false);
    } else if (ME && Date.now() - last >= IDLE_MS) {
      show();
    }
  }, 1000);

  window.__teckafIdle = { show: show };
})();

setInterval(tick, 1000);
setInterval(() => { if (ME) loadAll(); }, 5000);
bootStart();
</script>
</body>
</html>
'''

if __name__ == '__main__':
    url = 'http://127.0.0.1:5000'
    auto_open = True
    try:
        if sys.stdin and sys.stdin.isatty():
            ans = input('آیا مرورگر به صورت خودکار باز شود؟ (y/n): ').strip().lower()
            auto_open = ans not in ('n', 'no', 'خیر', 'نه', '0')
    except Exception:
        auto_open = True

    if auto_open:
        def open_browser():
            time.sleep(2)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=open_browser, daemon=True).start()
    else:
        print('آدرس برنامه: ' + url)
        print('این آدرس را در مرورگر خودت باز کن.')

    app.run(host='0.0.0.0', port=5000, debug=False, use_reloader=False)
