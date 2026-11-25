// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
// Activity log view "Internetprotokoll" (ADR-023). ES5 on purpose (webui/build_plugin.py).
// The server decides what the person may see; this page only asks and shows.
angular.module('lmn.squid').controller('LMNSquidActivityController', function ($scope, $http, $interval, $window, pageTitle, gettext, notify) {
    'use strict';
    pageTitle.set(gettext('Internet activity log'));

    var API = '/api/lmn/squid-activity';
    var LIVE_SECONDS = 30;
    // "Unterrichtszeit": today from 7:45 to 16:00 (local time of the browser)
    var LESSON_START = [7, 45];
    var LESSON_END = [16, 0];
    var HEAT_DAYS = 7;

    $scope.loaded = false;
    $scope.loadError = '';
    $scope.busy = false;
    $scope.info = {groups: [], schools: []};
    $scope.sel = {school: '', group: '', range: 'today', live: false};
    $scope.tab = {index: 0, name: 'overview'};
    $scope.rows = [];
    $scope.loadedRows = false;
    $scope.domains = [];
    $scope.loadedDomains = false;
    $scope.search = {domain: '', users: [], done: false};
    $scope.unreachable = [];
    $scope.sort = {key: 'requests', reverse: true};
    $scope.tableFilter = {text: '', activeOnly: false, blockedOnly: false};
    $scope.detail = null;
    $scope.settings = {servers: []};
    $scope.audit = [];
    $scope.auditForm = {days: 7, actor: ''};
    $scope.enableDialog = null;
    $scope.disableDialog = null;
    $scope.hours = [];
    var h;
    for (h = 0; h < 24; h++) {
        $scope.hours.push(h);
    }
    $scope.ranges = [
        {id: 'hour', label: gettext('This hour')},
        {id: 'today', label: gettext('Today so far')},
        {id: 'lesson', label: gettext('School hours')},
        {id: 'week', label: gettext('7 days')}
    ];

    function errorText(resp) {
        var data = resp && resp.data;
        if (data && data.message) {
            return data.message;
        }
        if (data && data.detail) {
            return typeof data.detail === 'string' ? data.detail : angular.toJson(data.detail);
        }
        return gettext('Request failed') + ' (' + (resp && resp.status) + ')';
    }

    // since/until in epoch seconds for a named range, in the browser's local time
    function rangeOf(id, now) {
        var d = new Date(now);
        var end = Math.floor(now / 1000) + 60;
        if (id === 'hour') {
            d.setMinutes(0, 0, 0);
            return [Math.floor(d.getTime() / 1000), end];
        }
        if (id === 'lesson') {
            var s = new Date(now);
            s.setHours(LESSON_START[0], LESSON_START[1], 0, 0);
            var e = new Date(now);
            e.setHours(LESSON_END[0], LESSON_END[1], 0, 0);
            return [Math.floor(s.getTime() / 1000), Math.min(Math.floor(e.getTime() / 1000), end)];
        }
        d.setHours(0, 0, 0, 0);
        if (id === 'week') {
            d.setDate(d.getDate() - 6);
        }
        return [Math.floor(d.getTime() / 1000), end];
    }
    $scope.rangeOf = rangeOf;

    function rangeLabel() {
        var r = rangeOf($scope.sel.range, Date.now());
        var from = new Date(r[0] * 1000);
        var to = new Date(Math.min(r[1] * 1000, Date.now()));
        function two(n) { return (n < 10 ? '0' : '') + n; }
        function fmt(x) { return two(x.getDate()) + '.' + two(x.getMonth() + 1) + '. ' + two(x.getHours()) + ':' + two(x.getMinutes()); }
        $scope.rangeText = fmt(from) + ' – ' + fmt(to);
    }

    function selectedGroup() {
        if (!$scope.sel.group) {
            return null;
        }
        var i = $scope.sel.group.indexOf(':');
        return {kind: $scope.sel.group.substring(0, i), name: $scope.sel.group.substring(i + 1)};
    }

    function groupMembers() {
        var g = selectedGroup();
        var i;
        if (!g) {
            return [];
        }
        for (i = 0; i < $scope.info.groups.length; i++) {
            if ($scope.info.groups[i].kind === g.kind && $scope.info.groups[i].name === g.name) {
                return $scope.info.groups[i].members || [];
            }
        }
        return [];
    }

    function baseBody() {
        var r = rangeOf($scope.sel.range, Date.now());
        return {since: r[0], until: r[1], school: $scope.sel.school || null, group: selectedGroup()};
    }

    // The proxies' rows plus every member of the chosen group without activity (zeros), so a
    // class shows all its students.
    function mergeRows(found, members) {
        var byUser = {};
        var out = [];
        angular.forEach(found, function (r) {
            byUser[r.user] = r;
            out.push(r);
        });
        angular.forEach(members, function (m) {
            if (!byUser[m.user]) {
                out.push({user: m.user, display: m.display, requests: 0, domains: 0, blocked: 0, last: 0, active_now: false});
            }
        });
        return out;
    }
    $scope.mergeRows = mergeRows;

    $scope.rowVisible = function (r) {
        var text = ($scope.tableFilter.text || '').toLowerCase();
        if (text && (r.display || '').toLowerCase().indexOf(text) < 0 && r.user.indexOf(text) < 0) {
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
    };

    function loadUsers() {
        $scope.busy = true;
        return $http.post(API + '/query/users', baseBody()).then(function (resp) {
            $scope.rows = mergeRows(resp.data.users || [], groupMembers());
            $scope.unreachable = resp.data.unreachable || [];
            $scope.loadedRows = true;
        }, function (resp) {
            notify.error(errorText(resp));
        }).finally(function () {
            $scope.busy = false;
        });
    }

    function loadDomains() {
        $scope.busy = true;
        return $http.post(API + '/query/domains', baseBody()).then(function (resp) {
            $scope.domains = resp.data.domains || [];
            $scope.unreachable = resp.data.unreachable || [];
            $scope.loadedDomains = true;
        }, function (resp) {
            notify.error(errorText(resp));
        }).finally(function () {
            $scope.busy = false;
        });
    }

    $scope.runSearch = function () {
        var domain = ($scope.search.domain || '').trim();
        if (!domain) {
            return;
        }
        var body = baseBody();
        body.domain = domain;
        $scope.busy = true;
        $http.post(API + '/query/search', body).then(function (resp) {
            $scope.search.users = resp.data.users || [];
            $scope.search.done = true;
            $scope.unreachable = resp.data.unreachable || [];
        }, function (resp) {
            notify.error(errorText(resp));
        }).finally(function () {
            $scope.busy = false;
        });
    };

    $scope.searchFor = function (domain) {
        $scope.search.domain = domain;
        $scope.tab.index = 2;
        $scope.tab.name = 'search';
        $scope.runSearch();
    };

    $scope.reload = function () {
        rangeLabel();
        if ($scope.tab.name === 'overview') {
            return loadUsers();
        }
        if ($scope.tab.name === 'domains') {
            return loadDomains();
        }
        if ($scope.tab.name === 'search' && $scope.search.done) {
            return $scope.runSearch();
        }
        if ($scope.tab.name === 'settings') {
            return $scope.loadSettings();
        }
        if ($scope.tab.name === 'audit') {
            return $scope.loadAudit();
        }
    };

    $scope.selectTab = function (name) {
        $scope.tab.name = name;
        $scope.reload();
    };

    $scope.setRange = function (id) {
        $scope.sel.range = id;
        $scope.reload();
    };

    $scope.changeGroup = function () {
        $scope.rows = [];
        $scope.reload();
    };

    function loadScope() {
        var params = $scope.sel.school ? {school: $scope.sel.school} : {};
        return $http.get(API + '/scope', {params: params}).then(function (resp) {
            $scope.info = resp.data;
            $scope.loaded = true;
            $scope.loadError = '';
        }, function (resp) {
            $scope.loaded = true;
            $scope.loadError = errorText(resp);
        });
    }

    $scope.changeSchool = function () {
        $scope.sel.group = '';
        loadScope().then(function () {
            $scope.reload();
        });
    };

    var live = null;
    $scope.toggleLive = function () {
        if (live) {
            $interval.cancel(live);
            live = null;
        }
        if ($scope.sel.live) {
            live = $interval(function () {
                if (!$scope.busy && ($scope.tab.name === 'overview' || $scope.tab.name === 'domains')) {
                    $scope.reload();
                }
            }, LIVE_SECONDS * 1000);
        }
    };
    $scope.$on('$destroy', function () {
        if (live) {
            $interval.cancel(live);
        }
    });

    // ------------------------------------------------------------- one user
    function heatColor(n, max) {
        if (!n) {
            return '#f2f2f2';
        }
        var level = Math.min(1, Math.log(1 + n) / Math.log(1 + Math.max(max, 1)));
        var light = Math.round(90 - level * 55);
        return 'hsl(207, 70%, ' + light + '%)';
    }

    // days x hours from the hourly rows: the last HEAT_DAYS local days
    function buildHeat(rows, now) {
        var byHour = {};
        var max = 0;
        angular.forEach(rows, function (r) {
            byHour[r.t] = r;
            max = Math.max(max, r.requests);
        });
        var days = [];
        var start = new Date(now);
        start.setHours(0, 0, 0, 0);
        start.setDate(start.getDate() - (HEAT_DAYS - 1));
        var names = [gettext('Sun'), gettext('Mon'), gettext('Tue'), gettext('Wed'), gettext('Thu'), gettext('Fri'), gettext('Sat')];
        var d;
        for (d = 0; d < HEAT_DAYS; d++) {
            var day = new Date(start.getTime());
            day.setDate(start.getDate() + d);
            var cells = [];
            var hh;
            for (hh = 0; hh < 24; hh++) {
                var at = new Date(day.getTime());
                at.setHours(hh, 0, 0, 0);
                var t = Math.floor(at.getTime() / 1000);
                var row = byHour[t] || {requests: 0, blocked: 0};
                cells.push({
                    t: t,
                    requests: row.requests,
                    blocked: row.blocked,
                    color: heatColor(row.requests, max),
                    title: hh + ':00 – ' + row.requests + ' ' + gettext('requests in this hour') + (row.blocked ? ', ' + row.blocked + ' ' + gettext('of them blocked') : '')
                });
            }
            days.push({label: names[day.getDay()] + ' ' + day.getDate() + '.' + (day.getMonth() + 1) + '.', cells: cells});
        }
        return days;
    }
    $scope.buildHeat = buildHeat;

    $scope.openUser = function (r) {
        var now = Date.now();
        var week = rangeOf('week', now);
        var school = $scope.sel.school || null;
        $scope.detail = {user: r.user, display: r.display || r.user, heat: buildHeat([], now), domains: [], minutes: [], hourT: null, unreachable: []};
        var detail = $scope.detail;
        $http.post(API + '/query/timeline', {user: r.user, since: week[0], until: week[1], resolution: 'hour', school: school}).then(function (resp) {
            detail.heat = buildHeat(resp.data.rows || [], now);
            detail.unreachable = resp.data.unreachable || [];
        }, function (resp) {
            notify.error(errorText(resp));
        });
        var body = baseBody();
        body.user = r.user;
        body.group = null;
        $http.post(API + '/query/domains', body).then(function (resp) {
            detail.domains = resp.data.domains || [];
            detail.domainsLoaded = true;
        }, function (resp) {
            notify.error(errorText(resp));
        });
    };

    $scope.openHour = function (cell) {
        if (!$scope.detail || !cell.requests) {
            return;
        }
        var detail = $scope.detail;
        detail.hourT = cell.t;
        detail.minutes = [];
        $http.post(API + '/query/timeline', {user: detail.user, since: cell.t, until: cell.t + 3600, resolution: 'minute', school: $scope.sel.school || null}).then(function (resp) {
            detail.minutes = resp.data.rows || [];
        }, function (resp) {
            notify.error(errorText(resp));
        });
    };

    $scope.closeDetail = function () { $scope.detail = null; };

    // ------------------------------------------------------------- export
    $scope.exportCsv = function () {
        $scope.busy = true;
        $http.post(API + '/export', baseBody()).then(function (resp) {
            var blob = new $window.Blob([resp.data.csv], {type: 'text/csv;charset=utf-8'});
            var link = $window.document.createElement('a');
            link.href = $window.URL.createObjectURL(blob);
            link.download = 'internetprotokoll.csv';
            $window.document.body.appendChild(link);
            link.click();
            $window.document.body.removeChild(link);
            if ((resp.data.unreachable || []).length) {
                notify.warning(gettext('Some proxy servers were not reachable; their data are missing.'));
            }
        }, function (resp) {
            notify.error(errorText(resp));
        }).finally(function () {
            $scope.busy = false;
        });
    };

    // ------------------------------------------------- global administrators
    $scope.loadSettings = function () {
        return $http.get(API + '/settings').then(function (resp) {
            angular.forEach(resp.data.servers, function (srv) {
                angular.forEach(srv.instances, function (inst) {
                    inst.newRetention = inst.retention_days;
                });
            });
            $scope.settings = resp.data;
            $scope.unreachable = resp.data.unreachable || [];
        }, function (resp) {
            notify.error(errorText(resp));
        });
    };

    function putSettings(srv, inst, body) {
        return $http.put(API + '/settings/' + encodeURIComponent(srv.connection) + '/' + encodeURIComponent(inst.name), body);
    }

    $scope.saveRetention = function (srv, inst) {
        putSettings(srv, inst, {enabled: inst.enabled, retention_days: inst.newRetention}).then(function () {
            notify.success(gettext('Retention saved'));
            $scope.loadSettings();
        }, function (resp) {
            notify.error(errorText(resp));
        });
    };

    $scope.askEnable = function (srv, inst) {
        $scope.enableDialog = {srv: srv, inst: inst, retention: inst.newRetention || inst.retention_days, confirmed: false, busy: false, error: ''};
    };
    $scope.closeEnable = function () { $scope.enableDialog = null; };
    $scope.confirmEnable = function () {
        var dlg = $scope.enableDialog;
        dlg.busy = true;
        dlg.error = '';
        putSettings(dlg.srv, dlg.inst, {enabled: true, retention_days: dlg.retention, privacy_confirmed: dlg.confirmed === true}).then(function () {
            $scope.enableDialog = null;
            notify.success(gettext('Activity log switched on'));
            $scope.loadSettings();
        }, function (resp) {
            dlg.busy = false;
            dlg.error = errorText(resp);
        });
    };

    $scope.askDisable = function (srv, inst) {
        $scope.disableDialog = {srv: srv, inst: inst, deleteData: false, busy: false, error: ''};
    };
    $scope.closeDisable = function () { $scope.disableDialog = null; };
    $scope.confirmDisable = function () {
        var dlg = $scope.disableDialog;
        dlg.busy = true;
        dlg.error = '';
        putSettings(dlg.srv, dlg.inst, {enabled: false, delete_data: dlg.deleteData === true}).then(function () {
            $scope.disableDialog = null;
            notify.success(gettext('Activity log switched off'));
            $scope.loadSettings();
        }, function (resp) {
            dlg.busy = false;
            dlg.error = errorText(resp);
        });
    };

    $scope.loadAudit = function () {
        var params = {days: $scope.auditForm.days || 7};
        if ($scope.auditForm.actor) {
            params.actor = $scope.auditForm.actor;
        }
        return $http.get(API + '/audit', {params: params}).then(function (resp) {
            $scope.audit = resp.data.entries || [];
            $scope.unreachable = resp.data.unreachable || [];
        }, function (resp) {
            notify.error(errorText(resp));
        });
    };

    loadScope().then(function () {
        if (!$scope.loadError) {
            $scope.reload();
        }
    });
});
