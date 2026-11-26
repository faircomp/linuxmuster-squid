// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// "Internetnutzung" (ADR-023) in edulution: start page, class list and the student page, all on
// one page; the view comes from the query string (?group=class:5a, ?user=x&day=YYYY-MM-DD), so
// links open in a new tab and the browser's Back works. The server decides what the person may
// see; every request for activity data is audited on the proxy, so this page asks only for what
// it shows: nothing on the start page, one cheap list for a class, one day and one heat map for
// a student, details only when opened. Port of the WebUI's activity.controller.es.
import React from 'react';
import { buttonVariants, cn, Input, StatValue } from '@edulution-io/ui-kit';
import { ApiError, commonErrorText, request } from '../lib/api';
import type { Json, RequestOpts } from '../lib/api';
import * as T from '../lib/fmt';
import { render, useRendered } from '../lib/store';
import { toast, Toaster } from '../ui/toast';
import {
  Alert,
  Btn,
  Check,
  Icon,
  LinkBtn,
  Muted,
  Page,
  PageHeader,
  Panel,
  Right,
  Sel,
  Spinner,
  Tag,
  Tbl,
  Td,
  TextIn,
  Th,
  Toolbar,
  Tr,
} from '../ui/kit';
import type { IconName } from '../ui/kit';

const API = '/api/lmn/squid-activity';
const SESSION_GAP = 4 * 60; // minutes without activity that still belong to one session
const GROUP_LIVE = 60; // seconds
const USER_LIVE = 30; // the collector runs every 30 s; faster brings nothing
const LIVE_MAX = 15 * 60; // live updates end after 15 minutes
const HEAT_DAYS = 7;
const GROUP_RANGES: [string, string][] = [
  ['today', 'Heute'],
  ['hour', 'Diese Stunde'],
  ['lesson', 'Unterrichtszeit'],
];
const DAY_PARTS: [string, string][] = [
  ['day', 'Ganzer Tag'],
  ['lesson', 'Unterrichtszeit'],
  ['hour', 'Diese Stunde'],
];

interface Session {
  start: number;
  end: number;
  minutes: number;
  requests: number;
  blocked: number;
  left?: number;
  width?: number;
  title?: string;
  data?: Json;
}

interface HeatCell {
  t: number;
  hour: number;
  requests: number;
  blocked: number;
  color: string;
  title: string;
}

interface HeatRow {
  day: string;
  label: string;
  cells: HeatCell[];
}

const S = {
  loaded: false,
  loadError: '',
  denied: false,
  busy: false,
  info: { groups: [], schools: [] } as Json,
  tz: 'Europe/Berlin',
  page: 'start',
  sel: { school: '', range: 'today', part: 'day', live: false, teachers: false, background: false, day: '' },
  failures: [] as Json[],
  showFailures: false,
  people: { query: '', results: [] as Json[], open: false },
  tiles: { filter: '' },
  group: null as { kind: string; name: string } | null,
  groupKey: '',
  members: [] as Json[],
  teachersHidden: 0,
  rows: [] as Json[],
  loadedRows: false,
  anyActivity: false,
  rangeText: '',
  liveEnded: false,
  tableFilter: { text: '', activeOnly: false, blockedOnly: false },
  sort: { key: null as string | null, reverse: false },
  agg: {
    blocked: { open: false, rows: [] } as Json,
    domains: { open: false, rows: [], background: false } as Json,
    search: { open: false, rows: [], domain: '' } as Json,
  } as Record<string, Json>,
  pendingSearch: null as string | null,
  person: {} as Json,
  dayData: null as Json,
  dayLoading: false,
  dayStartT: 0,
  sessions: [] as Session[],
  chosenSession: null as Session | null,
  blockedTicks: [] as { left: number; title: string }[],
  axis: { ticks: [] as { left: number; label: string }[] },
  domainsShown: { rows: [] as Json[], other: { count: 0 } as Json },
  domainDetail: {} as Json,
  heat: [] as HeatRow[],
  heatEtags: null as Json,
  heatUser: '',
  hourStart: null as number | null,
  pendingHour: null as number | null,
  dateInput: { value: '' },
  today: '',
  yesterday: '',
  oldest: null as string | null,
};

function now(): number {
  return Math.floor(Date.now() / 1000);
}

function api(method: string, path: string, opts?: RequestOpts): Promise<Json> {
  return request(method, API + path, opts);
}

// ------------------------------------------------------------------ errors
function failureKindText(kind: string): string {
  switch (kind) {
    case 'unreachable':
      return 'nicht erreichbar';
    case 'timeout':
      return 'antwortet nicht rechtzeitig (5 s)';
    case 'too_old':
      return 'Version zu alt für diese Funktion (linuxmuster-squid aktualisieren)';
    case 'auth':
      return 'Token abgelehnt';
    case 'allowlist':
      return 'lehnt den edulution-Host ab (tls_allowed_clients)';
    case 'tls':
    case 'fingerprint':
      return 'Zertifikat passt nicht zum gespeicherten Fingerabdruck';
    case 'too_large':
      return 'Antwort zu groß: einen kürzeren Zeitraum oder eine Klasse wählen';
    default:
      return 'Fehler';
  }
}
function limitText(code: string): string {
  return (
    (
      {
        range_too_long: 'Zeitraum zu lang',
        too_many_users: 'zu viele Personen auf einmal',
        too_many_hits: 'zu viele Treffer: einen kürzeren Zeitraum oder einen längeren Domainnamen wählen',
        query_too_large: 'Abfrage zu groß: einen kürzeren Zeitraum oder weniger Personen wählen',
      } as Record<string, string>
    )[code] || ''
  );
}
function failureText(f: Json): string {
  if (f.kind === 'limit') {
    return limitText(f.code) || f.message;
  }
  return failureKindText(f.kind) + (f.kind === 'error' && f.message ? ': ' + f.message : '');
}
function noteFailures(list: Json[] | undefined) {
  S.failures = list || [];
}

function errorText(err: unknown): string {
  const common = commonErrorText(err);
  if (common) {
    return common;
  }
  const e = err as ApiError | null;
  const data = (e && e.data) || {};
  switch (data.error) {
    case 'export_incomplete':
      return (
        'Export abgelehnt: ein Proxy-Server kann seinen Teil nicht liefern. ' +
        (data.unreachable || []).map((f: Json) => f.connection + ': ' + failureText(f)).join('; ')
      );
    case 'export_too_large':
      return 'Export zu groß: einen kürzeren Zeitraum oder eine Klasse wählen.';
    case 'scope':
      return 'Nicht in Ihren Klassen und Projekten.';
    case 'bridge':
    case 'internal':
      return 'Interner Fehler des Plugin-Dienstes der Internetnutzung; Einzelheiten im Log des Plugin-Containers.';
    case 'rate':
      return 'Zu viele Anfragen in kurzer Zeit; bitte einen Moment warten.';
    case 'directory':
      return 'Das Benutzerverzeichnis (AD) konnte nicht gelesen werden. Beheben können es Global-Administratoren in der App Squid-Proxy unter „Schulserver und Verzeichnis“.';
    case 'settings':
      return 'Die Internetnutzung ist noch nicht eingerichtet (Verzeichnis fehlt in den Einstellungen des Squid-Proxy-Plugins).';
    default:
      if (data.message) {
        return data.message;
      }
      return 'Anfrage fehlgeschlagen (' + (e && e.status) + ')';
  }
}

function toastError(err: unknown) {
  toast(errorText(err), 'error');
}

// A person outside the caller's classes: 404 (or 403) with error "scope" (m1); said inline.
function outOfScope(err: unknown): boolean {
  const e = err as ApiError | null;
  return !!e && (e.status === 403 || e.status === 404) && !!e.data && e.data.error === 'scope';
}

// ------------------------------------------------------------------ routing
function params(): Record<string, string> {
  const out: Record<string, string> = {};
  new URLSearchParams(location.search).forEach((v, k) => {
    out[k] = v;
  });
  return out;
}

type Route = { school?: string | null; group?: string | null; user?: string | null; day?: string | null };

function href(p: Route): string {
  const all: Route = Object.assign({}, p || {});
  if (S.sel.school && !all.school) {
    all.school = S.sel.school;
  }
  const q = new URLSearchParams();
  (['school', 'group', 'user', 'day'] as const).forEach((k) => {
    const v = all[k];
    if (v) {
      q.set(k, v);
    }
  });
  const s = q.toString();
  return location.pathname + (s ? '?' + s : '');
}

function go(p: Route) {
  history.pushState(null, '', href(p));
  onRoute();
}

// an internal link: a real href (new tab works), a plain click stays on the page
function RouteLink({
  test,
  to,
  title,
  className,
  children,
}: {
  test: string;
  to: Route;
  title?: string;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <a
      href={href(to)}
      data-test={test}
      title={title || undefined}
      className={className}
      onClick={(e) => {
        if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) {
          return;
        }
        e.preventDefault();
        go(to);
      }}
    >
      {children}
    </a>
  );
}

const LINK = 'text-primary hover:underline';
const BACK = cn(buttonVariants({ variant: 'btn-outline', size: 'sm' }), 'gap-1.5');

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
function categoryLabel(id: string): string {
  return (S.info.category_labels || {})[id] || id;
}

function durationText(minutes: number | undefined): string {
  if (!minutes) {
    return '0 min';
  }
  const hh = Math.floor(minutes / 60);
  return (hh ? hh + ' h ' : '') + (minutes % 60) + ' min';
}

function lesson(day: string): [number, number] {
  const lh = S.info.lesson_hours || ['07:45', '16:00'];
  return [T.at(day, lh[0], S.tz), T.at(day, lh[1], S.tz)];
}

function currentHour(day: string): [number, number] {
  const p = T.parts(now(), S.tz);
  const start = T.at(day, T.two(p.h) + ':00', S.tz);
  return [start, start + 3600];
}

// since/until of the class list's range (today in the proxies' zone)
function groupRange(id: string, t: number): [number, number] {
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
function buildSessions(minutes: number[][]): Session[] {
  const out: Session[] = [];
  let cur: Session | null = null;
  (minutes || []).forEach((m) => {
    if (cur && m[0] - (cur.end - 60) <= SESSION_GAP + 60) {
      cur.end = m[0] + 60;
      cur.minutes += 1;
      cur.requests += m[1];
      cur.blocked += m[2];
    } else {
      cur = { start: m[0], end: m[0] + 60, minutes: 1, requests: m[1], blocked: m[2] };
      out.push(cur);
    }
  });
  return out;
}

function layoutDay(data: Json) {
  const sessions = buildSessions(data.minutes || []);
  const start = T.dayStart(S.sel.day, S.tz);
  const first = sessions.length ? sessions[0].start : start + 7 * 3600;
  const last = sessions.length ? sessions[sessions.length - 1].end : start + 17 * 3600;
  const from = Math.min(start + 7 * 3600, first - ((first - start) % 3600));
  const to = Math.max(start + 17 * 3600, last + ((3600 - ((last - start) % 3600)) % 3600));
  const span = Math.max(to - from, 3600);
  const pct = (t: number) => Math.max(0, Math.min(100, ((t - from) * 100) / span));
  sessions.forEach((s) => {
    s.left = pct(s.start);
    s.width = Math.max(0.3, pct(s.end) - pct(s.start));
    s.title =
      T.time(s.start, S.tz, 'time') +
      '–' +
      T.time(s.end, S.tz, 'time') +
      ' · ' +
      s.minutes +
      ' min' +
      (s.blocked ? ' · ' + s.blocked + ' davon gesperrt' : '');
  });
  const ticks = [];
  for (let t = from; t <= to; t += 3600) {
    ticks.push({ left: pct(t), label: T.time(t, S.tz, 'time').substring(0, 2) });
  }
  S.sessions = sessions;
  S.axis = { ticks };
  S.blockedTicks = (data.minutes || [])
    .filter((m: number[]) => m[2])
    .map((m: number[]) => ({ left: pct(m[0]), title: T.time(m[0], S.tz, 'time') + ' · ' + m[2] + ' gesperrt' }));
}

function refreshDomains() {
  const src = S.chosenSession && S.chosenSession.data ? S.chosenSession.data : S.dayData;
  const rows = ((src && src.domains) || []).filter((d: Json) => S.sel.background || !d.background);
  S.domainsShown = { rows, other: (src && src.other) || { count: 0 } };
}

// ------------------------------------------------------------------ heat map
function heatColor(n: number, max: number): string {
  if (!n) {
    return 'rgb(38 38 42)';
  }
  const level = Math.min(1, Math.log(1 + n) / Math.log(1 + Math.max(max, 1)));
  return 'hsl(201, 100%, ' + Math.round(18 + level * 42) + '%)';
}

function buildHeat(rows: Json[], today: string): HeatRow[] {
  const byHour: Record<number, Json> = {};
  let max = 0;
  (rows || []).forEach((r) => {
    byHour[r.t] = r;
    max = Math.max(max, r.requests);
  });
  const out: HeatRow[] = [];
  for (let d = HEAT_DAYS - 1; d >= 0; d--) {
    const day = T.addDays(today, -d);
    const start = T.dayStart(day, S.tz);
    const cells: HeatCell[] = [];
    for (let hh = 0; hh < 24; hh++) {
      const t = start + hh * 3600;
      const r = byHour[t] || { requests: 0, blocked: 0 };
      cells.push({
        t,
        hour: hh,
        requests: r.requests,
        blocked: r.blocked,
        color: heatColor(r.requests, max),
        title:
          hh + ':00 – ' + r.requests + ' Anfragen in dieser Stunde' + (r.blocked ? ', ' + r.blocked + ' davon gesperrt' : ''),
      });
    }
    out.push({ day, label: T.time(start + 43200, S.tz, 'weekday').substring(0, 10), cells });
  }
  return out;
}

// ------------------------------------------------------------------ start page
let peopleTimer: ReturnType<typeof setTimeout> | undefined;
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
      const data = await api('GET', '/people', { query: { q, school: S.sel.school || null } });
      if (S.people.query.trim() === q) {
        S.people.results = data.people || [];
        S.people.open = true;
      }
    } catch {
      S.people.results = [];
    }
    render();
  }, 250);
}

function openPerson(p: Json) {
  S.people = { query: '', results: [], open: false };
  go({ user: p.user });
}

function changeSchool() {
  go({ school: S.sel.school });
}

// ------------------------------------------------------------------ class page
function mergeRows(found: Json[], members: Json[]): Json[] {
  const byUser: Record<string, Json> = {};
  (found || []).forEach((r) => {
    byUser[r.user] = r;
  });
  return (members || []).map((m) => {
    const r = byUser[m.user] || { user: m.user, requests: 0, blocked: 0, last: 0, active_now: false };
    r.display = m.display;
    r.role = m.role;
    return r;
  });
}

function rowVisible(r: Json): boolean {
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

function sortBy(key: string) {
  if (S.sort.key === key) {
    S.sort.reverse = !S.sort.reverse;
  } else {
    S.sort.key = key;
    S.sort.reverse = key !== 'display' && key !== 'user';
  }
  render();
}

function sortedRows(): Json[] {
  const rows = S.rows.filter(rowVisible);
  const cmp = (a: number | string, b: number | string) => (a < b ? -1 : a > b ? 1 : 0);
  if (!S.sort.key) {
    // active now first, then by name
    return rows.sort(
      (a, b) =>
        cmp(b.active_now ? 1 : 0, a.active_now ? 1 : 0) ||
        cmp(String(a.display || '').toLowerCase(), String(b.display || '').toLowerCase()),
    );
  }
  const k = S.sort.key;
  const val = (r: Json) => (k === 'display' || k === 'user' ? String(r[k] || '').toLowerCase() : r[k] || 0);
  rows.sort((a, b) => cmp(val(a), val(b)));
  return S.sort.reverse ? rows.reverse() : rows;
}

function groupBody(): Json {
  const r = groupRange(S.sel.range, now());
  return { since: r[0], until: r[1], school: S.sel.school || null, group: S.group, teachers: S.sel.teachers };
}

async function loadMembers() {
  const g = S.group!;
  const data = await api(
    'GET',
    '/group/' + encodeURIComponent(g.kind) + '/' + encodeURIComponent(g.name) + '/members',
    { query: { school: S.sel.school || null, teachers: S.sel.teachers ? '1' : null } },
  );
  S.members = data.members || [];
  S.teachersHidden = data.teachers_hidden || 0;
}

async function loadGroupRows() {
  const body = groupBody();
  S.rangeText = T.time(body.since, S.tz, 'short') + ' – ' + T.time(Math.min(body.until, now()), S.tz, 'time');
  S.busy = true;
  render();
  try {
    const data = await api('POST', '/query/users', { body });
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

async function loadAgg(kind: string) {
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
    const data = await api('POST', '/query/' + kind, { body });
    a.rows = (kind === 'search' ? data.users : data.domains) || [];
    a.loaded = true;
    noteFailures(data.unreachable);
  } catch (err) {
    toastError(err);
  }
  a.loading = false;
  render();
}

function toggleAgg(kind: string) {
  const a = S.agg[kind];
  a.open = !a.open;
  if (a.open && !a.loaded && kind !== 'search') {
    loadAgg(kind);
  }
  render();
}

function searchFor(domain: string) {
  if (!S.groupKey) {
    return;
  }
  S.agg.search.open = true;
  S.agg.search.domain = domain;
  if (S.page !== 'group') {
    S.pendingSearch = domain;
    go({ group: S.groupKey });
    return;
  }
  loadAgg('search');
}

function setRange(id: string) {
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
function dayBody(extra?: Json): Json {
  const body: Json = { user: S.person.user, day: S.sel.day, school: S.sel.school || null };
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

function showDay(data: Json) {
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
    const data = await api('POST', '/query/day', { body: dayBody() });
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
  const body: Json = {
    user: S.person.user,
    since: start,
    until: now() + 60,
    resolution: 'hour',
    school: S.sel.school || null,
  };
  if (S.heatEtags && S.heatUser === S.person.user) {
    body.etags = S.heatEtags;
  }
  try {
    const data = await api('POST', '/query/timeline', { body });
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
function mergeLive(data: Json) {
  const since = data.minutes.length ? data.minutes[0][0] : null;
  const kept = S.dayData.minutes.filter((m: number[]) => since === null || m[0] < since);
  data.minutes = kept.concat(data.minutes);
  showDay(data);
}

async function liveTick() {
  if (S.page !== 'user' || !S.dayData || S.dayLoading) {
    return;
  }
  const cursor = S.dayData.cursor;
  try {
    const data = await api('POST', '/query/day', { body: dayBody(cursor ? { since_minute: cursor } : {}) });
    if (!data.not_modified) {
      if (cursor) {
        mergeLive(data);
      } else {
        showDay(data);
      }
    }
  } catch {
    // the next tick tries again
  }
  render();
}

async function openSession(s: Session | null) {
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
    s.data = await api('POST', '/query/day', { body: dayBody({ start: s.start, end: s.end }) });
    if (S.chosenSession === s) {
      refreshDomains();
    }
  } catch (err) {
    toastError(err);
  }
  render();
}

async function openDomain(d: Json) {
  const start = T.dayStart(S.sel.day, S.tz);
  const cat = d.category || (d.categories || [])[0];
  const detail: Json = {
    domain: d.domain,
    first: d.first,
    last: d.last,
    label: cat ? categoryLabel(cat) : '',
    rows: [],
    loading: true,
  };
  S.domainDetail = detail;
  render();
  try {
    const data = await api('POST', '/query/timeline', {
      body: {
        user: S.person.user,
        since: start,
        until: T.dayStart(T.addDays(S.sel.day, 1), S.tz),
        resolution: 'minute',
        domain: d.domain,
        school: S.sel.school || null,
      },
    });
    detail.rows = data.rows || [];
  } catch (err) {
    toastError(err);
  }
  detail.loading = false;
  render();
}

function goDay(day: string) {
  go({ user: S.person.user, group: S.groupKey || null, day });
}

function canGoBack(): boolean {
  return !S.oldest || S.sel.day > S.oldest;
}

function setPart(id: string) {
  S.sel.part = id;
  S.hourStart = null;
  S.domainDetail = {};
  loadDay();
}

function openHour(row: HeatRow, cell: HeatCell) {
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
  let body: Json;
  if (S.page === 'user') {
    const r = dayBody();
    // as in the WebUI: the day (or part) of the class the page came from, else the scope
    body = {
      since: r.start || T.dayStart(S.sel.day, S.tz),
      until: r.end || T.dayStart(T.addDays(S.sel.day, 1), S.tz),
      school: S.sel.school || null,
      group: S.group,
    };
  } else {
    body = groupBody();
  }
  S.busy = true;
  render();
  try {
    const data = await api('POST', '/export', { body });
    const blob = new Blob([data.csv || ''], { type: 'text/csv;charset=utf-8' });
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
let live: ReturnType<typeof setInterval> | null = null;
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
        return; // paused while the tab is not visible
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
function findGroup(key: string): { kind: string; name: string } | null {
  const i = key.indexOf(':');
  return i < 0 ? null : { kind: key.substring(0, i), name: key.substring(i + 1) };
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
    S.person = { user: String(p.user).toLowerCase(), display: p.user, classes: [] };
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
    S.sort = { key: null, reverse: false };
    S.agg.blocked = { open: false, rows: [] };
    S.agg.domains = { open: false, rows: [], background: false };
    S.agg.search = { open: S.agg.search.open, rows: [], domain: S.agg.search.domain };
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
    const data = await api('GET', '/scope', { query: { school: S.sel.school || null } });
    S.info = data;
    S.tz = data.timezone || 'Europe/Berlin';
    S.oldest = data.oldest || null;
    S.loaded = true;
    S.loadError = '';
    noteFailures(data.unreachable);
  } catch (err) {
    S.loaded = true;
    const e = err as ApiError;
    const code = (e && e.data && e.data.error) || '';
    if (e.status === 403 && (code === 'scope' || code === 'role' || !code)) {
      S.denied = true; // a student or another role: no further requests
    } else {
      S.loadError = errorText(err);
    }
  }
  render();
}

// ------------------------------------------------------------------ views
function FailuresLine() {
  if (!S.failures.length) {
    return null;
  }
  return (
    <Alert kind="warning" test="alert-failures" className="py-2">
      {S.failures.length + ' Proxy-Server lieferte(n) keine Daten für diese Ansicht. '}
      <LinkBtn
        test="btn-failures-toggle"
        className="text-colorWarningLight underline"
        onClick={() => {
          S.showFailures = !S.showFailures;
          render();
        }}
      >
        Details
      </LinkBtn>
      {S.showFailures ? (
        <ul className="ml-5 mt-1 list-disc">
          {S.failures.map((f, i) => (
            <li key={i}>{f.connection + ': ' + failureText(f)}</li>
          ))}
        </ul>
      ) : null}
    </Alert>
  );
}

function StartPage() {
  const info = S.info;
  const allGroups: Json[] = info.groups || [];
  const groups = allGroups.filter((g) => {
    const f = (S.tiles.filter || '').toLowerCase();
    return !f || String(g.name || '').toLowerCase().indexOf(f) >= 0;
  });
  return (
    <div data-test="page-start" className="flex flex-col gap-4">
      {info.is_global ? (
        <Toolbar>
          <span className="text-sm font-bold">Schule</span>
          <Sel
            test="sel-school"
            obj={S.sel}
            k="school"
            options={([['', '-- Schule wählen --']] as [string, string][]).concat(
              (info.schools || []).map((s: string) => [s, s] as [string, string]),
            )}
            onChange={changeSchool}
          />
        </Toolbar>
      ) : null}
      {info.is_global && !S.sel.school ? (
        <Alert kind="info">Bitte eine Schule wählen, um ihre Klassen und Schülerinnen und Schüler zu sehen.</Alert>
      ) : null}
      {!info.is_global || S.sel.school ? (
        <>
          <div className="relative w-full max-w-xl">
            <Icon
              name="search"
              className="pointer-events-none absolute left-3 top-[1.15rem] z-10 -translate-y-1/2 text-muted-foreground"
            />
            <TextIn
              test="in-people"
              obj={S.people}
              k="query"
              placeholder="Schülerin oder Schüler suchen (Name oder Anmeldename)"
              className="h-10 pl-9"
              onInput={findPeople}
              onEnter={() => {
                if (S.people.results.length) {
                  openPerson(S.people.results[0]);
                }
              }}
            />
            {S.people.open && S.people.results.length ? (
              <ul
                data-test="list-people"
                className="liquid-glass liquid-glass-panel absolute left-0 right-0 z-40 mt-1 overflow-hidden rounded-lg py-1"
              >
                {S.people.results.map((p) => (
                  <li key={p.user}>
                    <button
                      type="button"
                      data-test={'people-' + p.user}
                      className="block w-full px-3 py-2 text-left hover:bg-primary focus-visible:bg-primary focus-visible:outline-none"
                      onClick={() => openPerson(p)}
                    >
                      {p.display + ' (' + p.user + ')'}
                      {(p.classes || []).length ? <Muted>{' · ' + p.classes.join(', ')}</Muted> : null}
                    </button>
                  </li>
                ))}
              </ul>
            ) : null}
            {S.people.open && !S.people.results.length && S.people.query.trim().length >= 2 ? (
              <div className="pt-1 text-muted-foreground">Keine Treffer.</div>
            ) : null}
          </div>
          {info.role === 'teacher' && !allGroups.length ? (
            <Alert kind="info">
              Sie sind in keiner Klasse und keinem Projekt mit Schülerinnen und Schülern. Klassen treten Sie in der
              linuxmuster-Schulkonsole unter „Einschreiben“ bei.
            </Alert>
          ) : null}
          {allGroups.length ? (
            <div className="flex flex-col gap-3">
              <Toolbar>
                <h2 className="text-base font-bold">
                  {info.role === 'teacher' ? 'Meine Klassen und Projekte' : 'Klassen und Projekte'}
                </h2>
                {allGroups.length > 12 ? (
                  <Right>
                    <TextIn test="in-tiles-filter" obj={S.tiles} k="filter" placeholder="Klassen filtern" className="w-56" />
                  </Right>
                ) : null}
              </Toolbar>
              <div data-test="tiles" className="grid grid-cols-[repeat(auto-fill,minmax(9.5rem,1fr))] gap-3">
                {groups.map((g) => (
                  <RouteLink
                    key={g.kind + ':' + g.name}
                    test={'tile-' + g.kind + '-' + g.name}
                    to={{ group: g.kind + ':' + g.name }}
                    className="liquid-glass flex flex-col gap-1 rounded-lg px-3 py-2.5 text-foreground transition-colors hover:border-primary"
                  >
                    <strong className="truncate">{(g.kind === 'project' ? '◆ ' : '') + g.name}</strong>
                    <span className="flex items-center gap-1.5 text-sm text-muted-foreground">
                      <Icon name="users" />
                      {' ' + g.students}
                    </span>
                  </RouteLink>
                ))}
              </div>
            </div>
          ) : null}
          <p className="text-sm text-muted-foreground">
            {info.role === 'teacher'
              ? 'Angezeigt werden nur Schülerinnen und Schüler Ihrer Klassen und Projekte. '
              : ''}
            Jeder Abruf wird protokolliert.
          </p>
        </>
      ) : null}
    </div>
  );
}

function SortHead({ k, text, right }: { k: string; text: string; right?: boolean }) {
  const arrow = S.sort.key === k ? (S.sort.reverse ? ' ▾' : ' ▴') : '';
  return (
    <Th className={right ? 'text-right' : ''}>
      <button
        type="button"
        data-test={'sort-' + k}
        className="font-bold uppercase tracking-wide hover:text-primary"
        onClick={() => sortBy(k)}
      >
        {text + arrow}
      </button>
    </Th>
  );
}

function AggPanel({ kind, title, children }: { kind: string; title: string; children: () => React.ReactNode }) {
  const a = S.agg[kind];
  return (
    <Panel
      test={'agg-' + kind}
      header={
        <div
          data-test={'agg-toggle-' + kind}
          role="button"
          tabIndex={0}
          className="-mx-4 -my-3 flex flex-1 cursor-pointer items-center gap-2 px-4 py-3 hover:bg-foreground/5"
          onClick={() => toggleAgg(kind)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              toggleAgg(kind);
            }
          }}
        >
          <Icon name={a.open ? 'down' : 'right'} className="h-3 w-3" />
          {title}
        </div>
      }
    >
      {a.open ? <div className="flex flex-col gap-3">{children()}</div> : null}
    </Panel>
  );
}

function DomainCell({ d, test }: { d: Json; test: string }) {
  return (
    <LinkBtn test={test} title="Wer war auf dieser Domain?" onClick={() => searchFor(d.domain)}>
      {d.domain}
    </LinkBtn>
  );
}

function GroupPage() {
  const g = S.group || { kind: '', name: '' };
  const rows = sortedRows();
  return (
    <div data-test="page-group" className="flex flex-col gap-4">
      <Toolbar>
        <RouteLink test="btn-back-overview" to={{}} className={BACK}>
          <Icon name="back" /> Übersicht
        </RouteLink>
        <strong className="text-base">{(g.kind === 'project' ? 'Projekt ' : 'Klasse ') + g.name}</strong>
        <Muted>{'(' + S.members.length + ')'}</Muted>
        <Right>
          <div className="flex items-center gap-1">
            {GROUP_RANGES.map(([id, text]) => (
              <Btn key={id} test={'btn-range-' + id} small active={S.sel.range === id} onClick={() => setRange(id)}>
                {text}
              </Btn>
            ))}
          </div>
          <span title="Alle 60 Sekunden neu laden, solange die Seite sichtbar ist">
            <Check test="chk-live" obj={S.sel} k="live" label="Live" onChange={toggleLive} />
          </span>
          <Btn test="btn-reload" small icon="sync" title="Neu laden" onClick={reload} />
          {S.busy ? <Spinner /> : null}
          {S.info.can_export ? (
            <Btn test="btn-export" small icon="csv" onClick={exportCsv}>
              CSV exportieren
            </Btn>
          ) : null}
        </Right>
      </Toolbar>
      <p className="text-sm text-muted-foreground">{S.rangeText || ''}</p>
      {S.liveEnded ? <p className="text-sm text-muted-foreground">Live-Aktualisierung nach 15 Minuten beendet.</p> : null}
      <Toolbar className="gap-4">
        <TextIn test="in-table-filter" obj={S.tableFilter} k="text" placeholder="Nach Namen filtern" className="w-64" />
        <Check test="chk-active-only" obj={S.tableFilter} k="activeOnly" label="nur mit Aktivität" />
        <Check test="chk-blocked-only" obj={S.tableFilter} k="blockedOnly" label="nur mit gesperrten Versuchen" />
        {S.info.role !== 'teacher' ? (
          <span className="inline-flex items-center gap-1">
            <Check test="chk-teachers" obj={S.sel} k="teachers" label="Lehrkräfte anzeigen" onChange={toggleTeachers} />
            {S.teachersHidden && !S.sel.teachers ? <Muted>{' (' + S.teachersHidden + ')'}</Muted> : null}
          </span>
        ) : null}
      </Toolbar>
      <Panel>
        <Tbl test="table-members">
          <Tr>
            <Th className="w-6" />
            <SortHead k="display" text="Name" />
            <SortHead k="user" text="Anmeldename" />
            <SortHead k="last" text="Zuletzt aktiv" right />
            <SortHead k="requests" text="Anfragen" right />
            <SortHead k="blocked" text="Gesperrt" right />
          </Tr>
          {rows.map((r) => (
            <Tr key={r.user} test={'member-' + r.user} hover>
              <Td>
                <span
                  title={r.active_now ? 'in den letzten 5 Minuten aktiv' : undefined}
                  className={cn('inline-block h-2.5 w-2.5 rounded-full', r.active_now ? 'bg-colorSuccess' : 'bg-ciGrey/60')}
                />
              </Td>
              <Td>
                <span className="inline-flex flex-wrap items-center gap-2">
                  <RouteLink test={'link-user-' + r.user} to={{ user: r.user, group: S.groupKey }} className={LINK}>
                    {r.display}
                  </RouteLink>
                  {r.role === 'teacher' ? <Tag>Lehrkraft</Tag> : null}
                </span>
              </Td>
              <Td className="text-muted-foreground">{r.user}</Td>
              <Td className="text-right">{r.last ? T.time(r.last, S.tz, 'time') : '–'}</Td>
              <Td className="text-right">{T.num(r.requests)}</Td>
              <Td className="text-right">{r.blocked ? <Tag kind="danger">{T.num(r.blocked)}</Tag> : '0'}</Td>
            </Tr>
          ))}
        </Tbl>
        {S.loadedRows && !S.anyActivity ? (
          <p className="pt-3 text-muted-foreground">In diesem Zeitraum noch keine Internetnutzung in dieser Klasse.</p>
        ) : null}
      </Panel>
      <AggPanel kind="blocked" title="Gesperrte Versuche der Klasse">
        {() => {
          const a = S.agg.blocked;
          return (
            <>
              {a.loading ? <Spinner /> : null}
              {a.loaded && !a.rows.length ? (
                <p className="text-muted-foreground">Keine gesperrten Versuche in diesem Zeitraum.</p>
              ) : null}
              {a.rows.length ? (
                <Tbl test="table-agg-blocked">
                  <Tr>
                    <Th>Domain</Th>
                    <Th>Kategorie</Th>
                    <Th className="text-right">Schüler</Th>
                    <Th className="text-right">Gesperrt</Th>
                  </Tr>
                  {a.rows.map((d: Json) => (
                    <Tr key={d.domain} hover>
                      <Td>
                        <DomainCell d={d} test={'agg-blocked-' + d.domain} />
                      </Td>
                      <Td>{d.category ? <Tag>{categoryLabel(d.category)}</Tag> : null}</Td>
                      <Td className="text-right">{T.num(d.users)}</Td>
                      <Td className="text-right">{T.num(d.blocked)}</Td>
                    </Tr>
                  ))}
                </Tbl>
              ) : null}
            </>
          );
        }}
      </AggPanel>
      <AggPanel kind="domains" title="Häufigste Domains der Klasse">
        {() => {
          const a = S.agg.domains;
          return (
            <>
              <Check
                test="chk-agg-background"
                obj={a}
                k="background"
                label="Hintergrunddienste zeigen (Werbung, Tracking, Telemetrie)"
                onChange={() => loadAgg('domains')}
              />
              {a.loading ? <Spinner /> : null}
              {a.rows.length ? (
                <Tbl test="table-agg-domains">
                  <Tr>
                    <Th>Domain</Th>
                    <Th>Kategorie</Th>
                    <Th className="text-right">Schüler</Th>
                    <Th className="text-right">Anfragen</Th>
                    <Th className="text-right">Gesperrt</Th>
                  </Tr>
                  {a.rows.map((d: Json) => {
                    const cat = d.category || (d.categories || [])[0];
                    return (
                      <Tr key={d.domain} hover>
                        <Td>
                          <DomainCell d={d} test={'agg-domains-' + d.domain} />
                        </Td>
                        <Td>{cat ? <Tag>{categoryLabel(cat)}</Tag> : null}</Td>
                        <Td className="text-right">{T.num(d.users)}</Td>
                        <Td className="text-right">{T.num(d.requests)}</Td>
                        <Td className="text-right">{d.blocked ? <Tag kind="danger">{T.num(d.blocked)}</Tag> : null}</Td>
                      </Tr>
                    );
                  })}
                </Tbl>
              ) : null}
            </>
          );
        }}
      </AggPanel>
      <AggPanel kind="search" title="Wer war auf …?">
        {() => {
          const a = S.agg.search;
          return (
            <>
              <Toolbar>
                <TextIn
                  test="in-search-domain"
                  obj={a}
                  k="domain"
                  placeholder="z. B. example.org (mit Subdomains)"
                  className="w-80"
                  onEnter={() => loadAgg('search')}
                />
                <Btn test="btn-search-domain" kind="primary" icon="search" onClick={() => loadAgg('search')}>
                  Suchen
                </Btn>
              </Toolbar>
              {a.loading ? <Spinner /> : null}
              {a.loaded && !a.rows.length ? (
                <p className="text-muted-foreground">
                  Niemand aus Ihrem Bereich war in diesem Zeitraum auf dieser Domain.
                </p>
              ) : null}
              {a.rows.length ? (
                <Tbl test="table-agg-search">
                  <Tr>
                    {['Name', 'Anfragen', 'Gesperrt', 'Erster Aufruf', 'Letzter Aufruf', 'Domains'].map((t, i) => (
                      <Th key={t} className={i === 1 || i === 2 ? 'text-right' : ''}>
                        {t}
                      </Th>
                    ))}
                  </Tr>
                  {a.rows.map((u: Json) => (
                    <Tr key={u.user} hover>
                      <Td>
                        <RouteLink test={'search-user-' + u.user} to={{ user: u.user, group: S.groupKey }} className={LINK}>
                          {u.display || u.user}
                        </RouteLink>
                      </Td>
                      <Td className="text-right">{T.num(u.requests)}</Td>
                      <Td className="text-right">{u.blocked ? <Tag kind="danger">{T.num(u.blocked)}</Tag> : null}</Td>
                      <Td>{T.time(u.first, S.tz, 'short')}</Td>
                      <Td>{T.time(u.last, S.tz, 'short')}</Td>
                      <Td className="text-muted-foreground">{(u.domains || []).join(', ')}</Td>
                    </Tr>
                  ))}
                </Tbl>
              ) : null}
            </>
          );
        }}
      </AggPanel>
    </div>
  );
}

function Stat({ title, value, danger }: { title: string; value: string; danger?: boolean }) {
  return (
    <div className="liquid-glass flex flex-col items-center gap-2 rounded-lg px-3 py-3">
      <span className="text-xs text-muted-foreground">{title}</span>
      <StatValue value={<span className={danger ? 'text-colorDangerLight' : ''}>{value}</span>} size="sm" />
    </div>
  );
}

function UserPage() {
  const back: Route = S.groupKey ? { group: S.groupKey } : {};
  if (S.person.denied) {
    return (
      <div data-test="page-user" className="flex flex-col gap-4">
        <Toolbar>
          <RouteLink test="btn-back" to={back} className={BACK}>
            <Icon name="back" /> Zurück
          </RouteLink>
        </Toolbar>
        <Alert kind="danger">Diese Person gehört nicht zu Ihren Klassen.</Alert>
      </div>
    );
  }
  const dd = S.dayData;
  const tz = S.tz;
  const hasMinutes = dd && (dd.minutes || []).length;
  const t = (dd && dd.totals) || {};
  const dd2 = S.domainDetail;
  return (
    <div data-test="page-user" className="flex flex-col gap-4">
      <Toolbar>
        <RouteLink test="btn-back" to={back} className={BACK}>
          <Icon name="back" /> {S.groupKey && S.group ? S.group.name : 'Übersicht'}
        </RouteLink>
        <strong className="text-base">{S.person.display || S.person.user}</strong>
        <Muted>{S.person.user + ((S.person.classes || []).length ? ' · ' + S.person.classes.join(', ') : '')}</Muted>
        <Right>
          {S.info.can_export ? (
            <Btn test="btn-export" small icon="csv" onClick={exportCsv}>
              CSV exportieren
            </Btn>
          ) : null}
        </Right>
      </Toolbar>
      <Toolbar>
        <div className="flex items-center gap-1">
          <Btn
            test="btn-day-prev"
            small
            icon="back"
            disabled={!canGoBack()}
            title={canGoBack() ? '' : 'Ältere Daten sind gelöscht (Aufbewahrung).'}
            onClick={() => goDay(T.addDays(S.sel.day, -1))}
          />
          <span
            data-test="text-day"
            className={cn(buttonVariants({ variant: 'btn-outline', size: 'sm' }), 'pointer-events-none min-w-[9.5rem]')}
          >
            <strong>{T.time(S.dayStartT, tz, 'weekday')}</strong>
          </span>
          <Btn
            test="btn-day-next"
            small
            icon="next"
            disabled={S.sel.day >= S.today}
            onClick={() => goDay(T.addDays(S.sel.day, 1))}
          />
        </div>
        <Btn test="btn-day-today" small onClick={() => goDay(S.today)}>
          Heute
        </Btn>
        <Btn test="btn-day-yesterday" small onClick={() => goDay(S.yesterday)}>
          Gestern
        </Btn>
        <Input
          type="date"
          data-test="in-date"
          value={S.dateInput.value}
          max={S.today}
          className="h-8 w-40 [color-scheme:dark]"
          onChange={(e) => {
            const v = String((e.target as { value: unknown }).value);
            S.dateInput.value = v;
            if (/^\d{4}-\d{2}-\d{2}$/.test(v)) {
              goDay(v);
            } else {
              render();
            }
          }}
        />
        <div className="flex items-center gap-1">
          {DAY_PARTS.map(([id, text]) => (
            <Btn key={id} test={'btn-part-' + id} small active={S.sel.part === id} onClick={() => setPart(id)}>
              {text}
            </Btn>
          ))}
        </div>
        {S.sel.day === S.today ? (
          <span title="Alle 30 Sekunden, solange die Seite sichtbar ist, für 15 Minuten">
            <Check test="chk-live" obj={S.sel} k="live" label="Live" onChange={toggleLive} />
          </span>
        ) : null}
        {S.liveEnded ? <Muted>Live-Aktualisierung nach 15 Minuten beendet.</Muted> : null}
      </Toolbar>
      {S.dayLoading ? <Spinner /> : null}
      {dd ? (
        <div data-test="day-totals" className="grid grid-cols-3 gap-3 md:grid-cols-5">
          <Stat title="Aktiv" value={durationText(t.active_minutes)} />
          <Stat title="Sitzungen" value={String(S.sessions.length)} />
          <Stat title="Domains" value={T.num(t.domains)} />
          <Stat title="Gesperrt" value={T.num(t.blocked)} danger={!!t.blocked} />
          <Stat title="Zuletzt aktiv" value={T.time(t.last, tz, 'time')} />
        </div>
      ) : null}
      {dd && !hasMinutes ? <p className="text-muted-foreground">An diesem Tag keine Internetnutzung.</p> : null}
      {hasMinutes ? (
        <>
          <div data-test="daybar" className="flex flex-col gap-1">
            <div className="relative h-4 text-[0.72rem] text-muted-foreground">
              {S.axis.ticks.map((tick) => (
                <span key={tick.left} className="absolute" style={{ left: tick.left + '%' }}>
                  {tick.label}
                </span>
              ))}
            </div>
            <div className="relative h-7 rounded-lg bg-accent">
              {S.sessions.map((s, i) => (
                <button
                  key={i}
                  type="button"
                  data-test={'session-' + i}
                  title={s.title}
                  aria-label={s.title}
                  className={cn(
                    'absolute top-1 h-5 min-w-[3px] rounded-sm',
                    s === S.chosenSession ? 'bg-ciLightGreen' : 'bg-primary hover:opacity-80',
                  )}
                  style={{ left: s.left + '%', width: s.width + '%' }}
                  onClick={() => openSession(s)}
                />
              ))}
              {S.blockedTicks.map((b, i) => (
                // drawn over the sessions, but a click goes to the session below
                <span
                  key={i}
                  title={b.title}
                  className="pointer-events-none absolute top-0 h-7 w-0.5 bg-colorDanger"
                  style={{ left: b.left + '%' }}
                />
              ))}
            </div>
            <div className="flex flex-wrap gap-x-2 text-xs text-muted-foreground">
              {S.sessions.map((s, i) => (
                <LinkBtn
                  key={i}
                  test={'session-link-' + i}
                  onClick={() => openSession(s)}
                >
                  {T.time(s.start, tz, 'time') + '–' + T.time(s.end, tz, 'time')}
                </LinkBtn>
              ))}
              <span>(eine Sitzung anklicken zeigt ihre Domains)</span>
            </div>
          </div>
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,7fr)_minmax(0,5fr)]">
            <Panel
              header={
                <>
                  <strong>
                    {S.chosenSession
                      ? 'Domains der Sitzung ' +
                        T.time(S.chosenSession.start, tz, 'time') +
                        '–' +
                        T.time(S.chosenSession.end, tz, 'time')
                      : 'Häufigste Domains'}
                  </strong>
                  {S.chosenSession ? (
                    <LinkBtn test="btn-session-all" className="font-normal" onClick={() => openSession(null)}>
                      ganzen Zeitraum zeigen
                    </LinkBtn>
                  ) : null}
                </>
              }
            >
              <div className="flex flex-col gap-3">
                <Check
                  test="chk-background"
                  obj={S.sel}
                  k="background"
                  label="Hintergrunddienste zeigen (Werbung, Tracking, Telemetrie)"
                  onChange={refreshDomains}
                />
                <Tbl test="table-day-domains">
                  <Tr>
                    <Th>Domain</Th>
                    <Th className="text-right">Aktive Minuten</Th>
                    <Th className="text-right">Anfragen</Th>
                    <Th className="text-right">Gesperrt</Th>
                  </Tr>
                  {S.domainsShown.rows.map((d) => {
                    const cat = d.category || (d.categories || [])[0];
                    return (
                      <Tr key={d.domain} hover selected={d.domain === dd2.domain}>
                        <Td>
                          <span className="inline-flex flex-wrap items-center gap-2">
                            <LinkBtn test={'domain-' + d.domain} onClick={() => openDomain(d)}>
                              {d.domain}
                            </LinkBtn>
                            {cat ? <Tag kind={d.blocked ? 'danger' : 'default'}>{categoryLabel(cat)}</Tag> : null}
                          </span>
                        </Td>
                        <Td className="text-right">{T.num(d.minutes)}</Td>
                        <Td className="text-right">{T.num(d.requests)}</Td>
                        <Td className="text-right">{d.blocked ? <Tag kind="danger">{T.num(d.blocked)}</Tag> : null}</Td>
                      </Tr>
                    );
                  })}
                </Tbl>
                {S.domainsShown.other && S.domainsShown.other.count ? (
                  <p className="text-muted-foreground">{'Weitere Domains: ' + T.num(S.domainsShown.other.count)}</p>
                ) : null}
              </div>
            </Panel>
            <Panel test="domain-detail">
              {!dd2.domain ? (
                <p className="text-muted-foreground">Eine Domain anklicken: wann genau sie genutzt wurde.</p>
              ) : (
                <div className="flex flex-col gap-2">
                  <p className="flex flex-wrap items-center gap-2">
                    <strong>{dd2.domain}</strong> {dd2.label ? <Tag>{dd2.label}</Tag> : null}
                  </p>
                  <p className="text-muted-foreground">
                    {T.time(dd2.first, tz, 'time') +
                      '–' +
                      T.time(dd2.last, tz, 'time') +
                      ' · ' +
                      dd2.rows.length +
                      ' aktive Minuten'}
                  </p>
                  {dd2.loading ? <Spinner /> : null}
                  <div className="max-h-[max(140px,calc(100vh-400px))] overflow-y-auto scrollbar-thin">
                    <Tbl>
                      {dd2.rows.map((m: Json) => (
                        <Tr key={m.t}>
                          <Td>{T.time(m.t, tz, 'time')}</Td>
                          <Td className="text-right">{T.num(m.requests)}</Td>
                          <Td>{m.blocked ? <Tag kind="danger">gesperrt</Tag> : null}</Td>
                        </Tr>
                      ))}
                    </Tbl>
                  </div>
                  {S.groupKey ? (
                    <p>
                      <LinkBtn test="btn-who-else" className="inline-flex items-center gap-1.5" onClick={() => searchFor(dd2.domain)}>
                        <Icon name="users" /> Wer aus der Klasse war noch auf dieser Domain?
                      </LinkBtn>
                    </p>
                  ) : null}
                </div>
              )}
            </Panel>
          </div>
        </>
      ) : null}
      <h2 className="mt-2 text-base font-bold">
        {'Letzte 7 Tage '}
        <small className="text-xs font-normal text-muted-foreground">
          Anfragen je Stunde, roter Rand: gesperrte Versuche; eine Stunde anklicken öffnet sie
        </small>
      </h2>
      <div className="overflow-x-auto scrollbar-thin">
        <table data-test="heatmap" className="border-separate border-spacing-0.5 text-[0.72rem]">
          <tbody>
            <tr>
              <td />
              {Array.from({ length: 24 }, (_, hh) => (
                <td key={hh} className="text-center text-muted-foreground">
                  {String(hh)}
                </td>
              ))}
            </tr>
            {S.heat.map((row) => (
              <tr key={row.day}>
                <td className={cn('whitespace-nowrap pr-2 text-muted-foreground', row.day === S.sel.day && 'font-bold text-foreground')}>
                  {row.label}
                </td>
                {row.cells.map((c) => (
                  <td key={c.hour}>
                    <button
                      type="button"
                      data-test={'heat-' + row.day + '-' + c.hour}
                      title={c.title}
                      aria-label={c.title}
                      disabled={!c.requests}
                      className={cn(
                        'block h-[1.1rem] w-[1.6rem] rounded-sm border-2 p-0 disabled:cursor-default',
                        c.blocked ? 'border-colorDanger' : 'border-transparent',
                        c.requests ? 'cursor-pointer hover:opacity-80' : '',
                      )}
                      style={{ backgroundColor: c.color }}
                      onClick={() => openHour(row, c)}
                    />
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

const HEAD_ICON: IconName = 'users';

function Body() {
  if (!S.loaded) {
    return <Spinner />;
  }
  if (S.denied) {
    return (
      <div data-test="page-denied">
        <Alert kind="danger">
          <strong>Kein Zugriff. </strong>
          Die Internetnutzung steht Lehrkräften (für ihre Klassen und Projekte), Schul-Administratoren und
          Global-Administratoren zur Verfügung.
        </Alert>
      </div>
    );
  }
  if (S.loadError) {
    return <Alert kind="danger">{S.loadError}</Alert>;
  }
  return (
    <>
      <FailuresLine />
      {S.page === 'group' ? <GroupPage /> : S.page === 'user' ? <UserPage /> : <StartPage />}
    </>
  );
}

export function App() {
  useRendered();
  return (
    <Page>
      <PageHeader icon={HEAD_ICON} title="Internetnutzung" />
      <Body />
      <Toaster />
    </Page>
  );
}

export function start() {
  S.sel.school = params().school || '';
  render();
  loadScope().then(applyRoute);
}
