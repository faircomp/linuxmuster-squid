// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// German numbers and times for both pages, in the time zone of the proxy servers
// (filter_timezone; the browser may sit in another one).

const cache = {};
function fmt(tz, opts) {
    const key = tz + '|' + JSON.stringify(opts);
    if (!cache[key]) {
        const o = Object.assign({}, opts);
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
const NUMERIC = {year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false, weekday: 'short'};

// {y, mo, d, h, mi, wd} of epoch seconds t in zone tz
export function parts(t, tz) {
    const out = {};
    fmt(tz, NUMERIC).formatToParts(new Date(t * 1000)).forEach((p) => { out[p.type] = p.value; });
    return {
        y: parseInt(out.year, 10), mo: parseInt(out.month, 10), d: parseInt(out.day, 10),
        h: parseInt(out.hour, 10) % 24, mi: parseInt(out.minute, 10), wd: out.weekday,
    };
}

// epoch seconds of a wall-clock time in zone tz (passes settle a DST change)
export function epoch(y, mo, d, hh, mi, tz) {
    const wall = Date.UTC(y, mo - 1, d, hh || 0, mi || 0) / 1000;
    let guess = wall;
    for (let i = 0; i < 3; i++) {
        const p = parts(guess, tz);
        const seen = Date.UTC(p.y, p.mo - 1, p.d, p.h, p.mi) / 1000;
        guess += wall - seen;
    }
    return guess;
}

export function two(n) {
    return (n < 10 ? '0' : '') + n;
}

export function dayOf(t, tz) {
    const p = parts(t, tz);
    return p.y + '-' + two(p.mo) + '-' + two(p.d);
}

export function addDays(day, n) {
    const d = new Date(Date.UTC(+day.substring(0, 4), +day.substring(5, 7) - 1, +day.substring(8, 10)) + n * 86400000);
    return d.getUTCFullYear() + '-' + two(d.getUTCMonth() + 1) + '-' + two(d.getUTCDate());
}

export function dayStart(day, tz) {
    return epoch(+day.substring(0, 4), +day.substring(5, 7), +day.substring(8, 10), 0, 0, tz);
}

export function at(day, hhmm, tz) {
    return epoch(+day.substring(0, 4), +day.substring(5, 7), +day.substring(8, 10),
        +hhmm.substring(0, 2), +hhmm.substring(3, 5), tz);
}

// t in epoch seconds or ISO text; kind 'datetime' | 'short' | 'time' | 'date' | 'weekday'
export function time(t, tz, kind) {
    if (typeof t === 'string' && t && isNaN(t)) {
        t = Date.parse(t) / 1000;
    }
    if (t === null || t === undefined || t === '' || isNaN(t)) {
        return '–';
    }
    const p = parts(+t, tz);
    switch (kind) {
    case 'time': return two(p.h) + ':' + two(p.mi);
    case 'date': return two(p.d) + '.' + two(p.mo) + '.' + p.y;
    case 'short': return two(p.d) + '.' + two(p.mo) + '. ' + two(p.h) + ':' + two(p.mi);
    case 'weekday': return p.wd + ', ' + two(p.d) + '.' + two(p.mo) + '.' + p.y;
    default: return two(p.d) + '.' + two(p.mo) + '.' + p.y + ', ' + two(p.h) + ':' + two(p.mi);
    }
}

const nf = new Intl.NumberFormat('de-DE', {maximumFractionDigits: 1});
export function num(n) {
    if (n === null || n === undefined || n === '' || isNaN(n)) {
        return '–';
    }
    return nf.format(+n);
}

const nfInt = new Intl.NumberFormat('de-DE');
export function int(n) {
    if (n === null || n === undefined || n === '' || isNaN(n)) {
        return '–';
    }
    return nfInt.format(+n);
}

// A server time with the zone's name where the browser knows the zone, else local time.
export function timeText(ts, tz) {
    if (!ts) {
        return '–';
    }
    if (tz) {
        try {
            return new Date(ts * 1000).toLocaleString('de-DE', {timeZone: tz, day: '2-digit', month: '2-digit',
                year: 'numeric', hour: '2-digit', minute: '2-digit'}) + ' (' + tz + ')';
        } catch (e) {
            // unknown zone in this browser: local time below
        }
    }
    const d = new Date(ts * 1000);
    return two(d.getDate()) + '.' + two(d.getMonth() + 1) + '.' + d.getFullYear() + ' ' + two(d.getHours()) + ':' + two(d.getMinutes());
}
