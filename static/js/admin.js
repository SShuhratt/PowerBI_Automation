/**
 * admin.js - AutoBI Admin Command Center
 * Powers real-time filtering, Chart.js analytics, user/subscriber management,
 * payment recording, feature matrix, and email automation controls.
 */
(function () {
    'use strict';

    function esc(text) {
        return String(text ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }

    function fmtTs(ts) {
        if (!ts) return '—';
        try {
            const d = new Date(Number(ts) * 1000);
            return d.toISOString().slice(0, 16).replace('T', ' ');
        } catch (_) {
            return '—';
        }
    }

    function fmtDate(ts) {
        if (!ts) return '—';
        try {
            return new Date(Number(ts) * 1000).toISOString().slice(0, 10);
        } catch (_) {
            return '—';
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        const isAdmin = document.body.getAttribute('data-is-admin') === '1';

        // Admin sign-in gate
        const loginForm = document.getElementById('adminLoginForm');
        if (loginForm) {
            loginForm.addEventListener('submit', async (e) => {
                e.preventDefault();
                const errEl = document.getElementById('adminLoginError');
                const email = (document.getElementById('adminEmailInput')?.value || '').trim();
                const password = (document.getElementById('adminPasswordInput')?.value || '').trim();
                if (errEl) errEl.style.display = 'none';
                const payload = email ? { email, password } : { passcode: password };
                try {
                    const res = await fetch('/api/auth/login', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload),
                    });
                    const json = await res.json();
                    if (res.ok && json.success) {
                        window.location.reload();
                    } else if (errEl) {
                        errEl.style.display = 'block';
                        errEl.textContent = json.error || 'Sign-in failed.';
                    }
                } catch (err) {
                    if (errEl) {
                        errEl.style.display = 'block';
                        errEl.textContent = 'Network error: ' + err.message;
                    }
                }
            });
        }

        if (!isAdmin) return;

        const logoutBtn = document.getElementById('adminLogoutBtn');
        if (logoutBtn) {
            logoutBtn.addEventListener('click', async () => {
                await fetch('/api/auth/logout', { method: 'POST' });
                window.location.reload();
            });
        }

        // Tabs
        let activeTab = 'admTabOverview';
        document.querySelectorAll('.tab-btn[data-admin-tab]').forEach((btn) => {
            btn.addEventListener('click', () => {
                activeTab = btn.getAttribute('data-admin-tab');
                document.querySelectorAll('.tab-btn[data-admin-tab]').forEach((b) => b.classList.toggle('active', b === btn));
                document.querySelectorAll('.tab-panel').forEach((p) => p.classList.toggle('active', p.id === activeTab));
                refreshActiveTab();
            });
        });

        // Filters
        const fRange = document.getElementById('admFilterRange');
        const fSeg = document.getElementById('admFilterSegment');
        const fPlan = document.getElementById('admFilterPlan');
        const fPage = document.getElementById('admFilterPage');
        const fSection = document.getElementById('admFilterSection');
        const fPaySt = document.getElementById('admFilterPayStatus');
        const fSearch = document.getElementById('admFilterSearch');
        const autoRefreshCb = document.getElementById('admAutoRefresh');
        const refreshBtn = document.getElementById('admRefreshBtn');

        function buildQuery() {
            const p = new URLSearchParams();
            if (fRange?.value) p.set('range', fRange.value);
            if (fSeg?.value) p.set('segment', fSeg.value);
            if (fPlan?.value) p.set('plan', fPlan.value);
            if (fPage?.value) p.set('page', fPage.value);
            if (fSection?.value) p.set('section', fSection.value);
            if (fPaySt?.value) p.set('payment_status', fPaySt.value);
            if (fSearch?.value.trim()) p.set('search', fSearch.value.trim());
            return p.toString();
        }

        let topFeatChart = null;
        let segChart = null;
        let trendChart = null;

        function chartColors() {
            const light = document.documentElement.getAttribute('data-theme') === 'light';
            return {
                tick: light ? '#475569' : '#94a3b8',
                grid: light ? 'rgba(15,23,42,0.08)' : 'rgba(255,255,255,0.06)',
                border: light ? '#ffffff' : '#0b1020',
            };
        }

        function syncSectionOptions(sections) {
            if (!fSection || !Array.isArray(sections)) return;
            const prev = fSection.value;
            const existing = new Set(Array.from(fSection.options).map((o) => o.value));
            sections.forEach((s) => {
                if (s && !existing.has(s)) {
                    const opt = document.createElement('option');
                    opt.value = s;
                    opt.textContent = s;
                    fSection.appendChild(opt);
                }
            });
            fSection.value = prev || 'all';
        }

        function renderSegBadge(seg) {
            const cls = seg === 'paid' ? 'tag-ok' : (seg === 'trial' ? 'tag-geo' : (seg === 'free' ? 'tag-muted' : 'tag-warn'));
            return `<span class="prep-tag ${cls}">${esc(seg)}</span>`;
        }

        async function loadOverview() {
            const res = await fetch('/api/admin/overview?' + buildQuery());
            const json = await res.json();
            if (!res.ok || !json.success) return;

            const k = json.kpis || {};
            document.getElementById('akTotalUsers').textContent = (k.total_users || 0).toLocaleString();
            document.getElementById('akUsersSub').textContent = `${k.free_users || 0} free · ${k.active_trials || 0} active trials`;
            document.getElementById('akPaidSubs').textContent = (k.paid_subscribers || 0).toLocaleString();
            document.getElementById('akMrrSub').textContent = `MRR: $${Number(k.mrr_usd || 0).toFixed(2)}`;
            document.getElementById('akRevenueUsd').textContent = `$${Number(k.total_revenue_usd || 0).toLocaleString()}`;
            document.getElementById('akRevenueUzs').textContent = `${Math.round(k.total_revenue_uzs || 0).toLocaleString().replace(/,/g, ' ')} so'm`;
            document.getElementById('akTotalEvents').textContent = (k.total_events || 0).toLocaleString();
            document.getElementById('akVisitorsSub').textContent = `${k.unique_visitors || 0} unique visitors`;
            document.getElementById('akTrialRate').textContent = `${k.trial_conversion_rate || 0}%`;
            document.getElementById('akTrialSub').textContent = `${k.exit_popup_shown || 0} shown → ${k.trial_conversions || 0} activated`;

            syncSectionOptions((json.filter_options && json.filter_options.sections) || []);

            const c = chartColors();
            const palette = ['#6366f1', '#06b6d4', '#10b981', '#f59e0b', '#ec4899', '#8b5cf6'];

            // Top Features Chart
            const tfCanvas = document.getElementById('admTopFeaturesChart');
            if (tfCanvas && typeof Chart !== 'undefined') {
                if (topFeatChart) topFeatChart.destroy();
                const tf = json.top_features || [];
                topFeatChart = new Chart(tfCanvas.getContext('2d'), {
                    type: 'bar',
                    data: {
                        labels: tf.map((x) => x.label),
                        datasets: [{ label: 'Interactions', data: tf.map((x) => x.count), backgroundColor: '#6366f1', borderRadius: 5 }],
                    },
                    options: {
                        responsive: true,
                        maintainAspectRatio: false,
                        plugins: { legend: { display: false } },
                        scales: {
                            x: { ticks: { color: c.tick, font: { size: 10.5 } }, grid: { display: false } },
                            y: { beginAtZero: true, ticks: { color: c.tick }, grid: { color: c.grid } },
                        },
                    },
                });
            }

            // Segment Doughnut
            const sgCanvas = document.getElementById('admSegmentChart');
            if (sgCanvas && typeof Chart !== 'undefined') {
                if (segChart) segChart.destroy();
                const sb = json.segment_breakdown || {};
                segChart = new Chart(sgCanvas.getContext('2d'), {
                    type: 'doughnut',
                    data: {
                        labels: ['Paid', 'Trial', 'Free', 'Anonymous'],
                        datasets: [{
                            data: [sb.paid || 0, sb.trial || 0, sb.free || 0, sb.anonymous || 0],
                            backgroundColor: ['#10b981', '#06b6d4', '#6366f1', '#f59e0b'],
                            borderColor: c.border,
                            borderWidth: 2,
                        }],
                    },
                    options: {
                        responsive: true,
                        maintainAspectRatio: false,
                        plugins: { legend: { position: 'bottom', labels: { color: c.tick } } },
                        cutout: '62%',
                    },
                });
            }

            // Trend Chart
            const trCanvas = document.getElementById('admTrendChart');
            if (trCanvas && typeof Chart !== 'undefined') {
                if (trendChart) trendChart.destroy();
                const tr = json.daily_trend || [];
                trendChart = new Chart(trCanvas.getContext('2d'), {
                    type: 'line',
                    data: {
                        labels: tr.map((x) => x.date),
                        datasets: [{
                            label: 'Events',
                            data: tr.map((x) => x.count),
                            borderColor: palette[1],
                            backgroundColor: 'rgba(6, 182, 212, 0.16)',
                            fill: true,
                            tension: 0.35,
                            borderWidth: 2.2,
                        }],
                    },
                    options: {
                        responsive: true,
                        maintainAspectRatio: false,
                        plugins: { legend: { display: false } },
                        scales: {
                            x: { ticks: { color: c.tick }, grid: { display: false } },
                            y: { beginAtZero: true, ticks: { color: c.tick }, grid: { color: c.grid } },
                        },
                    },
                });
            }

            // Recent Events Table
            const tbody = document.getElementById('admRecentEventsTbody');
            if (tbody) {
                const evs = json.recent_events || [];
                tbody.innerHTML = evs.length ? evs.map((ev) => `
                    <tr>
                        <td style="white-space:nowrap;">${esc(fmtTs(ev.created_at))}</td>
                        <td>${renderSegBadge(ev.user_segment)}</td>
                        <td>${esc(ev.email || ev.visitor_id.slice(0, 12))}</td>
                        <td><code>${esc(ev.page)}</code></td>
                        <td>${esc(ev.section || '—')}</td>
                        <td><strong>${esc(ev.feature || ev.event_type)}</strong></td>
                        <td>${esc(ev.device)}</td>
                    </tr>
                `).join('') : '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);">No events match current filters yet.</td></tr>';
            }

            const livePill = document.getElementById('admLiveStatus');
            if (livePill) livePill.textContent = `Updated ${new Date().toLocaleTimeString()}`;
        }

        async function loadUsers() {
            const res = await fetch('/api/admin/users?' + buildQuery());
            const json = await res.json();
            if (!res.ok || !json.success) return;
            const pill = document.getElementById('admUsersCountPill');
            if (pill) pill.textContent = `${json.summary.total} users (${json.summary.paid} paid · ${json.summary.trial} trial)`;
            const tbody = document.getElementById('admUsersTbody');
            if (!tbody) return;
            const list = json.users || [];
            tbody.innerHTML = list.length ? list.map((u) => `
                <tr>
                    <td><strong>${esc(u.email)}</strong></td>
                    <td>${esc(u.full_name || '—')}</td>
                    <td>${esc(u.plan)} / ${esc(u.status)}</td>
                    <td>${renderSegBadge(u.segment)}</td>
                    <td>${esc(fmtDate(u.current_period_end))}${u.days_left !== null ? ` (${Math.max(0, Math.ceil(u.days_left))}d)` : ''}</td>
                    <td>${esc(u.event_count)}</td>
                    <td>$${Number(u.total_paid_usd || 0).toFixed(2)}</td>
                    <td style="white-space:nowrap;">
                        <button type="button" class="btn btn-secondary adm-grant-trial" data-email="${esc(u.email)}" style="padding:4px 8px;font-size:11px;">+30d Trial</button>
                        <button type="button" class="btn btn-emerald adm-open-pay" data-email="${esc(u.email)}" style="padding:4px 8px;font-size:11px;">Pay</button>
                    </td>
                </tr>
            `).join('') : '<tr><td colspan="8" style="text-align:center;color:var(--text-muted);">No users found.</td></tr>';

            tbody.querySelectorAll('.adm-grant-trial').forEach((b) => {
                b.addEventListener('click', async () => {
                    const email = b.getAttribute('data-email');
                    if (!confirm(`Grant 30-day free Pro trial (no card, no auto-withdraw) to ${email}?`)) return;
                    const r = await fetch('/api/admin/users/subscription', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ email, action: 'grant_trial', plan: 'pro', period_days: 30, send_email: true }),
                    });
                    if (r.ok) { loadUsers(); loadOverview(); }
                });
            });
            tbody.querySelectorAll('.adm-open-pay').forEach((b) => {
                b.addEventListener('click', () => openPayModal(b.getAttribute('data-email')));
            });
        }

        async function loadPayments() {
            const res = await fetch('/api/admin/payments?' + buildQuery());
            const json = await res.json();
            if (!res.ok || !json.success) return;
            const s = json.summary || {};
            const sumEl = document.getElementById('admPaymentsSummary');
            if (sumEl) sumEl.textContent = `${s.count || 0} payments (${s.paid_count || 0} paid) · $${Number(s.total_revenue_usd || 0).toFixed(2)} (${Math.round(s.total_revenue_uzs || 0).toLocaleString().replace(/,/g, ' ')} so'm)`;
            const tbody = document.getElementById('admPaymentsTbody');
            if (!tbody) return;
            const list = json.payments || [];
            tbody.innerHTML = list.length ? list.map((p) => `
                <tr>
                    <td style="white-space:nowrap;">${esc(fmtTs(p.created_at))}</td>
                    <td><code>${esc(p.payment_id)}</code></td>
                    <td>${esc(p.email)}</td>
                    <td>${esc(p.plan.toUpperCase())} (${p.period_months}m)</td>
                    <td><strong>$${Number(p.amount_usd).toFixed(2)}</strong></td>
                    <td>${esc(p.provider)}</td>
                    <td><span class="prep-tag ${p.status === 'paid' ? 'tag-ok' : 'tag-warn'}">${esc(p.status)}</span></td>
                    <td>${esc(p.reference || '—')}</td>
                </tr>
            `).join('') : '<tr><td colspan="8" style="text-align:center;color:var(--text-muted);">No payments recorded yet.</td></tr>';
            await loadP2pQueue();
        }

        async function loadP2pQueue() {
            const badge = document.getElementById('admP2pConfigBadge');
            const intentsBody = document.getElementById('admP2pIntentsTbody');
            const humoBody = document.getElementById('admHumoTxsTbody');
            const humoCnt = document.getElementById('admHumoTxCount');
            if (!intentsBody) return;
            const res = await fetch('/api/admin/p2p');
            const json = await res.json();
            if (!res.ok || !json.success) return;
            const cfg = json.config || {};
            if (badge) {
                const parts = [
                    cfg.card_configured ? `Card *${cfg.card_last4}` : `Card *${cfg.card_last4} (set P2P_CARD_NUMBER)`,
                    cfg.ocr_configured ? `OCR: ${cfg.gemini_ocr_model}` : 'OCR: pending GEMINI_API_KEY',
                    cfg.admin_telegram_configured ? 'TG Admin: ON' : 'TG Admin: off',
                ];
                badge.textContent = parts.join(' · ');
            }
            const intents = json.intents || [];
            intentsBody.innerHTML = intents.length ? intents.map((it) => {
                const ext = it.ocr_extracted || {};
                const ocrEval = it.ocr_evaluation || {};
                const ocrTxt = ext.amount_uzs
                    ? `${ocrEval.passed ? '✅' : '⚠️'} ${esc(ext.payment_app || 'Check')} · ${Math.round(Number(ext.amount_uzs)).toLocaleString().replace(/,/g, ' ')} UZS · *${esc(ext.recipient_card_last4 || '?')}`
                    : (it.ocr_status ? esc(it.ocr_status) : '—');
                const canAct = it.status !== 'paid' && it.status !== 'rejected';
                const actions = canAct
                    ? `<button type="button" class="btn btn-emerald p2p-adm-approve" data-intent-id="${esc(it.intent_id)}" style="padding:4px 8px;font-size:11px;">Approve</button>
                       <button type="button" class="btn btn-secondary p2p-adm-reject" data-intent-id="${esc(it.intent_id)}" style="padding:4px 8px;font-size:11px;">Reject</button>`
                    : esc(it.approved_by || it.payment_id || '—');
                const isUpg = it.upgrade_action === 'upgrade_tier' || it.upgrade_action === 'upgrade_cycle';
                const planBadge = isUpg
                    ? `${esc((it.from_plan || '').toUpperCase())} → <strong>${esc(it.plan.toUpperCase())}</strong> (${it.period_months}m)`
                      + (it.credit_uzs > 0 ? `<br><span style="font-size:11px;color:var(--accent-emerald);">credit −${Math.round(it.credit_uzs).toLocaleString().replace(/,/g, ' ')} UZS</span>` : '')
                    : `${esc(it.plan.toUpperCase())} (${it.period_months}m)`;
                return `
                    <tr>
                        <td style="white-space:nowrap;">${esc(fmtTs(it.created_at))}</td>
                        <td><code>${esc(it.intent_id)}</code></td>
                        <td>${esc(it.email)}</td>
                        <td>${planBadge}</td>
                        <td><strong>${Math.round(it.exact_amount_uzs).toLocaleString().replace(/,/g, ' ')} UZS</strong><br><span style="font-size:11px;color:var(--text-muted);">base ${Math.round(it.base_amount_uzs).toLocaleString().replace(/,/g, ' ')}</span></td>
                        <td style="font-size:12px;">${ocrTxt}</td>
                        <td><span class="prep-tag ${it.status === 'paid' ? 'tag-ok' : (it.status === 'rejected' || it.status === 'expired' ? 'tag-warn' : 'tag-muted')}">${esc(it.status)}</span></td>
                        <td style="white-space:nowrap;">${actions}</td>
                    </tr>
                `;
            }).join('') : '<tr><td colspan="8" style="text-align:center;color:var(--text-muted);">No Humo P2P intents yet.</td></tr>';

            intentsBody.querySelectorAll('.p2p-adm-approve').forEach((btn) => {
                btn.addEventListener('click', async () => {
                    const id = btn.getAttribute('data-intent-id');
                    btn.disabled = true;
                    await fetch(`/api/admin/p2p/${encodeURIComponent(id)}/approve`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}) });
                    loadPayments();
                    loadUsers();
                    loadOverview();
                    loadEmails();
                });
            });
            intentsBody.querySelectorAll('.p2p-adm-reject').forEach((btn) => {
                btn.addEventListener('click', async () => {
                    const id = btn.getAttribute('data-intent-id');
                    btn.disabled = true;
                    await fetch(`/api/admin/p2p/${encodeURIComponent(id)}/reject`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reason: 'Rejected in Admin Dashboard' }) });
                    loadP2pQueue();
                });
            });

            const txs = json.humo_txs || [];
            if (humoCnt) humoCnt.textContent = `${txs.length} tx`;
            if (humoBody) {
                humoBody.innerHTML = txs.length ? txs.map((tx) => `
                    <tr>
                        <td style="white-space:nowrap;">${esc(tx.tx_time_raw || fmtTs(tx.tx_timestamp))}</td>
                        <td><strong>${Math.round(tx.amount_uzs).toLocaleString().replace(/,/g, ' ')} UZS</strong></td>
                        <td>*${esc(tx.card_last4)}</td>
                        <td style="font-size:12px;">${esc(tx.source_app || tx.source)}</td>
                        <td>${tx.matched_intent_id ? `<code>${esc(tx.matched_intent_id)}</code>` : '<span style="color:var(--text-muted);">unmatched</span>'}</td>
                    </tr>
                `).join('') : '<tr><td colspan="5" style="text-align:center;color:var(--text-muted);">No incoming @HUMOcardbot deposits yet.</td></tr>';
            }
        }

        async function loadInteractions() {
            const res = await fetch('/api/admin/interactions?' + buildQuery());
            const json = await res.json();
            if (!res.ok || !json.success) return;
            const f = json.funnel || {};
            const sumEl = document.getElementById('admFunnelSummary');
            if (sumEl) {
                sumEl.textContent = `Pricing Interest: ${f.pricing_interest || 0} · Exit Popup Shown: ${f.exit_intent_shown || 0} · Dismissed: ${f.exit_intent_dismissed || 0} · Trials Activated: ${f.trial_activated || 0} (${f.conversion_rate_pct || 0}%)`;
            }
            syncSectionOptions((json.filter_options && json.filter_options.sections) || []);
            const tbody = document.getElementById('admMatrixTbody');
            if (!tbody) return;
            const rows = json.feature_matrix || [];
            tbody.innerHTML = rows.length ? rows.map((r) => `
                <tr>
                    <td><code>${esc(r.page)}</code></td>
                    <td>${esc(r.section)}</td>
                    <td><strong>${esc(r.feature)}</strong></td>
                    <td><strong>${r.total}</strong></td>
                    <td>${r.paid}</td>
                    <td>${r.trial}</td>
                    <td>${r.free}</td>
                    <td>${r.anonymous}</td>
                    <td>${r.unique_users}</td>
                </tr>
            `).join('') : '<tr><td colspan="9" style="text-align:center;color:var(--text-muted);">No feature interactions recorded yet.</td></tr>';
        }

        async function loadEmails() {
            const res = await fetch('/api/admin/emails');
            const json = await res.json();
            if (!res.ok || !json.success) return;
            const cfg = json.config || {};
            const badge = document.getElementById('admEmailProviderBadge');
            const det = document.getElementById('admEmailConfigDetails');
            if (badge) {
                badge.textContent = cfg.configured ? `Active (${cfg.provider.toUpperCase()})` : 'Not configured (Outbox log mode)';
            }
            if (det) {
                det.textContent = cfg.configured
                    ? `Sending from ${cfg.email_from_name} <${cfg.email_from}> via ${cfg.provider.toUpperCase()}.`
                    : `Set RESEND_API_KEY or SMTP_HOST / SMTP_USER / SMTP_PASSWORD in Coolify env vars to deliver live emails. All emails are safely logged below.`;
            }
            const logs = json.logs || [];
            const cntEl = document.getElementById('admEmailLogsCount');
            if (cntEl) cntEl.textContent = `${logs.length} logs`;
            const tbody = document.getElementById('admEmailsTbody');
            if (tbody) {
                tbody.innerHTML = logs.length ? logs.map((l) => `
                    <tr>
                        <td style="white-space:nowrap;">${esc(fmtTs(l.created_at))}</td>
                        <td>${esc(l.email)}</td>
                        <td><code>${esc(l.email_type)}</code></td>
                        <td>${esc(l.subject)}</td>
                        <td><span class="prep-tag ${l.status === 'sent' ? 'tag-ok' : (l.status === 'failed' ? 'tag-warn' : 'tag-muted')}">${esc(l.status)}</span></td>
                        <td>${esc(l.provider)}</td>
                    </tr>
                `).join('') : '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);">No email logs yet.</td></tr>';
            }
        }

        function refreshActiveTab() {
            loadOverview();
            if (activeTab === 'admTabUsers') loadUsers();
            else if (activeTab === 'admTabPayments') loadPayments();
            else if (activeTab === 'admTabInteractions') loadInteractions();
            else if (activeTab === 'admTabEmails') loadEmails();
        }

        // Bind filters
        [fRange, fSeg, fPlan, fPage, fSection, fPaySt].forEach((el) => {
            if (el) el.addEventListener('change', refreshActiveTab);
        });
        let searchTimer = null;
        if (fSearch) {
            fSearch.addEventListener('input', () => {
                clearTimeout(searchTimer);
                searchTimer = setTimeout(refreshActiveTab, 250);
            });
        }
        if (refreshBtn) refreshBtn.addEventListener('click', refreshActiveTab);

        // Auto-refresh every 10s
        setInterval(() => {
            if (autoRefreshCb && autoRefreshCb.checked && !document.hidden) {
                refreshActiveTab();
            }
        }, 10000);

        // Record Payment Modal
        const payDialog = document.getElementById('recordPaymentDialog');
        function openPayModal(prefillEmail) {
            if (!payDialog) return;
            if (prefillEmail) document.getElementById('rpEmail').value = prefillEmail;
            document.getElementById('rpError').style.display = 'none';
            if (typeof payDialog.showModal === 'function') payDialog.showModal();
            else payDialog.setAttribute('open', 'open');
        }
        document.getElementById('admOpenPaymentModalBtn')?.addEventListener('click', () => openPayModal(''));
        document.getElementById('recordPayCloseBtn')?.addEventListener('click', () => payDialog?.close?.());
        payDialog?.addEventListener('click', (e) => { if (e.target === payDialog) payDialog.close?.(); });
        document.getElementById('rpPlan')?.addEventListener('change', (e) => {
            const months = parseInt(document.getElementById('rpMonths')?.value || '1', 10) || 1;
            const unit = e.target.value === 'business' ? 59 : 19;
            document.getElementById('rpAmountUsd').value = (unit * months).toFixed(2);
        });
        document.getElementById('recordPaymentForm')?.addEventListener('submit', async (e) => {
            e.preventDefault();
            const errEl = document.getElementById('rpError');
            errEl.style.display = 'none';
            const res = await fetch('/api/admin/payments', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    email: document.getElementById('rpEmail').value.trim(),
                    plan: document.getElementById('rpPlan').value,
                    period_months: parseInt(document.getElementById('rpMonths').value || '1', 10),
                    amount_usd: parseFloat(document.getElementById('rpAmountUsd').value || '19'),
                    provider: document.getElementById('rpProvider').value,
                    reference: document.getElementById('rpReference').value.trim(),
                    send_email: document.getElementById('rpSendEmail').checked,
                    status: 'paid',
                }),
            });
            const json = await res.json();
            if (res.ok && json.success) {
                payDialog.close?.();
                loadPayments();
                loadUsers();
                loadOverview();
                loadEmails();
            } else {
                errEl.style.display = 'block';
                errEl.textContent = json.error || 'Could not record payment.';
            }
        });

        // Email automation actions
        document.getElementById('admRunRemindersBtn')?.addEventListener('click', async () => {
            const out = document.getElementById('admRemindersResult');
            const res = await fetch('/api/admin/emails/run-reminders', { method: 'POST' });
            const json = await res.json();
            if (out) {
                out.textContent = json.success
                    ? `Checked ${json.result.checked} due subscription(s), sent ${json.result.sent} reminder(s).`
                    : (json.error || 'Failed to run reminders.');
            }
            loadEmails();
        });

        document.getElementById('admTestEmailForm')?.addEventListener('submit', async (e) => {
            e.preventDefault();
            const out = document.getElementById('admTestEmailResult');
            const res = await fetch('/api/admin/emails/test', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    email: document.getElementById('admTestEmailAddr').value.trim(),
                    email_type: document.getElementById('admTestEmailType').value,
                    lang: document.getElementById('admTestEmailLang').value,
                }),
            });
            const json = await res.json();
            if (out) {
                out.textContent = json.success
                    ? `Result: ${json.log.status} (${json.log.provider})`
                    : (json.error || 'Failed to send test email.');
            }
            loadEmails();
        });

        // Manual @HUMOcardbot paste ingest form
        document.getElementById('admHumoIngestForm')?.addEventListener('submit', async (e) => {
            e.preventDefault();
            const out = document.getElementById('admHumoIngestResult');
            const text = (document.getElementById('admHumoIngestText')?.value || '').trim();
            if (!text) return;
            const res = await fetch('/api/admin/p2p/humo-ingest', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ text }),
            });
            const json = await res.json();
            if (out) {
                if (!res.ok || !json.success) {
                    out.textContent = json.error || 'Could not parse message.';
                } else if (json.duplicate) {
                    out.textContent = 'Duplicate notification ignored (already logged).';
                } else if (json.matched) {
                    out.textContent = `Matched & activated intent ${json.intent?.intent_id}! Thank-you email queued.`;
                    document.getElementById('admHumoIngestText').value = '';
                } else {
                    out.textContent = `Logged unmatched deposit: ${Math.round(json.parsed?.amount_uzs || 0).toLocaleString().replace(/,/g, ' ')} UZS.`;
                }
            }
            loadPayments();
            loadUsers();
            loadOverview();
            loadEmails();
        });

        // Initial load
        refreshActiveTab();
    });
})();
