/* Watt-lanes — shared helpers: API calls, formatting, modals, toasts, theme, house colours, catalogue of kinds and metrics. */
(() => {
    'use strict';
    const WL = window.WL = window.WL || {};

    /* ── Language ────────────────────────────────────────────────────── */
    // WL.t(text, { n: 3 }): the English text given, in the person's language (WL.T, loaded from /i18n/<language>.js),
    // or as written when it has no translation; {name} takes the value given.
    WL.T = WL.T || {};
    WL.lang = WL.lang || 'en';
    WL.t = (text, values) => {
        let out = WL.T[text] ?? text;
        if (values) for (const [k, v] of Object.entries(values)) out = out.split(`{${k}}`).join(v);
        return out;
    };
    // Dates and numbers follow the language chosen, in the regional form of the browser when it is the same language (fr-BE…)
    WL.locale = (navigator.language || '').toLowerCase().startsWith(WL.lang) ? navigator.language : WL.lang;
    WL.setLanguage = async (language) => {
        await fetch('/api/auth/language', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ language: language || null }) });
        location.reload();
    };

    /* ── Theme ───────────────────────────────────────────────────────── */
    WL.theme = () => document.documentElement.getAttribute('data-theme') || 'light';
    WL.setTheme = (t) => {
        document.documentElement.setAttribute('data-theme', t);
        try { localStorage.setItem('wl-theme', t); } catch (e) { /* private mode */ }
        document.dispatchEvent(new CustomEvent('wl:themechange', { detail: { theme: t } }));
    };
    document.getElementById('theme-toggle')?.addEventListener('click', () => WL.setTheme(WL.theme() === 'dark' ? 'light' : 'dark'));

    /* ── User menu: change password, sign out ─────────────────────────── */
    // Permissions of the signed-in user (see permissions.py): global ones, and per house
    WL.can = (perm) => (WL.me?.permissions || []).includes(perm);
    WL.canHouse = (perm, houseId) => (WL.me?.all_houses || []).includes(perm) || (WL.me?.house_permissions?.[houseId] || []).includes(perm);
    WL.canAnyHouse = (perm) => (WL.me?.all_houses || []).includes(perm) || Object.values(WL.me?.house_permissions || {}).some(p => p.includes(perm));
    const userBtn = document.getElementById('user-btn');
    for (const [btnId, ddId] of [['user-btn', 'user-dropdown'], ['admin-btn', 'admin-dropdown']]) {
        const btn = document.getElementById(btnId), dd = document.getElementById(ddId);
        if (!btn) continue;
        btn.addEventListener('click', (e) => { e.stopPropagation(); document.querySelectorAll('.user-dropdown.open').forEach(x => { if (x !== dd) x.classList.remove('open'); }); dd.classList.toggle('open'); });
        document.addEventListener('click', () => dd.classList.remove('open'));
    }
    if (userBtn) {
        document.getElementById('logout-btn').addEventListener('click', async () => {
            await fetch('/api/auth/logout', { method: 'POST' });
            location.href = '/login';
        });
        document.getElementById('pw-btn').addEventListener('click', () => { document.getElementById('pw-form').reset(); WL.openModal('pw-modal'); });
        document.getElementById('pw-form').addEventListener('submit', async (e) => {
            e.preventDefault();
            try {
                await WL.api('POST', '/api/auth/password', WL.formData(e.target));
                WL.closeModal('pw-modal');
                WL.toast(WL.t('Password changed'));
            } catch (err) { WL.formError('pw-modal', err); }
        });
    }

    /* ── House colours: categorical palette, fixed order, indexed by house (colour follows the house) ── */
    const PALETTE = {
        light: ['#2a78d6', '#eb6834', '#1baf7a', '#eda100', '#e87ba4', '#008300', '#6250d6', '#e34948'],
        dark:  ['#3987e5', '#d95926', '#199e70', '#c98500', '#d55181', '#008300', '#9085e9', '#e66767'],
    };
    WL.seriesColor = (i) => { const p = PALETTE[WL.theme() === 'dark' ? 'dark' : 'light']; return p[i % p.length]; };
    WL.houseColorIndex = {};  // house id → palette index (the server ranks all houses by id), filled by WL.loadHouses()
    WL.houseColor = (houseId) => WL.seriesColor(WL.houseColorIndex[houseId] ?? 0);
    WL.houseDot = (houseId) => `<span class="house-dot" style="background:${WL.houseColor(houseId)}"></span>`;
    /* Fixed colours of the energy flows (the same on every chart). Checked for colour-blind separation per theme with
       the colours they share a chart with (EV charging is aqua: blue sat too close to the battery's violet). The phases
       wear the wire colours (L1 brown, L2 black, L3 grey): told apart by lightness, not hue. */
    WL.FLOW_COLORS = {
        light: { import: '#e34948', export: '#1baf7a', production: '#eda100', battery: '#6250d6', chargers: '#00b894', consumers: '#e87ba4', other: '#8a8f98', load: '#1f2937',
                 L1: '#8b5a2b', L2: '#1f2937', L3: '#7a7f87', price: '#2a78d6', limit: '#e34948' },
        dark:  { import: '#e8505a', export: '#199e70', production: '#b89400', battery: '#9887ef', chargers: '#00a888', consumers: '#d55181', other: '#9aa1ab', load: '#e5e7eb',
                 L1: '#c08a57', L2: '#e5e7eb', L3: '#9aa1ab', price: '#3987e5', limit: '#e8505a' },
    };
    WL.flowColor = (key) => WL.FLOW_COLORS[WL.theme() === 'dark' ? 'dark' : 'light'][key] || '#888';


    /* ── Charts (Apache ECharts): the same axes, grid, legend and tooltip everywhere, in the theme's colours ── */
    const cssVar = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
    const asList = (x) => x == null ? [] : Array.isArray(x) ? x : [x];
    WL.charts = {};
    // Draw (or redraw) the chart of element `id`. keepZoom: keep the range the person zoomed to (a refresh of the same view).
    WL.chart = (id, option, { keepZoom = false } = {}) => {
        const el = document.getElementById(id);
        let chart = WL.charts[id];
        if (!chart || chart.isDisposed()) {
            chart = WL.charts[id] = echarts.init(el, null, { renderer: 'canvas' });
            new ResizeObserver(() => chart.resize()).observe(el);
        }
        if (keepZoom) {
            const zoom = asList(chart.getOption()?.dataZoom)[0];
            if (zoom) asList(option.dataZoom).forEach(z => { z.start = zoom.start; z.end = zoom.end; });
        }
        chart.setOption(WL.chartStyle(option), { notMerge: true });
        return chart;
    };
    WL.chartStyle = (option) => {
        const text = cssVar('--text-secondary'), muted = cssVar('--text-muted'), line = cssVar('--border-color'), surface = cssVar('--bg-surface');
        const axis = (a) => Object.assign({
            axisLine: { lineStyle: { color: line } }, axisTick: { show: false },
            axisLabel: { color: muted, hideOverlap: true }, splitLine: { lineStyle: { color: line, width: 1, type: 'solid' } },
        }, a, { axisLabel: { color: muted, hideOverlap: true, ...(a.axisLabel || {}) } });
        const grid = { left: 8, right: 16, top: 36, bottom: 8, containLabel: true };
        const legend = { top: 0, left: 0, icon: 'roundRect', itemWidth: 14, itemHeight: 8, itemGap: 16, textStyle: { color: text }, inactiveColor: line };
        const out = { animation: false, backgroundColor: 'transparent', textStyle: { fontFamily: getComputedStyle(document.body).fontFamily, color: text }, ...option };
        out.grid = { ...grid, ...(option.grid || {}) };
        out.legend = option.legend === false ? { show: false } : { ...legend, ...(option.legend || {}) };
        out.tooltip = { ...tooltipBase(), ...(option.tooltip || {}) };
        out.xAxis = asList(option.xAxis).map(axis);
        out.yAxis = asList(option.yAxis).map(axis);
        out.dataZoom = asList(option.dataZoom).map(z => z.type !== 'slider' ? z : {
            height: 18, bottom: 6, borderColor: line, backgroundColor: 'transparent', fillerColor: cssVar('--accent-bg'),
            handleStyle: { color: surface, borderColor: muted }, moveHandleStyle: { color: line }, textStyle: { color: muted },
            dataBackground: { lineStyle: { color: line }, areaStyle: { color: line, opacity: 0.4 } },
            selectedDataBackground: { lineStyle: { color: muted }, areaStyle: { color: muted, opacity: 0.25 } },
            brushSelect: false, showDetail: false, ...z,
        });
        return out;
    };
    const tooltipBase = () => ({
        trigger: 'axis', confine: true, backgroundColor: cssVar('--bg-surface'), borderColor: cssVar('--border-color'), borderWidth: 1, padding: [8, 10],
        textStyle: { color: cssVar('--text-primary'), fontSize: 12 }, extraCssText: 'box-shadow: var(--shadow-dropdown); border-radius: 8px;',
        axisPointer: { type: 'line', lineStyle: { color: cssVar('--text-muted'), width: 1 }, shadowStyle: { color: cssVar('--accent-bg') } },
    });
    // Axis ticks of a power: clean round numbers (0 / 500 W / 2 kW / 2.5 kW)
    WL.axisWatt = (v) => v === 0 ? '0' : Math.abs(v) >= 1000 ? `${WL.num(v / 1000, v % 1000 ? 1 : 0)} kW` : `${WL.num(v)} W`;
    // A tooltip: a title, then one row per series: a short line of its colour, the value (strong), its name
    WL.tooltip = (title, rows) => `<div style="font-weight:600;margin-bottom:4px">${WL.esc(title)}</div>` + rows.map(r =>
        `<div style="display:flex;align-items:center;gap:8px;line-height:1.7"><span style="display:inline-block;width:12px;height:${r.bar ? 8 : 2}px;border-radius:2px;background:${r.color}"></span>` +
        `<strong style="min-width:64px">${WL.esc(r.value)}</strong><span style="color:${cssVar('--text-secondary')}">${WL.esc(r.name)}</span></div>`).join('');

    /* ── API ─────────────────────────────────────────────────────────── */
    WL.api = async (method, url, body) => {
        const opts = { method, headers: {} };
        if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
        const r = await fetch(url, opts);
        if (r.status === 401 && !url.startsWith('/api/auth/')) { location.href = `/login?next=${encodeURIComponent(location.pathname + location.search)}`; throw new Error(WL.t('Signed out')); }
        if (r.status === 204) return null;
        const data = await r.json().catch(() => null);
        if (!r.ok) {
            let msg = `${r.status} ${r.statusText}`;
            if (data && typeof data.detail === 'string') msg = data.detail;
            else if (data && Array.isArray(data.detail)) msg = data.detail.map(d => `${(d.loc || []).filter(x => x !== 'body').join('.') || 'form'}: ${d.msg.replace(/^Value error, /, '')}`).join('\n');
            throw new Error(msg);
        }
        return data;
    };
    WL.ago = (iso) => {
        if (!iso) return '';
        const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
        return s < 90 ? WL.t('just now') : s < 5400 ? WL.t('{n} min ago', { n: Math.round(s / 60) }) : s < 129600 ? WL.t('{n} h ago', { n: Math.round(s / 3600) }) : WL.date(iso.slice(0, 10));
    };

    /* <option>s of houses or devices: the active ones, then the inactive ones under "Inactive" (old ones stay reachable
       for their history without being in the way). opts.only: keep just these inactive ids (e.g. the current value). */
    WL.activeOptions = (list, label = (x) => WL.esc(x.name), opts = {}) => {
        const option = (x) => `<option value="${x.id}">${label(x)}</option>`;
        const inactive = list.filter(x => !x.active && (!opts.only || opts.only.includes(x.id)));
        return list.filter(x => x.active).map(option).join('') + (inactive.length ? `<optgroup label="${WL.t('Inactive')}">${inactive.map(option).join('')}</optgroup>` : '');
    };
    /* "Show inactive (N)" button of a list page: hidden by default; returns the rows to show */
    WL.inactiveToggle = (btn, list, state) => {
        const n = list.filter(x => !x.active).length;
        const all = state.show || n === list.length;  // nothing but inactive ones: show them
        btn.style.display = n && n < list.length ? '' : 'none';
        btn.textContent = state.show ? WL.t('Hide inactive ({n})', { n }) : WL.t('Show inactive ({n})', { n });
        return all ? list : list.filter(x => x.active);
    };

    /* Groups (who shares houses). WL.canAdd('houses:manage'): administrators, and the managers of a group */
    WL.canAdd = (perm) => WL.can(perm) || !!WL.me?.manages_group;
    WL.loadGroups = async () => { WL.groups = await WL.api('GET', '/api/groups'); return WL.groups; };
    /* The "Group" field of a form: only for who may choose (the given permission) among several groups */
    WL.groupField = (form, perm, current) => {
        const field = form.querySelector('[data-group-field]');
        if (!field) return;
        const choose = WL.can(perm) && (WL.groups || []).length > 1;
        field.style.display = choose ? '' : 'none';
        form.group_id.innerHTML = (WL.groups || []).map(g => `<option value="${g.id}">${WL.esc(g.name)}</option>`).join('');
        form.group_id.value = String(current ?? WL.me.group_id ?? '');
        form.group_id.disabled = !choose;  // not sent: the server keeps the group, or uses yours
    };

    WL.loadHouses = async () => {
        const houses = await WL.api('GET', '/api/houses');
        houses.forEach(h => { WL.houseColorIndex[h.id] = h.color_index; });
        WL.houses = houses;
        return houses;
    };
    /* The vocabulary of the forms: grid types, kinds of devices, metrics (GET /api/catalogue), translated */
    WL.loadCatalogue = async () => {
        if (WL.catalogue) return WL.catalogue;
        const c = await WL.api('GET', '/api/catalogue');
        c.kind = Object.fromEntries(c.kinds.map(k => [k.code, k]));
        c.metric = Object.fromEntries(c.metrics.map(m => [m.code, m]));
        WL.catalogue = c;
        return c;
    };
    WL.kindLabel = (kind) => WL.t(WL.catalogue?.kind?.[kind]?.label || kind);
    WL.kindIcon = (kind) => WL.catalogue?.kind?.[kind]?.icon || '•';
    WL.metricLabel = (metric) => WL.t(WL.catalogue?.metric?.[metric]?.label || metric);

    /* ── Formatting ──────────────────────────────────────────────────── */
    WL.esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const nf = (d) => new Intl.NumberFormat(WL.locale, { minimumFractionDigits: d, maximumFractionDigits: d });
    WL.num = (v, d = 0) => (v === null || v === undefined || v === '') ? '—' : nf(d).format(v);
    // Up to 3 decimals, without trailing zeros (12.5 kWh, 30.125 kWh)
    WL.kwh = (v) => v == null ? '—' : `${new Intl.NumberFormat(WL.locale, { maximumFractionDigits: 3 }).format(v)} kWh`;
    // A power in W: "350 W", "4.2 kW", "12 kW"
    WL.watt = (w, signed = false) => {
        if (w == null || Number.isNaN(w)) return '—';
        const a = Math.abs(w), sign = signed && w > 0 ? '+' : (w < 0 ? '−' : '');
        return a < 1000 ? `${sign}${WL.num(a)} W` : `${sign}${WL.num(a / 1000, a < 10000 ? 2 : 1)} kW`;
    };
    // An energy in Wh, shown in kWh (or MWh above 10 000 kWh)
    WL.wh = (wh) => {
        if (wh == null || Number.isNaN(wh)) return '—';
        const k = wh / 1000;
        return Math.abs(k) >= 10000 ? `${WL.num(k / 1000, 2)} MWh` : `${WL.num(k, Math.abs(k) < 10 ? 2 : 1)} kWh`;
    };
    WL.pct = (x, d = 0) => x == null ? '—' : `${WL.num(x * 100, d)} %`;
    WL.money = (v, d = 2) => {
        if (v == null) return '—';
        try { return new Intl.NumberFormat(WL.locale, { style: 'currency', currency: WL.currency || 'EUR', minimumFractionDigits: d, maximumFractionDigits: d }).format(v); }
        catch (e) { return `${WL.num(v, d)} ${WL.currency}`; }
    };
    WL.date = (iso) => iso ? new Date(iso + 'T00:00:00').toLocaleDateString(WL.locale, { year: 'numeric', month: 'short', day: 'numeric' }) : '—';
    WL.dateTime = (iso) => iso ? new Date(iso).toLocaleString(WL.locale, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '—';
    WL.today = () => { const d = new Date(); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };

    /* ── Toasts & modals ─────────────────────────────────────────────── */
    WL.toast = (msg, isErr = false) => {
        const el = document.createElement('div');
        el.className = 'toast' + (isErr ? ' err' : '');
        el.textContent = msg;
        document.getElementById('toast').appendChild(el);
        setTimeout(() => el.remove(), isErr ? 6000 : 3000);
    };
    WL.openModal = (id) => {
        const m = document.getElementById(id);
        m.classList.add('open');
        m.querySelector('.form-error')?.style.setProperty('display', 'none');
        setTimeout(() => m.querySelector('[autofocus], input:not([type=hidden]), select')?.focus(), 30);
    };
    WL.closeModal = (id) => document.getElementById(id).classList.remove('open');
    WL.formError = (modalId, err) => {
        const box = document.querySelector(`#${modalId} .form-error`);
        if (!box) { WL.toast(err.message || String(err), true); return; }
        box.textContent = err.message || String(err);
        box.style.display = 'block';
        box.style.whiteSpace = 'pre-line';
    };
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') document.querySelectorAll('.modal.open').forEach(m => m.classList.remove('open')); });
    document.addEventListener('click', (e) => {
        if (e.target.classList?.contains('modal')) e.target.classList.remove('open');
        const closer = e.target.closest?.('[data-close]');
        if (closer) closer.closest('.modal').classList.remove('open');
    });

    /* Read / fill a form whose inputs carry name="field" */
    WL.formData = (form) => {
        const out = {};
        form.querySelectorAll('[name]').forEach(el => {
            if (el.type === 'checkbox') out[el.name] = el.checked;
            else if (el.type === 'number') out[el.name] = el.value === '' ? null : Number(el.value);
            else out[el.name] = el.value === '' ? null : el.value;
        });
        return out;
    };
    WL.fillForm = (form, data) => {
        form.querySelectorAll('[name]').forEach(el => {
            const v = data[el.name];
            if (el.type === 'checkbox') el.checked = !!v;
            else if (el.type === 'time') el.value = v ? String(v).slice(0, 5) : '';
            else el.value = v ?? '';
        });
    };

})();
