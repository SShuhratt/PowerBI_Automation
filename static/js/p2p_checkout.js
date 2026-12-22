/**
 * p2p_checkout.js - Humo Card P2P Checkout, Plan Upgrade & Proration + Gemini Receipt OCR
 * Fetches personalized upgrade/renewal options from /api/subscription/upgrade-options,
 * credits unused days on lower-tier paid plans (e.g. Pro -> Business or Monthly -> Annual),
 * supports 1-click copy, receipt OCR verification, and live @HUMOcardbot polling.
 */
(function () {
    'use strict';

    let activeIntent = null;
    let pollTimer = null;
    let countdownTimer = null;
    let currentPlan = 'pro';
    let currentCycle = 'monthly';
    let optionsData = null;
    let isAuthed = false;

    function t(key, fallback) {
        if (window.AutoBIi18n && typeof window.AutoBIi18n.t === 'function') {
            const val = window.AutoBIi18n.t(key);
            if (val && val !== key) return val;
        }
        return fallback;
    }

    function lang() {
        return (window.AutoBIi18n && window.AutoBIi18n.getLang && window.AutoBIi18n.getLang()) || document.documentElement.lang || 'en';
    }

    function fmtUzs(n) {
        return Math.round(Number(n || 0)).toLocaleString('en-US').replace(/,/g, ' ') + ' UZS';
    }

    function copyText(text, btn) {
        const clean = String(text || '').trim();
        if (!clean) return;
        const done = () => {
            if (!btn) return;
            const prev = btn.textContent;
            btn.textContent = '✓ ' + t('p2p_copied', 'Copied');
            setTimeout(() => { btn.textContent = prev; }, 1600);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(clean).then(done).catch(() => fallbackCopy(clean, done));
        } else {
            fallbackCopy(clean, done);
        }
    }

    function fallbackCopy(text, cb) {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand('copy'); } catch (_) {}
        document.body.removeChild(ta);
        cb();
    }

    function stopTimers() {
        if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
        if (countdownTimer) { clearInterval(countdownTimer); countdownTimer = null; }
    }

    function setElText(id, val) {
        const el = document.getElementById(id);
        if (el) el.textContent = val;
    }

    function showErr(msg) {
        const el = document.getElementById('p2pErrorMsg');
        if (!el) return;
        if (msg) {
            el.textContent = msg;
            el.style.display = 'block';
        } else {
            el.style.display = 'none';
            el.textContent = '';
        }
    }

    function updateStepView(stepName) {
        ['p2pStepConfirm', 'p2pStepAuth', 'p2pStepPay', 'p2pStepSuccess'].forEach((id) => {
            const el = document.getElementById(id);
            if (el) el.style.display = (id === stepName) ? 'block' : 'none';
        });
        const picker = document.getElementById('p2pPlanPicker');
        if (picker) {
            picker.style.display = (stepName === 'p2pStepConfirm' || stepName === 'p2pStepAuth') ? 'flex' : 'none';
        }
    }

    function getSelectedBillingCycle() {
        const activeBtn = document.querySelector('.price-mode-btn.active');
        return (activeBtn && activeBtn.getAttribute('data-billing')) || 'monthly';
    }

    async function loadUpgradeOptions() {
        try {
            const res = await fetch('/api/subscription/upgrade-options');
            if (!res.ok) return null;
            const json = await res.json();
            if (json.success) {
                optionsData = json;
                isAuthed = Boolean(json.authenticated);
            }
            return optionsData;
        } catch (_) {
            return null;
        }
    }

    function renderCurrentBanner() {
        const banner = document.getElementById('p2pCurrentPlanBanner');
        if (!banner) return;
        const sub = optionsData?.current_subscription;
        if (!isAuthed || !sub || sub.status === 'free' || !sub.plan || sub.plan === 'starter') {
            banner.style.display = 'none';
            return;
        }
        const days = Math.max(0, Math.ceil(sub.days_left || 0));
        const lbl = sub.status === 'trialing'
            ? `${sub.plan.toUpperCase()} Trial · ${days}d`
            : `${sub.plan.toUpperCase()} (${sub.billing_cycle}) · ${days}d`;
        banner.textContent = `${t('p2p_current_plan', 'Current plan')}: ${lbl}`;
        banner.style.display = 'block';
    }

    function syncPickerButtons() {
        document.querySelectorAll('.p2p-picker-btn[data-picker-plan]').forEach((b) => {
            const p = b.getAttribute('data-picker-plan');
            b.classList.toggle('active', p === currentPlan);
        });
        document.querySelectorAll('.p2p-picker-btn[data-picker-cycle]').forEach((b) => {
            const c = b.getAttribute('data-picker-cycle');
            b.classList.toggle('active', c === currentCycle);
        });
    }

    function renderSelectedQuote() {
        syncPickerButtons();
        renderCurrentBanner();
        showErr('');

        const q = optionsData?.options?.[currentPlan]?.[currentCycle];
        const startBtn = document.getElementById('p2pStartTransferBtn');
        const proBox = document.getElementById('p2pProrationBox');
        const titleEl = document.getElementById('p2pDialogTitle');

        if (!q) return;

        if (titleEl) {
            if (q.action === 'upgrade_tier' || q.action === 'upgrade_cycle') {
                titleEl.textContent = t('p2p_upgrade_title', 'Upgrade your plan with prorated credit');
            } else if (q.action === 'renew') {
                titleEl.textContent = t('p2p_renew_title', 'Renew your AutoBI Studio plan');
            } else {
                titleEl.textContent = t('p2p_title', 'Upgrade your AutoBI Studio plan');
            }
        }

        const actionLabel = q.action === 'renew' ? ' · Renew' : (q.action === 'upgrade_tier' || q.action === 'upgrade_cycle' ? ' · Upgrade' : '');
        setElText('p2pSummaryPlan', `${currentPlan.toUpperCase()} · ${currentCycle === 'annual' ? t('price_annual', 'Annual') : t('price_monthly', 'Monthly')}${actionLabel}`);
        setElText('p2pSummaryUsd', `$${Number(q.amount_usd).toFixed(q.credit_usd > 0 ? 2 : 0)}`);
        setElText('p2pSummaryUzs', `≈ ${fmtUzs(q.base_amount_uzs)}`);

        if (proBox) {
            if (Number(q.credit_usd || 0) > 0) {
                setElText('p2pRegularUsd', `$${Number(q.full_amount_usd).toFixed(2)}`);
                setElText('p2pCreditAmt', `−$${Number(q.credit_usd).toFixed(2)} (−${fmtUzs(q.credit_uzs)})`);
                setElText('p2pNetToday', `$${Number(q.amount_usd).toFixed(2)} · ≈ ${fmtUzs(q.base_amount_uzs)}`);
                proBox.style.display = 'block';
            } else {
                proBox.style.display = 'none';
            }
        }

        if (!q.allowed) {
            showErr(q.error || t('p2p_downgrade_blocked', 'Mid-period downgrade is not available. Contact support@autobi.uz.'));
            if (startBtn) startBtn.disabled = true;
        } else if (startBtn) {
            startBtn.disabled = false;
            startBtn.textContent = (q.action === 'upgrade_tier' || q.action === 'upgrade_cycle')
                ? t('p2p_start_upgrade', 'Pay upgrade difference via Humo →')
                : (q.action === 'renew' ? t('p2p_start_renew', 'Renew via Humo transfer →') : t('p2p_start_transfer', 'Continue to Humo transfer →'));
        }
    }

    function startCountdown(expiresAtSec) {
        if (countdownTimer) clearInterval(countdownTimer);
        const timerEl = document.getElementById('p2pCountdown');
        function tick() {
            if (!timerEl) return;
            const left = Math.max(0, Math.floor(expiresAtSec - Date.now() / 1000));
            const mm = String(Math.floor(left / 60)).padStart(2, '0');
            const ss = String(left % 60).padStart(2, '0');
            timerEl.textContent = `${mm}:${ss}`;
            if (left === 0 && countdownTimer) {
                clearInterval(countdownTimer);
                countdownTimer = null;
            }
        }
        tick();
        countdownTimer = setInterval(tick, 1000);
    }

    function renderReceiptFeedback(status, ocrSummary, reasons) {
        const box = document.getElementById('p2pOcrFeedback');
        if (!box) return;
        if (!status || status === 'pending') {
            box.style.display = 'none';
            return;
        }
        box.style.display = 'block';
        box.className = 'p2p-ocr-feedback';
        if (status === 'paid') {
            box.classList.add('is-ok');
            box.textContent = t('p2p_status_paid', 'Payment verified! Your plan is active.');
        } else if (status === 'receipt_verified_awaiting_bank') {
            box.classList.add('is-ok');
            const app = ocrSummary?.payment_app ? `${ocrSummary.payment_app} · ` : '';
            const amt = ocrSummary?.amount_uzs ? fmtUzs(ocrSummary.amount_uzs) : '';
            box.textContent = `${t('p2p_ocr_verified_wait', 'Receipt verified by Gemini OCR — waiting for Humo deposit confirmation.')} ${app}${amt}`;
        } else if (status === 'manual_review') {
            box.classList.add('is-warn');
            box.textContent = t('p2p_status_manual', 'Receipt received and queued for quick admin verification.');
        } else if (status === 'rejected_receipt') {
            box.classList.add('is-err');
            const detail = (reasons && reasons.length) ? ' ' + reasons.join(' ') : '';
            box.textContent = t('p2p_ocr_rejected', 'Could not accept this receipt.') + detail;
        } else if (status === 'rejected') {
            box.classList.add('is-err');
            box.textContent = t('p2p_status_rejected', 'Payment was rejected by admin. Contact support@autobi.uz if needed.');
        }
    }

    function showSuccess(intent) {
        stopTimers();
        const prefix = (intent.upgrade_action === 'upgrade_tier' || intent.upgrade_action === 'upgrade_cycle')
            ? `${(intent.from_plan || '').toUpperCase()} → `
            : '';
        setElText('p2pSuccessPlan', `${prefix}${intent.plan.toUpperCase()} (${intent.period_months}m)`);
        setElText('p2pSuccessReceipt', intent.payment_id || intent.intent_id);
        updateStepView('p2pStepSuccess');
        // Refresh Studio badge if on /studio
        if (document.getElementById('trialPlanBadge')) {
            setTimeout(() => window.location.reload(), 2400);
        }
    }

    function renderIntent(data) {
        const it = data.intent;
        activeIntent = it;
        const cardNum = data.card_number || data.card_masked || `9860 •••• •••• ${it.card_last4}`;
        setElText('p2pCardNumber', cardNum);
        setElText('p2pCardHolder', data.card_holder || 'Shuhrat Odilbekov');
        setElText('p2pExactAmount', fmtUzs(it.exact_amount_uzs));
        const creditPart = it.credit_uzs > 0 ? ` · ${t('p2p_credit_applied', 'credit')} −${fmtUzs(it.credit_uzs)}` : '';
        setElText('p2pBaseAmountHint', `${t('p2p_base_hint', 'Base price')}: ${fmtUzs(it.base_amount_uzs)} · ${t('p2p_offset_hint', 'Unique code')}: +${it.offset_uzs} UZS${creditPart}`);
        setElText('p2pIntentCode', it.intent_id);

        const copyCardBtn = document.getElementById('p2pCopyCardBtn');
        if (copyCardBtn) {
            copyCardBtn.disabled = !data.card_configured;
            copyCardBtn.dataset.copyVal = data.card_number ? data.card_number.replace(/\s+/g, '') : '';
        }
        const copyAmtBtn = document.getElementById('p2pCopyAmountBtn');
        if (copyAmtBtn) copyAmtBtn.dataset.copyVal = String(it.exact_amount_uzs);

        const warnEl = document.getElementById('p2pCardSetupWarn');
        if (warnEl) warnEl.style.display = data.card_configured ? 'none' : 'block';

        startCountdown(it.expires_at);
        renderReceiptFeedback(it.status, it.ocr_summary, it.last_ocr_rejection);

        if (it.status === 'paid') {
            showSuccess(it);
            return;
        }
        updateStepView('p2pStepPay');
        startPolling(it.intent_id);
    }

    function startPolling(intentId) {
        if (pollTimer) clearInterval(pollTimer);
        pollTimer = setInterval(async () => {
            const dlg = document.getElementById('p2pCheckoutDialog');
            if (!dlg || !dlg.open) {
                stopTimers();
                return;
            }
            try {
                const res = await fetch(`/api/payments/p2p/intent/${encodeURIComponent(intentId)}`);
                if (!res.ok) return;
                const json = await res.json();
                if (!json.success || !json.intent) return;
                activeIntent = json.intent;
                renderReceiptFeedback(json.intent.status, json.intent.ocr_summary, json.intent.last_ocr_rejection);
                if (json.intent.status === 'paid') {
                    showSuccess(json.intent);
                }
            } catch (_) {}
        }, 4000);
    }

    async function createIntent(authPayload) {
        showErr('');
        const btns = [document.getElementById('p2pContinueBtn'), document.getElementById('p2pStartTransferBtn')];
        btns.forEach((b) => { if (b) b.disabled = true; });
        try {
            const body = Object.assign({
                plan: currentPlan,
                billing_cycle: currentCycle,
                lang: lang(),
            }, authPayload || {});
            const res = await fetch('/api/payments/p2p/intent', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            const json = await res.json();
            if (!res.ok || !json.success) {
                showErr(json.error || 'Could not start checkout.');
                return false;
            }
            renderIntent(json);
            return true;
        } catch (err) {
            showErr('Network error: ' + err.message);
            return false;
        } finally {
            btns.forEach((b) => { if (b) b.disabled = false; });
        }
    }

    async function uploadReceipt(file) {
        if (!file || !activeIntent) return;
        showErr('');
        const btn = document.getElementById('p2pUploadReceiptBtn');
        const label = document.getElementById('p2pReceiptFileLabel');
        if (label) label.textContent = file.name;
        if (btn) { btn.disabled = true; btn.textContent = t('p2p_ocr_checking', 'Analyzing receipt...'); }
        try {
            const fd = new FormData();
            fd.append('file', file);
            const res = await fetch(`/api/payments/p2p/intent/${encodeURIComponent(activeIntent.intent_id)}/receipt`, {
                method: 'POST',
                body: fd,
            });
            const json = await res.json();
            if (json.intent) {
                activeIntent = json.intent;
                renderReceiptFeedback(
                    json.status || json.intent.status,
                    json.intent.ocr_summary,
                    json.reasons || json.intent.last_ocr_rejection
                );
            }
            if (json.status === 'paid' || json.auto_activated) {
                showSuccess(activeIntent);
            } else if (!res.ok && !json.intent) {
                showErr(json.error || 'Upload failed.');
            }
        } catch (err) {
            showErr('Upload error: ' + err.message);
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.textContent = t('p2p_upload_btn', 'Verify payment check');
            }
        }
    }

    async function openCheckout(plan, billingCycle) {
        const dlg = document.getElementById('p2pCheckoutDialog');
        if (!dlg) return;
        currentPlan = (plan === 'business') ? 'business' : 'pro';
        currentCycle = billingCycle || getSelectedBillingCycle();
        activeIntent = null;
        showErr('');
        stopTimers();

        await loadUpgradeOptions();
        // Auto-suggest next higher tier if caller didn't override for an active paid Pro user
        const curSub = optionsData?.current_subscription;
        if (curSub && curSub.status === 'active' && curSub.plan === 'pro' && currentPlan === 'pro' && currentCycle === (curSub.billing_cycle || 'monthly') && !billingCycle) {
            currentPlan = 'business';
        }
        renderSelectedQuote();

        if (typeof dlg.showModal === 'function') dlg.showModal();
        else dlg.setAttribute('open', 'open');

        if (isAuthed) {
            updateStepView('p2pStepConfirm');
        } else {
            updateStepView('p2pStepAuth');
        }
    }

    function bindEvents() {
        const dlg = document.getElementById('p2pCheckoutDialog');
        if (!dlg) return;

        document.getElementById('p2pCloseBtn')?.addEventListener('click', () => {
            stopTimers();
            dlg.close?.();
        });
        dlg.addEventListener('click', (e) => {
            if (e.target === dlg) {
                stopTimers();
                dlg.close?.();
            }
        });
        dlg.addEventListener('close', stopTimers);

        document.querySelectorAll('.pricing-cta[data-p2p-plan]').forEach((cta) => {
            cta.addEventListener('click', (e) => {
                e.preventDefault();
                openCheckout(cta.getAttribute('data-p2p-plan'), getSelectedBillingCycle());
            });
        });

        document.querySelectorAll('.p2p-picker-btn[data-picker-plan]').forEach((btn) => {
            btn.addEventListener('click', () => {
                currentPlan = btn.getAttribute('data-picker-plan');
                renderSelectedQuote();
            });
        });
        document.querySelectorAll('.p2p-picker-btn[data-picker-cycle]').forEach((btn) => {
            btn.addEventListener('click', () => {
                currentCycle = btn.getAttribute('data-picker-cycle');
                renderSelectedQuote();
            });
        });

        document.getElementById('p2pStartTransferBtn')?.addEventListener('click', () => {
            createIntent({});
        });

        document.getElementById('p2pAuthForm')?.addEventListener('submit', async (e) => {
            e.preventDefault();
            await createIntent({
                full_name: (document.getElementById('p2pName')?.value || '').trim(),
                email: (document.getElementById('p2pEmail')?.value || '').trim(),
                password: (document.getElementById('p2pPassword')?.value || '').trim(),
            });
        });

        document.getElementById('p2pCopyCardBtn')?.addEventListener('click', (e) => {
            copyText(e.currentTarget.dataset.copyVal, e.currentTarget);
        });
        document.getElementById('p2pCopyAmountBtn')?.addEventListener('click', (e) => {
            copyText(e.currentTarget.dataset.copyVal, e.currentTarget);
        });

        const fileInput = document.getElementById('p2pReceiptInput');
        const dropZone = document.getElementById('p2pReceiptDrop');
        dropZone?.addEventListener('click', () => fileInput?.click());
        dropZone?.addEventListener('dragover', (e) => { e.preventDefault(); dropZone.classList.add('is-drag'); });
        dropZone?.addEventListener('dragleave', () => dropZone.classList.remove('is-drag'));
        dropZone?.addEventListener('drop', (e) => {
            e.preventDefault();
            dropZone.classList.remove('is-drag');
            if (e.dataTransfer?.files?.[0] && fileInput) {
                fileInput.files = e.dataTransfer.files;
                setElText('p2pReceiptFileLabel', e.dataTransfer.files[0].name);
            }
        });
        fileInput?.addEventListener('change', () => {
            if (fileInput.files?.[0]) {
                setElText('p2pReceiptFileLabel', fileInput.files[0].name);
            }
        });
        document.getElementById('p2pUploadReceiptBtn')?.addEventListener('click', () => {
            if (!fileInput?.files?.[0]) {
                showErr(t('p2p_choose_file', 'Please select your receipt image or PDF first.'));
                return;
            }
            uploadReceipt(fileInput.files[0]);
        });
    }

    document.addEventListener('DOMContentLoaded', bindEvents);
    window.AutoBIP2P = { openCheckout };
})();
