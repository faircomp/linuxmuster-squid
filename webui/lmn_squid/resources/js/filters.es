// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
// ES5 on purpose (webui/build_plugin.py). German numbers and times for both pages, in the time
// zone of the proxy servers (filter_timezone; the browser may sit in another one): angular's
// number and date filters follow the WebUI's English locale ("4,642,016", "11/25/26").
angular.module('lmn.squid').factory('lmnSquidTime', function () {
    'use strict';
    var cache = {};
    function fmt(tz, opts) {
        var key = tz + '|' + angular.toJson(opts);
        if (!cache[key]) {
            var o = angular.copy(opts);
            try {
                o.timeZone = tz || undefined;
                cache[key] = new Intl.DateTimeFormat('de-DE', o);
            } catch (e) {
                delete o.timeZone;  // unknown zone: the browser's
                cache[key] = new Intl.DateTimeFormat('de-DE', o);
            }
        }
        return cache[key];
    }
    var NUMERIC = {year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false, weekday: 'short'};

    // {y, mo, d, h, mi, wd} of epoch seconds t in zone tz
    function parts(t, tz) {
        var out = {};
        var list = fmt(tz, NUMERIC).formatToParts(new Date(t * 1000));
        var i;
        for (i = 0; i < list.length; i++) {
            out[list[i].type] = list[i].value;
        }
        return {
            y: parseInt(out.year, 10), mo: parseInt(out.month, 10), d: parseInt(out.day, 10),
            h: parseInt(out.hour, 10) % 24, mi: parseInt(out.minute, 10), wd: out.weekday
        };
    }

    // epoch seconds of a wall-clock time in zone tz (two passes settle a DST change)
    function epoch(y, mo, d, h, mi, tz) {
        var wall = Date.UTC(y, mo - 1, d, h || 0, mi || 0) / 1000;
        var guess = wall;
        var i;
        for (i = 0; i < 3; i++) {
            var p = parts(guess, tz);
            var seen = Date.UTC(p.y, p.mo - 1, p.d, p.h, p.mi) / 1000;
            guess += wall - seen;
        }
        return guess;
    }

    function two(n) { return (n < 10 ? '0' : '') + n; }

    function dayOf(t, tz) {
        var p = parts(t, tz);
        return p.y + '-' + two(p.mo) + '-' + two(p.d);
    }

    function addDays(day, n) {
        var d = new Date(Date.UTC(+day.substring(0, 4), +day.substring(5, 7) - 1, +day.substring(8, 10)) + n * 86400000);
        return d.getUTCFullYear() + '-' + two(d.getUTCMonth() + 1) + '-' + two(d.getUTCDate());
    }

    function dayStart(day, tz) {
        return epoch(+day.substring(0, 4), +day.substring(5, 7), +day.substring(8, 10), 0, 0, tz);
    }

    function at(day, hhmm, tz) {
        return epoch(+day.substring(0, 4), +day.substring(5, 7), +day.substring(8, 10), +hhmm.substring(0, 2), +hhmm.substring(3, 5), tz);
    }

    function format(t, tz, kind) {
        if (t === null || t === undefined || t === '' || isNaN(t)) {
            return '–';
        }
        var p = parts(+t, tz);
        if (kind === 'time') {
            return two(p.h) + ':' + two(p.mi);
        }
        if (kind === 'date') {
            return two(p.d) + '.' + two(p.mo) + '.' + p.y;
        }
        if (kind === 'short') {
            return two(p.d) + '.' + two(p.mo) + '. ' + two(p.h) + ':' + two(p.mi);
        }
        if (kind === 'weekday') {
            return p.wd + ', ' + two(p.d) + '.' + two(p.mo) + '.' + p.y;
        }
        return two(p.d) + '.' + two(p.mo) + '.' + p.y + ', ' + two(p.h) + ':' + two(p.mi);
    }

    return {parts: parts, epoch: epoch, dayOf: dayOf, addDays: addDays, dayStart: dayStart, at: at, format: format};
}).filter('lmnNum', function () {
    'use strict';
    var nf = new Intl.NumberFormat('de-DE', {maximumFractionDigits: 1});
    return function (n) {
        if (n === null || n === undefined || n === '' || isNaN(n)) {
            return '–';
        }
        return nf.format(+n);
    };
}).filter('lmnTime', function (lmnSquidTime) {
    'use strict';
    // {{t | lmnTime:tz:'datetime'|'short'|'time'|'date'|'weekday'}}; t in epoch seconds or ISO text
    return function (t, tz, kind) {
        if (typeof t === 'string' && t && isNaN(t)) {
            t = Date.parse(t) / 1000;
        }
        return lmnSquidTime.format(t, tz, kind || 'datetime');
    };
});
