// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// The management page "Squid-Proxy" of the edulution plugin (global administrators only; the
// server checks the role on every request). Servers and instances, the settings and the access
// log of the internet use, and the school server / directory settings of the plugin.

import {h, icon, spinner, mount, dialog, toast, textInput, checkbox, select, field, button, label, alert} from './dom.js';
import {BASE} from './api.js';
import * as F from './fmt.js';
import {
    S, API, api, enc, render, setRender, errorText, fail, fieldErrors, fieldHint, yesNo, connByName, connLabel,
    schoolOrder, copy, confirmBox, confirmDialog, menu,
} from './manage-core.js';
import * as D from './detail.js';
import * as SETUP from './setup.js';

const NAME_FIELDS = ['school', 'role'];
const TEXT_FIELDS = ['ad_group', 'internet_group', 'realm', 'visible_hostname', 'school_subnets', 'keytab_secret', 'image'];
const NUMBER_FIELDS = ['http_port', 'cache_size_mb', 'log_retention_days', 'krb5_clockskew_seconds'];
// Same rules as webui/lmn_squid/connections.py, checked here first for a readable message.
const CONN_NAME_RE = /^[a-z0-9][a-z0-9-]{0,31}$/;
const TOKEN_RE = /^[\x21-\x7e]{16,512}$/;
const FINGERPRINT_RE = /^[0-9a-f]{64}$/;
const SECTIONS = ['servers', 'activity', 'audit', 'settings'];

// ------------------------------------------------------------------ view mode (per browser)
const VIEW_KEY = 'lmn_squid.view';
try {
    S.view.mode = localStorage.getItem(VIEW_KEY) === 'school' ? 'school' : 'server';
} catch (e) {
    S.view.mode = 'server';
}
function setView(mode) {
    S.view.mode = mode === 'school' ? 'school' : 'server';
    try {
        localStorage.setItem(VIEW_KEY, S.view.mode);
    } catch (e) {
        // private mode: the choice lasts for this page only
    }
    rebuildGroups();
    render();
}

// ------------------------------------------------------------------ routing (?section, ?conn&name&tab)
export function route() {
    const p = new URLSearchParams(location.search);
    const out = {};
    p.forEach((v, k) => { out[k] = v; });
    return out;
}
export function setRoute(params, replace) {
    const p = new URLSearchParams();
    Object.keys(params || {}).forEach((k) => {
        if (params[k]) {
            p.set(k, params[k]);
        }
    });
    const url = location.pathname + (p.toString() ? '?' + p.toString() : '');
    if (replace) {
        history.replaceState(null, '', url);
    } else {
        history.pushState(null, '', url);
    }
}

function setSection(name) {
    S.section = SECTIONS.indexOf(name) >= 0 ? name : 'servers';
    setRoute(S.section === 'servers' ? {} : {section: S.section});
    if (S.section === 'activity') {
        S.connections.forEach((c) => loadActivity(c.name));
    } else if (S.section === 'audit' && !S.audit.loaded) {
        loadAudit(0);
    } else if (S.section === 'settings') {
        SETUP.loadSettings();
    }
    render();
}

window.addEventListener('popstate', () => {
    const r = route();
    if (!r.conn) {
        S.detail = null;
        S.section = SECTIONS.indexOf(r.section) >= 0 ? r.section : 'servers';
    } else if (S.detail && S.detail.conn.name === r.conn && S.detail.inst.name === r.name) {
        if (r.tab && r.tab !== S.detail.tab && D.TABS.indexOf(r.tab) >= 0) {
            D.loadTab(r.tab);
        }
    } else {
        openRoutedDetail();
    }
    render();
});

window.addEventListener('beforeunload', (e) => {
    if (D.filterDirty()) {
        e.preventDefault();
        e.returnValue = '';
    }
});

// ------------------------------------------------------------------ servers
export async function load() {
    S.loadError = null;
    render();
    try {
        const data = await api('GET', '/connections');
        S.connections = data.filter((c) => !c.broken);
        S.broken = data.filter((c) => c.broken);
        S.loaded = true;
        rebuildGroups();
        render();
        S.connections.forEach((c) => loadServer(c.name));
    } catch (err) {
        S.loaded = true;
        S.loadError = errorText(err);
        render();
    }
}

// Each server on its own request: one that is down never holds up the others.
export async function loadServer(name) {
    const server = S.servers[name] || {};
    server.loading = true;
    S.servers[name] = server;
    render();
    try {
        const data = await api('GET', '/' + enc(name) + '/overview');
        server.loading = false;
        server.error = null;
        server.version = data.version;
        server.instances = data.instances || [];
        rebuildGroups();
        render();
        loadActivity(name);
        openRoutedDetail();
        return server.instances;
    } catch (err) {
        server.loading = false;
        server.error = errorText(err);
        server.instances = [];
        rebuildGroups();
        render();
        return [];
    }
}

// One group per school: its instances from every server, plus schools named in a
// connection's school tags that have no instance yet.
export function rebuildGroups() {
    const bySchool = {};
    const add = (school) => {
        if (!bySchool[school]) {
            bySchool[school] = {school, rows: []};
        }
        return bySchool[school];
    };
    const down = [];
    S.connections.forEach((conn) => {
        if (S.filter.server && S.filter.server !== conn.name) {
            return;
        }
        const server = S.servers[conn.name] || {};
        if (server.error) {
            down.push(conn);
        }
        (conn.schools || []).forEach((s) => add(s));
        (server.instances || []).forEach((inst) => {
            add(inst.school).rows.push({key: conn.name + '/' + inst.name, conn, inst});
        });
    });
    S.groups = Object.keys(bySchool).sort(schoolOrder).filter((s) => !S.filter.school || s === S.filter.school).map((s) => {
        const g = bySchool[s];
        g.rows.sort((x, y) => (x.inst.name === y.inst.name ?
            (x.conn.display_name < y.conn.display_name ? -1 : 1) : (x.inst.name < y.inst.name ? -1 : 1)));
        return g;
    });
    S.downServers = down;
    const seen = {};
    S.connections.forEach((conn) => {
        (conn.schools || []).forEach((s) => { seen[s] = true; });
        ((S.servers[conn.name] || {}).instances || []).forEach((i) => { seen[i.school] = true; });
    });
    S.schoolList = Object.keys(seen).sort(schoolOrder);
}

function serverVisible(conn) {
    if (S.filter.server && S.filter.server !== conn.name) {
        return false;
    }
    if (!S.filter.school || (conn.schools || []).indexOf(S.filter.school) >= 0) {
        return true;
    }
    return ((S.servers[conn.name] || {}).instances || []).some((i) => i.school === S.filter.school);
}

function instanceVisible(inst) {
    return !!inst && (!S.filter.school || inst.school === S.filter.school);
}

// label kind of a container state: green healthy/running, orange starting or unhealthy, red
// stopped or a problem, grey unknown or no container
export function stateClass(inst) {
    const s = inst && inst.state;
    if (s && s.problem) {
        return 'danger';
    }
    if (!s || !s.exists) {
        return 'default';
    }
    if (!s.running) {
        return 'danger';
    }
    if (s.health && s.health !== 'healthy') {
        return 'warning';
    }
    return 'success';
}

export function stateText(inst) {
    const s = inst && inst.state;
    if (!s) {
        return 'unbekannt';
    }
    if (s.problem === 'keytab') {
        return 'Keytab fehlt';
    }
    if (!s.exists) {
        return 'kein Container';
    }
    if (!s.running) {
        return 'gestoppt';
    }
    return {healthy: 'läuft, gesund', unhealthy: 'läuft, nicht gesund', starting: 'läuft, startet'}[s.health] || 'läuft';
}

export function problemText(problem) {
    return {
        keytab: 'Die Keytab-Datei fehlt auf dem Proxy-Host oder ist unbrauchbar. Den Knopf „Keytab“ des Servers benutzen oder sie von Hand ablegen (docs/keytab-and-dns.md), dann die Instanz starten.',
    }[problem] || 'Der Proxy-Server meldet ein Problem:';
}

async function serverOp(conn, op) {
    const text = op === 'update-all' ?
        'Alle Instanzen dieses Servers auf das gepflegte Image aktualisieren? Jede Instanz rollt für sich zurück, wenn sie nicht hochkommt.' :
        'Alle Instanzdefinitionen dieses Servers neu anwenden?';
    if (!await confirmBox(text, 'Jetzt ausführen')) {
        return;
    }
    const server = S.servers[conn.name];
    server.busy = true;
    render();
    try {
        const data = await api('POST', '/' + enc(conn.name) + '/' + op, {body: {}});
        server.busy = false;
        const failed = data.failed || (data.results || []).filter((r) => r.error || r.failed_image).map((r) => r.name);
        // update-all never downgrades (cold recheck N1)
        const kept = (data.results || []).filter((r) => r.kept).map((r) => r.name);
        if (kept.length) {
            toast('Auf ihrem Image belassen (das gepflegte Image ist älter oder hat den Filter bzw. die Internetnutzung nicht, die sie verwenden): ' + kept.join(', '), 'warning');
        }
        if (failed.length) {
            toast('Fehlgeschlagene Instanzen: ' + failed.join(', '), 'warning');
        } else if (!kept.length) {
            toast('Erledigt.', 'success');
        }
    } catch (err) {
        server.busy = false;
        fail(err);
    }
    loadServer(conn.name);
}

async function testConnection(conn) {
    try {
        const data = await api('GET', '/' + enc(conn.name) + '/test');
        toast('Verbindung funktioniert, Version ' + data.version, 'success');
    } catch (err) {
        fail(err);
    }
}

// ------------------------------------------------------------------ connections
function addConnection() {
    S.connForm = {mode: 'add', data: {schools: ''}, errors: {}};
    render();
}

function editConnection(conn) {
    const data = copy(conn);
    data.schools = (conn.schools || []).join(', ');
    data.token = '';
    S.connForm = {mode: 'edit', data, errors: {}, original: {url: conn.url, fingerprint: conn.fingerprint}};
    render();
}

function checkConnection(form) {
    const errors = {};
    const d = form.data;
    if (form.mode === 'add' && !CONN_NAME_RE.test(d.name || '')) {
        errors.name = fieldHint('name');
    }
    const url = (d.url || '').trim();
    if (!/^https:\/\/[^/?#@]+\/?$/.test(url) && !/^http:\/\/(127\.[0-9.]+|localhost|\[::1\])(:[0-9]+)?\/?$/.test(url)) {
        errors.url = fieldHint('url');
    }
    const token = d.token || '';
    const fp = (d.fingerprint || '').replace(/[\s:]/g, '').toLowerCase();
    if ((form.mode === 'add' || token) && !TOKEN_RE.test(token)) {
        errors.token = fieldHint('token');
    } else if (form.mode === 'edit' && !token && form.original &&
            (url.replace(/\/$/, '') !== form.original.url || fp !== form.original.fingerprint)) {
        errors.token = fieldHint('token_reentry');  // the stored token goes only to its server
    }
    if (fp && !FINGERPRINT_RE.test(fp)) {
        errors.fingerprint = fieldHint('fingerprint');
    }
    if ((d.display_name || '').length > 64) {
        errors.display_name = fieldHint('display_name');
    }
    return errors;
}

async function saveConnection() {
    const form = S.connForm;
    form.error = null;
    form.errors = checkConnection(form);
    if (Object.keys(form.errors).length) {
        form.error = 'Bitte die markierten Felder korrigieren.';
        render();
        return;
    }
    const body = {
        name: form.data.name,
        display_name: form.data.display_name,
        url: (form.data.url || '').trim(),
        token: form.data.token || '',
        fingerprint: form.data.fingerprint || '',
        schools: form.data.schools || '',
        fqdn: (form.data.fqdn || '').trim(),
    };
    form.busy = true;
    render();
    try {
        if (form.mode === 'add') {
            await api('POST', '/connections', {body});
        } else {
            await api('PUT', '/connections/' + enc(form.data.name), {body});
        }
        form.data.token = '';
        toast('Verbindung gespeichert.', 'success');
        S.connForm = null;
        load();
    } catch (err) {
        form.busy = false;
        form.errors = fieldErrors(err);
        form.error = errorText(err);
        render();
    }
}

function connFormDialog() {
    const form = S.connForm;
    if (!form) {
        return null;
    }
    const d = form.data;
    const e = form.errors || {};
    const close = () => {
        S.connForm = null;
        render();
    };
    return dialog('dlg-connection', form.mode === 'add' ? 'Proxy-Server hinzufügen' : 'Proxy-Server bearbeiten', [
        form.error ? alert('danger', form.error) : null,
        field('Name (Kennung)', form.mode === 'edit' ?
            h('p', {class: 'static'}, h('strong', {}, d.name), ' ', h('span', {class: 'muted'}, '(nicht änderbar)')) :
            textInput('in-conn-name', d, 'name', {placeholder: 'z. B. schule-a'}),
        'Kleinbuchstaben, Ziffern und Bindestriche, höchstens 32 Zeichen.', e.name),
        field('Anzeigename', textInput('in-conn-display', d, 'display_name', {placeholder: 'z. B. Proxy Schule A'}), null, e.display_name),
        field('API-URL', textInput('in-conn-url', d, 'url', {placeholder: 'z. B. https://10.0.0.5:8443'}),
            'https:// mit Adresse und Port des TLS-Listeners (tls_bind_host, tls_bind_port).', e.url),
        field('API-Token', textInput('in-conn-token', d, 'token', {type: 'password', autocomplete: 'new-password'}),
            form.mode === 'edit' && d.token_set ? 'Ein Token ist gesetzt. Leer lassen, um es zu behalten.' :
                (form.mode === 'add' ? 'api_token aus /etc/linuxmuster-squid/config.yml auf dem Proxy-Host.' : null), e.token),
        field('Zertifikats-Fingerprint (SHA-256)', textInput('in-conn-fingerprint', d, 'fingerprint', {placeholder: 'z. B. AB:CD:EF:...'}),
            'Ausgabe von "lmnsquid tls fingerprint" auf dem Proxy-Host. Leer: das Zertifikat muss von den System-CAs vertraut werden.', e.fingerprint),
        field('Schulen (optional, nur zum Filtern)', textInput('in-conn-schools', d, 'schools', {placeholder: 'z. B. default-school, one'}), null, e.schools),
        field('Hostname (FQDN) des Proxys', textInput('in-conn-fqdn', d, 'fqdn', {placeholder: 'z. B. proxy.schule.example'}),
            'Optional: Keytab, neue Instanzen und das Deaktivieren des Dienstkontos verwenden ihn.', e.fqdn),
    ], [
        spinner(!!form.busy),
        button('btn-conn-save', 'Speichern', saveConnection, {kind: 'primary', disabled: form.busy}),
        button('btn-conn-cancel', 'Abbrechen', close, {kind: 'flat'}),
    ]);
}

// ------------------------------------------------------------------ instances
async function withSchema(connName) {
    try {
        const data = await api('GET', '/' + enc(connName) + '/schema');
        return (data && data.instance) || null;
    } catch (err) {
        fail(err);
        return null;
    }
}

function schemaDefault(form, f) {
    const schema = form && form.schema;
    const prop = schema && schema.properties && schema.properties[f];
    return prop ? prop.default : undefined;
}

// Create asks for the server unless it is clear: given, the server filter, the only
// connection, or from a school panel the one connection tagged with that school.
export function createInstance(connName, school) {
    let target = connName || S.filter.server || '';
    if (!target && school) {
        const tagged = S.connections.filter((c) => (c.schools || []).indexOf(school) >= 0);
        target = tagged.length === 1 ? tagged[0].name : '';
    }
    if (!target && S.connections.length === 1) {
        target = S.connections[0].name;
    }
    const data = {access_log_enabled: true};
    if (school) {
        data.school = school;
    }
    S.instForm = {mode: 'create', conn: target, data, errors: {}};
    if (target) {
        changeTarget();
    }
    render();
}

// The real defaults of the API as values (port, cache, retention, clock skew).
async function changeTarget() {
    const form = S.instForm;
    form.errors = {};
    if (!form.conn) {
        render();
        return;
    }
    const conn = connByName(form.conn);
    if (form.mode === 'create' && conn && conn.fqdn) {
        form.data.visible_hostname = form.data.visible_hostname || conn.fqdn;
        form.data.keytab_secret = form.data.keytab_secret || 'proxy.keytab';
    }
    if (form.mode === 'create' && S.site && S.site.realm) {
        form.data.realm = form.data.realm || S.site.realm;
    }
    render();
    const schema = await withSchema(form.conn);
    form.schema = schema;
    NUMBER_FIELDS.forEach((f) => {
        const def = schemaDefault(form, f);
        const v = form.data[f];
        if ((v === undefined || v === null || v === '') && typeof def === 'number') {
            form.data[f] = def;
        }
    });
    render();
}

export async function editInstance(conn, inst) {
    const data = copy(inst);
    delete data.state;
    delete data.busy;
    delete data.activity;
    S.instForm = {mode: 'edit', conn: conn.name, data, original: copy(data), errors: {}};
    render();
    S.instForm.schema = await withSchema(conn.name);
    render();
}

function instanceBody(form) {
    const body = {};
    const fields = (form.mode === 'create' ? NAME_FIELDS : []).concat(TEXT_FIELDS);
    fields.forEach((f) => {
        let v = form.data[f];
        v = (v === undefined || v === null) ? '' : String(v).trim();
        if (form.mode === 'create') {
            if (v !== '') {
                body[f] = v;
            }
        } else if (v !== ((form.original[f] === null || form.original[f] === undefined) ? '' : String(form.original[f]))) {
            body[f] = v === '' ? null : v;  // an emptied optional field is cleared by the API
        }
    });
    NUMBER_FIELDS.forEach((f) => {
        const v = form.data[f];
        if (v === undefined || v === null || v === '') {
            return;
        }
        const n = parseInt(v, 10);
        const value = isNaN(n) ? v : n;
        if (form.mode === 'create' || value !== form.original[f]) {
            body[f] = value;
        }
    });
    if (form.mode === 'create' || form.data.access_log_enabled !== form.original.access_log_enabled) {
        body.access_log_enabled = !!form.data.access_log_enabled;
    }
    return body;
}

function finishInstanceForm(conn, warning) {
    S.instForm = null;
    loadServer(conn);
    toast(warning || 'Instanz gespeichert.', warning ? 'warning' : 'success');
}

// The control plane stores a definition before it starts the container: a create or edit can
// fail AFTER it was saved. Then the dialog closes and says so.
async function storedAnyway(form, body, err) {
    const reason = errorText(err);
    if (form.mode === 'create') {
        const name = body.school + '-' + body.role;
        const instances = await loadServer(form.conn);
        return (instances || []).some((i) => i.name === name) ? 'Instanz gespeichert, aber ihr Container läuft nicht: ' + reason : null;
    }
    try {
        const stored = await api('GET', '/' + enc(form.conn) + '/instances/' + enc(form.data.name));
        const same = Object.keys(body).every((k) => String(stored[k] === null || stored[k] === undefined ? '' : stored[k]) ===
            String(body[k] === null || body[k] === undefined ? '' : body[k]));
        return same ? 'Änderung gespeichert, aber der Container läuft nicht: ' + reason : null;
    } catch (e) {
        return null;
    }
}

async function saveInstance() {
    const form = S.instForm;
    form.error = null;
    form.errors = {};
    if (form.mode === 'create' && !form.conn) {
        form.errors._conn = 'Bitte zuerst den Proxy-Server auswählen.';
        form.error = 'Bitte die markierten Felder korrigieren.';
        render();
        return;
    }
    const body = instanceBody(form);
    const base = '/' + enc(form.conn) + '/instances';
    if (form.mode === 'edit' && Object.keys(body).length === 0) {
        S.instForm = null;
        render();
        return;
    }
    form.busy = true;
    render();
    try {
        if (form.mode === 'create') {
            await api('POST', base, {body});
        } else {
            await api('PATCH', base + '/' + enc(form.data.name), {body});
        }
        finishInstanceForm(form.conn, null);
    } catch (err) {
        if (err.status === 422 || err.status === 400) {
            form.busy = false;
            form.errors = fieldErrors(err);
            form.error = errorText(err) + (Object.keys(form.errors).length ? ' Bitte die markierten Felder korrigieren.' : '');
            render();
            return;
        }
        const warning = await storedAnyway(form, body, err);
        if (warning) {
            finishInstanceForm(form.conn, warning);
        } else {
            form.busy = false;
            form.error = errorText(err);
            render();
        }
    }
}

function instFormDialog() {
    const form = S.instForm;
    if (!form) {
        return null;
    }
    const d = form.data;
    const e = form.errors || {};
    const locked = form.mode === 'create' && !form.conn;
    const fixed = (v) => h('p', {class: 'static'}, h('strong', {}, v), ' ', h('span', {class: 'muted'}, '(nicht änderbar)'));
    const num = (test, key) => textInput(test, d, key, {type: 'number', disabled: locked});
    const txt = (test, key, ph) => textInput(test, d, key, {placeholder: ph, disabled: locked});
    const close = () => {
        S.instForm = null;
        render();
    };
    const image = schemaDefault(form, 'image') || '–';
    return dialog('dlg-instance', form.mode === 'create' ? 'Neue Proxy-Instanz' : 'Instanz bearbeiten ' + d.name, [
        form.error ? alert('danger', form.error) : null,
        field('Proxy-Server', form.mode === 'edit' ? fixed(connLabel(form.conn)) :
            select('sel-inst-conn', form, 'conn', [['', '-- Proxy-Server auswählen --']].concat(
                S.connections.map((c) => [c.name, c.display_name + ' (' + c.url + ')'])), () => changeTarget()),
        null, e._conn),
        locked ? alert('info', 'Bitte zuerst den Proxy-Server auswählen; dann werden seine Standardwerte (Port, Cache, Log-Aufbewahrung, Zeitabweichung) eingetragen.') : null,
        h('div', {class: 'grid grid-2'},
            field('Schule', form.mode === 'edit' ? fixed(d.school) : txt('in-inst-school', 'school', 'z. B. default-school'), null, e.school),
            field('Rolle', form.mode === 'edit' ? fixed(d.role) : txt('in-inst-role', 'role', 'z. B. teachers'), null, e.role),
            field('AD-Gruppe', txt('in-inst-adgroup', 'ad_group', 'z. B. role-teacher'), null, e.ad_group),
            field('Internet-Gruppe(n), durch Doppelpunkt getrennt (optional)', txt('in-inst-internet', 'internet_group', 'z. B. internet:one-internet'), null, e.internet_group),
            field('Kerberos-Realm', txt('in-inst-realm', 'realm', 'z. B. SCHULE.EXAMPLE'), null, e.realm),
            field('Proxy-Hostname (FQDN des SPN)', txt('in-inst-hostname', 'visible_hostname', 'z. B. proxy.schule.example'), null, e.visible_hostname),
            field('Keytab-Dateiname', txt('in-inst-keytab', 'keytab_secret', 'z. B. proxy.keytab'), null, e.keytab_secret),
            field('Proxy-Port', num('in-inst-port', 'http_port'), null, e.http_port)),
        field('Client-Netze (CIDR, durch Leerzeichen getrennt)', txt('in-inst-subnets', 'school_subnets', 'z. B. 10.0.0.0/16 10.1.0.0/16'),
            'Die Netze dieser Schule. Leer: jede Adresse, die den Proxy-Port erreicht (0.0.0.0/0).', e.school_subnets),
        h('div', {class: 'grid grid-3'},
            field('Cache-Größe (MB)', num('in-inst-cache', 'cache_size_mb'), null, e.cache_size_mb),
            field('Log-Aufbewahrung (Tage)', num('in-inst-logdays', 'log_retention_days'), null, e.log_retention_days),
            field('Kerberos-Zeitabweichung (s)', num('in-inst-skew', 'krb5_clockskew_seconds'), null, e.krb5_clockskew_seconds)),
        field('Proxy-Image (optional)', txt('in-inst-image', 'image', ''),
            e.image ? null : h('span', {}, 'Leer: das gepflegte Image dieses Release: ', h('code', {class: 'break'}, image)), e.image),
        checkbox('chk-inst-accesslog', d, 'access_log_enabled', 'Zugriffslog (personenbezogene Daten, Aufbewahrung siehe oben)', render, locked),
    ], [
        spinner(!!form.busy),
        form.mode === 'edit' ? button('btn-inst-save', 'Speichern', saveInstance, {kind: 'primary', disabled: form.busy}) :
            button('btn-inst-create', 'Instanz anlegen', saveInstance, {kind: 'success', icon: 'plus', disabled: form.busy || !form.conn}),
        button('btn-inst-cancel', 'Abbrechen', close, {kind: 'flat'}),
    ], 'lg');
}

function deleteInstance(conn, inst) {
    S.deleteDialog = {conn, inst, keep: {logs: false}};
    render();
}

async function confirmDelete() {
    const d = S.deleteDialog;
    S.deleteDialog = null;
    render();
    try {
        await api('DELETE', '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name), {query: {keep_logs: d.keep.logs ? 'true' : 'false'}});
        toast('Instanz gelöscht.', 'success');
        if (S.detail && S.detail.inst.name === d.inst.name && S.detail.conn.name === d.conn.name) {
            S.detail = null;
            setRoute({});
        }
    } catch (err) {
        fail(err);
    }
    loadServer(d.conn.name);
}

function deleteDialogView() {
    const d = S.deleteDialog;
    if (!d) {
        return null;
    }
    return dialog('dlg-delete-instance', 'Instanz löschen ' + d.inst.name + ' (' + d.conn.display_name + ')', [
        h('p', {}, 'Entfernt den Container, seinen Cache, seine Listen und seine Definition.'),
        checkbox('chk-delete-keeplogs', d.keep, 'logs', 'Zugriffslogs behalten', render),
    ], [
        button('btn-delete-confirm', 'Instanz löschen', confirmDelete, {kind: 'danger', icon: 'trash'}),
        button('btn-delete-cancel', 'Abbrechen', () => { S.deleteDialog = null; render(); }, {kind: 'flat'}),
    ]);
}

const ACTION_CONFIRM = {
    stop: ['Diese Proxy-Instanz stoppen? Ihre Clients verlieren den Webzugang.', 'Container stoppen'],
    restart: ['Diese Proxy-Instanz neu starten? Ihre Clients verlieren kurz den Webzugang.', 'Container neu starten'],
    rollback: ['Diese Instanz auf ihr vorheriges Image zurückrollen?', 'Image zurückrollen'],
    update: ['Diese Instanz auf das gepflegte Image aktualisieren? Sie rollt zurück, wenn sie nicht hochkommt.', 'Image aktualisieren'],
};

export async function action(conn, inst, act) {
    const c = ACTION_CONFIRM[act];
    if (c && !await confirmBox(c[0], c[1])) {
        return;
    }
    inst.busy = true;
    render();
    try {
        const data = await api('POST', '/' + enc(conn.name) + '/instances/' + enc(inst.name) + '/' + act, {body: {}});
        inst.busy = false;
        if (act === 'update' && data.updated === false && data.failed_image) {
            toast('Nicht übernommen, zurückgerollt: ' + (data.error || data.failed_image), 'warning');
        } else {
            toast('Erledigt.', 'success');
        }
    } catch (err) {
        inst.busy = false;
        fail(err);
    }
    loadServer(conn.name);
}

// ------------------------------------------------------------------ internet use per server
export async function loadActivity(name) {
    const server = S.servers[name] || {};
    S.servers[name] = server;
    try {
        const data = await api('GET', '/' + enc(name) + '/activity');
        const byName = {};
        (data.instances || []).forEach((a) => {
            a.newRetention = a.retention_days;
            byName[a.name] = a;
        });
        server.activity = data;
        server.activityError = null;
        (server.instances || []).forEach((inst) => { inst.activity = byName[inst.name] || null; });
        if (S.detail && S.detail.conn.name === name) {
            S.detail.activity = byName[S.detail.inst.name] || null;
            S.detail.activityTz = data.timezone;
        }
    } catch (err) {
        server.activity = null;
        server.activityError = errorText(err);
    }
    render();
}

function activityError(err) {
    const detail = (err && err.data && err.data.detail) || {};
    if (detail.code === 'ack_missing') {
        return 'Bitte zuerst den Datenschutz-Hinweis bestätigen.';
    }
    if (detail.code === 'apply_failed') {
        let why = detail.message || '';
        if (why.indexOf('KeytabMissing') >= 0) {
            why = 'Die Keytab der Instanz fehlt (mit dem Keytab-Knopf des Servers erzeugen).';
        } else if (why.indexOf('did not become healthy') >= 0) {
            why = 'Der neue Container wurde nicht gesund; der bisherige läuft weiter.';
        }
        return 'Die Internetnutzung wurde nicht geändert; die Instanz läuft wie vorher. ' + why;
    }
    return errorText(err);
}

function putActivity(conn, a, body) {
    return api('PUT', '/' + enc(conn.name) + '/instances/' + enc(a.name) + '/activity', {body});
}

export async function saveRetention(conn, a) {
    try {
        await putActivity(conn, a, {enabled: a.enabled, retention_days: a.newRetention});
        toast('Aufbewahrung gespeichert', 'success');
        loadActivity(conn.name);
    } catch (err) {
        toast(activityError(err), 'error');
    }
}

export function askEnable(conn, a) {
    S.enableDialog = {conn, inst: a, retention: a.newRetention || a.retention_days, confirmed: false, busy: false, error: ''};
    render();
}

async function confirmEnable() {
    const dlg = S.enableDialog;
    dlg.busy = true;
    dlg.error = '';
    render();
    try {
        await putActivity(dlg.conn, dlg.inst, {enabled: true, retention_days: dlg.retention, privacy_confirmed: dlg.confirmed === true});
        S.enableDialog = null;
        toast('Internetnutzung eingeschaltet', 'success');
        loadActivity(dlg.conn.name);
    } catch (err) {
        dlg.busy = false;
        dlg.error = activityError(err);
        render();
    }
}

export function askDisable(conn, a) {
    S.disableDialog = {conn, inst: a, deleteData: false, busy: false, error: ''};
    render();
}

async function confirmDisable() {
    const dlg = S.disableDialog;
    dlg.busy = true;
    dlg.error = '';
    render();
    try {
        await putActivity(dlg.conn, dlg.inst, {enabled: false, delete_data: dlg.deleteData === true});
        S.disableDialog = null;
        toast('Internetnutzung ausgeschaltet', 'success');
        loadActivity(dlg.conn.name);
    } catch (err) {
        dlg.busy = false;
        dlg.error = activityError(err);
        render();
    }
}

function enableDialogView() {
    const d = S.enableDialog;
    if (!d) {
        return null;
    }
    return dialog('dlg-activity-enable', 'Internetnutzung einschalten: ' + d.inst.name, [
        alert('warning',
            h('p', {}, 'Die Internetnutzung wird je Benutzer, Domain und Minute gespeichert (keine vollständigen Adressen). Das sind personenbezogene Daten.'),
            h('p', {}, 'Vor dem Einschalten: Rechtsgrundlage klären (Schulgesetz, Nutzungsordnung, Einwilligung oder Dienstvereinbarung), die Betroffenen informieren (Schülerinnen und Schüler, Eltern, Beschäftigte) und bei Beschäftigten den Personalrat beteiligen. Die Aufbewahrung so kurz wählen, wie der Zweck es erlaubt. Jeder Abruf der Daten wird im Zugriffsprotokoll festgehalten.'),
            h('p', {}, 'Dieser Hinweis ist keine Rechtsberatung.')),
        field('Aufbewahrung (Tage)', textInput('in-enable-retention', d, 'retention', {type: 'number', min: 1, max: 365, class: 'input-narrow'})),
        checkbox('chk-enable-confirm', d, 'confirmed', 'Ich bestätige, dass die genannten Punkte für diese Instanz geklärt sind.', render),
        d.error ? alert('danger', d.error) : null,
    ], [
        button('btn-enable-confirm', 'Einschalten', confirmEnable, {kind: 'primary', disabled: !d.confirmed || d.busy}),
        spinner(!!d.busy),
        button('btn-enable-cancel', 'Abbrechen', () => { S.enableDialog = null; render(); }, {kind: 'flat'}),
    ]);
}

function disableDialogView() {
    const d = S.disableDialog;
    if (!d) {
        return null;
    }
    return dialog('dlg-activity-disable', 'Internetnutzung ausschalten: ' + d.inst.name, [
        h('p', {}, 'Es werden keine neuen Daten erfasst. Die gespeicherten Daten laufen mit der Aufbewahrungsfrist ab oder werden jetzt gelöscht.'),
        checkbox('chk-disable-delete', d, 'deleteData', 'Gespeicherte Daten jetzt löschen', render),
        d.error ? alert('danger', d.error) : null,
    ], [
        button('btn-disable-confirm', 'Ausschalten', confirmDisable, {kind: 'danger', disabled: d.busy}),
        spinner(!!d.busy),
        button('btn-disable-cancel', 'Abbrechen', () => { S.disableDialog = null; render(); }, {kind: 'flat'}),
    ]);
}

// An instance with the log on whose data do not arrive (cold recheck N2); '' when all is well.
export function activityProblem(a, tz) {
    if (!a || !a.enabled || !a.usage) {
        return '';
    }
    if (a.usage.spool_ok !== true) {
        return 'An, aber der Spool auf dem Proxy-Host fehlt oder ist nicht beschreibbar: Instanz neu starten, die Control Plane repariert ihn dabei.';
    }
    const nowSec = Date.now() / 1000;
    const since = a.usage.last_data;
    if (!since) {
        const on = a.ack_at ? Date.parse(a.ack_at) / 1000 : 0;
        return on && nowSec - on > 3600 ? 'An, aber noch keine Daten seit dem Einschalten (' + F.timeText(on, tz) + ')' : '';
    }
    return nowSec - since > 86400 ? 'An, aber keine Daten seit ' + F.timeText(since, tz) : '';
}

export const QUARANTINE_TEXT = 'Der Sammler hat diese Dateien des Proxys aufgegeben (journalctl -u linuxmuster-squid-activity auf dem Proxy-Host); ihre Anfragen fehlen in der Ansicht.';

function activitySection() {
    return h('div', {test: 'section-activity'},
        h('p', {class: 'muted'}, 'Die Internetnutzung wird für keine Instanz erfasst, bis sie hier eingeschaltet wird. Ein- und Ausschalten startet die Instanz neu (einige Sekunden). Die Aufbewahrung gilt sofort.'),
        S.connections.map((conn) => {
            const server = S.servers[conn.name] || {};
            const act = server.activity;
            return h('div', {class: 'panel'},
                h('div', {class: 'panel-heading'},
                    h('strong', {}, conn.display_name), ' ',
                    act ? h('span', {class: 'muted'}, act.timezone + ' · Unterrichtszeit ' + (act.lesson_hours || []).join('–')) : null, ' ',
                    server.activityError ? label(server.activityError, 'danger') : null),
                act ? h('div', {class: 'table-wrap'}, h('table', {class: 'table'},
                    h('tr', {}, ['Instanz', 'Internetnutzung', 'Aufbewahrung (Tage)', 'Gespeichert', 'Bestätigt von', ''].map((t) => h('th', {}, t))),
                    (act.instances || []).map((a) => {
                        const key = conn.name + '-' + a.name;
                        const problem = activityProblem(a, act.timezone);
                        return h('tr', {},
                            h('td', {}, a.name),
                            h('td', {}, label(a.enabled ? 'an' : 'aus', a.enabled ? 'success' : 'default')),
                            h('td', {class: 'nowrap'},
                                textInput('in-retention-' + key, a, 'newRetention', {type: 'number', min: 1, max: 365, class: 'input-narrow', onInput: render}),
                                a.newRetention !== a.retention_days ? button('btn-retention-save-' + key, 'Aufbewahrung speichern', () => saveRetention(conn, a), {small: true}) : null),
                            h('td', {},
                                F.num((a.usage || {}).days) + ' Tage · ' + F.num(((a.usage || {}).bytes || 0) / 1048576) + ' MB',
                                problem ? h('div', {}, label(problem, 'warning', {class: 'wrap'})) : null,
                                (a.usage || {}).quarantined ? h('div', {}, label(F.num(a.usage.quarantined) + ' Spool-Datei(en) in Quarantäne', 'danger', {title: QUARANTINE_TEXT})) : null),
                            h('td', {class: 'muted'}, a.ack_by ? a.ack_by + ', ' + F.time(a.ack_at, act.timezone, 'datetime') : ''),
                            h('td', {class: 'right'},
                                a.enabled ? button('btn-activity-off-' + key, 'Ausschalten', () => askDisable(conn, a), {kind: 'danger', small: true}) :
                                    button('btn-activity-on-' + key, 'Einschalten', () => askEnable(conn, a), {kind: 'primary', small: true})));
                    }))) : (server.activityError ? null : h('div', {class: 'panel-body'}, spinner())));
        }));
}

// ------------------------------------------------------------------ audit log (per server)
const AUDIT_ACTIONS = [
    ['users', 'Klassenliste'], ['day', 'Schülertag'], ['timeline', 'Heatmap oder Minuten'],
    ['domains', 'Häufigste Domains'], ['blocked', 'Gesperrt'], ['search', 'Domain-Suche'],
    ['export', 'Export'], ['settings', 'Einstellungen geändert'], ['delete_data', 'Daten gelöscht'],
];
S.audit = {conn: '', days: 7, actor: '', action: '', offset: 0, entries: [], total: 0, loaded: false};

function auditActionLabel(id) {
    const found = AUDIT_ACTIONS.find((k) => k[0] === id);
    return found ? found[1] : id;
}

// "Whose data" of an audit line, stored machine-readable, shown in German (cold check m3)
export function auditScopeText(text) {
    const t = String(text || '');
    let m;
    if ((m = /^all visible users \((.*)\)$/.exec(t))) {
        return 'alle sichtbaren Personen (' + m[1] + ')';
    }
    if (t === 'all schools') {
        return 'alle Schulen';
    }
    if ((m = /^(school|class|project) (.+)$/.exec(t))) {
        return {school: 'Schule', class: 'Klasse', project: 'Projekt'}[m[1]] + ' ' + m[2];
    }
    if ((m = /^user (\S+)(?: domain (\S+))?(?: (\d{4}-\d{2}-\d{2}))?$/.exec(t))) {
        return 'Person ' + m[1] + (m[2] ? ', Domain ' + m[2] : '') + (m[3] ? ', ' + m[3] : '');
    }
    return t;
}

async function loadAudit(offset) {
    const a = S.audit;
    if (!a.conn && S.connections.length) {
        a.conn = S.connections[0].name;
    }
    if (!a.conn) {
        render();
        return;
    }
    a.error = null;
    a.loading = true;
    render();
    try {
        const data = await api('GET', '/' + enc(a.conn) + '/activity/audit', {query: {days: a.days || 7, offset: offset || 0, actor: a.actor || null}});
        a.entries = data.entries || [];
        a.total = data.total || 0;
        a.offset = offset || 0;
        a.loaded = true;
        a.tz = ((S.servers[a.conn] || {}).activity || {}).timezone;
    } catch (err) {
        a.error = errorText(err);
    }
    a.loading = false;
    render();
}

function auditSection() {
    const a = S.audit;
    const entries = a.entries.filter((e) => !a.action || e.action === a.action);
    return h('div', {test: 'section-audit'},
        h('div', {class: 'toolbar'},
            h('label', {}, 'Proxy-Server'),
            select('sel-audit-conn', a, 'conn', S.connections.map((c) => [c.name, c.display_name])),
            h('label', {}, 'Letzte Tage'),
            textInput('in-audit-days', a, 'days', {type: 'number', min: 1, max: 3650, class: 'input-narrow', onEnter: () => loadAudit(0)}),
            textInput('in-audit-actor', a, 'actor', {placeholder: 'nur diese Person', onEnter: () => loadAudit(0)}),
            select('sel-audit-action', a, 'action', [['', 'alle Arten']].concat(AUDIT_ACTIONS), render),
            button('btn-audit-show', 'Anzeigen', () => loadAudit(0), {icon: 'sync'}),
            spinner(!!a.loading)),
        a.error ? alert('danger', a.error) : null,
        h('div', {class: 'table-wrap'}, h('table', {class: 'table', test: 'table-audit'},
            h('tr', {}, ['Zeitpunkt', 'Abgerufen von', 'Rolle', 'Abfrage', 'Wessen Daten', 'Abgefragter Zeitraum'].map((t) => h('th', {}, t))),
            entries.map((e) => h('tr', {},
                h('td', {class: 'nowrap'}, F.time(e.ts, a.tz, 'datetime')),
                h('td', {}, e.actor),
                h('td', {class: 'muted'}, e.role),
                h('td', {}, auditActionLabel(e.action), ' ', h('span', {class: 'muted'}, e.domain || e.user || e.instance || ''), ' ',
                    e.live ? label('live', 'default') : null),
                h('td', {}, auditScopeText(e.scope), e.users_count !== null && e.users_count !== undefined ? h('span', {class: 'muted'}, ' (' + F.num(e.users_count) + ')') : null),
                h('td', {class: 'muted'}, e.since ? F.time(e.since, a.tz, 'short') + ' – ' + F.time(e.until, a.tz, 'short') : ''))))),
        a.loaded && !a.entries.length ? h('p', {class: 'muted'}, 'Keine Einträge.') : null,
        a.total > 100 ? h('div', {class: 'toolbar'},
            button('btn-audit-prev', '‹', () => loadAudit(a.offset - 100), {small: true, disabled: a.offset === 0}),
            h('span', {}, F.num(a.offset + 1) + '–' + F.num(a.offset + a.entries.length) + ' / ' + F.num(a.total)),
            button('btn-audit-next', '›', () => loadAudit(a.offset + 100), {small: true, disabled: a.offset + 100 >= a.total})) : null,
        h('p', {class: 'muted'}, 'Abgelehnte Abrufe der Ansicht und solche ohne Daten stehen im Log des Plugin-Containers: ',
            h('code', {}, 'docker logs edulution-plugin-lmn-squid')));
}

// ------------------------------------------------------------------ the page: servers
function instanceRow(conn, inst, bySchool) {
    const key = conn.name + '-' + inst.name;
    const st = inst.state || {};
    const flt = st.filter;
    return h('tr', {test: 'row-inst-' + key},
        h('td', {}, h('a', {href: '#', test: 'link-inst-' + key, on: {click: (e) => { e.preventDefault(); D.openDetail(conn, inst, 'status'); }}}, inst.name)),
        bySchool ? h('td', {}, conn.display_name) : h('td', {}, inst.school),
        h('td', {}, inst.role),
        h('td', {}, inst.http_port),
        h('td', {},
            label(stateText(inst), stateClass(inst)), ' ',
            st.problem === 'keytab' ? h('button', {type: 'button', class: 'label label-danger label-button', test: 'btn-inst-keytab-' + key,
                on: {click: () => SETUP.openKeytab(conn)}}, 'Keytab erzeugen') : null),
        h('td', {},
            flt && flt.configured ? h('span', {}, flt.categories + ' Kategorien', D.safesearchOnInst(inst) ? ' · SafeSearch' : '') : null,
            flt && !flt.configured ? h('span', {class: 'muted'}, 'nicht eingerichtet') : null, ' ',
            flt && flt.problem ? label('Filterproblem', 'warning', {title: D.filterProblemText(flt.problem)}) : null),
        h('td', {},
            inst.activity && inst.activity.enabled ? label('an · ' + inst.activity.retention_days + ' Tage', 'success') : null,
            inst.activity && !inst.activity.enabled ? h('span', {class: 'muted'}, 'aus') : null),
        h('td', {class: 'right nowrap'},
            spinner(!!inst.busy),
            button('btn-inst-filter-' + key, 'Filter', () => D.openDetail(conn, inst, 'filter'), {small: true, icon: 'filter'}), ' ',
            menu('menu-inst-' + key, icon('dots'), [
                ['menu-inst-' + key + '-open', 'Öffnen', () => D.openDetail(conn, inst, 'status')],
                'divider',
                ['menu-inst-' + key + '-start', 'Container starten', () => action(conn, inst, 'start')],
                ['menu-inst-' + key + '-stop', 'Container stoppen', () => action(conn, inst, 'stop')],
                ['menu-inst-' + key + '-restart', 'Container neu starten', () => action(conn, inst, 'restart')],
                'divider',
                ['menu-inst-' + key + '-update', 'Image aktualisieren', () => action(conn, inst, 'update'), {title: 'Auf das gepflegte Image aktualisieren; rollt zurück, wenn es nicht hochkommt'}],
                ['menu-inst-' + key + '-rollback', 'Image zurückrollen', () => action(conn, inst, 'rollback'), {title: 'Zurück auf das Image vor der letzten Aktualisierung'}],
                'divider',
                ['menu-inst-' + key + '-edit', 'Instanz bearbeiten', () => editInstance(conn, inst)],
                ['menu-inst-' + key + '-delete', 'Instanz löschen', () => deleteInstance(conn, inst), {danger: true}],
            ], {small: true, disabled: !!inst.busy, title: 'Aktionen'})));
}

function serverMenu(conn) {
    const k = 'menu-server-' + conn.name;
    return menu(k, [icon('server'), ' Server'], [
        [k + '-new', 'Neue Proxy-Instanz', () => createInstance(conn.name)],
        'divider',
        [k + '-test', 'Verbindung testen', () => testConnection(conn)],
        [k + '-keytab', 'Keytab', () => SETUP.openKeytab(conn), {title: 'Keytab dieses Hosts auf dem Schulserver erzeugen (per SSH) und übertragen'}],
        [k + '-update-all', 'Alle Images aktualisieren', () => serverOp(conn, 'update-all'), {title: 'Alle Instanzen auf das gepflegte Image aktualisieren'}],
        [k + '-reconcile', 'Instanzen abgleichen', () => serverOp(conn, 'reconcile'), {title: 'Alle Instanzdefinitionen neu anwenden'}],
        'divider',
        [k + '-edit', 'Verbindung bearbeiten', () => editConnection(conn)],
        [k + '-remove', 'Verbindung entfernen', () => SETUP.removeConnection(conn), {danger: true}],
    ], {small: true});
}

const INST_HEAD = (bySchool) => h('tr', {}, ['Instanz', bySchool ? 'Proxy-Server' : 'Schule', 'Rolle', 'Port', 'Container-Zustand',
    'Filter', 'Internetnutzung', ''].map((t) => h('th', {}, t)));

function serversView() {
    return h('div', {test: 'view-by-server'}, S.connections.filter(serverVisible).map((conn) => {
        const server = S.servers[conn.name] || {};
        const instances = (server.instances || []).filter(instanceVisible);
        return h('div', {class: 'panel', test: 'panel-server-' + conn.name},
            h('div', {class: 'panel-heading'},
                h('div', {class: 'heading-main'},
                    h('strong', {}, conn.display_name), ' ', h('span', {class: 'muted'}, conn.url), ' ',
                    (conn.schools || []).map((s) => label(s, 'info')),
                    server.version ? label(server.version, 'success') : null,
                    server.error ? label('nicht erreichbar', 'danger') : null,
                    spinner(!!(server.loading || server.busy))),
                serverMenu(conn)),
            server.error ? h('div', {class: 'panel-body'}, alert('danger', server.error, ' ',
                h('a', {href: '#', test: 'btn-server-retry-' + conn.name, on: {click: (e) => { e.preventDefault(); loadServer(conn.name); }}}, 'Erneut versuchen'))) : null,
            !server.error && !server.loading && !(server.instances || []).length ? h('div', {class: 'panel-body'},
                h('span', {class: 'muted'}, 'Noch keine Proxy-Instanz auf diesem Server.'), ' ',
                button('btn-server-new-' + conn.name, 'Neue Proxy-Instanz', () => createInstance(conn.name), {kind: 'primary', small: true, icon: 'plus'})) : null,
            !server.error && instances.length ? h('div', {class: 'table-wrap'}, h('table', {class: 'table'},
                INST_HEAD(false), instances.map((inst) => instanceRow(conn, inst, false)))) : null);
    }));
}

function schoolsView() {
    if (!S.connections.length) {
        return null;
    }
    return h('div', {test: 'view-by-school'},
        h('div', {class: 'panel'},
            h('div', {class: 'panel-heading'}, h('strong', {}, 'Proxy-Server')),
            h('div', {class: 'table-wrap'}, h('table', {class: 'table'},
                S.connections.filter((c) => !S.filter.server || S.filter.server === c.name).map((conn) => {
                    const server = S.servers[conn.name] || {};
                    return h('tr', {},
                        h('td', {}, h('strong', {}, conn.display_name), ' ', h('span', {class: 'muted'}, conn.url)),
                        h('td', {}, (conn.schools || []).map((s) => label(s, 'info'))),
                        h('td', {}, spinner(!!(server.loading || server.busy)),
                            server.version ? label(server.version, 'success') : null,
                            server.error ? label('nicht erreichbar', 'danger') : null),
                        h('td', {}, (server.instances || []).length + ' Proxy-Instanz(en)'),
                        h('td', {class: 'right'}, serverMenu(conn)));
                })))),
        S.downServers.map((conn) => alert('warning', h('strong', {}, conn.display_name), ': nicht erreichbar, seine Instanzen fehlen in dieser Ansicht. ',
            (S.servers[conn.name] || {}).error || '')),
        !S.groups.length ? alert('info', 'Noch keine Schule mit einer Proxy-Instanz.') : null,
        S.groups.map((g) => h('div', {class: 'panel', test: 'panel-school-' + g.school},
            h('div', {class: 'panel-heading'},
                h('div', {class: 'heading-main'}, h('strong', {}, 'Schule ' + g.school), ' ', h('span', {class: 'muted'}, g.rows.length + ' Proxy-Instanz(en)')),
                button('btn-school-new-' + g.school, 'Neue Proxy-Instanz', () => createInstance('', g.school), {small: true, icon: 'plus'})),
            !g.rows.length ? h('div', {class: 'panel-body'}, h('span', {class: 'muted'}, 'Für diese Schule gibt es noch keine Proxy-Instanz.')) :
                h('div', {class: 'table-wrap'}, h('table', {class: 'table'}, INST_HEAD(true), g.rows.map((r) => instanceRow(r.conn, r.inst, true)))))));
}

function serversSection() {
    return h('div', {test: 'section-servers'},
        h('div', {class: 'toolbar'},
            h('label', {}, 'Proxy-Server'),
            select('sel-filter-server', S.filter, 'server', [['', 'alle Proxy-Server']].concat(S.connections.map((c) => [c.name, c.display_name])),
                () => { rebuildGroups(); render(); }),
            h('label', {}, 'Schule'),
            select('sel-filter-school', S.filter, 'school', [['', 'alle Schulen']].concat(S.schoolList.map((s) => [s, s])),
                () => { rebuildGroups(); render(); }),
            h('div', {class: 'btn-group', title: 'Seite nach Proxy-Server oder nach Schule gliedern'},
                button('btn-view-server', 'nach Server', () => setView('server'), {class: S.view.mode === 'server' ? 'active' : '', icon: 'server'}),
                button('btn-view-school', 'nach Schule', () => setView('school'), {class: S.view.mode === 'school' ? 'active' : '', icon: 'users'})),
            h('div', {class: 'toolbar-right'},
                button('btn-reload', '', () => load(), {icon: 'sync', title: 'Neu laden'}),
                S.connections.length ? button('btn-filter-overview', 'Filter je Schule', D.openFilterOverview, {icon: 'filter'}) : null,
                menu('menu-add', [icon('plus'), ' Hinzufügen'], [
                    S.connections.length ? ['menu-add-instance', 'Neue Proxy-Instanz', () => createInstance(S.filter.server)] : null,
                    S.connections.length ? 'divider' : null,
                    ['menu-add-wizard', 'Neue VM einrichten (SSH)', SETUP.openWizard],
                    ['menu-add-connection', 'Vorhandenen Host verbinden', addConnection],
                ], {kind: 'primary'}))),
        S.runningJobs.map((job) => alert('info', spinner(), ' Ein Auftrag läuft: ' + job.kind + ' ' + job.target + ' ',
            button('btn-job-show-' + job.id, 'Fortschritt anzeigen', () => SETUP.showJob(job.id), {small: true, icon: 'list'}))),
        S.broken.map((conn) => alert('danger', h('strong', {}, 'Ungültiger Eintrag in der Verbindungsdatei: '), conn.display_name + ' – ' + conn.problem, ' ',
            button('btn-broken-remove-' + conn.name, 'Eintrag entfernen', () => SETUP.removeConnection(conn), {small: true, icon: 'trash'}))),
        S.loaded && !S.loadError && !S.connections.length && !S.broken.length ? alert('info',
            h('span', {}, 'Noch kein Proxy-Server verbunden. '),
            button('btn-empty-wizard', 'Neue VM einrichten (SSH)', SETUP.openWizard, {kind: 'primary', small: true, icon: 'magic'}), ' ',
            button('btn-empty-connect', 'Vorhandenen Host verbinden', addConnection, {small: true, icon: 'link'})) : null,
        S.view.mode === 'server' ? serversView() : schoolsView());
}

// ------------------------------------------------------------------ the page
function tabs() {
    const item = (id, text) => h('li', {class: S.section === id ? 'active' : ''},
        h('button', {type: 'button', test: 'tab-' + id, on: {click: () => setSection(id)}}, text));
    return h('ul', {class: 'tabs'},
        item('servers', 'Server und Instanzen'),
        item('activity', 'Internetnutzung: Einstellungen'),
        item('audit', 'Zugriffsprotokoll der Internetnutzung'),
        item('settings', 'Schulserver und Verzeichnis'));
}

function page() {
    if (S.who && !S.who.manage) {
        return h('div', {class: 'page'}, h('h1', {}, 'Squid-Proxy'),
            alert('danger', h('strong', {}, 'Nur für Global-Administratoren. '), 'Diese Verwaltung steht nur globalen Administratoren zur Verfügung; die Internetnutzung ist eine eigene App.'));
    }
    if (S.fatal) {
        return h('div', {class: 'page'}, h('h1', {}, 'Squid-Proxy'), alert('danger', S.fatal));
    }
    const out = [h('div', {class: 'page-head'}, h('h1', {}, icon('shield'), ' Squid-Proxy'),
        S.who ? h('span', {class: 'muted'}, 'Angemeldet als ' + S.who.user) : null)];
    if (!S.loaded) {
        out.push(spinner());
    }
    if (S.loadError) {
        out.push(alert('danger', S.loadError));
    }
    if (S.loaded && S.detail) {
        out.push(D.detailPage());
    } else if (S.loaded) {
        if (S.who && S.who.directory_error) {
            // the AD cannot be read: only the directory settings work until it is repaired
            out.push(alert('danger', S.who.directory_error, ' Danach die Seite neu laden. ',
                button('btn-directory-reload', 'Neu laden', () => window.location.reload(), {small: true})));
        }
        if (S.settings && !S.settings.configured && S.section !== 'settings') {
            out.push(alert('warning', 'Schulserver und Verzeichnis sind noch nicht eingerichtet: ohne sie gibt es keine Internetnutzung, keinen Assistenten und keine Keytab. ',
                button('btn-goto-settings', 'Jetzt einrichten', () => setSection('settings'), {small: true, kind: 'primary'})));
        }
        out.push(tabs());
        if (S.section === 'servers') {
            out.push(serversSection());
        } else if (S.section === 'activity') {
            out.push(activitySection());
        } else if (S.section === 'audit') {
            out.push(auditSection());
        } else {
            out.push(SETUP.settingsSection());
        }
    }
    return h('div', {class: 'page'}, out,
        connFormDialog(), instFormDialog(), deleteDialogView(), enableDialogView(), disableDialogView(),
        SETUP.dialogs(), D.dialogs(), confirmDialog());
}

const root = document.getElementById('app');
setRender(() => mount(root, page));

// opens the instance named in the address once its server has loaded (reload, a link)
function openRoutedDetail() {
    const r = route();
    if (!r.conn || !r.name || (S.detail && S.detail.conn.name === r.conn && S.detail.inst.name === r.name)) {
        return;
    }
    const conn = connByName(r.conn);
    const inst = ((S.servers[r.conn] || {}).instances || []).find((i) => i.name === r.name);
    if (conn && inst) {
        S.detail = null;
        D.openDetail(conn, inst, D.TABS.indexOf(r.tab) >= 0 ? r.tab : 'status', true);
    }
}

async function start() {
    render();
    try {
        S.who = await api('GET', '/whoami');
    } catch (err) {
        if (err.status === 403 || err.status === 401) {
            S.who = {manage: false, user: ''};
            if (err.status === 401) {
                S.fatal = errorText(err);
            }
        } else {
            S.fatal = errorText(err);
        }
        S.loaded = true;
        render();
        return;
    }
    if (!S.who.manage) {
        S.loaded = true;
        render();
        return;
    }
    const r = route();
    S.section = SECTIONS.indexOf(r.section) >= 0 ? r.section : 'servers';
    if (S.who.directory_error) {
        S.section = 'settings';
        await SETUP.loadSettings();
        S.loaded = true;
        render();
        return;
    }
    await SETUP.loadSettings();
    if (S.settings && !S.settings.configured && !r.section && !r.conn) {
        S.section = 'settings';
    }
    SETUP.loadSite();
    await load();
    SETUP.loadJobs();
    if (S.section === 'activity') {
        S.connections.forEach((c) => loadActivity(c.name));
    } else if (S.section === 'audit') {
        loadAudit(0);
    }
}

start();
