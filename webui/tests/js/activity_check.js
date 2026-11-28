// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Runs the built bundle's activity controller (ADR-023) in node against stand-ins of angular,
// $http, $location and notify: the page from the query string, which requests each page makes
// (the start page asks no proxy for activity data), time ranges in the proxies' zone, sessions,
// the heat map, live deltas, German numbers and times.
// usage: node activity_check.js <resources/build/all.js>
'use strict';
const fs = require('fs');
const assert = require('assert');

process.env.TZ = 'America/New_York';  // the browser in another zone than the proxies
const controllers = {};
const factories = {};
const filters = {};
const mod = {
    config() { return mod; },
    controller(name, fn) { controllers[name] = fn; return mod; },
    factory(name, fn) { factories[name] = fn; return mod; },
    filter(name, fn) { filters[name] = fn; return mod; },
};
global.angular = {
    module: () => mod,
    isArray: Array.isArray,
    copy: (x) => (x === undefined ? x : JSON.parse(JSON.stringify(x))),
    toJson: JSON.stringify,
    equals: (a, b) => JSON.stringify(a) === JSON.stringify(b),
    extend: Object.assign,
    forEach: (obj, fn) => { if (!obj) { return; } if (Array.isArray(obj)) { obj.forEach(fn); } else { Object.keys(obj).forEach((k) => fn(obj[k], k)); } },
};
new Function(fs.readFileSync(process.argv[2], 'utf8'))();
const Ctrl = controllers.LMNSquidActivityController;
assert(Ctrl, 'activity controller registered');
const T = factories.lmnSquidTime();
const lmnNum = filters.lmnNum();
const lmnTime = filters.lmnTime(T);

// ---- German numbers and times in the proxies' zone
assert.strictEqual(lmnNum(4642016), '4.642.016');
assert.strictEqual(lmnNum(0.5), '0,5');
const t0 = Date.UTC(2026, 10, 25, 9, 7) / 1000;  // 10:07 in Berlin
assert.strictEqual(lmnTime(t0, 'Europe/Berlin', 'time'), '10:07');
assert.strictEqual(lmnTime(t0, 'Europe/Berlin', 'datetime'), '25.11.2026, 10:07');
assert.strictEqual(lmnTime('2026-11-25T11:00:53+00:00', 'Europe/Berlin', 'datetime'), '25.11.2026, 12:00');
assert.strictEqual(T.dayOf(t0, 'Europe/Berlin'), '2026-11-25');
assert.strictEqual(T.dayStart('2026-11-25', 'Europe/Berlin'), Date.UTC(2026, 10, 24, 23, 0) / 1000);
// across the change to summer time
assert.strictEqual(T.dayStart('2027-03-29', 'Europe/Berlin'), Date.UTC(2027, 2, 28, 22, 0) / 1000);
assert.strictEqual(T.at('2026-11-25', '07:45', 'Europe/Berlin'), Date.UTC(2026, 10, 25, 6, 45) / 1000);
assert.strictEqual(T.addDays('2026-03-01', -1), '2026-02-28');

function settled(ok, value) {
    return {
        then(onOk, onErr) {
            const cb = ok ? onOk : onErr;
            if (!cb) { return settled(ok, value); }
            const out = cb(value);
            return out && out.then ? out : settled(true, out);
        },
        finally(cb) { cb(); return settled(ok, value); },
    };
}

function harness(search, failures) {
    const requests = [];
    let routeUpdate = null;
    const answers = {
        '/scope': {role: 'teacher', school: 'default-school', schools: [], is_global: false, can_export: false,
            timezone: 'Europe/Berlin', lesson_hours: ['07:45', '16:00'], oldest: '2026-11-20',
            category_labels: {gambling: 'Glücksspiel'}, unreachable: [],
            groups: [{kind: 'class', name: '5a', count: 2, students: 2}]},
        '/group/class/5a/members': {members: [{user: 's5a1', display: 'Anna', role: 'student'}, {user: 's5a2', display: 'Ben', role: 'student'}], teachers_hidden: 0},
        '/query/users': {users: [{user: 's5a1', requests: 5, blocked: 1, last: t0, active_now: true}], unreachable: [{connection: 'old', kind: 'too_old', message: 'x'}]},
        '/query/day': {display: 'Anna', classes: ['5a'], etags: {p: '"e"'}, unreachable: [],
            minutes: [[t0, 3, 0, 2], [t0 + 60, 2, 1, 1], [t0 + 600, 1, 0, 1]],
            domains: [{domain: 'a.example', minutes: 2, requests: 5, blocked: 1, category: 'gambling', categories: [], background: false, first: t0, last: t0 + 60},
                {domain: 'ads.example', minutes: 1, requests: 1, blocked: 0, category: null, categories: ['ads'], background: true, first: t0, last: t0}],
            other: {count: 0, requests: 0}, totals: {active_minutes: 3, requests: 6, blocked: 1, domains: 2, first: t0, last: t0 + 600}, cursor: (t0 + 600) / 60},
        '/query/timeline': {rows: [], etags: {}, unreachable: []},
        '/query/blocked': {domains: [{domain: 'a.example', blocked: 1, users: 1, category: 'gambling'}], unreachable: []},
    };
    const answer = (url) => {
        const key = url.replace('/api/lmn/squid-activity', '');
        if (failures && failures[key]) { return settled(false, failures[key]); }
        return settled(true, {data: answers[key]});
    };
    const $http = {
        get(url, cfg) { requests.push(['GET', url, cfg && cfg.params]); return answer(url); },
        post(url, body) { requests.push(['POST', url, body]); return answer(url); },
    };
    let current = Object.assign({}, search);
    const $location = {
        search(set) {
            if (set === undefined) { return current; }
            current = {};
            Object.keys(set).forEach((k) => { if (set[k] !== null && set[k] !== undefined && set[k] !== '') { current[k] = set[k]; } });
            if (routeUpdate) { routeUpdate(); }
            return $location;
        },
    };
    const $scope = {$on(name, fn) { if (name === '$routeUpdate') { routeUpdate = fn; } }};
    const $interval = () => 1;
    $interval.cancel = () => {};
    const notify = {error(m) { throw new Error('notify.error ' + m); }, success() {}, warning() {}};
    Ctrl($scope, $http, $interval, $location, {}, [{hidden: false}], {set() {}}, (s) => s, notify, T);
    return {$scope, requests, $location};
}

// ---- the start page asks for the scope only: no activity data
let h = harness({});
assert.strictEqual(h.$scope.page, 'start');
assert.deepStrictEqual(h.requests.map((r) => r[1]), ['/api/lmn/squid-activity/scope']);
assert.strictEqual(h.$scope.href({group: 'class:5a'}), '/view/lmn/squid-activity?group=class%3A5a');

// ---- a class: its members and one list query, members without activity shown with zeros
h.$location.search({group: 'class:5a'});
assert.strictEqual(h.$scope.page, 'group');
let urls = h.requests.slice(1).map((r) => r[1]);
assert.deepStrictEqual(urls, ['/api/lmn/squid-activity/group/class/5a/members', '/api/lmn/squid-activity/query/users']);
const usersBody = h.requests[2][2];
assert.deepStrictEqual(usersBody.group, {kind: 'class', name: '5a'});
assert.strictEqual(usersBody.with_domains, undefined, 'no domain count for the list');
assert.deepStrictEqual(h.$scope.rows.map((r) => [r.user, r.requests]), [['s5a1', 5], ['s5a2', 0]]);
assert.strictEqual(h.$scope.failures[0].kind, 'too_old');
assert.ok(/version too old/.test(h.$scope.failureText(h.$scope.failures[0])));
// "today" starts at midnight in Berlin, whatever the browser's zone
const day = new Date(usersBody.since * 1000);
assert.strictEqual(T.format(usersBody.since, 'Europe/Berlin', 'time'), '00:00', day.toISOString());
// aggregates only when opened
const before = h.requests.length;
h.$scope.toggleAgg('blocked');
assert.strictEqual(h.requests.length, before + 1);
assert.strictEqual(h.requests[before][1], '/api/lmn/squid-activity/query/blocked');

// ---- a student: one day and one heat map
h.$location.search({user: 's5a1', group: 'class:5a'});
assert.strictEqual(h.$scope.page, 'user');
urls = h.requests.slice(before + 1).map((r) => r[1]);
assert.deepStrictEqual(urls, ['/api/lmn/squid-activity/query/day', '/api/lmn/squid-activity/query/timeline']);
assert.strictEqual(h.$scope.sessions.length, 2, 'a gap of 8 minutes splits the sessions');
assert.deepStrictEqual([h.$scope.sessions[0].start, h.$scope.sessions[0].end, h.$scope.sessions[0].minutes], [t0, t0 + 120, 2]);
assert.strictEqual(h.$scope.blockedTicks.length, 1);
assert.deepStrictEqual(h.$scope.domainsShown.rows.map((d) => d.domain), ['a.example'], 'background services hidden');
h.$scope.sel.background = true;
h.$scope.refreshDomains();
assert.strictEqual(h.$scope.domainsShown.rows.length, 2);
assert.strictEqual(h.$scope.categoryLabel('gambling'), 'Glücksspiel');
assert.strictEqual(h.$scope.heat.length, 7);
assert.strictEqual(h.$scope.heat[6].cells.length, 24);
// a session of 4-minute gaps stays one
assert.strictEqual(h.$scope.buildSessions([[0, 1, 0, 1], [300, 1, 0, 1]]).length, 1);
assert.strictEqual(h.$scope.buildSessions([[0, 1, 0, 1], [360, 1, 0, 1]]).length, 2);
// live delta: minutes from the cursor on replace the last ones
h.$scope.mergeLive({display: 'Anna', minutes: [[t0 + 600, 4, 0, 1], [t0 + 660, 1, 0, 1]], domains: [], other: {count: 0},
    totals: {active_minutes: 4, requests: 9, blocked: 1, domains: 2, first: t0, last: t0 + 660}, cursor: (t0 + 660) / 60});
assert.deepStrictEqual(h.$scope.dayData.minutes.map((m) => [m[0] - t0, m[1]]), [[0, 3], [60, 2], [600, 4], [660, 1]]);
// the domain drill-down asks for that domain's minutes
h.$scope.openDomain({domain: 'a.example', first: t0, last: t0 + 60, category: 'gambling', categories: []});
const drill = h.requests[h.requests.length - 1];
assert.strictEqual(drill[2].domain, 'a.example');
assert.strictEqual(drill[2].resolution, 'minute');
assert.strictEqual(h.$scope.domainDetail.label, 'Glücksspiel');
// a part of the day: school hours of the proxies' zone
h.$scope.setPart('lesson');
const lessonBody = h.requests[h.requests.length - 1][2];
assert.strictEqual(T.format(lessonBody.start, 'Europe/Berlin', 'time'), '07:45');
assert.strictEqual(T.format(lessonBody.end, 'Europe/Berlin', 'time'), '16:00');
// the date navigation stops at the oldest stored day
h.$scope.sel.day = '2026-11-20';
assert.strictEqual(h.$scope.canGoBack(), false);
h.$scope.sel.day = '2026-11-21';
assert.strictEqual(h.$scope.canGoBack(), true);
// ---- a person outside one's classes (cold recheck m1): the WebUI answers 404 "scope"; the page
//      says so inline, no toast (the harness's notify.error throws), no empty student page
{
    const refused = {status: 404, data: {error: 'scope', message: 'user not in your scope'}};
    const out = harness({user: 'dsextra01'}, {'/query/day': refused, '/query/timeline': refused});
    assert.strictEqual(out.$scope.page, 'user');
    assert.strictEqual(out.$scope.person.denied, true, 'inline "not in your classes"');
}

// ---- every helper the template evaluates answers on the started page (lab B2)
const helpers = require('./template_helpers.js');
const checked = helpers(harness({}).$scope, ['activity.html'], 'internet use');
console.log('template helpers of the internet use page: ' + checked.length);
console.log('activity controller ok');
