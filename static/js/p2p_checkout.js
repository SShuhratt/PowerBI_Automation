/**
 * p2p_checkout.js - Temporary Personal Humo Card P2P Checkout + Gemini Receipt OCR
 * Supports live CBU.uz UZS conversion (rounded to 1,000 UZS + unique 100-999 offset),
 * 1-click copy, drag-and-drop receipt upload, real-time Gemini OCR feedback,
 * and automatic status polling until @HUMOcardbot or admin confirms activation.
 */
(function () {
    'use strict';

    let activeIntent = null;
    let pollTimer = null;
    let countdownTimer = null;
    let currentPlan = 'pro';
    let currentCycle = 'monthly';
    let quoteCache = null;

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
        ['p2pStepAuth', 'p2pStepPay', 'p2pStepSuccess'].forEach((id) => {
            const el = document.getElementById(id);
            if (el) el.style.display = (id === stepName) ? 'block' : 'none';
        });
    }

    function getSelectedBillingCycle() {
        const activeBtn = document.querySelector('.price-mode-btn.active');
        return (activeBtn && activeBtn.getAttribute('data-billing')) || 'monthly';
    }

    async function loadQuotes() {
        try {
            const res = await fetch('/api/payments/p2p/quote');
            if (!res.ok) return null;
            const json = await res.json();
            if (json.success) quoteCache = json;
            return quoteCache;
        } catch (_) {
            return null;
        }
    }

    function renderQuoteSummary() {
        if (!quoteCache || !quoteCache.quotes) return;
        const q = quoteCache.quotes[currentPlan]?.[currentCycle];
        if (!q) return;
        setElText('p2pSummaryPlan', `${currentPlan.toUpperCase()} · ${currentCycle === 'annual' ? t('price_annual', 'Annual') : t('price_monthly', 'Monthly')}`);
        setElText('p2pSummaryUsd', `$${q.amount_usd.toFixed(0)}`);
        setElText('p2pSummaryUzs', `≈ ${fmtUzs(q.base_amount_uzs)}`);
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

    function renderIntent(data) {
        const it = data.intent;
        activeIntent = it;
        const cardNum = data.card_number || data.card_masked || `9860 •••• •••• ${it.card_last4}`;
        setElText('p2pCardNumber', cardNum);
        setElText('p2pCardHolder', data.card_holder || 'AutoBI Studio');
        setElText('p2pExactAmount', fmtUzs(it.exact_amount_uzs));
        setElText('p2pBaseAmountHint', `${t('p2p_base_hint', 'Base price')}: ${fmtUzs(it.base_amount_uzs)} · ${t('p2p_offset_hint', 'Unique code')}: +${it.offset_uzs} UZS`);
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
            stopTimers();
            setElText('p2pSuccessPlan', `${it.plan.toUpperCase()} (${it.period_months}m)`);
            setElText('p2pSuccessReceipt', it.payment_id || it.intent_id);
            updateStepView('p2pStepSuccess');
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
                    stopTimers();
                    setElText('p2pSuccessPlan', `${json.intent.plan.toUpperCase()} (${json.intent.period_months}m)`);
                    setElText('p2pSuccessReceipt', json.intent.payment_id || json.intent.intent_id);
                    updateStepView('p2pStepSuccess');
                }
            } catch (_) {}
        }, 4000);
    }

    async function createIntent(authPayload) {
        showErr('');
        const btn = document.getElementById('p2pContinueBtn');
        if (btn) btn.disabled = true;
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
            if (btn) btn.disabled = false;
        }
    }

    async function uploadReceipt(file) {
        if (!file || !activeIntent) return;
        showErr('');
        const btn = document.getElementById('p2pUploadReceiptBtn');
        const label = document.getElementById('p2pReceiptFileLabel');
        if (label) label.textContent = file.name;
        if (btn) { btn.disabled = true; btn.textContent = t('p2p_ocr_checking', 'Analyzing receipt with Gemini OCR...'); }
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
                stopTimers();
                setElText('p2pSuccessPlan', `${activeIntent.plan.toUpperCase()} (${activeIntent.period_months}m)`);
                setElText('p2pSuccessReceipt', activeIntent.payment_id || activeIntent.intent_id);
                updateStepView('p2pStepSuccess');
            } else if (!res.ok && !json.intent) {
                showErr(json.error || 'Upload failed.');
            }
        } catch (err) {
            showErr('Upload error: ' + err.message);
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.textContent = t('p2p_upload_btn', 'Verify Payment Check');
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

        await loadQuotes();
        renderQuoteSummary();

        // Check if already logged in via /api/trial/eligibility (lightweight auth check)
        let isAuthed = false;
        try {
            const res = await fetch('/api/trial/eligibility');
            if (res.ok) {
                const json = await res.json();
                isAuthed = Boolean(json.authenticated);
            }
        } catch (_) {}

        if (typeof dlg.showModal === 'function') dlg.showModal();
        else dlg.setAttribute('open', 'open');

        if (isAuthed) {
            updateStepView('p2pStepPay');
            await createIntent({});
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
