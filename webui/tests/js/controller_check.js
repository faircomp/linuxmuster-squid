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
};
global.angular = {
    module: () => mod,
    isArray: Array.isArray,
    copy: (x) => JSON.parse(JSON.stringify(x)),
    toJson: JSON.stringify,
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

function harness(routes, stored) {
    const calls = [];
    const respond = (method, url) => {
        calls.push(method + ' ' + url);
        const r = routes[method + ' ' + url.split('?')[0]];
        if (!r) { return settled(false, {status: 404, data: {error: 'http', status: 404}}); }
        return settled(r.status < 400, {status: r.status, data: r.data});
    };
    const $http = {
        get: (u) => respond('GET', u), post: (u) => respond('POST', u),
        put: (u) => respond('PUT', u), patch: (u) => respond('PATCH', u),
        delete: (u) => respond('DELETE', u),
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
    const messagebox = {show: () => settled(true)};
    controllers.LMNSquidIndexController(scope, $http, $window, messagebox, {set() {}}, (s) => s, notify);
    const digest = () => watchers.forEach((fn) => fn());
    return {scope, calls, store, notes, digest};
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
assert.deepStrictEqual(s.schools(), ['default-school', 'beta', 'one', 'zeta']);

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

console.log('controller checks: ok');
