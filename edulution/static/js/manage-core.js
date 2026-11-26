// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// State and helpers shared by the modules of the management page "Squid-Proxy" (global
// administrators). The page is a port of the WebUI plugin's management page
// (webui/lmn_squid/resources/partial/index.html, index.controller.es) to plain modules.

import {request, ApiError, commonErrorText, encodePath} from './api.js';
import {toast, h, button, dialog} from './dom.js';

export const API = '/api/lmn/squid';
export const enc = encodePath;

// One state object; the modules change it and call render().
export const S = {
    who: null,
    loaded: false,
    loadError: null,
    section: 'servers',
    connections: [],
    broken: [],
    runningJobs: [],
    servers: {},
    filter: {server: '', school: ''},
    view: {mode: 'server'},
    groups: [],
    downServers: [],
    schoolList: [],
    detail: null,
    catalogs: {},
    site: null,
    siteError: null,
    settings: null,
    menu: null,           // the open drop-down menu (its key)
    confirm: null,        // {text, positive, negative, resolve, reject, danger}
};

let renderFn = () => {};
export function setRender(fn) {
    renderFn = fn;
}
export function render() {
    renderFn();
}

export function api(method, path, opts) {
    return request(method, API + path, opts);
}

// ------------------------------------------------------------------ errors
const FIELD_HINTS = {
    name: 'Kleinbuchstaben, Ziffern und Bindestriche, höchstens 32 Zeichen.',
    url: 'Muss https://<Adresse>:<Port> sein (http nur für 127.0.0.1).',
    token: 'Das Token hat 16 bis 512 Zeichen ohne Leerzeichen.',
    token_reentry: 'Token erneut eingeben: Adresse oder Zertifikat wurden geändert.',
    fingerprint: 'Ein SHA-256-Fingerprint: 64 Hex-Ziffern, mit oder ohne Doppelpunkte.',
    schools: 'Schulnamen: Buchstaben, Ziffern und Bindestriche, durch Komma getrennt.',
    display_name: 'Höchstens 64 Zeichen.',
    school: 'Buchstaben, Ziffern und Bindestriche, höchstens 31 Zeichen.',
    role: 'Buchstaben, Ziffern und Bindestriche, höchstens 31 Zeichen.',
    ad_group: 'Ein Gruppenname: Buchstaben, Ziffern, Punkt, Bindestrich, Unterstrich, Leerzeichen.',
    internet_group: 'Gruppennamen durch Doppelpunkt getrennt, z. B. internet:one-internet.',
    realm: 'Der Realm in Großbuchstaben, z. B. SCHULE.EXAMPLE.',
    visible_hostname: 'Ein vollständiger Hostname (FQDN), z. B. proxy.schule.example.',
    keytab_secret: 'Ein Dateiname in /etc/linuxmuster-squid/secrets, ohne Schrägstriche.',
    fqdn: 'Ein vollständiger Hostname (FQDN), z. B. proxy.schule.example.',
    http_port: 'Ein Port von 1 bis 65535.',
    school_subnets: 'Netze in CIDR-Form, durch Leerzeichen getrennt, z. B. 10.0.0.0/16.',
    cache_size_mb: 'Eine ganze Zahl in Megabyte.',
    log_retention_days: 'Von 1 bis 3650 Tagen.',
    krb5_clockskew_seconds: 'Von 300 bis 7200 Sekunden.',
    image: 'Ein Image mit :Tag oder @sha256:Digest, oder leer.',
    access_log_enabled: 'Ungültiger Wert.',
    dc_host: 'Adresse oder Hostname des Schulservers.',
    ldap_url: 'ldaps://<Adresse>[:636]',
    base_dn: 'Basis-DN des AD, z. B. DC=schule,DC=example.',
    bind_dn: 'DN eines lesenden Kontos, z. B. CN=global-binduser,OU=Management,OU=GLOBAL,DC=….',
    ldap_fingerprint: 'Erst das Zertifikat holen und bestätigen.',
    timezone: 'Eine Zeitzone wie Europe/Berlin.',
};
export function fieldHint(field) {
    return FIELD_HINTS[field];
}

// One readable sentence for every failure the plugin reports (views.py, client.py).
export function errorText(err) {
    const common = commonErrorText(err);
    if (common) {
        return common;
    }
    const data = (err && err.data) || {};
    if (err && err.status === 403 && !data.error) {
        return 'Zugriff verweigert: nur für globale Administratoren.';
    }
    const kinds = {
        too_old: 'Control Plane zu alt für diese Funktion: erst linuxmuster-squid auf diesem Proxy-Server aktualisieren.',
        unreachable: 'Der Proxy-Server ist nicht erreichbar.',
        timeout: 'Der Proxy-Server hat nicht rechtzeitig geantwortet.',
        fingerprint: 'Das Zertifikat des Proxy-Servers passt nicht zum hinterlegten Fingerprint. Es wurde nichts gesendet.',
        tls: 'TLS-Verbindung fehlgeschlagen.',
        auth: 'Der Proxy-Server hat das Token abgelehnt.',
        allowlist: 'Der Proxy-Server lehnt die Adresse des edulution-Hosts ab (tls_allowed_clients). Die Adresse freigeben, mit der der edulution-Host ankommt: lmnsquid tls enable --allow <Adresse> auf dem Proxy-Host.',
        config: 'Die Verbindungsdatei ist beschädigt:',
        job: 'Der Auftrag konnte nicht gestartet werden.',
        unknown_connection: 'Unbekannte Verbindung.',
        invalid: 'Ungültige Eingabe.',
        precheck: 'Die Vorprüfung ist nicht bestanden, siehe Liste.',
        hostkey: 'Der Host-Key ist nicht (mehr) bestätigt: erneut holen und bestätigen.',
        dc_hostkey: 'Der Host-Key des Schulservers ist nicht (mehr) bestätigt: erneut holen und bestätigen.',
        busy: 'Für dieses Ziel läuft schon ein Auftrag.',
        settings: 'Erst Schulserver und Verzeichnis einrichten (Reiter „Schulserver und Verzeichnis“).',
        dc: 'Der Schulserver ist per SSH nicht nutzbar:',
        dc_auth: 'Anmeldung am Schulserver fehlgeschlagen (Benutzer oder Passwort).',
        dc_unreachable: 'Der Schulserver ist per SSH nicht erreichbar.',
        ldap: 'Das Verzeichnis (AD) ist nicht nutzbar:',
        directory: 'Das Benutzerverzeichnis (AD) konnte nicht gelesen werden; Einzelheiten im Log des Plugin-Containers.',
    };
    const text = kinds[data.error];
    if (['too_old', 'precheck', 'hostkey', 'dc_hostkey', 'busy', 'settings', 'dc_auth'].indexOf(data.error) >= 0) {
        return text;
    }
    if (['config', 'job', 'dc', 'ldap', 'dc_unreachable', 'directory'].indexOf(data.error) >= 0) {
        return text + (data.message ? ' ' + data.message : '');
    }
    let out = text;
    if (!out) {
        const codes = {
            400: 'Fehlerhafte Anfrage.',
            404: 'Auf dem Proxy-Server nicht gefunden.',
            409: 'Konflikt auf dem Proxy-Server.',
            422: 'Ungültige Eingabe.',
        };
        out = codes[data.status || (err && err.status)] || 'Fehler auf dem Proxy-Server.';
    }
    let detail = data.detail;
    if (Array.isArray(detail)) {
        detail = '';  // field errors are shown at their fields
    } else if (detail && typeof detail !== 'string') {
        detail = JSON.stringify(detail);
    }
    if (data.field) {
        return out;
    }
    return out + (detail ? ' ' + detail : (data.message ? ' ' + data.message : ''));
}

export function fail(err) {
    if (!(err instanceof ApiError)) {
        console.warn(err);  // a bug of the page; the toast says so
    }
    toast(err instanceof ApiError ? errorText(err) : 'Interner Fehler der Seite.', 'error');
    render();
}

// API 422 details -> {field: readable message}
export function fieldErrors(err) {
    const errors = {};
    const data = (err && err.data) || {};
    if (data.field) {
        errors[data.field] = (data.code && fieldHint(data.code)) || fieldHint(data.field) || 'Ungültige Eingabe.';
    }
    if (Array.isArray(data.detail)) {
        data.detail.forEach((d) => {
            const loc = d.loc || [];
            const f = loc[loc.length - 1] || '_';
            errors[f] = fieldHint(f) || String(d.msg || '').replace(/^Value error, /, '');
        });
    }
    return errors;
}

export function yesNo(value) {
    if (value === true) {
        return 'ja';
    }
    if (value === false) {
        return 'nein';
    }
    return '–';
}

export function connByName(name) {
    return S.connections.find((c) => c.name === name);
}

export function connLabel(name) {
    const found = connByName(name);
    return found ? found.display_name + ' (' + found.url + ')' : name;
}

// default-school first, then alphabetically
export function schoolOrder(a, b) {
    if (a === b) {
        return 0;
    }
    if (a === 'default-school') {
        return -1;
    }
    if (b === 'default-school') {
        return 1;
    }
    return a < b ? -1 : 1;
}

export function copy(value) {
    return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

// ------------------------------------------------------------------ confirmation box
export function confirmBox(text, positive, opts) {
    const o = opts || {};
    return new Promise((resolve) => {
        S.confirm = {text, positive, negative: o.negative || 'Abbrechen', danger: !!o.danger, resolve};
        render();
    });
}

export function confirmDialog() {
    const c = S.confirm;
    if (!c) {
        return null;
    }
    const close = (ok) => {
        S.confirm = null;
        render();
        c.resolve(ok);
    };
    return dialog('dlg-confirm', 'Bitte bestätigen', h('p', {}, c.text), [
        button('btn-confirm-ok', c.positive, () => close(true), {kind: c.danger ? 'danger' : 'primary'}),
        button('btn-confirm-cancel', c.negative, () => close(false), {kind: 'flat'}),
    ]);
}

// ------------------------------------------------------------------ drop-down menus
// menu(key, toggleButton, items): items = [[test, label, onClick, {danger, title}] | 'divider' | null]
export function menu(key, toggleLabel, items, opts) {
    const o = opts || {};
    const open = S.menu === key;
    return h('div', {class: ['dropdown', o.right === false ? '' : 'dropdown-right']},
        h('button', {type: 'button', class: ['btn', o.kind ? 'btn-' + o.kind : 'btn-default', o.small ? 'btn-sm' : ''],
            test: key, disabled: !!o.disabled, title: o.title || '', attrs: {'aria-haspopup': 'true', 'aria-expanded': open ? 'true' : 'false'},
            on: {click: (e) => {
                e.stopPropagation();
                S.menu = open ? null : key;
                render();
            }}}, toggleLabel, ' ▾'),
        open ? h('ul', {class: 'dropdown-menu', test: key + '-items'},
            items.filter((i) => i !== null && i !== undefined && i !== false).map((i) => {
                if (i === 'divider') {
                    return h('li', {class: 'divider'});
                }
                const [test, label, onClick, extra] = i;
                const x = extra || {};
                return h('li', {}, h('button', {type: 'button', class: ['dropdown-item', x.danger ? 'text-danger' : ''],
                    test, title: x.title || '', on: {click: (e) => {
                        e.stopPropagation();
                        S.menu = null;
                        onClick();
                        render();
                    }}}, label));
            })) : null);
}

document.addEventListener('click', () => {
    if (S.menu) {
        S.menu = null;
        render();
    }
});
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && S.menu) {
        S.menu = null;
        render();
    }
});
