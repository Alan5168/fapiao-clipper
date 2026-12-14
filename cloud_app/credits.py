"""Atomic SQLite WAL ledger for anonymous quotas, prepaid API keys, and redeem codes."""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

BJT = timezone(timedelta(hours=8))


def _now_bjt_iso() -> str:
    return datetime.now(BJT).isoformat(timespec="seconds")


def _today_bjt() -> str:
    return datetime.now(BJT).strftime("%Y-%m-%d")


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _connect(db_path: str) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0, isolation_level="IMMEDIATE")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_credits_db(db_path: str) -> None:
    with _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS api_keys (
                key_hash TEXT PRIMARY KEY,
                key_prefix TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                credits INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS credit_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key_hash TEXT NOT NULL,
                delta INTEGER NOT NULL,
                reason TEXT NOT NULL,
                ref_id TEXT UNIQUE,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily_anon_usage (
                ip_hash TEXT NOT NULL,
                day_bjt TEXT NOT NULL,
                digital_used INTEGER NOT NULL DEFAULT 0,
                vision_used INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (ip_hash, day_bjt)
            );

            CREATE TABLE IF NOT EXISTS redeem_codes (
                code_hash TEXT PRIMARY KEY,
                credits INTEGER NOT NULL,
                sku TEXT NOT NULL,
                redeemed_by_key_hash TEXT,
                redeemed_at TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS webhook_events (
                provider TEXT NOT NULL,
                event_id TEXT NOT NULL,
                processed_at TEXT NOT NULL,
                PRIMARY KEY (provider, event_id)
            );
            """
        )
        conn.commit()


def get_anon_usage(db_path: str, client_ip: str, day_bjt: Optional[str] = None) -> dict[str, int]:
    day = day_bjt or _today_bjt()
    ip_h = _hash_token(client_ip or "127.0.0.1")
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT digital_used, vision_used FROM daily_anon_usage WHERE ip_hash=? AND day_bjt=?",
            (ip_h, day),
        ).fetchone()
    if not row:
        return {"digital_used": 0, "vision_used": 0}
    return {"digital_used": int(row["digital_used"]), "vision_used": int(row["vision_used"])}


def consume_anon_quota(
    db_path: str,
    client_ip: str,
    tier: str,
    digital_limit: int,
    vision_limit: int,
    units: int = 1,
) -> tuple[bool, dict[str, int]]:
    """Atomically check and increment anonymous daily quota (BJT day)."""
    day = _today_bjt()
    ip_h = _hash_token(client_ip or "127.0.0.1")
    is_vision = tier == "vision_ocr"

    with _connect(db_path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO daily_anon_usage (ip_hash, day_bjt, digital_used, vision_used) VALUES (?, ?, 0, 0)",
            (ip_h, day),
        )
        row = conn.execute(
            "SELECT digital_used, vision_used FROM daily_anon_usage WHERE ip_hash=? AND day_bjt=?",
            (ip_h, day),
        ).fetchone()
        digital_used = int(row["digital_used"])
        vision_used = int(row["vision_used"])

        if is_vision:
            if vision_used + units > vision_limit:
                conn.rollback()
                return False, {
                    "digital_used": digital_used,
                    "vision_used": vision_used,
                    "digital_remaining": max(0, digital_limit - digital_used),
                    "vision_remaining": max(0, vision_limit - vision_used),
                }
            vision_used += units
            conn.execute(
                "UPDATE daily_anon_usage SET vision_used=? WHERE ip_hash=? AND day_bjt=?",
                (vision_used, ip_h, day),
            )
        else:
            if digital_used + units > digital_limit:
                conn.rollback()
                return False, {
                    "digital_used": digital_used,
                    "vision_used": vision_used,
                    "digital_remaining": max(0, digital_limit - digital_used),
                    "vision_remaining": max(0, vision_limit - vision_used),
                }
            digital_used += units
            conn.execute(
                "UPDATE daily_anon_usage SET digital_used=? WHERE ip_hash=? AND day_bjt=?",
                (digital_used, ip_h, day),
            )
        conn.commit()

    return True, {
        "digital_used": digital_used,
        "vision_used": vision_used,
        "digital_remaining": max(0, digital_limit - digital_used),
        "vision_remaining": max(0, vision_limit - vision_used),
    }


def mint_api_key(
    db_path: str,
    credits: int,
    label: str = "",
    ref_id: Optional[str] = None,
) -> dict[str, Any]:
    """Mint a new prepaid API key (`fp_live_...`) with initial credits."""
    raw_key = f"fp_live_{secrets.token_urlsafe(24)}"
    key_hash = _hash_token(raw_key)
    prefix = raw_key[:14]
    now = _now_bjt_iso()
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, label, credits, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (key_hash, prefix, label, int(credits), now, now),
        )
        if credits:
            conn.execute(
                "INSERT INTO credit_transactions (key_hash, delta, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (key_hash, int(credits), "mint", ref_id, now),
            )
        conn.commit()
    return {"api_key": raw_key, "key_prefix": prefix, "credits": int(credits)}


def add_credits(
    db_path: str,
    raw_key: str,
    credits: int,
    reason: str = "topup",
    ref_id: Optional[str] = None,
) -> Optional[int]:
    key_hash = _hash_token(raw_key)
    now = _now_bjt_iso()
    with _connect(db_path) as conn:
        row = conn.execute("SELECT credits FROM api_keys WHERE key_hash=?", (key_hash,)).fetchone()
        if not row:
            return None
        new_bal = int(row["credits"]) + int(credits)
        conn.execute(
            "UPDATE api_keys SET credits=?, updated_at=? WHERE key_hash=?",
            (new_bal, now, key_hash),
        )
        conn.execute(
            "INSERT INTO credit_transactions (key_hash, delta, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (key_hash, int(credits), reason, ref_id, now),
        )
        conn.commit()
    return new_bal


def consume_credits(
    db_path: str,
    raw_key: str,
    amount: int,
    reason: str = "api_usage",
) -> tuple[bool, Optional[int]]:
    """Atomically deduct credits from a prepaid API key. Returns (ok, remaining_balance)."""
    key_hash = _hash_token(raw_key)
    now = _now_bjt_iso()
    with _connect(db_path) as conn:
        row = conn.execute("SELECT credits FROM api_keys WHERE key_hash=?", (key_hash,)).fetchone()
        if not row:
            return False, None
        current = int(row["credits"])
        if current < amount:
            conn.rollback()
            return False, current
        new_bal = current - int(amount)
        conn.execute(
            "UPDATE api_keys SET credits=?, updated_at=? WHERE key_hash=?",
            (new_bal, now, key_hash),
        )
        conn.execute(
            "INSERT INTO credit_transactions (key_hash, delta, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (key_hash, -int(amount), reason, None, now),
        )
        conn.commit()
    return True, new_bal


def get_balance(db_path: str, raw_key: str) -> Optional[dict[str, Any]]:
    key_hash = _hash_token(raw_key)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT key_prefix, label, credits, created_at, updated_at FROM api_keys WHERE key_hash=?",
            (key_hash,),
        ).fetchone()
    if not row:
        return None
    return dict(row)


def create_redeem_code(
    db_path: str,
    credits: int,
    sku: str = "pack_100",
    raw_code: Optional[str] = None,
) -> str:
    code = raw_code or f"FP-{secrets.token_hex(4).upper()}-{secrets.token_hex(4).upper()}"
    code_hash = _hash_token(code)
    now = _now_bjt_iso()
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO redeem_codes (code_hash, credits, sku, created_at) VALUES (?, ?, ?, ?)",
            (code_hash, int(credits), sku, now),
        )
        conn.commit()
    return code


def redeem_code(
    db_path: str,
    code: str,
    existing_api_key: Optional[str] = None,
) -> tuple[bool, dict[str, Any]]:
    """Atomically redeem a single-use code into an existing key or mint a new key."""
    code_hash = _hash_token(code.strip())
    now = _now_bjt_iso()
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT credits, sku, redeemed_at FROM redeem_codes WHERE code_hash=?",
            (code_hash,),
        ).fetchone()
        if not row:
            return False, {"error": "Invalid redeem code"}
        if row["redeemed_at"] is not None:
            return False, {"error": "Redeem code already used"}

        credits = int(row["credits"])
        sku = str(row["sku"])

        if existing_api_key:
            key_hash = _hash_token(existing_api_key)
            key_row = conn.execute("SELECT key_prefix, credits FROM api_keys WHERE key_hash=?", (key_hash,)).fetchone()
            if not key_row:
                return False, {"error": "Target API key not found"}
            new_bal = int(key_row["credits"]) + credits
            conn.execute(
                "UPDATE api_keys SET credits=?, updated_at=? WHERE key_hash=?",
                (new_bal, now, key_hash),
            )
            conn.execute(
                "INSERT INTO credit_transactions (key_hash, delta, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (key_hash, credits, f"redeem:{sku}", f"redeem:{code_hash}", now),
            )
            result_payload = {
                "api_key": None,
                "key_prefix": key_row["key_prefix"],
                "credits_added": credits,
                "credits": new_bal,
            }
        else:
            raw_key = f"fp_live_{secrets.token_urlsafe(24)}"
            key_hash = _hash_token(raw_key)
            prefix = raw_key[:14]
            conn.execute(
                "INSERT INTO api_keys (key_hash, key_prefix, label, credits, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (key_hash, prefix, f"redeem:{sku}", credits, now, now),
            )
            conn.execute(
                "INSERT INTO credit_transactions (key_hash, delta, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (key_hash, credits, f"redeem:{sku}", f"redeem:{code_hash}", now),
            )
            result_payload = {
                "api_key": raw_key,
                "key_prefix": prefix,
                "credits_added": credits,
                "credits": credits,
            }

        conn.execute(
            "UPDATE redeem_codes SET redeemed_by_key_hash=?, redeemed_at=? WHERE code_hash=?",
            (key_hash, now, code_hash),
        )
        conn.commit()

    return True, result_payload


def record_webhook_once(db_path: str, provider: str, event_id: str) -> bool:
    """Return True if this (provider, event_id) is new, False if already processed."""
    now = _now_bjt_iso()
    with _connect(db_path) as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO webhook_events (provider, event_id, processed_at) VALUES (?, ?, ?)",
            (provider, event_id, now),
        )
        conn.commit()
        return cur.rowcount > 0
