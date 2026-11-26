// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// The page of one instance (overview, category filter, lists, logs, internet use) and the
// dialogs that belong to the filter: apply to other instances, filter per school, own lists.

import {h, icon, spinner, dialog, toast, textInput, checkbox, select, field, button, label, alert} from './dom.js';
import {BASE} from './api.js';
import * as F from './fmt.js';
import {S, api, enc, render, errorText, fail, fieldErrors, yesNo, schoolOrder, copy, confirmBox, menu} from './manage-core.js';
import {
    setRoute, loadServer, loadActivity, stateClass, stateText, problemText, action, editInstance, saveRetention,
    askEnable, askDisable, activityProblem, QUARANTINE_TEXT,
} from './manage.js';

export const TABS = ['status', 'filter', 'blocklist', 'allowlist', 'noauth', 'logs', 'access', 'activity'];
const DAY_IDS = ['mo', 'tu', 'we', 'th', 'fr', 'sa', 'su'];
const DAY_NAMES = {mo: 'Mo', tu: 'Di', we: 'Mi', th: 'Do', fr: 'Fr', sa: 'Sa', su: 'So'};
const NO_SAFESEARCH = {google: false, youtube: 'off', bing: false, duckduckgo: false, ecosia: false, brave: false};

function base(d) {
    return '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name);
}

// ------------------------------------------------------------------ open / close / tabs
export function filterDirty() {
    const d = S.detail;
    return !!(d && d.tab === 'filter' && d.filter && d.filter.dirty);
}

async function confirmDiscard() {
    if (!filterDirty()) {
        return true;
    }
    if (await confirmBox('Ungespeicherte Filteränderungen verwerfen?', 'Verwerfen')) {
        S.detail.filter.dirty = false;
        return true;
    }
    return false;
}

export function openDetail(conn, inst, tab, fromRoute) {
    S.detail = {conn, inst, tab: tab || 'status', logQuery: {tail: 200, grep: ''}, newDomain: ''};
    const server = S.servers[conn.name] || {};
    if (server.activity) {
        S.detail.activity = (server.activity.instances || []).find((a) => a.name === inst.name) || null;
        S.detail.activityTz = server.activity.timezone;
    }
    if (!fromRoute) {
        setRoute({conn: conn.name, name: inst.name, tab: S.detail.tab});
    }
    loadTab(S.detail.tab);
    window.scrollTo(0, 0);
}

async function showTab(tab) {
    if (!S.detail || tab === S.detail.tab) {
        return;
    }
    if (await confirmDiscard()) {
        setRoute({conn: S.detail.conn.name, name: S.detail.inst.name, tab}, true);
        loadTab(tab);
    }
}

async function closeDetail() {
    if (await confirmDiscard()) {
        S.detail = null;
        setRoute({});
        render();
    }
}

export async function loadTab(tab) {
    const d = S.detail;
    d.tab = tab;
    d.error = null;
    d.data = null;
    d.loading = true;
    render();
    try {
        if (tab === 'filter') {
            const view = await api('GET', base(d) + '/filter');
            const catalog = await loadCatalog(d.conn.name);
            d.filter = filterForm(view, catalog);
        } else if (tab === 'activity') {
            loadActivity(d.conn.name);
        } else if (tab === 'status') {
            d.data = await api('GET', base(d) + '/status');
        } else if (tab === 'logs' || tab === 'access') {
            d.data = await api('GET', base(d) + (tab === 'logs' ? '/logs' : '/logs/access'),
                {query: {tail: d.logQuery.tail, grep: d.logQuery.grep || null}});
        } else {
            d.data = await api('GET', base(d) + '/' + tab);
        }
    } catch (err) {
        d.error = errorText(err);
    }
    if (S.detail === d) {
        d.loading = false;
    }
    render();
}

// ------------------------------------------------------------------ lists
async function addDomain() {
    const d = S.detail;
    d.error = null;
    if (!(d.newDomain || '').trim()) {
        return;
    }
    try {
        d.data = await api('POST', base(d) + '/' + d.tab, {body: {domain: d.newDomain}});
        d.newDomain = '';
        d.dirty = true;
        await reloadList();  // applied at once, no second step
    } catch (err) {
        d.error = errorText(err) + ' Bitte eine Domain wie example.org eingeben.';
        render();
    }
}

async function removeDomain(domain) {
    const d = S.detail;
    try {
        d.data = await api('DELETE', base(d) + '/' + d.tab + '/' + enc(domain), {body: {}});
        d.dirty = true;
        await reloadList();
    } catch (err) {
        d.error = errorText(err);
        render();
    }
}

async function reloadList() {
    const d = S.detail;
    try {
        const data = await api('POST', base(d) + '/' + d.tab + '/reload', {body: {}});
        d.dirty = false;
        const notices = (data && data.notices) || [];
        toast('Der Proxy hat seine Listen neu eingelesen.' + (notices.length ? ' ' + notices.join(' ') : ''), 'success');
    } catch (err) {
        d.error = errorText(err);
    }
    render();
}

// ------------------------------------------------------------------ catalog (ADR-022)
export async function loadCatalog(connName) {
    const info = await api('GET', '/' + enc(connName) + '/catalog');
    info.byId = {};
    (info.categories || []).forEach((c) => {
        c.variantById = {};
        (c.variants || []).forEach((v) => { c.variantById[v.id] = v; });
        c.defaultVariant = (c.variants || []).find((v) => v.default) || null;
        info.byId[c.id] = c;
    });
    info.grouped = (info.groups || []).map((g) => ({group: g, categories: (info.categories || []).filter((c) => c.group === g.id)}))
        .filter((g) => g.categories.length);
    S.catalogs[connName] = info;
    return info;
}

async function refreshCatalog() {
    const d = S.detail;
    try {
        const info = await loadCatalog(d.conn.name);
        if (d.filter) {
            d.filter.catalog = info;
        }
        render();
    } catch (err) {
        fail(err);
    }
}

async function catalogUpdate(connName) {
    try {
        await api('POST', '/' + enc(connName) + '/catalog/update', {body: {}});
        toast('Katalog-Aktualisierung gestartet; sie dauert etwa eine Minute. Danach den Katalogstatus neu laden.', 'success');
        const info = S.catalogs[connName];
        if (info) {
            info.building = true;
        }
        render();
    } catch (err) {
        fail(err);
    }
}

function suggestedProfile(inst) {
    const role = String((inst && inst.role) || '').toLowerCase();
    if (/grundschul|primary/.test(role)) {
        return 'primary';
    }
    if (/student|schueler|schuler|pupil/.test(role)) {
        return 'students';
    }
    if (/teacher|lehrer/.test(role)) {
        return 'teachers';
    }
    if (/staff|verwaltung|admin|mitarbeit/.test(role)) {
        return 'staff';
    }
    if (/guest|gast/.test(role)) {
        return 'guests';
    }
    return null;
}

function scheduleForm(schedules) {
    const out = {};
    Object.keys(schedules || {}).forEach((c) => {
        out[c] = schedules[c].map((w) => {
            const days = {};
            (w.days || []).forEach((day) => { days[day] = true; });
            return {days, start: w.start, end: w.end};
        });
    });
    return out;
}

function withDefaults(catalog, chosen) {
    const out = {};
    ((catalog && catalog.categories) || []).forEach((c) => {
        if (c.defaultVariant) {
            out[c.id] = c.defaultVariant.id;
        }
    });
    Object.keys(chosen || {}).forEach((k) => { out[k] = chosen[k]; });
    return out;
}

function filterForm(view, catalog) {
    const settings = view.settings || {categories: [], variants: {}, schedules: {}, safesearch: NO_SAFESEARCH};
    const checked = {};
    (settings.categories || []).forEach((c) => { checked[c] = true; });
    const open = {};
    // only groups with an active category start open (an empty filter: youth protection)
    const anyOn = Object.keys(checked).some((k) => checked[k]);
    ((catalog && catalog.grouped) || []).forEach((g) => {
        open[g.group.id] = anyOn ? g.categories.some((c) => checked[c.id]) : g.group.id === 'youth';
    });
    return {
        view, catalog, checked,
        variants: withDefaults(catalog, settings.variants),
        schedules: scheduleForm(settings.schedules),
        safesearch: copy(settings.safesearch || NO_SAFESEARCH),
        ui: {query: '', open, info: {}},
        preview: null,
        lookup: {domain: '', result: null},
        stats: null,
        dirty: false,
    };
}

// The settings the form describes, in the API's shape (categories in catalog order).
export function filterBody(f) {
    const cats = ((f.catalog && f.catalog.categories) || []).map((c) => c.id).filter((id) => f.checked[id]);
    const schedules = {};
    const variants = {};
    cats.forEach((id) => {
        const windows = (f.schedules[id] || []).map((w) => ({days: DAY_IDS.filter((day) => w.days[day]), start: w.start, end: w.end}));
        if (windows.length) {
            schedules[id] = windows;
        }
    });
    Object.keys(f.variants || {}).forEach((id) => {
        const cat = f.catalog && f.catalog.byId[id];
        if (cat && cat.variantById[f.variants[id]] && !cat.variantById[f.variants[id]].default) {
            variants[id] = f.variants[id];
        }
    });
    return {categories: cats, variants, schedules, safesearch: copy(f.safesearch)};
}

function catMatches(f, c) {
    const q = String((f && f.ui.query) || '').toLowerCase().trim();
    if (!q) {
        return true;
    }
    const text = [c.id, c.label, c.description, (c.examples || []).join(' ')];
    (c.variants || []).forEach((v) => {
        text.push(v.label);
        (v.sources || []).forEach((s) => text.push(s.name));
    });
    return text.join(' ').toLowerCase().indexOf(q) >= 0;
}

function scheduleZone(f) {
    return (f && ((f.view && f.view.timezone) || (f.catalog && f.catalog.timezone))) || 'Europe/Berlin';
}

function catState(f, c) {
    if (!c || !f || !f.checked[c.id]) {
        return 'off';
    }
    return ((f.schedules || {})[c.id] || []).length ? 'scheduled' : 'on';
}
const CAT_STATE = {on: ['an', 'success'], off: ['aus', 'default'], scheduled: ['zeitgesteuert', 'info']};

function variantOf(f, c) {
    if (!c) {
        return null;
    }
    return (f && c.variantById[(f.variants || {})[c.id]]) || c.defaultVariant;
}

function profileDiff(f, profile) {
    const now = filterBody(f);
    const target = profile.categories || [];
    const labels = (f.catalog && f.catalog.byId) || {};
    const lab = (id) => (labels[id] && labels[id].label) || id;
    const safeNow = now.safesearch || {};
    const safeNew = profile.safesearch || {};
    return {
        on: target.filter((c) => now.categories.indexOf(c) < 0).map(lab),
        off: now.categories.filter((c) => target.indexOf(c) < 0).map(lab),
        variants: Object.keys(now.variants).filter((c) => target.indexOf(c) >= 0).map(lab),
        schedules: Object.keys(now.schedules).map(lab),
        safesearch: Object.keys(safeNew).filter((k) => safeNow[k] !== safeNew[k]).map((k) => ({key: k, from: safeNow[k], to: safeNew[k]})),
    };
}

function previewProfile(id) {
    const f = S.detail.filter;
    const profile = ((f.catalog && f.catalog.profiles) || {})[id];
    if (profile) {
        f.preview = {id, profile, diff: profileDiff(f, profile)};
    }
}

function applyPreview() {
    const f = S.detail.filter;
    const profile = f.preview.profile;
    f.checked = {};
    (profile.categories || []).forEach((c) => { f.checked[c] = true; });
    f.variants = withDefaults(f.catalog, profile.variants);
    f.schedules = {};
    f.safesearch = copy(profile.safesearch || NO_SAFESEARCH);
    f.preview = null;
    f.dirty = true;
    render();
}

export function safesearchOn(s) {
    return !!(s && (s.google || (s.youtube && s.youtube !== 'off') || s.bing || s.duckduckgo));
}

export function safesearchOnInst(inst) {
    const ss = (((inst && inst.state) || {}).filter || {}).safesearch || {};
    return Object.keys(ss).some((k) => ss[k] && ss[k] !== 'off');
}

// SafeSearch on: "search engines without SafeSearch" is pre-selected (decision 6).
function safesearchChanged() {
    const f = S.detail.filter;
    f.dirty = true;
    if (safesearchOn(f.safesearch) && !f.checked.nosafesearch) {
        f.checked.nosafesearch = true;
        toast('Suchmaschinen ohne SafeSearch werden jetzt ebenfalls gesperrt (empfohlen). Kategorie abwählen, wenn das nicht gewünscht ist.', 'warning');
    }
    render();
}

function addWindow(catId) {
    const f = S.detail.filter;
    f.schedules[catId] = (f.schedules[catId] || []).concat([{days: {mo: true, tu: true, we: true, th: true, fr: true}, start: '07:45', end: '13:15'}]);
    f.dirty = true;
    render();
}

function removeWindow(catId, index) {
    const f = S.detail.filter;
    f.schedules[catId].splice(index, 1);
    f.dirty = true;
    render();
}

function applyResult(data) {
    if (data.applied) {
        toast('Filter gespeichert und auf dem Proxy aktiv.', 'success');
    } else if (data.reason === 'not_running') {
        toast('Filter gespeichert. Die Instanz läuft nicht: er wirkt, sobald sie startet.', 'warning');
    } else if (data.reason === 'image') {
        toast('Filter gespeichert, aber diese Instanz läuft mit einem Image ohne Kategorienfilter: er wirkt erst nach „Image aktualisieren“.', 'warning');
    }
    if ((data.missing_sources || []).length) {
        toast('Einige gewählte Listen sind noch nicht im Katalog; sie werden geladen (etwa zwei Minuten): ' + data.missing_sources.join(', '), 'warning');
    }
}

async function saveFilter() {
    const d = S.detail;
    const f = d.filter;
    d.error = null;
    f.busy = true;
    render();
    try {
        const data = await api('PUT', base(d) + '/filter', {body: filterBody(f)});
        f.busy = false;
        applyResult(data || {});
        const ui = f.ui;
        d.filter = filterForm(data, f.catalog);
        d.filter.ui = ui;
        loadServer(d.conn.name);
    } catch (err) {
        f.busy = false;
        d.error = errorText(err);
    }
    render();
}

async function lookupDomain() {
    const d = S.detail;
    const f = d.filter;
    f.lookup.result = null;
    f.lookup.error = null;
    if (!String(f.lookup.domain || '').trim()) {
        render();
        return;
    }
    try {
        f.lookup.result = await api('GET', base(d) + '/filter/lookup', {query: {domain: String(f.lookup.domain).trim()}});
    } catch (err) {
        f.lookup.error = errorText(err);
    }
    render();
}

function ruleText(rule) {
    return {
        exception: 'erlaubt: Ausnahme dieser Instanz',
        protected: 'erlaubt: auf der Schutzliste (nie durch eine Kategorie gesperrt)',
        category: 'gesperrt: Filterkategorie',
        catalog_unavailable: 'gesperrt: der Katalog fehlt oder ist defekt und eine Jugendschutz-Kategorie ist aktiv (fail-closed)',
        blocklist: 'gesperrt: eigene Sperrliste dieser Instanz',
        none: 'nicht durch den Filter gesperrt',
    }[rule] || rule;
}

async function loadStats(days) {
    const d = S.detail;
    const f = d.filter;
    try {
        const data = await api('GET', base(d) + '/filter/stats', {query: {days: days || 30}});
        const total = data.total || {};
        const labels = (f.catalog && f.catalog.byId) || {};
        let max = 0;
        Object.keys(total).forEach((k) => { max = Math.max(max, total[k]); });
        f.stats = {
            days: data.days || [],
            bars: Object.keys(total).sort((a, b) => total[b] - total[a]).map((k) => ({
                id: k, label: (labels[k] && labels[k].label) || ruleText(k), count: total[k], width: max ? Math.round(100 * total[k] / max) : 0,
            })),
        };
    } catch (err) {
        d.error = errorText(err);
    }
    render();
}

function variantLabels(f, row) {
    const cat = f.catalog && f.catalog.byId[row.category];
    return (row.variants || []).map((v) => (cat && cat.variantById[v] && cat.variantById[v].label) || v).join(', ');
}

export function filterProblemText(problem) {
    return {
        catalog_missing_fail_closed: 'Kein Katalog: Anfragen werden abgelehnt (Jugendschutz sperrt im Fehlerfall). Katalog aktualisieren.',
        catalog_missing: 'Kein Katalog: die Kategorien wirken noch nicht. Katalog aktualisieren.',
        catalog_old: 'Der Katalog ist älter als 7 Tage: nächtliche Aktualisierung prüfen.',
        safesearch_unresolved: 'SafeSearch ist an, aber die SafeSearch-Adresse einer Suchmaschine ist unbekannt: diese Suchmaschine ist gesperrt, bis die Adresse aufgelöst werden kann.',
        image_without_filter: 'Filter konfiguriert, aber das Image der Instanz kann nicht filtern: nach Kategorien wird nichts gesperrt. Image aktualisieren (Container-Aktionen → Image aktualisieren).',
        catalog_lists_old: 'Einige Listen konnten seit mehr als 7 Tagen nicht aktualisiert werden; der letzte gute Stand ist in Gebrauch. Siehe Katalogstatus.',
        broken: 'filter.json auf dem Proxy-Host ist beschädigt: Anfragen werden abgelehnt. Filter erneut speichern.',
    }[problem] || problem;
}

function catalogLabel(catalog) {
    if (!catalog) {
        return null;
    }
    const kind = catalog.available ? (catalog.old ? 'warning' : 'success') : 'danger';
    const text = catalog.available ?
        'Katalog: ' + F.timeText(catalog.checked || catalog.built, catalog.timezone) + ', ' + F.int(catalog.domains) + ' Domains' :
        'Katalog: nicht verfügbar' + (catalog.error ? ': ' + catalog.error : '');
    return label(text, kind, {test: 'label-catalog'});
}

// ------------------------------------------------------------------ filter tab
function filterTab() {
    const d = S.detail;
    const f = d.filter;
    const cat = f.catalog || {};
    const summary = (f.view && f.view.summary) || {};
    const profiles = cat.profiles || {};
    const suggested = suggestedProfile(d.inst);
    const zone = scheduleZone(f);
    const out = [];
    if (!(f.view && f.view.configured)) {
        out.push(alert('info', h('strong', {}, 'Filter noch nicht eingerichtet. '), 'Diese Instanz sperrt nur ihre eigene Sperrliste. Vorlage anwenden, prüfen und speichern.'));
    }
    if (summary.problem) {
        out.push(alert('danger', filterProblemText(summary.problem), summary.problem_detail ? h('small', {}, ' (' + summary.problem_detail + ')') : null));
    }
    out.push(h('div', {class: 'toolbar'},
        catalogLabel(cat),
        cat.building ? label('Aktualisierung läuft', 'info') : null,
        cat.last_run && cat.last_run.state === 'failed' ? h('span', {class: 'text-danger'}, 'Letzte Aktualisierung fehlgeschlagen: ' + (cat.last_run.error || '')) : null,
        h('div', {class: 'toolbar-right'},
            button('btn-catalog-refresh', 'Katalogstatus neu laden', refreshCatalog, {small: true, icon: 'sync'}),
            button('btn-catalog-update', 'Katalog jetzt aktualisieren', () => catalogUpdate(d.conn.name), {small: true, icon: 'download', disabled: !!cat.building}),
            button('btn-own-open', 'Eigene Listen', () => openOwn(d.conn), {small: true, icon: 'list'}))));
    if ((cat.problems || []).length) {
        out.push(h('div', {class: 'small'}, cat.problems.map((p) => h('div', {class: p.old ? 'text-danger' : 'text-warning'},
            icon('warn'), ' ' + p.name + ': ' + (p.state === 'stale' ? 'letzter guter Stand in Gebrauch' : 'nicht im Katalog') +
            ' (seit ' + F.timeText(p.since, cat.timezone) + ') – ' + (p.error || '')))));
    }
    if (f.preview) {
        const df = f.preview.diff;
        const none = !df.on.length && !df.off.length && !df.variants.length && !df.schedules.length && !df.safesearch.length;
        out.push(h('div', {class: 'panel panel-info', test: 'panel-preview'},
            h('div', {class: 'panel-heading'}, h('strong', {}, 'Vorschau der Vorlage „' + f.preview.profile.label + '“'), ' – ' + (f.preview.profile.description || '')),
            h('div', {class: 'panel-body'},
                df.on.length ? h('p', {}, label('wird eingeschaltet', 'success'), ' ' + df.on.join(', ')) : null,
                df.off.length ? h('p', {}, label('wird abgeschaltet', 'default'), ' ' + df.off.join(', ')) : null,
                df.variants.length ? h('p', {}, label('zurück auf die empfohlenen Listen', 'warning'), ' ' + df.variants.join(', ')) : null,
                df.schedules.length ? h('p', {}, label('Zeitfenster entfallen', 'warning'), ' ' + df.schedules.join(', ')) : null,
                df.safesearch.length ? h('p', {}, label('SafeSearch', 'info'), ' ' + df.safesearch.map((x) => x.key + ': ' + x.from + ' → ' + x.to).join(', ')) : null,
                none ? h('p', {}, 'Keine Änderungen: die Einstellungen entsprechen schon der Vorlage.') : null,
                button('btn-preview-apply', 'Vorlage übernehmen (danach speichern)', applyPreview, {kind: 'primary', small: true, icon: 'check'}), ' ',
                button('btn-preview-cancel', 'Abbrechen', () => { f.preview = null; render(); }, {kind: 'flat', small: true}))));
    }
    out.push(h('div', {class: 'toolbar'},
        h('span', {class: 'input-icon'}, icon('search'),
            textInput('in-filter-search', f.ui, 'query', {placeholder: 'Kategorien, Quellen, Beispiel-Domains suchen', onInput: render, class: 'input-wide'})),
        menu('menu-template', [icon('magic'), ' Vorlage'], Object.keys(profiles).map((id) =>
            ['menu-template-' + id, profiles[id].label + (suggested === id ? ' (empfohlen)' : ''), () => previewProfile(id), {title: profiles[id].description}])),
        button('btn-filter-fold', '', () => {
            ((f.catalog && f.catalog.grouped) || []).forEach((g) => { f.ui.open[g.group.id] = false; });
            render();
        }, {icon: 'down', title: 'Alle Gruppen zuklappen'}),
        button('btn-filter-save-top', 'Filter speichern', saveFilter, {kind: 'primary', icon: 'save', disabled: !!f.busy})));
    out.push(h('p', {class: 'small muted'}, 'Zeitfenster in ' + zone + '. Details einer Kategorie (Beschreibung, Beispiele, Quellen und Lizenzen): ', icon('info')));

    // categories by group: collapsible, counters, all on/off; a scroll area of its own
    out.push(h('div', {class: 'scroll-area', attrs: {'data-keep-scroll': 'filter-groups'}, test: 'filter-groups'},
        (cat.grouped || []).filter((g) => g.categories.some((c) => catMatches(f, c))).map((g) => {
            const open = !!(f.ui.query || f.ui.open[g.group.id]);
            const active = g.categories.filter((c) => f.checked[c.id]).length;
            return h('div', {class: 'panel panel-compact', test: 'group-' + g.group.id},
                h('div', {class: 'panel-heading clickable', test: 'group-toggle-' + g.group.id,
                    on: {click: () => { f.ui.open[g.group.id] = !f.ui.open[g.group.id]; render(); }}},
                h('div', {class: 'heading-main'}, icon(open ? 'down' : 'right'), ' ', h('strong', {}, g.group.label), ' ',
                    h('span', {class: 'badge'}, active + ' / ' + g.categories.length)),
                h('span', {on: {click: (e) => e.stopPropagation()}},
                    button('btn-group-on-' + g.group.id, 'alle an', () => {
                        g.categories.filter((c) => catMatches(f, c)).forEach((c) => { f.checked[c.id] = true; });
                        f.dirty = true;
                        render();
                    }, {small: true}), ' ',
                    button('btn-group-off-' + g.group.id, 'alle aus', () => {
                        g.categories.filter((c) => catMatches(f, c)).forEach((c) => { f.checked[c.id] = false; });
                        f.dirty = true;
                        render();
                    }, {small: true}))),
                open ? h('div', {class: 'panel-body'},
                    g.group.description ? h('p', {class: 'muted small'}, g.group.description) : null,
                    g.categories.filter((c) => catMatches(f, c)).map((c) => categoryRow(f, c, zone))) : null);
        })));

    const ss = f.safesearch;
    out.push(h('h3', {}, 'SafeSearch'));
    out.push(h('div', {class: 'toolbar'},
        checkbox('chk-ss-google', ss, 'google', 'Google-Suche', safesearchChanged),
        h('label', {}, 'YouTube'),
        select('sel-ss-youtube', ss, 'youtube', [['off', 'aus'], ['moderate', 'eingeschränkt (moderat)'], ['strict', 'eingeschränkt (streng)']], safesearchChanged),
        checkbox('chk-ss-bing', ss, 'bing', 'Bing', safesearchChanged),
        checkbox('chk-ss-duckduckgo', ss, 'duckduckgo', 'DuckDuckGo', safesearchChanged),
        checkbox('chk-ss-ecosia', ss, 'ecosia', 'Ecosia', safesearchChanged),
        checkbox('chk-ss-brave', ss, 'brave', 'Brave Search', safesearchChanged)));
    out.push(h('p', {class: 'muted small'}, 'Der Proxy verbindet zur SafeSearch-Adresse des Dienstes; das Zertifikat bleibt gültig, nichts wird entschlüsselt. Suchmaschinen, bei denen sich SafeSearch nicht erzwingen lässt, stehen in der Kategorie „Suchmaschinen ohne SafeSearch“.'));
    out.push(h('div', {class: 'toolbar sticky-save'},
        f.dirty ? label('Geändert: zum Übernehmen speichern', 'warning', {test: 'label-filter-dirty'}) : null,
        button('btn-filter-save', 'Filter speichern', saveFilter, {kind: 'primary', icon: 'save', disabled: !!f.busy}),
        button('btn-bulk-open', 'Auf weitere Instanzen anwenden', openBulk, {icon: 'copy'}),
        spinner(!!f.busy),
        h('small', {class: 'muted'}, 'Ausnahmen: Reiter „Ausnahmen“. Sperrseite nur bei HTTP; bei HTTPS erscheint eine Zertifikatswarnung.')));

    out.push(h('h3', {}, 'Warum ist eine Seite gesperrt?'));
    out.push(h('div', {class: 'toolbar'},
        textInput('in-lookup-domain', f.lookup, 'domain', {placeholder: 'z. B. example.org', onEnter: lookupDomain, class: 'input-wide'}),
        button('btn-lookup', 'Prüfen', lookupDomain, {icon: 'search'})));
    if (f.lookup.error) {
        out.push(alert('danger', f.lookup.error));
    }
    const r = f.lookup.result;
    if (r) {
        out.push(h('table', {class: 'table', test: 'table-lookup'},
            h('tr', {}, h('th', {class: 'w30'}, 'Ergebnis'), h('td', {}, label(ruleText(r.rule), r.blocked ? 'danger' : 'success'), ' ', h('strong', {}, r.category_label || ''))),
            r.entry ? h('tr', {}, h('th', {}, 'Passender Eintrag'), h('td', {}, h('code', {}, r.entry))) : null,
            (r.listed_in || []).length ? h('tr', {}, h('th', {}, 'Gelistet in Kategorien'), h('td', {}, r.listed_in.map((l) =>
                l.label + (!l.active ? ' (nicht aktiv)' : '') + (l.active && !l.in_variant ? ' (nur gelistet in ' + variantLabels(f, l) + ', nicht aktiv)' : '')).join(', '))) : null,
            (r.sources || []).length ? h('tr', {}, h('th', {}, 'Quellen'), h('td', {}, r.sources.map((s) => s.name + ' (' + s.license + ')').join(', '))) : null));
    }

    out.push(h('h3', {}, 'Statistik ', h('small', {class: 'muted'}, 'gefilterte Anfragen je Kategorie, ohne Benutzer oder Adressen')));
    out.push(button('btn-stats', 'Letzte 30 Tage', () => loadStats(30), {small: true}));
    if (f.stats && !f.stats.bars.length) {
        out.push(alert('info', 'Keine gefilterten Anfragen in diesem Zeitraum.'));
    }
    if (f.stats && f.stats.bars.length) {
        out.push(h('table', {class: 'table', test: 'table-stats'}, f.stats.bars.map((b) => h('tr', {},
            h('td', {class: 'w35'}, b.label),
            h('td', {}, h('span', {class: 'bar', style: {width: Math.max(b.width, 1) + '%'}}), ' ' + F.int(b.count))))));
    }
    return h('div', {test: 'tab-content-filter'}, out);
}

function categoryRow(f, c, zone) {
    const st = catState(f, c);
    const v = variantOf(f, c) || {};
    return h('div', {class: 'cat-row', test: 'cat-' + c.id},
        h('div', {class: 'cat-line'},
            h('label', {class: 'check'}, h('input', {type: 'checkbox', test: 'chk-cat-' + c.id, checked: !!f.checked[c.id],
                on: {change: (e) => { f.checked[c.id] = e.target.checked; f.dirty = true; render(); }}}), ' ' + c.label), ' ',
            label(CAT_STATE[st][0], CAT_STATE[st][1]), ' ',
            c.fail_closed ? h('span', {class: 'text-danger', title: 'Jugendschutz: Anfragen werden abgelehnt, solange der Katalog fehlt'}, icon('child')) : null,
            c.warning || v.warning ? h('span', {class: 'text-warning', title: (c.warning || '') + ' ' + (v.warning || '')}, icon('warn')) : null,
            h('span', {class: 'cat-right'},
                h('small', {class: 'muted'}, c.own ? F.int(c.own_entries || 0) : (v.count !== null && v.count !== undefined ? F.int(v.count) : '')),
                (c.variants || []).length > 1 ? h('select', {class: 'input input-xs', test: 'sel-variant-' + c.id, title: 'Listen: ' + (v.label || ''),
                    value: f.variants[c.id] || '', on: {change: (e) => { f.variants[c.id] = e.target.value; f.dirty = true; render(); }}},
                c.variants.map((x) => h('option', {value: x.id}, x.label + (x.default ? ' – empfohlen' : '')))) : null,
                f.checked[c.id] ? h('button', {type: 'button', class: 'icon-btn', test: 'btn-window-add-' + c.id, title: 'Nur zu diesen Zeiten sperren',
                    on: {click: () => addWindow(c.id)}}, icon('clock')) : null,
                h('button', {type: 'button', class: 'icon-btn', test: 'btn-cat-info-' + c.id, title: 'Beschreibung, Beispiele, Quellen',
                    on: {click: () => { f.ui.info[c.id] = !f.ui.info[c.id]; render(); }}}, icon('info')))),
        f.ui.info[c.id] ? h('div', {class: 'cat-info small', test: 'cat-info-' + c.id},
            c.description ? h('div', {class: 'muted'}, c.description) : null,
            (c.examples || []).length ? h('div', {class: 'muted'}, 'Beispiele: ', c.examples.map((x) => [h('code', {}, x), ' '])) : null,
            c.warning ? h('div', {class: 'text-warning'}, icon('warn'), ' ' + c.warning) : null,
            v.warning ? h('div', {class: 'text-warning'}, icon('warn'), ' ' + v.warning) : null,
            (v.sources || []).map((src) => h('div', {class: 'muted'}, src.name + ' – ' + src.license +
                (src.count !== null && src.count !== undefined ? ', ' + F.int(src.count) + ' Einträge' : '') +
                (src.last_modified || src.fetched ? ', Stand ' + (src.last_modified || F.timeText(src.fetched, f.catalog.timezone)) : ''),
            !src.in_catalog ? h('span', {class: 'text-warning'}, ', noch nicht geladen') : null))) : null,
        (f.schedules[c.id] || []).map((w, idx) => h('div', {class: 'window-row small', test: 'window-' + c.id + '-' + idx},
            DAY_IDS.map((day) => h('label', {class: 'check'}, h('input', {type: 'checkbox', test: 'chk-window-' + c.id + '-' + idx + '-' + day, checked: !!w.days[day],
                on: {change: (e) => { w.days[day] = e.target.checked; f.dirty = true; render(); }}}), ' ' + DAY_NAMES[day])),
            textInput('in-window-start-' + c.id + '-' + idx, w, 'start', {class: 'input-time', onInput: () => { f.dirty = true; }}), ' – ',
            textInput('in-window-end-' + c.id + '-' + idx, w, 'end', {class: 'input-time', onInput: () => { f.dirty = true; }}),
            h('span', {class: 'muted'}, ' (' + zone + ') '),
            button('btn-window-remove-' + c.id + '-' + idx, '', () => removeWindow(c.id, idx), {small: true, icon: 'x', title: 'Zeitfenster entfernen'}))));
}

// ------------------------------------------------------------------ instance page
function listsTab() {
    const d = S.detail;
    const domains = (d.data && d.data.domains) || [];
    return h('div', {test: 'tab-content-' + d.tab},
        d.tab === 'noauth' ? alert('warning', h('strong', {}, 'Vor dem Hinzufügen lesen:'), h('ul', {},
            h('li', {}, 'Prüfungsmodus: Prüfungskonten (und jedes andere Gerät in den Schulnetzen) erreichen eine gelistete Domain während einer Prüfung ohne Ticket.'),
            h('li', {}, 'Die Internetsperre gilt nicht für gelistete Domains: ein Benutzer ohne Internet-Gruppe erreicht sie weiterhin.'),
            h('li', {}, 'Diese Anfragen erscheinen im Zugriffslog ohne Benutzer.'),
            h('li', {}, 'Nur aus den Client-Netzen der Instanz. Mit dem Standard 0.0.0.0/0 ist das jeder, der den Proxy-Port erreicht: zuerst die echten Client-Netze setzen.'))) : null,
        d.tab === 'blocklist' ? h('p', {class: 'muted'}, 'Eine Domain sperrt sich selbst und alle Subdomains. Bei HTTPS erscheint eine Zertifikatswarnung, keine Sperrseite.') : null,
        d.tab === 'allowlist' ? h('p', {class: 'muted'}, 'Eine hier eingetragene Domain und ihre Subdomains sind erreichbar, auch wenn die Sperrliste oder eine Filterkategorie sie nennt.') : null,
        h('div', {class: 'toolbar'},
            textInput('in-list-domain', d, 'newDomain', {placeholder: 'z. B. example.org', onEnter: addDomain, class: 'input-wide'}),
            button('btn-list-add', 'Domain hinzufügen', addDomain, {icon: 'plus'}),
            h('div', {class: 'toolbar-right'},
                d.dirty ? label('Geändert: zum Anwenden neu laden', 'warning') : null,
                button('btn-list-reload', 'Liste im Proxy neu laden', reloadList, {kind: 'primary', icon: 'sync'}))),
        d.data && !domains.length ? alert('info', 'Die Liste ist leer.') : null,
        domains.length ? h('table', {class: 'table', test: 'table-list'}, domains.map((domain) => h('tr', {},
            h('td', {}, domain),
            h('td', {class: 'right'}, button('btn-list-remove-' + domain, '', () => removeDomain(domain), {small: true, icon: 'trash', title: 'Domain entfernen'}))))) : null);
}

function logsTab() {
    const d = S.detail;
    return h('div', {test: 'tab-content-' + d.tab},
        h('div', {class: 'toolbar'},
            h('label', {}, 'Zeilen'),
            textInput('in-log-tail', d.logQuery, 'tail', {type: 'number', min: 1, max: 10000, class: 'input-narrow', onEnter: () => loadTab(d.tab)}),
            h('label', {}, 'Suchtext'),
            textInput('in-log-grep', d.logQuery, 'grep', {placeholder: 'z. B. lehrer1', onEnter: () => loadTab(d.tab), class: 'input-wide'}),
            button('btn-log-show', 'Log anzeigen', () => loadTab(d.tab), {kind: 'primary', icon: 'search'})),
        d.data && !d.data.logs ? alert('info', 'Keine Einträge.') : null,
        d.data && d.data.logs ? h('pre', {class: 'log', test: 'log-output', attrs: {'data-keep-scroll': 'log'}}, d.data.logs) : null);
}

function activityTab() {
    const d = S.detail;
    const a = d.activity;
    if (!a) {
        return h('div', {test: 'tab-content-activity'}, spinner());
    }
    const problem = activityProblem(a, d.activityTz);
    return h('div', {test: 'tab-content-activity'},
        h('p', {}, label(a.enabled ? 'an' : 'aus', a.enabled ? 'success' : 'default'), ' ',
            a.ack_by ? h('span', {class: 'muted'}, 'Bestätigt von ' + a.ack_by + ', ' + F.time(a.ack_at, d.activityTz, 'datetime')) : null),
        h('p', {}, 'Gespeichert: ' + F.num((a.usage || {}).days) + ' Tage · ' + F.num(((a.usage || {}).bytes || 0) / 1048576) + ' MB'),
        problem ? alert('warning', problem) : null,
        (a.usage || {}).quarantined ? alert('danger', F.num(a.usage.quarantined) + ' Spool-Datei(en) in Quarantäne: ' + QUARANTINE_TEXT +
            ' Sie liegen auf dem Proxy-Host in /var/spool/linuxmuster-squid/activity/.quarantine/; zum erneuten Versuch zurück in den Spool der Instanz verschieben oder löschen.') : null,
        h('div', {class: 'toolbar'},
            h('label', {}, 'Aufbewahrung (Tage)'),
            textInput('in-detail-retention', a, 'newRetention', {type: 'number', min: 1, max: 365, class: 'input-narrow', onInput: render}),
            a.newRetention !== a.retention_days ? button('btn-detail-retention-save', 'Aufbewahrung speichern', () => saveRetention(d.conn, a), {small: true}) : null,
            a.enabled ? button('btn-detail-activity-off', 'Ausschalten', () => askDisable(d.conn, a), {kind: 'danger', small: true}) :
                button('btn-detail-activity-on', 'Einschalten', () => askEnable(d.conn, a), {kind: 'primary', small: true})),
        h('p', {class: 'muted'}, h('a', {href: BASE + '/activity/', test: 'link-activity-view', target: '_top'}, 'Ansicht „Internetnutzung“ öffnen')));
}

function statusTab() {
    const d = S.detail;
    const s = d.data;
    if (!s) {
        return null;
    }
    return h('table', {class: 'table', test: 'tab-content-status'},
        h('tr', {}, h('th', {class: 'w30'}, 'Container vorhanden'), h('td', {}, yesNo(s.exists))),
        s.problem ? h('tr', {}, h('th', {}, 'Problem'), h('td', {}, h('span', {class: 'text-danger'}, problemText(s.problem)), h('br'),
            h('small', {class: 'muted'}, s.problem_detail || ''))) : null,
        h('tr', {}, h('th', {}, 'Container läuft'), h('td', {}, yesNo(s.running))),
        h('tr', {}, h('th', {}, 'Health-Check'), h('td', {}, label(s.health || '–', stateClass({state: s})))),
        h('tr', {}, h('th', {}, 'Laufendes Image'), h('td', {}, h('code', {class: 'break'}, s.image || '–'))),
        h('tr', {}, h('th', {}, 'Konfiguriertes Image'), h('td', {}, h('code', {class: 'break'}, d.inst.image || '–'))));
}

export function detailPage() {
    const d = S.detail;
    const isList = ['blocklist', 'allowlist', 'noauth'].indexOf(d.tab) >= 0;
    const isLog = d.tab === 'logs' || d.tab === 'access';
    const tab = (id, text, active) => h('li', {class: active ? 'active' : ''},
        h('button', {type: 'button', test: 'dtab-' + id, on: {click: () => showTab(id)}}, text));
    let content = null;
    if (!d.loading) {
        if (d.tab === 'status') {
            content = statusTab();
        } else if (d.tab === 'filter' && d.filter) {
            content = filterTab();
        } else if (isList) {
            content = listsTab();
        } else if (isLog) {
            content = logsTab();
        } else if (d.tab === 'activity') {
            content = activityTab();
        }
    }
    return h('div', {class: 'detail', test: 'page-detail'},
        h('div', {class: 'toolbar'},
            button('btn-detail-back', 'Squid-Proxy', closeDetail, {small: true, icon: 'back'}),
            h('strong', {class: 'detail-title'}, d.conn.display_name + ' / ' + d.inst.name),
            label(stateText(d.inst), stateClass(d.inst)),
            h('div', {class: 'toolbar-right'},
                button('btn-detail-restart', 'Container neu starten', () => action(d.conn, d.inst, 'restart'), {small: true, icon: 'sync'}),
                button('btn-detail-edit', 'Instanz bearbeiten', () => editInstance(d.conn, d.inst), {small: true, icon: 'edit'}))),
        h('ul', {class: 'tabs'},
            tab('status', 'Übersicht', d.tab === 'status'),
            tab('filter', 'Filter', d.tab === 'filter'),
            tab('blocklist', 'Listen', isList),
            tab('logs', 'Logs', isLog),
            tab('activity', 'Internetnutzung', d.tab === 'activity')),
        isList ? h('ul', {class: 'pills'},
            tab('blocklist', 'Sperrliste', d.tab === 'blocklist'),
            tab('allowlist', 'Ausnahmen', d.tab === 'allowlist'),
            tab('noauth', 'Ohne Proxy-Anmeldung', d.tab === 'noauth')) : null,
        isLog ? h('ul', {class: 'pills'},
            tab('logs', 'Container-Log', d.tab === 'logs'),
            tab('access', 'Zugriffslog', d.tab === 'access')) : null,
        h('div', {class: 'tab-body'},
            d.error ? alert('danger', d.error) : null,
            d.loading ? spinner() : null,
            content));
}

// ------------------------------------------------------------------ apply to other instances
function bulkDiff(inst, settings) {
    const active = (inst.state && inst.state.filter && inst.state.filter.active) || [];
    return {
        on: settings.categories.filter((c) => active.indexOf(c) < 0).length,
        off: active.filter((c) => settings.categories.indexOf(c) < 0).length,
        now: active.length,
    };
}

function openBulk() {
    const d = S.detail;
    const settings = filterBody(d.filter);
    const rows = [];
    S.connections.forEach((conn) => {
        ((S.servers[conn.name] || {}).instances || []).forEach((inst) => {
            rows.push({conn, inst, diff: bulkDiff(inst, settings), selected: conn.name === d.conn.name && inst.name === d.inst.name});
        });
    });
    const catalog = d.filter.catalog;
    S.bulk = {
        settings,
        summary: (catalog.grouped || []).map((g) => ({group: g.group, items: g.categories.filter((c) => settings.categories.indexOf(c.id) >= 0).map((c) => {
            const v = settings.variants[c.id] && c.variantById[settings.variants[c.id]];
            return {label: c.label, variant: v ? v.label : '', scheduled: !!settings.schedules[c.id]};
        })})).filter((g) => g.items.length),
        rows, role: d.inst.role, query: '', results: null,
    };
    render();
}

function bulkRowVisible(r) {
    const q = String((S.bulk && S.bulk.query) || '').toLowerCase().trim();
    return !q || [r.inst.name, r.inst.school, r.inst.role, r.conn.display_name].join(' ').toLowerCase().indexOf(q) >= 0;
}

async function runBulk() {
    const b = S.bulk;
    const targets = b.rows.filter((r) => r.selected).map((r) => ({conn: r.conn.name, name: r.inst.name}));
    if (!targets.length) {
        return;
    }
    b.busy = true;
    b.error = null;
    render();
    try {
        const data = await api('POST', '/filter/bulk', {body: {targets, settings: b.settings}});
        b.results = data.results || [];
        if (b.results.some((r) => !r.ok)) {
            toast('Nicht überall angewendet, siehe Liste.', 'warning');
        } else {
            toast('Auf alle gewählten Instanzen angewendet.', 'success');
        }
        S.connections.forEach((c) => loadServer(c.name));
    } catch (err) {
        b.error = errorText(err);
    }
    b.busy = false;
    render();
}

function bulkResultText(r) {
    if (!r.ok) {
        return (r.message || r.error || '') + (r.detail ? ' ' + (typeof r.detail === 'string' ? r.detail : JSON.stringify(r.detail)) : '');
    }
    if (r.applied) {
        return 'aktiv';
    }
    return r.reason === 'image' ? 'gespeichert, Image ohne Filter' : 'gespeichert, Instanz läuft nicht';
}

function bulkDialog() {
    const b = S.bulk;
    if (!b) {
        return null;
    }
    const selected = b.rows.filter((r) => r.selected).length;
    return dialog('dlg-bulk', 'Filter auf weitere Instanzen anwenden', [
        b.error ? alert('danger', b.error) : null,
        h('p', {}, h('strong', {}, 'Zu übernehmende Einstellungen:')),
        b.summary.map((g) => h('p', {class: 'tight'}, h('strong', {}, g.group.label + ': '),
            g.items.map((i) => i.label + (i.variant ? ' (' + i.variant + ')' : '') + (i.scheduled ? ' ⏱' : '')).join(', '))),
        !b.summary.length ? h('p', {class: 'muted'}, 'Keine Kategorie: die gewählten Instanzen sperren dann nur ihre eigene Sperrliste.') : null,
        h('p', {}, 'SafeSearch: ' + yesNo(safesearchOn(b.settings.safesearch))),
        h('div', {class: 'toolbar'},
            textInput('in-bulk-query', b, 'query', {placeholder: 'Filtern: Schule, Rolle, Server', onInput: render}),
            button('btn-bulk-select-shown', 'angezeigte wählen', () => { b.rows.filter(bulkRowVisible).forEach((r) => { r.selected = true; }); render(); }, {small: true}),
            button('btn-bulk-clear-shown', 'angezeigte abwählen', () => { b.rows.filter(bulkRowVisible).forEach((r) => { r.selected = false; }); render(); }, {small: true}),
            h('label', {}, 'Rolle'),
            textInput('in-bulk-role', b, 'role', {class: 'input-narrow'}),
            button('btn-bulk-select-role', 'Alle Instanzen mit dieser Rolle wählen', () => { b.rows.forEach((r) => { r.selected = r.inst.role === b.role; }); render(); }, {small: true, icon: 'check'})),
        h('div', {class: 'scroll-area', attrs: {'data-keep-scroll': 'bulk-rows'}}, h('table', {class: 'table', test: 'table-bulk'},
            h('tr', {}, ['', 'Instanz', 'Proxy-Server', 'Änderung', 'Ergebnis'].map((t) => h('th', {}, t))),
            b.rows.filter(bulkRowVisible).map((r) => {
                const key = r.conn.name + '-' + r.inst.name;
                const res = (b.results || []).find((x) => x.conn === r.conn.name && x.name === r.inst.name);
                return h('tr', {},
                    h('td', {}, h('input', {type: 'checkbox', test: 'chk-bulk-' + key, checked: !!r.selected, on: {change: (e) => { r.selected = e.target.checked; render(); }}})),
                    h('td', {}, r.inst.name),
                    h('td', {}, r.conn.display_name),
                    h('td', {}, h('small', {}, h('span', {class: 'text-success'}, '+' + r.diff.on), ' / ', h('span', {class: 'muted'}, '−' + r.diff.off),
                        h('span', {class: 'muted'}, ' (jetzt ' + r.diff.now + ')'))),
                    h('td', {}, res ? label(bulkResultText(res), res.ok ? (res.applied ? 'success' : 'warning') : 'danger') : null));
            }))),
    ], [
        spinner(!!b.busy),
        button('btn-bulk-apply', 'Anwenden (' + selected + ')', runBulk, {kind: 'primary', icon: 'copy', disabled: b.busy || !selected}),
        button('btn-bulk-close', 'Schließen', () => { S.bulk = null; render(); }, {kind: 'flat'}),
    ], 'lg');
}

// ------------------------------------------------------------------ filter per school / group
function overviewGroups(conn, flt) {
    const catalog = S.catalogs[conn.name];
    if (!catalog || !flt || !flt.active) {
        return [];
    }
    return (catalog.grouped || []).map((g) => {
        const items = g.categories.filter((c) => flt.active.indexOf(c.id) >= 0).map((c) => {
            const v = flt.variants && flt.variants[c.id] && c.variantById[flt.variants[c.id]];
            return {label: c.label, variant: v ? v.label : '', scheduled: (flt.scheduled || []).indexOf(c.id) >= 0};
        });
        return {group: g.group, items, total: g.categories.length};
    }).filter((g) => g.items.length);
}

export function openFilterOverview() {
    const rows = [];
    S.connections.forEach((conn) => {
        ((S.servers[conn.name] || {}).instances || []).forEach((inst) => {
            rows.push({conn, inst, filter: (inst.state && inst.state.filter) || null});
        });
    });
    rows.sort((a, b) => schoolOrder(a.inst.school, b.inst.school) || (a.inst.role < b.inst.role ? -1 : (a.inst.role > b.inst.role ? 1 : 0)));
    S.filterOverview = {rows};
    render();
    S.connections.forEach((conn) => {
        loadCatalog(conn.name).then(render, () => null);
    });
}

function filterText(inst) {
    const flt = inst && inst.state && inst.state.filter;
    if (!flt) {
        return '–';
    }
    return flt.configured ? flt.categories + ' Kategorien' : 'nicht eingerichtet';
}

function overviewDialog() {
    const o = S.filterOverview;
    if (!o) {
        return null;
    }
    return dialog('dlg-filter-overview', 'Filter je Schule und Gruppe', [
        h('div', {class: 'table-wrap', attrs: {'data-keep-scroll': 'overview-x'}}, h('table', {class: 'table', test: 'table-filter-overview'},
            h('tr', {}, ['Schule', 'Rolle', 'Proxy-Server', 'Aktive Kategorien', 'SafeSearch', 'Katalog'].map((t) => h('th', {}, t)), h('th', {class: 'sticky-action'})),
            o.rows.map((row) => {
                const groups = overviewGroups(row.conn, row.filter);
                const catalog = S.catalogs[row.conn.name];
                return h('tr', {},
                    h('td', {}, row.inst.school),
                    h('td', {}, row.inst.role),
                    h('td', {}, row.conn.display_name),
                    h('td', {},
                        !(row.filter && row.filter.configured) ? h('span', {class: 'muted'}, filterText(row.inst)) : null,
                        groups.map((g) => h('div', {class: 'small'}, h('strong', {}, g.group.label), ' (' + g.items.length + '/' + g.total + '): ',
                            g.items.map((i) => label(i.label + (i.variant ? ' *' : '') + (i.scheduled ? ' ⏱' : ''), i.scheduled ? 'info' : 'success', {title: i.variant, class: 'inline'})))),
                        row.filter && row.filter.problem ? label('Problem', 'warning', {title: filterProblemText(row.filter.problem)}) : null),
                    h('td', {}, yesNo(safesearchOn(row.filter && row.filter.safesearch))),
                    h('td', {}, catalog ? label(catalog.available ? F.timeText(catalog.checked || catalog.built, catalog.timezone) : 'fehlt',
                        catalog.available ? (catalog.old ? 'warning' : 'success') : 'danger', {class: 'wrap'}) : null),
                    h('td', {class: 'right sticky-action'}, button('btn-overview-filter-' + row.conn.name + '-' + row.inst.name, 'Filter', () => {
                        S.filterOverview = null;
                        openDetail(row.conn, row.inst, 'filter');
                    }, {small: true, icon: 'filter'})));
            }))),
        h('p', {class: 'small muted'}, label('an', 'success'), ' ', label('⏱ zeitgesteuert', 'info'), ' * = andere Listen als empfohlen'),
        !o.rows.length ? alert('info', 'Keine Proxy-Instanzen.') : null,
    ], [
        button('btn-overview-close', 'Schließen', () => { S.filterOverview = null; render(); }, {kind: 'flat'}),
    ], 'lg');
}

// ------------------------------------------------------------------ own categories and sources
const NEW_CAT = () => ({id: 'own_', label: '', description: ''});
const NEW_SRC = () => ({id: 'own-', name: '', url: 'https://', format: 'domains', category: '', license: '', min_entries: 10, max_mb: 50});

function openOwn(conn) {
    S.own = {conn, data: null, newCat: NEW_CAT(), newSrc: NEW_SRC(), edit: null, errors: {}};
    loadOwn();
    loadCatalog(conn.name).then(render, () => null);
    render();
}

async function loadOwn() {
    const o = S.own;
    try {
        o.data = await api('GET', '/' + enc(o.conn.name) + '/catalog/custom');
    } catch (err) {
        o.error = errorText(err);
    }
    render();
}

async function addOwn(kind) {
    const o = S.own;
    o.error = null;
    o.errors = {};
    const body = kind === 'categories' ? o.newCat : o.newSrc;
    try {
        await api('POST', '/' + enc(o.conn.name) + '/catalog/custom/' + kind, {body});
        toast(kind === 'categories' ? 'Eigene Kategorie angelegt.' : 'Eigene Quelle hinzugefügt; der Katalog wird im Hintergrund aktualisiert.', 'success');
        if (kind === 'categories') {
            o.newCat = NEW_CAT();
        } else {
            o.newSrc = NEW_SRC();
        }
        loadOwn();
        loadCatalog(o.conn.name).then(render, () => null);
    } catch (err) {
        o.errors = fieldErrors(err);
        o.error = errorText(err);
        render();
    }
}

async function removeOwn(kind, id) {
    const o = S.own;
    if (!await confirmBox('Wirklich entfernen? Instanzen, die eine eigene Kategorie nutzen, ignorieren sie danach.', 'Entfernen', {danger: true})) {
        return;
    }
    try {
        await api('DELETE', '/' + enc(o.conn.name) + '/catalog/custom/' + kind + '/' + enc(id), {body: {}});
        loadOwn();
        loadCatalog(o.conn.name).then(render, () => null);
    } catch (err) {
        o.error = errorText(err);
        render();
    }
}

async function editOwnDomains(cat) {
    const o = S.own;
    try {
        const data = await api('GET', '/' + enc(o.conn.name) + '/catalog/custom/categories/' + enc(cat.id) + '/domains');
        o.edit = {id: cat.id, label: cat.label, text: (data.domains || []).join('\n')};
    } catch (err) {
        o.error = errorText(err);
    }
    render();
}

async function saveOwnDomains() {
    const o = S.own;
    const domains = String(o.edit.text || '').split(/[\s,]+/).filter((x) => x);
    try {
        await api('PUT', '/' + enc(o.conn.name) + '/catalog/custom/categories/' + enc(o.edit.id) + '/domains', {body: {domains}});
        toast('Liste gespeichert; wirkt nach spätestens etwa einer Minute in jeder Instanz, die sie nutzt.', 'success');
        o.edit = null;
        loadOwn();
    } catch (err) {
        o.error = errorText(err);
        render();
    }
}

function ownDialog() {
    const o = S.own;
    if (!o) {
        return null;
    }
    const catalog = S.catalogs[o.conn.name] || {};
    const e = o.errors || {};
    const cats = (o.data && o.data.categories) || [];
    const srcs = (o.data && o.data.sources) || [];
    return dialog('dlg-own', 'Eigene Listen – ' + o.conn.display_name, [
        o.error ? alert('danger', o.error) : null,
        h('h3', {}, 'Eigene Kategorien ', h('small', {class: 'muted'}, 'eine Domainliste der Schul-IT, wirkt nach spätestens etwa einer Minute, nutzbar wie jede Kategorie')),
        cats.length ? h('table', {class: 'table', test: 'table-own-categories'}, cats.map((c) => h('tr', {},
            h('td', {}, h('strong', {}, c.label), ' ', h('code', {}, c.id), h('br'), h('small', {class: 'muted'}, c.description || '')),
            h('td', {}, F.int(c.domains) + ' Domains'),
            h('td', {class: 'right nowrap'},
                button('btn-own-edit-' + c.id, 'Domains bearbeiten', () => editOwnDomains(c), {small: true, icon: 'edit'}), ' ',
                button('btn-own-remove-cat-' + c.id, '', () => removeOwn('categories', c.id), {small: true, kind: 'danger', icon: 'trash', title: 'Entfernen'}))))) : null,
        o.edit ? h('div', {class: 'panel', test: 'panel-own-edit'},
            h('div', {class: 'panel-heading'}, o.edit.label + ': eine Domain pro Zeile (mit allen Subdomains)'),
            h('div', {class: 'panel-body'},
                h('textarea', {class: 'input', rows: 8, test: 'in-own-domains', value: o.edit.text, on: {input: (ev) => { o.edit.text = ev.target.value; }}}),
                button('btn-own-save-domains', 'Liste speichern', saveOwnDomains, {kind: 'primary', small: true, icon: 'save'}))) : null,
        h('div', {class: 'toolbar'},
            textInput('in-own-cat-id', o.newCat, 'id', {placeholder: 'own_name', class: 'input-narrow2'}),
            textInput('in-own-cat-label', o.newCat, 'label', {placeholder: 'Name'}),
            textInput('in-own-cat-description', o.newCat, 'description', {placeholder: 'Beschreibung (optional)', class: 'input-wide'}),
            button('btn-own-add-category', 'Kategorie anlegen', () => addOwn('categories'), {small: true, icon: 'plus'})),
        h('h3', {}, 'Eigene Quellen ', h('small', {class: 'muted'}, 'eine Liste im Internet (nur https), bei jeder Katalog-Aktualisierung geladen und geprüft wie die mitgelieferten')),
        srcs.length ? h('table', {class: 'table', test: 'table-own-sources'}, srcs.map((s) => h('tr', {},
            h('td', {}, h('strong', {}, s.name), ' ', h('code', {}, s.id), h('br'), h('small', {class: 'muted break'}, s.url)),
            h('td', {}, ((catalog.byId || {})[s.category] || {}).label || s.category),
            h('td', {}, h('small', {}, s.license)),
            h('td', {class: 'right'}, button('btn-own-remove-src-' + s.id, '', () => removeOwn('sources', s.id), {small: true, kind: 'danger', icon: 'trash', title: 'Entfernen'}))))) : null,
        h('div', {class: 'grid grid-3'},
            field('Kennung', textInput('in-own-src-id', o.newSrc, 'id'), null, e.id),
            field('Name', textInput('in-own-src-name', o.newSrc, 'name'), null, e.name),
            field('Lizenz der Liste', textInput('in-own-src-license', o.newSrc, 'license', {placeholder: 'z. B. CC BY-SA 4.0'}), null, e.license)),
        field('URL (https)', textInput('in-own-src-url', o.newSrc, 'url'), null, e.url),
        h('div', {class: 'grid grid-4'},
            field('Format', select('sel-own-src-format', o.newSrc, 'format', [['domains', 'eine Domain pro Zeile'], ['hosts', 'hosts-Datei'],
                ['wildcard', 'Wildcard (*.example.org)'], ['adblock', 'Adblock (||example.org^)'], ['rpz', 'RPZ']])),
            field('Kategorie', select('sel-own-src-category', o.newSrc, 'category', [['', '–']].concat((catalog.categories || []).map((c) => [c.id, c.label]))), null, e.category),
            field('Min. Einträge', textInput('in-own-src-min', o.newSrc, 'min_entries', {type: 'number'}), null, e.min_entries),
            field('Max. MB', textInput('in-own-src-max', o.newSrc, 'max_mb', {type: 'number'}), null, e.max_mb)),
        button('btn-own-add-source', 'Quelle hinzufügen', () => addOwn('sources'), {small: true, icon: 'plus'}),
        h('p', {class: 'small muted'}, 'Nur Listen, deren Lizenz die automatische Nutzung durch die Schule erlaubt; ein Download mit weniger als den Mindesteinträgen oder eine Liste, die um die Hälfte schrumpft, wird abgelehnt und der alte Katalog bleibt.'),
    ], [
        button('btn-own-close', 'Schließen', () => { S.own = null; render(); }, {kind: 'flat'}),
    ], 'lg');
}

export function dialogs() {
    return [bulkDialog(), overviewDialog(), ownDialog()];
}
