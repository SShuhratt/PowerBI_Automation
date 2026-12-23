"""
growth_store.py - Encrypted SQLite WAL Store for Subscriptions, Payments,
Real-Time User Interactions & Transactional Email Logs.

All PII (emails, names, references, event properties) is encrypted at rest
using AES-256-GCM from security_vault.py, with HMAC-SHA256 blind indexes
for lookups. Safe across multi-worker Gunicorn deployments via SQLite WAL.
"""

import os
import time
import uuid
import random
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from security_vault import (
    encrypt_json,
    decrypt_json,
    blind_index_email,
    normalize_email,
)

UZS_DEFAULT_RATE = 12850.0
PLAN_PRICES_USD = {
    "starter": 0.0,
    "pro": 19.0,
    "business": 59.0,
}
VALID_PLANS = ("starter", "pro", "business")
VALID_SUB_STATUSES = ("free", "trialing", "active", "expired", "canceled")
VALID_PAYMENT_STATUSES = ("paid", "pending", "refunded", "failed")


def _safe_decrypt(payload: Optional[str], aad: bytes) -> Dict[str, Any]:
    if not payload:
        return {}
    try:
        res = decrypt_json(payload, aad=aad)
        return res if isinstance(res, dict) else {}
    except Exception:
        return {}


class GrowthStore:
    """Multi-worker safe encrypted billing, subscription, telemetry & email log store."""

    def __init__(self, db_path: Optional[str] = None):
        if not db_path:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            db_dir = os.path.join(base_dir, ".sessions")
            os.makedirs(db_dir, exist_ok=True)
            db_path = os.path.join(db_dir, "growth.db")
        self.db_path = db_path
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self):
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    email_hash TEXT PRIMARY KEY,
                    plan TEXT NOT NULL DEFAULT 'starter',
                    status TEXT NOT NULL DEFAULT 'free',
                    billing_cycle TEXT NOT NULL DEFAULT 'monthly',
                    no_card_required INTEGER NOT NULL DEFAULT 1,
                    auto_renew INTEGER NOT NULL DEFAULT 0,
                    trial_used INTEGER NOT NULL DEFAULT 0,
                    started_at REAL NOT NULL,
                    current_period_end REAL,
                    reminder_7d_sent_at REAL,
                    reminder_3d_sent_at REAL,
                    reminder_1d_sent_at REAL,
                    expired_notice_sent_at REAL,
                    updated_at REAL NOT NULL,
                    encrypted_meta TEXT NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_status_end ON subscriptions(status, current_period_end);")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS payments (
                    payment_id TEXT PRIMARY KEY,
                    email_hash TEXT NOT NULL,
                    plan TEXT NOT NULL,
                    amount_usd REAL NOT NULL,
                    amount_uzs REAL NOT NULL DEFAULT 0,
                    currency TEXT NOT NULL DEFAULT 'USD',
                    status TEXT NOT NULL DEFAULT 'paid',
                    provider TEXT NOT NULL DEFAULT 'manual',
                    period_months INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    encrypted_meta TEXT NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pay_created ON payments(created_at DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pay_status ON payments(status);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pay_email ON payments(email_hash);")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_events (
                    event_id TEXT PRIMARY KEY,
                    visitor_id TEXT NOT NULL,
                    email_hash TEXT,
                    user_segment TEXT NOT NULL DEFAULT 'anonymous',
                    event_type TEXT NOT NULL,
                    page TEXT NOT NULL,
                    section TEXT NOT NULL DEFAULT '',
                    feature TEXT NOT NULL DEFAULT '',
                    device TEXT NOT NULL DEFAULT 'desktop',
                    lang TEXT NOT NULL DEFAULT 'en',
                    created_at REAL NOT NULL,
                    encrypted_props TEXT
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ev_created ON user_events(created_at DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ev_seg_created ON user_events(user_segment, created_at);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ev_psf ON user_events(page, section, feature);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ev_email ON user_events(email_hash);")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS email_logs (
                    log_id TEXT PRIMARY KEY,
                    email_hash TEXT NOT NULL,
                    email_type TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    status TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    error TEXT,
                    created_at REAL NOT NULL,
                    encrypted_meta TEXT NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_email_created ON email_logs(created_at DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_email_type ON email_logs(email_type);")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS p2p_payment_intents (
                    intent_id TEXT PRIMARY KEY,
                    email_hash TEXT NOT NULL,
                    plan TEXT NOT NULL,
                    billing_cycle TEXT NOT NULL DEFAULT 'monthly',
                    period_months INTEGER NOT NULL DEFAULT 1,
                    amount_usd REAL NOT NULL,
                    base_amount_uzs INTEGER NOT NULL,
                    offset_uzs INTEGER NOT NULL DEFAULT 0,
                    exact_amount_uzs INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    receipt_sha256 TEXT,
                    receipt_tx_id TEXT,
                    matched_humo_tx_id TEXT,
                    payment_id TEXT,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    encrypted_meta TEXT NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_p2p_status_exact ON p2p_payment_intents(status, exact_amount_uzs);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_p2p_email_created ON p2p_payment_intents(email_hash, created_at DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_p2p_receipt_sha ON p2p_payment_intents(receipt_sha256);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_p2p_receipt_tx ON p2p_payment_intents(receipt_tx_id);")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS humo_incoming_txs (
                    tx_id TEXT PRIMARY KEY,
                    raw_hash TEXT NOT NULL UNIQUE,
                    card_last4 TEXT NOT NULL,
                    amount_uzs REAL NOT NULL,
                    tx_timestamp REAL NOT NULL,
                    matched_intent_id TEXT,
                    created_at REAL NOT NULL,
                    encrypted_meta TEXT NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_humo_match ON humo_incoming_txs(card_last4, matched_intent_id, amount_uzs);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_humo_created ON humo_incoming_txs(created_at DESC);")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS trial_claims (
                    canonical_hash TEXT PRIMARY KEY,
                    email_hash TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
            """)

    # ------------------------------------------------------------------
    # Subscriptions & Free Trial
    # ------------------------------------------------------------------
    def _row_to_subscription(self, row: tuple, now: Optional[float] = None) -> Dict[str, Any]:
        ts = float(now) if now is not None else time.time()
        (
            email_hash, plan, status, billing_cycle, no_card, auto_renew, trial_used,
            started_at, current_period_end, r7, r3, r1, exp_sent, updated_at, enc_meta
        ) = row
        meta = _safe_decrypt(enc_meta, f"sub:{email_hash}".encode("ascii"))
        eff_status = status
        if eff_status in ("trialing", "active") and current_period_end and current_period_end <= ts:
            eff_status = "expired"
        days_left = None
        if current_period_end is not None:
            days_left = round((current_period_end - ts) / 86400.0, 2)
        return {
            "email_hash": email_hash,
            "email": normalize_email(meta.get("email", "")),
            "full_name": (meta.get("full_name") or "").strip(),
            "lang": meta.get("lang") or "en",
            "notes": meta.get("notes") or "",
            "plan": plan,
            "status": eff_status,
            "stored_status": status,
            "billing_cycle": billing_cycle,
            "no_card_required": bool(no_card),
            "auto_renew": bool(auto_renew),
            "trial_used": bool(trial_used),
            "started_at": started_at,
            "current_period_end": current_period_end,
            "days_left": days_left,
            "reminder_7d_sent_at": r7,
            "reminder_3d_sent_at": r3,
            "reminder_1d_sent_at": r1,
            "expired_notice_sent_at": exp_sent,
            "updated_at": updated_at,
        }

    def get_subscription(self, email: Optional[str], now: Optional[float] = None) -> Dict[str, Any]:
        ts = float(now) if now is not None else time.time()
        norm_email = normalize_email(email or "")
        if not norm_email:
            return {
                "email_hash": "",
                "email": "",
                "full_name": "",
                "lang": "en",
                "plan": "starter",
                "status": "free",
                "billing_cycle": "monthly",
                "no_card_required": True,
                "auto_renew": False,
                "trial_used": False,
                "started_at": None,
                "current_period_end": None,
                "days_left": None,
            }
        e_hash = blind_index_email(norm_email)
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT email_hash, plan, status, billing_cycle, no_card_required, auto_renew,
                       trial_used, started_at, current_period_end, reminder_7d_sent_at,
                       reminder_3d_sent_at, reminder_1d_sent_at, expired_notice_sent_at,
                       updated_at, encrypted_meta
                FROM subscriptions WHERE email_hash = ?;
                """,
                (e_hash,),
            ).fetchone()
            if not row:
                return {
                    "email_hash": e_hash,
                    "email": norm_email,
                    "full_name": "",
                    "lang": "en",
                    "plan": "starter",
                    "status": "free",
                    "billing_cycle": "monthly",
                    "no_card_required": True,
                    "auto_renew": False,
                    "trial_used": False,
                    "started_at": None,
                    "current_period_end": None,
                    "days_left": None,
                }
            sub = self._row_to_subscription(row, now=ts)
            if sub["stored_status"] in ("trialing", "active") and sub["status"] == "expired":
                conn.execute(
                    "UPDATE subscriptions SET status = 'expired', updated_at = ? WHERE email_hash = ?;",
                    (ts, e_hash),
                )
                sub["stored_status"] = "expired"
            return sub

    def get_user_segment(self, email: Optional[str]) -> str:
        norm_email = normalize_email(email or "")
        if not norm_email:
            return "anonymous"
        sub = self.get_subscription(norm_email)
        if sub["status"] == "active" and sub["plan"] in ("pro", "business"):
            return "paid"
        if sub["status"] == "trialing":
            return "trial"
        return "free"

    def activate_free_trial(
        self,
        email: str,
        full_name: str = "",
        plan: str = "pro",
        days: int = 30,
        lang: str = "en",
    ) -> Tuple[bool, Dict[str, Any]]:
        norm_email = normalize_email(email)
        if not norm_email:
            return False, {"error": "Email is required to activate the free trial."}
        e_hash = blind_index_email(norm_email)
        try:
            from p2p_payments import canonical_trial_email
            canon_email = canonical_trial_email(norm_email)
        except Exception:
            canon_email = norm_email
        canon_hash = blind_index_email(canon_email)
        chosen_plan = plan if plan in ("pro", "business") else "pro"
        now = time.time()
        period_end = now + (max(1, int(days)) * 86400.0)

        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            claimed = conn.execute(
                "SELECT 1 FROM trial_claims WHERE canonical_hash = ?;",
                (canon_hash,),
            ).fetchone()
            if claimed:
                conn.execute("ROLLBACK;")
                return False, {"error": "A free trial has already been claimed for this email address."}
            row = conn.execute(
                """
                SELECT email_hash, plan, status, billing_cycle, no_card_required, auto_renew,
                       trial_used, started_at, current_period_end, reminder_7d_sent_at,
                       reminder_3d_sent_at, reminder_1d_sent_at, expired_notice_sent_at,
                       updated_at, encrypted_meta
                FROM subscriptions WHERE email_hash = ?;
                """,
                (e_hash,),
            ).fetchone()
            if row:
                existing = self._row_to_subscription(row, now=now)
                if existing["status"] == "active" and existing["plan"] in ("pro", "business"):
                    conn.execute("ROLLBACK;")
                    return False, {"error": "You already have an active paid subscription.", "subscription": existing}
                if existing["trial_used"]:
                    conn.execute("ROLLBACK;")
                    return False, {"error": "Your 1-month free trial has already been used for this account.", "subscription": existing}
                meta = {
                    "email": norm_email,
                    "full_name": (full_name or existing.get("full_name") or "").strip(),
                    "lang": lang or existing.get("lang") or "en",
                    "notes": "Exit-intent 1-month free trial (no card, no auto-withdraw)",
                }
                enc_meta = encrypt_json(meta, aad=f"sub:{e_hash}".encode("ascii"))
                conn.execute(
                    """
                    UPDATE subscriptions
                    SET plan = ?, status = 'trialing', billing_cycle = 'trial_30d',
                        no_card_required = 1, auto_renew = 0, trial_used = 1,
                        started_at = ?, current_period_end = ?,
                        reminder_7d_sent_at = NULL, reminder_3d_sent_at = NULL,
                        reminder_1d_sent_at = NULL, expired_notice_sent_at = NULL,
                        updated_at = ?, encrypted_meta = ?
                    WHERE email_hash = ?;
                    """,
                    (chosen_plan, now, period_end, now, enc_meta, e_hash),
                )
            else:
                meta = {
                    "email": norm_email,
                    "full_name": (full_name or "").strip(),
                    "lang": lang or "en",
                    "notes": "Exit-intent 1-month free trial (no card, no auto-withdraw)",
                }
                enc_meta = encrypt_json(meta, aad=f"sub:{e_hash}".encode("ascii"))
                conn.execute(
                    """
                    INSERT INTO subscriptions (
                        email_hash, plan, status, billing_cycle, no_card_required, auto_renew,
                        trial_used, started_at, current_period_end,
                        reminder_7d_sent_at, reminder_3d_sent_at, reminder_1d_sent_at, expired_notice_sent_at,
                        updated_at, encrypted_meta
                    ) VALUES (?, ?, 'trialing', 'trial_30d', 1, 0, 1, ?, ?, NULL, NULL, NULL, NULL, ?, ?);
                    """,
                    (e_hash, chosen_plan, now, period_end, now, enc_meta),
                )
            conn.execute(
                "INSERT INTO trial_claims (canonical_hash, email_hash, created_at) VALUES (?, ?, ?);",
                (canon_hash, e_hash, now),
            )
            conn.execute("COMMIT;")

        return True, self.get_subscription(norm_email, now=now)

    def upsert_subscription(
        self,
        email: str,
        plan: str = "pro",
        status: str = "active",
        period_days: Optional[int] = 30,
        billing_cycle: str = "monthly",
        auto_renew: bool = False,
        no_card_required: bool = True,
        full_name: str = "",
        lang: str = "en",
        notes: str = "",
        trial_used: Optional[bool] = None,
        current_period_end_override: Optional[float] = None,
        reset_period: bool = False,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(now) if now is not None else time.time()
        norm_email = normalize_email(email)
        e_hash = blind_index_email(norm_email)
        p = plan if plan in VALID_PLANS else "pro"
        st = status if status in VALID_SUB_STATUSES else "active"

        existing = self.get_subscription(norm_email, now=ts)
        if current_period_end_override is not None:
            period_end = float(current_period_end_override)
        elif st in ("free", "canceled"):
            period_end = None
        elif period_days is not None:
            base = ts
            if not reset_period and existing.get("current_period_end") and existing["current_period_end"] > ts and st == "active":
                base = existing["current_period_end"]
            period_end = base + (int(period_days) * 86400.0)
        else:
            period_end = existing.get("current_period_end")

        eff_trial_used = int(bool(trial_used)) if trial_used is not None else int(bool(existing.get("trial_used") or st == "trialing"))
        meta = {
            "email": norm_email,
            "full_name": (full_name or existing.get("full_name") or "").strip(),
            "lang": lang or existing.get("lang") or "en",
            "notes": notes or existing.get("notes") or "",
        }
        enc_meta = encrypt_json(meta, aad=f"sub:{e_hash}".encode("ascii"))

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO subscriptions (
                    email_hash, plan, status, billing_cycle, no_card_required, auto_renew,
                    trial_used, started_at, current_period_end,
                    reminder_7d_sent_at, reminder_3d_sent_at, reminder_1d_sent_at, expired_notice_sent_at,
                    updated_at, encrypted_meta
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?, ?)
                ON CONFLICT(email_hash) DO UPDATE SET
                    plan = excluded.plan,
                    status = excluded.status,
                    billing_cycle = excluded.billing_cycle,
                    no_card_required = excluded.no_card_required,
                    auto_renew = excluded.auto_renew,
                    trial_used = excluded.trial_used,
                    current_period_end = excluded.current_period_end,
                    reminder_7d_sent_at = NULL,
                    reminder_3d_sent_at = NULL,
                    reminder_1d_sent_at = NULL,
                    expired_notice_sent_at = NULL,
                    updated_at = excluded.updated_at,
                    encrypted_meta = excluded.encrypted_meta;
                """,
                (
                    e_hash, p, st, billing_cycle, int(bool(no_card_required)), int(bool(auto_renew)),
                    eff_trial_used, existing.get("started_at") or ts, period_end, ts, enc_meta,
                ),
            )
        return self.get_subscription(norm_email, now=ts)

    # ------------------------------------------------------------------
    # Payments
    # ------------------------------------------------------------------
    def record_payment(
        self,
        email: str,
        plan: str = "pro",
        amount_usd: Optional[float] = None,
        currency: str = "USD",
        amount_uzs: Optional[float] = None,
        status: str = "paid",
        provider: str = "manual",
        period_months: int = 1,
        full_name: str = "",
        reference: str = "",
        lang: str = "en",
        activate_subscription: bool = True,
        reset_period: bool = False,
        upgrade_meta: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        ts = float(now) if now is not None else time.time()
        norm_email = normalize_email(email)
        e_hash = blind_index_email(norm_email)
        p = plan if plan in VALID_PLANS else "pro"
        st = status if status in VALID_PAYMENT_STATUSES else "paid"
        curr = "UZS" if str(currency or "USD").upper() == "UZS" else "USD"
        months = max(1, min(36, int(period_months or 1)))

        if amount_usd is None and amount_uzs is None:
            usd_val = PLAN_PRICES_USD.get(p, 19.0) * months
            uzs_val = round(usd_val * UZS_DEFAULT_RATE)
        elif amount_usd is not None and amount_uzs is None:
            usd_val = max(0.0, float(amount_usd))
            uzs_val = round(usd_val * UZS_DEFAULT_RATE)
        elif amount_usd is None and amount_uzs is not None:
            uzs_val = max(0.0, float(amount_uzs))
            usd_val = round(uzs_val / UZS_DEFAULT_RATE, 2)
        else:
            usd_val = max(0.0, float(amount_usd))
            uzs_val = max(0.0, float(amount_uzs))

        payment_id = f"pay_{uuid.uuid4().hex[:12]}"
        meta = {
            "email": norm_email,
            "full_name": (full_name or "").strip(),
            "reference": (reference or "").strip(),
            "lang": lang or "en",
        }
        if upgrade_meta:
            meta["upgrade"] = dict(upgrade_meta)
        enc_meta = encrypt_json(meta, aad=f"pay:{payment_id}".encode("ascii"))

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO payments (
                    payment_id, email_hash, plan, amount_usd, amount_uzs, currency,
                    status, provider, period_months, created_at, encrypted_meta
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (payment_id, e_hash, p, round(usd_val, 2), round(uzs_val, 0), curr, st, provider, months, ts, enc_meta),
            )

        sub = None
        if st == "paid" and activate_subscription:
            sub = self.upsert_subscription(
                email=norm_email,
                plan=p,
                status="active",
                period_days=months * 30,
                billing_cycle="annual" if months >= 12 else "monthly",
                auto_renew=False,
                no_card_required=False,
                full_name=full_name,
                lang=lang,
                notes=f"Payment {payment_id} ({provider})",
                reset_period=reset_period,
                now=ts,
            )

        payment = {
            "payment_id": payment_id,
            "email_hash": e_hash,
            "email": norm_email,
            "full_name": meta["full_name"],
            "reference": meta["reference"],
            "plan": p,
            "amount_usd": round(usd_val, 2),
            "amount_uzs": round(uzs_val, 0),
            "currency": curr,
            "status": st,
            "provider": provider,
            "period_months": months,
            "created_at": ts,
        }
        return payment, sub

    # ------------------------------------------------------------------
    # Real-Time Event Tracking
    # ------------------------------------------------------------------
    def record_event(
        self,
        visitor_id: str,
        event_type: str,
        page: str,
        section: str = "",
        feature: str = "",
        email: Optional[str] = None,
        device: str = "desktop",
        lang: str = "en",
        props: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(now) if now is not None else time.time()
        norm_email = normalize_email(email or "")
        e_hash = blind_index_email(norm_email) if norm_email else None
        segment = self.get_user_segment(norm_email) if norm_email else "anonymous"
        ev_id = uuid.uuid4().hex
        vid = str(visitor_id or "server")[:64]
        ev_type = str(event_type or "interaction")[:48]
        pg = str(page or "/")[:80]
        sec = str(section or "")[:64]
        feat = str(feature or "")[:80]
        dev = str(device or "desktop")[:24]
        lg = str(lang or "en")[:8]
        payload_props = dict(props or {})
        if norm_email:
            payload_props["_email"] = norm_email
        enc_props = encrypt_json(payload_props, aad=f"ev:{ev_id}".encode("ascii"))

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO user_events (
                    event_id, visitor_id, email_hash, user_segment, event_type,
                    page, section, feature, device, lang, created_at, encrypted_props
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (ev_id, vid, e_hash, segment, ev_type, pg, sec, feat, dev, lg, ts, enc_props),
            )

        return {
            "event_id": ev_id,
            "visitor_id": vid,
            "email": norm_email,
            "user_segment": segment,
            "event_type": ev_type,
            "page": pg,
            "section": sec,
            "feature": feat,
            "device": dev,
            "lang": lg,
            "created_at": ts,
            "props": {k: v for k, v in payload_props.items() if k != "_email"},
        }

    # ------------------------------------------------------------------
    # Email Logs & Renewal Reminder Discovery
    # ------------------------------------------------------------------
    def log_email(
        self,
        email: str,
        email_type: str,
        subject: str,
        status: str,
        provider: str,
        error: str = "",
        meta: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(now) if now is not None else time.time()
        norm_email = normalize_email(email)
        e_hash = blind_index_email(norm_email) if norm_email else ""
        log_id = f"eml_{uuid.uuid4().hex[:12]}"
        payload = dict(meta or {})
        payload["email"] = norm_email
        enc_meta = encrypt_json(payload, aad=f"eml:{log_id}".encode("ascii"))

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO email_logs (
                    log_id, email_hash, email_type, subject, status, provider, error, created_at, encrypted_meta
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (log_id, e_hash, str(email_type)[:40], str(subject)[:200], str(status)[:40], str(provider)[:32], str(error or "")[:300], ts, enc_meta),
            )
        return {
            "log_id": log_id,
            "email": norm_email,
            "email_type": email_type,
            "subject": subject,
            "status": status,
            "provider": provider,
            "error": error,
            "created_at": ts,
        }

    def list_email_logs(
        self,
        limit: int = 100,
        email_type: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses = []
        params: List[Any] = []
        if email_type and email_type != "all":
            clauses.append("email_type = ?")
            params.append(email_type)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(500, int(limit))))
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT log_id, email_hash, email_type, subject, status, provider, error, created_at, encrypted_meta
                FROM email_logs {where}
                ORDER BY created_at DESC LIMIT ?;
                """,
                params,
            ).fetchall()
        out = []
        for log_id, e_hash, etype, subj, st, prov, err, created_at, enc_meta in rows:
            meta = _safe_decrypt(enc_meta, f"eml:{log_id}".encode("ascii"))
            out.append({
                "log_id": log_id,
                "email_hash": e_hash,
                "email": normalize_email(meta.get("email", "")),
                "email_type": etype,
                "subject": subj,
                "status": st,
                "provider": prov,
                "error": err or "",
                "created_at": created_at,
                "meta": {k: v for k, v in meta.items() if k != "email"},
            })
        return out

    def list_due_reminders(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Find active/trial subscriptions due for 7d, 3d, 1d, or expired notification."""
        ts = float(now) if now is not None else time.time()
        due: List[Dict[str, Any]] = []
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT email_hash, plan, status, billing_cycle, no_card_required, auto_renew,
                       trial_used, started_at, current_period_end, reminder_7d_sent_at,
                       reminder_3d_sent_at, reminder_1d_sent_at, expired_notice_sent_at,
                       updated_at, encrypted_meta
                FROM subscriptions
                WHERE status IN ('active', 'trialing') AND current_period_end IS NOT NULL;
                """
            ).fetchall()
        for row in rows:
            # Parse without mutating status prematurely
            (
                email_hash, plan, status, billing_cycle, no_card, auto_renew, trial_used,
                started_at, period_end, r7, r3, r1, exp_sent, updated_at, enc_meta
            ) = row
            meta = _safe_decrypt(enc_meta, f"sub:{email_hash}".encode("ascii"))
            email = normalize_email(meta.get("email", ""))
            if not email:
                continue
            days_left = (period_end - ts) / 86400.0
            stage = None
            if days_left <= 0 and not exp_sent:
                stage = "expired"
            elif 0 < days_left <= 1.0 and not r1:
                stage = "1d"
            elif 1.0 < days_left <= 3.0 and not r3:
                stage = "3d"
            elif 3.0 < days_left <= 7.0 and not r7:
                stage = "7d"
            if stage:
                due.append({
                    "email_hash": email_hash,
                    "email": email,
                    "full_name": (meta.get("full_name") or "").strip(),
                    "lang": meta.get("lang") or "en",
                    "plan": plan,
                    "status": status,
                    "current_period_end": period_end,
                    "days_left": round(max(0.0, days_left), 1),
                    "stage": stage,
                })
        return due

    def mark_reminder_sent(self, email_hash: str, stage: str, sent_at: Optional[float] = None) -> None:
        ts = float(sent_at) if sent_at is not None else time.time()
        col_map = {
            "7d": "reminder_7d_sent_at",
            "3d": "reminder_3d_sent_at",
            "1d": "reminder_1d_sent_at",
            "expired": "expired_notice_sent_at",
        }
        col = col_map.get(stage)
        if not col:
            return
        with self._conn() as conn:
            if stage == "expired":
                conn.execute(
                    f"UPDATE subscriptions SET {col} = ?, status = 'expired', updated_at = ? WHERE email_hash = ?;",
                    (ts, ts, email_hash),
                )
            else:
                conn.execute(
                    f"UPDATE subscriptions SET {col} = ?, updated_at = ? WHERE email_hash = ?;",
                    (ts, ts, email_hash),
                )

    # ------------------------------------------------------------------
    # Admin Queries & Aggregations
    # ------------------------------------------------------------------
    def _all_subscriptions_map(self, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        ts = float(now) if now is not None else time.time()
        out: Dict[str, Dict[str, Any]] = {}
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT email_hash, plan, status, billing_cycle, no_card_required, auto_renew,
                       trial_used, started_at, current_period_end, reminder_7d_sent_at,
                       reminder_3d_sent_at, reminder_1d_sent_at, expired_notice_sent_at,
                       updated_at, encrypted_meta
                FROM subscriptions;
                """
            ).fetchall()
        for row in rows:
            sub = self._row_to_subscription(row, now=ts)
            out[sub["email_hash"]] = sub
        return out

    def get_admin_payments(self, filters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        flt = filters or {}
        clauses = []
        params: List[Any] = []
        if flt.get("since_ts"):
            clauses.append("created_at >= ?")
            params.append(float(flt["since_ts"]))
        if flt.get("until_ts"):
            clauses.append("created_at <= ?")
            params.append(float(flt["until_ts"]))
        if flt.get("plan") and flt["plan"] != "all":
            clauses.append("plan = ?")
            params.append(flt["plan"])
        if flt.get("payment_status") and flt["payment_status"] != "all":
            clauses.append("status = ?")
            params.append(flt["payment_status"])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        search = (flt.get("search") or "").strip().lower()

        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT payment_id, email_hash, plan, amount_usd, amount_uzs, currency,
                       status, provider, period_months, created_at, encrypted_meta
                FROM payments {where}
                ORDER BY created_at DESC LIMIT 500;
                """,
                params,
            ).fetchall()

        payments = []
        total_usd = 0.0
        total_uzs = 0.0
        paid_count = 0
        for pid, e_hash, plan, amt_usd, amt_uzs, curr, st, prov, months, created_at, enc_meta in rows:
            meta = _safe_decrypt(enc_meta, f"pay:{pid}".encode("ascii"))
            email = normalize_email(meta.get("email", ""))
            ref = meta.get("reference") or ""
            fname = meta.get("full_name") or ""
            if search and (search not in email and search not in ref.lower() and search not in fname.lower() and search not in pid.lower()):
                continue
            item = {
                "payment_id": pid,
                "email_hash": e_hash,
                "email": email,
                "full_name": fname,
                "reference": ref,
                "plan": plan,
                "amount_usd": round(float(amt_usd), 2),
                "amount_uzs": round(float(amt_uzs), 0),
                "currency": curr,
                "status": st,
                "provider": prov,
                "period_months": int(months),
                "created_at": created_at,
            }
            payments.append(item)
            if st == "paid":
                total_usd += float(amt_usd)
                total_uzs += float(amt_uzs)
                paid_count += 1

        return {
            "payments": payments,
            "summary": {
                "count": len(payments),
                "paid_count": paid_count,
                "total_revenue_usd": round(total_usd, 2),
                "total_revenue_uzs": round(total_uzs, 0),
            },
        }

    def get_admin_users(
        self,
        users_list: List[Dict[str, Any]],
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        flt = filters or {}
        now = time.time()
        subs_map = self._all_subscriptions_map(now=now)

        # Aggregate event counts and payment totals per email_hash
        ev_counts: Dict[str, int] = {}
        ev_last: Dict[str, float] = {}
        pay_totals: Dict[str, float] = {}
        with self._conn() as conn:
            for e_hash, cnt, max_ts in conn.execute(
                "SELECT email_hash, COUNT(*), MAX(created_at) FROM user_events WHERE email_hash IS NOT NULL GROUP BY email_hash;"
            ).fetchall():
                ev_counts[e_hash] = int(cnt)
                ev_last[e_hash] = float(max_ts or 0)
            for e_hash, s_usd in conn.execute(
                "SELECT email_hash, SUM(amount_usd) FROM payments WHERE status = 'paid' GROUP BY email_hash;"
            ).fetchall():
                pay_totals[e_hash] = round(float(s_usd or 0), 2)

        search = (flt.get("search") or "").strip().lower()
        flt_plan = flt.get("plan") or "all"
        flt_seg = flt.get("segment") or "all"
        flt_status = flt.get("status") or "all"

        merged_users: List[Dict[str, Any]] = []
        seen_hashes = set()
        combined_inputs = list(users_list)
        # Also include subscribers/trial users who may have been provisioned without a vault row
        for e_hash, sub in subs_map.items():
            if not any(u.get("email_hash") == e_hash for u in combined_inputs):
                combined_inputs.append({
                    "email_hash": e_hash,
                    "email": sub.get("email", ""),
                    "full_name": sub.get("full_name", ""),
                    "role": "analyst",
                    "created_at": sub.get("started_at") or now,
                    "updated_at": sub.get("updated_at") or now,
                })

        for u in combined_inputs:
            e_hash = u["email_hash"]
            if e_hash in seen_hashes:
                continue
            seen_hashes.add(e_hash)
            sub = subs_map.get(e_hash) or {
                "plan": "starter",
                "status": "free",
                "billing_cycle": "monthly",
                "no_card_required": True,
                "auto_renew": False,
                "trial_used": False,
                "current_period_end": None,
                "days_left": None,
            }
            seg = "paid" if (sub["status"] == "active" and sub["plan"] in ("pro", "business")) else ("trial" if sub["status"] == "trialing" else "free")
            if flt_plan != "all" and sub["plan"] != flt_plan:
                continue
            if flt_seg != "all" and seg != flt_seg:
                continue
            if flt_status != "all" and sub["status"] != flt_status:
                continue
            email = normalize_email(u.get("email", ""))
            fname = u.get("full_name") or sub.get("full_name") or ""
            if search and (search not in email and search not in fname.lower()):
                continue
            merged_users.append({
                "email_hash": e_hash,
                "email": email,
                "full_name": fname,
                "role": u.get("role") or "analyst",
                "plan": sub["plan"],
                "status": sub["status"],
                "segment": seg,
                "trial_used": bool(sub.get("trial_used")),
                "no_card_required": bool(sub.get("no_card_required")),
                "auto_renew": bool(sub.get("auto_renew")),
                "current_period_end": sub.get("current_period_end"),
                "days_left": sub.get("days_left"),
                "event_count": ev_counts.get(e_hash, 0),
                "last_active_at": ev_last.get(e_hash) or u.get("updated_at") or u.get("created_at"),
                "total_paid_usd": pay_totals.get(e_hash, 0.0),
                "created_at": u.get("created_at"),
            })

        return {
            "users": merged_users,
            "summary": {
                "total": len(merged_users),
                "paid": sum(1 for u in merged_users if u["segment"] == "paid"),
                "trial": sum(1 for u in merged_users if u["segment"] == "trial"),
                "free": sum(1 for u in merged_users if u["segment"] == "free"),
            },
        }

    def get_admin_interactions(self, filters: Optional[Dict[str, Any]] = None, limit: int = 200) -> Dict[str, Any]:
        flt = filters or {}
        clauses = []
        params: List[Any] = []
        if flt.get("since_ts"):
            clauses.append("created_at >= ?")
            params.append(float(flt["since_ts"]))
        if flt.get("until_ts"):
            clauses.append("created_at <= ?")
            params.append(float(flt["until_ts"]))
        if flt.get("segment") and flt["segment"] != "all":
            clauses.append("user_segment = ?")
            params.append(flt["segment"])
        if flt.get("page") and flt["page"] != "all":
            clauses.append("page = ?")
            params.append(flt["page"])
        if flt.get("section") and flt["section"] != "all":
            clauses.append("section = ?")
            params.append(flt["section"])
        if flt.get("feature") and flt["feature"] != "all":
            clauses.append("feature = ?")
            params.append(flt["feature"])
        if flt.get("event_type") and flt["event_type"] != "all":
            clauses.append("event_type = ?")
            params.append(flt["event_type"])
        search = (flt.get("search") or "").strip().lower()
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._conn() as conn:
            raw_rows = conn.execute(
                f"""
                SELECT event_id, visitor_id, email_hash, user_segment, event_type,
                       page, section, feature, device, lang, created_at, encrypted_props
                FROM user_events {where}
                ORDER BY created_at DESC LIMIT 2000;
                """,
                params,
            ).fetchall()

            # Distinct filter options across entire table
            pages_opt = [r[0] for r in conn.execute("SELECT DISTINCT page FROM user_events WHERE page != '' ORDER BY page;").fetchall()]
            sections_opt = [r[0] for r in conn.execute("SELECT DISTINCT section FROM user_events WHERE section != '' ORDER BY section;").fetchall()]
            features_opt = [r[0] for r in conn.execute("SELECT DISTINCT feature FROM user_events WHERE feature != '' ORDER BY feature;").fetchall()]

        events = []
        matrix: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        exit_shown = 0
        exit_dismissed = 0
        pricing_interest = 0
        trial_activated = 0
        for row in raw_rows:
            ev_id, vid, e_hash, seg, ev_type, pg, sec, feat, dev, lg, created_at, enc_props = row
            props = _safe_decrypt(enc_props, f"ev:{ev_id}".encode("ascii"))
            email = normalize_email(props.pop("_email", ""))
            if search and (
                search not in email
                and search not in pg.lower()
                and search not in sec.lower()
                and search not in feat.lower()
                and search not in ev_type.lower()
            ):
                continue
            if ev_type == "exit_intent_shown":
                exit_shown += 1
            elif ev_type == "exit_intent_dismissed":
                exit_dismissed += 1
            elif ev_type == "pricing_interest":
                pricing_interest += 1
            elif ev_type == "trial_activated":
                trial_activated += 1

            if len(events) < max(1, min(500, int(limit))):
                events.append({
                    "event_id": ev_id,
                    "visitor_id": vid,
                    "email": email,
                    "user_segment": seg,
                    "event_type": ev_type,
                    "page": pg,
                    "section": sec,
                    "feature": feat,
                    "device": dev,
                    "lang": lg,
                    "created_at": created_at,
                    "props": props,
                })

            mkey = (pg or "/", sec or "-", feat or ev_type)
            bucket = matrix.get(mkey)
            if not bucket:
                bucket = {
                    "page": mkey[0],
                    "section": mkey[1],
                    "feature": mkey[2],
                    "total": 0,
                    "paid": 0,
                    "trial": 0,
                    "free": 0,
                    "anonymous": 0,
                    "_users": set(),
                }
                matrix[mkey] = bucket
            bucket["total"] += 1
            if seg in ("paid", "trial", "free", "anonymous"):
                bucket[seg] += 1
            bucket["_users"].add(e_hash or vid)

        matrix_rows = []
        for item in matrix.values():
            matrix_rows.append({
                "page": item["page"],
                "section": item["section"],
                "feature": item["feature"],
                "total": item["total"],
                "paid": item["paid"],
                "trial": item["trial"],
                "free": item["free"],
                "anonymous": item["anonymous"],
                "unique_users": len(item["_users"]),
            })
        matrix_rows.sort(key=lambda r: r["total"], reverse=True)

        return {
            "events": events,
            "feature_matrix": matrix_rows[:100],
            "funnel": {
                "pricing_interest": pricing_interest,
                "exit_intent_shown": exit_shown,
                "exit_intent_dismissed": exit_dismissed,
                "trial_activated": trial_activated,
                "conversion_rate_pct": round((trial_activated / exit_shown) * 100.0, 1) if exit_shown > 0 else 0.0,
            },
            "filter_options": {
                "pages": pages_opt,
                "sections": sections_opt,
                "features": features_opt,
            },
        }

    def get_admin_overview(
        self,
        users_list: List[Dict[str, Any]],
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        flt = filters or {}
        users_data = self.get_admin_users(users_list, {})
        all_users = users_data["users"]
        pay_data = self.get_admin_payments(flt)
        inter_data = self.get_admin_interactions(flt, limit=25)

        # Monthly recurring revenue (active pro/business subscriptions)
        mrr_usd = 0.0
        for u in all_users:
            if u["status"] == "active" and u["plan"] in PLAN_PRICES_USD:
                mrr_usd += PLAN_PRICES_USD[u["plan"]]

        # Aggregate top features, sections, pages & daily trend from filtered feature_matrix/events
        feature_totals: Dict[str, int] = {}
        section_totals: Dict[str, int] = {}
        page_totals: Dict[str, int] = {}
        seg_totals = {"paid": 0, "trial": 0, "free": 0, "anonymous": 0}
        for row in inter_data["feature_matrix"]:
            fk = row["feature"] or "-"
            sk = row["section"] or "-"
            pk = row["page"] or "/"
            feature_totals[fk] = feature_totals.get(fk, 0) + row["total"]
            section_totals[sk] = section_totals.get(sk, 0) + row["total"]
            page_totals[pk] = page_totals.get(pk, 0) + row["total"]
            for s in seg_totals:
                seg_totals[s] += row[s]

        # Build daily trend from DB with active filters
        clauses = []
        params: List[Any] = []
        if flt.get("since_ts"):
            clauses.append("created_at >= ?")
            params.append(float(flt["since_ts"]))
        if flt.get("until_ts"):
            clauses.append("created_at <= ?")
            params.append(float(flt["until_ts"]))
        if flt.get("segment") and flt["segment"] != "all":
            clauses.append("user_segment = ?")
            params.append(flt["segment"])
        if flt.get("page") and flt["page"] != "all":
            clauses.append("page = ?")
            params.append(flt["page"])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        day_counts: Dict[str, int] = {}
        uniq_visitors = set()
        total_events = 0
        with self._conn() as conn:
            for created_at, vid, e_hash in conn.execute(
                f"SELECT created_at, visitor_id, email_hash FROM user_events {where};",
                params,
            ).fetchall():
                total_events += 1
                uniq_visitors.add(e_hash or vid)
                dk = datetime.fromtimestamp(created_at, tz=timezone.utc).strftime("%Y-%m-%d")
                day_counts[dk] = day_counts.get(dk, 0) + 1

        daily_trend = [{"date": k, "count": day_counts[k]} for k in sorted(day_counts.keys())[-30:]]
        top_features = sorted([{"label": k, "count": v} for k, v in feature_totals.items() if k != "-"], key=lambda x: x["count"], reverse=True)[:10]
        top_sections = sorted([{"label": k, "count": v} for k, v in section_totals.items() if k != "-"], key=lambda x: x["count"], reverse=True)[:10]
        top_pages = sorted([{"label": k, "count": v} for k, v in page_totals.items()], key=lambda x: x["count"], reverse=True)[:10]

        funnel = inter_data["funnel"]
        return {
            "kpis": {
                "total_users": users_data["summary"]["total"],
                "paid_subscribers": users_data["summary"]["paid"],
                "active_trials": users_data["summary"]["trial"],
                "free_users": users_data["summary"]["free"],
                "total_revenue_usd": pay_data["summary"]["total_revenue_usd"],
                "total_revenue_uzs": pay_data["summary"]["total_revenue_uzs"],
                "mrr_usd": round(mrr_usd, 2),
                "total_events": total_events,
                "unique_visitors": len(uniq_visitors),
                "exit_popup_shown": funnel["exit_intent_shown"],
                "trial_conversions": funnel["trial_activated"],
                "trial_conversion_rate": funnel["conversion_rate_pct"],
            },
            "top_features": top_features,
            "top_sections": top_sections,
            "top_pages": top_pages,
            "segment_breakdown": seg_totals,
            "daily_trend": daily_trend,
            "recent_events": inter_data["events"],
            "filter_options": inter_data["filter_options"],
            "funnel": funnel,
        }

    # ------------------------------------------------------------------
    # Personal Humo Card P2P Payment Intents & Deposit Ledger
    # ------------------------------------------------------------------
    def _row_to_p2p_intent(self, row: tuple, now: Optional[float] = None) -> Dict[str, Any]:
        ts = float(now) if now is not None else time.time()
        (
            intent_id, email_hash, plan, billing_cycle, period_months, amount_usd,
            base_amount_uzs, offset_uzs, exact_amount_uzs, status,
            receipt_sha256, receipt_tx_id, matched_humo_tx_id, payment_id,
            created_at, expires_at, updated_at, enc_meta
        ) = row
        meta = _safe_decrypt(enc_meta, f"p2p:{intent_id}".encode("ascii"))
        eff_status = status
        if eff_status == "pending" and expires_at and expires_at < ts:
            eff_status = "expired"
        return {
            "intent_id": intent_id,
            "email_hash": email_hash,
            "email": normalize_email(meta.get("email", "")),
            "full_name": (meta.get("full_name") or "").strip(),
            "lang": meta.get("lang") or "en",
            "card_last4": meta.get("card_last4") or "6751",
            "usd_uzs_rate": float(meta.get("usd_uzs_rate") or UZS_DEFAULT_RATE),
            "plan": plan,
            "billing_cycle": billing_cycle,
            "period_months": int(period_months),
            "amount_usd": float(amount_usd),
            "base_amount_uzs": int(base_amount_uzs),
            "offset_uzs": int(offset_uzs),
            "exact_amount_uzs": int(exact_amount_uzs),
            "status": eff_status,
            "stored_status": status,
            "receipt_sha256": receipt_sha256 or "",
            "receipt_tx_id": receipt_tx_id or "",
            "matched_humo_tx_id": matched_humo_tx_id or "",
            "payment_id": payment_id or "",
            "ocr_extracted": meta.get("ocr_extracted"),
            "ocr_evaluation": meta.get("ocr_evaluation"),
            "ocr_model": meta.get("ocr_model") or "",
            "ocr_status": meta.get("ocr_status") or "",
            "last_ocr_rejection": meta.get("last_ocr_rejection"),
            "approved_by": meta.get("approved_by") or "",
            "admin_note": meta.get("admin_note") or "",
            "upgrade_action": meta.get("upgrade_action") or "subscribe",
            "from_plan": meta.get("from_plan") or "starter",
            "from_cycle": meta.get("from_cycle") or "monthly",
            "full_amount_usd": float(meta.get("full_amount_usd") or amount_usd),
            "credit_usd": float(meta.get("credit_usd") or 0.0),
            "credit_uzs": int(meta.get("credit_uzs") or 0),
            "reset_period": bool(meta.get("reset_period", True)),
            "created_at": created_at,
            "expires_at": expires_at,
            "updated_at": updated_at,
        }

    def _row_to_humo_tx(self, row: tuple) -> Dict[str, Any]:
        tx_id, raw_hash, card_last4, amount_uzs, tx_timestamp, matched_intent_id, created_at, enc_meta = row
        meta = _safe_decrypt(enc_meta, f"humo:{tx_id}".encode("ascii"))
        return {
            "tx_id": tx_id,
            "raw_hash": raw_hash,
            "card_last4": card_last4,
            "amount_uzs": float(amount_uzs),
            "tx_timestamp": float(tx_timestamp),
            "matched_intent_id": matched_intent_id or "",
            "source_app": meta.get("source_app") or "",
            "tx_time_raw": meta.get("tx_time_raw") or "",
            "source": meta.get("source") or "userbot",
            "created_at": created_at,
        }

    def create_p2p_intent(
        self,
        email: str,
        plan: str,
        billing_cycle: str,
        period_months: int,
        amount_usd: float,
        base_amount_uzs: int,
        use_unique_offset: bool = True,
        ttl_minutes: int = 30,
        card_last4: str = "6751",
        full_name: str = "",
        lang: str = "en",
        usd_uzs_rate: float = UZS_DEFAULT_RATE,
        upgrade_action: str = "subscribe",
        from_plan: str = "starter",
        from_cycle: str = "monthly",
        full_amount_usd: Optional[float] = None,
        credit_usd: float = 0.0,
        credit_uzs: int = 0,
        reset_period: bool = True,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(now) if now is not None else time.time()
        norm_email = normalize_email(email)
        e_hash = blind_index_email(norm_email)
        intent_id = f"p2p_{uuid.uuid4().hex[:12]}"
        expires_at = ts + max(10, int(ttl_minutes)) * 60.0

        with self._conn() as conn:
            conn.execute(
                "UPDATE p2p_payment_intents SET status = 'expired', updated_at = ? "
                "WHERE status = 'pending' AND expires_at < ?;",
                (ts, ts),
            )
            # Cap pending intents per user (keep at most 1 prior pending intent so offset pool cannot be exhausted)
            prior_pending = conn.execute(
                "SELECT intent_id FROM p2p_payment_intents "
                "WHERE email_hash = ? AND status = 'pending' "
                "ORDER BY created_at DESC;",
                (e_hash,),
            ).fetchall()
            if len(prior_pending) >= 2:
                for (old_id,) in prior_pending[1:]:
                    conn.execute(
                        "UPDATE p2p_payment_intents SET status = 'expired', updated_at = ? WHERE intent_id = ?;",
                        (ts, old_id),
                    )
            offset_uzs = 0
            if use_unique_offset:
                used = {
                    int(r[0])
                    for r in conn.execute(
                        "SELECT exact_amount_uzs FROM p2p_payment_intents "
                        "WHERE status IN ('pending', 'receipt_verified_awaiting_bank', 'manual_review') "
                        "AND expires_at >= ?;",
                        (ts - 600,),
                    ).fetchall()
                }
                candidates = [c for c in range(100, 1000) if (int(base_amount_uzs) + c) not in used]
                offset_uzs = random.choice(candidates) if candidates else random.randint(100, 999)

            exact_amount_uzs = int(base_amount_uzs) + int(offset_uzs)
            meta = {
                "email": norm_email,
                "full_name": (full_name or "").strip(),
                "lang": lang or "en",
                "card_last4": str(card_last4 or "6751")[-4:],
                "usd_uzs_rate": float(usd_uzs_rate),
                "upgrade_action": upgrade_action or "subscribe",
                "from_plan": from_plan or "starter",
                "from_cycle": from_cycle or "monthly",
                "full_amount_usd": float(full_amount_usd if full_amount_usd is not None else amount_usd),
                "credit_usd": float(credit_usd or 0.0),
                "credit_uzs": int(credit_uzs or 0),
                "reset_period": bool(reset_period),
            }
            enc_meta = encrypt_json(meta, aad=f"p2p:{intent_id}".encode("ascii"))
            conn.execute(
                """
                INSERT INTO p2p_payment_intents (
                    intent_id, email_hash, plan, billing_cycle, period_months, amount_usd,
                    base_amount_uzs, offset_uzs, exact_amount_uzs, status,
                    created_at, expires_at, updated_at, encrypted_meta
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?);
                """,
                (
                    intent_id, e_hash, plan, billing_cycle, int(period_months), float(amount_usd),
                    int(base_amount_uzs), int(offset_uzs), exact_amount_uzs,
                    ts, expires_at, ts, enc_meta,
                ),
            )
        return self.get_p2p_intent(intent_id, now=ts)

    def get_p2p_intent(self, intent_id: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        if not intent_id:
            return None
        ts = float(now) if now is not None else time.time()
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT intent_id, email_hash, plan, billing_cycle, period_months, amount_usd,
                       base_amount_uzs, offset_uzs, exact_amount_uzs, status,
                       receipt_sha256, receipt_tx_id, matched_humo_tx_id, payment_id,
                       created_at, expires_at, updated_at, encrypted_meta
                FROM p2p_payment_intents WHERE intent_id = ?;
                """,
                (intent_id,),
            ).fetchone()
            if not row:
                return None
            intent = self._row_to_p2p_intent(row, now=ts)
            if intent["stored_status"] == "pending" and intent["status"] == "expired":
                conn.execute(
                    "UPDATE p2p_payment_intents SET status = 'expired', updated_at = ? WHERE intent_id = ?;",
                    (ts, intent_id),
                )
                intent["stored_status"] = "expired"
            return intent

    def list_p2p_intents(self, status: str = "all", limit: int = 100) -> List[Dict[str, Any]]:
        ts = time.time()
        clauses = []
        params: List[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(500, int(limit))))
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT intent_id, email_hash, plan, billing_cycle, period_months, amount_usd,
                       base_amount_uzs, offset_uzs, exact_amount_uzs, status,
                       receipt_sha256, receipt_tx_id, matched_humo_tx_id, payment_id,
                       created_at, expires_at, updated_at, encrypted_meta
                FROM p2p_payment_intents {where}
                ORDER BY created_at DESC LIMIT ?;
                """,
                params,
            ).fetchall()
        return [self._row_to_p2p_intent(r, now=ts) for r in rows]

    def list_humo_incoming_txs(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT tx_id, raw_hash, card_last4, amount_uzs, tx_timestamp,
                       matched_intent_id, created_at, encrypted_meta
                FROM humo_incoming_txs
                ORDER BY created_at DESC LIMIT ?;
                """,
                (max(1, min(500, int(limit))),),
            ).fetchall()
        return [self._row_to_humo_tx(r) for r in rows]

    def is_duplicate_receipt(
        self,
        receipt_sha256: str,
        receipt_tx_id: str = "",
        exclude_intent_id: str = "",
    ) -> Optional[str]:
        """Return conflicting intent_id if this receipt hash or transaction_id was already used."""
        clean_sha = (receipt_sha256 or "").strip().lower()
        clean_tx = (receipt_tx_id or "").strip().upper()
        with self._conn() as conn:
            if clean_sha:
                row = conn.execute(
                    "SELECT intent_id FROM p2p_payment_intents "
                    "WHERE LOWER(receipt_sha256) = ? AND intent_id != ? "
                    "AND status IN ('receipt_verified_awaiting_bank', 'manual_review', 'paid') LIMIT 1;",
                    (clean_sha, exclude_intent_id or ""),
                ).fetchone()
                if row:
                    return str(row[0])
            if clean_tx and len(clean_tx) >= 4:
                row = conn.execute(
                    "SELECT intent_id FROM p2p_payment_intents "
                    "WHERE UPPER(receipt_tx_id) = ? AND intent_id != ? "
                    "AND status IN ('receipt_verified_awaiting_bank', 'manual_review', 'paid') LIMIT 1;",
                    (clean_tx, exclude_intent_id or ""),
                ).fetchone()
                if row:
                    return str(row[0])
        return None

    def _update_p2p_intent_meta(self, intent_id: str, updates: Dict[str, Any], **column_updates):
        ts = time.time()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT encrypted_meta FROM p2p_payment_intents WHERE intent_id = ?;",
                (intent_id,),
            ).fetchone()
            if not row:
                return
            meta = _safe_decrypt(row[0], f"p2p:{intent_id}".encode("ascii"))
            meta.update(updates)
            enc_meta = encrypt_json(meta, aad=f"p2p:{intent_id}".encode("ascii"))
            set_cols = ["encrypted_meta = ?", "updated_at = ?"]
            params: List[Any] = [enc_meta, ts]
            for col, val in column_updates.items():
                set_cols.append(f"{col} = ?")
                params.append(val)
            params.append(intent_id)
            conn.execute(
                f"UPDATE p2p_payment_intents SET {', '.join(set_cols)} WHERE intent_id = ?;",
                params,
            )

    def finalize_p2p_intent_paid(
        self,
        intent_id: str,
        matched_humo_tx_id: Optional[str] = None,
        approved_by: str = "auto",
        note: str = "",
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Atomically claim deposit (if given), mark intent paid, activate subscription, and log payment."""
        ts = time.time()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT status, encrypted_meta, matched_humo_tx_id FROM p2p_payment_intents WHERE intent_id = ?;",
                (intent_id,),
            ).fetchone()
            if not row:
                conn.execute("ROLLBACK;")
                return None, None, None
            cur_status, cur_enc_meta, cur_humo_tx = row
            if cur_status == "paid":
                conn.execute("ROLLBACK;")
                return self.get_p2p_intent(intent_id), None, None

            if matched_humo_tx_id:
                claim_cur = conn.execute(
                    "UPDATE humo_incoming_txs SET matched_intent_id = ? "
                    "WHERE tx_id = ? AND (matched_intent_id IS NULL OR matched_intent_id = '');",
                    (intent_id, matched_humo_tx_id),
                )
                if (claim_cur.rowcount or 0) != 1:
                    conn.execute("ROLLBACK;")
                    return self.get_p2p_intent(intent_id), None, None

            meta = _safe_decrypt(cur_enc_meta, f"p2p:{intent_id}".encode("ascii"))
            meta["approved_by"] = approved_by
            meta["admin_note"] = note
            new_enc_meta = encrypt_json(meta, aad=f"p2p:{intent_id}".encode("ascii"))
            upd_cur = conn.execute(
                "UPDATE p2p_payment_intents SET status = 'paid', matched_humo_tx_id = ?, updated_at = ?, encrypted_meta = ? "
                "WHERE intent_id = ? AND status != 'paid';",
                (matched_humo_tx_id or cur_humo_tx or None, ts, new_enc_meta, intent_id),
            )
            if (upd_cur.rowcount or 0) != 1:
                conn.execute("ROLLBACK;")
                return self.get_p2p_intent(intent_id), None, None
            conn.execute("COMMIT;")

        intent = self.get_p2p_intent(intent_id)
        if not intent:
            return None, None, None

        paid_uzs = float(intent["exact_amount_uzs"])
        if intent.get("ocr_evaluation") and intent["ocr_evaluation"].get("matched_amount_uzs"):
            paid_uzs = float(intent["ocr_evaluation"]["matched_amount_uzs"])

        ref_parts = [f"intent:{intent_id}"]
        if intent.get("upgrade_action") in ("upgrade_tier", "upgrade_cycle"):
            ref_parts.append(f"upgrade:{intent.get('from_plan')}->{intent['plan']}")
        if matched_humo_tx_id:
            ref_parts.append(f"humo:{matched_humo_tx_id}")
        if intent.get("receipt_tx_id"):
            ref_parts.append(f"check:{intent['receipt_tx_id']}")
        reference = " ".join(ref_parts)

        upgrade_meta = None
        if intent.get("upgrade_action") in ("upgrade_tier", "upgrade_cycle", "renew"):
            upgrade_meta = {
                "action": intent.get("upgrade_action"),
                "from_plan": intent.get("from_plan"),
                "from_cycle": intent.get("from_cycle"),
                "credit_usd": intent.get("credit_usd", 0.0),
                "credit_uzs": intent.get("credit_uzs", 0),
            }

        try:
            payment, sub = self.record_payment(
                email=intent["email"],
                plan=intent["plan"],
                amount_usd=intent["amount_usd"],
                currency="UZS",
                amount_uzs=paid_uzs,
                status="paid",
                provider="humo_p2p",
                period_months=intent["period_months"],
                full_name=intent["full_name"],
                reference=reference,
                lang=intent["lang"],
                activate_subscription=True,
                reset_period=bool(intent.get("reset_period", True)),
                upgrade_meta=upgrade_meta,
            )
        except Exception:
            # Roll back claim if payment ledger write fails unexpectedly
            with self._conn() as conn:
                conn.execute(
                    "UPDATE p2p_payment_intents SET status = ?, matched_humo_tx_id = ?, updated_at = ? WHERE intent_id = ?;",
                    (cur_status, cur_humo_tx, time.time(), intent_id),
                )
                if matched_humo_tx_id:
                    conn.execute(
                        "UPDATE humo_incoming_txs SET matched_intent_id = NULL WHERE tx_id = ? AND matched_intent_id = ?;",
                        (matched_humo_tx_id, intent_id),
                    )
            raise

        self._update_p2p_intent_meta(intent_id, {}, payment_id=payment["payment_id"])
        return self.get_p2p_intent(intent_id), payment, sub

    def attach_receipt_ocr_to_intent(
        self,
        intent_id: str,
        receipt_sha256: str,
        ocr_result: Dict[str, Any],
        evaluation: Dict[str, Any],
        card_last4: str = "6751",
    ) -> Dict[str, Any]:
        """Store Gemini OCR result on an intent and auto-reconcile against unmatched Humo deposits."""
        intent = self.get_p2p_intent(intent_id)
        if not intent:
            return {"status": "not_found", "auto_activated": False, "intent": None}
        if intent["stored_status"] == "paid":
            return {"status": "paid", "auto_activated": False, "intent": intent}

        ext = (ocr_result or {}).get("extracted") or {}
        receipt_tx_id = str(ext.get("transaction_id") or "").strip()[:80]

        if evaluation.get("passed"):
            matched_amt = float(evaluation.get("matched_amount_uzs") or intent["exact_amount_uzs"])
            self._update_p2p_intent_meta(
                intent_id,
                {
                    "ocr_extracted": ext,
                    "ocr_evaluation": evaluation,
                    "ocr_model": ocr_result.get("model") or "",
                    "ocr_status": ocr_result.get("ocr_status") or "ok",
                    "last_ocr_rejection": None,
                },
                receipt_sha256=receipt_sha256,
                receipt_tx_id=receipt_tx_id or None,
                status="receipt_verified_awaiting_bank",
            )
            # Check if an unmatched @HUMOcardbot credit already arrived
            now = time.time()
            matched_tx_id = None
            with self._conn() as conn:
                rows = conn.execute(
                    """
                    SELECT tx_id, amount_uzs, card_last4 FROM humo_incoming_txs
                    WHERE matched_intent_id IS NULL
                      AND created_at >= ?
                    ORDER BY created_at DESC;
                    """,
                    (float(intent["created_at"]) - 300.0,),
                ).fetchall()
                for tx_id, tx_amt, tx_last4 in rows:
                    if tx_last4 and card_last4 and tx_last4 != card_last4:
                        continue
                    if abs(float(tx_amt) - matched_amt) <= 1.0:
                        matched_tx_id = tx_id
                        break

            if matched_tx_id:
                upd_intent, payment, sub = self.finalize_p2p_intent_paid(
                    intent_id,
                    matched_humo_tx_id=matched_tx_id,
                    approved_by="gemini_ocr+humo_bot",
                )
                if payment:
                    return {
                        "status": "paid",
                        "auto_activated": True,
                        "intent": upd_intent,
                        "payment": payment,
                        "subscription": sub,
                    }
            return {
                "status": "receipt_verified_awaiting_bank",
                "auto_activated": False,
                "intent": self.get_p2p_intent(intent_id),
            }

        if not (ocr_result or {}).get("available"):
            self._update_p2p_intent_meta(
                intent_id,
                {
                    "ocr_evaluation": evaluation,
                    "ocr_status": ocr_result.get("ocr_status") or "manual_review",
                    "last_ocr_rejection": None,
                },
                receipt_sha256=receipt_sha256,
                status="manual_review",
            )
            return {
                "status": "manual_review",
                "auto_activated": False,
                "reasons": evaluation.get("reasons") or [],
                "intent": self.get_p2p_intent(intent_id),
            }

        # OCR ran and rejected the uploaded image — keep intent pending so user can re-upload
        self._update_p2p_intent_meta(
            intent_id,
            {
                "ocr_extracted": ext,
                "ocr_evaluation": evaluation,
                "ocr_model": ocr_result.get("model") or "",
                "ocr_status": "rejected",
                "last_ocr_rejection": evaluation.get("reasons") or [],
            },
        )
        return {
            "status": "rejected_receipt",
            "auto_activated": False,
            "reasons": evaluation.get("reasons") or ["Receipt verification failed."],
            "intent": self.get_p2p_intent(intent_id),
        }

    def ingest_humo_credit(self, parsed: Dict[str, Any], source: str = "userbot") -> Dict[str, Any]:
        """Deduplicate and store an incoming @HUMOcardbot credit, then auto-match active intents."""
        ts = time.time()
        raw_hash = str(parsed.get("raw_hash") or "").strip()
        if not raw_hash:
            return {"duplicate": False, "matched": False, "error": "Missing raw_hash."}

        with self._conn() as conn:
            existing = conn.execute(
                """
                SELECT tx_id, raw_hash, card_last4, amount_uzs, tx_timestamp,
                       matched_intent_id, created_at, encrypted_meta
                FROM humo_incoming_txs WHERE raw_hash = ?;
                """,
                (raw_hash,),
            ).fetchone()
            if existing:
                return {"duplicate": True, "tx": self._row_to_humo_tx(existing), "matched": False}

            tx_id = f"humo_{uuid.uuid4().hex[:12]}"
            meta = {
                "source_app": parsed.get("source_app") or "",
                "tx_time_raw": parsed.get("tx_time_raw") or "",
                "source": source,
            }
            enc_meta = encrypt_json(meta, aad=f"humo:{tx_id}".encode("ascii"))
            conn.execute(
                """
                INSERT INTO humo_incoming_txs (
                    tx_id, raw_hash, card_last4, amount_uzs, tx_timestamp,
                    matched_intent_id, created_at, encrypted_meta
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?);
                """,
                (
                    tx_id,
                    raw_hash,
                    str(parsed.get("card_last4") or "6751")[-4:],
                    float(parsed.get("amount_uzs") or 0.0),
                    float(parsed.get("tx_timestamp") or ts),
                    ts,
                    enc_meta,
                ),
            )
            tx_row = conn.execute(
                """
                SELECT tx_id, raw_hash, card_last4, amount_uzs, tx_timestamp,
                       matched_intent_id, created_at, encrypted_meta
                FROM humo_incoming_txs WHERE tx_id = ?;
                """,
                (tx_id,),
            ).fetchone()
        tx_obj = self._row_to_humo_tx(tx_row)

        # Match active intents
        amt = float(tx_obj["amount_uzs"])
        active_intents = []
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT intent_id, email_hash, plan, billing_cycle, period_months, amount_usd,
                       base_amount_uzs, offset_uzs, exact_amount_uzs, status,
                       receipt_sha256, receipt_tx_id, matched_humo_tx_id, payment_id,
                       created_at, expires_at, updated_at, encrypted_meta
                FROM p2p_payment_intents
                WHERE status IN ('pending', 'receipt_verified_awaiting_bank', 'manual_review')
                  AND expires_at >= ?
                ORDER BY created_at DESC;
                """,
                (ts - 600.0,),
            ).fetchall()
            active_intents = [self._row_to_p2p_intent(r, now=ts) for r in rows]

        matched_intent_id = None
        tx_last4 = str(tx_obj.get("card_last4") or "").strip()
        # Priority 1: Exact unique-offset amount match (matching destination card last4)
        for it in active_intents:
            if tx_last4 and it.get("card_last4") and tx_last4 != it["card_last4"]:
                continue
            if abs(float(it["exact_amount_uzs"]) - amt) <= 1.0:
                matched_intent_id = it["intent_id"]
                break
        # Priority 2: Receipt-verified intent matching either base or OCR-matched amount
        if not matched_intent_id:
            for it in active_intents:
                if tx_last4 and it.get("card_last4") and tx_last4 != it["card_last4"]:
                    continue
                if it["stored_status"] == "receipt_verified_awaiting_bank":
                    ocr_eval = it.get("ocr_evaluation") or {}
                    target = float(ocr_eval.get("matched_amount_uzs") or it["base_amount_uzs"])
                    if abs(target - amt) <= 1.0:
                        matched_intent_id = it["intent_id"]
                        break

        if matched_intent_id:
            upd_intent, payment, sub = self.finalize_p2p_intent_paid(
                matched_intent_id,
                matched_humo_tx_id=tx_id,
                approved_by=f"humo_{source}",
            )
            if payment:
                tx_obj["matched_intent_id"] = matched_intent_id
                return {
                    "duplicate": False,
                    "tx": tx_obj,
                    "matched": True,
                    "intent": upd_intent,
                    "payment": payment,
                    "subscription": sub,
                }

        return {"duplicate": False, "tx": tx_obj, "matched": False}

    def reject_p2p_intent(self, intent_id: str, reason: str = "", rejected_by: str = "admin") -> Optional[Dict[str, Any]]:
        intent = self.get_p2p_intent(intent_id)
        if not intent:
            return None
        if intent["stored_status"] == "paid":
            return intent
        self._update_p2p_intent_meta(
            intent_id,
            {"admin_note": reason or "Rejected", "approved_by": rejected_by},
            status="rejected",
        )
        return self.get_p2p_intent(intent_id)


growth_store = GrowthStore()
