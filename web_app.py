"""
web_app.py - Web Portal Backend for Multi-Domain Self-Healing Spreadsheet to Power BI Engine
Provides REST API endpoints for uploading messy business spreadsheets across domains
(Sales, Marketing, HR, Inventory, Finance), running automated healing & semantic modeling,
and serving downloadable Power BI starter packs.
"""

import os
import io
import html
import uuid
import json
import zipfile
import time
import hmac
import hashlib
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, Optional
import functools
import pandas as pd
from flask import Flask, request, jsonify, render_template, send_file, send_from_directory, make_response, redirect, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

import re
import urllib.parse
from cleaner import SelfHealingCleaner
from pbi_model import PowerBIModelGenerator
from domain_classifier import DomainClassifier, DOMAINS, GENERIC_DOMAIN_INFO
from session_store import sessions
from security_vault import users_vault, normalize_email
from reports_store import reports_store, compute_kpi_deltas
from scheduler_service import scheduler_service, start_background_scheduler
from growth_store import growth_store
from email_service import (
    get_email_config,
    send_email_async,
    send_welcome_email,
    send_trial_started_email,
    send_payment_thanks_email,
    send_renewal_reminder_email,
    process_renewal_reminders,
)
from p2p_payments import (
    PLAN_RANK,
    get_p2p_config,
    compute_plan_uzs_quote,
    compute_upgrade_quote,
    parse_humobot_message,
    verify_receipt_with_gemini,
    evaluate_receipt_against_intent,
    verify_p2p_webhook_signature,
    extract_table_csv_from_pdf_with_gemini,
)
from dashboard_preview import generate_html_dashboard
from pbip_generator import generate_pbip_artifacts
from google_sheets import fetch_google_sheets_csv, extract_google_sheets_csv_url
from sql_connector import fetch_readonly_sql_df
from i18n_translations import (
    ERROR_PAGES,
    ERROR_UI,
    LEGAL_DOCUMENTS,
    LEGAL_UI,
    SUPPORTED_LANGS,
    SUPPORTED_THEMES,
    normalize_lang,
    normalize_theme,
    resolve_lang,
    resolve_theme,
)

import numpy as np
import math

app = Flask(__name__, static_folder="static", template_folder="templates")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # 32MB max upload
app.json.sort_keys = False

# Authentication configuration
WORKSPACE_PASSCODE = os.environ.get("WORKSPACE_PASSCODE", "autobi2026")
_PASSCODE_IS_DEFAULT = "WORKSPACE_PASSCODE" not in os.environ
_ALLOW_DEFAULT_PASSCODE = os.environ.get("ALLOW_DEFAULT_PASSCODE", "").lower() in ("1", "true", "yes")
_IS_GUNICORN = os.environ.get("SERVER_SOFTWARE", "").startswith("gunicorn")
if _IS_GUNICORN and _PASSCODE_IS_DEFAULT and not _ALLOW_DEFAULT_PASSCODE:
    app.logger.critical("SECURITY: WORKSPACE_PASSCODE is unset (default 'autobi2026'); disabling legacy passcode admin login.")


def _legacy_passcode_allowed() -> bool:
    return not (_IS_GUNICORN and _PASSCODE_IS_DEFAULT and not _ALLOW_DEFAULT_PASSCODE)


AUTH_ENABLED = os.environ.get("AUTH_ENABLED", "true").lower() in ("true", "1", "yes")

# Cryptographic token signing key
SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    SECRET_KEY = hashlib.sha256(f"autobi_secure_salt_{WORKSPACE_PASSCODE}".encode()).hexdigest()

# Optional bootstrap user account (configured strictly via environment variables)
_BOOTSTRAP_EMAIL = os.environ.get("BOOTSTRAP_USER_EMAIL", "").strip()
_BOOTSTRAP_PASSWORD = os.environ.get("BOOTSTRAP_USER_PASSWORD", "").strip()
if _BOOTSTRAP_EMAIL and _BOOTSTRAP_PASSWORD:
    users_vault.ensure_bootstrap_user(_BOOTSTRAP_EMAIL, _BOOTSTRAP_PASSWORD, full_name="Workspace Owner", role="admin")

ADMIN_EMAILS = {
    normalize_email(e)
    for e in os.environ.get("ADMIN_EMAILS", "").split(",")
    if e.strip()
}
if _BOOTSTRAP_EMAIL:
    ADMIN_EMAILS.add(normalize_email(_BOOTSTRAP_EMAIL))


def is_admin_user(email: Optional[str]) -> bool:
    if not email:
        return False
    norm = normalize_email(email)
    if norm in ADMIN_EMAILS:
        return True
    if norm in ("api-client@autobi.local", "workspace-api@autobi.local", "pilot@autobi.local"):
        return True
    prof = users_vault.get_user_profile(norm)
    return bool(prof and str(prof.get("role", "")).lower() == "admin")


def _track_backend_feature(feature: str, section: str = "workspace", page: str = "/studio", event_type: str = "feature_use", props: Optional[dict] = None):
    """Best-effort server-side feature interaction tracking (never interrupts user requests)."""
    try:
        user = get_current_user()
        vid = (request.cookies.get("autobi_vid") or f"srv_{uuid.uuid4().hex[:8]}")[:64]
        device = "telegram_webapp" if "tg-app" in (request.referrer or "") else "server"
        growth_store.record_event(
            visitor_id=vid,
            event_type=event_type,
            page=page,
            section=section,
            feature=feature,
            email=user,
            device=device,
            lang=resolve_lang(request),
            props=props,
        )
    except Exception:
        pass

# In-memory IP rate limiter for login attempts (max 5 failed attempts per 15 min)
FAILED_LOGINS = {}
_RATE_LIMIT_BUCKETS: Dict[str, Dict[str, list]] = {}
_RATE_LIMIT_LOCK = threading.Lock()


def _check_rate_limit(bucket: str, key: str, max_hits: int, window_sec: int) -> bool:
    """Thread-safe sliding-window in-memory rate limiter. Returns True if allowed."""
    now = time.time()
    cutoff = now - float(window_sec)
    with _RATE_LIMIT_LOCK:
        store = _RATE_LIMIT_BUCKETS.setdefault(bucket, {})
        hits = [t for t in store.get(key, []) if t > cutoff]
        if len(hits) >= max_hits:
            store[key] = hits
            return False
        hits.append(now)
        store[key] = hits
        if len(store) > 5000:
            stale = [k for k, vals in store.items() if not vals or vals[-1] <= cutoff]
            for k in stale[:2000]:
                store.pop(k, None)
        return True

def check_login_rate_limit(ip: str) -> bool:
    """Returns True if the IP is allowed to attempt login, False if rate-limited."""
    now = time.time()
    attempts = [t for t in FAILED_LOGINS.get(ip, []) if now - t < 900]
    FAILED_LOGINS[ip] = attempts
    return len(attempts) < 5

def record_failed_login(ip: str):
    now = time.time()
    attempts = [t for t in FAILED_LOGINS.get(ip, []) if now - t < 900]
    attempts.append(now)
    FAILED_LOGINS[ip] = attempts

def reset_failed_logins(ip: str):
    if ip in FAILED_LOGINS:
        del FAILED_LOGINS[ip]


def get_client_ip() -> str:
    """Extract real client IP when running behind Cloudflare and Coolify Traefik."""
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip:
        return cf_ip.strip()
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()
    return request.remote_addr or "127.0.0.1"


def _is_https_request() -> bool:
    """Return True if the request arrived over HTTPS (directly or via Cloudflare/Traefik)."""
    return request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"

def sign_auth_token(email: str, ttl_days: int = 30) -> str:
    """Generates a cryptographically signed HMAC-SHA256 token: email|expires_at|signature."""
    exp = int(time.time()) + (ttl_days * 86400)
    payload = f"{email}|{exp}"
    sig = hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"

def verify_auth_token(token: str) -> Optional[str]:
    """Validates the HMAC-SHA256 signature and expiration; returns email if valid."""
    if not token or not isinstance(token, str):
        return None
    parts = token.split("|")
    if len(parts) != 3:
        return None
    email, exp_str, sig = parts
    try:
        exp = int(exp_str)
        if time.time() > exp:
            return None
    except ValueError:
        return None

    payload = f"{email}|{exp_str}"
    expected_sig = hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if hmac.compare_digest(sig, expected_sig):
        return email
    return None

def get_current_user():
    if not AUTH_ENABLED:
        return "pilot@autobi.local"
    # 1. Check cryptographically signed HTTP-only cookie
    user_cookie = request.cookies.get("autobi_user")
    if user_cookie:
        verified_email = verify_auth_token(user_cookie)
        if verified_email:
            return verified_email

    # 2. Check signed bearer / X-AutoBI-Token (for Telegram Mini App WebViews)
    token_hdr = request.headers.get("X-AutoBI-Token", "").strip()
    if not token_hdr:
        auth_hdr = request.headers.get("Authorization", "").strip()
        if auth_hdr.lower().startswith("bearer "):
            token_hdr = auth_hdr[7:].strip()
    if token_hdr:
        verified_email = verify_auth_token(token_hdr)
        if verified_email:
            return verified_email

    # 3. Check X-Workspace-Key header with constant-time comparison (for tests/APIs)
    key_header = request.headers.get("X-Workspace-Key")
    if key_header and _legacy_passcode_allowed() and hmac.compare_digest(key_header, WORKSPACE_PASSCODE):
        return "api-client@autobi.local"
    return None


def require_auth(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not AUTH_ENABLED:
            return f(*args, **kwargs)
        user = get_current_user()
        if not user:
            return jsonify({
                "success": False,
                "error": "Workspace authentication required. Please unlock with workspace passcode.",
                "auth_required": True
            }), 401
        return f(*args, **kwargs)
    return decorated


def require_admin(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"success": False, "error": "Admin authentication required.", "auth_required": True}), 401
        if not is_admin_user(user):
            return jsonify({"success": False, "error": "Admin access required."}), 403
        return f(*args, **kwargs)
    return decorated


def require_plan(min_plan: str = "pro"):
    """Enforce server-side subscription tier entitlements (allowing admins and active/trialing plans)."""
    min_rank = PLAN_RANK.get(str(min_plan or "pro").lower(), 1)
    def decorator(f):
        @functools.wraps(f)
        def decorated(*args, **kwargs):
            user = get_current_user()
            if not user:
                return jsonify({"success": False, "error": "Authentication required.", "auth_required": True}), 401
            if is_admin_user(user):
                return f(*args, **kwargs)
            sub = growth_store.get_subscription(user)
            cur_rank = PLAN_RANK.get(str(sub.get("plan") or "starter").lower(), 0) if sub.get("status") in ("active", "trialing") else 0
            if cur_rank < min_rank:
                return jsonify({
                    "success": False,
                    "error": f"This feature requires an active AutoBI {str(min_plan).capitalize()} plan or free trial.",
                    "upgrade_required": True,
                    "required_plan": str(min_plan).lower(),
                }), 403
            return f(*args, **kwargs)
        return decorated
    return decorator


_CSRF_PROTECTED_PREFIXES = (
    "/api/admin/",
    "/api/payments/p2p/intent",
    "/api/trial/activate",
    "/api/telegram/setup-webhook",
)


def _allowed_csrf_hosts() -> set:
    hosts = {request.host.split(":", 1)[0].lower()}
    for env_k in ("PUBLIC_BASE_URL", "APP_PUBLIC_URL"):
        raw = os.environ.get(env_k, "").strip()
        if raw:
            try:
                parsed = urllib.parse.urlparse(raw)
                if parsed.hostname:
                    hosts.add(parsed.hostname.lower())
            except Exception:
                pass
    return hosts


@app.before_request
def _enforce_same_origin_csrf():
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    if not any(request.path.startswith(pref) for pref in _CSRF_PROTECTED_PREFIXES):
        return None
    if "autobi_user" not in request.cookies:
        return None
    origin_hdr = (request.headers.get("Origin") or request.headers.get("Referer") or "").strip()
    if not origin_hdr:
        return None
    try:
        origin_host = (urllib.parse.urlparse(origin_hdr).hostname or "").lower()
    except Exception:
        origin_host = ""
    if not origin_host or origin_host not in _allowed_csrf_hosts():
        return jsonify({"success": False, "error": "Cross-origin request blocked (CSRF protection)."}), 403
    return None


def sanitize_df_for_csv_export(df: pd.DataFrame) -> pd.DataFrame:
    """
    Prevents CSV Formula / DDE Injection.
    Any text cell starting with '=', '+', '-', '@', '\t', '\r' is escaped with a single quote.
    """
    df_safe = df.copy()
    for col in df_safe.columns:
        if df_safe[col].dtype == object or isinstance(df_safe[col].dtype, pd.StringDtype):
            def escape_formula(val):
                if isinstance(val, str) and val and val[0] in ('=', '+', '-', '@', '\t', '\r'):
                    try:
                        float(val)
                        return val
                    except ValueError:
                        return f"'{val}"
                return val
            df_safe[col] = df_safe[col].map(escape_formula)
    return df_safe


def sanitize_for_json(obj):
    """Recursively ensure all dictionary keys are strings and numeric values are JSON compliant."""
    if isinstance(obj, dict):
        return {str(k): sanitize_for_json(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple, set)):
        return [sanitize_for_json(v) for v in obj]
    elif isinstance(obj, (bool, np.bool_)):
        return bool(obj)
    elif isinstance(obj, (float, np.floating)):
        if math.isnan(obj) or math.isinf(obj):
            return 0.0
        return float(obj)
    elif isinstance(obj, (int, np.integer)):
        return int(obj)
    elif isinstance(obj, (datetime, pd.Timestamp)):
        return obj.isoformat()
    elif isinstance(obj, uuid.UUID):
        return str(obj)
    elif isinstance(obj, bytes):
        return obj.decode('utf-8', errors='ignore')
    elif obj is None:
        return None
    try:
        if pd.isna(obj):
            return None
    except Exception:
        pass
    return obj


# Multi-worker persistent session storage via session_store (Redis / SQLite WAL)
SAMPLE_FILE_PATH = r"D:\Documents\power_bi_test_sample.xlsx"


def prune_old_sessions():
    """Trigger periodic cleanup of expired sessions."""
    sessions.prune()


def generate_synthetic_demo_df(domain: str) -> pd.DataFrame:
    """Generate realistic demonstration datasets with slight real-world imperfections for instant testing."""
    if domain == "marketing":
        data = [
            {"campaign_id": "CMP-101", "campaign_name": "Summer Blast Q1", "channel": "Google Search", "impressions": 145000, "clicks": 5800, "ad_spend": 3200.0, "conversions": 310, "conversion_value": 15500.0},
            {"campaign_id": "CMP-102", "campaign_name": "Brand Awareness", "channel": "Facebook Ads", "impressions": 280000, "clicks": 7200, "ad_spend": 2400.0, "conversions": 190, "conversion_value": 8550.0},
            {"campaign_id": "CMP-103", "campaign_name": "Retargeting Pro", "channel": "Google Display", "impressions": 95000, "clicks": 4100, "ad_spend": 1850.0, "conversions": 260, "conversion_value": 14300.0},
            {"campaign_id": "CMP-104", "campaign_name": "LinkedIn B2B Ops", "channel": "LinkedIn", "impressions": 48000, "clicks": 1650, "ad_spend": 3100.0, "conversions": 145, "conversion_value": 18850.0},
            {"campaign_id": "CMP-105", "campaign_name": "Influencer Drop", "channel": "Instagram", "impressions": 320000, "clicks": 9800, "ad_spend": 4500.0, "conversions": 420, "conversion_value": 23100.0},
            {"campaign_id": "CMP-106", "campaign_name": "Email Newsletter", "channel": "Direct Mail", "impressions": 35000, "clicks": 2800, "ad_spend": 450.0, "conversions": 180, "conversion_value": 9900.0},
            {"campaign_id": "Total Summary", "campaign_name": "Total", "channel": "All", "impressions": 923000, "clicks": 31350, "ad_spend": 15500.0, "conversions": 1505, "conversion_value": 90200.0},
        ]
        return pd.DataFrame(data)

    elif domain == "hr":
        data = [
            {"employee_id": "EMP-001", "name": "Alice Chen", "department": "Engineering", "job_title": "Staff Engineer", "hire_date": "2021-03-15", "termination_date": None, "salary": 145000, "performance_score": 4.8},
            {"employee_id": "EMP-002", "name": "Bob Miller", "department": "Sales", "job_title": "Account Exec", "hire_date": "2022-06-01", "termination_date": None, "salary": 95000, "performance_score": 4.2},
            {"employee_id": "EMP-003", "name": "Carol Danvers", "department": "Marketing", "job_title": "Demand Gen Lead", "hire_date": "2020-01-10", "termination_date": "2025-11-30", "salary": 110000, "performance_score": 3.9},
            {"employee_id": "EMP-004", "name": "David Ross", "department": "Engineering", "job_title": "Frontend Dev", "hire_date": "2023-08-14", "termination_date": None, "salary": 115000, "performance_score": 4.5},
            {"employee_id": "EMP-005", "name": "Elena Rostova", "department": "Product", "job_title": "Product Manager", "hire_date": "2021-11-05", "termination_date": None, "salary": 135000, "performance_score": 4.7},
            {"employee_id": "EMP-006", "name": "Frank Castle", "department": "Operations", "job_title": "Logistics Analyst", "hire_date": "2022-02-18", "termination_date": "2026-01-15", "salary": 78000, "performance_score": 3.5},
            {"employee_id": "EMP-007", "name": "Grace Hopper", "department": "Engineering", "job_title": "Principal Architect", "hire_date": "2019-05-20", "termination_date": None, "salary": 185000, "performance_score": 4.9},
            {"employee_id": "Total Employees", "name": "Average / Sum", "department": "Company", "hire_date": None, "termination_date": None, "salary": 863000, "performance_score": 4.35},
        ]
        return pd.DataFrame(data)

    elif domain == "inventory":
        data = [
            {"sku": "SKU-EL-001", "product_name": "Noise Cancelling Headphones", "category": "Electronics", "warehouse": "West Coast Hub", "units_on_hand": 140, "reorder_level": 50, "unit_cost": 85.0, "lead_time_days": 12},
            {"sku": "SKU-EL-002", "product_name": "Mechanical Keyboard Pro", "category": "Electronics", "warehouse": "East Coast Hub", "units_on_hand": 25, "reorder_level": 40, "unit_cost": 65.0, "lead_time_days": 14},
            {"sku": "SKU-OF-003", "product_name": "Ergonomic Mesh Chair", "category": "Furniture", "warehouse": "Central Depot", "units_on_hand": 0, "reorder_level": 15, "unit_cost": 210.0, "lead_time_days": 21},
            {"sku": "SKU-OF-004", "product_name": "Standing Desk 60-inch", "category": "Furniture", "warehouse": "West Coast Hub", "units_on_hand": 8, "reorder_level": 12, "unit_cost": 340.0, "lead_time_days": 18},
            {"sku": "SKU-AC-005", "product_name": "USB-C Multiport Adapter", "category": "Accessories", "warehouse": "Central Depot", "units_on_hand": 450, "reorder_level": 100, "unit_cost": 14.5, "lead_time_days": 7},
            {"sku": "SKU-AC-006", "product_name": "Wireless Vertical Mouse", "category": "Accessories", "warehouse": "East Coast Hub", "units_on_hand": 18, "reorder_level": 30, "unit_cost": 28.0, "lead_time_days": 10},
            {"sku": "Total SKU Summary", "product_name": "Total Stock", "category": "All", "warehouse": "Network", "units_on_hand": 641, "reorder_level": 247, "unit_cost": 742.5, "lead_time_days": 13.6},
        ]
        return pd.DataFrame(data)

    elif domain == "finance":
        data = [
            {"account_id": "GL-401", "account_name": "Enterprise SaaS", "category": "Revenue", "currency": "USD", "revenue": 48500.0, "expenses": 12400.0, "budget": 45000.0, "profit": None},
            {"account_id": "GL-402", "account_name": "Tashkent Retail", "category": "Revenue", "currency": "UZS", "revenue": 320000000.0, "expenses": 195000000.0, "budget": 300000000.0, "profit": None},
            {"account_id": "GL-501", "account_name": "Cloud Infrastructure", "category": "OPEX", "currency": "USD", "revenue": 14200.0, "expenses": 8900.0, "budget": 15000.0, "profit": None},
            {"account_id": "GL-502", "account_name": "Regional Logistics", "category": "OPEX", "currency": "UZS", "revenue": 145000000.0, "expenses": 162000000.0, "budget": 150000000.0, "profit": None},
            {"account_id": "GL-403", "account_name": "Advisory Retainers", "category": "Revenue", "currency": "USD", "revenue": 29400.0, "expenses": 7200.0, "budget": 28000.0, "profit": None},
            {"account_id": "Total Summary", "account_name": "Total", "category": "All", "currency": "USD", "revenue": 92100.0, "expenses": 28500.0, "budget": 88000.0, "profit": None},
        ]
        return pd.DataFrame(data)

    elif domain == "crm":
        data = [
            {"ID сделки": "AMO-901", "Этап сделки": "Успешно реализовано", "Ответственный": "Sardorbek R.", "Бюджет": 4200.0, "Дата создания": "2026-10-02"},
            {"ID сделки": "AMO-902", "Этап сделки": "Переговоры", "Ответственный": "Madina K.", "Бюджет": 2900.0, "Дата создания": "2026-10-08"},
            {"ID сделки": "AMO-903", "Этап сделки": "Успешно реализовано", "Ответственный": "Sardorbek R.", "Бюджет": 6100.0, "Дата создания": "2026-10-14"},
            {"ID сделки": "AMO-904", "Этап сделки": "Отказ клиента", "Ответственный": "Timur A.", "Бюджет": 1800.0, "Дата создания": "2026-10-19"},
            {"ID сделки": "AMO-905", "Этап сделки": "Успешно реализовано", "Ответственный": "Madina K.", "Бюджет": 5400.0, "Дата создания": "2026-10-25"},
            {"ID сделки": "Итого", "Этап сделки": "Total", "Ответственный": None, "Бюджет": 20400.0, "Дата создания": None},
        ]
        return pd.DataFrame(data)

    elif domain == "uzum":
        data = [
            {"Артикул": "UZM-TWS-01", "Товар": "Беспроводные наушники Pro", "units_sold": 85, "Выручка": 10200.0, "Комиссия": 1530.0, "Логистика": 425.0},
            {"Артикул": "UZM-KBD-02", "Товар": "Механическая клавиатура", "units_sold": 34, "Выручка": 4080.0, "Комиссия": 612.0, "Логистика": 204.0},
            {"Артикул": "UZM-CHG-03", "Товар": "Быстрая зарядка 65W", "units_sold": 120, "Выручка": 3600.0, "Комиссия": 540.0, "Логистика": 360.0},
            {"Артикул": "UZM-HUB-04", "Товар": "USB-C Док-станция", "units_sold": 48, "Выручка": 3840.0, "Комиссия": 576.0, "Логистика": 192.0},
            {"Артикул": "Итого", "Товар": "All SKUs", "units_sold": 287, "Выручка": 21720.0, "Комиссия": 3258.0, "Логистика": 1181.0},
        ]
        return pd.DataFrame(data)

    elif domain == "generic":
        data = [
            {"ticket_id": "OPS-401", "service_date": "2026-01-10", "hub_region": "Tashkent Central", "team_lead": "Aziz Karimov", "sla_hours": 3.4, "cases_resolved": 42, "csat_score": 4.8},
            {"ticket_id": "OPS-402", "service_date": "2026-01-12", "hub_region": "Samarkand Hub", "team_lead": "Dilnoza Aliyeva", "sla_hours": 4.1, "cases_resolved": 35, "csat_score": 4.6},
            {"ticket_id": "OPS-403", "service_date": "2026-01-14", "hub_region": "Bukhara West", "team_lead": "Timur Rustamov", "sla_hours": 5.2, "cases_resolved": 28, "csat_score": 4.4},
            {"ticket_id": "OPS-404", "service_date": "2026-01-16", "hub_region": "Tashkent Central", "team_lead": "Aziz Karimov", "sla_hours": 2.9, "cases_resolved": 49, "csat_score": 4.9},
            {"ticket_id": "OPS-405", "service_date": "2026-01-19", "hub_region": "Fergana Valley", "team_lead": "Madina Umarova", "sla_hours": 3.8, "cases_resolved": 37, "csat_score": 4.7},
            {"ticket_id": "Total Summary", "service_date": None, "hub_region": "All Hubs", "team_lead": None, "sla_hours": 3.88, "cases_resolved": 191, "csat_score": 4.68},
        ]
        return pd.DataFrame(data)

    else:
        # Default fallback to Sales demo
        if os.path.exists(SAMPLE_FILE_PATH):
            return pd.read_excel(SAMPLE_FILE_PATH)
        data = [
            {"order_id": 1001, "order_date": "2026-01-15", "region": "North", "sales_rep": "John Smith", "category": "Electronics", "units_sold": 12, "unit_price": 150.0, "total_revenue": None, "status": "Completed"},
            {"order_id": 1002, "order_date": "2026-01-18", "region": "East", "sales_rep": "Sarah Jenkins", "category": "Office Supplies", "units_sold": 45, "unit_price": 12.5, "total_revenue": None, "status": "Completed"},
            {"order_id": "Total", "order_date": None, "region": None, "sales_rep": None, "category": None, "units_sold": 57, "unit_price": 162.5, "total_revenue": None, "status": None},
        ]
        return pd.DataFrame(data)


def _humanize_col(col: str, display_labels: Optional[dict] = None) -> str:
    """Return original readable column header or strip col_/underscore boilerplate."""
    col_str = str(col or "").strip()
    if display_labels and col_str in display_labels and str(display_labels[col_str]).strip():
        return str(display_labels[col_str]).strip()
    cleaned = re.sub(r'^col_+', '', col_str)
    cleaned = re.sub(r'_+', ' ', cleaned).strip()
    if not cleaned:
        return "Value"
    acronyms = {"uzs", "usd", "fx", "kpi", "sku", "abc", "gdp", "roi", "gl", "id", "ctr", "cpc", "roas"}
    words = []
    for idx, tok in enumerate(cleaned.split()):
        low = tok.lower()
        if low in acronyms:
            words.append(low.upper())
        elif idx == 0:
            words.append(tok[:1].upper() + tok[1:])
        else:
            words.append(tok)
    return " ".join(words)


def _format_metric_value(val: float) -> str:
    """Format numeric KPI values cleanly without trailing noise."""
    if pd.isna(val):
        return "0"
    if abs(val) >= 1000:
        return f"{val:,.1f}" if abs(val % 1) >= 0.05 else f"{val:,.0f}"
    if abs(val) >= 10:
        return f"{val:,.2f}" if abs(val % 1) >= 0.005 else f"{val:,.0f}"
    return f"{val:,.3f}".rstrip("0").rstrip(".") if "." in f"{val:,.3f}" else f"{val:,.0f}"


def _pick_generic_columns(df: pd.DataFrame, num_cols: list[str], cat_cols: list[str]) -> tuple[Optional[str], list[str], Optional[str]]:
    """Separate axis/sequence columns from real numeric metrics and choose best breakdown dimension."""
    seq_pattern = re.compile(
        r'^(id|no|num|idx|index|row|seq|step|davr|period|yil|year|quarter|month|day|t)$|_id$|^id_',
        re.IGNORECASE,
    )
    axis_col: Optional[str] = None
    metric_cols: list[str] = []

    dt_cols = [c for c in df.columns if pd.api.types.is_datetime64_any_dtype(df[c])]
    if dt_cols:
        axis_col = dt_cols[0]

    for c in num_cols:
        s = df[c].dropna()
        is_seq = bool(seq_pattern.search(str(c)))
        if not is_seq and len(s) >= 4:
            try:
                is_int_like = bool((s % 1 == 0).all())
                diffs = s.diff().dropna()
                if is_int_like and len(diffs) > 0 and (diffs > 0).all() and diffs.nunique() == 1 and diffs.iloc[0] in (1, 5, 10):
                    is_seq = True
            except Exception:
                pass
        if is_seq:
            if axis_col is None:
                axis_col = c
        else:
            metric_cols.append(c)

    if not metric_cols and num_cols:
        metric_cols = [c for c in num_cols if c != axis_col] or list(num_cols)

    # Prefer metrics that are actual quantities/values before small ratios/growth rates
    ratio_hint = re.compile(r'%|rate|ratio|growth|pct|share|sur|nisbat', re.IGNORECASE)
    metric_cols.sort(key=lambda c: (1 if ratio_hint.search(str(c)) else 0))

    # Pick most informative categorical dimension (low-to-medium cardinality: 2..12 distinct values)
    usable_cats = [c for c in cat_cols if c not in dt_cols]
    dim_col: Optional[str] = None
    if usable_cats:
        bounded = [(int(df[c].nunique(dropna=True)), c) for c in usable_cats if 2 <= df[c].nunique(dropna=True) <= 12]
        if bounded:
            bounded.sort(key=lambda x: x[0])
            dim_col = bounded[0][1]
        else:
            varied = [c for c in usable_cats if df[c].nunique(dropna=True) >= 2]
            dim_col = varied[0] if varied else usable_cats[0]

    return axis_col, metric_cols, dim_col


def _compute_domain_analytics(
    df: pd.DataFrame,
    domain_key: str,
    display_labels: Optional[dict] = None,
) -> tuple[list, dict]:
    """Compute domain-specific KPI cards and chart configurations from a cleaned DataFrame."""
    display_labels = display_labels or {}
    cols = [c for c in df.columns if not str(c).startswith("_temp_")]
    kpis = []
    charts = {}

    if domain_key == "marketing":
        spend = float(df["ad_spend"].sum()) if "ad_spend" in cols else 0.0
        clicks = int(df["clicks"].sum()) if "clicks" in cols else 0
        imps = int(df["impressions"].sum()) if "impressions" in cols else 0
        convs = int(df["conversions"].sum()) if "conversions" in cols else 0
        conv_val = float(df["conversion_value"].sum()) if "conversion_value" in cols else 0.0

        ctr = (clicks / imps * 100) if imps > 0 else 0.0
        cpc = (spend / clicks) if clicks > 0 else 0.0
        roas = (conv_val / spend) if spend > 0 else 0.0

        kpis = [
            {"label": "Total Ad Spend", "value": f"${spend:,.2f}", "sub": "Campaign budget deployed", "theme": ""},
            {"label": "Total Clicks Delivered", "value": f"{clicks:,}", "sub": f"From {imps:,} impressions", "theme": "cyan"},
            {"label": "Click-Through Rate (CTR)", "value": f"{ctr:.2f}%", "sub": "Audience engagement rate", "theme": "emerald"},
            {"label": "Cost Per Click (CPC)", "value": f"${cpc:.2f}", "sub": "Average traffic acquisition cost", "theme": "amber"},
            {"label": "Total Conversions", "value": f"{convs:,}", "sub": "Purchases / qualified leads", "theme": "cyan"},
            {"label": "Return on Ad Spend (ROAS)", "value": f"{roas:.2f}x", "sub": f"Value: ${conv_val:,.2f}", "theme": "emerald"}
        ]

        if "channel" in cols and "ad_spend" in cols:
            charts["chart1"] = {
                "title": "Ad Spend by Channel",
                "type": "doughnut",
                "series_label": "Ad Spend",
                "data": {str(k): round(float(v), 2) for k, v in df.groupby("channel")["ad_spend"].sum().items()}
            }
        if "campaign_name" in cols and "conversions" in cols:
            charts["chart2"] = {
                "title": "Conversions by Campaign",
                "type": "bar",
                "series_label": "Conversions",
                "data": {str(k): int(v) for k, v in df.groupby("campaign_name")["conversions"].sum().items()}
            }

    elif domain_key == "hr":
        headcount = len(df)
        term_col = "termination_date" if "termination_date" in cols else None
        active = len(df[df[term_col].isna()]) if term_col else headcount
        departed = headcount - active
        attrition = (departed / headcount * 100) if headcount > 0 else 0.0
        avg_sal = float(df["salary"].mean()) if "salary" in cols and headcount > 0 else 0.0
        payroll = float(df["salary"].sum()) if "salary" in cols else 0.0

        kpis = [
            {"label": "Total Workforce", "value": f"{headcount:,}", "sub": "All recorded personnel", "theme": ""},
            {"label": "Active Headcount", "value": f"{active:,}", "sub": "Currently on payroll", "theme": "emerald"},
            {"label": "Departed Staff", "value": f"{departed:,}", "sub": "Exits & terminations", "theme": "rose"},
            {"label": "Workforce Attrition", "value": f"{attrition:.1f}%", "sub": "Overall turnover rate", "theme": "amber"},
            {"label": "Average Annual Salary", "value": f"${avg_sal:,.0f}", "sub": "Mean company compensation", "theme": "cyan"},
            {"label": "Cumulative Payroll", "value": f"${payroll:,.0f}", "sub": "Total annualized payroll", "theme": ""}
        ]

        if "department" in cols:
            charts["chart1"] = {
                "title": "Headcount by Department",
                "type": "bar",
                "series_label": "Employees",
                "data": {str(k): int(v) for k, v in df["department"].value_counts().items()}
            }
        if "department" in cols and "salary" in cols:
            charts["chart2"] = {
                "title": "Payroll Spend by Department",
                "type": "doughnut",
                "series_label": "Payroll",
                "data": {str(k): round(float(v), 2) for k, v in df.groupby("department")["salary"].sum().items()}
            }

    elif domain_key == "inventory":
        sku_col = "sku" if "sku" in cols else None
        stock_col = "units_on_hand" if "units_on_hand" in cols else None
        cost_col = "unit_cost" if "unit_cost" in cols else None
        reorder_col = "reorder_level" if "reorder_level" in cols else None

        skus = int(df[sku_col].nunique()) if sku_col else len(df)
        units = int(df[stock_col].sum()) if stock_col else 0
        val = float((df[stock_col] * df[cost_col]).sum()) if stock_col and cost_col else 0.0
        oos = len(df[df[stock_col] <= 0]) if stock_col else 0
        reorders = len(df[df[stock_col] <= df[reorder_col]]) if stock_col and reorder_col else 0
        stockout_rate = (oos / skus * 100) if skus > 0 else 0.0

        kpis = [
            {"label": "Total Inventory Value", "value": f"${val:,.2f}", "sub": "Warehouse valuation", "theme": "emerald"},
            {"label": "Units in Stock", "value": f"{units:,}", "sub": "Total physical items", "theme": "cyan"},
            {"label": "Catalog SKU Count", "value": f"{skus:,}", "sub": "Distinct items tracked", "theme": ""},
            {"label": "Stockout Rate", "value": f"{stockout_rate:.1f}%", "sub": f"{oos} out-of-stock SKUs", "theme": "rose"},
            {"label": "Reorder Threshold Alerts", "value": f"{reorders:,}", "sub": "Under safety stock limit", "theme": "amber"},
            {"label": "Active Warehouses", "value": f"{df['warehouse'].nunique() if 'warehouse' in cols else 1}", "sub": "Fulfillment facilities", "theme": ""}
        ]

        if "category" in cols and stock_col and cost_col:
            cat_vals = df.assign(_tmp_val=df[stock_col] * df[cost_col]).groupby("category")["_tmp_val"].sum()
            charts["chart1"] = {
                "title": "Inventory Value by Category",
                "type": "bar",
                "series_label": "Inventory Value",
                "data": {str(k): round(float(v), 2) for k, v in cat_vals.items()}
            }
        if "warehouse" in cols and stock_col:
            charts["chart2"] = {
                "title": "Unit Distribution by Warehouse",
                "type": "doughnut",
                "series_label": "Units",
                "data": {str(k): int(v) for k, v in df.groupby("warehouse")[stock_col].sum().items()}
            }

    elif domain_key == "finance":
        rev_col = next((c for c in cols if any(k in c for k in ["revenue", "income", "sales", "actual"])), None)
        exp_col = next((c for c in cols if any(k in c for k in ["expense", "opex", "cost", "spending"])), None)
        profit_col = next((c for c in cols if any(k in c for k in ["profit", "net_income", "margin"])), None)
        budget_col = next((c for c in cols if "budget" in c), None)
        account_col = next((c for c in cols if any(k in c for k in ["account", "gl_code", "category", "entity"])), None)

        tot_rev = float(df[rev_col].sum()) if rev_col and pd.api.types.is_numeric_dtype(df[rev_col]) else 0.0
        tot_exp = float(df[exp_col].sum()) if exp_col and pd.api.types.is_numeric_dtype(df[exp_col]) else 0.0
        net_prof = float(df[profit_col].sum()) if profit_col and pd.api.types.is_numeric_dtype(df[profit_col]) else (tot_rev - tot_exp if rev_col and exp_col else 0.0)
        margin = (net_prof / tot_rev * 100) if tot_rev > 0 else 0.0
        tot_budget = float(df[budget_col].sum()) if budget_col and pd.api.types.is_numeric_dtype(df[budget_col]) else 0.0
        variance = (tot_rev - tot_budget) if rev_col and budget_col else 0.0
        accts = int(df[account_col].nunique()) if account_col else len(df)

        kpis = [
            {"label": "Total Revenue / Inflow", "value": f"${tot_rev:,.2f}" if tot_rev > 0 else f"{tot_rev:,.0f}", "sub": "Operating inflow", "theme": "emerald"},
            {"label": "Operating Expenses", "value": f"${tot_exp:,.2f}" if tot_exp > 0 else f"{tot_exp:,.0f}", "sub": "Recorded expenditure", "theme": "rose"},
            {"label": "Net Operating Profit", "value": f"${net_prof:,.2f}" if net_prof != 0 else f"{net_prof:,.0f}", "sub": "Earnings before taxes", "theme": "emerald" if net_prof >= 0 else "rose"},
            {"label": "Operating Margin", "value": f"{margin:.1f}%", "sub": "Profit conversion rate", "theme": "cyan"},
            {"label": "Budget Target", "value": f"${tot_budget:,.2f}" if tot_budget > 0 else f"{tot_budget:,.0f}", "sub": f"Variance: ${variance:,.0f}", "theme": "amber"},
            {"label": "Active GL Accounts", "value": f"{accts:,}", "sub": "Monitored accounts / entities", "theme": ""}
        ]

        if account_col and exp_col and pd.api.types.is_numeric_dtype(df[exp_col]):
            charts["chart1"] = {
                "title": f"Expenses by {_humanize_col(account_col, display_labels)}",
                "type": "bar",
                "series_label": _humanize_col(exp_col, display_labels),
                "data": {str(k): round(float(v), 2) for k, v in df.groupby(account_col)[exp_col].sum().head(10).items()}
            }
        elif account_col and rev_col and pd.api.types.is_numeric_dtype(df[rev_col]):
            charts["chart1"] = {
                "title": f"Revenue by {_humanize_col(account_col, display_labels)}",
                "type": "bar",
                "series_label": _humanize_col(rev_col, display_labels),
                "data": {str(k): round(float(v), 2) for k, v in df.groupby(account_col)[rev_col].sum().head(10).items()}
            }
        if account_col:
            charts["chart2"] = {
                "title": f"Distribution by {_humanize_col(account_col, display_labels)}",
                "type": "doughnut",
                "series_label": "Records",
                "data": {str(k): int(v) for k, v in df[account_col].value_counts().head(8).items()}
            }

    elif domain_key == "generic":
        total_records = len(df)
        total_cols = len(cols)
        total_cells = max(total_records * total_cols, 1)
        filled_cells = int(df[cols].notna().sum().sum()) if cols else 0
        completeness = (filled_cells / total_cells) * 100.0

        num_cols = [c for c in cols if pd.api.types.is_numeric_dtype(df[c])]
        cat_cols = [c for c in cols if not pd.api.types.is_numeric_dtype(df[c])]
        axis_col, metric_cols, dim_col = _pick_generic_columns(df, num_cols, cat_cols)

        m1 = metric_cols[0] if metric_cols else None
        m2 = metric_cols[1] if len(metric_cols) > 1 else None
        m1_label = _humanize_col(m1, display_labels) if m1 else ""
        m2_label = _humanize_col(m2, display_labels) if m2 else ""
        axis_label = _humanize_col(axis_col, display_labels) if axis_col else ""
        dim_label = _humanize_col(dim_col, display_labels) if dim_col else ""

        kpis = [
            {"label": "Total Records", "value": f"{total_records:,}", "sub": f"{total_cols} attributes tracked", "theme": "emerald"},
        ]

        if m1:
            m1_series = df[m1].dropna()
            m1_sum = float(m1_series.sum()) if len(m1_series) else 0.0
            m1_avg = float(m1_series.mean()) if len(m1_series) else 0.0
            kpis.append({"label": f"Total {m1_label}", "value": _format_metric_value(m1_sum), "sub": f"Average: {_format_metric_value(m1_avg)}", "theme": "cyan"})
        else:
            kpis.append({"label": "Tracked Fields", "value": f"{total_cols:,}", "sub": f"{len(cat_cols)} text / category attributes", "theme": "cyan"})

        if m2:
            m2_series = df[m2].dropna()
            m2_avg = float(m2_series.mean()) if len(m2_series) else 0.0
            m2_max = float(m2_series.max()) if len(m2_series) else 0.0
            kpis.append({"label": f"Average {m2_label}", "value": _format_metric_value(m2_avg), "sub": f"Peak: {_format_metric_value(m2_max)}", "theme": ""})
        else:
            kpis.append({"label": "Numeric Metrics", "value": f"{len(metric_cols):,}", "sub": "Quantitative measurements", "theme": ""})

        if dim_col:
            vc = df[dim_col].dropna().astype(str).value_counts()
            unique_dim = int(vc.shape[0])
            top_name = str(vc.index[0]) if len(vc) > 0 else "—"
            top_pct = (int(vc.iloc[0]) / max(total_records, 1)) * 100.0 if len(vc) > 0 else 0.0
            kpis.append({"label": dim_label, "value": f"{unique_dim:,}", "sub": f"Top: {top_name} ({top_pct:.0f}%)", "theme": "amber"})
        elif axis_col:
            ax_series = df[axis_col].dropna()
            span_sub = f"{ax_series.min()} – {ax_series.max()}" if len(ax_series) else "Sequence"
            kpis.append({"label": axis_label, "value": f"{int(ax_series.nunique()):,}", "sub": span_sub, "theme": "amber"})

        kpis.append({
            "label": "Data Completeness",
            "value": f"{completeness:.1f}%",
            "sub": f"{filled_cells:,} populated values",
            "theme": "emerald" if completeness >= 80 else "amber"
        })

        if m1 and axis_col and len(df) >= 2:
            trend_df = df[[axis_col, m1]].dropna().copy()
            if len(trend_df) > 36:
                step = max(len(trend_df) // 36, 1)
                trend_df = trend_df.iloc[::step].head(36)
            if pd.api.types.is_datetime64_any_dtype(trend_df[axis_col]):
                ax_keys = trend_df[axis_col].dt.strftime("%Y-%m-%d").tolist()
            else:
                ax_keys = [
                    str(int(v)) if isinstance(v, (int, float)) and float(v).is_integer() else str(v)
                    for v in trend_df[axis_col].tolist()
                ]
            charts["chart1"] = {
                "title": f"{m1_label} ({axis_label})",
                "type": "line",
                "series_label": m1_label,
                "data": {k: round(float(v), 2) for k, v in zip(ax_keys, trend_df[m1].tolist())}
            }
        elif m1 and dim_col and df[dim_col].nunique(dropna=True) >= 2:
            grouped = df.groupby(dim_col)[m1].sum().head(10)
            charts["chart1"] = {
                "title": f"{m1_label} by {dim_label}",
                "type": "bar",
                "series_label": m1_label,
                "data": {str(k): round(float(v), 2) for k, v in grouped.items()}
            }
        elif len(metric_cols) >= 2:
            charts["chart1"] = {
                "title": "Average Value by Metric",
                "type": "bar",
                "series_label": "Average",
                "data": {_humanize_col(c, display_labels): round(float(df[c].mean()), 2) for c in metric_cols[:8] if df[c].notna().any()}
            }
        elif dim_col and df[dim_col].nunique(dropna=True) >= 2:
            vc = df[dim_col].dropna().astype(str).value_counts().head(8)
            charts["chart1"] = {
                "title": f"Distribution: {dim_label}",
                "type": "bar",
                "series_label": "Records",
                "data": {str(k): int(v) for k, v in vc.items()}
            }
        else:
            col_fill_rates = {_humanize_col(c, display_labels): round(float(df[c].notna().mean() * 100), 1) for c in cols[:10]}
            charts["chart1"] = {
                "title": "Data Completeness by Field (%)",
                "type": "bar",
                "series_label": "Completeness %",
                "data": col_fill_rates
            }

        if dim_col and df[dim_col].nunique(dropna=True) >= 2:
            vc = df[dim_col].dropna().astype(str).value_counts().head(8)
            charts["chart2"] = {
                "title": f"Breakdown: {dim_label}",
                "type": "doughnut",
                "series_label": "Records",
                "data": {str(k): int(v) for k, v in vc.items()}
            }
        elif m2 and axis_col and len(df) >= 2:
            trend_df2 = df[[axis_col, m2]].dropna().copy()
            if len(trend_df2) > 36:
                step2 = max(len(trend_df2) // 36, 1)
                trend_df2 = trend_df2.iloc[::step2].head(36)
            if pd.api.types.is_datetime64_any_dtype(trend_df2[axis_col]):
                ax_keys2 = trend_df2[axis_col].dt.strftime("%Y-%m-%d").tolist()
            else:
                ax_keys2 = [
                    str(int(v)) if isinstance(v, (int, float)) and float(v).is_integer() else str(v)
                    for v in trend_df2[axis_col].tolist()
                ]
            charts["chart2"] = {
                "title": f"{m2_label} ({axis_label})",
                "type": "line",
                "series_label": m2_label,
                "data": {k: round(float(v), 2) for k, v in zip(ax_keys2, trend_df2[m2].tolist())}
            }
        elif len(metric_cols) >= 2:
            charts["chart2"] = {
                "title": "Total Volume by Metric",
                "type": "bar",
                "series_label": "Total",
                "data": {_humanize_col(c, display_labels): round(float(df[c].sum()), 2) for c in metric_cols[:8] if df[c].notna().any()}
            }

    else:
        # Default to Sales Domain
        total_rev = float(df["total_revenue"].sum()) if "total_revenue" in cols and pd.api.types.is_numeric_dtype(df["total_revenue"]) else 0.0
        total_units = int(df["units_sold"].sum()) if "units_sold" in cols and pd.api.types.is_numeric_dtype(df["units_sold"]) else 0
        total_orders = int(df["order_id"].nunique()) if "order_id" in cols else len(df)
        aov = (total_rev / total_orders) if total_orders > 0 else 0.0
        completed_rev = float(df[df["status"] == "Completed"]["total_revenue"].sum()) if "status" in cols and "total_revenue" in cols and pd.api.types.is_numeric_dtype(df["total_revenue"]) else 0.0
        cancel_rate = (len(df[df["status"] == "Cancelled"]) / len(df) * 100) if "status" in cols and len(df) > 0 else 0.0

        kpis = [
            {"label": "Total Gross Revenue", "value": f"${total_rev:,.2f}", "sub": "Across catalog sales", "theme": "emerald"},
            {"label": "Volume Sold", "value": f"{total_units:,}", "sub": "Total items purchased", "theme": "cyan"},
            {"label": "Total Orders", "value": f"{total_orders:,}", "sub": "Distinct transactions", "theme": ""},
            {"label": "Average Order Value", "value": f"${aov:,.2f}", "sub": "Average basket size", "theme": "amber"},
            {"label": "Completed Revenue", "value": f"${completed_rev:,.2f}", "sub": "Fulfilled cashflow", "theme": "emerald"},
            {"label": "Cancellation Rate", "value": f"{cancel_rate:.1f}%", "sub": "Operational risk", "theme": "rose"}
        ]

        if "category" in cols and "total_revenue" in cols and pd.api.types.is_numeric_dtype(df["total_revenue"]):
            charts["chart1"] = {
                "title": "Revenue by Product Category",
                "type": "bar",
                "series_label": "Revenue",
                "data": {str(k): round(float(v), 2) for k, v in df.groupby("category")["total_revenue"].sum().items()}
            }
        if "region" in cols and "total_revenue" in cols and pd.api.types.is_numeric_dtype(df["total_revenue"]):
            charts["chart2"] = {
                "title": "Revenue Distribution by Region",
                "type": "doughnut",
                "series_label": "Revenue",
                "data": {str(k): round(float(v), 2) for k, v in df.groupby("region")["total_revenue"].sum().items()}
            }

    return kpis, charts


def _extract_interactive_schema(df: pd.DataFrame, display_labels: Optional[dict] = None) -> dict:
    """Inspect cleaned DataFrame and expose column metadata + low-cardinality slicers for interactive BI."""
    display_labels = display_labels or {}
    cols = [c for c in df.columns if not str(c).startswith("_temp_")]
    numeric_cols = [
        {"key": str(c), "label": _humanize_col(c, display_labels)}
        for c in cols
        if pd.api.types.is_numeric_dtype(df[c])
    ]
    dt_cols = [c for c in cols if pd.api.types.is_datetime64_any_dtype(df[c])]
    cat_cols = [c for c in cols if c not in dt_cols and not pd.api.types.is_numeric_dtype(df[c])]

    # Ordered dimension list: dates first, then categoricals, then remaining numeric axis candidates
    ordered_dims = dt_cols + cat_cols + [c for c in cols if c not in dt_cols and c not in cat_cols]
    dimension_cols = [{"key": str(c), "label": _humanize_col(c, display_labels)} for c in ordered_dims]

    slicers = []
    for c in cat_cols:
        vals = df[c].dropna().astype(str).str.strip()
        vals = vals[vals != ""]
        uniq_cnt = int(vals.nunique())
        if 2 <= uniq_cnt <= 25:
            slicers.append({
                "key": str(c),
                "label": _humanize_col(c, display_labels),
                "values": sorted(vals.unique().tolist())[:25],
                "cardinality": uniq_cnt,
            })
    slicers.sort(key=lambda s: s["cardinality"])
    slicers = [{k: v for k, v in s.items() if k != "cardinality"} for s in slicers[:2]]

    date_meta = None
    if dt_cols:
        d_series = df[dt_cols[0]].dropna()
        if len(d_series) > 0:
            date_meta = {
                "key": str(dt_cols[0]),
                "label": _humanize_col(dt_cols[0], display_labels),
                "min": d_series.min().strftime("%Y-%m-%d"),
                "max": d_series.max().strftime("%Y-%m-%d"),
            }

    return {
        "numeric_cols": numeric_cols,
        "dimension_cols": dimension_cols,
        "slicers": slicers,
        "date_col": date_meta,
    }


def _build_custom_chart(df: pd.DataFrame, spec: dict, display_labels: Optional[dict] = None) -> dict:
    """Compute deterministic custom chart aggregation validated against available DataFrame columns."""
    display_labels = display_labels or {}
    cols = [c for c in df.columns if not str(c).startswith("_temp_")]
    dim = str((spec or {}).get("dim") or "").strip()
    metric = str((spec or {}).get("metric") or "__count__").strip()
    agg = str((spec or {}).get("agg") or "sum").strip().lower()
    chart_type = str((spec or {}).get("type") or "bar").strip().lower()

    if chart_type not in ("bar", "line", "doughnut", "map"):
        raise ValueError(f"Unsupported chart type '{chart_type}'.")
    if agg not in ("sum", "avg", "count", "max"):
        raise ValueError(f"Unsupported aggregation '{agg}'.")
    if not dim or dim not in cols:
        raise ValueError(f"Invalid dimension column '{dim}'.")
    if metric != "__count__" and (metric not in cols or not pd.api.types.is_numeric_dtype(df[metric])):
        raise ValueError(f"Invalid numeric metric column '{metric}'.")

    if chart_type == "map":
        from geo_mapper import build_geo_map_payload
        return build_geo_map_payload(df, dim, metric, agg, display_labels)

    dim_label = _humanize_col(dim, display_labels)
    if metric == "__count__" or agg == "count":
        series = df[dim].dropna().astype(str).value_counts()
        if chart_type == "line":
            series = series.head(36)
        else:
            series = series.head(12)
        return {
            "title": f"Record Count by {dim_label}",
            "type": chart_type,
            "series_label": "Records",
            "data": {str(k): int(v) for k, v in series.items()},
        }

    metric_label = _humanize_col(metric, display_labels)
    work = df[[dim, metric]].dropna().copy()
    is_dt = pd.api.types.is_datetime64_any_dtype(work[dim])
    if is_dt:
        work[dim] = work[dim].dt.strftime("%Y-%m-%d")
    else:
        work[dim] = work[dim].apply(lambda v: str(int(v)) if isinstance(v, (int, float)) and float(v).is_integer() else str(v))

    grouped = work.groupby(dim, sort=is_dt)[metric]
    if agg == "avg":
        res = grouped.mean()
        agg_word = "Average"
    elif agg == "max":
        res = grouped.max()
        agg_word = "Max"
    else:
        res = grouped.sum()
        agg_word = "Total"

    if chart_type == "line":
        if len(res) > 36:
            step = max(len(res) // 36, 1)
            res = res.iloc[::step].head(36)
    else:
        res = res.sort_values(ascending=False).head(12)

    return {
        "title": f"{agg_word} {metric_label} by {dim_label}",
        "type": chart_type,
        "series_label": metric_label,
        "data": {str(k): round(float(v), 2) for k, v in res.items()},
    }


def build_analysis_payload(
    cleaner: SelfHealingCleaner,
    df: pd.DataFrame,
    filename: str,
    domain_override: Optional[str] = None,
    source_csv_path: Optional[str] = None,
    is_live_url: bool = False,
    session_id_override: Optional[str] = None,
    prep_recipe: Optional[dict] = None,
    raw_pre_prep_csv_override: Optional[str] = None,
    prep_summary: Optional[dict] = None,
) -> dict:
    """Run semantic modeling, compute domain-specific KPIs/charts, and prepare session artifacts."""
    prune_old_sessions()
    session_id = session_id_override or str(uuid.uuid4())

    csv_path_for_model = source_csv_path if (source_csv_path and (source_csv_path.startswith("http://") or source_csv_path.startswith("https://"))) else "cleaned_data.csv"

    # 1. Domain Classification & Model Generation
    model_gen = PowerBIModelGenerator(
        df,
        csv_path=csv_path_for_model,
        domain=domain_override,
        audit_log=cleaner.audit_log
    )
    domain_key = model_gen.domain
    domain_info = model_gen.domain_info
    measures = model_gen.generate_dax_measures()
    m_script = model_gen.generate_power_query_m(prep_recipe=prep_recipe)

    # 2. Markdown Cheatsheet Content
    cheatsheet_lines = [
        f"# Auto-Generated Power BI Measures for `{model_gen.table_name}`",
        f"Domain: {domain_info.get('label', domain_key)} | Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "| Measure Name | Format | DAX Expression | Description |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for m in measures:
        dax_escaped = m["dax"].replace("|", "\\|")
        cheatsheet_lines.append(f"| **{m['name']}** | `{m['format']}` | `{dax_escaped}` | {m['description']} |")
    cheatsheet_content = "\n".join(cheatsheet_lines)

    # 3. DAX File Content
    dax_lines = []
    for m in measures:
        dax_lines.append(f"// Measure: {m['name']} ({m['format']})")
        dax_lines.append(f"// {m['description']}")
        dax_lines.append(f"{m['dax']}\n")
    dax_file_content = "\n".join(dax_lines)

    # 4. Cleaned CSV in-memory (with DDE formula injection sanitization)
    csv_buffer = io.StringIO()
    sanitize_df_for_csv_export(df).to_csv(csv_buffer, index=False)
    cleaned_csv_str = csv_buffer.getvalue()

    # 5. Readme
    readme_content = f"""================================================================================
Power BI Starter Kit - Auto-Generated by AutoBI Studio
Domain: {domain_info.get('label', domain_key)}
Source File: {filename}
Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
================================================================================

HOW TO USE IN POWER BI DESKTOP IN 60 SECONDS:

1. IMPORT THE CLEAN DATA:
   - Open Power BI Desktop.
   - Click "Get Data" -> "Text/CSV" -> Select 'cleaned_data.csv' from this folder.
   - Click "Load".

   (Alternative with Power Query M Script):
   - Click "Transform Data" -> "Home" -> "Advanced Editor".
   - Paste the code from 'LoadData.m' into the editor.

2. ADD PRODUCTION DAX MEASURES:
   - In Power BI Desktop, select the '{model_gen.table_name}' table.
   - Click "New Measure" on the Modeling ribbon.
   - Open 'dax_measures.dax' or 'POWER_BI_MEASURES_CHEATSHEET.md'.
   - Copy and paste your domain-specific DAX formulas.

3. AUDIT & TRACEABILITY:
   - Open 'audit_log.json' to review data healing actions.
"""

    # 6. Compute Domain-Specific KPIs, Interactive Schema, Geo Profile & Data Prep Health
    display_labels = cleaner.audit_log.get("display_labels") or {}
    kpis, charts = _compute_domain_analytics(df, domain_key, display_labels)
    interactive_schema = _extract_interactive_schema(df, display_labels)
    from geo_mapper import detect_geo_profile
    from data_prep import profile_dataframe
    geo_profile = detect_geo_profile(df, display_labels)
    prep_profile = profile_dataframe(df, display_labels, geo_profile)

    # 7. Sample Table Records (up to 50 rows)
    preview_df = df.head(50).copy()
    for c in preview_df.columns:
        if pd.api.types.is_datetime64_any_dtype(preview_df[c]):
            preview_df[c] = preview_df[c].dt.strftime("%Y-%m-%d")

    records = preview_df.fillna("").to_dict(orient="records")

    # 8. Generate standalone Executive HTML dashboard
    anomalies_list = cleaner.audit_log.get("anomalies", [])
    anomaly_summary_dict = cleaner.audit_log.get("anomaly_summary", {"total_flags": 0, "critical_count": 0, "warning_count": 0, "info_count": 0, "has_critical": False})
    fx_dict = cleaner.audit_log.get("fx_normalization", {"is_multi_currency": False})
    pareto_dict = cleaner.audit_log.get("pareto_segmentation", {"is_segmented": False})

    dashboard_html = generate_html_dashboard(
        df,
        kpis,
        charts,
        domain_info,
        filename,
        anomalies=anomalies_list,
        anomaly_summary=anomaly_summary_dict,
        fx_info=fx_dict,
        pareto_info=pareto_dict,
        display_labels=display_labels
    )

    # 9. Generate Native Power BI Project (.pbip) artifacts
    pbip_files = generate_pbip_artifacts(
        df,
        model_gen.table_name,
        measures,
        m_script,
        anomalies=anomalies_list,
        fx_info=fx_dict
    )

    # Persist session with artifacts, dashboard preview and PBIP bundle
    sessions.set(session_id, {
        "created_at": datetime.now().isoformat(),
        "cleaned_csv": cleaned_csv_str,
        "raw_pre_prep_csv": raw_pre_prep_csv_override or cleaned_csv_str,
        "dax_content": dax_file_content,
        "m_script": m_script,
        "cheatsheet": cheatsheet_content,
        "audit_log": sanitize_for_json(cleaner.audit_log),
        "readme": readme_content,
        "filename": filename,
        "dashboard_html": dashboard_html,
        "pbip_files": pbip_files,
        "is_live_url": is_live_url,
        "source_url": source_csv_path if is_live_url else None,
        "kpis": kpis,
        "charts": charts,
        "domain_key": domain_key,
        "domain_info": domain_info,
        "display_labels": display_labels,
        "interactive_schema": interactive_schema,
        "geo_profile": geo_profile,
        "prep_profile": prep_profile,
        "prep_recipe": prep_recipe or {},
        "prep_summary": prep_summary,
        "dax_measures": measures,
        "power_query_m": m_script,
        "table_columns": list(df.columns),
        "table_records": records,
    })

    payload = {
        "success": True,
        "session_id": session_id,
        "filename": filename,
        "is_live_url": is_live_url,
        "source_url": source_csv_path if is_live_url else None,
        "domain": {
            "key": domain_key,
            "label": domain_info.get("label", domain_key),
            "icon": domain_info.get("icon", "📊"),
            "table_name": model_gen.table_name,
            "confidence": domain_info.get("confidence", 90.0),
            "matched_signals": domain_info.get("matched_signals", []),
            "all_domains": [
                {"key": k, "label": v["label"], "icon": v["icon"]}
                for k, v in DOMAINS.items()
            ] + [{"key": "generic", "label": GENERIC_DOMAIN_INFO["label"], "icon": GENERIC_DOMAIN_INFO["icon"]}]
        },
        "kpis": kpis,
        "charts": charts,
        "interactive_schema": interactive_schema,
        "geo_profile": geo_profile,
        "prep_profile": prep_profile,
        "prep_recipe": prep_recipe or {},
        "prep_summary": prep_summary,
        "audit_log": cleaner.audit_log,
        "anomalies": anomalies_list,
        "anomaly_summary": anomaly_summary_dict,
        "unpivoted_matrix": cleaner.audit_log.get("unpivoted_matrix", {"is_unpivoted": False}),
        "fx_normalization": fx_dict,
        "pareto_segmentation": pareto_dict,
        "regional_preset": cleaner.audit_log.get("regional_preset"),
        "dax_measures": measures,
        "power_query_m": m_script,
        "sheet_info": {
            "selected_sheet": getattr(cleaner, "sheet_name", None),
            "available_sheets": getattr(cleaner, "available_sheets", []),
        },
        "table_columns": list(df.columns),
        "display_labels": display_labels,
        "table_records": records,
    }
    return sanitize_for_json(payload)


def _apply_ui_pref_cookies(res):
    """Persist explicit ?lang= and ?theme= query parameters in cookies."""
    explicit_lang = normalize_lang(request.args.get("lang", ""))
    if explicit_lang in SUPPORTED_LANGS:
        res.set_cookie(
            "autobi_lang",
            explicit_lang,
            max_age=365 * 86400,
            samesite="Lax",
            secure=_is_https_request(),
        )
    explicit_theme = normalize_theme(request.args.get("theme", ""))
    if explicit_theme in SUPPORTED_THEMES:
        res.set_cookie(
            "autobi_theme",
            explicit_theme,
            max_age=365 * 86400,
            samesite="Lax",
            secure=_is_https_request(),
        )
    return res


def _render_legal_page(doc_key: str):
    """Render a localized legal document (/privacy or /terms) and persist preferences."""
    lang = resolve_lang(request)
    theme = resolve_theme(request)
    doc = LEGAL_DOCUMENTS[doc_key].get(lang, LEGAL_DOCUMENTS[doc_key]["en"])
    ui = LEGAL_UI.get(lang, LEGAL_UI["en"])
    html_out = render_template(
        "legal.html",
        lang=lang,
        theme=theme,
        supported_langs=SUPPORTED_LANGS,
        legal_ui=ui,
        **doc,
    )
    return _apply_ui_pref_cookies(make_response(html_out))


@app.route("/")
def index():
    """Render the animated 3D Data Analytics & Engineering landing page."""
    if request.args.get("demo"):
        return redirect(url_for("studio", **request.args.to_dict()))
    lang = resolve_lang(request)
    theme = resolve_theme(request)
    res = make_response(render_template("landing.html", lang=lang, theme=theme))
    return _apply_ui_pref_cookies(res)


@app.route("/studio")
def studio():
    """Render the interactive AutoBI Studio workspace."""
    lang = resolve_lang(request)
    theme = resolve_theme(request)
    res = make_response(render_template("index.html", lang=lang, theme=theme, is_tg_webapp=False))
    return _apply_ui_pref_cookies(res)


@app.route("/tg-app")
def telegram_webapp():
    """Render the AutoBI workspace inside Telegram Mini App (WebApp) shell."""
    lang = resolve_lang(request)
    theme = resolve_theme(request)
    res = make_response(render_template("index.html", lang=lang, theme=theme, is_tg_webapp=True))
    return _apply_ui_pref_cookies(res)


@app.route("/privacy")
def privacy_policy():
    """Render the localized AutoBI Studio Privacy Policy page."""
    return _render_legal_page("privacy")


@app.route("/terms")
def terms_of_service():
    """Render the localized AutoBI Studio Terms of Service page."""
    return _render_legal_page("terms")


@app.route("/favicon.ico")
def favicon():
    """Serve the multi-resolution ICO favicon at the root path."""
    return send_from_directory(
        os.path.join(app.root_path, "static", "img"),
        "favicon.ico",
        mimetype="image/vnd.microsoft.icon",
    )


@app.route("/apple-touch-icon.png")
def apple_touch_icon():
    """Serve the iOS/Safari touch icon at the root path."""
    return send_from_directory(
        os.path.join(app.root_path, "static", "img"),
        "apple-touch-icon.png",
        mimetype="image/png",
    )


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _attach_auth_cookie(res, email: str, allow_cross_site: bool = False):
    signed_token = sign_auth_token(email)
    is_https = _is_https_request()
    samesite_mode = "None" if (allow_cross_site and is_https) else "Lax"
    res.set_cookie(
        "autobi_user",
        signed_token,
        max_age=30 * 86400,
        httponly=True,
        samesite=samesite_mode,
        secure=is_https,
    )
    return res


@app.route("/api/auth/telegram-webapp", methods=["POST"])
def auth_telegram_webapp():
    """Authenticate a Telegram Mini App user via HMAC-SHA256 signed Telegram.WebApp.initData."""
    from telegram_client import verify_telegram_webapp_init_data, upsert_subscriber

    data = request.get_json(silent=True) or {}
    init_data = (data.get("init_data") or "").strip()
    try:
        tg_user = verify_telegram_webapp_init_data(init_data)
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 401

    tg_id = tg_user["id"]
    tg_email = f"tg_{tg_id}@telegram.autobi.uz"
    display_name = (
        f"{tg_user.get('first_name', '')} {tg_user.get('last_name', '')}".strip()
        or tg_user.get("username")
        or f"Telegram {tg_id}"
    )

    try:
        upsert_subscriber({
            "chat_id": tg_id,
            "username": tg_user.get("username", ""),
            "first_name": tg_user.get("first_name", ""),
            "chat_type": "private",
        })
        users_vault.ensure_bootstrap_user(
            tg_email,
            hashlib.sha256(f"{SECRET_KEY}:tg:{tg_id}".encode("utf-8")).hexdigest(),
            full_name=display_name,
            role="user",
        )
    except Exception:
        pass

    signed_token = sign_auth_token(tg_email)
    res = jsonify(sanitize_for_json({
        "success": True,
        "user": tg_email,
        "full_name": display_name,
        "token": signed_token,
        "tg_user": tg_user,
    }))
    return _attach_auth_cookie(res, tg_email, allow_cross_site=True)


@app.route("/api/auth/status")
def auth_status():
    user = get_current_user()
    sub = growth_store.get_subscription(user) if user else None
    return jsonify(sanitize_for_json({
        "auth_enabled": AUTH_ENABLED,
        "authenticated": user is not None,
        "user": user,
        "is_admin": is_admin_user(user),
        "subscription": sub,
    }))


@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    client_ip = get_client_ip()
    if not check_login_rate_limit(client_ip):
        return jsonify({
            "success": False,
            "error_code": "err_rate_limit",
            "error": "Too many failed attempts. Please wait 15 minutes before trying again."
        }), 429

    data = request.get_json(silent=True) or {}
    email = normalize_email(data.get("email") or "")
    password = (data.get("password") or data.get("passcode") or "").strip()
    full_name = (data.get("full_name") or "").strip()

    if not email:
        return jsonify({"success": False, "error_code": "err_email_required", "error": "Please enter your work email."}), 400
    if not _EMAIL_RE.match(email):
        return jsonify({"success": False, "error_code": "err_email_invalid", "error": "Please enter a valid email address."}), 400
    if len(password) < 8:
        return jsonify({"success": False, "error_code": "err_password_min", "error": "Password must be at least 8 characters."}), 400

    created, result = users_vault.create_user(email, password, full_name=full_name)
    if not created:
        return jsonify({
            "success": False,
            "error_code": "auth_email_exists",
            "error": "An account with this email already exists. Please sign in instead."
        }), 409

    reset_failed_logins(client_ip)
    lang = resolve_lang(request)
    send_email_async(send_welcome_email, email, full_name=full_name, lang=lang)
    growth_store.record_event(
        visitor_id=request.cookies.get("autobi_vid") or "server",
        event_type="auth_register",
        page="/studio",
        section="auth",
        feature="register",
        email=email,
        lang=lang,
    )
    res = jsonify({
        "success": True,
        "message": "Account created and workspace authenticated.",
        "user": email,
        "full_name": result.get("full_name", "")
    })
    return _attach_auth_cookie(res, email)


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    client_ip = get_client_ip()
    if not check_login_rate_limit(client_ip):
        return jsonify({
            "success": False,
            "error_code": "err_rate_limit",
            "error": "Too many failed login attempts. Please wait 15 minutes before trying again."
        }), 429

    data = request.get_json(silent=True) or {}
    has_email_field = "email" in data
    raw_email = (data.get("email") or "").strip()
    email = normalize_email(raw_email)
    secret = (data.get("password") or data.get("passcode") or "").strip()

    if has_email_field or "password" in data:
        if not email:
            return jsonify({"success": False, "error_code": "err_email_required", "error": "Please enter your work email."}), 400
        if not _EMAIL_RE.match(email):
            return jsonify({"success": False, "error_code": "err_email_invalid", "error": "Please enter a valid email address."}), 400

    if not secret:
        record_failed_login(client_ip)
        return jsonify({"success": False, "error_code": "err_password_required", "error": "Please enter your password."}), 400

    if email:
        auth_state, profile = users_vault.authenticate_user(email, secret)
        if auth_state == "ok":
            reset_failed_logins(client_ip)
            growth_store.record_event(
                visitor_id=request.cookies.get("autobi_vid") or "server",
                event_type="auth_login",
                page="/studio",
                section="auth",
                feature="login",
                email=email,
                lang=resolve_lang(request),
            )
            res = jsonify({
                "success": True,
                "message": "Workspace successfully authenticated.",
                "user": email,
                "full_name": (profile or {}).get("full_name", "")
            })
            return _attach_auth_cookie(res, email)
        if auth_state == "invalid_password":
            record_failed_login(client_ip)
            return jsonify({
                "success": False,
                "error_code": "err_invalid_credentials",
                "error": "Invalid email or password."
            }), 401
        # Unregistered email: allow legacy workspace passcode ONLY if it explicitly matches WORKSPACE_PASSCODE
        if _legacy_passcode_allowed() and hmac.compare_digest(secret, WORKSPACE_PASSCODE):
            reset_failed_logins(client_ip)
            res = jsonify({
                "success": True,
                "message": "Workspace successfully authenticated.",
                "user": email
            })
            return _attach_auth_cookie(res, email)
        record_failed_login(client_ip)
        return jsonify({
            "success": False,
            "error_code": "err_account_or_password",
            "error": "Account not found or invalid password. New users can switch to Create Account."
        }), 401

    # API passcode-only compatibility (no email supplied)
    if not (_legacy_passcode_allowed() and hmac.compare_digest(secret, WORKSPACE_PASSCODE)):
        record_failed_login(client_ip)
        return jsonify({"success": False, "error_code": "err_invalid_credentials", "error": "Invalid workspace access passcode."}), 401

    reset_failed_logins(client_ip)
    res = jsonify({
        "success": True,
        "message": "Workspace successfully authenticated.",
        "user": "workspace-api@autobi.local"
    })
    return _attach_auth_cookie(res, "workspace-api@autobi.local")


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    res = jsonify({"success": True, "message": "Logged out of workspace."})
    res.set_cookie(
        "autobi_user",
        "",
        max_age=0,
        httponly=True,
        samesite="Lax",
        secure=_is_https_request(),
    )
    return res


@app.route("/api/upload", methods=["POST"])
@require_auth
def upload_file():
    if "file" not in request.files:
        return jsonify({"success": False, "error": "No file uploaded"}), 400

    file = request.files["file"]
    if not file.filename:
        return jsonify({"success": False, "error": "Empty filename"}), 400

    domain_override = request.form.get("domain") or None
    sheet_override = request.form.get("sheet") or None

    filename = file.filename
    lower_ext = os.path.splitext(filename)[1].lower()
    if lower_ext not in [".xlsx", ".xls", ".csv", ".pdf"]:
        return jsonify({"success": False, "error": f"Unsupported format '{lower_ext}'. Please upload an Excel, CSV, or raw data PDF file."}), 400

    try:
        file_bytes = file.read()
        effective_filename = filename
        file_buffer = io.BytesIO(file_bytes)

        if lower_ext == ".pdf":
            if _detect_receipt_mime(file_bytes) != "application/pdf":
                return jsonify({"success": False, "error": "Invalid PDF header."}), 400
            cfg = get_p2p_config()
            clf = verify_receipt_with_gemini(
                file_bytes,
                mime_type="application/pdf",
                expected_exact_uzs=0.0,
                expected_base_uzs=0.0,
                expected_card_last4=cfg["card_last4"],
            )
            if not clf.get("available"):
                return jsonify({"success": False, "error": clf.get("reason") or "PDF classifier unavailable."}), 400
            ext = clf.get("extracted") or {}
            doc_cat = str(ext.get("document_category") or "").strip().lower()
            if doc_cat == "payment_receipt" or ext.get("is_payment_receipt"):
                return jsonify({
                    "success": False,
                    "error": "This PDF looks like a payment check/receipt, not raw business data. Upload payment checks inside the Upgrade checkout dialog or @auto_bibot.",
                }), 400
            if doc_cat != "business_data_table" and not ext.get("has_extractable_table"):
                summary = str(ext.get("document_summary") or "No structured table found.")
                return jsonify({
                    "success": False,
                    "error": f"This PDF does not contain an extractable business data table ({summary}). Please upload .xlsx, .csv, or a tabular PDF.",
                }), 400
            csv_text, tbl_meta = extract_table_csv_from_pdf_with_gemini(file_bytes, mime_type="application/pdf")
            if not csv_text:
                return jsonify({"success": False, "error": tbl_meta.get("error") or "Could not extract data rows from PDF."}), 400
            file_buffer = io.BytesIO(csv_text.encode("utf-8"))
            effective_filename = (os.path.splitext(filename)[0] or "pdf_extract") + ".csv"

        cleaner = SelfHealingCleaner(file_buffer, filename=effective_filename, sheet_name=sheet_override)
        df_clean = cleaner.clean()
        result = build_analysis_payload(cleaner, df_clean, filename, domain_override=domain_override)
        _track_backend_feature("upload_file", section="ingest", props={"domain": result.get("domain", {}).get("key", ""), "ext": lower_ext})
        return jsonify(result)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/ingest-url", methods=["POST"])
@require_auth
@require_plan("pro")
def ingest_google_sheet_url():
    """Ingest a live Google Sheets URL, clean it, and build the Power BI model with live refresh."""
    data = request.get_json(silent=True) or {}
    url = data.get("url", "").strip()
    domain_override = data.get("domain")

    if not url:
        return jsonify({"success": False, "error": "Please provide a valid Google Sheets URL."}), 400

    try:
        file_buffer, filename, csv_export_url = fetch_google_sheets_csv(url)
        cleaner = SelfHealingCleaner(file_buffer, filename=filename)
        df_clean = cleaner.clean()

        result = build_analysis_payload(
            cleaner,
            df_clean,
            filename,
            domain_override=domain_override,
            source_csv_path=csv_export_url,
            is_live_url=True
        )
        _track_backend_feature("google_sheets_ingest", section="ingest")
        return jsonify(result)
    except PermissionError as e:
        return jsonify({"success": False, "error": str(e)}), 403
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"success": False, "error": f"Failed to ingest Google Sheet: {str(e)}"}), 500


@app.route("/api/ingest-sql", methods=["POST"])
@require_auth
@require_plan("business")
def ingest_readonly_sql():
    """Execute a validated read-only SELECT query on PostgreSQL/MySQL and build the BI workspace."""
    data = request.get_json(silent=True) or {}
    uri = (data.get("uri") or "").strip()
    query = (data.get("query") or "").strip()
    domain_override = data.get("domain")

    if not uri or not query:
        return jsonify({"success": False, "error": "Please provide both a database connection URI and a SELECT query."}), 400

    try:
        df_raw, masked_source = fetch_readonly_sql_df(uri, query)
        if df_raw.empty:
            return jsonify({"success": False, "error": "SQL query returned 0 rows."}), 400
        cleaner = SelfHealingCleaner(df_raw, filename="sql_query_extract.xlsx")
        df_clean = cleaner.clean()
        result = build_analysis_payload(cleaner, df_clean, masked_source, domain_override=domain_override)
        _track_backend_feature("sql_connector", section="ingest")
        return jsonify(result)
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400
    except RuntimeError as re_err:
        return jsonify({"success": False, "error": str(re_err)}), 500
    except Exception as e:
        return jsonify({"success": False, "error": f"SQL ingestion failed: {str(e)}"}), 502


@app.route("/api/sheets", methods=["POST"])
@require_auth
def inspect_file_sheets():
    """Returns sheet names in an Excel file so users can choose which tab to analyze."""
    if "file" not in request.files:
        return jsonify({"success": False, "error": "No file uploaded"}), 400
    file = request.files["file"]
    if not file.filename:
        return jsonify({"success": False, "error": "Empty filename"}), 400

    filename = file.filename
    try:
        file_bytes = file.read()
        sheets = SelfHealingCleaner.inspect_sheets(io.BytesIO(file_bytes), filename=filename)
        return jsonify({
            "success": True,
            "filename": filename,
            "sheets": sheets,
            "has_multiple": len(sheets) > 1
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/sample", methods=["POST"])
@require_auth
def run_sample():
    # Support specifying domain preset in JSON or query param
    req_json = request.get_json(silent=True) or {}
    domain = req_json.get("domain") or request.args.get("domain") or "sales"

    try:
        df_raw = generate_synthetic_demo_df(domain)
        # Pass through cleaner to run self-healing and trailer row elimination
        cleaner = SelfHealingCleaner(df_raw, filename=f"demo_{domain}_dataset.xlsx")
        df_clean = cleaner.clean()
        effective_override = None if domain in ("crm", "uzum") else domain
        result = build_analysis_payload(cleaner, df_clean, f"demo_{domain}_dataset.xlsx", domain_override=effective_override)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


_PUBLIC_DEMO_CACHE: dict[str, dict] = {}
_PUBLIC_DEMO_DOMAINS = {"sales", "marketing", "hr", "inventory", "finance", "generic"}


@app.route("/api/public-demo/<domain>", methods=["GET"])
def public_demo_preview(domain: str):
    """Read-only zero-login sample preview endpoint for landing page interactive showcase."""
    dom = (domain or "").strip().lower()
    if dom not in _PUBLIC_DEMO_DOMAINS:
        return jsonify({"success": False, "error": "Unsupported demo domain."}), 400

    cached = _PUBLIC_DEMO_CACHE.get(dom)
    if cached and (time.time() - cached.get("_ts", 0)) < 1800:
        return jsonify({k: v for k, v in cached.items() if k != "_ts"})

    try:
        df_raw = generate_synthetic_demo_df(dom)
        cleaner = SelfHealingCleaner(df_raw, filename=f"demo_{dom}_dataset.xlsx")
        df_clean = cleaner.clean()
        payload = build_analysis_payload(cleaner, df_clean, f"demo_{dom}_dataset.xlsx", domain_override=dom)
        # Purge ephemeral synthetic session immediately so public demos leave zero session footprint
        if payload.get("session_id"):
            sessions.delete(payload["session_id"])

        audit = payload.get("audit_log") or {}
        anom = payload.get("anomaly_summary") or {}
        fx = payload.get("fx_normalization") or {}
        unpiv = payload.get("unpivoted_matrix") or {}

        light_payload = sanitize_for_json({
            "success": True,
            "domain": payload.get("domain"),
            "kpis": (payload.get("kpis") or [])[:4],
            "charts": payload.get("charts") or {},
            "dax_measures": (payload.get("dax_measures") or [])[:3],
            "display_labels": payload.get("display_labels") or {},
            "table_columns": (payload.get("table_columns") or [])[:6],
            "table_records": (payload.get("table_records") or [])[:5],
            "audit_summary": {
                "raw_rows": audit.get("raw_row_count", len(df_clean)),
                "cleaned_rows": audit.get("cleaned_row_count", len(df_clean)),
                "dropped_rows": len(audit.get("dropped_rows") or []),
                "flags_count": anom.get("total_flags", 0),
                "critical_count": anom.get("critical_count", 0),
                "fx_active": bool(fx.get("is_multi_currency")),
                "unpivoted": bool(unpiv.get("is_unpivoted")),
            },
        })
        light_payload["_ts"] = time.time()
        _PUBLIC_DEMO_CACHE[dom] = light_payload
        return jsonify({k: v for k, v in light_payload.items() if k != "_ts"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/session/<session_id>", methods=["GET"])
@require_auth
def get_session_payload(session_id: str):
    """Hydrate an active session into Studio / Telegram Mini App UI."""
    sess = sessions.get(session_id)
    if not sess:
        return jsonify({"success": False, "error": "Session expired or not found."}), 404
    snap = _build_session_snapshot_dict(sess)
    # Keep exact session_id instead of generating another ephemeral ID
    domain_key = snap.get("domain_key", "generic")
    domain_info = snap.get("domain_info") or {}
    audit_log = snap.get("audit_log") or {}
    return jsonify(sanitize_for_json({
        "success": True,
        "session_id": session_id,
        "filename": snap.get("filename", "dataset.xlsx"),
        "is_live_url": bool(snap.get("is_live_url")),
        "source_url": snap.get("source_url"),
        "domain": {
            "key": domain_key,
            "label": domain_info.get("label", domain_key),
            "icon": domain_info.get("icon", "📊"),
            "table_name": domain_info.get("table_name", "DataTable"),
            "confidence": domain_info.get("confidence", 90.0),
            "matched_signals": domain_info.get("matched_signals", []),
            "all_domains": [
                {"key": k, "label": v["label"], "icon": v["icon"]}
                for k, v in DOMAINS.items()
            ] + [{"key": "generic", "label": GENERIC_DOMAIN_INFO["label"], "icon": GENERIC_DOMAIN_INFO["icon"]}],
        },
        "kpis": snap.get("kpis", []),
        "charts": snap.get("charts", {}),
        "chart_overrides": snap.get("chart_overrides", {}),
        "interactive_schema": snap.get("interactive_schema", {}),
        "geo_profile": snap.get("geo_profile", {"has_geo": False, "geo_columns": [], "default_scope": "world"}),
        "prep_profile": snap.get("prep_profile", {}),
        "prep_recipe": snap.get("prep_recipe", {}),
        "prep_summary": snap.get("prep_summary"),
        "audit_log": audit_log,
        "anomalies": audit_log.get("anomalies", []),
        "anomaly_summary": audit_log.get("anomaly_summary", {"total_flags": 0, "critical_count": 0, "warning_count": 0, "info_count": 0, "has_critical": False}),
        "unpivoted_matrix": audit_log.get("unpivoted_matrix", {"is_unpivoted": False}),
        "fx_normalization": audit_log.get("fx_normalization", {"is_multi_currency": False}),
        "pareto_segmentation": audit_log.get("pareto_segmentation", {"is_segmented": False}),
        "regional_preset": audit_log.get("regional_preset"),
        "dax_measures": snap.get("dax_measures", []),
        "power_query_m": snap.get("power_query_m") or snap.get("m_script", ""),
        "table_columns": snap.get("table_columns", []),
        "display_labels": snap.get("display_labels") or audit_log.get("display_labels") or {},
        "table_records": snap.get("table_records", []),
    }))


@app.route("/api/session/<session_id>/query", methods=["POST"])
@require_auth
def query_session_analytics(session_id: str):
    """Apply top-bar slicers, date ranges, and custom Chart Builder overrides on full session data."""
    sess = sessions.get(session_id)
    if not sess:
        return jsonify({"success": False, "error": "Session expired or not found."}), 404

    data = request.get_json(silent=True) or {}
    filters = data.get("filters") or {}
    date_from = (data.get("date_from") or "").strip()
    date_to = (data.get("date_to") or "").strip()
    chart_overrides = data.get("chart_overrides") or {}
    save_overrides = bool(data.get("save", True))

    try:
        full_df = pd.read_csv(io.StringIO(sess["cleaned_csv"]))
    except Exception as e:
        return jsonify({"success": False, "error": f"Unable to reload session dataset: {e}"}), 500

    schema = sess.get("interactive_schema") or {}
    date_info = schema.get("date_col")
    date_key = date_info.get("key") if isinstance(date_info, dict) else None
    if date_key and date_key in full_df.columns:
        full_df[date_key] = pd.to_datetime(full_df[date_key], errors="coerce")

    filtered_df = full_df.copy()

    if isinstance(filters, dict):
        for col_key, val in filters.items():
            if val is None or val == "" or val == "__all__":
                continue
            if col_key not in filtered_df.columns:
                return jsonify({"success": False, "error": f"Unknown filter column '{col_key}'."}), 400
            filtered_df = filtered_df[filtered_df[col_key].astype(str) == str(val)]

    if date_key and date_key in filtered_df.columns and (date_from or date_to):
        if date_from:
            dt_from = pd.to_datetime(date_from, errors="coerce")
            if pd.notna(dt_from):
                filtered_df = filtered_df[filtered_df[date_key] >= dt_from]
        if date_to:
            dt_to = pd.to_datetime(date_to, errors="coerce")
            if pd.notna(dt_to):
                filtered_df = filtered_df[filtered_df[date_key] <= dt_to]

    domain_key = sess.get("domain_key", "generic")
    display_labels = sess.get("display_labels") or (sess.get("audit_log") or {}).get("display_labels") or {}
    kpis, charts = _compute_domain_analytics(filtered_df, domain_key, display_labels)

    if isinstance(chart_overrides, dict):
        for slot in ("chart1", "chart2"):
            override_spec = chart_overrides.get(slot)
            if isinstance(override_spec, dict) and override_spec.get("dim"):
                try:
                    charts[slot] = _build_custom_chart(filtered_df, override_spec, display_labels)
                except ValueError as ve:
                    return jsonify({"success": False, "error": str(ve)}), 400

    preview_df = filtered_df.head(50).copy()
    for c in preview_df.columns:
        if pd.api.types.is_datetime64_any_dtype(preview_df[c]):
            preview_df[c] = preview_df[c].dt.strftime("%Y-%m-%d")
    records = preview_df.fillna("").to_dict(orient="records")

    if save_overrides and isinstance(chart_overrides, dict):
        sess["chart_overrides"] = chart_overrides
        sess["charts"] = charts
        sess["kpis"] = kpis
        try:
            audit_log = sess.get("audit_log") or {}
            sess["dashboard_html"] = generate_html_dashboard(
                filtered_df if len(filtered_df) > 0 else full_df,
                kpis,
                charts,
                sess.get("domain_info") or {"label": domain_key, "icon": "📊"},
                sess.get("filename", "dataset.csv"),
                anomalies=audit_log.get("anomalies", []),
                anomaly_summary=audit_log.get("anomaly_summary", {}),
                fx_info=audit_log.get("fx_normalization", {}),
                pareto_info=audit_log.get("pareto_segmentation", {}),
                display_labels=display_labels,
            )
        except Exception:
            pass
        sessions.set(session_id, sess)

    if any(isinstance(v, dict) and v.get("type") == "map" for v in (chart_overrides or {}).values()):
        _track_backend_feature("geo_map", section="dashboard")
    elif chart_overrides:
        _track_backend_feature("chart_builder", section="dashboard")
    elif filters or date_from or date_to:
        _track_backend_feature("slicer_filter", section="dashboard")

    return jsonify(sanitize_for_json({
        "success": True,
        "kpis": kpis,
        "charts": charts,
        "row_count": int(len(filtered_df)),
        "total_row_count": int(len(full_df)),
        "table_records": records,
        "chart_overrides": chart_overrides,
    }))


@app.route("/api/session/<session_id>/prep", methods=["POST"])
@require_auth
def apply_session_prep(session_id: str):
    """Apply user-confirmed Data Prep & Normalization recipe and rebuild BI artifacts + Power Query M."""
    sess = sessions.get(session_id)
    if not sess:
        return jsonify({"success": False, "error": "Session expired or not found."}), 404

    data = request.get_json(silent=True) or {}
    recipe = data.get("recipe") if isinstance(data.get("recipe"), dict) else data

    raw_csv = sess.get("raw_pre_prep_csv") or sess.get("cleaned_csv")
    if not raw_csv:
        return jsonify({"success": False, "error": "Session dataset is unavailable."}), 400

    try:
        base_df = pd.read_csv(io.StringIO(raw_csv))
    except Exception as e:
        return jsonify({"success": False, "error": f"Unable to reload dataset for prep: {e}"}), 500

    from data_prep import apply_prep_recipe, profile_dataframe
    from geo_mapper import detect_geo_profile

    base_labels = dict(sess.get("display_labels") or (sess.get("audit_log") or {}).get("display_labels") or {})
    before_geo = detect_geo_profile(base_df, base_labels)
    before_prof = profile_dataframe(base_df, base_labels, before_geo)

    prepped_df, new_labels, prep_summary = apply_prep_recipe(base_df, recipe, base_labels)
    after_geo = detect_geo_profile(prepped_df, new_labels)
    after_prof = profile_dataframe(prepped_df, new_labels, after_geo)

    prep_summary["before_readiness_score"] = before_prof.get("readiness_score", 0)
    prep_summary["after_readiness_score"] = after_prof.get("readiness_score", 0)

    # Preserve existing audit_log metadata and attach prep_summary
    cleaner_stub = SelfHealingCleaner(prepped_df, filename=sess.get("filename", "dataset.csv"))
    existing_audit = dict(sess.get("audit_log") or {})
    existing_audit["display_labels"] = new_labels
    existing_audit["cleaned_row_count"] = int(len(prepped_df))
    existing_audit["data_prep"] = prep_summary
    cleaner_stub.audit_log = existing_audit

    payload = build_analysis_payload(
        cleaner_stub,
        prepped_df,
        sess.get("filename", "dataset.csv"),
        domain_override=sess.get("domain_key") if sess.get("domain_key") != "generic" else None,
        source_csv_path=sess.get("source_url"),
        is_live_url=bool(sess.get("is_live_url")),
        session_id_override=session_id,
        prep_recipe=recipe,
        raw_pre_prep_csv_override=raw_csv,
        prep_summary=prep_summary,
    )
    _track_backend_feature("data_prep_apply", section="data_prep")
    return jsonify(payload)


@app.route("/api/session/<session_id>/append", methods=["POST"])
@require_auth
def append_session_files(session_id: str):
    """Stack (UNION) one or more additional .xlsx/.csv files onto the active session dataset."""
    sess = sessions.get(session_id)
    if not sess:
        return jsonify({"success": False, "error": "Session expired or not found."}), 404

    uploaded = request.files.getlist("files") or ([request.files["file"]] if "file" in request.files else [])
    if not uploaded:
        return jsonify({"success": False, "error": "Please select at least one .xlsx or .csv file to append."}), 400

    try:
        base_df = pd.read_csv(io.StringIO(sess["cleaned_csv"]))
    except Exception as e:
        return jsonify({"success": False, "error": f"Unable to reload session dataset: {e}"}), 500

    base_filename = sess.get("filename", "base_dataset.csv")
    extra_pairs = []
    for f in uploaded:
        if not f or not f.filename:
            continue
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in (".xlsx", ".xls", ".csv"):
            return jsonify({"success": False, "error": f"Unsupported file '{f.filename}'. Use .xlsx, .xls, or .csv."}), 400
        buf = io.BytesIO(f.read())
        c_extra = SelfHealingCleaner(buf, filename=f.filename)
        df_extra = c_extra.clean()
        extra_pairs.append((df_extra, f.filename))

    if not extra_pairs:
        return jsonify({"success": False, "error": "No valid files provided to append."}), 400

    from data_prep import append_dataframes
    combined_df = append_dataframes(
        base_df,
        [(fname, df_e) for df_e, fname in extra_pairs],
        base_name=base_filename,
    )
    append_summary = {
        "files_appended": len(extra_pairs),
        "added_rows": int(len(combined_df) - len(base_df)),
        "total_rows": int(len(combined_df)),
    }

    cleaner_stub = SelfHealingCleaner(combined_df, filename=base_filename)
    existing_audit = dict(sess.get("audit_log") or {})
    labels = dict(existing_audit.get("display_labels") or {})
    labels["source_file"] = "Source File"
    existing_audit["display_labels"] = labels
    existing_audit["cleaned_row_count"] = int(len(combined_df))
    existing_audit["appended_files"] = append_summary
    cleaner_stub.audit_log = existing_audit

    payload = build_analysis_payload(
        cleaner_stub,
        combined_df,
        base_filename,
        domain_override=None,
        source_csv_path=sess.get("source_url"),
        is_live_url=bool(sess.get("is_live_url")),
        session_id_override=session_id,
    )
    payload["append_summary"] = append_summary
    _track_backend_feature("multi_file_append", section="data_prep")
    return jsonify(sanitize_for_json(payload))


@app.route("/api/session/<session_id>/join-inspect", methods=["POST"])
@require_auth
def inspect_join_lookup(session_id: str):
    """Inspect a secondary lookup file and return its columns + suggested join key pair."""
    sess = sessions.get(session_id)
    if not sess:
        return jsonify({"success": False, "error": "Session expired or not found."}), 404

    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"success": False, "error": "Please select a lookup .xlsx or .csv file."}), 400

    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in (".xlsx", ".xls", ".csv"):
        return jsonify({"success": False, "error": "Unsupported file type. Use .xlsx, .xls, or .csv."}), 400

    buf = io.BytesIO(f.read())
    c_right = SelfHealingCleaner(buf, filename=f.filename)
    right_df = c_right.clean()
    right_labels = c_right.audit_log.get("display_labels") or {}

    left_cols = list(sess.get("table_columns") or [])
    right_cols = list(right_df.columns)

    suggested_left = left_cols[0] if left_cols else ""
    suggested_right = right_cols[0] if right_cols else ""
    for lc in left_cols:
        if lc in right_cols:
            suggested_left = lc
            suggested_right = lc
            break

    return jsonify(sanitize_for_json({
        "success": True,
        "right_filename": f.filename,
        "right_rows": int(len(right_df)),
        "right_columns": [
            {"key": str(c), "label": _humanize_col(c, right_labels)}
            for c in right_cols
        ],
        "suggested_left_key": suggested_left,
        "suggested_right_key": suggested_right,
    }))


@app.route("/api/session/<session_id>/join", methods=["POST"])
@require_auth
def join_session_lookup(session_id: str):
    """Left or Inner join a secondary lookup table (.xlsx/.csv) onto the active session dataset."""
    sess = sessions.get(session_id)
    if not sess:
        return jsonify({"success": False, "error": "Session expired or not found."}), 404

    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"success": False, "error": "Please upload a lookup file to join."}), 400

    left_key = (request.form.get("left_key") or "").strip()
    right_key = (request.form.get("right_key") or "").strip()
    how = (request.form.get("how") or "left").strip().lower()
    if how not in ("left", "inner"):
        how = "left"

    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in (".xlsx", ".xls", ".csv"):
        return jsonify({"success": False, "error": "Unsupported lookup file type. Use .xlsx, .xls, or .csv."}), 400

    try:
        left_df = pd.read_csv(io.StringIO(sess["cleaned_csv"]))
    except Exception as e:
        return jsonify({"success": False, "error": f"Unable to reload session dataset: {e}"}), 500

    buf = io.BytesIO(f.read())
    c_right = SelfHealingCleaner(buf, filename=f.filename)
    right_df = c_right.clean()
    right_labels = c_right.audit_log.get("display_labels") or {}

    if not left_key or not right_key:
        # Auto-pick common column if omitted
        common = [c for c in left_df.columns if c in right_df.columns]
        if common:
            left_key = left_key or common[0]
            right_key = right_key or common[0]
        else:
            return jsonify({"success": False, "error": "Please select both Left Key and Right Key columns."}), 400

    from data_prep import join_lookup_dataframe
    try:
        joined_df, join_summary = join_lookup_dataframe(left_df, right_df, left_key, right_key, how=how)
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400

    join_summary["applied"] = True
    join_summary["right_file"] = f.filename

    base_filename = sess.get("filename", "dataset.csv")
    cleaner_stub = SelfHealingCleaner(joined_df, filename=base_filename)
    existing_audit = dict(sess.get("audit_log") or {})
    labels = dict(existing_audit.get("display_labels") or {})
    for col_added in join_summary.get("added_columns", []):
        base_col = col_added[:-7] if col_added.endswith("_lookup") else col_added
        labels[col_added] = right_labels.get(base_col, _humanize_col(col_added))
    existing_audit["display_labels"] = labels
    existing_audit["cleaned_row_count"] = int(len(joined_df))
    existing_audit["lookup_join"] = join_summary
    cleaner_stub.audit_log = existing_audit

    payload = build_analysis_payload(
        cleaner_stub,
        joined_df,
        base_filename,
        domain_override=None,
        source_csv_path=sess.get("source_url"),
        is_live_url=bool(sess.get("is_live_url")),
        session_id_override=session_id,
    )
    payload["join_summary"] = join_summary
    _track_backend_feature("lookup_table_join", section="data_prep")
    return jsonify(sanitize_for_json(payload))


def _build_session_snapshot_dict(sess: dict) -> dict:
    """Extract full session artifact & UI state into a storable report snapshot dict."""
    audit_log = sess.get("audit_log") or {}
    return sanitize_for_json({
        "cleaned_csv": sess.get("cleaned_csv", ""),
        "dax_content": sess.get("dax_content", ""),
        "m_script": sess.get("m_script", ""),
        "power_query_m": sess.get("power_query_m") or sess.get("m_script", ""),
        "cheatsheet": sess.get("cheatsheet", ""),
        "audit_log": audit_log,
        "readme": sess.get("readme", ""),
        "filename": sess.get("filename", "report.xlsx"),
        "dashboard_html": sess.get("dashboard_html", ""),
        "pbip_files": sess.get("pbip_files", {}),
        "is_live_url": bool(sess.get("is_live_url")),
        "source_url": sess.get("source_url"),
        "kpis": sess.get("kpis", []),
        "charts": sess.get("charts", {}),
        "chart_overrides": sess.get("chart_overrides", {}),
        "domain_key": sess.get("domain_key", "generic"),
        "domain_info": sess.get("domain_info", {}),
        "display_labels": sess.get("display_labels") or audit_log.get("display_labels") or {},
        "interactive_schema": sess.get("interactive_schema") or {},
        "geo_profile": sess.get("geo_profile") or {"has_geo": False, "geo_columns": [], "default_scope": "world"},
        "prep_profile": sess.get("prep_profile") or {},
        "prep_recipe": sess.get("prep_recipe") or {},
        "prep_summary": sess.get("prep_summary"),
        "dax_measures": sess.get("dax_measures", []),
        "table_columns": sess.get("table_columns", []),
        "table_records": sess.get("table_records", []),
    })


def _snapshot_to_studio_response(snap: dict, report_meta: Optional[dict] = None, history: Optional[list] = None) -> dict:
    """Hydrate an interactive session from a saved snapshot and return a Studio-compatible JSON payload."""
    new_session_id = str(uuid.uuid4())
    sess_obj = dict(snap)
    sess_obj["created_at"] = datetime.now().isoformat()
    sessions.set(new_session_id, sess_obj)

    domain_key = snap.get("domain_key", "generic")
    domain_info = snap.get("domain_info") or {}
    audit_log = snap.get("audit_log") or {}

    return sanitize_for_json({
        "success": True,
        "session_id": new_session_id,
        "filename": snap.get("filename", "saved_report.xlsx"),
        "is_live_url": bool(snap.get("is_live_url")),
        "source_url": snap.get("source_url"),
        "domain": {
            "key": domain_key,
            "label": domain_info.get("label", domain_key),
            "icon": domain_info.get("icon", "📊"),
            "table_name": domain_info.get("table_name", "DataTable"),
            "confidence": domain_info.get("confidence", 90.0),
            "matched_signals": domain_info.get("matched_signals", []),
            "all_domains": [
                {"key": k, "label": v["label"], "icon": v["icon"]}
                for k, v in DOMAINS.items()
            ] + [{"key": "generic", "label": GENERIC_DOMAIN_INFO["label"], "icon": GENERIC_DOMAIN_INFO["icon"]}],
        },
        "kpis": snap.get("kpis", []),
        "charts": snap.get("charts", {}),
        "chart_overrides": snap.get("chart_overrides", {}),
        "interactive_schema": snap.get("interactive_schema", {}),
        "geo_profile": snap.get("geo_profile", {"has_geo": False, "geo_columns": [], "default_scope": "world"}),
        "prep_profile": snap.get("prep_profile", {}),
        "prep_recipe": snap.get("prep_recipe", {}),
        "prep_summary": snap.get("prep_summary"),
        "audit_log": audit_log,
        "anomalies": audit_log.get("anomalies", []),
        "anomaly_summary": audit_log.get("anomaly_summary", {"total_flags": 0, "critical_count": 0, "warning_count": 0, "info_count": 0, "has_critical": False}),
        "unpivoted_matrix": audit_log.get("unpivoted_matrix", {"is_unpivoted": False}),
        "fx_normalization": audit_log.get("fx_normalization", {"is_multi_currency": False}),
        "pareto_segmentation": audit_log.get("pareto_segmentation", {"is_segmented": False}),
        "dax_measures": snap.get("dax_measures", []),
        "power_query_m": snap.get("power_query_m") or snap.get("m_script", ""),
        "table_columns": snap.get("table_columns", []),
        "display_labels": snap.get("display_labels") or audit_log.get("display_labels") or {},
        "table_records": snap.get("table_records", []),
        "report_meta": report_meta,
        "snapshot_history": history or [],
    })


@app.route("/api/reports", methods=["GET"])
@require_auth
def list_saved_reports():
    """List encrypted saved reports belonging to the current authenticated user."""
    user = get_current_user()
    items = reports_store.list_reports(user)
    return jsonify(sanitize_for_json({"success": True, "reports": items}))


@app.route("/api/reports", methods=["POST"])
@require_auth
@require_plan("pro")
def save_current_report():
    """Opt-in: Save an active analysis session into the encrypted My Reports gallery."""
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    session_id = (data.get("session_id") or "").strip()
    if not session_id:
        return jsonify({"success": False, "error": "Missing session_id."}), 400
    sess = sessions.get(session_id)
    if not sess:
        return jsonify({"success": False, "error": "Session expired or not found."}), 404

    snap = _build_session_snapshot_dict(sess)
    title = (data.get("title") or sess.get("filename") or "Saved Report").strip()
    period_label = (data.get("period_label") or "").strip() or None
    domain_key = snap.get("domain_key", "generic")
    domain_info = dict(snap.get("domain_info") or {})
    domain_info.setdefault("key", domain_key)

    created = reports_store.create_report(
        owner_email=user,
        title=title,
        snapshot_data=snap,
        domain_info=domain_info,
        source_url=sess.get("source_url"),
        is_live_url=bool(sess.get("is_live_url")),
        db_config=sess.get("db_config"),
        period_label=period_label,
    )
    return jsonify(sanitize_for_json({"success": True, "report": created})), 201


@app.route("/api/reports/<report_id>", methods=["GET"])
@require_auth
def open_saved_report(report_id: str):
    """Load an encrypted saved report into an active Studio session."""
    user = get_current_user()
    rep = reports_store.get_report(user, report_id)
    if not rep:
        return jsonify({"success": False, "error": "Report not found or access denied."}), 404

    resp = _snapshot_to_studio_response(
        rep["latest_payload"],
        report_meta=rep["meta"],
        history=rep["history"],
    )
    return jsonify(resp)


@app.route("/api/reports/<report_id>/refresh", methods=["POST"])
@require_auth
@require_plan("pro")
def refresh_saved_report(report_id: str):
    """Upload a new file (or re-pull linked source) to append a new snapshot and compute MoM deltas."""
    user = get_current_user()
    existing = reports_store.get_report(user, report_id)
    if not existing:
        return jsonify({"success": False, "error": "Report not found or access denied."}), 404

    meta = existing.get("meta") or {}
    prev_snap = existing.get("latest_payload") or {}
    domain_override = (meta.get("domain") or {}).get("key") or prev_snap.get("domain_key")
    period_label = None
    source_url = meta.get("source_url")
    is_live_url = bool(meta.get("is_live_url"))

    try:
        if "file" in request.files and request.files["file"].filename:
            f = request.files["file"]
            period_label = (request.form.get("period_label") or "").strip() or None
            filename = f.filename
            cleaner = SelfHealingCleaner(io.BytesIO(f.read()), filename=filename)
            df_clean = cleaner.clean()
            payload = build_analysis_payload(cleaner, df_clean, filename, domain_override=domain_override)
            is_live_url = False
            source_url = None
        else:
            req_json = request.get_json(silent=True) or {}
            period_label = (req_json.get("period_label") or "").strip() or None
            target_url = (req_json.get("url") or source_url or "").strip()
            if not target_url:
                return jsonify({"success": False, "error": "Please upload a file or provide a live Google Sheets URL."}), 400
            file_buffer, filename, csv_export_url = fetch_google_sheets_csv(target_url)
            cleaner = SelfHealingCleaner(file_buffer, filename=filename)
            df_clean = cleaner.clean()
            payload = build_analysis_payload(
                cleaner,
                df_clean,
                filename,
                domain_override=domain_override,
                source_csv_path=csv_export_url,
                is_live_url=True,
            )
            is_live_url = True
            source_url = csv_export_url

        new_sess_id = payload["session_id"]
        new_sess = sessions.get(new_sess_id) or {}
        # Carry forward custom chart overrides onto fresh snapshot if compatible
        saved_overrides = prev_snap.get("chart_overrides") or {}
        if saved_overrides:
            try:
                tmp_df = pd.read_csv(io.StringIO(new_sess["cleaned_csv"]))
                disp = new_sess.get("display_labels") or {}
                for slot in ("chart1", "chart2"):
                    if slot in saved_overrides and isinstance(saved_overrides[slot], dict):
                        new_sess["charts"][slot] = _build_custom_chart(tmp_df, saved_overrides[slot], disp)
                new_sess["chart_overrides"] = saved_overrides
                payload["charts"] = new_sess["charts"]
                payload["chart_overrides"] = saved_overrides
            except Exception:
                pass

        snap_bundle = _build_session_snapshot_dict(new_sess)
        updated_info = reports_store.add_snapshot(
            owner_email=user,
            report_id=report_id,
            new_payload=snap_bundle,
            period_label=period_label,
            domain_info=payload.get("domain"),
        )
        # Update hydrated session KPIs with computed MoM deltas and delete extra temp session
        payload["kpis"] = updated_info["kpis"]
        new_sess["kpis"] = updated_info["kpis"]
        sessions.set(new_sess_id, new_sess)

        rep_after = reports_store.get_report(user, report_id)
        payload["report_meta"] = rep_after["meta"] if rep_after else meta
        payload["snapshot_history"] = rep_after["history"] if rep_after else []
        return jsonify(sanitize_for_json(payload))
    except PermissionError as e:
        return jsonify({"success": False, "error": str(e)}), 403
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"success": False, "error": f"Failed to refresh report: {str(e)}"}), 500


@app.route("/api/reports/<report_id>", methods=["DELETE"])
@require_auth
def delete_saved_report(report_id: str):
    """Permanently delete a saved report and all its encrypted snapshots."""
    user = get_current_user()
    ok = reports_store.delete_report(user, report_id)
    if not ok:
        return jsonify({"success": False, "error": "Report not found or access denied."}), 404
    scheduler_service.delete_schedule(user, report_id)
    return jsonify({"success": True, "message": "Saved report permanently deleted."})


def _execute_scheduled_refresh_job(owner_email: str, report_id: str) -> dict:
    """Refresh a saved report from its linked source (if live URL) and return session_data + anomaly_summary."""
    rep = reports_store.get_report(owner_email, report_id)
    if not rep:
        raise ValueError("Scheduled report not found.")
    meta = rep.get("meta") or {}
    snap = rep.get("latest_payload") or {}
    source_url = meta.get("source_url")

    if source_url:
        file_buffer, filename, csv_export_url = fetch_google_sheets_csv(source_url)
        cleaner = SelfHealingCleaner(file_buffer, filename=filename)
        df_clean = cleaner.clean()
        domain_override = (meta.get("domain") or {}).get("key") or snap.get("domain_key")
        payload = build_analysis_payload(
            cleaner,
            df_clean,
            filename,
            domain_override=domain_override,
            source_csv_path=csv_export_url,
            is_live_url=True,
        )
        new_sess = sessions.get(payload["session_id"]) or {}
        snap_bundle = _build_session_snapshot_dict(new_sess)
        updated_info = reports_store.add_snapshot(
            owner_email=owner_email,
            report_id=report_id,
            new_payload=snap_bundle,
            domain_info=payload.get("domain"),
        )
        new_sess["kpis"] = updated_info["kpis"]
        sessions.delete(payload["session_id"])
        return {
            "session_data": new_sess,
            "anomaly_summary": (new_sess.get("audit_log") or {}).get("anomaly_summary", {}),
            "snapshot_info": updated_info,
        }

    # File-based report test-run: reuse latest encrypted snapshot safely
    audit_log = snap.get("audit_log") or {}
    return {
        "session_data": snap,
        "anomaly_summary": audit_log.get("anomaly_summary", {}),
        "snapshot_info": {"report_id": report_id},
    }


def _dispatch_telegram_job(session_data: dict, targets=None) -> dict:
    from telegram_client import dispatch_executive_report
    return dispatch_executive_report(session_data, targets=targets)


@app.route("/api/reports/<report_id>/schedule", methods=["GET"])
@require_auth
def get_report_schedule(report_id: str):
    user = get_current_user()
    if not reports_store.get_report(user, report_id):
        return jsonify({"success": False, "error": "Report not found or access denied."}), 404
    sched = scheduler_service.get_schedule(user, report_id)
    return jsonify(sanitize_for_json({"success": True, "schedule": sched}))


@app.route("/api/reports/<report_id>/schedule", methods=["POST"])
@require_auth
@require_plan("business")
def upsert_report_schedule(report_id: str):
    user = get_current_user()
    if not reports_store.get_report(user, report_id):
        return jsonify({"success": False, "error": "Report not found or access denied."}), 404
    data = request.get_json(silent=True) or {}
    cadence = (data.get("cadence") or "weekly_mon").strip()
    targets = data.get("targets") or []
    if isinstance(targets, str):
        targets = [t.strip() for t in re.split(r"[,;\n\r]+", targets) if t.strip()]
    alert_only = bool(data.get("alert_only_on_anomalies", False))
    hour_utc = int(data.get("hour_utc", 4))
    enabled = bool(data.get("enabled", True))

    try:
        sched = scheduler_service.upsert_schedule(
            owner_email=user,
            report_id=report_id,
            cadence=cadence,
            targets=targets,
            alert_only_on_anomalies=alert_only,
            hour_utc=hour_utc,
            enabled=enabled,
        )
        return jsonify(sanitize_for_json({"success": True, "schedule": sched}))
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400


@app.route("/api/reports/<report_id>/schedule", methods=["DELETE"])
@require_auth
def delete_report_schedule(report_id: str):
    user = get_current_user()
    if not reports_store.get_report(user, report_id):
        return jsonify({"success": False, "error": "Report not found or access denied."}), 404
    removed = scheduler_service.delete_schedule(user, report_id)
    return jsonify({"success": True, "removed": removed})


@app.route("/api/reports/<report_id>/schedule/test-run", methods=["POST"])
@require_auth
@require_plan("business")
def test_run_report_schedule(report_id: str):
    user = get_current_user()
    if not reports_store.get_report(user, report_id):
        return jsonify({"success": False, "error": "Report not found or access denied."}), 404
    data = request.get_json(silent=True) or {}
    targets = data.get("targets")
    if isinstance(targets, str):
        targets = [t.strip() for t in re.split(r"[,;\n\r]+", targets) if t.strip()]
    try:
        res = scheduler_service.run_single(
            owner_email=user,
            report_id=report_id,
            runner_fn=_execute_scheduled_refresh_job,
            dispatch_fn=_dispatch_telegram_job,
            override_targets=targets,
        )
        return jsonify(sanitize_for_json({"success": True, "result": res}))
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400
    except Exception as e:
        return jsonify({"success": False, "error": f"Scheduled test run failed: {str(e)}"}), 502


@app.route("/api/preview/<session_id>")
def preview_dashboard(session_id: str):
    """Serve standalone interactive HTML executive dashboard (view-only shared link)."""
    session = sessions.get(session_id)
    if not session or not session.get("dashboard_html"):
        return jsonify({"error": "Session expired or preview unavailable. Please re-run analysis."}), 404
    return session["dashboard_html"], 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/api/telegram/config", methods=["GET"])
@require_auth
def telegram_config():
    """Returns whether Telegram Bot credentials are configured."""
    from telegram_client import get_default_telegram_config, get_bot_username, poll_and_sync_updates
    token, chat_id = get_default_telegram_config()
    username = get_bot_username() if token else None

    # Sync any recent updates
    if token:
        try:
            poll_and_sync_updates()
        except Exception:
            pass

    return jsonify({
        "configured": bool(token and chat_id),
        "has_token": bool(token),
        "bot_username": username,
        "chat_id_configured": bool(chat_id),
        "default_chat_id": (chat_id[:4] + "..." + chat_id[-4:]) if chat_id and len(chat_id) > 8 else chat_id,
        "recent_subscribers": []
    })


@app.route("/api/telegram/poll-connection", methods=["GET"])
@require_auth
def telegram_poll_connection():
    """Poll Telegram Bot API for incoming /start messages with a matching connection code."""
    from telegram_client import poll_and_sync_updates, get_subscriber_by_param
    code = request.args.get("code", "").strip()
    if not code:
        return jsonify({"connected": False, "error": "Connection code required."}), 400

    try:
        poll_and_sync_updates()
    except Exception:
        pass

    sub = get_subscriber_by_param(code)
    if sub:
        uname = sub.get("username")
        fn = sub.get("first_name")
        label = f"{fn} (@{uname})" if (fn and uname) else (f"@{uname}" if uname else (fn or f"Chat {sub['chat_id']}"))
        return jsonify({
            "connected": True,
            "chat_id": sub["chat_id"],
            "username": uname,
            "first_name": fn,
            "label": label
        })

    return jsonify({"connected": False})


@app.route("/api/telegram/dispatch", methods=["POST"])
@require_auth
@require_plan("business")
def telegram_dispatch():
    """Dispatch executive digest and interactive HTML report directly to Telegram (single or multiple targets)."""
    data = request.get_json(silent=True) or {}
    session_id = data.get("session_id")
    if not session_id:
        return jsonify({"error": "Missing session_id."}), 400

    session_data = sessions.get(session_id)
    if not session_data:
        return jsonify({"error": "Session expired or invalid. Please re-run analysis."}), 404

    chat_id = data.get("chat_id")
    targets = data.get("targets")
    bot_token = data.get("bot_token")

    try:
        from telegram_client import dispatch_executive_report
        result = dispatch_executive_report(
            session_data,
            chat_id=chat_id,
            targets=targets,
            bot_token=bot_token,
            session_id=session_id,
        )
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Telegram dispatch failed: {str(e)}"}), 502


def _tg_webhook_secret() -> str:
    return hmac.new(SECRET_KEY.encode("utf-8"), b"autobi-tg-webhook-secret", hashlib.sha256).hexdigest()[:32]


@app.route("/api/telegram/setup-webhook", methods=["POST"])
@require_admin
def setup_telegram_webhook():
    """Register bot webhook, slash commands, and native Menu WebApp launcher."""
    from telegram_client import configure_telegram_bot_webapp, get_webapp_base_url
    data = request.get_json(silent=True) or {}
    webapp_url = (data.get("webapp_url") or get_webapp_base_url()).strip()
    base_root = webapp_url.rsplit("/tg-app", 1)[0].rstrip("/")
    webhook_url = (data.get("webhook_url") or f"{base_root}/api/telegram/webhook").strip()
    try:
        res = configure_telegram_bot_webapp(
            webhook_url=webhook_url,
            webapp_url=webapp_url,
            secret_token=_tg_webhook_secret(),
        )
        return jsonify({"success": True, "webhook_url": webhook_url, "webapp_url": webapp_url, "telegram": res})
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400
    except Exception as e:
        return jsonify({"success": False, "error": f"Failed to configure Telegram bot: {str(e)}"}), 502


@app.route("/api/telegram/webhook", methods=["POST"])
def telegram_webhook():
    """Interactive Telegram Bot Webhook handling /start, /demo, /reports, receipts, data PDFs & spreadsheets."""
    from telegram_client import (
        get_default_telegram_config,
        get_webapp_base_url,
        upsert_subscriber,
        send_telegram_message,
        dispatch_executive_report,
        download_telegram_file,
        claim_telegram_update,
    )

    secret_hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").strip()
    if not secret_hdr or not hmac.compare_digest(secret_hdr, _tg_webhook_secret()):
        return jsonify({"ok": False, "error": "Invalid webhook secret token."}), 403

    update = request.get_json(silent=True) or {}
    raw_update_id = update.get("update_id")
    if raw_update_id is not None:
        try:
            if not claim_telegram_update(int(raw_update_id)):
                return jsonify({"ok": True, "duplicate_update": True})
        except Exception:
            pass
    token = get_default_telegram_config()[0]

    # 0. Handle inline button callbacks (Admin P2P Approve / Reject)
    cb = update.get("callback_query")
    if isinstance(cb, dict):
        cb_id = cb.get("id")
        cb_data = str(cb.get("data") or "").strip()
        cb_msg = cb.get("message") or {}
        cb_chat_id = str((cb_msg.get("chat") or {}).get("id") or "")
        cb_from_obj = cb.get("from")
        cb_from_id = str(cb_from_obj.get("id") or "") if isinstance(cb_from_obj, dict) else ""
        cfg = get_p2p_config()
        if cb_data.startswith(("p2p_approve:", "p2p_reject:")):
            admin_id = cfg["admin_telegram_chat_id"]
            if not admin_id or cb_chat_id != admin_id or (cb_from_obj is not None and cb_from_id != admin_id):
                _answer_tg_callback(token, cb_id, "Unauthorized admin chat.")
                return jsonify({"ok": True, "handled": "p2p_callback_unauthorized"})
            action, intent_id = cb_data.split(":", 1)
            if action == "p2p_approve":
                upd, payment, sub = growth_store.finalize_p2p_intent_paid(
                    intent_id.strip(),
                    approved_by=f"tg_admin:{cb_chat_id}",
                    note="Approved via @auto_bibot",
                )
                if upd and payment:
                    _trigger_p2p_paid_notifications(upd, payment, sub, notify_telegram=False)
                    _answer_tg_callback(token, cb_id, "Payment approved & plan activated!")
                    if token:
                        send_telegram_message(
                            f"✅ <b>Approved:</b> <code>{intent_id}</code> ({upd['plan'].upper()} · {upd['email']})\n"
                            f"Thank-you receipt email queued via Brevo.",
                            cb_chat_id,
                            token,
                        )
                    return jsonify({"ok": True, "handled": "p2p_approved", "intent_id": intent_id})
                _answer_tg_callback(token, cb_id, "Already paid or not found.")
                return jsonify({"ok": True, "handled": "p2p_approve_noop"})
            else:
                upd = growth_store.reject_p2p_intent(
                    intent_id.strip(),
                    reason="Rejected via @auto_bibot",
                    rejected_by=f"tg_admin:{cb_chat_id}",
                )
                _answer_tg_callback(token, cb_id, "Payment intent rejected." if upd else "Intent not found.")
                if upd and token:
                    send_telegram_message(f"❌ <b>Rejected:</b> <code>{intent_id}</code> ({upd['email']})", cb_chat_id, token)
                return jsonify({"ok": True, "handled": "p2p_rejected", "intent_id": intent_id})
        return jsonify({"ok": True, "ignored": True})

    msg = update.get("message") or update.get("channel_post")
    if not isinstance(msg, dict):
        return jsonify({"ok": True, "ignored": True})

    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if not chat_id:
        return jsonify({"ok": True, "ignored": True})

    ctype = chat.get("type", "private")
    uname = chat.get("username") or ""
    fname = chat.get("first_name") or chat.get("title") or ""
    text = (msg.get("text") or msg.get("caption") or "").strip()

    # 0.2 Strictly drop unsupported rich-media before touching downloader or AI models
    blocked_media_keys = ("voice", "audio", "video", "video_note", "animation", "sticker", "contact", "location", "venue", "poll", "dice")
    if any(msg.get(k) is not None for k in blocked_media_keys):
        return jsonify({"ok": True, "ignored": "unsupported_media"})
    raw_doc = msg.get("document")
    if isinstance(raw_doc, dict):
        doc_mime = str(raw_doc.get("mime_type") or "").lower()
        doc_ext_chk = os.path.splitext(str(raw_doc.get("file_name") or ""))[1].lower()
        if doc_mime.startswith(("video/", "audio/")) or doc_ext_chk in (".mp4", ".mov", ".avi", ".mkv", ".webm", ".gif", ".mp3", ".ogg", ".opus", ".wav", ".m4a", ".tgs"):
            return jsonify({"ok": True, "ignored": "unsupported_media"})

    # 0.5 Admin-forwarded @HUMOcardbot incoming credit message -> instant reconciliation
    p2p_cfg = get_p2p_config()
    msg_from_obj = msg.get("from")
    msg_from_id = str(msg_from_obj.get("id") or "") if isinstance(msg_from_obj, dict) else ""
    is_tg_admin = bool(
        p2p_cfg["admin_telegram_chat_id"]
        and str(chat_id) == p2p_cfg["admin_telegram_chat_id"]
        and (msg_from_obj is None or msg_from_id == p2p_cfg["admin_telegram_chat_id"])
    )
    if is_tg_admin:
        humo_parsed = parse_humobot_message(text)
        if humo_parsed:
            res = growth_store.ingest_humo_credit(humo_parsed, source="telegram_forward")
            if res.get("duplicate"):
                if token:
                    send_telegram_message("ℹ️ Duplicate @HUMOcardbot message ignored (already in ledger).", str(chat_id), token)
                return jsonify({"ok": True, "handled": "humo_duplicate"})
            if res.get("matched") and res.get("intent") and res.get("payment"):
                _trigger_p2p_paid_notifications(res["intent"], res["payment"], res.get("subscription"), notify_telegram=False)
                it = res["intent"]
                if token:
                    send_telegram_message(
                        f"✅ <b>Matched &amp; Activated!</b>\n"
                        f"• Amount: <b>{int(round(humo_parsed['amount_uzs'])):,} UZS</b>\n"
                        f"• User: <code>{it['email']}</code>\n"
                        f"• Plan: <b>{it['plan'].upper()}</b> ({it['period_months']}m)\n"
                        f"• Receipt email sent via Brevo.",
                        str(chat_id),
                        token,
                    )
                return jsonify({"ok": True, "handled": "humo_matched", "intent_id": it["intent_id"]})
            if token:
                send_telegram_message(
                    f"📥 Logged unmatched deposit: <b>{int(round(humo_parsed['amount_uzs'])):,} UZS</b> "
                    f"(card *{humo_parsed.get('card_last4') or '????'}). Open /admin to assign manually.",
                    str(chat_id),
                    token,
                )
            return jsonify({"ok": True, "handled": "humo_unmatched"})

    param = None
    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) > 1:
            param = parts[1].strip()

    upsert_subscriber({
        "chat_id": chat_id,
        "username": uname,
        "first_name": fname,
        "chat_type": ctype,
        "last_start_param": param,
    })

    if not token:
        return jsonify({"ok": True, "handled": "stored_no_token"})

    webapp_base = get_webapp_base_url()

    # 1. Photo or PNG/JPG/WEBP/PDF sent to @auto_bibot -> classify Payment Check vs Raw Data PDF
    receipt_file_id = None
    receipt_name = "document"
    photos = msg.get("photo")
    doc = msg.get("document")
    if isinstance(photos, list) and photos:
        best_photo = photos[-1] if isinstance(photos[-1], dict) else None
        if best_photo and best_photo.get("file_id"):
            receipt_file_id = best_photo["file_id"]
            receipt_name = "telegram_photo.jpg"
    elif isinstance(doc, dict) and doc.get("file_id"):
        doc_name = (doc.get("file_name") or "").strip()
        receipt_ext = os.path.splitext(doc_name)[1].lower()
        if receipt_ext in (".png", ".jpg", ".jpeg", ".webp", ".pdf"):
            receipt_file_id = doc["file_id"]
            receipt_name = doc_name or f"telegram_upload{receipt_ext}"

    def _run_tg_receipt_or_pdf():
        try:
            buf, _ = download_telegram_file(receipt_file_id, token)
            raw_bytes = buf.read(_RECEIPT_MAX_BYTES + 1)
            if len(raw_bytes) > _RECEIPT_MAX_BYTES:
                send_telegram_message("⚠️ File must be 10 MB or smaller.", str(chat_id), token)
                return {"ok": True, "handled": "tg_receipt_too_large"}
            mime_type = _detect_receipt_mime(raw_bytes)
            if not mime_type or mime_type not in _RECEIPT_ALLOWED_MIMES:
                send_telegram_message("⚠️ Unsupported file format. Please send PNG, JPG, WEBP, PDF, XLSX, or CSV.", str(chat_id), token)
                return {"ok": True, "handled": "tg_receipt_bad_mime"}

            cfg = get_p2p_config()
            receipt_sha = hashlib.sha256(raw_bytes).hexdigest()

            sender_tg_email = normalize_email(f"tg_{chat_id}@telegram.autobi.uz")
            sender_is_admin = bool(cfg["admin_telegram_chat_id"] and str(chat_id) == cfg["admin_telegram_chat_id"])

            m_intent = re.search(r"\b(p2p_[a-f0-9]{8,24})\b", text, re.IGNORECASE)
            target_intent = growth_store.get_p2p_intent(m_intent.group(1).lower()) if m_intent else None
            # Only allow linking to an intent owned by this Telegram user (or by the configured admin)
            if target_intent and not sender_is_admin and normalize_email(target_intent["email"]) != sender_tg_email:
                target_intent = None

            exp_exact = target_intent["exact_amount_uzs"] if target_intent else 0.0
            exp_base = target_intent["base_amount_uzs"] if target_intent else 0.0
            ocr_res = verify_receipt_with_gemini(
                raw_bytes,
                mime_type=mime_type,
                expected_exact_uzs=exp_exact,
                expected_base_uzs=exp_base,
                expected_card_last4=cfg["card_last4"],
            )
            if not ocr_res.get("available"):
                send_telegram_message(f"⚠️ Document classifier/OCR unavailable: {ocr_res.get('reason')}", str(chat_id), token)
                return {"ok": True, "handled": "tg_receipt_ocr_unavailable"}

            ext = (ocr_res or {}).get("extracted") or {}
            doc_cat = str(ext.get("document_category") or "").strip().lower()
            is_check = (doc_cat == "payment_receipt") or bool(ext.get("is_payment_receipt"))
            is_raw_table = (not is_check) and (doc_cat == "business_data_table" or bool(ext.get("has_extractable_table")))
            doc_summary = str(ext.get("document_summary") or "").strip()

            # Branch A: Raw Business Data PDF / Table Image -> Extract CSV & run AutoBI Data/Power BI Engine!
            if is_raw_table and not target_intent:
                csv_text, tbl_meta = extract_table_csv_from_pdf_with_gemini(raw_bytes, mime_type=mime_type)
                if not csv_text:
                    send_telegram_message(
                        f"📊 Detected a business data table ({doc_summary or receipt_name}), "
                        f"but extraction failed: {tbl_meta.get('error', 'unknown error')}.\n"
                        f"Tip: export or send as <code>.xlsx</code> or <code>.csv</code> for 100% lossless ingestion.",
                        str(chat_id),
                        token,
                    )
                    return {"ok": True, "handled": "tg_data_pdf_extract_failed"}
                base_csv_name = (os.path.splitext(receipt_name)[0] or "pdf_data") + ".csv"
                cleaner = SelfHealingCleaner(io.BytesIO(csv_text.encode("utf-8")), filename=base_csv_name)
                df_clean = cleaner.clean()
                payload = build_analysis_payload(cleaner, df_clean, receipt_name)
                sess_data = sessions.get(payload["session_id"]) or {}
                dispatch_executive_report(
                    sess_data,
                    targets=[str(chat_id)],
                    bot_token=token,
                    session_id=payload["session_id"],
                    webapp_url=webapp_base,
                )
                return {"ok": True, "handled": "tg_data_pdf_bi", "session_id": payload["session_id"]}

            # Branch B: Unrelated document / photo (neither payment check nor raw data table)
            if not is_check:
                send_telegram_message(
                    f"ℹ️ <b>Not recognized as a payment check or BI data table</b>\n"
                    f"• Summary: {doc_summary or 'Unrecognized image/PDF content'}\n"
                    f"• Send a payment receipt (Payme/Click/Paynet/Bank) to verify payment, or a <code>.xlsx</code> / <code>.csv</code> / tabular PDF for AutoBI analytics.",
                    str(chat_id),
                    token,
                )
                return {"ok": True, "handled": "tg_document_other"}

            # Branch C: Payment Receipt / Check -> OCR verification & Humo ledger cross-check
            ocr_amt = float(ext.get("amount_uzs") or 0.0)
            ocr_app = str(ext.get("payment_app") or "Unknown app")
            ocr_card = str(ext.get("recipient_card_last4") or "")
            ocr_status = str(ext.get("status") or "unknown")
            ocr_tx_id = str(ext.get("transaction_id") or "")
            ocr_conf = float(ext.get("confidence") or 0.0)
            tampered = bool(ext.get("tampering_detected"))
            model_used = ocr_res.get("model") or cfg["gemini_ocr_model"]

            if not target_intent and ocr_amt > 0 and not tampered:
                for candidate in growth_store.list_p2p_intents(status="pending", limit=50):
                    if not sender_is_admin and normalize_email(candidate["email"]) != sender_tg_email:
                        continue
                    if abs(candidate["exact_amount_uzs"] - ocr_amt) <= 50.0 or abs(candidate["base_amount_uzs"] - ocr_amt) <= 50.0:
                        target_intent = candidate
                        break

            humo_match = None
            if ocr_amt > 0:
                for tx in growth_store.list_humo_incoming_txs(limit=50):
                    if abs(float(tx.get("amount_uzs") or 0.0) - ocr_amt) <= 50.0:
                        if not tx.get("card_last4") or not cfg["card_last4"] or tx["card_last4"] == cfg["card_last4"]:
                            humo_match = tx
                            break

            if target_intent:
                dup_id = growth_store.is_duplicate_receipt(receipt_sha, receipt_tx_id=ocr_tx_id, exclude_intent_id=target_intent["intent_id"])
                if dup_id:
                    send_telegram_message("⚠️ This payment check was already submitted for another intent.", str(chat_id), token)
                    return {"ok": True, "handled": "tg_receipt_duplicate"}
                eval_res = evaluate_receipt_against_intent(ocr_res, target_intent, expected_card_last4=cfg["card_last4"])
                outcome = growth_store.attach_receipt_ocr_to_intent(
                    intent_id=target_intent["intent_id"],
                    receipt_sha256=receipt_sha,
                    ocr_result=ocr_res,
                    evaluation=eval_res,
                    card_last4=cfg["card_last4"],
                )
                upd_it = outcome.get("intent") or target_intent
                if outcome.get("auto_activated") and outcome.get("payment"):
                    _trigger_p2p_paid_notifications(upd_it, outcome["payment"], outcome.get("subscription"), notify_telegram=False)
                    send_telegram_message(
                        f"✅ <b>Check Verified &amp; Plan Activated!</b>\n"
                        f"• App: <b>{html.escape(ocr_app)}</b> · <b>{int(round(ocr_amt)):,} UZS</b>\n"
                        f"• Plan: <b>{html.escape(upd_it['plan'].upper())}</b> → <code>{html.escape(upd_it['email'])}</code>\n"
                        f"• Receipt email sent.",
                        str(chat_id),
                        token,
                    )
                    return {"ok": True, "handled": "tg_receipt_activated", "intent_id": upd_it["intent_id"]}
                elif outcome.get("status") in ("receipt_verified_awaiting_bank", "manual_review"):
                    _notify_admin_telegram_p2p(upd_it, ocr_result=ocr_res, evaluation=eval_res)
                    send_telegram_message(
                        f"🧾 <b>Check Verified ({html.escape(ocr_app)} · {int(round(ocr_amt)):,} UZS)</b>\n"
                        f"Linked to intent <code>{html.escape(upd_it['intent_id'])}</code>. Waiting for Humo deposit confirmation.",
                        str(chat_id),
                        token,
                    )
                    return {"ok": True, "handled": "tg_receipt_linked", "intent_id": upd_it["intent_id"]}

            card_line = f"*{html.escape(ocr_card)}" if ocr_card else "masked"
            status_label = html.escape(ocr_status.capitalize())
            currency_txt = html.escape(str(ext.get("currency") or "UZS"))
            lines = [
                "🧾 <b>Payment Check Verified</b>",
                f"• Status: <b>{status_label}</b>",
                f"• App: <b>{html.escape(ocr_app)}</b>",
                f"• Amount: <b>{int(round(ocr_amt)):,} {currency_txt}</b>",
                f"• Card: <b>{card_line}</b>",
            ]
            if humo_match:
                lines.append(f"• Deposit: <b>✅ Received on *{html.escape(cfg['card_last4'])}</b>")
            send_telegram_message("\n".join(lines), str(chat_id), token)
            return {
                "ok": True,
                "handled": "tg_receipt_checked",
                "ocr_amount_uzs": ocr_amt,
                "humo_matched_tx": humo_match["tx_id"] if humo_match else "",
            }
        except Exception as exc:
            app.logger.exception("Telegram receipt/PDF worker error")
            try:
                send_telegram_message(f"⚠️ Could not inspect document: {html.escape(str(exc)[:180])}", str(chat_id), token)
            except Exception:
                pass
            return {"ok": True, "handled": "tg_receipt_error"}

    if receipt_file_id:
        if ctype != "private":
            return jsonify({"ok": True, "ignored": "group_receipt"})
        if app.config.get("TESTING"):
            return jsonify(_run_tg_receipt_or_pdf())
        threading.Thread(target=_run_tg_receipt_or_pdf, daemon=True).start()
        return jsonify({"ok": True, "queued": "tg_receipt_or_pdf"})

    # 2. Spreadsheet file directly dropped into Telegram chat -> instant BI + Mini App button!
    if isinstance(doc, dict) and doc.get("file_id"):
        doc_name = (doc.get("file_name") or "telegram_sheet.xlsx").strip()
        ext = os.path.splitext(doc_name)[1].lower()
        if ext not in (".xlsx", ".xls", ".csv"):
            if ctype == "private":
                send_telegram_message(
                    "⚠️ Please send an <b>.xlsx</b>, <b>.xls</b>, or <b>.csv</b> spreadsheet for automated BI analysis.",
                    str(chat_id),
                    token,
                )
            return jsonify({"ok": True, "handled": "unsupported_doc"})
        try:
            buf, _ = download_telegram_file(doc["file_id"], token)
            cleaner = SelfHealingCleaner(buf, filename=doc_name)
            df_clean = cleaner.clean()
            payload = build_analysis_payload(cleaner, df_clean, doc_name)
            sess_data = sessions.get(payload["session_id"]) or {}
            dispatch_executive_report(
                sess_data,
                targets=[str(chat_id)],
                bot_token=token,
                session_id=payload["session_id"],
                webapp_url=webapp_base,
            )
            return jsonify({"ok": True, "handled": "document", "session_id": payload["session_id"]})
        except Exception as exc:
            if ctype == "private":
                send_telegram_message(f"⚠️ Could not process <code>{doc_name}</code>: {exc}", str(chat_id), token)
            return jsonify({"ok": True, "handled": "document_error"})

    # 2. Bot slash commands
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if cmd == "/start":
        greeting = (
            "👋 <b>Welcome to AutoBI Studio &amp; Mini App!</b>\n\n"
            "• Tap <b>Open AutoBI Mini App</b> below to inspect Data Readiness, normalize data, build Geo Maps &amp; explore interactive slicers inside Telegram.\n"
            "• Or drop any <code>.xlsx</code> / <code>.csv</code> spreadsheet directly in this chat for instant KPIs, CFO anomaly checks &amp; Power BI export."
        )
        markup = {"inline_keyboard": [[{"text": "🚀 App", "web_app": {"url": webapp_base}}]]} if ctype == "private" else None
        send_telegram_message(greeting, str(chat_id), token, reply_markup=markup)
        return jsonify({"ok": True, "handled": "start"})

    if cmd == "/demo":
        arg = text.split()[1].strip().lower() if len(text.split()) > 1 else "sales"
        if arg not in ("sales", "marketing", "hr", "inventory", "finance", "generic", "crm", "uzum"):
            arg = "sales"
        try:
            df_raw = generate_synthetic_demo_df(arg)
            cleaner = SelfHealingCleaner(df_raw, filename=f"demo_{arg}_dataset.xlsx")
            df_clean = cleaner.clean()
            override = None if arg in ("crm", "uzum") else arg
            payload = build_analysis_payload(cleaner, df_clean, f"demo_{arg}_dataset.xlsx", domain_override=override)
            sess_data = sessions.get(payload["session_id"]) or {}
            dispatch_executive_report(
                sess_data,
                targets=[str(chat_id)],
                bot_token=token,
                session_id=payload["session_id"],
                webapp_url=webapp_base,
            )
            return jsonify({"ok": True, "handled": "demo", "session_id": payload["session_id"]})
        except Exception as exc:
            send_telegram_message(f"⚠️ Demo error: {exc}", str(chat_id), token)
            return jsonify({"ok": True, "handled": "demo_error"})

    if cmd == "/reports" and ctype == "private":
        tg_email = f"tg_{chat_id}@telegram.autobi.uz"
        reps = reports_store.list_reports(tg_email)
        if not reps:
            markup = {"inline_keyboard": [[{"text": "🚀 Open AutoBI Mini App", "web_app": {"url": webapp_base}}]]}
            send_telegram_message(
                "📁 You don't have any saved reports yet. Open the Mini App or send a spreadsheet here to analyze and save!",
                str(chat_id),
                token,
                reply_markup=markup,
            )
        else:
            kb = [[{
                "text": f"📊 {r.get('title', 'Report')[:28]}",
                "web_app": {"url": f"{webapp_base}?report={r['report_id']}"}
            }] for r in reps[:5]]
            send_telegram_message(
                f"📁 <b>Your Saved Reports ({len(reps)}):</b>\nTap a report below to open interactive charts &amp; MoM deltas:",
                str(chat_id),
                token,
                reply_markup={"inline_keyboard": kb},
            )
        return jsonify({"ok": True, "handled": "reports"})

    if cmd == "/help" and ctype == "private":
        help_msg = (
            "🤖 <b>AutoBI Studio Bot Commands</b>\n\n"
            "• <b>Send any Excel/CSV file</b> → Data Readiness score, KPIs, Geo Map detection &amp; Power BI dashboard\n"
            "• <code>/start</code> — Open the AutoBI Telegram Mini App (Data Prep, Geo Maps, Append/Join)\n"
            "• <code>/demo sales|finance|crm|inventory</code> — Run an instant sample analysis\n"
            "• <code>/reports</code> — Open your encrypted Saved Reports"
        )
        markup = {"inline_keyboard": [[{"text": "🚀 Launch Mini App", "web_app": {"url": webapp_base}}]]}
        send_telegram_message(help_msg, str(chat_id), token, reply_markup=markup)
        return jsonify({"ok": True, "handled": "help"})

    return jsonify({"ok": True, "handled": "noop"})


@app.route("/api/purge/<session_id>", methods=["POST", "DELETE"])
@require_auth
def purge_session(session_id: str):
    """Explicit data privacy purge: permanently wipes session from server RAM and disk."""
    success = sessions.delete(session_id)
    return jsonify({
        "success": success,
        "message": "Session and all associated data permanently purged from server memory and disk storage."
    })


@app.route("/api/download/<session_id>")
@require_auth
def download_pack(session_id: str):
    session = sessions.get(session_id)
    if not session:
        return jsonify({"error": "Session expired or invalid. Please re-run the analysis."}), 404

    quicklaunch_bat = """@echo off
echo ===============================================================================
echo AutoBI - Quick Launch Power BI Starter Kit
echo ===============================================================================
echo.
echo 1. Opening Offline Executive Dashboard Preview in browser...
start "" "Executive_Dashboard_Preview.html"
echo 2. Opening Measures Cheatsheet...
start "" "POWER_BI_MEASURES_CHEATSHEET.md"
echo.
echo 3. Launching Power BI Project directly...
start "" "AutoBI_Project.pbip" 2>nul || start "" "C:\\Program Files\\Microsoft Power BI Desktop\\bin\\PBIDesktop.exe" "AutoBI_Project.pbip" 2>nul || echo [Notice] Power BI Desktop was not found at standard path. Please double-click 'AutoBI_Project.pbip' directly.
echo.
echo Done! All measures, tables, and column types are pre-loaded in AutoBI_Project.pbip.
pause
"""

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cleaned_data.csv", session["cleaned_csv"])
        zf.writestr("LoadData.m", session["m_script"])
        zf.writestr("dax_measures.dax", session["dax_content"])
        zf.writestr("POWER_BI_MEASURES_CHEATSHEET.md", session["cheatsheet"])
        zf.writestr("audit_log.json", json.dumps(session["audit_log"], indent=2, default=str))
        zf.writestr("Executive_Dashboard_Preview.html", session.get("dashboard_html", ""))
        zf.writestr("QuickLaunch_PowerBI.bat", quicklaunch_bat)
        zf.writestr("README.txt", session["readme"])

        # Include native Power BI Project (.pbip) bundle
        pbip_files = session.get("pbip_files", {})
        for rel_path, file_content in pbip_files.items():
            zf.writestr(rel_path, file_content)

    zip_buffer.seek(0)
    _track_backend_feature("download_pbip_zip", section="export")
    download_filename = f"powerbi_{session.get('filename', 'pack').split('.')[0]}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
    return send_file(
        zip_buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name=download_filename
    )


# ============================================================================
# REAL-TIME BEHAVIORAL TELEMETRY, EXIT-INTENT FREE TRIAL & ADMIN DASHBOARD
# ============================================================================

def _parse_admin_filters() -> dict:
    rng = (request.args.get("range") or "30d").strip().lower()
    now = time.time()
    since_ts = None
    until_ts = None
    if rng == "24h":
        since_ts = now - 86400
    elif rng == "7d":
        since_ts = now - 7 * 86400
    elif rng == "30d":
        since_ts = now - 30 * 86400
    elif rng == "90d":
        since_ts = now - 90 * 86400
    elif rng == "all":
        since_ts = None

    raw_from = (request.args.get("from") or "").strip()
    raw_to = (request.args.get("to") or "").strip()
    if raw_from:
        try:
            since_ts = datetime.strptime(raw_from, "%Y-%m-%d").timestamp()
        except ValueError:
            pass
    if raw_to:
        try:
            until_ts = datetime.strptime(raw_to, "%Y-%m-%d").timestamp() + 86399
        except ValueError:
            pass

    return {
        "range": rng,
        "since_ts": since_ts,
        "until_ts": until_ts,
        "segment": (request.args.get("segment") or "all").strip().lower(),
        "plan": (request.args.get("plan") or "all").strip().lower(),
        "status": (request.args.get("status") or "all").strip().lower(),
        "payment_status": (request.args.get("payment_status") or "all").strip().lower(),
        "page": (request.args.get("page") or "all").strip(),
        "section": (request.args.get("section") or "all").strip(),
        "feature": (request.args.get("feature") or "all").strip(),
        "event_type": (request.args.get("event_type") or "all").strip(),
        "search": (request.args.get("search") or "").strip(),
    }


@app.route("/api/events/track", methods=["POST"])
def track_user_events():
    """Ingest real-time anonymized or authenticated page/section/feature events."""
    if not _check_rate_limit("events_track", get_client_ip(), max_hits=120, window_sec=60):
        return jsonify({"success": False, "error": "Too many events. Please slow down."}), 429
    raw = request.get_data(cache=False, as_text=True) or "{}"
    try:
        data = json.loads(raw)
    except Exception:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "Invalid event payload."}), 400

    user = get_current_user()
    visitor_id = str(data.get("visitor_id") or request.cookies.get("autobi_vid") or uuid.uuid4().hex[:16])[:64]
    default_lang = normalize_lang(data.get("lang") or resolve_lang(request)) or "en"
    default_device = str(data.get("device") or "desktop")[:24]

    events_batch = data.get("events") if isinstance(data.get("events"), list) else [data]
    recorded = 0
    for ev in events_batch[:25]:
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("event_type") or "interaction").strip()[:48]
        page = str(ev.get("page") or "/").strip()[:80]
        section = str(ev.get("section") or "").strip()[:64]
        feature = str(ev.get("feature") or "").strip()[:80]
        device = str(ev.get("device") or default_device).strip()[:24]
        lang = normalize_lang(ev.get("lang") or default_lang) or default_lang
        props = ev.get("props") if isinstance(ev.get("props"), dict) else {}
        growth_store.record_event(
            visitor_id=visitor_id,
            event_type=ev_type,
            page=page,
            section=section,
            feature=feature,
            email=user,
            device=device,
            lang=lang,
            props=props,
        )
        recorded += 1

    res = jsonify({"success": True, "recorded": recorded})
    if not request.cookies.get("autobi_vid"):
        res.set_cookie("autobi_vid", visitor_id, max_age=180 * 86400, samesite="Lax", secure=_is_https_request())
    return res


@app.route("/api/trial/eligibility", methods=["GET"])
def trial_eligibility():
    """Return whether the current visitor/user can claim the 1-month no-card Pro trial."""
    user = get_current_user()
    if not user:
        return jsonify({
            "success": True,
            "authenticated": False,
            "eligible": True,
            "plan": "starter",
            "status": "free",
            "trial_used": False,
        })
    sub = growth_store.get_subscription(user)
    eligible = (sub["status"] == "free" and not sub["trial_used"])
    return jsonify(sanitize_for_json({
        "success": True,
        "authenticated": True,
        "user": user,
        "eligible": eligible,
        "plan": sub["plan"],
        "status": sub["status"],
        "trial_used": sub["trial_used"],
        "current_period_end": sub["current_period_end"],
    }))


@app.route("/api/trial/activate", methods=["POST"])
def activate_exit_intent_trial():
    """Activate a 1-month free Pro trial with zero card requirement and zero auto-withdraw."""
    client_ip = get_client_ip()
    if not _check_rate_limit("trial_activate_ip", client_ip, max_hits=5, window_sec=86400):
        return jsonify({"success": False, "error": "Too many trial requests from this network. Please try again later."}), 429
    data = request.get_json(silent=True) or {}
    lang = normalize_lang(data.get("lang") or resolve_lang(request)) or "en"
    user = get_current_user()
    is_new_user = False
    full_name = (data.get("full_name") or "").strip()

    if not user:
        if not check_login_rate_limit(client_ip):
            return jsonify({"success": False, "error": "Too many failed attempts. Please wait 15 minutes before trying again."}), 429
        email = normalize_email(data.get("email") or "")
        password = (data.get("password") or "").strip()
        if not email or not _EMAIL_RE.match(email):
            return jsonify({"success": False, "error": "Please enter a valid email address."}), 400
        if len(password) < 8:
            return jsonify({"success": False, "error": "Please choose a password (at least 8 characters)."}), 400

        if users_vault.user_exists(email):
            auth_state, profile = users_vault.authenticate_user(email, password)
            if auth_state != "ok":
                record_failed_login(client_ip)
                return jsonify({"success": False, "error": "Invalid email or password."}), 401
            reset_failed_logins(client_ip)
            full_name = full_name or (profile or {}).get("full_name", "")
        else:
            created, _ = users_vault.create_user(email, password, full_name=full_name)
            if not created:
                return jsonify({"success": False, "error": "Unable to register account. Please try signing in."}), 409
            is_new_user = True
        user = email
    else:
        prof = users_vault.get_user_profile(user) or {}
        full_name = full_name or prof.get("full_name", "")

    ok, result = growth_store.activate_free_trial(user, full_name=full_name, plan="pro", days=30, lang=lang)
    if not ok:
        return jsonify(sanitize_for_json({"success": False, "error": result.get("error", "Trial unavailable."), "subscription": result.get("subscription")})), 409

    if is_new_user:
        send_email_async(send_welcome_email, user, full_name=full_name, lang=lang)
    send_email_async(
        send_trial_started_email,
        user,
        plan=result["plan"],
        period_end_ts=result["current_period_end"],
        full_name=full_name,
        lang=lang,
    )

    growth_store.record_event(
        visitor_id=str(data.get("visitor_id") or request.cookies.get("autobi_vid") or "server")[:64],
        event_type="trial_activated",
        page=str(data.get("page") or "/")[:80],
        section="pricing",
        feature="exit_intent_trial_1m",
        email=user,
        device=str(data.get("device") or "desktop")[:24],
        lang=lang,
        props={"no_card_required": True, "auto_renew": False, "new_account": is_new_user},
    )

    res = jsonify(sanitize_for_json({
        "success": True,
        "user": user,
        "full_name": full_name,
        "subscription": result,
        "message": "Your 1-month free Pro trial is active! No card required and zero auto-withdraw.",
        "redirect_url": url_for("studio"),
    }))
    return _attach_auth_cookie(res, user)


@app.route("/admin")
def admin_dashboard():
    """Render the role-gated Admin Analytics, Billing & Email Dashboard."""
    lang = resolve_lang(request)
    theme = resolve_theme(request)
    user = get_current_user()
    res = make_response(render_template(
        "admin.html",
        lang=lang,
        theme=theme,
        current_user=user,
        is_admin=is_admin_user(user),
    ))
    return _apply_ui_pref_cookies(res)


@app.route("/api/admin/overview", methods=["GET"])
@require_admin
def admin_overview_api():
    flt = _parse_admin_filters()
    users_list = users_vault.list_all_users()
    data = growth_store.get_admin_overview(users_list, flt)
    data["email_config"] = get_email_config()
    data["filters"] = {k: v for k, v in flt.items() if k not in ("since_ts", "until_ts")}
    return jsonify(sanitize_for_json({"success": True, **data}))


@app.route("/api/admin/users", methods=["GET"])
@require_admin
def admin_users_api():
    flt = _parse_admin_filters()
    users_list = users_vault.list_all_users()
    data = growth_store.get_admin_users(users_list, flt)
    return jsonify(sanitize_for_json({"success": True, **data}))


@app.route("/api/admin/users/subscription", methods=["POST"])
@require_admin
def admin_update_user_subscription():
    data = request.get_json(silent=True) or {}
    email = normalize_email(data.get("email") or "")
    if not email or not _EMAIL_RE.match(email):
        return jsonify({"success": False, "error": "Valid user email is required."}), 400
    action = str(data.get("action") or "set_plan").strip().lower()
    send_notice = bool(data.get("send_email", True))
    prof = users_vault.get_user_profile(email) or {}
    full_name = (data.get("full_name") or prof.get("full_name") or "").strip()
    lang = normalize_lang(data.get("lang") or "en") or "en"

    if action == "grant_trial":
        days = max(1, min(90, int(data.get("period_days") or 30)))
        sub = growth_store.upsert_subscription(
            email=email,
            plan=data.get("plan") or "pro",
            status="trialing",
            period_days=days,
            billing_cycle="trial_30d",
            auto_renew=False,
            no_card_required=True,
            full_name=full_name,
            lang=lang,
            trial_used=True,
            notes=str(data.get("notes") or "Granted by admin"),
        )
        if send_notice:
            send_email_async(
                send_trial_started_email,
                email,
                plan=sub["plan"],
                period_end_ts=sub["current_period_end"],
                full_name=full_name,
                lang=lang,
            )
    else:
        plan = str(data.get("plan") or "pro").strip().lower()
        status = str(data.get("status") or "active").strip().lower()
        days = int(data.get("period_days") or 30) if status in ("active", "trialing") else None
        sub = growth_store.upsert_subscription(
            email=email,
            plan=plan,
            status=status,
            period_days=days,
            billing_cycle=str(data.get("billing_cycle") or "monthly"),
            auto_renew=bool(data.get("auto_renew", False)),
            no_card_required=(status != "active"),
            full_name=full_name,
            lang=lang,
            notes=str(data.get("notes") or "Updated by admin"),
        )
    return jsonify(sanitize_for_json({"success": True, "subscription": sub}))


@app.route("/api/admin/payments", methods=["GET"])
@require_admin
def admin_payments_list():
    flt = _parse_admin_filters()
    data = growth_store.get_admin_payments(flt)
    return jsonify(sanitize_for_json({"success": True, **data}))


@app.route("/api/admin/payments", methods=["POST"])
@require_admin
def admin_record_payment():
    data = request.get_json(silent=True) or {}
    email = normalize_email(data.get("email") or "")
    if not email or not _EMAIL_RE.match(email):
        return jsonify({"success": False, "error": "Valid customer email is required."}), 400
    plan = str(data.get("plan") or "pro").strip().lower()
    currency = str(data.get("currency") or "USD").upper()
    amount_usd = float(data["amount_usd"]) if data.get("amount_usd") not in (None, "") else None
    amount_uzs = float(data["amount_uzs"]) if data.get("amount_uzs") not in (None, "") else None
    status = str(data.get("status") or "paid").strip().lower()
    provider = str(data.get("provider") or "manual").strip()
    period_months = int(data.get("period_months") or 1)
    reference = str(data.get("reference") or "").strip()
    send_notice = bool(data.get("send_email", True))
    lang = normalize_lang(data.get("lang") or "en") or "en"
    prof = users_vault.get_user_profile(email) or {}
    full_name = (data.get("full_name") or prof.get("full_name") or "").strip()

    payment, sub = growth_store.record_payment(
        email=email,
        plan=plan,
        amount_usd=amount_usd,
        currency=currency,
        amount_uzs=amount_uzs,
        status=status,
        provider=provider,
        period_months=period_months,
        full_name=full_name,
        reference=reference,
        lang=lang,
        activate_subscription=True,
    )

    if status == "paid" and send_notice:
        send_email_async(
            send_payment_thanks_email,
            email,
            plan=payment["plan"],
            amount_usd=payment["amount_usd"],
            currency=payment["currency"],
            amount_uzs=payment["amount_uzs"],
            period_end_ts=(sub or {}).get("current_period_end"),
            payment_id=payment["payment_id"],
            full_name=full_name,
            lang=lang,
        )

    return jsonify(sanitize_for_json({"success": True, "payment": payment, "subscription": sub}))


@app.route("/api/admin/interactions", methods=["GET"])
@require_admin
def admin_interactions_api():
    flt = _parse_admin_filters()
    limit = int(request.args.get("limit") or 200)
    data = growth_store.get_admin_interactions(flt, limit=limit)
    return jsonify(sanitize_for_json({"success": True, **data}))


@app.route("/api/admin/emails", methods=["GET"])
@require_admin
def admin_emails_api():
    etype = request.args.get("email_type") or "all"
    st = request.args.get("status") or "all"
    logs = growth_store.list_email_logs(limit=150, email_type=etype, status=st)
    return jsonify(sanitize_for_json({
        "success": True,
        "logs": logs,
        "config": get_email_config(),
    }))


@app.route("/api/admin/emails/test", methods=["POST"])
@require_admin
def admin_send_test_email():
    data = request.get_json(silent=True) or {}
    to_email = normalize_email(data.get("email") or get_current_user() or "")
    if not to_email or not _EMAIL_RE.match(to_email):
        return jsonify({"success": False, "error": "Please provide a valid recipient email."}), 400
    etype = str(data.get("email_type") or "welcome").strip().lower()
    lang = normalize_lang(data.get("lang") or "en") or "en"
    end_ts = time.time() + 3 * 86400

    if etype == "payment_thanks":
        log = send_payment_thanks_email(to_email, plan="pro", amount_usd=19.0, currency="USD", period_end_ts=time.time() + 30 * 86400, payment_id="pay_test_demo", lang=lang)
    elif etype == "trial_started":
        log = send_trial_started_email(to_email, plan="pro", period_end_ts=time.time() + 30 * 86400, lang=lang)
    elif etype == "renewal_reminder":
        log = send_renewal_reminder_email(to_email, plan="pro", status="trialing", days_left=3.0, period_end_ts=end_ts, stage="3d", lang=lang)
    else:
        log = send_welcome_email(to_email, lang=lang)

    return jsonify(sanitize_for_json({"success": True, "log": log}))


@app.route("/api/admin/emails/run-reminders", methods=["POST"])
@require_admin
def admin_run_reminders_now():
    summary = process_renewal_reminders()
    return jsonify(sanitize_for_json({"success": True, "result": summary}))


# ==============================================================================
# TEMPORARY PERSONAL HUMO CARD P2P CHECKOUT, GEMINI OCR & @HUMOcardbot WEBHOOK
# ==============================================================================

_RECEIPT_ALLOWED_MIMES = {"image/png", "image/jpeg", "image/webp", "application/pdf"}
_RECEIPT_MAX_BYTES = 10 * 1024 * 1024  # 10 MB


def _detect_receipt_mime(file_bytes: bytes, declared_mime: str = "", filename: str = "") -> Optional[str]:
    """Validate receipt image/PDF strictly via magic bytes."""
    if not file_bytes or len(file_bytes) < 12:
        return None
    if file_bytes.startswith(b"%PDF"):
        return "application/pdf"
    if file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if file_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


def _answer_tg_callback(bot_token: str, callback_id: Optional[str], text: str):
    if not bot_token or not callback_id:
        return
    try:
        import urllib.request
        url = f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery"
        data = json.dumps({"callback_query_id": callback_id, "text": text[:190], "show_alert": False}).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception:
        pass


def _notify_admin_telegram_p2p(intent: Dict[str, Any], ocr_result: Optional[Dict[str, Any]] = None, evaluation: Optional[Dict[str, Any]] = None):
    """Send 1-click Approve/Reject card to admin Telegram chat (best-effort)."""
    try:
        from telegram_client import get_default_telegram_config, send_telegram_message
        cfg = get_p2p_config()
        token = get_default_telegram_config()[0]
        admin_chat = cfg["admin_telegram_chat_id"]
        if not token or not admin_chat:
            return
        ext = (ocr_result or {}).get("extracted") or {}
        ocr_line = "⏳ Manual review (OCR unavailable)"
        if ext:
            app_name = str(ext.get("payment_app") or "Unknown app")
            ocr_amt = ext.get("amount_uzs")
            ocr_card = ext.get("recipient_card_last4") or "—"
            conf = float(ext.get("confidence") or 0.0)
            verdict = "✅ OCR OK" if (evaluation or {}).get("passed") else "⚠️ Check"
            amt_txt = f"{int(round(float(ocr_amt))):,} UZS" if ocr_amt else "unreadable"
            ocr_line = f"{verdict} · {app_name} · {amt_txt} · *{ocr_card} ({conf:.0%})"
        msg_html = (
            f"💳 <b>New Humo P2P Payment Check</b>\n"
            f"• Intent: <code>{intent['intent_id']}</code>\n"
            f"• User: <code>{intent['email']}</code>\n"
            f"• Plan: <b>{intent['plan'].upper()}</b> ({intent['billing_cycle']}, {intent['period_months']}m)\n"
            f"• Expected: <b>{int(intent['exact_amount_uzs']):,} UZS</b> (base {int(intent['base_amount_uzs']):,} UZS)\n"
            f"• Status: <code>{intent['status']}</code>\n"
            f"• OCR: {ocr_line}"
        )
        markup = {
            "inline_keyboard": [[
                {"text": "✅ Approve & Activate", "callback_data": f"p2p_approve:{intent['intent_id']}"},
                {"text": "❌ Reject", "callback_data": f"p2p_reject:{intent['intent_id']}"},
            ]]
        }
        send_telegram_message(msg_html, admin_chat, token, reply_markup=markup)
    except Exception:
        pass


def _trigger_p2p_paid_notifications(
    intent: Dict[str, Any],
    payment: Optional[Dict[str, Any]],
    sub: Optional[Dict[str, Any]],
    notify_telegram: bool = True,
):
    """Fire Brevo thank-you receipt email and optional Telegram admin confirmation."""
    if payment:
        try:
            upgraded_from = (
                intent.get("from_plan", "")
                if intent.get("upgrade_action") in ("upgrade_tier", "upgrade_cycle")
                else ""
            )
            send_email_async(
                send_payment_thanks_email,
                intent["email"],
                plan=payment["plan"],
                amount_usd=payment["amount_usd"],
                currency="UZS",
                amount_uzs=payment["amount_uzs"],
                period_end_ts=(sub or {}).get("current_period_end"),
                payment_id=payment["payment_id"],
                full_name=intent.get("full_name", ""),
                lang=intent.get("lang", "en"),
                upgraded_from=upgraded_from,
                credit_uzs=float(intent.get("credit_uzs") or 0.0),
            )
        except Exception:
            pass
    if notify_telegram and payment:
        try:
            from telegram_client import get_default_telegram_config, send_telegram_message
            cfg = get_p2p_config()
            token = get_default_telegram_config()[0]
            if token and cfg["admin_telegram_chat_id"]:
                send_telegram_message(
                    f"🎉 <b>P2P Payment Auto-Activated!</b>\n"
                    f"• User: <code>{intent['email']}</code>\n"
                    f"• Plan: <b>{payment['plan'].upper()}</b> ({payment['period_months']}m)\n"
                    f"• Paid: <b>{int(round(float(payment['amount_uzs']))):,} UZS</b>\n"
                    f"• By: <code>{intent.get('approved_by') or 'auto'}</code>\n"
                    f"• Receipt email sent via Brevo.",
                    cfg["admin_telegram_chat_id"],
                    token,
                )
        except Exception:
            pass


def _public_intent_view(intent: Dict[str, Any]) -> Dict[str, Any]:
    ext = intent.get("ocr_extracted") or {}
    return {
        "intent_id": intent["intent_id"],
        "email": intent["email"],
        "plan": intent["plan"],
        "billing_cycle": intent["billing_cycle"],
        "period_months": intent["period_months"],
        "amount_usd": intent["amount_usd"],
        "usd_uzs_rate": intent["usd_uzs_rate"],
        "base_amount_uzs": intent["base_amount_uzs"],
        "offset_uzs": intent["offset_uzs"],
        "exact_amount_uzs": intent["exact_amount_uzs"],
        "card_last4": intent["card_last4"],
        "status": intent["status"],
        "payment_id": intent["payment_id"],
        "upgrade_action": intent.get("upgrade_action") or "subscribe",
        "from_plan": intent.get("from_plan") or "starter",
        "from_cycle": intent.get("from_cycle") or "monthly",
        "full_amount_usd": float(intent.get("full_amount_usd") or intent["amount_usd"]),
        "credit_usd": float(intent.get("credit_usd") or 0.0),
        "credit_uzs": int(intent.get("credit_uzs") or 0),
        "expires_at": intent["expires_at"],
        "created_at": intent["created_at"],
        "ocr_status": intent.get("ocr_status") or "",
        "ocr_summary": {
            "payment_app": ext.get("payment_app") or "",
            "amount_uzs": ext.get("amount_uzs"),
            "recipient_card_last4": ext.get("recipient_card_last4") or "",
            "status": ext.get("status") or "",
            "confidence": ext.get("confidence"),
            "transaction_id": ext.get("transaction_id") or "",
            "tampering_detected": bool(ext.get("tampering_detected")),
        } if ext else None,
        "last_ocr_rejection": intent.get("last_ocr_rejection") or [],
    }


@app.route("/api/payments/p2p/quote", methods=["GET"])
def p2p_quote():
    """Return live CBU.uz UZS quotes (rounded to nearest 1,000 UZS) for Pro and Business."""
    cfg = get_p2p_config()
    quotes = {
        "pro": {
            "monthly": compute_plan_uzs_quote("pro", "monthly"),
            "annual": compute_plan_uzs_quote("pro", "annual"),
        },
        "business": {
            "monthly": compute_plan_uzs_quote("business", "monthly"),
            "annual": compute_plan_uzs_quote("business", "annual"),
        },
    }
    return jsonify(sanitize_for_json({
        "success": True,
        "quotes": quotes,
        "card_configured": cfg["card_configured"],
        "card_last4": cfg["card_last4"],
        "card_masked": cfg["card_masked"],
        "card_holder": cfg["card_holder"],
        "use_unique_offset": cfg["use_unique_offset"],
        "ocr_configured": cfg["ocr_configured"],
        "ttl_minutes": cfg["intent_ttl_minutes"],
    }))


@app.route("/api/subscription/upgrade-options", methods=["GET"])
def subscription_upgrade_options():
    """Return personalized prorated upgrade, renewal, and billing-cycle options for the current user."""
    cfg = get_p2p_config()
    user = get_current_user()
    cur_sub = growth_store.get_subscription(user) if user else None
    options = {
        "pro": {
            "monthly": compute_upgrade_quote(cur_sub, "pro", "monthly"),
            "annual": compute_upgrade_quote(cur_sub, "pro", "annual"),
        },
        "business": {
            "monthly": compute_upgrade_quote(cur_sub, "business", "monthly"),
            "annual": compute_upgrade_quote(cur_sub, "business", "annual"),
        },
    }
    return jsonify(sanitize_for_json({
        "success": True,
        "authenticated": bool(user),
        "user": user or "",
        "current_subscription": cur_sub,
        "options": options,
        "card_configured": cfg["card_configured"],
        "card_last4": cfg["card_last4"],
        "card_masked": cfg["card_masked"],
        "card_holder": cfg["card_holder"],
        "use_unique_offset": cfg["use_unique_offset"],
        "ocr_configured": cfg["ocr_configured"],
        "ttl_minutes": cfg["intent_ttl_minutes"],
    }))


@app.route("/api/payments/p2p/intent", methods=["POST"])
def p2p_create_intent():
    """Create a pending Humo P2P payment intent (with prorated upgrade credit when applicable)."""
    client_ip = get_client_ip()
    if not _check_rate_limit("p2p_intent_ip", client_ip, max_hits=15, window_sec=900):
        return jsonify({"success": False, "error": "Too many checkout requests. Please wait a few minutes."}), 429
    data = request.get_json(silent=True) or {}
    plan = str(data.get("plan") or "pro").strip().lower()
    billing_cycle = str(data.get("billing_cycle") or "monthly").strip().lower()
    lang = normalize_lang(data.get("lang") or resolve_lang(request)) or "en"
    full_name = (data.get("full_name") or "").strip()

    try:
        compute_plan_uzs_quote(plan, billing_cycle)
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400

    user = get_current_user()
    is_new_user = False
    if not user:
        if not check_login_rate_limit(client_ip):
            return jsonify({"success": False, "error": "Too many failed attempts. Please wait 15 minutes before trying again."}), 429
        email = normalize_email(data.get("email") or "")
        password = (data.get("password") or "").strip()
        if not email or not _EMAIL_RE.match(email):
            return jsonify({"success": False, "error": "Please enter a valid email address."}), 400
        if len(password) < 8:
            return jsonify({"success": False, "error": "Please enter a password (at least 8 characters)."}), 400
        if users_vault.user_exists(email):
            auth_state, profile = users_vault.authenticate_user(email, password)
            if auth_state != "ok":
                record_failed_login(client_ip)
                return jsonify({"success": False, "error": "Invalid email or password."}), 401
            reset_failed_logins(client_ip)
            full_name = full_name or (profile or {}).get("full_name", "")
        else:
            created, _ = users_vault.create_user(email, password, full_name=full_name)
            if not created:
                return jsonify({"success": False, "error": "Could not create account. Please sign in."}), 409
            is_new_user = True
        user = email
    else:
        prof = users_vault.get_user_profile(user) or {}
        full_name = full_name or prof.get("full_name", "")

    if is_new_user:
        send_email_async(send_welcome_email, user, full_name=full_name, lang=lang)

    cur_sub = growth_store.get_subscription(user)
    quote = compute_upgrade_quote(cur_sub, plan, billing_cycle)
    if not quote.get("allowed"):
        return jsonify({
            "success": False,
            "error": quote.get("error") or "Plan change is not available.",
            "action": quote.get("action") or "downgrade_blocked",
        }), 400

    cfg = get_p2p_config()
    intent = growth_store.create_p2p_intent(
        email=user,
        plan=quote["plan"],
        billing_cycle=quote["billing_cycle"],
        period_months=quote["period_months"],
        amount_usd=quote["amount_usd"],
        base_amount_uzs=quote["base_amount_uzs"],
        use_unique_offset=cfg["use_unique_offset"],
        ttl_minutes=cfg["intent_ttl_minutes"],
        card_last4=cfg["card_last4"],
        full_name=full_name,
        lang=lang,
        usd_uzs_rate=quote["usd_uzs_rate"],
        upgrade_action=quote["action"],
        from_plan=quote["from_plan"],
        from_cycle=quote["from_cycle"],
        full_amount_usd=quote["full_amount_usd"],
        credit_usd=quote["credit_usd"],
        credit_uzs=quote["credit_uzs"],
        reset_period=quote["reset_period"],
    )
    ev_name = "p2p_upgrade_started" if quote["action"] in ("upgrade_tier", "upgrade_cycle") else "p2p_checkout_started"
    _track_backend_feature(ev_name, section="pricing", props={"plan": plan, "billing_cycle": billing_cycle, "action": quote["action"], "from_plan": quote["from_plan"]})

    res = jsonify(sanitize_for_json({
        "success": True,
        "user": user,
        "intent": _public_intent_view(intent),
        "card_configured": cfg["card_configured"],
        "card_number": cfg["card_number"] if cfg["card_configured"] else "",
        "card_masked": cfg["card_masked"],
        "card_holder": cfg["card_holder"],
        "card_last4": cfg["card_last4"],
        "ocr_configured": cfg["ocr_configured"],
    }))
    return _attach_auth_cookie(res, user)


@app.route("/api/payments/p2p/intent/<intent_id>", methods=["GET"])
def p2p_get_intent(intent_id: str):
    """Owner- or admin-checked status polling endpoint for active P2P checkout."""
    user = get_current_user()
    if not user:
        return jsonify({"success": False, "error": "Authentication required."}), 401
    intent = growth_store.get_p2p_intent(intent_id)
    if not intent:
        return jsonify({"success": False, "error": "Payment intent not found."}), 404
    if normalize_email(intent["email"]) != normalize_email(user) and not is_admin_user(user):
        return jsonify({"success": False, "error": "Forbidden."}), 403
    sub = growth_store.get_subscription(intent["email"]) if intent["status"] == "paid" else None
    return jsonify(sanitize_for_json({
        "success": True,
        "intent": _public_intent_view(intent),
        "subscription": sub,
    }))


@app.route("/api/payments/p2p/intent/<intent_id>/receipt", methods=["POST"])
def p2p_upload_receipt(intent_id: str):
    """Upload payment check image/PDF, verify with Gemini OCR, anti-replay, and auto-reconcile."""
    user = get_current_user()
    if not user:
        return jsonify({"success": False, "error": "Authentication required."}), 401
    intent = growth_store.get_p2p_intent(intent_id)
    if not intent:
        return jsonify({"success": False, "error": "Payment intent not found."}), 404
    if normalize_email(intent["email"]) != normalize_email(user) and not is_admin_user(user):
        return jsonify({"success": False, "error": "Forbidden."}), 403
    if intent["status"] == "paid":
        return jsonify({"success": True, "status": "paid", "auto_activated": False, "intent": _public_intent_view(intent)})
    if intent["status"] == "expired":
        return jsonify({"success": False, "error": "This payment intent has expired. Please start a new checkout."}), 409

    client_ip = get_client_ip()
    if not _check_rate_limit("p2p_receipt_intent", intent_id, max_hits=5, window_sec=3600):
        return jsonify({"success": False, "error": "Maximum receipt upload attempts reached for this payment intent. Please contact support@autobi.uz."}), 429
    if not _check_rate_limit("p2p_receipt_ip", client_ip, max_hits=15, window_sec=900):
        return jsonify({"success": False, "error": "Too many receipt uploads. Please wait a few minutes."}), 429

    if "file" not in request.files:
        return jsonify({"success": False, "error": "Please attach your payment receipt image or PDF."}), 400
    f = request.files["file"]
    raw_bytes = f.read(_RECEIPT_MAX_BYTES + 1)
    if len(raw_bytes) > _RECEIPT_MAX_BYTES:
        return jsonify({"success": False, "error": "Receipt file must be 10 MB or smaller."}), 413
    mime_type = _detect_receipt_mime(raw_bytes, f.mimetype or "", f.filename or "")
    if not mime_type or mime_type not in _RECEIPT_ALLOWED_MIMES:
        return jsonify({"success": False, "error": "Unsupported receipt format. Upload PNG, JPG, WEBP, or PDF."}), 400

    receipt_sha = hashlib.sha256(raw_bytes).hexdigest()
    dup_id = growth_store.is_duplicate_receipt(receipt_sha, exclude_intent_id=intent_id)
    if dup_id:
        return jsonify({"success": False, "error": "This receipt has already been submitted for another payment."}), 409

    cfg = get_p2p_config()
    ocr_result = verify_receipt_with_gemini(
        raw_bytes,
        mime_type=mime_type,
        expected_exact_uzs=intent["exact_amount_uzs"],
        expected_base_uzs=intent["base_amount_uzs"],
        expected_card_last4=cfg["card_last4"],
    )
    evaluation = evaluate_receipt_against_intent(ocr_result, intent, expected_card_last4=cfg["card_last4"])

    ext_tx_id = str(((ocr_result.get("extracted") or {}).get("transaction_id")) or "").strip()
    if ext_tx_id:
        dup_tx = growth_store.is_duplicate_receipt("", receipt_tx_id=ext_tx_id, exclude_intent_id=intent_id)
        if dup_tx:
            return jsonify({"success": False, "error": "A receipt with this transaction ID was already used."}), 409

    outcome = growth_store.attach_receipt_ocr_to_intent(
        intent_id=intent_id,
        receipt_sha256=receipt_sha,
        ocr_result=ocr_result,
        evaluation=evaluation,
        card_last4=cfg["card_last4"],
    )
    upd_intent = outcome.get("intent") or intent
    _track_backend_feature("p2p_receipt_uploaded", section="pricing", props={"outcome": outcome.get("status")})

    if outcome.get("auto_activated") and outcome.get("payment"):
        _trigger_p2p_paid_notifications(upd_intent, outcome["payment"], outcome.get("subscription"))
    elif outcome.get("status") in ("receipt_verified_awaiting_bank", "manual_review"):
        _notify_admin_telegram_p2p(upd_intent, ocr_result=ocr_result, evaluation=evaluation)

    http_code = 200 if outcome.get("status") != "rejected_receipt" else 422
    return jsonify(sanitize_for_json({
        "success": outcome.get("status") != "rejected_receipt",
        "status": outcome.get("status"),
        "auto_activated": bool(outcome.get("auto_activated")),
        "reasons": outcome.get("reasons") or [],
        "intent": _public_intent_view(upd_intent),
    })), http_code


@app.route("/api/payments/p2p/humo-webhook", methods=["POST"])
def p2p_humo_webhook():
    """HMAC-authenticated webhook receiving incoming credits from humo_userbot.py."""
    cfg = get_p2p_config()
    raw_body = request.get_data(cache=True) or b""
    sig = request.headers.get("X-P2P-Signature", "").strip()
    ts_hdr = request.headers.get("X-P2P-Timestamp", "").strip()

    sig_ok = verify_p2p_webhook_signature(raw_body, sig, cfg["webhook_secret"], timestamp_hdr=ts_hdr) if sig else False
    if not sig_ok:
        return jsonify({"success": False, "error": "Invalid webhook signature."}), 401

    data = request.get_json(silent=True) or {}
    raw_text = str(data.get("text") or "").strip()
    if not raw_text:
        return jsonify({"success": False, "error": "Missing message text."}), 400

    parsed = parse_humobot_message(raw_text)
    if not parsed:
        return jsonify({"success": True, "ignored": True, "reason": "Not an incoming credit message."})

    if parsed.get("card_last4") and cfg["card_last4"] and parsed["card_last4"] != cfg["card_last4"]:
        return jsonify({
            "success": True,
            "ignored": True,
            "reason": f"Card *{parsed['card_last4']} does not match configured *{cfg['card_last4']}.",
        })

    res = growth_store.ingest_humo_credit(parsed, source=str(data.get("source") or "userbot")[:32])
    if res.get("matched") and res.get("intent") and res.get("payment"):
        _trigger_p2p_paid_notifications(res["intent"], res["payment"], res.get("subscription"))
    return jsonify(sanitize_for_json({
        "success": True,
        "duplicate": bool(res.get("duplicate")),
        "matched": bool(res.get("matched")),
        "tx_id": (res.get("tx") or {}).get("tx_id"),
        "matched_intent_id": (res.get("intent") or {}).get("intent_id") if res.get("matched") else "",
    }))


@app.route("/api/admin/p2p", methods=["GET"])
@require_admin
def admin_p2p_list():
    cfg = get_p2p_config()
    status_flt = request.args.get("status") or "all"
    return jsonify(sanitize_for_json({
        "success": True,
        "intents": growth_store.list_p2p_intents(status=status_flt, limit=100),
        "humo_txs": growth_store.list_humo_incoming_txs(limit=100),
        "config": {
            "card_configured": cfg["card_configured"],
            "card_masked": cfg["card_masked"],
            "card_last4": cfg["card_last4"],
            "card_holder": cfg["card_holder"],
            "ocr_configured": cfg["ocr_configured"],
            "gemini_ocr_model": cfg["gemini_ocr_model"],
            "use_unique_offset": cfg["use_unique_offset"],
            "admin_telegram_configured": bool(cfg["admin_telegram_chat_id"]),
            "webhook_secret_explicit": cfg["webhook_secret_explicit"],
        },
    }))


@app.route("/api/admin/p2p/<intent_id>/approve", methods=["POST"])
@require_admin
def admin_p2p_approve(intent_id: str):
    data = request.get_json(silent=True) or {}
    note = str(data.get("note") or "Approved in Admin Dashboard").strip()
    upd, payment, sub = growth_store.finalize_p2p_intent_paid(
        intent_id,
        approved_by=get_current_user() or "admin",
        note=note,
    )
    if not upd:
        return jsonify({"success": False, "error": "Payment intent not found."}), 404
    if payment:
        _trigger_p2p_paid_notifications(upd, payment, sub)
    return jsonify(sanitize_for_json({
        "success": True,
        "intent": upd,
        "payment": payment,
        "subscription": sub,
    }))


@app.route("/api/admin/p2p/<intent_id>/reject", methods=["POST"])
@require_admin
def admin_p2p_reject(intent_id: str):
    data = request.get_json(silent=True) or {}
    reason = str(data.get("reason") or "Rejected by admin").strip()
    upd = growth_store.reject_p2p_intent(intent_id, reason=reason, rejected_by=get_current_user() or "admin")
    if not upd:
        return jsonify({"success": False, "error": "Payment intent not found."}), 404
    return jsonify(sanitize_for_json({"success": True, "intent": upd}))


@app.route("/api/admin/p2p/humo-ingest", methods=["POST"])
@require_admin
def admin_p2p_humo_ingest():
    data = request.get_json(silent=True) or {}
    raw_text = str(data.get("text") or "").strip()
    parsed = parse_humobot_message(raw_text)
    if not parsed:
        return jsonify({"success": False, "error": "Could not parse an incoming @HUMOcardbot credit notification."}), 400
    res = growth_store.ingest_humo_credit(parsed, source="admin_paste")
    if res.get("matched") and res.get("intent") and res.get("payment"):
        _trigger_p2p_paid_notifications(res["intent"], res["payment"], res.get("subscription"))
    return jsonify(sanitize_for_json({
        "success": True,
        "parsed": parsed,
        **res,
    }))


def _wants_json_error() -> bool:
    """Return True for API endpoints or clients that explicitly prefer JSON over HTML."""
    if request.path.startswith("/api/"):
        return True
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return (
        best == "application/json"
        and request.accept_mimetypes[best] > request.accept_mimetypes["text/html"]
    )


def _render_error_response(status_code: int, error_message: Optional[str] = None):
    """Render a branded trilingual HTML error page for browsers or JSON for API clients."""
    spec = ERROR_PAGES.get(status_code) or ERROR_PAGES[500]
    try:
        lang = resolve_lang(request)
    except Exception:
        lang = "en"
    try:
        theme = resolve_theme(request)
    except Exception:
        theme = "dark"

    err_copy = spec.get(lang) or spec["en"]
    if _wants_json_error():
        return jsonify({
            "success": False,
            "error": error_message or err_copy["title"],
            "status_code": status_code,
        }), status_code

    raw_path = (request.path or "/")[:96]
    safe_path = "/" + raw_path.lstrip("/") if raw_path.startswith("//") else (raw_path if raw_path.startswith("/") else f"/{raw_path}")
    html = render_template(
        "error.html",
        status_code=status_code,
        err_copy=err_copy,
        err_tone=spec["tone"],
        err_icon=spec["icon"],
        error_ui=ERROR_UI.get(lang, ERROR_UI["en"]),
        legal_ui=LEGAL_UI.get(lang, LEGAL_UI["en"]),
        lang=lang,
        theme=theme,
        supported_langs=SUPPORTED_LANGS,
        safe_path=safe_path,
    )
    res = make_response(html, status_code)
    try:
        return _apply_ui_pref_cookies(res)
    except Exception:
        return res


@app.errorhandler(400)
def handle_bad_request(err):
    desc = err.description if isinstance(err, HTTPException) else None
    return _render_error_response(400, error_message=desc)


@app.errorhandler(403)
def handle_forbidden(err):
    desc = err.description if isinstance(err, HTTPException) else None
    return _render_error_response(403, error_message=desc)


@app.errorhandler(404)
def handle_not_found(err):
    desc = err.description if isinstance(err, HTTPException) else None
    return _render_error_response(404, error_message=desc)


@app.errorhandler(413)
def handle_payload_too_large(err):
    return _render_error_response(413, error_message="File exceeds the 32 MB upload limit.")


@app.errorhandler(429)
def handle_too_many_requests(err):
    desc = err.description if isinstance(err, HTTPException) else None
    return _render_error_response(429, error_message=desc)


@app.errorhandler(500)
def handle_internal_server_error(err):
    app.logger.exception("Unhandled server error on %s", request.path)
    return _render_error_response(500, error_message=None)


@app.errorhandler(503)
def handle_service_unavailable(err):
    desc = err.description if isinstance(err, HTTPException) else None
    return _render_error_response(503, error_message=desc)


@app.after_request
def add_security_headers(response):
    """Add defensive security headers to all HTTP responses."""
    response.headers["X-Content-Type-Options"] = "nosniff"
    is_tg_frame = request.path.startswith("/tg-app")
    if not is_tg_frame:
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    if _is_https_request():
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    frame_rule = "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org; " if is_tg_frame else ""
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"{frame_rule}"
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://telegram.org; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
        "font-src 'self' https://fonts.gstatic.com https://cdnjs.cloudflare.com; "
        "img-src 'self' data: https:; "
        "connect-src 'self';"
    )
    return response


if os.environ.get("SERVER_SOFTWARE", "").startswith("gunicorn"):
    start_background_scheduler(
        _execute_scheduled_refresh_job,
        _dispatch_telegram_job,
        interval_seconds=60,
        extra_tick_fn=process_renewal_reminders,
    )

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="AutoBI Multi-Domain Web Portal")
    parser.add_argument("--port", type=int, default=5000, help="Port to listen on")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host binding")
    parser.add_argument("--debug", action="store_true", help="Enable debug mode")
    args = parser.parse_args()

    start_background_scheduler(
        _execute_scheduled_refresh_job,
        _dispatch_telegram_job,
        interval_seconds=60,
        extra_tick_fn=process_renewal_reminders,
    )
    print("=" * 80)
    print(f"[*] STARTING AUTOBI MULTI-DOMAIN WEB PORTAL AT http://{args.host}:{args.port}")
    print("=" * 80)
    app.run(host=args.host, port=args.port, debug=args.debug)
