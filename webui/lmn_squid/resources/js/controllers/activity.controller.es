// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
// Internetnutzung (ADR-023): start page, class list and the student page, all on one route; the
// page comes from the query string. ES5 on purpose (webui/build_plugin.py). The server decides
// what the person may see; every request for activity data is audited on the proxy, so this page
// asks only for what it shows: nothing on the start page, one cheap list for a class, one day and
// one heat map for a student, details only when opened.
angular.module('lmn.squid').controller('LMNSquidActivityController', function ($scope, $http, $interval, $location, $window, $document, pageTitle, gettext, notify, lmnSquidTime) {
    'use strict';
    pageTitle.set(gettext('Internet use'));

    var API = '/api/lmn/squid-activity';
    var VIEW_URL = '/view/lmn/squid-activity';
    var SESSION_GAP = 4 * 60;      // minutes without activity that still belong to one session
    var GROUP_LIVE = 60;           // seconds
    var USER_LIVE = 30;            // the collector runs every 30 s; faster brings nothing
    var LIVE_MAX = 15 * 60;        // live updates end after 15 minutes
    var HEAT_DAYS = 7;
    var T = lmnSquidTime;

    $scope.loaded = false;
    $scope.loadError = '';
    $scope.busy = false;
    $scope.info = {groups: [], schools: []};
    $scope.tz = 'Europe/Berlin';
    $scope.page = 'start';
    $scope.sel = {school: '', range: 'today', part: 'day', live: false, teachers: false, background: false, day: ''};
    $scope.failures = [];
    $scope.showFailures = false;
    $scope.people = {selected: null};
    $scope.tiles = {filter: ''};
    $scope.group = null;
    $scope.groupKey = '';
    $scope.members = [];
    $scope.teachersHidden = 0;
    $scope.rows = [];
    $scope.loadedRows = false;
    $scope.anyActivity = false;
    $scope.tableFilter = {text: '', activeOnly: false, blockedOnly: false};
    $scope.sort = {key: 'active', reverse: false};
    $scope.sortKeys = ['-active_now', 'display'];
    $scope.agg = {
        blocked: {open: false, rows: []},
        domains: {open: false, rows: [], background: false},
        search: {open: false, rows: [], domain: ''}
    };
    $scope.person = {};
    $scope.dayData = null;
    $scope.sessions = [];
    $scope.chosenSession = null;
    $scope.blockedTicks = [];
    $scope.axis = {ticks: []};
    $scope.domainsShown = {rows: [], other: {count: 0}};
    $scope.domainDetail = {};
    $scope.heat = [];
    $scope.dateInput = {value: null};
    $scope.hours = [];
    var h;
    for (h = 0; h < 24; h++) {
        $scope.hours.push(h);
    }
    $scope.groupRanges = [
        {id: 'today', label: gettext('Today so far')},
        {id: 'hour', label: gettext('This hour')},
        {id: 'lesson', label: gettext('School hours')}
    ];
    $scope.dayParts = [
        {id: 'day', label: gettext('Whole day')},
        {id: 'lesson', label: gettext('School hours')},
        {id: 'hour', label: gettext('This hour')}
    ];

    // ------------------------------------------------------------------ helpers
    function now() {
        return Math.floor(Date.now() / 1000);
    }

    // Translated when shown, not when the controller starts: on a page opened directly the
    // catalogue may arrive after this controller ran (lab: details stayed English).
    function failureKindText(kind) {
        switch (kind) {
        case 'unreachable': return gettext('not reachable');
        case 'timeout': return gettext('does not answer in time (5 s)');
        case 'too_old': return gettext('version too old for this function (update linuxmuster-squid)');
        case 'auth': return gettext('token refused');
        case 'allowlist': return gettext('refuses this server (tls_allowed_clients)');
        case 'tls':
        case 'fingerprint': return gettext('certificate does not match the stored fingerprint');
        case 'too_large': return gettext('answer too large: choose a shorter range or one class');
        default: return gettext('error');
        }
    }
    function limitText(code) {
        switch (code) {
        case 'range_too_long': return gettext('time range too long');
        case 'too_many_users': return gettext('too many people at once');
        case 'too_many_hits': return gettext('too many hits: choose a shorter range or a longer domain name');
        case 'query_too_large': return gettext('query too large: choose a shorter range or fewer people');
        default: return '';
        }
    }
    $scope.failureText = function (f) {
        if (!f) {
            return '';
        }
        if (f.kind === 'limit') {
            return limitText(f.code) || f.message;
        }
        return failureKindText(f.kind) + (f.kind === 'error' && f.message ? ': ' + f.message : '');
    };
    $scope.toggleFailures = function () { $scope.showFailures = !$scope.showFailures; };

    function noteFailures(list) {
        $scope.failures = list || [];
    }

    function errorText(resp) {
        var data = resp && resp.data;
        if (data && data.error === 'export_incomplete') {
            return gettext('Export refused: a proxy server cannot deliver its part.') + ' ' +
                (data.unreachable || []).map(function (f) { return f.connection + ': ' + $scope.failureText(f); }).join('; ');
        }
        if (data && data.error === 'export_too_large') {
            return gettext('Export too large: choose a shorter range or one class.');
        }
        if (data && data.error === 'scope') {
            return gettext('Not in your classes and projects.');
        }
        if (data && (data.error === 'bridge_down' || data.error === 'bridge_timeout')) {
            return gettext('The service of the internet use on the school server does not answer (linuxmuster-squid-webui-activity).');
        }
        if (data && data.error === 'bridge') {
            return gettext('Internal error of the service of the internet use; details in its journal (journalctl -u linuxmuster-squid-webui-activity).');
        }
        if (data && data.error === 'rate') {
            return gettext('Too many requests in a short time; please wait a moment.');
        }
        if (data && data.error === 'directory') {
            return gettext('The user directory (AD) could not be read; details in the journal (journalctl -u linuxmuster-squid-webui-activity).');
        }
        if (data && data.message) {
            return data.message;
        }
        return gettext('Request failed') + ' (' + (resp && resp.status) + ')';
    }

    $scope.href = function (params) {
        var parts = [];
        var all = angular.copy(params || {});
        if ($scope.sel.school && !all.school) {
            all.school = $scope.sel.school;
        }
        angular.forEach(['school', 'group', 'user', 'day'], function (k) {
            if (all[k]) {
                parts.push(k + '=' + encodeURIComponent(all[k]));
            }
        });
        return VIEW_URL + (parts.length ? '?' + parts.join('&') : '');
    };

    function go(params) {
        var all = angular.copy(params || {});
        if ($scope.sel.school && !all.school) {
            all.school = $scope.sel.school;
        }
        $location.search(all);
    }

    $scope.categoryLabel = function (id) {
        return ($scope.info.category_labels || {})[id] || id;
    };

    $scope.durationText = function (minutes) {
        if (!minutes) {
            return '0 min';
        }
        var hh = Math.floor(minutes / 60);
        var mm = minutes % 60;
        return (hh ? hh + ' h ' : '') + mm + ' min';
    };

    function lesson(day) {
        var lh = $scope.info.lesson_hours || ['07:45', '16:00'];
        return [T.at(day, lh[0], $scope.tz), T.at(day, lh[1], $scope.tz)];
    }

    function currentHour(day) {
        var p = T.parts(now(), $scope.tz);
        var two = (p.h < 10 ? '0' : '') + p.h;
        var start = T.at(day, two + ':00', $scope.tz);
        return [start, start + 3600];
    }

    // since/until of the class list's range (today in the proxies' zone)
    function groupRange(id, t) {
        var day = T.dayOf(t, $scope.tz);
        if (id === 'hour') {
            return [currentHour(day)[0], t + 60];
        }
        if (id === 'lesson') {
            var l = lesson(day);
            return [l[0], Math.min(l[1], t + 60)];
        }
        return [T.dayStart(day, $scope.tz), t + 60];
    }
    $scope.groupRange = groupRange;

    // ------------------------------------------------------------------ sessions
    // minutes [[t, n, x, d], ...] (t = start of the minute, seconds) -> sessions
    function buildSessions(minutes) {
        var out = [];
        var cur = null;
        angular.forEach(minutes, function (m) {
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
    $scope.buildSessions = buildSessions;

    function layoutDay(data) {
        var sessions = buildSessions(data.minutes || []);
        var start = T.dayStart($scope.sel.day, $scope.tz);
        var first = sessions.length ? sessions[0].start : start + 7 * 3600;
        var last = sessions.length ? sessions[sessions.length - 1].end : start + 17 * 3600;
        var from = Math.min(start + 7 * 3600, first - (first - start) % 3600);
        var to = Math.max(start + 17 * 3600, last + (3600 - (last - start) % 3600) % 3600);
        var span = Math.max(to - from, 3600);
        function pct(t) { return Math.max(0, Math.min(100, (t - from) * 100 / span)); }
        angular.forEach(sessions, function (s) {
            s.left = pct(s.start);
            s.width = Math.max(0.3, pct(s.end) - pct(s.start));
            s.title = T.format(s.start, $scope.tz, 'time') + '–' + T.format(s.end, $scope.tz, 'time') +
                ' · ' + s.minutes + ' min' + (s.blocked ? ' · ' + s.blocked + ' ' + gettext('of them blocked') : '');
        });
        var ticks = [];
        var t;
        for (t = from; t <= to; t += 3600) {
            ticks.push({left: pct(t), label: T.format(t, $scope.tz, 'time').substring(0, 2)});
        }
        var blocked = [];
        angular.forEach(data.minutes || [], function (m) {
            if (m[2]) {
                blocked.push({left: pct(m[0]), title: T.format(m[0], $scope.tz, 'time') + ' · ' + m[2] + ' ' + gettext('blocked')});
            }
        });
        $scope.sessions = sessions;
        $scope.axis = {ticks: ticks};
        $scope.blockedTicks = blocked;
    }

    $scope.refreshDomains = function () {
        var src = $scope.chosenSession && $scope.chosenSession.data ? $scope.chosenSession.data : $scope.dayData;
        var rows = [];
        angular.forEach((src && src.domains) || [], function (d) {
            if ($scope.sel.background || !d.background) {
                rows.push(d);
            }
        });
        $scope.domainsShown = {rows: rows, other: (src && src.other) || {count: 0}};
    };

    // ------------------------------------------------------------------ heat map
    function heatColor(n, max) {
        if (!n) {
            return '#f2f2f2';
        }
        var level = Math.min(1, Math.log(1 + n) / Math.log(1 + Math.max(max, 1)));
        return 'hsl(207, 70%, ' + Math.round(90 - level * 55) + '%)';
    }

    function buildHeat(rows, today) {
        var byHour = {};
        var max = 0;
        angular.forEach(rows, function (r) {
            byHour[r.t] = r;
            max = Math.max(max, r.requests);
        });
        var out = [];
        var d;
        for (d = HEAT_DAYS - 1; d >= 0; d--) {
            var day = T.addDays(today, -d);
            var start = T.dayStart(day, $scope.tz);
            var cells = [];
            var hh;
            for (hh = 0; hh < 24; hh++) {
                var t = start + hh * 3600;
                var r = byHour[t] || {requests: 0, blocked: 0};
                cells.push({
                    t: t, hour: hh, requests: r.requests, blocked: r.blocked,
                    color: heatColor(r.requests, max),
                    title: hh + ':00 – ' + r.requests + ' ' + gettext('requests in this hour') + (r.blocked ? ', ' + r.blocked + ' ' + gettext('of them blocked') : '')
                });
            }
            out.push({day: day, label: T.format(start + 43200, $scope.tz, 'weekday').substring(0, 10), cells: cells});
        }
        return out;
    }
    $scope.buildHeat = buildHeat;

    // ------------------------------------------------------------------ start page
    $scope.tileVisible = function (g) {
        var f = ($scope.tiles.filter || '').toLowerCase();
        return !!g && (!f || String(g.name || '').toLowerCase().indexOf(f) >= 0);
    };

    $scope.findPeople = function (q) {
        var params = {q: q};
        if ($scope.sel.school) {
            params.school = $scope.sel.school;
        }
        return $http.get(API + '/people', {params: params}).then(function (resp) {
            return resp.data.people || [];
        }, function () {
            return [];
        });
    };

    $scope.openPerson = function (p) {
        go({user: p.user});
    };

    $scope.changeSchool = function () {
        go({school: $scope.sel.school});
        loadScope();
    };

    // ------------------------------------------------------------------ class page
    function mergeRows(found, members) {
        var byUser = {};
        var out = [];
        angular.forEach(found, function (r) {
            byUser[r.user] = r;
        });
        angular.forEach(members, function (m) {
            var r = byUser[m.user] || {user: m.user, requests: 0, blocked: 0, last: 0, active_now: false};
            r.display = m.display;
            r.role = m.role;
            out.push(r);
        });
        return out;
    }
    $scope.mergeRows = mergeRows;

    $scope.rowVisible = function (r) {
        var text = ($scope.tableFilter.text || '').toLowerCase();
        if (!r) {
            return false;
        }
        if (text && (r.display || '').toLowerCase().indexOf(text) < 0 && String(r.user || '').indexOf(text) < 0) {
            return false;
        }
        if ($scope.tableFilter.activeOnly && !r.requests) {
            return false;
        }
        if ($scope.tableFilter.blockedOnly && !r.blocked) {
            return false;
        }
        return true;
    };

    $scope.sortBy = function (key) {
        if ($scope.sort.key === key) {
            $scope.sort.reverse = !$scope.sort.reverse;
        } else {
            $scope.sort.key = key;
            $scope.sort.reverse = key !== 'display' && key !== 'user';
        }
        $scope.sortKeys = [key];
    };

    function groupBody() {
        var r = groupRange($scope.sel.range, now());
        return {since: r[0], until: r[1], school: $scope.sel.school || null, group: $scope.group, teachers: $scope.sel.teachers};
    }

    function rangeLabel(r) {
        $scope.rangeText = T.format(r[0], $scope.tz, 'short') + ' – ' + T.format(Math.min(r[1], now()), $scope.tz, 'time');
    }

    function loadMembers() {
        var params = {};
        if ($scope.sel.school) {
            params.school = $scope.sel.school;
        }
        if ($scope.sel.teachers) {
            params.teachers = '1';
        }
        return $http.get(API + '/group/' + encodeURIComponent($scope.group.kind) + '/' + encodeURIComponent($scope.group.name) + '/members', {params: params}).then(function (resp) {
            $scope.members = resp.data.members || [];
            $scope.teachersHidden = resp.data.teachers_hidden || 0;
        });
    }

    function loadGroupRows() {
        var body = groupBody();
        rangeLabel([body.since, body.until]);
        $scope.busy = true;
        return $http.post(API + '/query/users', body).then(function (resp) {
            $scope.rows = mergeRows(resp.data.users || [], $scope.members);
            $scope.anyActivity = (resp.data.users || []).length > 0;
            $scope.loadedRows = true;
            noteFailures(resp.data.unreachable);
        }, function (resp) {
            notify.error(errorText(resp));
        }).finally(function () {
            $scope.busy = false;
        });
    }

    $scope.loadAgg = function (kind) {
        var a = $scope.agg[kind];
        var body = groupBody();
        var url = API + '/query/' + (kind === 'search' ? 'search' : kind);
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
        $http.post(url, body).then(function (resp) {
            a.rows = (kind === 'search' ? resp.data.users : resp.data.domains) || [];
            a.loaded = true;
            noteFailures(resp.data.unreachable);
        }, function (resp) {
            notify.error(errorText(resp));
        }).finally(function () {
            a.loading = false;
        });
    };

    $scope.toggleAgg = function (kind) {
        var a = $scope.agg[kind];
        a.open = !a.open;
        if (a.open && !a.loaded && kind !== 'search') {
            $scope.loadAgg(kind);
        }
    };

    $scope.runSearch = function () {
        $scope.loadAgg('search');
    };

    $scope.searchFor = function (domain) {
        if (!$scope.groupKey) {
            return;
        }
        if ($scope.page !== 'group') {
            go({group: $scope.groupKey});
        }
        $scope.agg.search.open = true;
        $scope.agg.search.domain = domain;
        $scope.loadAgg('search');
    };

    $scope.setRange = function (id) {
        $scope.sel.range = id;
        $scope.agg.blocked.loaded = false;
        $scope.agg.domains.loaded = false;
        $scope.reload();
    };

    $scope.toggleTeachers = function () {
        loadMembers().then(loadGroupRows);
    };

    // ------------------------------------------------------------------ student page
    function dayBody(extra) {
        var body = {user: $scope.person.user, day: $scope.sel.day, school: $scope.sel.school || null};
        if ($scope.sel.part === 'lesson') {
            var l = lesson($scope.sel.day);
            body.start = l[0];
            body.end = l[1];
        } else if ($scope.sel.part === 'hour') {
            var hr = $scope.hourStart || currentHour($scope.sel.day)[0];
            body.start = hr;
            body.end = hr + 3600;
        }
        return angular.extend(body, extra || {});
    }

    function showDay(data) {
        $scope.dayData = data;
        $scope.person.display = data.display;
        $scope.person.classes = data.classes || [];
        $scope.chosenSession = null;
        layoutDay(data);
        $scope.refreshDomains();
    }

    // A person outside the caller's classes: the WebUI answers 404 with error "scope" (a 403
    // would add Ajenti's "Security error" toast); the page says so once, inline.
    function outOfScope(resp) {
        return !!resp && (resp.status === 403 || resp.status === 404) && !!resp.data && resp.data.error === 'scope';
    }

    function loadDay() {
        $scope.dayLoading = true;
        return $http.post(API + '/query/day', dayBody()).then(function (resp) {
            $scope.dayEtags = resp.data.etags;
            showDay(resp.data);
            noteFailures(resp.data.unreachable);
        }, function (resp) {
            if (outOfScope(resp)) {
                $scope.person.denied = true;
            } else {
                notify.error(errorText(resp));
            }
        }).finally(function () {
            $scope.dayLoading = false;
        });
    }

    function loadHeat() {
        var start = T.dayStart(T.addDays($scope.today, -(HEAT_DAYS - 1)), $scope.tz);
        var body = {user: $scope.person.user, since: start, until: now() + 60, resolution: 'hour', school: $scope.sel.school || null};
        if ($scope.heatEtags && $scope.heatUser === $scope.person.user) {
            body.etags = $scope.heatEtags;
        }
        return $http.post(API + '/query/timeline', body).then(function (resp) {
            if (resp.data.not_modified) {
                return;
            }
            $scope.heatEtags = resp.data.etags;
            $scope.heatUser = $scope.person.user;
            $scope.heat = buildHeat(resp.data.rows || [], $scope.today);
        }, function (resp) {
            if (!outOfScope(resp)) {
                notify.error(errorText(resp));
            }
        });
    }

    // live: only the minutes from the last one on (the domains and totals come whole)
    function mergeLive(data) {
        var since = data.minutes.length ? data.minutes[0][0] : null;
        var kept = [];
        angular.forEach($scope.dayData.minutes, function (m) {
            if (since === null || m[0] < since) {
                kept.push(m);
            }
        });
        data.minutes = kept.concat(data.minutes);
        showDay(data);
    }
    $scope.mergeLive = mergeLive;

    function liveTick() {
        if ($scope.page !== 'user' || !$scope.dayData || $scope.dayLoading) {
            return;
        }
        var cursor = $scope.dayData.cursor;
        var extra = cursor ? {since_minute: cursor} : {};
        $http.post(API + '/query/day', dayBody(extra)).then(function (resp) {
            if (cursor && !resp.data.not_modified) {
                mergeLive(resp.data);
            } else if (!resp.data.not_modified) {
                showDay(resp.data);
            }
        });
    }

    $scope.openSession = function (s) {
        if (!s) {
            $scope.chosenSession = null;
            $scope.refreshDomains();
            return;
        }
        $scope.chosenSession = s;
        if (s.data) {
            $scope.refreshDomains();
            return;
        }
        $http.post(API + '/query/day', dayBody({start: s.start, end: s.end})).then(function (resp) {
            s.data = resp.data;
            if ($scope.chosenSession === s) {
                $scope.refreshDomains();
            }
        }, function (resp) {
            notify.error(errorText(resp));
        });
    };

    $scope.openDomain = function (d) {
        var start = T.dayStart($scope.sel.day, $scope.tz);
        var detail = {domain: d.domain, first: d.first, last: d.last, label: (d.category || (d.categories || [])[0]) ? $scope.categoryLabel(d.category || d.categories[0]) : '', rows: [], loading: true};
        $scope.domainDetail = detail;
        $http.post(API + '/query/timeline', {user: $scope.person.user, since: start, until: T.dayStart(T.addDays($scope.sel.day, 1), $scope.tz), resolution: 'minute', domain: d.domain, school: $scope.sel.school || null}).then(function (resp) {
            detail.rows = resp.data.rows || [];
        }, function (resp) {
            notify.error(errorText(resp));
        }).finally(function () {
            detail.loading = false;
        });
    };

    $scope.goDay = function (day) {
        go({user: $scope.person.user, group: $scope.groupKey || null, day: day});
    };
    $scope.shiftDay = function (n) {
        $scope.goDay(T.addDays($scope.sel.day, n));
    };
    $scope.pickDate = function () {
        var v = $scope.dateInput.value;
        if (v instanceof Date && !isNaN(v.getTime())) {
            var two = function (x) { return (x < 10 ? '0' : '') + x; };
            $scope.goDay(v.getFullYear() + '-' + two(v.getMonth() + 1) + '-' + two(v.getDate()));
        }
    };
    $scope.canGoBack = function () {
        return !$scope.oldest || $scope.sel.day > $scope.oldest;
    };
    $scope.backTitle = function () {
        return $scope.canGoBack() ? '' : gettext('Older data are deleted (retention).');
    };
    $scope.setPart = function (id) {
        $scope.sel.part = id;
        $scope.hourStart = null;
        $scope.domainDetail = {};
        loadDay();
    };
    $scope.openHour = function (row, cell) {
        $scope.hourStart = cell.t;
        $scope.sel.part = 'hour';
        if (row.day !== $scope.sel.day) {
            $scope.pendingHour = cell.t;
            $scope.goDay(row.day);
        } else {
            loadDay();
        }
    };

    // ------------------------------------------------------------------ export
    $scope.exportCsv = function () {
        var body;
        if ($scope.page === 'user') {
            var r = dayBody();
            body = {since: r.start || T.dayStart($scope.sel.day, $scope.tz), until: r.end || T.dayStart(T.addDays($scope.sel.day, 1), $scope.tz), school: $scope.sel.school || null, group: $scope.group};
        } else {
            body = groupBody();
        }
        $scope.busy = true;
        $http.post(API + '/export', body).then(function (resp) {
            var blob = new $window.Blob([resp.data.csv], {type: 'text/csv;charset=utf-8'});
            var link = $window.document.createElement('a');
            link.href = $window.URL.createObjectURL(blob);
            link.download = 'internetnutzung.csv';
            $window.document.body.appendChild(link);
            link.click();
            $window.document.body.removeChild(link);
        }, function (resp) {
            notify.error(errorText(resp));
        }).finally(function () {
            $scope.busy = false;
        });
    };

    // ------------------------------------------------------------------ live updates
    var live = null;
    var liveSince = 0;
    function stopLive() {
        if (live) {
            $interval.cancel(live);
            live = null;
        }
    }
    function hidden() {
        var doc = $document[0];
        return !!(doc && doc.hidden);
    }
    $scope.toggleLive = function () {
        stopLive();
        $scope.liveEnded = false;
        if (!$scope.sel.live) {
            return;
        }
        liveSince = now();
        var seconds = $scope.page === 'user' ? USER_LIVE : GROUP_LIVE;
        live = $interval(function () {
            if (now() - liveSince > LIVE_MAX) {
                stopLive();
                $scope.sel.live = false;
                $scope.liveEnded = true;
                return;
            }
            if (hidden() || $scope.busy) {
                return;  // paused while the tab is not visible
            }
            if ($scope.page === 'user') {
                liveTick();
            } else if ($scope.page === 'group') {
                loadGroupRows();
            }
        }, seconds * 1000);
    };
    $scope.$on('$destroy', stopLive);

    // ------------------------------------------------------------------ routing
    $scope.reload = function () {
        if ($scope.page === 'group') {
            return loadGroupRows();
        }
        if ($scope.page === 'user') {
            return loadDay();
        }
    };

    function findGroup(key) {
        var i = key.indexOf(':');
        if (i < 0) {
            return null;
        }
        return {kind: key.substring(0, i), name: key.substring(i + 1)};
    }

    function applyRoute() {
        var s = $location.search();
        var previousPage = $scope.page;
        var previousUser = $scope.person.user;
        stopLive();
        $scope.sel.live = false;
        $scope.groupKey = s.group || '';
        $scope.group = s.group ? findGroup(s.group) : null;
        $scope.today = T.dayOf(now(), $scope.tz);
        $scope.yesterday = T.addDays($scope.today, -1);
        if (s.user) {
            $scope.page = 'user';
            $scope.person = {user: String(s.user).toLowerCase(), display: s.user, classes: []};
            $scope.sel.day = /^\d{4}-\d{2}-\d{2}$/.test(s.day || '') ? s.day : $scope.today;
            $scope.dayStartT = T.dayStart($scope.sel.day, $scope.tz);
            $scope.dateInput.value = null;
            $scope.domainDetail = {};
            if ($scope.pendingHour) {
                $scope.hourStart = $scope.pendingHour;
                $scope.pendingHour = null;
                $scope.sel.part = 'hour';
            } else if (previousPage !== 'user' || previousUser !== $scope.person.user) {
                $scope.sel.part = 'day';
                $scope.hourStart = null;
            }
            loadDay();
            if (previousUser !== $scope.person.user || !$scope.heat.length) {
                $scope.heat = buildHeat([], $scope.today);
                loadHeat();
            }
        } else if ($scope.group) {
            $scope.page = 'group';
            $scope.rows = [];
            $scope.loadedRows = false;
            $scope.agg.blocked = {open: false, rows: []};
            $scope.agg.domains = {open: false, rows: [], background: false};
            $scope.agg.search = {open: $scope.agg.search.open, rows: [], domain: $scope.agg.search.domain};
            loadMembers().then(loadGroupRows, function (resp) {
                notify.error(errorText(resp));
            });
        } else {
            $scope.page = 'start';
            noteFailures([]);
        }
    }

    function oldestDay() {
        // the oldest stored day of the school's instances (the ◀ limit)
        $scope.oldest = $scope.info.oldest || null;
    }

    function loadScope() {
        var params = $scope.sel.school ? {school: $scope.sel.school} : {};
        return $http.get(API + '/scope', {params: params}).then(function (resp) {
            $scope.info = resp.data;
            $scope.tz = resp.data.timezone || 'Europe/Berlin';
            if (!$scope.sel.school && resp.data.school && !resp.data.is_global) {
                $scope.sel.school = '';
            }
            oldestDay();
            $scope.loaded = true;
            $scope.loadError = '';
            noteFailures(resp.data.unreachable);
        }, function (resp) {
            $scope.loaded = true;
            $scope.loadError = errorText(resp);
        });
    }

    $scope.$on('$routeUpdate', function () {
        var school = $location.search().school || '';
        if (school !== $scope.sel.school) {
            $scope.sel.school = school;
            loadScope().then(applyRoute);
        } else {
            applyRoute();
        }
    });

    $scope.sel.school = $location.search().school || '';
    loadScope().then(function () {
        if (!$scope.loadError) {
            applyRoute();
        }
    });
});
