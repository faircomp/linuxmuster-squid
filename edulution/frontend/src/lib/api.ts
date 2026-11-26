// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Requests of both pages to the plugin container (same origin, behind edulution's Traefik).
// Every state-changing request carries a JSON body and Content-Type application/json: the
// plugin refuses anything else, and checks Origin/Referer, so a page of another site cannot use
// the logged-in browser (the edulution cookie is SameSite=None).

// Server JSON: shapes vary by endpoint and proxy version; the pages read it defensively.
export type Json = any;

// /plugin/lmn-squid/manage/... -> /plugin/lmn-squid
export const BASE = (() => {
  const path = location.pathname;
  const m = /^(.*?)\/(manage|activity|static)(\/|$)/.exec(path);
  if (m) {
    return m[1];
  }
  return path.replace(/\/[^/]*$/, '');
})();

export class ApiError extends Error {
  status: number;
  data: Json;

  constructor(status: number, data: Json) {
    super((data && data.message) || 'HTTP ' + status);
    this.status = status;
    this.data = data || {};
  }
}

const CHANGING = ['POST', 'PUT', 'PATCH', 'DELETE'];

export type Query = Record<string, string | number | boolean | null | undefined>;

function queryString(query?: Query): string {
  if (!query) {
    return '';
  }
  const parts: string[] = [];
  Object.keys(query).forEach((k) => {
    const v = query[k];
    if (v !== null && v !== undefined && v !== '') {
      parts.push(encodeURIComponent(k) + '=' + encodeURIComponent(String(v)));
    }
  });
  return parts.length ? '?' + parts.join('&') : '';
}

export interface RequestOpts {
  query?: Query;
  body?: Json;
}

// request('GET', '/api/lmn/squid/connections', {query, body}) -> parsed JSON (or {} for none)
export async function request(method: string, path: string, opts?: RequestOpts): Promise<Json> {
  const o = opts || {};
  const headers: Record<string, string> = { Accept: 'application/json' };
  const init: RequestInit = { method, credentials: 'same-origin', headers, cache: 'no-store' };
  if (CHANGING.indexOf(method) >= 0) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(o.body || {});
  }
  let resp: Response;
  try {
    resp = await fetch(BASE + path + queryString(o.query), init);
  } catch {
    throw new ApiError(0, { error: 'network', message: '' });
  }
  let data: Json = null;
  const text = await resp.text();
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { error: 'not_json', message: '' };
    }
  }
  if (!resp.ok) {
    throw new ApiError(resp.status, data && typeof data === 'object' ? data : {});
  }
  return data === null ? {} : data;
}

export function encodePath(value: string): string {
  return encodeURIComponent(value);
}

// Failures that are the same on both pages: the plugin itself, the session, the network.
export function commonErrorText(err: unknown): string | null {
  const e = err as ApiError | null;
  const data = (e && e.data) || {};
  if (!e || e.status === 0) {
    return 'Keine Verbindung zum Plugin-Dienst (Netzwerk oder Container).';
  }
  if (e.status === 401) {
    return 'Die Anmeldung ist abgelaufen: Seite neu laden und erneut anmelden.';
  }
  if (data.error === 'content_type' || data.error === 'origin') {
    return 'Anfrage abgelehnt: sie kam nicht von dieser Seite.';
  }
  if (data.error === 'role') {
    return 'Zugriff verweigert: nur für Global-Administratoren.';
  }
  if (data.error === 'not_json') {
    return 'Unerwartete Antwort des Plugin-Dienstes (HTTP ' + e.status + ').';
  }
  return null;
}
