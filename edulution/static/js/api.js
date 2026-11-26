// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Requests of both pages to the plugin container (same origin, behind edulution's Traefik).
// Every state-changing request carries a JSON body and Content-Type application/json: the
// plugin refuses anything else, and checks Origin/Referer, so a page of another site cannot use
// the logged-in browser (the edulution cookie is SameSite=None).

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
    constructor(status, data) {
        super((data && data.message) || ('HTTP ' + status));
        this.status = status;
        this.data = data || {};
    }
}

const CHANGING = ['POST', 'PUT', 'PATCH', 'DELETE'];

function queryString(query) {
    if (!query) {
        return '';
    }
    const parts = [];
    Object.keys(query).forEach((k) => {
        const v = query[k];
        if (v !== null && v !== undefined && v !== '') {
            parts.push(encodeURIComponent(k) + '=' + encodeURIComponent(v));
        }
    });
    return parts.length ? '?' + parts.join('&') : '';
}

// request('GET', '/api/lmn/squid/connections', {query, body}) -> parsed JSON (or {} for none)
export async function request(method, path, opts) {
    const o = opts || {};
    const init = {method, credentials: 'same-origin', headers: {Accept: 'application/json'}, cache: 'no-store'};
    if (CHANGING.indexOf(method) >= 0) {
        init.headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(o.body || {});
    }
    let resp;
    try {
        resp = await fetch(BASE + path + queryString(o.query), init);
    } catch (e) {
        throw new ApiError(0, {error: 'network', message: ''});
    }
    let data = null;
    const text = await resp.text();
    if (text) {
        try {
            data = JSON.parse(text);
        } catch (e) {
            data = {error: 'not_json', message: ''};
        }
    }
    if (!resp.ok) {
        throw new ApiError(resp.status, data && typeof data === 'object' ? data : {});
    }
    return data === null ? {} : data;
}

export function encodePath(value) {
    return encodeURIComponent(value);
}

// Failures that are the same on both pages: the plugin itself, the session, the network.
export function commonErrorText(err) {
    const data = (err && err.data) || {};
    if (!err || err.status === 0) {
        return 'Keine Verbindung zum Plugin-Dienst (Netzwerk oder Container).';
    }
    if (err.status === 401) {
        return 'Die Anmeldung ist abgelaufen: Seite neu laden und erneut anmelden.';
    }
    if (data.error === 'content_type' || data.error === 'origin') {
        return 'Anfrage abgelehnt: sie kam nicht von dieser Seite.';
    }
    if (data.error === 'role') {
        return 'Zugriff verweigert: nur für Global-Administratoren.';
    }
    if (data.error === 'not_json') {
        return 'Unerwartete Antwort des Plugin-Dienstes (HTTP ' + err.status + ').';
    }
    return null;
}
