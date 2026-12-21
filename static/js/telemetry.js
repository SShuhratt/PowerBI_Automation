/**
 * telemetry.js - Real-Time User Interaction Tracker & Single-Show Exit-Intent 1-Month Free Trial
 * - Tracks page views, section views (IntersectionObserver), tab switches, and feature clicks.
 * - Detects pricing interest (paid subscriptions) + exit intent (desktop top-edge mouseout or
 *   mobile rapid upward scroll/return) and shows AT MOST ONE native <dialog> popup offering a
 *   1-month free Pro trial with NO card required and ZERO auto-withdraw.
 */
(function () {
    'use strict';

    const VID_KEY = 'autobi_vid';
    const POPUP_SHOWN_KEY = 'autobi_exit_trial_shown';
    const PAGE_PATH = window.location.pathname || '/';

    function getVisitorId() {
        try {
            let vid = localStorage.getItem(VID_KEY);
            if (!vid) {
                vid = 'v_' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
                localStorage.setItem(VID_KEY, vid);
            }
            document.cookie = `autobi_vid=${encodeURIComponent(vid)}; path=/; max-age=15552000; SameSite=Lax`;
            return vid;
        } catch (_) {
            return 'v_' + Math.random().toString(36).slice(2, 10);
        }
    }

    function getDevice() {
        if (document.body && document.body.classList.contains('tg-webapp-mode')) return 'telegram_webapp';
        return window.innerWidth <= 768 ? 'mobile' : 'desktop';
    }

    function getLang() {
        if (window.autobiI18n && typeof window.autobiI18n.getLang === 'function') {
            return window.autobiI18n.getLang();
        }
        return document.documentElement.getAttribute('lang') || 'en';
    }

    const visitorId = getVisitorId();

    function track(eventType, section, feature, props) {
        const payload = JSON.stringify({
            visitor_id: visitorId,
            event_type: eventType || 'interaction',
            page: PAGE_PATH,
            section: section || '',
            feature: feature || '',
            device: getDevice(),
            lang: getLang(),
            props: props || {},
        });
        try {
            if (eventType === 'page_exit' && navigator.sendBeacon) {
                const blob = new Blob([payload], { type: 'application/json' });
                navigator.sendBeacon('/api/events/track', blob);
                return;
            }
            fetch('/api/events/track', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: payload,
                keepalive: true,
            }).catch(() => {});
        } catch (_) {}
    }

    window.autobiTrack = track;

    function initTracking() {
        // 1. Page view
        track('page_view', 'page', PAGE_PATH);

        // 2. Section views via IntersectionObserver
        const trackedSections = new Set();
        const sectionIds = ['pipeline', 'domains', 'live-demo', 'pricing'];
        let pricingInterested = false;
        let pricingTimer = null;

        // 3. Exit-intent 1-month free trial eligibility
        const dialogEl = document.getElementById('exitTrialDialog');
        let popupEligible = false;
        let isAuthenticated = false;
        let popupShown = false;

        try {
            if (localStorage.getItem(POPUP_SHOWN_KEY) === '1' || sessionStorage.getItem(POPUP_SHOWN_KEY) === '1') {
                popupShown = true;
            }
        } catch (_) {}

        function armPricingInterest(reason) {
            if (!pricingInterested) {
                pricingInterested = true;
                track('pricing_interest', 'pricing', reason || 'pricing_view');
            }
        }

        function markPopupShown() {
            popupShown = true;
            try {
                localStorage.setItem(POPUP_SHOWN_KEY, '1');
                sessionStorage.setItem(POPUP_SHOWN_KEY, '1');
            } catch (_) {}
        }

        function openExitTrialPopup() {
            if (!dialogEl || !popupEligible || popupShown || !pricingInterested) return;
            markPopupShown();
            track('exit_intent_shown', 'pricing', 'exit_intent_trial_1m');

            const authFields = document.getElementById('exitTrialAuthFields');
            if (authFields) authFields.style.display = isAuthenticated ? 'none' : 'flex';

            const errBox = document.getElementById('exitTrialError');
            if (errBox) {
                errBox.style.display = 'none';
                errBox.textContent = '';
            }

            if (typeof dialogEl.showModal === 'function') {
                dialogEl.showModal();
            } else {
                dialogEl.setAttribute('open', 'open');
                dialogEl.style.display = 'block';
            }
        }

        if (dialogEl && !popupShown) {
            fetch('/api/trial/eligibility')
                .then((r) => r.json())
                .then((data) => {
                    if (data && data.success) {
                        popupEligible = Boolean(data.eligible);
                        isAuthenticated = Boolean(data.authenticated);
                    }
                })
                .catch(() => {});
        }

        // Observe landing sections
        if ('IntersectionObserver' in window) {
            const io = new IntersectionObserver((entries) => {
                entries.forEach((entry) => {
                    const id = entry.target.id;
                    if (entry.isIntersecting) {
                        if (!trackedSections.has(id)) {
                            trackedSections.add(id);
                            track('section_view', id, `section_${id}`);
                        }
                        if (id === 'pricing' && !pricingTimer) {
                            pricingTimer = setTimeout(() => armPricingInterest('pricing_dwell'), 1400);
                        }
                    } else if (id === 'pricing' && pricingTimer) {
                        clearTimeout(pricingTimer);
                        pricingTimer = null;
                    }
                });
            }, { threshold: 0.25 });

            sectionIds.forEach((id) => {
                const el = document.getElementById(id);
                if (el) io.observe(el);
            });
        }

        // Track clicks on key features, tabs, pricing controls & CTAs
        document.addEventListener('click', (e) => {
            const el = e.target.closest('button, a');
            if (!el) return;

            if (el.matches('.tab-btn[data-tab]')) {
                track('tab_switch', 'studio_tabs', el.getAttribute('data-tab'));
            } else if (el.matches('.public-demo-tab[data-demo-domain]')) {
                track('feature_use', 'live-demo', `demo_${el.getAttribute('data-demo-domain')}`);
            } else if (el.matches('.domain-showcase-tab[data-domain]')) {
                track('feature_use', 'domains', `showcase_${el.getAttribute('data-domain')}`);
            } else if (el.matches('.price-mode-btn, .price-curr-btn, .pricing-marker-btn')) {
                armPricingInterest('pricing_interaction');
                track('feature_use', 'pricing', el.className.split(' ')[0]);
            } else if (el.matches('a[href="#pricing"]')) {
                armPricingInterest('pricing_nav_click');
            } else if (el.matches('.pricing-cta')) {
                armPricingInterest('pricing_cta_click');
                track('pricing_cta_click', 'pricing', (el.getAttribute('data-i18n') || 'tier_cta'));
            } else if (el.id === 'browseBtn') {
                track('feature_use', 'upload', 'upload_browse_click');
            } else if (el.id === 'sampleBtn') {
                track('feature_use', 'upload', 'sample_click');
            } else if (el.matches('.demo-pill-btn[data-domain]')) {
                track('feature_use', 'upload', `preset_${el.getAttribute('data-domain')}`);
            } else if (el.id === 'applyPrepBtn') {
                track('feature_use', 'data_prep', 'apply_prep_click');
            } else if (el.id === 'appendFilesBtn') {
                track('feature_use', 'data_prep', 'append_files_click');
            } else if (el.id === 'joinFileBtn') {
                track('feature_use', 'data_prep', 'join_lookup_click');
            } else if (el.id === 'downloadZipBtn') {
                track('feature_use', 'export', 'download_pbip_zip_click');
            } else if (el.id === 'saveReportBtn') {
                track('feature_use', 'reports', 'save_report_click');
            } else if (el.id === 'sendTelegramBtn') {
                track('feature_use', 'telegram', 'open_telegram_modal');
            } else if (el.id === 'tabModeGSheets') {
                track('feature_use', 'upload', 'mode_google_sheets');
            } else if (el.id === 'tabModeSql') {
                track('feature_use', 'upload', 'mode_sql_connector');
            }
        });

        // Desktop Exit Intent: mouse moves toward top browser bar after checking paid plans
        document.addEventListener('mouseout', (e) => {
            if (!pricingInterested || !popupEligible || popupShown) return;
            if (e.clientY <= 4 && !e.relatedTarget) {
                openExitTrialPopup();
            }
        });

        // Mobile Exit Intent: rapid upward scroll toward browser address bar after checking paid plans
        let lastScrollY = window.scrollY;
        let lastScrollTime = Date.now();
        window.addEventListener('scroll', () => {
            const now = Date.now();
            const curY = window.scrollY;
            const dt = now - lastScrollTime;
            if (pricingInterested && popupEligible && !popupShown && window.innerWidth <= 900 && dt > 0 && dt < 450) {
                const dy = curY - lastScrollY;
                if (dy < -110 && curY < document.body.scrollHeight * 0.72) {
                    openExitTrialPopup();
                }
            }
            lastScrollY = curY;
            lastScrollTime = now;
        }, { passive: true });

        // Exit-intent dialog dismiss & activation handlers
        if (dialogEl) {
            const closePopup = (reason) => {
                if (typeof dialogEl.close === 'function' && dialogEl.open) {
                    dialogEl.close();
                } else {
                    dialogEl.removeAttribute('open');
                    dialogEl.style.display = 'none';
                }
                if (reason === 'dismiss') {
                    track('exit_intent_dismissed', 'pricing', 'exit_intent_trial_1m');
                }
            };

            const closeBtn = document.getElementById('exitTrialCloseBtn');
            const skipBtn = document.getElementById('exitTrialDismissBtn');
            if (closeBtn) closeBtn.addEventListener('click', () => closePopup('dismiss'));
            if (skipBtn) skipBtn.addEventListener('click', () => closePopup('dismiss'));

            // Light dismiss when clicking backdrop
            dialogEl.addEventListener('click', (e) => {
                if (e.target === dialogEl) closePopup('dismiss');
            });

            dialogEl.addEventListener('cancel', () => {
                track('exit_intent_dismissed', 'pricing', 'exit_intent_trial_1m');
            });

            const form = document.getElementById('exitTrialForm');
            if (form) {
                form.addEventListener('submit', async (e) => {
                    e.preventDefault();
                    const errBox = document.getElementById('exitTrialError');
                    const okBox = document.getElementById('exitTrialSuccess');
                    const submitBtn = document.getElementById('exitTrialSubmitBtn');

                    const payload = {
                        visitor_id: visitorId,
                        page: PAGE_PATH,
                        device: getDevice(),
                        lang: getLang(),
                    };
                    if (!isAuthenticated) {
                        payload.full_name = (document.getElementById('exitTrialName')?.value || '').trim();
                        payload.email = (document.getElementById('exitTrialEmail')?.value || '').trim();
                        payload.password = (document.getElementById('exitTrialPassword')?.value || '').trim();
                    }

                    if (submitBtn) submitBtn.disabled = true;
                    if (errBox) errBox.style.display = 'none';

                    try {
                        const res = await fetch('/api/trial/activate', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify(payload),
                        });
                        const data = await res.json();
                        if (res.ok && data.success) {
                            if (okBox) {
                                okBox.style.display = 'block';
                                okBox.textContent = data.message || '1-month free Pro trial activated! Redirecting to Studio...';
                            }
                            if (form) form.querySelectorAll('input').forEach((inp) => { inp.disabled = true; });
                            setTimeout(() => {
                                window.location.href = data.redirect_url || '/studio';
                            }, 900);
                        } else {
                            if (errBox) {
                                errBox.style.display = 'block';
                                errBox.textContent = data.error || 'Could not activate trial.';
                            }
                            if (submitBtn) submitBtn.disabled = false;
                        }
                    } catch (err) {
                        if (errBox) {
                            errBox.style.display = 'block';
                            errBox.textContent = 'Network error: ' + err.message;
                        }
                        if (submitBtn) submitBtn.disabled = false;
                    }
                });
            }
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initTracking);
    } else {
        initTracking();
    }
})();
