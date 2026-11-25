// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Runs the built bundle's activity controller (ADR-023) in node against stand-ins of angular,
// $http and notify: time ranges, a class with members without activity, the heat map, the
// requests the page sends. usage: node activity_check.js <resources/build/all.js>
'use strict';
const fs = require('fs');
const assert = require('assert');

process.env.TZ = 'Europe/Berlin';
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
    forEach: (obj, fn) => { (obj || []).forEach ? obj.forEach(fn) : Object.keys(obj).forEach((k) => fn(obj[k], k)); },
};
new Function(fs.readFileSync(process.argv[2], 'utf8'))();
const Ctrl = controllers.LMNSquidActivityController;
assert(Ctrl, 'activity controller registered');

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

const posts = [];
const scopeAnswer = {
    role: 'teacher', school: 'default-school', schools: [], can_export: false, is_global: false,
    groups: [{kind: 'class', name: '5a', count: 2, members: [
        {user: 's5a1', display: 'Anna'}, {user: 's5a2', display: 'Ben'}]}],
};
const $http = {
    get(url) {
        assert.strictEqual(url, '/api/lmn/squid-activity/scope');
        return settled(true, {data: scopeAnswer});
    },
    post(url, body) {
        posts.push([url, body]);
        if (url.endsWith('/query/users')) {
            return settled(true, {data: {users: [{user: 's5a1', display: 'Anna', requests: 5, blocked: 1, domains: 2, last: 1, active_now: true}], unreachable: []}});
        }
        if (url.endsWith('/query/timeline')) {
            return settled(true, {data: {rows: [], unreachable: []}});
        }
        return settled(true, {data: {domains: [], unreachable: []}});
    },
    put() { return settled(true, {data: {}}); },
};
const $scope = {$on() {}};
const notify = {error(m) { throw new Error('notify.error ' + m); }, success() {}, warning() {}};
const $interval = () => 1;
$interval.cancel = () => {};
Ctrl($scope, $http, $interval, {}, {set() {}}, (s) => s, notify);

// first load: scope, then the overview of all my students for today
assert.strictEqual($scope.info.role, 'teacher');
assert.strictEqual(posts[0][0], '/api/lmn/squid-activity/query/users');
assert.strictEqual(posts[0][1].group, null);

// a class: its members without activity are shown with zeros
$scope.sel.group = 'class:5a';
$scope.changeGroup();
const last = posts[posts.length - 1][1];
assert.deepStrictEqual(last.group, {kind: 'class', name: '5a'});
assert.deepStrictEqual($scope.rows.map((r) => [r.user, r.requests]), [['s5a1', 5], ['s5a2', 0]]);
assert.strictEqual($scope.rowVisible({user: 's5a2', display: 'Ben', requests: 0, blocked: 0}), true);
$scope.tableFilter.activeOnly = true;
assert.strictEqual($scope.rowVisible({user: 's5a2', display: 'Ben', requests: 0, blocked: 0}), false);

// ranges in local time
const noon = new Date(2026, 10, 25, 12, 34, 56).getTime();
const day = $scope.rangeOf('today', noon);
assert.strictEqual(new Date(day[0] * 1000).getHours(), 0);
const hour = $scope.rangeOf('hour', noon);
assert.strictEqual(new Date(hour[0] * 1000).getMinutes(), 0);
assert.strictEqual(new Date(hour[0] * 1000).getHours(), 12);
const week = $scope.rangeOf('week', noon);
assert.strictEqual(new Date(week[0] * 1000).getDate(), 19);
const lesson = $scope.rangeOf('lesson', noon);
assert.strictEqual(new Date(lesson[0] * 1000).getHours(), 7);
assert(lesson[1] > lesson[0]);

// heat map: 7 days x 24 hours, the hour with data coloured
const t = Math.floor(new Date(2026, 10, 25, 9, 0, 0).getTime() / 1000);
const heat = $scope.buildHeat([{t: t, requests: 10, blocked: 2}], noon);
assert.strictEqual(heat.length, 7);
assert.strictEqual(heat[6].cells.length, 24);
assert.strictEqual(heat[6].cells[9].requests, 10);
assert.strictEqual(heat[6].cells[9].blocked, 2);
assert.notStrictEqual(heat[6].cells[9].color, heat[6].cells[8].color);

// one user: heat map and domains are asked for that user only
$scope.openUser({user: 's5a1', display: 'Anna'});
const asked = posts.slice(-2);
assert.strictEqual(asked[0][1].user, 's5a1');
assert.strictEqual(asked[0][1].resolution, 'hour');
assert.strictEqual(asked[1][1].user, 's5a1');
assert.strictEqual(asked[1][1].group, null);
$scope.closeDetail();
assert.strictEqual($scope.detail, null);
console.log('activity controller ok');
