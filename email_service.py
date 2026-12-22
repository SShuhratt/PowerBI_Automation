"""
email_service.py - Transactional Email Engine for AutoBI Studio
Sends branded EN / RU / UZ notifications with zero external Python dependencies:
- Welcome email on new user registration
- Thank-you receipt email on paid subscription / payment
- 1-month no-card free trial activation email (zero auto-withdraw)
- Automated subscription ending / renewal reminders (7d, 3d, 1d, expired)

Supports either Resend HTTPS API (RESEND_API_KEY) or standard SMTP
(SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_USE_TLS/SSL).
If neither provider is configured, safely logs emails as 'queued_no_smtp'
so user actions never break.
"""

import os
import json
import html
import smtplib
import threading
import urllib.request
import urllib.error
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Callable, Dict, Optional

from growth_store import growth_store


def get_email_config() -> Dict[str, Any]:
    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "587") or 587)
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip()
    smtp_ssl = os.environ.get("SMTP_USE_SSL", "false").lower() in ("1", "true", "yes")
    smtp_tls = os.environ.get("SMTP_USE_TLS", "true").lower() in ("1", "true", "yes")
    email_from = os.environ.get("EMAIL_FROM", "no-reply@autobi.uz").strip() or "no-reply@autobi.uz"
    email_from_name = os.environ.get("EMAIL_FROM_NAME", "AutoBI Studio").strip() or "AutoBI Studio"
    base_url = os.environ.get("PUBLIC_BASE_URL", "https://autobi.uz").rstrip("/")

    if resend_key:
        provider = "resend"
        configured = True
    elif smtp_host:
        provider = "smtp"
        configured = True
    else:
        provider = "none"
        configured = False

    return {
        "configured": configured,
        "provider": provider,
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_user": smtp_user,
        "smtp_has_password": bool(smtp_pass),
        "smtp_ssl": smtp_ssl,
        "smtp_tls": smtp_tls,
        "email_from": email_from,
        "email_from_name": email_from_name,
        "public_base_url": base_url,
        "has_resend_key": bool(resend_key),
    }


def _norm_lang(lang: str) -> str:
    low = str(lang or "en").strip().lower()
    if low.startswith("ru"):
        return "ru"
    if low.startswith("uz"):
        return "uz"
    return "en"


def _fmt_date(ts: Optional[float]) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d")


def _wrap_html(title: str, body_html: str, cta_label: str, cta_url: str, footer_note: str) -> str:
    safe_title = html.escape(title)
    safe_cta = html.escape(cta_label)
    safe_url = html.escape(cta_url, quote=True)
    safe_footer = html.escape(footer_note)
    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#0b1020;font-family:Inter,Arial,sans-serif;color:#e2e8f0;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#0b1020;padding:32px 12px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:560px;background:#131c31;border:1px solid rgba(148,163,184,0.22);border-radius:16px;overflow:hidden;">
        <tr><td style="padding:22px 28px;background:linear-gradient(135deg,#4f46e5,#06b6d4);color:#ffffff;">
          <div style="font-size:13px;font-weight:700;letter-spacing:0.06em;opacity:0.9;">AUTOBI STUDIO</div>
          <h1 style="margin:8px 0 0;font-size:22px;line-height:1.25;font-weight:800;">{safe_title}</h1>
        </td></tr>
        <tr><td style="padding:26px 28px;font-size:14.5px;line-height:1.6;color:#cbd5e1;">
          {body_html}
          <div style="margin:26px 0 8px;">
            <a href="{safe_url}" style="display:inline-block;padding:12px 22px;background:#6366f1;color:#ffffff;text-decoration:none;border-radius:10px;font-weight:700;font-size:14px;">{safe_cta}</a>
          </div>
        </td></tr>
        <tr><td style="padding:16px 28px;background:#0f172a;border-top:1px solid rgba(148,163,184,0.16);font-size:12px;color:#94a3b8;">
          {safe_footer}<br>
          AutoBI Studio &middot; <a href="mailto:support@autobi.uz" style="color:#38bdf8;text-decoration:none;">support@autobi.uz</a>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""


def send_email(
    to_email: str,
    subject: str,
    html_body: str,
    text_body: str,
    email_type: str = "general",
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Deliver email via Resend or SMTP, always logging cleanly into growth_store.email_logs."""
    clean_to = (to_email or "").strip().lower()
    if not clean_to or "@" not in clean_to:
        return growth_store.log_email(clean_to, email_type, subject, "skipped_invalid", "none", "Invalid recipient email", meta)

    cfg = get_email_config()
    provider = cfg["provider"]

    # Skip live network delivery for synthetic Telegram/local addresses
    if clean_to.endswith("@telegram.autobi.uz") or clean_to.endswith(".local"):
        return growth_store.log_email(clean_to, email_type, subject, "skipped_synthetic", provider, "", meta)

    if not cfg["configured"]:
        return growth_store.log_email(clean_to, email_type, subject, "queued_no_smtp", "none", "SMTP/Resend credentials not configured yet.", meta)

    try:
        if provider == "resend":
            api_key = os.environ.get("RESEND_API_KEY", "").strip()
            payload = {
                "from": f"{cfg['email_from_name']} <{cfg['email_from']}>",
                "to": [clean_to],
                "subject": subject,
                "html": html_body,
                "text": text_body,
            }
            req = urllib.request.Request(
                "https://api.resend.com/emails",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "AutoBI-Studio-Mailer/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                resp.read()
            return growth_store.log_email(clean_to, email_type, subject, "sent", "resend", "", meta)

        # Standard SMTP delivery
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"{cfg['email_from_name']} <{cfg['email_from']}>"
        msg["To"] = clean_to
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")

        smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip()
        if cfg["smtp_ssl"]:
            with smtplib.SMTP_SSL(cfg["smtp_host"], cfg["smtp_port"], timeout=12) as server:
                if cfg["smtp_user"] and smtp_pass:
                    server.login(cfg["smtp_user"], smtp_pass)
                server.send_message(msg)
        else:
            with smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"], timeout=12) as server:
                server.ehlo()
                if cfg["smtp_tls"]:
                    server.starttls()
                    server.ehlo()
                if cfg["smtp_user"] and smtp_pass:
                    server.login(cfg["smtp_user"], smtp_pass)
                server.send_message(msg)
        return growth_store.log_email(clean_to, email_type, subject, "sent", "smtp", "", meta)
    except Exception as exc:
        return growth_store.log_email(clean_to, email_type, subject, "failed", provider, str(exc)[:280], meta)


def send_email_async(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Send email in background thread in production; run synchronously when testing/configured."""
    sync_flag = os.environ.get("AUTOBI_SYNC_EMAILS", "").lower() in ("1", "true", "yes")
    if sync_flag:
        return fn(*args, **kwargs)
    t = threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True, name="autobi-mailer")
    t.start()
    return None


def send_welcome_email(to_email: str, full_name: str = "", lang: str = "en") -> Dict[str, Any]:
    lg = _norm_lang(lang)
    base_url = get_email_config()["public_base_url"]
    name_disp = (full_name or "").strip() or to_email.split("@")[0]
    safe_name = html.escape(name_disp)

    copy = {
        "en": (
            "Welcome to AutoBI Studio!",
            f"<p>Hi <strong>{safe_name}</strong>,</p><p>Thanks for joining AutoBI Studio. You can now clean messy Excel/CSV files, normalize data for Power BI, generate DAX &amp; .pbip star schemas, and explore interactive Geo Maps in seconds.</p><p>Your uploads stay encrypted in a 2-hour zero-persistence session vault.</p>",
            f"Hi {name_disp}, welcome to AutoBI Studio! Open {base_url}/studio to analyze your first spreadsheet.",
            "Open AutoBI Studio →",
            "You received this email because an AutoBI Studio account was created with this address.",
        ),
        "ru": (
            "Добро пожаловать в AutoBI Studio!",
            f"<p>Здравствуйте, <strong>{safe_name}</strong>!</p><p>Спасибо за регистрацию в AutoBI Studio. Вы можете очищать таблицы Excel/CSV, нормализовать данные, строить гео-карты и экспортировать готовые проекты Power BI (.pbip) и меры DAX за секунды.</p><p>Ваши файлы защищены шифрованием AES-256-GCM и временной сессией 2 часа.</p>",
            f"Здравствуйте, {name_disp}! Добро пожаловать в AutoBI Studio: {base_url}/studio",
            "Открыть студию →",
            "Вы получили это письмо, так как с этим адресом был создан аккаунт AutoBI Studio.",
        ),
        "uz": (
            "AutoBI Studio’ga xush kelibsiz!",
            f"<p>Assalomu alaykum, <strong>{safe_name}</strong>!</p><p>AutoBI Studio’da ro‘yxatdan o‘tganingiz uchun rahmat. Endi Excel/CSV jadvallarini tozalash, Power BI uchun normallashtirish, xarita grafiklari qurish va tayyor .pbip loyihalarini soniyalarda yuklab olishingiz mumkin.</p><p>Ma’lumotlaringiz AES-256-GCM shifrlashi va 2 soatlik vaqtinchalik xotira bilan himoyalanadi.</p>",
            f"Assalomu alaykum, {name_disp}! AutoBI Studio’ga xush kelibsiz: {base_url}/studio",
            "Studiyani ochish →",
            "Ushbu xat AutoBI Studio’da ushbu manzil bilan hisob yaratilgani uchun yuborildi.",
        ),
    }[lg]
    subject, body_html, text_body, cta, footer = copy
    html_doc = _wrap_html(subject, body_html, cta, f"{base_url}/studio", footer)
    return send_email(to_email, subject, html_doc, text_body, email_type="welcome", meta={"lang": lg, "full_name": name_disp})


def send_trial_started_email(
    to_email: str,
    plan: str = "pro",
    period_end_ts: Optional[float] = None,
    full_name: str = "",
    lang: str = "en",
) -> Dict[str, Any]:
    lg = _norm_lang(lang)
    base_url = get_email_config()["public_base_url"]
    name_disp = (full_name or "").strip() or to_email.split("@")[0]
    safe_name = html.escape(name_disp)
    end_str = _fmt_date(period_end_ts)
    plan_lbl = plan.capitalize()

    copy = {
        "en": (
            f"Your 1-month free {plan_lbl} trial is active!",
            f"<p>Hi <strong>{safe_name}</strong>,</p><p>Your free 30-day <strong>AutoBI {plan_lbl}</strong> trial is now live through <strong>{end_str}</strong>.</p><p><strong>Zero risk:</strong> No credit card is required and there is <strong>no automatic withdrawal</strong> when the trial ends. We will simply remind you before it expires.</p>",
            f"Hi {name_disp}, your 30-day free AutoBI {plan_lbl} trial is active until {end_str}. No card required and zero auto-withdraw.",
            "Start Using Pro Features →",
            "No card on file · Zero auto-withdraw guarantee.",
        ),
        "ru": (
            f"Ваш бесплатный месяц {plan_lbl} активирован!",
            f"<p>Здравствуйте, <strong>{safe_name}</strong>!</p><p>Ваш 30-дневный бесплатный доступ к <strong>AutoBI {plan_lbl}</strong> активен до <strong>{end_str}</strong>.</p><p><strong>Без риска:</strong> карта не требуется, а <strong>автоматическое списание отключено</strong>. Мы просто напомним вам до окончания периода.</p>",
            f"Здравствуйте, {name_disp}! Бесплатный доступ AutoBI {plan_lbl} активен до {end_str}. Без карты и без автосписания.",
            "Открыть Pro-инструменты →",
            "Без привязки карты · Без автоматического списания.",
        ),
        "uz": (
            f"Bepul 1 oylik {plan_lbl} sinov muddati faollashtirildi!",
            f"<p>Assalomu alaykum, <strong>{safe_name}</strong>!</p><p><strong>AutoBI {plan_lbl}</strong> uchun 30 kunlik bepul sinov muddati <strong>{end_str}</strong> sanasigacha faol.</p><p><strong>Xavfsiz shartlar:</strong> bank kartasi talab qilinmaydi va muddat tugagach <strong>pul avtomatik yechilmaydi</strong>. Tugashidan oldin sizga eslatma yuboramiz.</p>",
            f"Assalomu alaykum, {name_disp}! AutoBI {plan_lbl} bepul sinov muddati {end_str} gacha faol. Kartasiz va avto-yechishsiz.",
            "Pro imkoniyatlarni ochish →",
            "Karta talab qilinmaydi · Avtomatik pul yechilmaydi.",
        ),
    }[lg]
    subject, body_html, text_body, cta, footer = copy
    html_doc = _wrap_html(subject, body_html, cta, f"{base_url}/studio", footer)
    return send_email(to_email, subject, html_doc, text_body, email_type="trial_started", meta={"plan": plan, "period_end": end_str, "lang": lg})


def send_payment_thanks_email(
    to_email: str,
    plan: str = "pro",
    amount_usd: float = 19.0,
    currency: str = "USD",
    amount_uzs: float = 0.0,
    period_end_ts: Optional[float] = None,
    payment_id: str = "",
    full_name: str = "",
    lang: str = "en",
    upgraded_from: str = "",
    credit_uzs: float = 0.0,
) -> Dict[str, Any]:
    lg = _norm_lang(lang)
    base_url = get_email_config()["public_base_url"]
    name_disp = (full_name or "").strip() or to_email.split("@")[0]
    safe_name = html.escape(name_disp)
    end_str = _fmt_date(period_end_ts)
    plan_lbl = plan.capitalize()
    amt_str = f"{int(amount_uzs):,} so'm".replace(",", " ") if str(currency).upper() == "UZS" else f"${amount_usd:,.2f}"
    safe_amt = html.escape(amt_str)
    safe_pid = html.escape(payment_id or "—")

    from_clean = str(upgraded_from or "").strip().lower()
    is_paid_upgrade = from_clean in ("pro", "business")
    from_lbl = from_clean.capitalize()
    credit_str = f"{int(round(credit_uzs)):,} so'm".replace(",", " ") if credit_uzs > 0 else ""

    upg_en = (
        f"<p><strong>Plan upgraded:</strong> {from_lbl} → {plan_lbl}"
        + (f" (prorated credit applied: <strong>{html.escape(credit_str)}</strong>).</p>" if credit_str else ".</p>")
        if is_paid_upgrade else ""
    )
    upg_ru = (
        f"<p><strong>Тариф повышен:</strong> {from_lbl} → {plan_lbl}"
        + (f" (учтен остаток периода: <strong>{html.escape(credit_str)}</strong>).</p>" if credit_str else ".</p>")
        if is_paid_upgrade else ""
    )
    upg_uz = (
        f"<p><strong>Tarif yangilandi:</strong> {from_lbl} → {plan_lbl}"
        + (f" (foydalanilmagan kunlar chegirmasi: <strong>{html.escape(credit_str)}</strong>).</p>" if credit_str else ".</p>")
        if is_paid_upgrade else ""
    )

    copy = {
        "en": (
            f"Thank you for upgrading to AutoBI {plan_lbl}!",
            f"<p>Hi <strong>{safe_name}</strong>,</p>{upg_en}<p>Thank you for your payment of <strong>{safe_amt}</strong> (Receipt: <code>{safe_pid}</code>). Your <strong>AutoBI {plan_lbl}</strong> subscription is active through <strong>{end_str}</strong>.</p><p>We’ll send you a friendly reminder before your next renewal date.</p>",
            f"Thank you {name_disp}! Payment {safe_amt} received ({safe_pid}). AutoBI {plan_lbl} active until {end_str}.",
            "Go to My Workspace →",
            "Thank you for supporting AutoBI Studio.",
        ),
        "ru": (
            f"Спасибо за оплату подписки AutoBI {plan_lbl}!",
            f"<p>Здравствуйте, <strong>{safe_name}</strong>!</p>{upg_ru}<p>Благодарим за оплату <strong>{safe_amt}</strong> (квитанция: <code>{safe_pid}</code>). Подписка <strong>AutoBI {plan_lbl}</strong> активна до <strong>{end_str}</strong>.</p><p>Мы заранее напомним вам о следующем продлении.</p>",
            f"Спасибо, {name_disp}! Оплата {safe_amt} ({safe_pid}) получена. Подписка {plan_lbl} активна до {end_str}.",
            "Перейти в студию →",
            "Спасибо, что выбрали AutoBI Studio.",
        ),
        "uz": (
            f"AutoBI {plan_lbl} obunangiz uchun rahmat!",
            f"<p>Assalomu alaykum, <strong>{safe_name}</strong>!</p>{upg_uz}<p><strong>{safe_amt}</strong> miqdoridagi to‘lovingiz uchun rahmat (kvitansiya: <code>{safe_pid}</code>). <strong>AutoBI {plan_lbl}</strong> obunangiz <strong>{end_str}</strong> sanasigacha faol.</p><p>Muddat tugashidan oldin sizga eslatma xabarini yuboramiz.</p>",
            f"Rahmat, {name_disp}! To'lov {safe_amt} ({safe_pid}) qabul qilindi. AutoBI {plan_lbl} {end_str} gacha faol.",
            "Ish maydoniga o‘tish →",
            "AutoBI Studio’ni tanlaganingiz uchun tashakkur.",
        ),
    }[lg]
    subject, body_html, text_body, cta, footer = copy
    html_doc = _wrap_html(subject, body_html, cta, f"{base_url}/studio", footer)
    return send_email(
        to_email,
        subject,
        html_doc,
        text_body,
        email_type="payment_thanks",
        meta={"plan": plan, "amount_usd": amount_usd, "currency": currency, "payment_id": payment_id, "lang": lg, "upgraded_from": from_clean if is_paid_upgrade else ""},
    )


def send_renewal_reminder_email(
    to_email: str,
    plan: str = "pro",
    status: str = "active",
    days_left: float = 3.0,
    period_end_ts: Optional[float] = None,
    stage: str = "3d",
    full_name: str = "",
    lang: str = "en",
) -> Dict[str, Any]:
    lg = _norm_lang(lang)
    base_url = get_email_config()["public_base_url"]
    name_disp = (full_name or "").strip() or to_email.split("@")[0]
    safe_name = html.escape(name_disp)
    end_str = _fmt_date(period_end_ts)
    plan_lbl = plan.capitalize()
    is_trial = status == "trialing"
    days_int = max(0, int(round(days_left)))
    is_expired = stage == "expired"

    if is_expired:
        subj_map = {
            "en": f"Your AutoBI {plan_lbl} {'trial' if is_trial else 'subscription'} has ended",
            "ru": f"Срок вашей {'пробной версии' if is_trial else 'подписки'} AutoBI {plan_lbl} завершился",
            "uz": f"AutoBI {plan_lbl} {'sinov muddatingiz' if is_trial else 'obunangiz'} tugadi",
        }
        body_map = {
            "en": f"<p>Hi <strong>{safe_name}</strong>,</p><p>Your AutoBI {plan_lbl} access ended on <strong>{end_str}</strong>. Your account is safely back on Starter — <strong>no money was charged automatically</strong>.</p><p>Renew anytime to keep your dashboards, slicers, and scheduled Telegram digests.</p>",
            "ru": f"<p>Здравствуйте, <strong>{safe_name}</strong>!</p><p>Срок AutoBI {plan_lbl} истек <strong>{end_str}</strong>. Аккаунт переведен на бесплатный Starter — <strong>автоматического списания не было</strong>.</p><p>Вы можете продлить доступ в любое время.</p>",
            "uz": f"<p>Assalomu alaykum, <strong>{safe_name}</strong>!</p><p>AutoBI {plan_lbl} muddati <strong>{end_str}</strong> sanasida yakunlandi. Hisobingiz bepul Starter tarifiga o‘tdi — <strong>pul avtomatik yechilmadi</strong>.</p><p>Istalgan vaqtda obunani yangilashingiz mumkin.</p>",
        }
    else:
        subj_map = {
            "en": f"Reminder: Your AutoBI {plan_lbl} {'trial' if is_trial else 'plan'} ends in {days_int} day(s)",
            "ru": f"Напоминание: AutoBI {plan_lbl} истекает через {days_int} дн.",
            "uz": f"Eslatma: AutoBI {plan_lbl} muddati {days_int} kunda tugaydi",
        }
        body_map = {
            "en": f"<p>Hi <strong>{safe_name}</strong>,</p><p>Your AutoBI {plan_lbl} {'free trial' if is_trial else 'subscription'} ends on <strong>{end_str}</strong> ({days_int} day(s) left).</p><p>{'No card is on file and there is zero auto-withdraw. ' if is_trial else ''}Renew now to keep uninterrupted access to interactive BI tools and reports.</p>",
            "ru": f"<p>Здравствуйте, <strong>{safe_name}</strong>!</p><p>Ваша {'бесплатная пробная версия' if is_trial else 'подписка'} AutoBI {plan_lbl} заканчивается <strong>{end_str}</strong> (осталось {days_int} дн.).</p><p>{'Карта не привязана, автосписания не будет. ' if is_trial else ''}Продлите доступ, чтобы сохранить все инструменты.</p>",
            "uz": f"<p>Assalomu alaykum, <strong>{safe_name}</strong>!</p><p>AutoBI {plan_lbl} {'bepul sinov muddatingiz' if is_trial else 'obunangiz'} <strong>{end_str}</strong> sanasida tugaydi ({days_int} kun qoldi).</p><p>{'Karta biriktirilmagan, pul avtomatik yechilmaydi. ' if is_trial else ''}Uzluksiz foydalanish uchun obunani yangilang.</p>",
        }

    cta_map = {
        "en": "View Plans & Renew →",
        "ru": "Выбрать тариф и продлить →",
        "uz": "Tarifni ko‘rish va yangilash →",
    }
    footer_map = {
        "en": "AutoBI Studio subscription notification.",
        "ru": "Уведомление о подписке AutoBI Studio.",
        "uz": "AutoBI Studio obuna eslatmasi.",
    }
    subject = subj_map[lg]
    html_doc = _wrap_html(subject, body_map[lg], cta_map[lg], f"{base_url}/#pricing", footer_map[lg])
    text_body = f"{subject} — Renew at {base_url}/#pricing"
    return send_email(
        to_email,
        subject,
        html_doc,
        text_body,
        email_type=f"renewal_{stage}",
        meta={"plan": plan, "stage": stage, "status": status, "days_left": days_left, "lang": lg},
    )


def process_renewal_reminders(now: Optional[float] = None) -> Dict[str, Any]:
    """Scan due subscriptions and dispatch 7d / 3d / 1d / expired reminders idempotently."""
    due = growth_store.list_due_reminders(now=now)
    sent = 0
    stages: Dict[str, int] = {}
    for item in due:
        send_renewal_reminder_email(
            to_email=item["email"],
            plan=item["plan"],
            status=item["status"],
            days_left=item["days_left"],
            period_end_ts=item["current_period_end"],
            stage=item["stage"],
            full_name=item.get("full_name", ""),
            lang=item.get("lang", "en"),
        )
        growth_store.mark_reminder_sent(item["email_hash"], item["stage"], sent_at=now)
        sent += 1
        stages[item["stage"]] = stages.get(item["stage"], 0) + 1
    return {"checked": len(due), "sent": sent, "stages": stages}
