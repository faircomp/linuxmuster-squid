// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Runs the built bundle's controller in node against stand-ins of angular, $http, messagebox,
// notify and localStorage (no browser, no WebUI) and checks the logic of the views:
// usage: node controller_check.js <resources/build/all.js>
'use strict';
const fs = require('fs');
const assert = require('assert');

const controllers = {};
const mod = {
    config() { return mod; },
    controller(name, fn) { controllers[name] = fn; return mod; },
    factory() { return mod; },
    filter() { return mod; },
};
global.angular = {
    module: () => mod,
    isArray: Array.isArray,
    copy: (x) => JSON.parse(JSON.stringify(x)),
    toJson: JSON.stringify,
    equals: (a, b) => JSON.stringify(a) === JSON.stringify(b),
};
// The bundle wraps nothing itself; each file starts with 'use strict' like babel's output.
new Function(fs.readFileSync(process.argv[2], 'utf8'))();
assert(controllers.LMNSquidIndexController, 'controller registered');

// A thenable that settles synchronously, enough for the controller's .then chains.
function settled(ok, value) {
    return {
        then(onOk, onErr) {
            const cb = ok ? onOk : onErr;
            if (!cb) { return settled(ok, value); }
            const out = cb(value);
            return out && out.then ? out : settled(true, out);
        },
    };
}

function harness(routes, stored, opts) {
    const calls = [];
    const bodies = [];
    const respond = (method, url, body) => {
        calls.push(method + ' ' + url);
        bodies.push(body);
        const r = routes[method + ' ' + url.split('?')[0]];
        if (!r) { return settled(false, {status: 404, data: {error: 'http', status: 404}}); }
        return settled(r.status < 400, {status: r.status, data: r.data});
    };
    const $http = {
        get: (u) => respond('GET', u), post: (u, b) => respond('POST', u, b),
        put: (u, b) => respond('PUT', u, b), patch: (u, b) => respond('PATCH', u, b),
        delete: (u, c) => respond('DELETE', u, c),
    };
    const store = Object.assign({}, stored);
    const $window = {localStorage: {
        getItem: (k) => (k in store ? store[k] : null),
        setItem: (k, v) => { store[k] = String(v); },
    }};
    const watchers = [];
    const scope = {$watch: (expr, fn) => watchers.push(fn), $on() {}};
    const notes = [];
    const notify = {success: (t) => notes.push(['ok', t]), warning: (t) => notes.push(['warn', t]), error: (t) => notes.push(['err', t])};
    const shows = [];
    const messagebox = {show: (o) => { shows.push(o); return settled(!opts || opts.confirm !== false); }};
    const intervals = [];
    const $interval = (fn) => { intervals.push(fn); return fn; };
    $interval.cancel = (fn) => { const i = intervals.indexOf(fn); if (i >= 0) { intervals.splice(i, 1); } };
    let search = {};
    const $location = {search(set) { if (set === undefined) { return search; } search = Object.assign({}, set); return {replace() {}}; }};
    controllers.LMNSquidIndexController(scope, $http, $window, $interval, messagebox, {set() {}}, (s) => s, notify, $location);
    const digest = () => watchers.forEach((fn) => fn());
    const tick = () => intervals.slice().forEach((fn) => fn());
    return {scope, calls, bodies, store, notes, digest, tick, intervals, routes, shows};
}

const SCHEMA = {instance: {properties: {
    http_port: {default: 3128}, cache_size_mb: {default: 1000},
    log_retention_days: {default: 30}, krb5_clockskew_seconds: {default: 300},
    image: {default: 'ghcr.io/faircomp/linuxmuster-squid@sha256:abc'},
}}};
const inst = (school, role, port) => ({school, role, name: school + '-' + role, http_port: port,
    state: {exists: true, running: true, health: 'healthy'}});
const ROUTES = {
    'GET /api/lmn/squid/connections': {status: 200, data: [
        {name: 'a', display_name: 'Server A', url: 'https://a:8443', schools: ['default-school'], token_set: true},
        {name: 'b', display_name: 'Server B', url: 'https://b:8443', schools: ['one', 'zeta'], token_set: true},
        {name: 'c', display_name: 'Server C', url: 'https://c:8443', schools: ['one'], token_set: true},
    ]},
    'GET /api/lmn/squid/a/overview': {status: 200, data: {version: '7.3.10', instances: [
        inst('default-school', 'teachers', 3128), inst('one', 'teachers', 3130)]}},
    'GET /api/lmn/squid/b/overview': {status: 200, data: {version: '7.3.10', instances: [
        inst('one', 'students', 3129), inst('beta', 'teachers', 3131)]}},
    'GET /api/lmn/squid/c/overview': {status: 502, data: {error: 'unreachable', status: null, message: 'down'}},
    'GET /api/lmn/squid/a/schema': {status: 200, data: SCHEMA},
    'GET /api/lmn/squid/b/schema': {status: 200, data: SCHEMA},
};

// --- view mode: default "server", stored per browser ---------------------------------------
let h = harness(ROUTES, {});
assert.strictEqual(h.scope.view.mode, 'server');
h.scope.setView('school');
assert.strictEqual(h.store['lmn_squid.view'], 'school');
assert.strictEqual(harness(ROUTES, {'lmn_squid.view': 'school'}).scope.view.mode, 'school');
assert.strictEqual(harness(ROUTES, {'lmn_squid.view': 'junk'}).scope.view.mode, 'server');

// --- school view: default-school first, then alphabetically; tags without instances; rows
//     from every server; the unreachable server named -----------------------------------------
h = harness(ROUTES, {'lmn_squid.view': 'school'});
const s = h.scope;
assert.deepStrictEqual(s.groups.map((g) => g.school), ['default-school', 'beta', 'one', 'zeta']);
const one = s.groups.find((g) => g.school === 'one');
assert.deepStrictEqual(one.rows.map((r) => r.conn.display_name + ':' + r.inst.name),
    ['Server B:one-students', 'Server A:one-teachers']);
assert.deepStrictEqual(s.groups.find((g) => g.school === 'zeta').rows, []);
assert.deepStrictEqual(s.downServers.map((c) => c.name), ['c']);
assert.deepStrictEqual(s.schoolList, ['default-school', 'beta', 'one', 'zeta']);

// filters work in the school view
s.filter.school = 'one'; h.digest();
assert.deepStrictEqual(s.groups.map((g) => g.school), ['one']);
s.filter.school = ''; s.filter.server = 'b'; h.digest();
assert.deepStrictEqual(s.groups.map((g) => g.school), ['beta', 'one', 'zeta']);
assert.deepStrictEqual(s.groups.find((g) => g.school === 'one').rows.map((r) => r.conn.name), ['b']);
assert.deepStrictEqual(s.downServers, []);
s.filter.server = ''; h.digest();

// --- new instance from a school panel: school filled in, server preselected only when exactly
//     one connection carries that school tag ------------------------------------------------------
s.createInstance('', 'zeta');
assert.strictEqual(s.instForm.conn, 'b');
assert.strictEqual(s.instForm.data.school, 'zeta');
assert.strictEqual(s.instForm.data.http_port, 3128);
s.createInstance('', 'one');            // tagged on b and c: the admin chooses
assert.strictEqual(s.instForm.conn, '');
assert.strictEqual(s.instForm.data.school, 'one');

// --- new instance from the top with no server: defaults appear once a server is chosen -------
s.createInstance(s.filter.server);
assert.strictEqual(s.instForm.conn, '');
assert.strictEqual(s.instForm.data.http_port, undefined);
s.instForm.conn = 'a';
s.changeTarget();
assert.deepStrictEqual(
    [s.instForm.data.http_port, s.instForm.data.cache_size_mb, s.instForm.data.log_retention_days, s.instForm.data.krb5_clockskew_seconds],
    [3128, 1000, 30, 300]);
// a value the admin typed is kept when the server changes
s.instForm.data.http_port = 3200;
s.instForm.conn = 'b';
s.changeTarget();
assert.strictEqual(s.instForm.data.http_port, 3200);
// saving without a server is refused before any request
s.createInstance('');
const before = h.calls.length;
s.saveInstance();
assert.strictEqual(h.calls.length, before);
assert.ok(s.instForm.errors._conn);

// --- server view keeps working: state labels -------------------------------------------------
assert.strictEqual(s.stateClass(inst('x', 'y', 1)), 'success');
assert.strictEqual(s.stateClass({state: {exists: true, running: false}}), 'danger');
assert.strictEqual(s.stateClass({state: {exists: true, running: true, health: 'starting'}}), 'warning');
assert.strictEqual(s.stateClass({state: {exists: false}}), 'default');

// --- every dialog closes through a controller function (the <dialog> scope trap) -----------
const c = s.connections[0];
const row = s.servers.a.instances[0];
s.addConnection(); s.closeConnForm(); assert.strictEqual(s.connForm, null);
s.editInstance(c, row); assert.ok(s.instForm); s.closeInstForm(); assert.strictEqual(s.instForm, null);
s.deleteInstance(c, row); s.closeDelete(); assert.strictEqual(s.deleteDialog, null);
s.openDetail(c, row, 'logs'); assert.ok(s.detail); s.closeDetail(); assert.strictEqual(s.detail, null);
// and the success paths close too
s.deleteInstance(c, row); s.confirmDelete(); assert.strictEqual(s.deleteDialog, null);

// --- a stored instance whose keytab is missing shows that, not "no container" ---------------
const missing = {state: {exists: false, running: false, problem: 'keytab', problem_detail: 'x'}};
assert.strictEqual(s.stateClass(missing), 'danger');
assert.strictEqual(s.stateText(missing), 'keytab missing');

// --- setup wizard: precheck, host key, start; the passwords leave the model ------------------
const R = Object.assign({}, ROUTES, {
    'GET /api/lmn/squid/site': {status: 200, data: {realm: 'LMN.LAN', schools: ['default-school', 'one']}},
    'POST /api/lmn/squid/setup/precheck': {status: 200, data: {ok: true, checks: []}},
    'POST /api/lmn/squid/setup/hostkey': {status: 200, data: {ip: '10.0.0.5', keytype: 'ssh-ed25519', fingerprint: 'SHA256:abc'}},
    'POST /api/lmn/squid/setup/start': {status: 200, data: {job: '0123456789abcdef'}},
    'GET /api/lmn/squid/jobs/0123456789abcdef': {status: 200, data: {status: 'running', steps: []}},
});
const w = harness(R, {});
const ws = w.scope;
ws.openWizard();
assert.strictEqual(ws.wizard.data.school, 'default-school');
ws.wizard.data.fqdn = 'Proxy.lmn.lan'; ws.wizardFqdnChanged();
assert.strictEqual(ws.wizard.data.name, 'proxy');
ws.wizard.data.ip = '10.0.0.5';
ws.wizardPrecheck();
assert.strictEqual(ws.wizard.precheck.ok, true);
ws.wizardHostkey();
assert.strictEqual(ws.wizard.hostkey.fingerprint, 'SHA256:abc');
ws.wizardInputChanged();                       // a changed address drops precheck and key
assert.strictEqual(ws.wizard.hostkey, null);
ws.wizardPrecheck(); ws.wizardHostkey();
ws.wizard.confirmed = true;
ws.wizard.data.password = 'pw'; ws.wizard.data.user = 'admin';
ws.wizardStart();
const startBody = w.bodies[w.calls.indexOf('POST /api/lmn/squid/setup/start')];
assert.strictEqual(startBody.fingerprint, 'SHA256:abc');
assert.strictEqual(startBody.password, 'pw');
assert.strictEqual(ws.wizard.data.password, '');      // gone from the browser model
assert.strictEqual(ws.wizard.step, 'run');
assert.strictEqual(w.intervals.length, 1);            // polling
w.routes['GET /api/lmn/squid/jobs/0123456789abcdef'] = {status: 200, data: {status: 'ok', steps: [], result: {connection: 'proxy'}}};
w.tick();
assert.strictEqual(ws.wizard.job.status, 'ok');
assert.strictEqual(w.intervals.length, 0);            // stopped when the job ended
ws.closeWizard();
assert.strictEqual(ws.wizard, null);

// a new instance on a host with a known FQDN gets the realm, the FQDN and the keytab name
ws.connections.push({name: 'proxy', display_name: 'Proxy', url: 'https://10.0.0.5:8443', schools: [], fqdn: 'proxy.lmn.lan'});
w.routes['GET /api/lmn/squid/proxy/schema'] = {status: 200, data: SCHEMA};
ws.createInstance('proxy', 'one');
assert.deepStrictEqual([ws.instForm.data.realm, ws.instForm.data.visible_hostname, ws.instForm.data.keytab_secret, ws.instForm.data.school],
    ['LMN.LAN', 'proxy.lmn.lan', 'proxy.keytab', 'one']);

// state-changing requests always carry JSON (the server refuses anything else)
const hz = harness({
    'GET /api/lmn/squid/connections': {status: 200, data: [
        {name: 'a', display_name: 'A', url: 'https://a:8443', fingerprint: 'ab'.repeat(32), schools: [], token_set: true},
        {name: '_1', display_name: 'Bad_Name', broken: true, problem: 'name: ...', schools: []},
    ]},
    'GET /api/lmn/squid/a/overview': {status: 200, data: {version: '7.3.10', instances: [inst('default-school', 'teachers', 3128)]}},
    'GET /api/lmn/squid/jobs': {status: 200, data: [{id: 'fedcba9876543210', kind: 'setup', target: '10.0.0.7', status: 'running'}]},
    'POST /api/lmn/squid/a/instances/default-school-teachers/restart': {status: 200, data: {}},
    'DELETE /api/lmn/squid/connections/a': {status: 200, data: {removed: 'a', account: {ok: true, message: 'deaktiviert'}}},
    'POST /api/lmn/squid/a/keytab': {status: 409, data: {error: 'busy', job: '0123456789abcdef', message: 'busy'}},
    'GET /api/lmn/squid/jobs/0123456789abcdef': {status: 200, data: {status: 'running', steps: []}},
});
const hzs = hz.scope;
assert.deepStrictEqual(hzs.connections.map((c) => c.name), ['a']);           // broken ones apart
assert.deepStrictEqual(hzs.brokenConnections.map((c) => c.name), ['_1']);
assert.strictEqual(hzs.runningJobs[0].id, 'fedcba9876543210');               // found after a reload
hzs.action(hzs.connections[0], hzs.servers.a.instances[0], 'restart');
assert.deepStrictEqual(hz.bodies[hz.calls.indexOf('POST /api/lmn/squid/a/instances/default-school-teachers/restart')], {});
hzs.removeConnection(hzs.connections[0]);
hzs.removeConnDialog.disable.account = true;
hzs.confirmRemoveConnection();
const delIdx = hz.calls.indexOf('DELETE /api/lmn/squid/connections/a?disable_account=1');
assert.ok(delIdx >= 0, hz.calls.join('\n'));
assert.strictEqual(hz.bodies[delIdx].headers['Content-Type'], 'application/json;charset=utf-8');
assert.deepStrictEqual(hz.bodies[delIdx].data, {});
// edit: a new address without the token is refused in the form already
hzs.editConnection({name: 'a', display_name: 'A', url: 'https://a:8443', fingerprint: 'ab'.repeat(32), schools: []});
hzs.connForm.data.url = 'https://evil.example:8443';
hzs.saveConnection();
assert.ok(hzs.connForm.errors.token && /token again/.test(hzs.connForm.errors.token));
hzs.connForm.data.url = 'https://a:8443';
hzs.connForm.data.display_name = 'A2';
hzs.connForm.errors = {};
hzs.saveConnection();
assert.ok(!hzs.connForm || !hzs.connForm.errors.token);
// B1: the edit sends the stored FQDN back (the server keeps it anyway)
hzs.editConnection({name: 'a', display_name: 'A', url: 'https://a:8443', fingerprint: 'ab'.repeat(32), schools: [], fqdn: 'a.lmn.lan'});
hzs.connForm.data.display_name = 'A3';
hzs.saveConnection();
const puts = hz.calls.map((c, i) => [c, i]).filter(([c]) => c === 'PUT /api/lmn/squid/connections/a');
assert.strictEqual(hz.bodies[puts[puts.length - 1][1]].fqdn, 'a.lmn.lan');
// keytab refused as busy: the dialog shows the running job instead
hzs.openKeytab({name: 'a', display_name: 'A', fqdn: 'a.lmn.lan'});
hzs.startKeytab();
assert.strictEqual(hzs.keytabForm.jobId, '0123456789abcdef');
assert.deepStrictEqual(hz.bodies[hz.calls.indexOf('POST /api/lmn/squid/a/keytab')], {fqdn: 'a.lmn.lan', drop_old_key: false});

// a keytab FQDN that is not this connection's proxy: the reasons are shown, no job
hz.routes['POST /api/lmn/squid/a/keytab'] = {status: 409, data: {error: 'precheck', precheck: {ok: false, checks: [{id: 'dns_a', status: 'error', message: 'nicht der Proxy dieser Verbindung'}]}}};
hzs.closeKeytab();
hzs.openKeytab({name: 'a', display_name: 'A', fqdn: ''});
hzs.keytabForm.fqdn = 'other.lmn.lan';
hzs.startKeytab();
assert.strictEqual(hzs.keytabForm.jobId, undefined);
assert.strictEqual(hzs.keytabForm.precheck.checks[0].message, 'nicht der Proxy dieser Verbindung');

// --- category filter (ADR-022): groups, search, variants, profile preview, bulk, own lists ---
const V = (id, label, def, warning, sources) => ({id, label, default: def, warning: warning || '', sources: sources || [], count: 5, missing: []});
const CATALOG = {available: true, built: 1795000000, domains: 5, building: false, last_run: {state: 'ok'},
    groups: [{id: 'youth', label: 'Jugendschutz'}, {id: 'bypass', label: 'Umgehung'}, {id: 'ads', label: 'Werbung'}, {id: 'distraction', label: 'Ablenkung'}, {id: 'expert', label: 'Experten'}],
    categories: [
        {id: 'porn', group: 'youth', label: 'Pornografie', description: 'explizit', examples: ['pornhub.com'], fail_closed: true, count: 3,
            variants: [V('both', 'UT1 und HaGeZi', true, '', [{name: 'UT1', license: 'CC BY-SA 4.0'}]), V('ut1', 'nur UT1', false)]},
        {id: 'nosafesearch', group: 'bypass', label: 'Suchmaschinen ohne SafeSearch', description: '', examples: [], count: 1, variants: [V('', '', true)]},
        {id: 'ads', group: 'ads', label: 'Werbung und Tracking', description: '', examples: ['doubleclick.net'], count: 1,
            variants: [V('light', 'Light', true), V('pro', 'Pro', false, 'bricht Seiten', [{name: 'HaGeZi Multi Pro', license: 'GPL-3.0'}])]},
        {id: 'social', group: 'distraction', label: 'Soziale Netzwerke', description: '', examples: ['instagram.com'], count: 1, variants: [V('', '', true)]},
        {id: 'shopping', group: 'expert', label: 'Online-Shopping', description: '', examples: [], warning: 'Schulmaterial', count: 1, variants: [V('', '', true)]}],
    profiles: {students: {label: 'Schüler', description: 'x', categories: ['porn', 'nosafesearch'], safesearch: {google: true, youtube: 'strict', bing: false, duckduckgo: false}},
        teachers: {label: 'Lehrkräfte', description: 'y', categories: [], safesearch: {google: false, youtube: 'off', bing: false, duckduckgo: false}}}};
const FV = {name: 'one-students', configured: false, settings: {categories: ['social'], variants: {}, schedules: {social: [{days: ['mo'], start: '08:00', end: '09:00'}]}, safesearch: {google: false, youtube: 'off', bing: false, duckduckgo: false}}, summary: {}};
const RF = Object.assign({}, ROUTES, {
    'GET /api/lmn/squid/b/catalog': {status: 200, data: CATALOG},
    'GET /api/lmn/squid/a/catalog': {status: 200, data: CATALOG},
    'GET /api/lmn/squid/b/instances/one-students/filter': {status: 200, data: FV},
    'PUT /api/lmn/squid/b/instances/one-students/filter': {status: 200, data: Object.assign({}, FV, {configured: true, applied: false, reason: 'image', missing_sources: ['hagezi-pro']})},
    'POST /api/lmn/squid/filter/bulk': {status: 200, data: {results: [{conn: 'b', name: 'one-students', ok: true, applied: true}, {conn: 'a', name: 'one-teachers', ok: false, error: 'unreachable', message: 'down'}]}},
    'GET /api/lmn/squid/b/catalog/custom': {status: 200, data: {sources: [], categories: [{id: 'own_x', label: 'Eigene', domains: 1}]}},
    'POST /api/lmn/squid/b/catalog/custom/categories': {status: 200, data: {id: 'own_y'}},
    'POST /api/lmn/squid/b/catalog/custom/sources': {status: 422, data: {error: 'http', status: 422, detail: [{loc: ['body', 'url'], msg: 'Value error, an https:// URL'}]}},
    'GET /api/lmn/squid/b/catalog/custom/categories/own_x/domains': {status: 200, data: {domains: ['a.example']}},
    'PUT /api/lmn/squid/b/catalog/custom/categories/own_x/domains': {status: 200, data: {domains: ['a.example', 'b.example']}},
});
const hf = harness(RF, {});
const fs_ = hf.scope;
const studentsRow = fs_.servers.b.instances.find((i) => i.name === 'one-students');
assert.strictEqual(fs_.suggestedProfile(studentsRow), 'students');
assert.strictEqual(fs_.suggestedProfile({role: 'teachers'}), 'teachers');
assert.strictEqual(fs_.suggestedProfile({role: 'gaeste'}), null);
assert.strictEqual(fs_.suggestedProfile({role: 'guests'}), 'guests');
assert.strictEqual(fs_.suggestedProfile({role: 'grundschule-students'}), 'primary');
assert.strictEqual(fs_.suggestedProfile({role: 'verwaltung'}), 'staff');
fs_.openDetail(fs_.connections[1], studentsRow, 'filter');
const f = fs_.detail.filter;
assert.ok(f && f.catalog.grouped.length === 5, 'catalog grouped');
// groups: only those with an active category start open (social is on)
assert.deepStrictEqual(Object.keys(f.ui.open).filter((k) => f.ui.open[k]).sort(), ['distraction']);
const groups = {};
f.catalog.grouped.forEach((g) => { groups[g.group.id] = g; });
assert.strictEqual(fs_.groupActive(groups.distraction), 1);
assert.strictEqual(fs_.catState(f.catalog.byId.social), 'scheduled');
assert.strictEqual(fs_.catState(f.catalog.byId.porn), 'off');
// search: label, example domains and source names match; a search opens every group
f.ui.query = 'doubleclick';
assert.ok(fs_.catMatches(f.catalog.byId.ads) && !fs_.catMatches(f.catalog.byId.porn));
assert.ok(fs_.groupVisible(groups.ads) && !fs_.groupVisible(groups.youth));
assert.ok(fs_.groupOpen(groups.expert));
f.ui.query = 'hagezi multi pro';
assert.ok(fs_.catMatches(f.catalog.byId.ads));
f.ui.query = '';
// all on / all off of a group
fs_.setGroup(groups.youth, true);
assert.strictEqual(f.checked.porn, true);
fs_.setGroup(groups.youth, false);
assert.strictEqual(f.checked.porn, false);
// variants: only non-default ones are sent; the warning of the chosen one is shown
f.checked.ads = true;
f.variants.ads = 'light';
assert.deepStrictEqual(fs_.filterBody(f).variants, {});
f.variants.ads = 'pro';
assert.deepStrictEqual(fs_.filterBody(f).variants, {ads: 'pro'});
assert.strictEqual(fs_.variantOf(f.catalog.byId.ads).warning, 'bricht Seiten');
f.variants.ads = 'nope';
assert.deepStrictEqual(fs_.filterBody(f).variants, {});
f.variants.ads = 'pro';
// profile preview: nothing changes until it is applied
fs_.previewProfile('students');
const diff = f.preview.diff;
assert.deepStrictEqual(diff.on, ['Pornografie', 'Suchmaschinen ohne SafeSearch']);
assert.deepStrictEqual(diff.off.sort(), ['Soziale Netzwerke', 'Werbung und Tracking']);
assert.deepStrictEqual(diff.schedules, ['Soziale Netzwerke']);
assert.ok(diff.safesearch.some((x) => x.key === 'youtube' && x.to === 'strict'));
assert.strictEqual(f.checked.social, true);
fs_.cancelPreview();
assert.strictEqual(f.preview, null);
fs_.previewProfile('students');
fs_.applyPreview();
assert.deepStrictEqual(fs_.filterBody(f).categories, ['porn', 'nosafesearch']);
assert.deepStrictEqual(fs_.filterBody(f).schedules, {});
assert.strictEqual(f.dirty, true);
// SafeSearch switched on without the category: the category is pre-selected and said so
f.checked.nosafesearch = false;
f.safesearch.bing = true;
fs_.safesearchChanged();
assert.strictEqual(f.checked.nosafesearch, true);
assert.ok(hf.notes.some((n) => n[0] === 'warn' && /SafeSearch/.test(n[1])));
// a schedule window only for a checked category, days in week order
f.checked.social = true;
fs_.addWindow('social');
f.schedules.social[0].days = {fr: true, mo: true};
assert.deepStrictEqual(fs_.filterBody(f).schedules, {social: [{days: ['mo', 'fr'], start: '07:45', end: '13:15'}]});
// save: stored but the image has no filter, and lists still to download: warnings
fs_.saveFilter();
assert.ok(hf.notes.some((n) => n[0] === 'warn' && /Update image/.test(n[1])));
assert.ok(hf.notes.some((n) => n[0] === 'warn' && /hagezi-pro/.test(n[1])));
// bulk: summary by group, changes per instance, filter and role selection
fs_.servers.a.instances[1].state.filter = {configured: true, active: ['porn', 'social'], variants: {}, scheduled: []};
fs_.openBulk();
assert.strictEqual(fs_.bulkSelected(), 1);
assert.ok(fs_.bulk.summary.length >= 1);
const teachersRow = fs_.bulk.rows.find((r) => r.inst.name === 'one-teachers');
// after the save the form shows the stored answer (social only): porn would go
assert.deepStrictEqual(teachersRow.diff, {on: 0, off: 1, now: 2});
fs_.bulk.query = 'server b';
assert.ok(fs_.bulk.rows.every((r) => fs_.bulkRowVisible(r) === (r.conn.name === 'b')));
fs_.bulkSelectVisible(true);
assert.strictEqual(fs_.bulkSelected(), 2);
fs_.bulk.query = '';
fs_.bulk.role = 'teachers';
fs_.bulkSelectRole();
assert.deepStrictEqual(fs_.bulk.rows.filter((r) => r.selected).map((r) => r.inst.name).sort(), ['beta-teachers', 'default-school-teachers', 'one-teachers']);
fs_.runBulk();
const bulkIdx = hf.calls.indexOf('POST /api/lmn/squid/filter/bulk');
assert.strictEqual(hf.bodies[bulkIdx].targets.length, 3);
assert.ok(hf.notes.some((n) => n[0] === 'warn' && /Not applied everywhere/.test(n[1])));
assert.strictEqual(fs_.bulkResultText({ok: true, applied: true}), 'active');
fs_.closeBulk(); assert.strictEqual(fs_.bulk, null);
// overview: rows sorted by school; active categories by group with variant/schedule marks
fs_.openFilterOverview();
assert.strictEqual(fs_.filterOverview.rows[0].inst.school, 'default-school');
// the template repeats over row.groups: computed once, the same array on every digest
// (a function returning new objects inside ng:repeat never settles and leaves raw {{ }})
assert.ok(fs_.filterOverview.rows.every((r) => Array.isArray(r.groups)));
const firstGroups = fs_.filterOverview.rows[0].groups;
assert.strictEqual(fs_.filterOverview.rows[0].groups, firstGroups);
const og = fs_.overviewGroups(fs_.connections[0], {active: ['porn', 'ads'], variants: {ads: 'pro'}, scheduled: ['ads']});
assert.deepStrictEqual(og.map((g) => [g.group.id, g.items.length, g.total]), [['youth', 1, 1], ['ads', 1, 1]]);
assert.deepStrictEqual(og[1].items[0], {label: 'Werbung und Tracking', variant: 'Pro', scheduled: true});
fs_.closeFilterOverview(); assert.strictEqual(fs_.filterOverview, null);
assert.strictEqual(fs_.filterText({state: {filter: {configured: false}}}), 'not set up');
assert.strictEqual(fs_.filterText({state: {filter: {configured: true, categories: 4}}}), '4 categories');
// own lists of a server
fs_.openOwn(fs_.connections[1]);
assert.strictEqual(fs_.own.data.categories[0].id, 'own_x');
fs_.own.newCat = {id: 'own_y', label: 'Y', description: ''};
fs_.addOwn('categories');
assert.deepStrictEqual(hf.bodies[hf.calls.indexOf('POST /api/lmn/squid/b/catalog/custom/categories')], {id: 'own_y', label: 'Y', description: ''});
fs_.own.newSrc.url = 'http://x';
fs_.addOwn('sources');
assert.ok(fs_.own.errors.url && fs_.own.error);
fs_.editOwnDomains({id: 'own_x', label: 'Eigene'});
assert.strictEqual(fs_.own.edit.text, 'a.example');
fs_.own.edit.text = 'a.example\nb.example, ';
fs_.saveOwnDomains();
assert.deepStrictEqual(hf.bodies[hf.calls.indexOf('PUT /api/lmn/squid/b/catalog/custom/categories/own_x/domains')], {domains: ['a.example', 'b.example']});
assert.strictEqual(fs_.own.edit, null);
fs_.closeOwn(); assert.strictEqual(fs_.own, null);
// "why blocked?": the variants a name is listed in, by label
assert.strictEqual(fs_.variantLabels({category: 'ads', variants: ['pro']}), 'Pro');
// an empty filter opens youth protection only
const empty = harness(Object.assign({}, RF, {'GET /api/lmn/squid/b/instances/one-students/filter': {status: 200, data: Object.assign({}, FV, {settings: {categories: [], variants: {}, schedules: {}, safesearch: {}}})}}), {});
empty.scope.openDetail(empty.scope.connections[1], empty.scope.servers.b.instances.find((i) => i.name === 'one-students'), 'filter');
assert.deepStrictEqual(Object.keys(empty.scope.detail.filter.ui.open).filter((k) => empty.scope.detail.filter.ui.open[k]), ['youth']);
// server times in the server's zone, named; schedules show their zone
assert.strictEqual(fs_.timeText(1795525200, 'Europe/Berlin'), '24.11.2026, 14:00 (Europe/Berlin)');
assert.strictEqual(fs_.timeText(1795525200, 'UTC'), '24.11.2026, 13:00 (UTC)');
fs_.openDetail(fs_.connections[1], studentsRow, 'filter');
assert.strictEqual(fs_.scheduleZone(), 'Europe/Berlin');
fs_.detail.filter.view.timezone = 'Etc/UTC';
assert.strictEqual(fs_.scheduleZone(), 'Etc/UTC');
// details on demand, all groups folded at once
fs_.toggleInfo(fs_.detail.filter.catalog.byId.ads);
assert.strictEqual(fs_.detail.filter.ui.info.ads, true);
fs_.setAllOpen(false);
assert.ok(Object.keys(fs_.detail.filter.ui.open).every((k) => !fs_.detail.filter.ui.open[k]));

// a category with variants always has one chosen (no empty select after a template)
fs_.openDetail(fs_.connections[1], studentsRow, 'filter');
fs_.detail.filter.catalog.categories.filter((c) => c.defaultVariant).forEach((c) => {
    assert.ok(c.id in fs_.detail.filter.variants, 'variant chosen for ' + c.id);
});

// --- round 2: internet use settings (E1), audit, the instance as a page, unsaved filter guard --
const ACT = Object.assign({}, ROUTES, {
    'GET /api/lmn/squid/a/activity': {status: 200, data: {timezone: 'Europe/Berlin', lesson_hours: ['07:45', '16:00'], instances: [
        {name: 'default-school-teachers', enabled: false, retention_days: 7, usage: {days: 0, bytes: 0}}]}},
    'PUT /api/lmn/squid/a/instances/default-school-teachers/activity': {status: 500, data: {error: 'http', status: 500, detail: {code: 'apply_failed', message: 'activity log not changed: x'}}},
    'GET /api/lmn/squid/a/activity/audit': {status: 200, data: {total: 1, entries: [{ts: 1, actor: 'dslehr01', action: 'day'}]}},
    'GET /api/lmn/squid/a/instances/default-school-teachers/status': {status: 200, data: {exists: true}},
});
const ha = harness(ACT, {});
const sa = ha.scope;
const teachers = sa.servers.a.instances.find((i) => i.name === 'default-school-teachers');
assert.strictEqual(teachers.activity.enabled, false, 'the row knows the internet use state');
sa.askEnable(sa.connections[0], sa.servers.a.activity.instances[0]);
sa.enableDialog.confirmed = true;
sa.confirmEnable();
const put = ha.bodies[ha.calls.indexOf('PUT /api/lmn/squid/a/instances/default-school-teachers/activity')];
assert.deepStrictEqual(put, {enabled: true, retention_days: 7, privacy_confirmed: true});
assert.ok(/not changed; the instance runs as before/.test(sa.enableDialog.error), sa.enableDialog.error);
sa.setSection('audit');
assert.strictEqual(sa.audit.entries.length, 1);
assert.strictEqual(sa.auditActionLabel('day'), 'Student day');
// the instance page: opened from the address after its server loaded
let hd = harness(ACT, {});
hd.scope.openDetail(hd.scope.connections[0], teachers, 'status');
assert.ok(hd.scope.detail);
hd.scope.showTab('blocklist');
assert.strictEqual(hd.scope.detail.tab, 'blocklist');
hd.scope.closeDetail();
assert.strictEqual(hd.scope.detail, null);
// unsaved filter changes: the guard asks; "cancel" keeps the page and the changes
hd = harness(ACT, {}, {confirm: false});
hd.scope.openDetail(hd.scope.connections[0], teachers, 'status');
hd.scope.detail.tab = 'filter';
hd.scope.detail.filter = {dirty: true};
hd.scope.closeDetail();
assert.strictEqual(hd.shows.length, 1);
assert.ok(hd.scope.detail && hd.scope.detail.filter.dirty, 'cancel keeps the unsaved changes');
hd.scope.showTab('status');
assert.strictEqual(hd.scope.detail.tab, 'filter');
// confirmed: leaves
hd = harness(ACT, {});
hd.scope.openDetail(hd.scope.connections[0], teachers, 'status');
hd.scope.detail.tab = 'filter';
hd.scope.detail.filter = {dirty: true};
hd.scope.closeDetail();
assert.strictEqual(hd.scope.detail, null);

// --- "whose data" of the audit log: stored machine-readable, shown through gettext (cold check m3)
{
    const a = harness(ROUTES, {}).scope.auditScopeText;
    assert.strictEqual(a('all visible users (default-school)'), 'all visible people (default-school)');
    assert.strictEqual(a('user s5a1 domain x.example'), 'person s5a1, domain x.example');
    assert.strictEqual(a('class extraklasse'), 'class extraklasse');
    assert.strictEqual(a('project p1'), 'project p1');
    assert.strictEqual(a('all schools'), 'all schools');
    assert.strictEqual(a(undefined), '');
}

// --- every helper a template evaluates answers on the started page (lab B2)
const helpers = require('./template_helpers.js');
const fresh = harness(ROUTES, {});
const checked = helpers(fresh.scope, ['index.html', 'instance-row.html', 'server-menu.html'], 'management');
console.log('template helpers of the management page: ' + checked.length);

console.log('controller checks: ok');
