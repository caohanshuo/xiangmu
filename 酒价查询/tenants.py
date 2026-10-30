# -*- coding: utf-8 -*-
"""Owner accounts and physically isolated per-store SQLite databases."""
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime

from werkzeug.security import check_password_hash, generate_password_hash

import config

_lock = threading.RLock()
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,31}$")
#: 老板账号：3–64 位字母/数字/点/横线/下划线，允许纯数字。
_USER_RE = re.compile(r"^[A-Za-z0-9_.-]{3,64}$")
#: 老板密码：至少同时含字母与数字，无长度/字符种类限制（用户要求）。
_PASSWORD_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d).+$")


@contextmanager
def _connect():
    os.makedirs(os.path.dirname(os.path.abspath(config.OWNER_DATABASE)), exist_ok=True)
    conn = sqlite3.connect(config.OWNER_DATABASE, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=20000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ensure_registry():
    """Create owner registry and bootstrap the existing installation once."""
    with _lock, _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS owners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                pw_hash TEXT NOT NULL,
                shop_name TEXT NOT NULL,
                slug TEXT NOT NULL COLLATE NOCASE UNIQUE,
                db_path TEXT NOT NULL UNIQUE,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
        """)
        count = conn.execute("SELECT COUNT(*) FROM owners").fetchone()[0]
        if count == 0:
            existing_db = os.path.abspath(config.DEFAULT_STORE_DATABASE)
            conn.execute(
                "INSERT INTO owners(username,pw_hash,shop_name,slug,db_path,created_at) VALUES(?,?,?,?,?,?)",
                (config.DEFAULT_OWNER_USERNAME, generate_password_hash(config.ADMIN_PASS),
                 config.DEFAULT_SHOP_NAME, config.DEFAULT_TENANT_SLUG, existing_db,
                 datetime.now().strftime("%Y-%m-%d %H:%M")))
    try:
        os.chmod(config.OWNER_DATABASE, 0o600)
    except OSError:
        pass


def _row(row):
    return dict(row) if row else None


def get_by_slug(slug):
    ensure_registry()
    with _connect() as conn:
        return _row(conn.execute(
            "SELECT id,username,shop_name,slug,db_path,active,created_at FROM owners WHERE slug=? AND active=1",
            (str(slug or "").lower(),)).fetchone())


def list_active():
    """All opened storefronts, for the neutral platform landing page."""
    ensure_registry()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id,username,shop_name,slug,db_path,active,created_at FROM owners WHERE active=1 ORDER BY id"
        ).fetchall()
    return [_row(r) for r in rows]


def authenticate(username, password):
    ensure_registry()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM owners WHERE username=? AND active=1", (username,)).fetchone()
    return _row(row) if row and check_password_hash(row["pw_hash"], password) else None


def database_url(owner_or_slug):
    owner = owner_or_slug if isinstance(owner_or_slug, dict) else get_by_slug(owner_or_slug)
    if not owner:
        return None
    return "sqlite:///" + os.path.abspath(owner["db_path"]).replace("\\", "/")


def register(username, password, shop_name, slug):
    """Create owner plus a new empty business database; return owner dict."""
    username = str(username or "").strip()
    shop_name = str(shop_name or "").strip()
    slug = str(slug or "").strip().lower()
    if not _USER_RE.fullmatch(username):
        raise ValueError("老板账号需为 3–64 位字母、数字、点、横线或下划线（可纯数字）")
    if not _PASSWORD_RE.match(password or ""):
        raise ValueError("密码需同时包含字母和数字")
    if not shop_name or len(shop_name) > 40:
        raise ValueError("请填写 1–40 字的店铺名称")
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError("店铺代码需为 3–32 位小写字母、数字或横线")
    if not config.is_db_mode():
        raise ValueError("系统尚未开启独立数据库模式，暂时不能创建店铺")

    os.makedirs(config.TENANT_DATABASE_DIR, mode=0o700, exist_ok=True)
    db_path = os.path.abspath(os.path.join(config.TENANT_DATABASE_DIR, slug + ".db"))
    with _lock, _connect() as conn:
        # An orphaned file must never be silently attached to a new owner: it
        # could contain data from an earlier failed or manually removed store.
        if os.path.exists(db_path):
            raise ValueError("该店铺的数据文件已存在，请更换店铺代码")
        try:
            cur = conn.execute(
                "INSERT INTO owners(username,pw_hash,shop_name,slug,db_path,created_at) VALUES(?,?,?,?,?,?)",
                (username, generate_password_hash(password), shop_name, slug, db_path,
                 datetime.now().strftime("%Y-%m-%d %H:%M")))
        except sqlite3.IntegrityError:
            raise ValueError("老板账号或店铺代码已被使用")
        owner_id = cur.lastrowid

    # Build the tenant schema under an autonomous database transaction.  Owner
    # registration runs inside a request whose normal store transaction is
    # already bound to the default shop; reusing that request session here
    # would initialize sequences/categories in the wrong database.
    import db
    import store
    token = db.set_request_database(database_url(slug))
    try:
        store.provision_empty_store()
    except Exception:
        with _lock, _connect() as conn:
            conn.execute("DELETE FROM owners WHERE id=?", (owner_id,))
        if os.path.exists(db_path):
            os.remove(db_path)
        raise
    finally:
        db.reset_request_database(token)
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    return get_by_slug(slug)


def change_password(owner_id, old_password, new_password):
    if not _PASSWORD_RE.match(new_password or ""):
        raise ValueError("新密码需同时包含字母和数字")
    with _lock, _connect() as conn:
        row = conn.execute("SELECT pw_hash FROM owners WHERE id=? AND active=1", (owner_id,)).fetchone()
        if not row or not check_password_hash(row["pw_hash"], old_password):
            raise ValueError("当前密码不正确")
        conn.execute("UPDATE owners SET pw_hash=? WHERE id=?", (generate_password_hash(new_password), owner_id))
