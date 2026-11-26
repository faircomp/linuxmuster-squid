// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// "Internetnutzung" (ADR-023) in edulution: start page, class list and the student page, all on
// one page; the view comes from the query string (?group=class:5a, ?user=x&day=YYYY-MM-DD), so
// links open in a new tab and the browser's Back works. The server decides what the person may
// see; every request for activity data is audited on the proxy, so this page asks only for what
// it shows: nothing on the start page, one cheap list for a class, one day and one heat map for
// a student, details only when opened. Port of the WebUI's activity.controller.es.

import {h, icon, spinner, mount, toast, textInput, checkbox, button, label, alert} from './dom.js';
import {request, commonErrorText} from './api.js';
import * as T from './fmt.js';

const API = '/api/lmn/squid-activity';
const SESSION_GAP = 4 * 60;      // minutes without activity that still belong to one session
const GROUP_LIVE = 60;           // seconds
const USER_LIVE = 30;            // the collector runs every 30 s; faster brings nothing
const LIVE_MAX = 15 * 60;        // live updates end after 15 minutes
const HEAT_DAYS = 7;
const GROUP_RANGES = [['today', 'Heute'], ['hour', 'Diese Stunde'], ['lesson', 'Unterrichtszeit']];
const DAY_PARTS = [['day', 'Ganzer Tag'], ['lesson', 'Unterrichtszeit'], ['hour', 'Diese Stunde']];

const S = {
    loaded: false,
    loadError: '',
    denied: false,
    busy: false,
    info: {groups: [], schools: []},
    tz: 'Europe/Berlin',
    page: 'start',
    sel: {school: '', range: 'today', part: 'day', live: false, teachers: false, background: false, day: ''},
    failures: [],
    showFailures: false,
    people: {query: '', results: [], open: false},
    tiles: {filter: ''},
    group: null,
    groupKey: '',
    members: [],
    teachersHidden: 0,
    rows: [],
    loadedRows: false,
    anyActivity: false,
    tableFilter: {text: '', activeOnly: false, blockedOnly: false},
    sort: {key: null, reverse: false},
    agg: {blocked: {open: false, rows: []}, domains: {open: false, rows: [], background: false}, search: {open: false, rows: [], domain: ''}},
    person: {},
    dayData: null,
    sessions: [],
    chosenSession: null,
    blockedTicks: [],
    axis: {ticks: []},
    domainsShown: {rows: [], other: {count: 0}},
    domainDetail: {},
    heat: [],
    dateInput: {value: ''},
};

const root = document.getElementById('app');
function render() {
    mount(root, page);
}

function now() {
    return Math.floor(Date.now() / 1000);
}

function api(method, path, opts) {
    return request(method, API + path, opts);
}

// ------------------------------------------------------------------ errors
function failureKindText(kind) {
    switch (kind) {
    case 'unreachable': return 'nicht erreichbar';
    case 'timeout': return 'antwortet nicht rechtzeitig (5 s)';
    case 'too_old': return 'Version zu alt für diese Funktion (linuxmuster-squid aktualisieren)';
    case 'auth': return 'Token abgelehnt';
    case 'allowlist': return 'lehnt den edulution-Host ab (tls_allowed_clients)';
    case 'tls':
    case 'fingerprint': return 'Zertifikat passt nicht zum gespeicherten Fingerabdruck';
    case 'too_large': return 'Antwort zu groß: einen kürzeren Zeitraum oder eine Klasse wählen';
    default: return 'Fehler';
    }
}
function limitText(code) {
    return {
        range_too_long: 'Zeitraum zu lang',
        too_many_users: 'zu viele Personen auf einmal',
        too_many_hits: 'zu viele Treffer: einen kürzeren Zeitraum oder einen längeren Domainnamen wählen',
        query_too_large: 'Abfrage zu groß: einen kürzeren Zeitraum oder weniger Personen wählen',
    }[code] || '';
}
function failureText(f) {
    if (f.kind === 'limit') {
        return limitText(f.code) || f.message;
    }
    return failureKindText(f.kind) + (f.kind === 'error' && f.message ? ': ' + f.message : '');
}
function noteFailures(list) {
    S.failures = list || [];
}

function errorText(err) {
    const common = commonErrorText(err);
    if (common) {
        return common;
    }
    const data = (err && err.data) || {};
    switch (data.error) {
    case 'export_incomplete':
        return 'Export abgelehnt: ein Proxy-Server kann seinen Teil nicht liefern. ' +
            (data.unreachable || []).map((f) => f.connection + ': ' + failureText(f)).join('; ');
    case 'export_too_large': return 'Export zu groß: einen kürzeren Zeitraum oder eine Klasse wählen.';
    case 'scope': return 'Nicht in Ihren Klassen und Projekten.';
    case 'bridge':
    case 'internal': return 'Interner Fehler des Plugin-Dienstes der Internetnutzung; Einzelheiten im Log des Plugin-Containers.';
    case 'rate': return 'Zu viele Anfragen in kurzer Zeit; bitte einen Moment warten.';
    case 'directory': return 'Das Benutzerverzeichnis (AD) konnte nicht gelesen werden. Beheben können es Global-Administratoren in der App Squid-Proxy unter „Schulserver und Verzeichnis“.';
    case 'settings': return 'Die Internetnutzung ist noch nicht eingerichtet (Verzeichnis fehlt in den Einstellungen des Squid-Proxy-Plugins).';
    default:
        if (data.message) {
            return data.message;
        }
        return 'Anfrage fehlgeschlagen (' + (err && err.status) + ')';
    }
}

function toastError(err) {
    toast(errorText(err), 'error');
}

// A person outside the caller's classes: 404 (or 403) with error "scope" (m1); said inline.
function outOfScope(err) {
    return !!err && (err.status === 403 || err.status === 404) && !!err.data && err.data.error === 'scope';
}

// ------------------------------------------------------------------ routing
function params() {
    const out = {};
    new URLSearchParams(location.search).forEach((v, k) => { out[k] = v; });
    return out;
}

function href(p) {
    const all = Object.assign({}, p || {});
    if (S.sel.school && !all.school) {
        all.school = S.sel.school;
    }
    const q = new URLSearchParams();
    ['school', 'group', 'user', 'day'].forEach((k) => {
        if (all[k]) {
            q.set(k, all[k]);
        }
    });
    const s = q.toString();
    return location.pathname + (s ? '?' + s : '');
}

function go(p) {
    history.pushState(null, '', href(p));
    onRoute();
}

// an internal link: a real href (new tab works), a plain click stays on the page
function link(test, p, text, opts) {
    const o = opts || {};
    return h('a', {href: href(p), test, class: o.class, title: o.title || '', on: {click: (e) => {
        if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) {
            return;
        }
        e.preventDefault();
        go(p);
    }}}, text);
}

function act(test, text, onClick, opts) {
    const o = opts || {};
    return h('a', {href: '#', test, class: o.class, title: o.title || '', on: {click: (e) => { e.preventDefault(); onClick(); }}}, text);
}

window.addEventListener('popstate', onRoute);

function onRoute() {
    const school = params().school || '';
    if (school !== S.sel.school) {
        S.sel.school = school;
        loadScope().then(applyRoute);
    } else {
        applyRoute();
    }
}

// ------------------------------------------------------------------ helpers
function categoryLabel(id) {
    return (S.info.category_labels || {})[id] || id;
}

function durationText(minutes) {
    if (!minutes) {
        return '0 min';
    }
    const hh = Math.floor(minutes / 60);
    return (hh ? hh + ' h ' : '') + (minutes % 60) + ' min';
}

function lesson(day) {
    const lh = S.info.lesson_hours || ['07:45', '16:00'];
    return [T.at(day, lh[0], S.tz), T.at(day, lh[1], S.tz)];
}

function currentHour(day) {
    const p = T.parts(now(), S.tz);
    const start = T.at(day, T.two(p.h) + ':00', S.tz);
    return [start, start + 3600];
}

// since/until of the class list's range (today in the proxies' zone)
function groupRange(id, t) {
    const day = T.dayOf(t, S.tz);
    if (id === 'hour') {
        return [currentHour(day)[0], t + 60];
    }
    if (id === 'lesson') {
        const l = lesson(day);
        return [l[0], Math.min(l[1], t + 60)];
    }
    return [T.dayStart(day, S.tz), t + 60];
}

// ------------------------------------------------------------------ sessions and day bar
// minutes [[t, n, x, d], ...] (t = start of the minute, seconds) -> sessions
function buildSessions(minutes) {
    const out = [];
    let cur = null;
    (minutes || []).forEach((m) => {
        if (cur && m[0] - (cur.end - 60) <= SESSION_GAP + 60) {
            cur.end = m[0] + 60;
            cur.minutes += 1;
            cur.requests += m[1];
            cur.blocked += m[2];
        } else {
            cur = {start: m[0], end: m[0] + 60, minutes: 1, requests: m[1], blocked: m[2]};
            out.push(cur);
        }
    });
    return out;
}

function layoutDay(data) {
    const sessions = buildSessions(data.minutes || []);
    const start = T.dayStart(S.sel.day, S.tz);
    const first = sessions.length ? sessions[0].start : start + 7 * 3600;
    const last = sessions.length ? sessions[sessions.length - 1].end : start + 17 * 3600;
    const from = Math.min(start + 7 * 3600, first - (first - start) % 3600);
    const to = Math.max(start + 17 * 3600, last + (3600 - (last - start) % 3600) % 3600);
    const span = Math.max(to - from, 3600);
    const pct = (t) => Math.max(0, Math.min(100, (t - from) * 100 / span));
    sessions.forEach((s) => {
        s.left = pct(s.start);
        s.width = Math.max(0.3, pct(s.end) - pct(s.start));
        s.title = T.time(s.start, S.tz, 'time') + '–' + T.time(s.end, S.tz, 'time') + ' · ' + s.minutes + ' min' +
            (s.blocked ? ' · ' + s.blocked + ' davon gesperrt' : '');
    });
    const ticks = [];
    for (let t = from; t <= to; t += 3600) {
        ticks.push({left: pct(t), label: T.time(t, S.tz, 'time').substring(0, 2)});
    }
    S.sessions = sessions;
    S.axis = {ticks};
    S.blockedTicks = (data.minutes || []).filter((m) => m[2]).map((m) => ({left: pct(m[0]), title: T.time(m[0], S.tz, 'time') + ' · ' + m[2] + ' gesperrt'}));
}

function refreshDomains() {
    const src = S.chosenSession && S.chosenSession.data ? S.chosenSession.data : S.dayData;
    const rows = ((src && src.domains) || []).filter((d) => S.sel.background || !d.background);
    S.domainsShown = {rows, other: (src && src.other) || {count: 0}};
}

// ------------------------------------------------------------------ heat map
function heatColor(n, max) {
    if (!n) {
        return 'rgb(38 38 42)';
    }
    const level = Math.min(1, Math.log(1 + n) / Math.log(1 + Math.max(max, 1)));
    return 'hsl(201, 100%, ' + Math.round(18 + level * 42) + '%)';
}

function buildHeat(rows, today) {
    const byHour = {};
    let max = 0;
    (rows || []).forEach((r) => {
        byHour[r.t] = r;
        max = Math.max(max, r.requests);
    });
    const out = [];
    for (let d = HEAT_DAYS - 1; d >= 0; d--) {
        const day = T.addDays(today, -d);
        const start = T.dayStart(day, S.tz);
        const cells = [];
        for (let hh = 0; hh < 24; hh++) {
            const t = start + hh * 3600;
            const r = byHour[t] || {requests: 0, blocked: 0};
            cells.push({
                t, hour: hh, requests: r.requests, blocked: r.blocked, color: heatColor(r.requests, max),
                title: hh + ':00 – ' + r.requests + ' Anfragen in dieser Stunde' + (r.blocked ? ', ' + r.blocked + ' davon gesperrt' : ''),
            });
        }
        out.push({day, label: T.time(start + 43200, S.tz, 'weekday').substring(0, 10), cells});
    }
    return out;
}

// ------------------------------------------------------------------ start page
let peopleTimer = null;
function findPeople() {
    clearTimeout(peopleTimer);
    const q = S.people.query.trim();
    if (q.length < 2) {
        S.people.results = [];
        S.people.open = false;
        render();
        return;
    }
    peopleTimer = setTimeout(async () => {
        try {
            const data = await api('GET', '/people', {query: {q, school: S.sel.school || null}});
            if (S.people.query.trim() === q) {
                S.people.results = data.people || [];
                S.people.open = true;
            }
        } catch (err) {
            S.people.results = [];
        }
        render();
    }, 250);
}

function openPerson(p) {
    S.people = {query: '', results: [], open: false};
    go({user: p.user});
}

function changeSchool() {
    go({school: S.sel.school});
}

// ------------------------------------------------------------------ class page
function mergeRows(found, members) {
    const byUser = {};
    (found || []).forEach((r) => { byUser[r.user] = r; });
    return (members || []).map((m) => {
        const r = byUser[m.user] || {user: m.user, requests: 0, blocked: 0, last: 0, active_now: false};
        r.display = m.display;
        r.role = m.role;
        return r;
    });
}

function rowVisible(r) {
    const text = (S.tableFilter.text || '').toLowerCase();
    if (text && (r.display || '').toLowerCase().indexOf(text) < 0 && String(r.user || '').indexOf(text) < 0) {
        return false;
    }
    if (S.tableFilter.activeOnly && !r.requests) {
        return false;
    }
    if (S.tableFilter.blockedOnly && !r.blocked) {
        return false;
    }
    return true;
}

function sortBy(key) {
    if (S.sort.key === key) {
        S.sort.reverse = !S.sort.reverse;
    } else {
        S.sort.key = key;
        S.sort.reverse = key !== 'display' && key !== 'user';
    }
    render();
}

function sortedRows() {
    const rows = S.rows.filter(rowVisible);
    const cmp = (a, b) => (a < b ? -1 : (a > b ? 1 : 0));
    if (!S.sort.key) {
        // active now first, then by name
        return rows.sort((a, b) => cmp(b.active_now ? 1 : 0, a.active_now ? 1 : 0) || cmp(String(a.display || '').toLowerCase(), String(b.display || '').toLowerCase()));
    }
    const k = S.sort.key;
    const val = (r) => (k === 'display' || k === 'user' ? String(r[k] || '').toLowerCase() : (r[k] || 0));
    rows.sort((a, b) => cmp(val(a), val(b)));
    return S.sort.reverse ? rows.reverse() : rows;
}

function groupBody() {
    const r = groupRange(S.sel.range, now());
    return {since: r[0], until: r[1], school: S.sel.school || null, group: S.group, teachers: S.sel.teachers};
}

async function loadMembers() {
    const data = await api('GET', '/group/' + encodeURIComponent(S.group.kind) + '/' + encodeURIComponent(S.group.name) + '/members',
        {query: {school: S.sel.school || null, teachers: S.sel.teachers ? '1' : null}});
    S.members = data.members || [];
    S.teachersHidden = data.teachers_hidden || 0;
}

async function loadGroupRows() {
    const body = groupBody();
    S.rangeText = T.time(body.since, S.tz, 'short') + ' – ' + T.time(Math.min(body.until, now()), S.tz, 'time');
    S.busy = true;
    render();
    try {
        const data = await api('POST', '/query/users', {body});
        S.rows = mergeRows(data.users || [], S.members);
        S.anyActivity = (data.users || []).length > 0;
        S.loadedRows = true;
        noteFailures(data.unreachable);
    } catch (err) {
        toastError(err);
    }
    S.busy = false;
    render();
}

async function loadAgg(kind) {
    const a = S.agg[kind];
    const body = groupBody();
    if (kind === 'domains') {
        body.hide_background = !a.background;
    }
    if (kind === 'search') {
        body.domain = (a.domain || '').trim();
        if (!body.domain) {
            return;
        }
    }
    a.loading = true;
    render();
    try {
        const data = await api('POST', '/query/' + kind, {body});
        a.rows = (kind === 'search' ? data.users : data.domains) || [];
        a.loaded = true;
        noteFailures(data.unreachable);
    } catch (err) {
        toastError(err);
    }
    a.loading = false;
    render();
}

function toggleAgg(kind) {
    const a = S.agg[kind];
    a.open = !a.open;
    if (a.open && !a.loaded && kind !== 'search') {
        loadAgg(kind);
    }
    render();
}

function searchFor(domain) {
    if (!S.groupKey) {
        return;
    }
    S.agg.search.open = true;
    S.agg.search.domain = domain;
    if (S.page !== 'group') {
        S.pendingSearch = domain;
        go({group: S.groupKey});
        return;
    }
    loadAgg('search');
}

function setRange(id) {
    S.sel.range = id;
    S.agg.blocked.loaded = false;
    S.agg.domains.loaded = false;
    reload();
    if (S.agg.blocked.open) {
        loadAgg('blocked');
    }
    if (S.agg.domains.open) {
        loadAgg('domains');
    }
}

async function toggleTeachers() {
    try {
        await loadMembers();
        await loadGroupRows();
    } catch (err) {
        toastError(err);
    }
}

// ------------------------------------------------------------------ student page
function dayBody(extra) {
    const body = {user: S.person.user, day: S.sel.day, school: S.sel.school || null};
    if (S.sel.part === 'lesson') {
        const l = lesson(S.sel.day);
        body.start = l[0];
        body.end = l[1];
    } else if (S.sel.part === 'hour') {
        const hr = S.hourStart || currentHour(S.sel.day)[0];
        body.start = hr;
        body.end = hr + 3600;
    }
    return Object.assign(body, extra || {});
}

function showDay(data) {
    S.dayData = data;
    S.person.display = data.display;
    S.person.classes = data.classes || [];
    S.chosenSession = null;
    layoutDay(data);
    refreshDomains();
}

async function loadDay() {
    S.dayLoading = true;
    render();
    try {
        const data = await api('POST', '/query/day', {body: dayBody()});
        showDay(data);
        noteFailures(data.unreachable);
    } catch (err) {
        if (outOfScope(err)) {
            S.person.denied = true;
        } else {
            toastError(err);
        }
    }
    S.dayLoading = false;
    render();
}

async function loadHeat() {
    const start = T.dayStart(T.addDays(S.today, -(HEAT_DAYS - 1)), S.tz);
    const body = {user: S.person.user, since: start, until: now() + 60, resolution: 'hour', school: S.sel.school || null};
    if (S.heatEtags && S.heatUser === S.person.user) {
        body.etags = S.heatEtags;
    }
    try {
        const data = await api('POST', '/query/timeline', {body});
        if (!data.not_modified) {
            S.heatEtags = data.etags;
            S.heatUser = S.person.user;
            S.heat = buildHeat(data.rows || [], S.today);
        }
    } catch (err) {
        if (!outOfScope(err)) {
            toastError(err);
        }
    }
    render();
}

// live: only the minutes from the last one on (domains and totals come whole)
function mergeLive(data) {
    const since = data.minutes.length ? data.minutes[0][0] : null;
    const kept = S.dayData.minutes.filter((m) => since === null || m[0] < since);
    data.minutes = kept.concat(data.minutes);
    showDay(data);
}

async function liveTick() {
    if (S.page !== 'user' || !S.dayData || S.dayLoading) {
        return;
    }
    const cursor = S.dayData.cursor;
    try {
        const data = await api('POST', '/query/day', {body: dayBody(cursor ? {since_minute: cursor} : {})});
        if (!data.not_modified) {
            if (cursor) {
                mergeLive(data);
            } else {
                showDay(data);
            }
        }
    } catch (err) {
        // the next tick tries again
    }
    render();
}

async function openSession(s) {
    if (!s) {
        S.chosenSession = null;
        refreshDomains();
        render();
        return;
    }
    S.chosenSession = s;
    if (s.data) {
        refreshDomains();
        render();
        return;
    }
    render();
    try {
        s.data = await api('POST', '/query/day', {body: dayBody({start: s.start, end: s.end})});
        if (S.chosenSession === s) {
            refreshDomains();
        }
    } catch (err) {
        toastError(err);
    }
    render();
}

async function openDomain(d) {
    const start = T.dayStart(S.sel.day, S.tz);
    const cat = d.category || (d.categories || [])[0];
    const detail = {domain: d.domain, first: d.first, last: d.last, label: cat ? categoryLabel(cat) : '', rows: [], loading: true};
    S.domainDetail = detail;
    render();
    try {
        const data = await api('POST', '/query/timeline', {body: {user: S.person.user, since: start,
            until: T.dayStart(T.addDays(S.sel.day, 1), S.tz), resolution: 'minute', domain: d.domain, school: S.sel.school || null}});
        detail.rows = data.rows || [];
    } catch (err) {
        toastError(err);
    }
    detail.loading = false;
    render();
}

function goDay(day) {
    go({user: S.person.user, group: S.groupKey || null, day});
}

function canGoBack() {
    return !S.oldest || S.sel.day > S.oldest;
}

function setPart(id) {
    S.sel.part = id;
    S.hourStart = null;
    S.domainDetail = {};
    loadDay();
}

function openHour(row, cell) {
    S.hourStart = cell.t;
    S.sel.part = 'hour';
    if (row.day !== S.sel.day) {
        S.pendingHour = cell.t;
        goDay(row.day);
    } else {
        loadDay();
    }
}

// ------------------------------------------------------------------ export
async function exportCsv() {
    let body;
    if (S.page === 'user') {
        const r = dayBody();
        // as in the WebUI: the day (or part) of the class the page came from, else the scope
        body = {since: r.start || T.dayStart(S.sel.day, S.tz), until: r.end || T.dayStart(T.addDays(S.sel.day, 1), S.tz),
            school: S.sel.school || null, group: S.group};
    } else {
        body = groupBody();
    }
    S.busy = true;
    render();
    try {
        const data = await api('POST', '/export', {body});
        const blob = new Blob([data.csv || ''], {type: 'text/csv;charset=utf-8'});
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = 'internetnutzung.csv';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    } catch (err) {
        toastError(err);
    }
    S.busy = false;
    render();
}

// ------------------------------------------------------------------ live updates (E4)
let live = null;
let liveSince = 0;
function stopLive() {
    if (live) {
        clearInterval(live);
        live = null;
    }
}
function toggleLive() {
    stopLive();
    S.liveEnded = false;
    if (S.sel.live) {
        liveSince = now();
        const seconds = S.page === 'user' ? USER_LIVE : GROUP_LIVE;
        live = setInterval(() => {
            if (now() - liveSince > LIVE_MAX) {
                stopLive();
                S.sel.live = false;
                S.liveEnded = true;
                render();
                return;
            }
            if (document.hidden || S.busy) {
                return;  // paused while the tab is not visible
            }
            if (S.page === 'user') {
                liveTick();
            } else if (S.page === 'group') {
                loadGroupRows();
            }
        }, seconds * 1000);
    }
    render();
}

function reload() {
    if (S.page === 'group') {
        loadGroupRows();
    } else if (S.page === 'user') {
        loadDay();
    }
}

// ------------------------------------------------------------------ route -> page
function findGroup(key) {
    const i = key.indexOf(':');
    return i < 0 ? null : {kind: key.substring(0, i), name: key.substring(i + 1)};
}

function applyRoute() {
    if (S.denied || S.loadError) {
        render();
        return;
    }
    const p = params();
    const previousPage = S.page;
    const previousUser = S.person.user;
    stopLive();
    S.sel.live = false;
    S.groupKey = p.group || '';
    S.group = p.group ? findGroup(p.group) : null;
    S.today = T.dayOf(now(), S.tz);
    S.yesterday = T.addDays(S.today, -1);
    if (p.user) {
        S.page = 'user';
        S.person = {user: String(p.user).toLowerCase(), display: p.user, classes: []};
        S.sel.day = /^\d{4}-\d{2}-\d{2}$/.test(p.day || '') ? p.day : S.today;
        S.dayStartT = T.dayStart(S.sel.day, S.tz);
        S.dateInput.value = S.sel.day;
        S.domainDetail = {};
        S.dayData = null;
        if (S.pendingHour) {
            S.hourStart = S.pendingHour;
            S.pendingHour = null;
            S.sel.part = 'hour';
        } else if (previousPage !== 'user' || previousUser !== S.person.user) {
            S.sel.part = 'day';
            S.hourStart = null;
        }
        loadDay();
        if (previousUser !== S.person.user || !S.heat.length) {
            S.heat = buildHeat([], S.today);
            loadHeat();
        }
    } else if (S.group) {
        S.page = 'group';
        S.rows = [];
        S.loadedRows = false;
        S.sort = {key: null, reverse: false};
        S.agg.blocked = {open: false, rows: []};
        S.agg.domains = {open: false, rows: [], background: false};
        S.agg.search = {open: S.agg.search.open, rows: [], domain: S.agg.search.domain};
        loadMembers().then(async () => {
            await loadGroupRows();
            if (S.pendingSearch) {
                S.pendingSearch = null;
                loadAgg('search');
            }
        }, toastError);
    } else {
        S.page = 'start';
        noteFailures([]);
    }
    window.scrollTo(0, 0);
    render();
}

async function loadScope() {
    try {
        const data = await api('GET', '/scope', {query: {school: S.sel.school || null}});
        S.info = data;
        S.tz = data.timezone || 'Europe/Berlin';
        S.oldest = data.oldest || null;
        S.loaded = true;
        S.loadError = '';
        noteFailures(data.unreachable);
    } catch (err) {
        S.loaded = true;
        const e = (err && err.data && err.data.error) || '';
        if (err.status === 403 && (e === 'scope' || e === 'role' || !e)) {
            S.denied = true;  // a student or another role: no further requests
        } else {
            S.loadError = errorText(err);
        }
    }
    render();
}

// ------------------------------------------------------------------ views
function failuresLine() {
    if (!S.failures.length) {
        return null;
    }
    return h('div', {class: 'alert alert-warning compact', test: 'alert-failures'},
        icon('warn'), ' ' + S.failures.length + ' Proxy-Server lieferte(n) keine Daten für diese Ansicht. ',
        act('btn-failures-toggle', 'Details', () => { S.showFailures = !S.showFailures; render(); }),
        S.showFailures ? h('ul', {}, S.failures.map((f) => h('li', {}, f.connection + ': ' + failureText(f)))) : null);
}

function startPage() {
    const info = S.info;
    const groups = (info.groups || []).filter((g) => {
        const f = (S.tiles.filter || '').toLowerCase();
        return !f || String(g.name || '').toLowerCase().indexOf(f) >= 0;
    });
    return h('div', {test: 'page-start'},
        info.is_global ? h('div', {class: 'toolbar'},
            h('label', {}, 'Schule'),
            h('select', {class: 'input', test: 'sel-school', value: S.sel.school, on: {change: (e) => { S.sel.school = e.target.value; changeSchool(); }}},
                h('option', {value: ''}, '-- Schule wählen --'), (info.schools || []).map((s) => h('option', {value: s}, s)))) : null,
        info.is_global && !S.sel.school ? alert('info', 'Bitte eine Schule wählen, um ihre Klassen und Schülerinnen und Schüler zu sehen.') : null,
        !info.is_global || S.sel.school ? [
            h('div', {class: 'typeahead'},
                h('span', {class: 'input-icon'}, icon('search'),
                    textInput('in-people', S.people, 'query', {placeholder: 'Schülerin oder Schüler suchen (Name oder Anmeldename)', class: 'input-wide', onInput: findPeople,
                        onEnter: () => { if (S.people.results.length) { openPerson(S.people.results[0]); } }})),
                S.people.open && S.people.results.length ? h('ul', {class: 'typeahead-list', test: 'list-people'},
                    S.people.results.map((p) => h('li', {}, h('button', {type: 'button', test: 'people-' + p.user, on: {click: () => openPerson(p)}},
                        p.display + ' (' + p.user + ')', (p.classes || []).length ? h('span', {class: 'muted'}, ' · ' + p.classes.join(', ')) : null)))) : null,
                S.people.open && !S.people.results.length && S.people.query.trim().length >= 2 ? h('div', {class: 'typeahead-empty muted'}, 'Keine Treffer.') : null),
            info.role === 'teacher' && !(info.groups || []).length ? alert('info', 'Sie sind in keiner Klasse und keinem Projekt mit Schülerinnen und Schülern. ',
                'Klassen treten Sie in der linuxmuster-Schulkonsole unter „Einschreiben“ bei.') : null,
            (info.groups || []).length ? h('div', {},
                h('div', {class: 'toolbar'},
                    h('h2', {}, info.role === 'teacher' ? 'Meine Klassen und Projekte' : 'Klassen und Projekte'),
                    (info.groups || []).length > 12 ? h('div', {class: 'toolbar-right'}, textInput('in-tiles-filter', S.tiles, 'filter', {placeholder: 'Klassen filtern', onInput: render})) : null),
                h('div', {class: 'tiles', test: 'tiles'}, groups.map((g) => link('tile-' + g.kind + '-' + g.name, {group: g.kind + ':' + g.name},
                    [h('strong', {}, (g.kind === 'project' ? '◆ ' : '') + g.name), h('br'), h('span', {class: 'muted'}, icon('users'), ' ' + g.students)],
                    {class: 'tile'})))) : null,
            h('p', {class: 'muted'},
                info.role === 'teacher' ? 'Angezeigt werden nur Schülerinnen und Schüler Ihrer Klassen und Projekte. ' : '',
                'Jeder Abruf wird protokolliert.'),
        ] : null);
}

function sortHead(key, text, right) {
    const arrow = S.sort.key === key ? (S.sort.reverse ? ' ▾' : ' ▴') : '';
    return h('th', {class: right ? 'right' : ''}, h('button', {type: 'button', class: 'th-sort', test: 'sort-' + key, on: {click: () => sortBy(key)}}, text + arrow));
}

function aggPanel(kind, title, body) {
    const a = S.agg[kind];
    return h('div', {class: 'panel', test: 'agg-' + kind},
        h('div', {class: 'panel-heading clickable', test: 'agg-toggle-' + kind, on: {click: () => toggleAgg(kind)}},
            h('div', {class: 'heading-main'}, icon(a.open ? 'down' : 'right'), ' ' + title)),
        a.open ? h('div', {class: 'panel-body'}, body()) : null);
}

function domainCell(d, test) {
    return act(test, d.domain, () => searchFor(d.domain), {title: 'Wer war auf dieser Domain?'});
}

function groupPage() {
    const g = S.group || {};
    const rows = sortedRows();
    return h('div', {test: 'page-group'},
        h('div', {class: 'toolbar'},
            link('btn-back-overview', {}, [icon('back'), ' Übersicht'], {class: 'btn btn-default btn-sm'}),
            h('strong', {class: 'detail-title'}, (g.kind === 'project' ? 'Projekt ' : 'Klasse ') + g.name),
            h('span', {class: 'muted'}, '(' + S.members.length + ')'),
            h('div', {class: 'toolbar-right'},
                h('div', {class: 'btn-group'}, GROUP_RANGES.map(([id, text]) => button('btn-range-' + id, text, () => setRange(id),
                    {small: true, class: S.sel.range === id ? 'active' : ''}))),
                h('span', {title: 'Alle 60 Sekunden neu laden, solange die Seite sichtbar ist'},
                    checkbox('chk-live', S.sel, 'live', 'Live', toggleLive)),
                button('btn-reload', '', reload, {small: true, icon: 'sync', title: 'Neu laden'}),
                S.busy ? spinner() : null,
                S.info.can_export ? button('btn-export', 'CSV exportieren', exportCsv, {small: true, icon: 'csv'}) : null)),
        h('p', {class: 'muted'}, S.rangeText || ''),
        S.liveEnded ? h('p', {class: 'muted'}, 'Live-Aktualisierung nach 15 Minuten beendet.') : null,
        h('div', {class: 'toolbar'},
            textInput('in-table-filter', S.tableFilter, 'text', {placeholder: 'Nach Namen filtern', onInput: render}),
            checkbox('chk-active-only', S.tableFilter, 'activeOnly', 'nur mit Aktivität', render),
            checkbox('chk-blocked-only', S.tableFilter, 'blockedOnly', 'nur mit gesperrten Versuchen', render),
            S.info.role !== 'teacher' ? h('span', {}, checkbox('chk-teachers', S.sel, 'teachers', 'Lehrkräfte anzeigen', toggleTeachers),
                S.teachersHidden && !S.sel.teachers ? h('span', {class: 'muted'}, ' (' + S.teachersHidden + ')') : null) : null),
        h('div', {class: 'table-wrap'}, h('table', {class: 'table table-hover', test: 'table-members'},
            h('tr', {}, h('th', {class: 'w1'}), sortHead('display', 'Name'), sortHead('user', 'Anmeldename'), sortHead('last', 'Zuletzt aktiv', true),
                sortHead('requests', 'Anfragen', true), sortHead('blocked', 'Gesperrt', true)),
            rows.map((r) => h('tr', {test: 'member-' + r.user},
                h('td', {}, h('span', {class: ['dot', r.active_now ? 'dot-on' : ''], title: r.active_now ? 'in den letzten 5 Minuten aktiv' : ''})),
                h('td', {}, link('link-user-' + r.user, {user: r.user, group: S.groupKey}, r.display), ' ', r.role === 'teacher' ? label('Lehrkraft', 'default') : null),
                h('td', {class: 'muted'}, r.user),
                h('td', {class: 'right'}, r.last ? T.time(r.last, S.tz, 'time') : '–'),
                h('td', {class: 'right'}, T.num(r.requests)),
                h('td', {class: 'right'}, r.blocked ? label(T.num(r.blocked), 'danger') : '0'))))),
        S.loadedRows && !S.anyActivity ? h('p', {class: 'muted'}, 'In diesem Zeitraum noch keine Internetnutzung in dieser Klasse.') : null,
        aggPanel('blocked', 'Gesperrte Versuche der Klasse', () => {
            const a = S.agg.blocked;
            return [a.loading ? spinner() : null,
                a.loaded && !a.rows.length ? h('p', {class: 'muted'}, 'Keine gesperrten Versuche in diesem Zeitraum.') : null,
                a.rows.length ? h('table', {class: 'table', test: 'table-agg-blocked'},
                    h('tr', {}, h('th', {}, 'Domain'), h('th', {}, 'Kategorie'), h('th', {class: 'right'}, 'Schüler'), h('th', {class: 'right'}, 'Gesperrt')),
                    a.rows.map((d) => h('tr', {},
                        h('td', {}, domainCell(d, 'agg-blocked-' + d.domain)),
                        h('td', {}, d.category ? label(categoryLabel(d.category), 'default') : null),
                        h('td', {class: 'right'}, T.num(d.users)),
                        h('td', {class: 'right'}, T.num(d.blocked))))) : null];
        }),
        aggPanel('domains', 'Häufigste Domains der Klasse', () => {
            const a = S.agg.domains;
            return [checkbox('chk-agg-background', a, 'background', 'Hintergrunddienste zeigen (Werbung, Tracking, Telemetrie)', () => loadAgg('domains')),
                a.loading ? spinner() : null,
                a.rows.length ? h('table', {class: 'table', test: 'table-agg-domains'},
                    h('tr', {}, h('th', {}, 'Domain'), h('th', {}, 'Kategorie'), h('th', {class: 'right'}, 'Schüler'), h('th', {class: 'right'}, 'Anfragen'), h('th', {class: 'right'}, 'Gesperrt')),
                    a.rows.map((d) => {
                        const cat = d.category || (d.categories || [])[0];
                        return h('tr', {},
                            h('td', {}, domainCell(d, 'agg-domains-' + d.domain)),
                            h('td', {}, cat ? label(categoryLabel(cat), 'default') : null),
                            h('td', {class: 'right'}, T.num(d.users)),
                            h('td', {class: 'right'}, T.num(d.requests)),
                            h('td', {class: 'right'}, d.blocked ? label(T.num(d.blocked), 'danger') : null));
                    })) : null];
        }),
        aggPanel('search', 'Wer war auf …?', () => {
            const a = S.agg.search;
            return [h('div', {class: 'toolbar'},
                textInput('in-search-domain', a, 'domain', {placeholder: 'z. B. example.org (mit Subdomains)', class: 'input-wide', onEnter: () => loadAgg('search')}),
                button('btn-search-domain', 'Suchen', () => loadAgg('search'), {kind: 'primary', icon: 'search'})),
            a.loading ? spinner() : null,
            a.loaded && !a.rows.length ? h('p', {class: 'muted'}, 'Niemand aus Ihrem Bereich war in diesem Zeitraum auf dieser Domain.') : null,
            a.rows.length ? h('table', {class: 'table', test: 'table-agg-search'},
                h('tr', {}, ['Name', 'Anfragen', 'Gesperrt', 'Erster Aufruf', 'Letzter Aufruf', 'Domains'].map((t, i) => h('th', {class: i === 1 || i === 2 ? 'right' : ''}, t))),
                a.rows.map((u) => h('tr', {},
                    h('td', {}, link('search-user-' + u.user, {user: u.user, group: S.groupKey}, u.display || u.user)),
                    h('td', {class: 'right'}, T.num(u.requests)),
                    h('td', {class: 'right'}, u.blocked ? label(T.num(u.blocked), 'danger') : null),
                    h('td', {}, T.time(u.first, S.tz, 'short')),
                    h('td', {}, T.time(u.last, S.tz, 'short')),
                    h('td', {class: 'muted'}, (u.domains || []).join(', '))))) : null];
        }));
}

function userPage() {
    if (S.person.denied) {
        return h('div', {test: 'page-user'},
            h('div', {class: 'toolbar'}, link('btn-back', S.groupKey ? {group: S.groupKey} : {}, [icon('back'), ' Zurück'], {class: 'btn btn-default btn-sm'})),
            alert('danger', 'Diese Person gehört nicht zu Ihren Klassen.'));
    }
    const dd = S.dayData;
    const tz = S.tz;
    const hasMinutes = dd && (dd.minutes || []).length;
    const out = [
        h('div', {class: 'toolbar'},
            link('btn-back', S.groupKey ? {group: S.groupKey} : {}, [icon('back'), ' ' + (S.groupKey && S.group ? S.group.name : 'Übersicht')], {class: 'btn btn-default btn-sm'}),
            h('strong', {class: 'detail-title'}, S.person.display || S.person.user),
            h('span', {class: 'muted'}, S.person.user + ((S.person.classes || []).length ? ' · ' + S.person.classes.join(', ') : '')),
            h('div', {class: 'toolbar-right'}, S.info.can_export ? button('btn-export', 'CSV exportieren', exportCsv, {small: true, icon: 'csv'}) : null)),
        h('div', {class: 'toolbar'},
            h('div', {class: 'btn-group'},
                button('btn-day-prev', '', () => goDay(T.addDays(S.sel.day, -1)), {small: true, icon: 'back', disabled: !canGoBack(),
                    title: canGoBack() ? '' : 'Ältere Daten sind gelöscht (Aufbewahrung).'}),
                h('span', {class: 'btn btn-default btn-sm day-label', test: 'text-day'}, h('strong', {}, T.time(S.dayStartT, tz, 'weekday'))),
                button('btn-day-next', '', () => goDay(T.addDays(S.sel.day, 1)), {small: true, icon: 'next', disabled: S.sel.day >= S.today})),
            button('btn-day-today', 'Heute', () => goDay(S.today), {small: true}),
            button('btn-day-yesterday', 'Gestern', () => goDay(S.yesterday), {small: true}),
            h('input', {type: 'date', class: 'input input-date', test: 'in-date', value: S.dateInput.value, max: S.today,
                on: {change: (e) => { if (/^\d{4}-\d{2}-\d{2}$/.test(e.target.value)) { goDay(e.target.value); } }}}),
            h('div', {class: 'btn-group'}, DAY_PARTS.map(([id, text]) => button('btn-part-' + id, text, () => setPart(id), {small: true, class: S.sel.part === id ? 'active' : ''}))),
            S.sel.day === S.today ? h('span', {title: 'Alle 30 Sekunden, solange die Seite sichtbar ist, für 15 Minuten'}, checkbox('chk-live', S.sel, 'live', 'Live', toggleLive)) : null,
            S.liveEnded ? h('span', {class: 'muted'}, 'Live-Aktualisierung nach 15 Minuten beendet.') : null),
        S.dayLoading ? spinner() : null,
    ];
    if (dd) {
        const t = dd.totals || {};
        out.push(h('div', {class: 'stats', test: 'day-totals'},
            stat('Aktiv', durationText(t.active_minutes)),
            stat('Sitzungen', String(S.sessions.length)),
            stat('Domains', T.num(t.domains)),
            stat('Gesperrt', T.num(t.blocked), t.blocked ? 'text-danger' : ''),
            stat('Zuletzt aktiv', T.time(t.last, tz, 'time'))));
        if (!hasMinutes) {
            out.push(h('p', {class: 'muted'}, 'An diesem Tag keine Internetnutzung.'));
        }
    }
    if (hasMinutes) {
        out.push(h('div', {class: 'daybar-wrap', test: 'daybar'},
            h('div', {class: 'daybar-axis'}, S.axis.ticks.map((tick) => h('span', {style: {left: tick.left + '%'}}, tick.label))),
            h('div', {class: 'daybar'},
                S.sessions.map((s, i) => h('button', {type: 'button', class: ['session', s === S.chosenSession ? 'chosen' : ''], test: 'session-' + i, title: s.title,
                    style: {left: s.left + '%', width: s.width + '%'}, attrs: {'aria-label': s.title}, on: {click: () => openSession(s)}})),
                S.blockedTicks.map((b) => h('span', {class: 'blocked-tick', title: b.title, style: {left: b.left + '%'}}))),
            h('div', {class: 'small muted'},
                S.sessions.map((s, i) => [act('session-link-' + i, T.time(s.start, tz, 'time') + '–' + T.time(s.end, tz, 'time'), () => openSession(s)), ' ']),
                '(eine Sitzung anklicken zeigt ihre Domains)')));
        const dd2 = S.domainDetail;
        out.push(h('div', {class: 'columns'},
            h('div', {class: 'col-main'},
                h('p', {},
                    S.chosenSession ? h('strong', {}, 'Domains der Sitzung ' + T.time(S.chosenSession.start, tz, 'time') + '–' + T.time(S.chosenSession.end, tz, 'time')) :
                        h('strong', {}, 'Häufigste Domains'), ' ',
                    S.chosenSession ? act('btn-session-all', 'ganzen Zeitraum zeigen', () => openSession(null)) : null),
                checkbox('chk-background', S.sel, 'background', 'Hintergrunddienste zeigen (Werbung, Tracking, Telemetrie)', () => { refreshDomains(); render(); }),
                h('table', {class: 'table table-hover', test: 'table-day-domains'},
                    h('tr', {}, h('th', {}, 'Domain'), h('th', {class: 'right'}, 'Aktive Minuten'), h('th', {class: 'right'}, 'Anfragen'), h('th', {class: 'right'}, 'Gesperrt')),
                    S.domainsShown.rows.map((d) => {
                        const cat = d.category || (d.categories || [])[0];
                        return h('tr', {class: d.domain === dd2.domain ? 'selected' : ''},
                            h('td', {}, act('domain-' + d.domain, d.domain, () => openDomain(d)), ' ', cat ? label(categoryLabel(cat), d.blocked ? 'danger' : 'default') : null),
                            h('td', {class: 'right'}, T.num(d.minutes)),
                            h('td', {class: 'right'}, T.num(d.requests)),
                            h('td', {class: 'right'}, d.blocked ? label(T.num(d.blocked), 'danger') : null));
                    })),
                S.domainsShown.other && S.domainsShown.other.count ? h('p', {class: 'muted'}, 'Weitere Domains: ' + T.num(S.domainsShown.other.count)) : null),
            h('div', {class: 'col-side', test: 'domain-detail'},
                !dd2.domain ? h('p', {class: 'muted'}, 'Eine Domain anklicken: wann genau sie genutzt wurde.') : [
                    h('p', {}, h('strong', {}, dd2.domain), ' ', dd2.label ? label(dd2.label, 'default') : null),
                    h('p', {class: 'muted'}, T.time(dd2.first, tz, 'time') + '–' + T.time(dd2.last, tz, 'time') + ' · ' + dd2.rows.length + ' aktive Minuten'),
                    dd2.loading ? spinner() : null,
                    h('div', {class: 'scroll-area', attrs: {'data-keep-scroll': 'domain-minutes'}}, h('table', {class: 'table'},
                        dd2.rows.map((m) => h('tr', {}, h('td', {}, T.time(m.t, tz, 'time')), h('td', {class: 'right'}, T.num(m.requests)),
                            h('td', {}, m.blocked ? label('gesperrt', 'danger') : null))))),
                    S.groupKey ? h('p', {}, act('btn-who-else', [icon('users'), ' Wer aus der Klasse war noch auf dieser Domain?'], () => searchFor(dd2.domain))) : null,
                ])));
    }
    out.push(h('h2', {class: 'heat-title'}, 'Letzte 7 Tage ', h('small', {class: 'muted'}, 'Anfragen je Stunde, roter Rand: gesperrte Versuche; eine Stunde anklicken öffnet sie')));
    out.push(h('div', {class: 'table-wrap'}, h('table', {class: 'heat', test: 'heatmap'},
        h('tr', {}, h('td'), Array.from({length: 24}, (_, hh) => h('td', {class: 'muted center'}, String(hh)))),
        S.heat.map((row) => h('tr', {},
            h('td', {class: ['muted', 'nowrap', row.day === S.sel.day ? 'bold' : '']}, row.label),
            row.cells.map((c) => h('td', {}, h('button', {type: 'button', class: ['heat-cell', c.blocked ? 'heat-blocked' : ''], test: 'heat-' + row.day + '-' + c.hour,
                title: c.title, disabled: !c.requests, style: {backgroundColor: c.color}, attrs: {'aria-label': c.title},
                on: {click: () => openHour(row, c)}}))))))));
    return h('div', {test: 'page-user'}, out);
}

function stat(title, value, cls) {
    return h('div', {class: 'stat'}, h('div', {class: 'muted'}, title), h('strong', {class: cls || ''}, value));
}

function page() {
    const head = h('div', {class: 'page-head'}, h('h1', {}, icon('users'), ' Internetnutzung'));
    if (!S.loaded) {
        return h('div', {class: 'page'}, head, spinner());
    }
    if (S.denied) {
        return h('div', {class: 'page'}, head, h('div', {test: 'page-denied'},
            alert('danger', h('strong', {}, 'Kein Zugriff. '), 'Die Internetnutzung steht Lehrkräften (für ihre Klassen und Projekte), Schul-Administratoren und Global-Administratoren zur Verfügung.')));
    }
    if (S.loadError) {
        return h('div', {class: 'page'}, head, alert('danger', S.loadError));
    }
    let body = startPage();
    if (S.page === 'group') {
        body = groupPage();
    } else if (S.page === 'user') {
        body = userPage();
    }
    return h('div', {class: 'page'}, head, failuresLine(), body);
}

S.sel.school = params().school || '';
render();
loadScope().then(applyRoute);
