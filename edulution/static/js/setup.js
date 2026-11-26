// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// What needs the school server (the DC): the plugin's settings (DC address, LDAPS directory),
// the setup assistant for a new proxy VM, the keytab button, removing a connection with its
// service account, and the progress of these jobs.
//
// The plugin does not run on the DC. For keytab, precheck and disabling an account it opens an
// SSH session to the DC for this one action: the admin confirms the DC's host key and enters
// the credentials each time; they are never stored or logged and are cleared here after use.

import {h, icon, spinner, dialog, toast, textInput, checkbox, select, field, button, label, alert} from './dom.js';
import {S, api, enc, render, errorText, fail, fieldErrors, copy} from './manage-core.js';
import {load, loadServer, createInstance} from './manage.js';

const CREDENTIALS_NOTE = 'Die Zugangsdaten werden nur für diese Aktion verwendet: nie gespeichert, nie protokolliert.';

// ------------------------------------------------------------------ settings
export async function loadSettings() {
    try {
        S.settings = await api('GET', '/settings');
        S.settingsForm = Object.assign(copy(S.settings), {password: ''});
        S.settingsForm.errors = {};
    } catch (err) {
        S.settings = null;
        S.settingsError = errorText(err);
    }
    render();
}

export async function loadSite() {
    try {
        S.site = await api('GET', '/site');
        S.siteError = null;
    } catch (err) {
        S.site = null;
        S.siteError = errorText(err);
    }
    render();
}

async function fetchLdapCert() {
    const f = S.settingsForm;
    f.cert = null;
    f.certConfirmed = false;
    f.error = null;
    f.busy = true;
    render();
    try {
        f.cert = await api('POST', '/settings/ldap-cert', {body: {ldap_url: (f.ldap_url || '').trim()}});
    } catch (err) {
        f.error = errorText(err);
    }
    f.busy = false;
    render();
}

async function saveSettings() {
    const f = S.settingsForm;
    f.error = null;
    f.errors = {};
    const body = {
        dc_host: (f.dc_host || '').trim(),
        ldap_url: (f.ldap_url || '').trim(),
        base_dn: (f.base_dn || '').trim(),
        bind_dn: (f.bind_dn || '').trim(),
        ldap_fingerprint: f.cert && f.certConfirmed ? f.cert.fingerprint : (f.ldap_fingerprint || ''),
        timezone: (f.timezone || '').trim(),
    };
    if (f.password) {
        body.password = f.password;
    }
    if (f.cert && !f.certConfirmed) {
        f.error = 'Erst den Fingerprint des LDAPS-Zertifikats bestätigen.';
        render();
        return;
    }
    f.busy = true;
    render();
    try {
        S.settings = await api('PUT', '/settings', {body});
        f.password = '';
        S.settingsForm = Object.assign(copy(S.settings), {password: '', errors: {}});
        toast('Einstellungen gespeichert.', 'success');
        loadSite();
    } catch (err) {
        f.password = '';
        f.busy = false;
        f.errors = fieldErrors(err);
        f.error = errorText(err);
    }
    render();
}

async function testSettings() {
    const f = S.settingsForm;
    f.test = null;
    f.error = null;
    f.busy = true;
    render();
    try {
        f.test = await api('POST', '/settings/test', {body: {}});
    } catch (err) {
        f.error = errorText(err);
    }
    f.busy = false;
    render();
}

export function settingsSection() {
    const f = S.settingsForm;
    if (!f) {
        return h('div', {test: 'section-settings'}, S.settingsError ? alert('danger', S.settingsError) : spinner());
    }
    const e = f.errors || {};
    return h('div', {test: 'section-settings'},
        h('p', {class: 'muted'}, 'Das Plugin läuft auf dem edulution-Host, nicht auf dem Schulserver. Wer welche Internetnutzung sehen darf, liest es aus dem AD (LDAPS, nur lesend). Für Keytab, Vorprüfung und Dienstkonto öffnet es pro Aktion eine SSH-Sitzung zum Schulserver; dafür werden hier keine Zugangsdaten gespeichert.'),
        !f.configured ? alert('warning', 'Noch nicht eingerichtet: ohne Verzeichnis gibt es keine Internetnutzung, ohne Schulserver keinen Assistenten und keine Keytab.') : null,
        f.error ? alert('danger', f.error) : null,
        h('div', {class: 'grid grid-2'},
            field('Schulserver (Adresse für SSH)', textInput('in-set-dchost', f, 'dc_host', {placeholder: 'z. B. 10.0.0.1'}), 'Der Samba-AD-DC von linuxmuster.net.', e.dc_host),
            field('Zeitzone', textInput('in-set-timezone', f, 'timezone', {placeholder: 'Europe/Berlin'}), 'Für neue Proxy-VMs und die Zeitfenster.', e.timezone),
            field('LDAPS-URL', textInput('in-set-ldapurl', f, 'ldap_url', {placeholder: 'ldaps://10.0.0.1:636', onInput: () => { f.cert = null; }}), null, e.ldap_url),
            field('Basis-DN', textInput('in-set-basedn', f, 'base_dn', {placeholder: 'DC=schule,DC=example'}), null, e.base_dn),
            field('Bind-DN (nur lesend)', textInput('in-set-binddn', f, 'bind_dn', {placeholder: 'CN=global-binduser,OU=Management,OU=GLOBAL,DC=…'}), null, e.bind_dn),
            field('Bind-Passwort', textInput('in-set-password', f, 'password', {type: 'password', autocomplete: 'new-password',
                placeholder: f.password_set ? 'gesetzt – leer lassen, um es zu behalten' : ''}),
            f.password_set ? 'Ein Passwort ist gesetzt. Es wird nie angezeigt.' : 'Wird nur im Plugin-Container gespeichert (0600), nie an den Browser gesendet.', e.password)),
        field('Zertifikat des LDAPS-Servers (SHA-256, gepinnt)', h('div', {},
            h('code', {class: 'break', test: 'text-ldap-fingerprint'}, f.ldap_fingerprint || '– noch keins –'), ' ',
            button('btn-set-fetch-cert', 'Zertifikat holen', fetchLdapCert, {small: true, icon: 'finger', disabled: !(f.ldap_url || '').trim() || f.busy})),
        null, e.ldap_fingerprint),
        f.cert ? alert('warning',
            h('p', {}, h('strong', {}, 'Fingerprint vergleichen, bevor er gespeichert wird:')),
            h('p', {}, h('code', {class: 'break', test: 'text-ldap-cert'}, f.cert.fingerprint)),
            h('p', {class: 'small'}, (f.cert.subject || '') + (f.cert.not_after ? ' · gültig bis ' + f.cert.not_after : '')),
            h('p', {class: 'small'}, 'Auf dem Schulserver: openssl x509 -in /etc/linuxmuster/ssl/<server>.cert.pem -noout -fingerprint -sha256 (bzw. das Zertifikat, das Samba für LDAPS nutzt).'),
            checkbox('chk-set-cert-confirm', f, 'certConfirmed', 'Der Fingerprint stimmt mit dem auf dem Schulserver überein', render)) : null,
        h('div', {class: 'toolbar'},
            button('btn-set-save', 'Speichern', saveSettings, {kind: 'primary', icon: 'save', disabled: f.busy}),
            button('btn-set-test', 'Verbindung zum Verzeichnis testen', testSettings, {icon: 'check', disabled: f.busy || !S.settings || !S.settings.configured}),
            spinner(!!f.busy)),
        f.test ? alert(f.test.ok ? 'success' : 'danger', f.test.message || (f.test.ok ? 'Verzeichnis lesbar.' : 'Verzeichnis nicht lesbar.'),
            f.test.ok ? ' Schulen: ' + ((f.test.schools || []).join(', ') || '–') + ' · Benutzer: ' + (f.test.users === undefined ? '–' : f.test.users) : '') : null);
}

// ------------------------------------------------------------------ DC login block
// One state object per dialog: {hostkey, confirmed, user, password, sudo_password, busy, error}
export function newDc() {
    return {hostkey: null, confirmed: false, user: 'root', password: '', sudo_password: '', busy: false, error: null};
}

export function dcReady(dc) {
    return !!(dc && dc.hostkey && dc.confirmed && dc.user && dc.password);
}

export function dcValue(dc) {
    return {user: dc.user, password: dc.password, sudo_password: dc.sudo_password || '', fingerprint: dc.hostkey ? dc.hostkey.fingerprint : ''};
}

export function dcClear(dc) {
    if (dc) {
        dc.password = '';
        dc.sudo_password = '';
    }
}

// a 409 dc_hostkey: the DC's key must be fetched and confirmed again
export function dcFailed(dc, err) {
    if (err && err.data && err.data.error === 'dc_hostkey') {
        dc.hostkey = null;
        dc.confirmed = false;
    }
}

async function dcHostkey(dc) {
    dc.error = null;
    dc.confirmed = false;
    dc.hostkey = null;
    dc.busy = true;
    render();
    try {
        dc.hostkey = await api('POST', '/dc/hostkey', {body: {}});
    } catch (err) {
        dc.error = errorText(err);
    }
    dc.busy = false;
    render();
}

export function dcBlock(prefix, dc, why) {
    return h('div', {class: 'dc-block', test: prefix + '-dc'},
        h('h3', {}, icon('key'), ' Anmeldung am Schulserver (SSH)'),
        why ? h('p', {class: 'muted small'}, why) : null,
        dc.error ? alert('danger', dc.error) : null,
        h('div', {class: 'toolbar'},
            button(prefix + '-dc-hostkey', 'Host-Key des Schulservers holen', () => dcHostkey(dc), {icon: 'finger', disabled: dc.busy}),
            spinner(!!dc.busy),
            S.settings && S.settings.dc_host ? h('span', {class: 'muted'}, 'Schulserver: ' + S.settings.dc_host) : null),
        dc.hostkey ? alert('warning',
            h('p', {}, h('strong', {}, 'Host-Key vergleichen, bevor es weitergeht:')),
            h('p', {}, h('code', {}, dc.hostkey.keytype || ''), ' ', h('code', {class: 'break', test: prefix + '-dc-fingerprint'}, dc.hostkey.fingerprint)),
            h('p', {class: 'small'}, 'Auf der Konsole des Schulservers (' + (dc.hostkey.host || '') + '): ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub (bzw. die Datei des angezeigten Schlüsseltyps). Nur wenn beide gleich sind, sitzt niemand dazwischen.'),
            checkbox(prefix + '-dc-confirm', dc, 'confirmed', 'Der Fingerprint stimmt überein', render)) : null,
        h('div', {class: 'grid grid-3'},
            field('SSH-Benutzer (root oder mit sudo)', textInput(prefix + '-dc-user', dc, 'user', {onInput: render})),
            field('SSH-Passwort', textInput(prefix + '-dc-password', dc, 'password', {type: 'password', autocomplete: 'new-password', onInput: render})),
            dc.user !== 'root' ? field('sudo-Passwort (leer: dasselbe)', textInput(prefix + '-dc-sudo', dc, 'sudo_password', {type: 'password', autocomplete: 'new-password'})) : h('div')),
        h('p', {class: 'muted small'}, CREDENTIALS_NOTE));
}

// ------------------------------------------------------------------ jobs
let poller = null;
function stopPolling() {
    if (poller) {
        clearInterval(poller);
        poller = null;
    }
}

// progress of a background job (setup or keytab), polled every 2 s until it ends
function watchJob(holder, jobId, done) {
    stopPolling();
    holder.jobId = jobId;
    const poll = async () => {
        try {
            const job = await api('GET', '/jobs/' + enc(jobId));
            holder.job = job;
            if (job.status !== 'running') {
                stopPolling();
                if (done) {
                    done(job);
                }
            }
        } catch (err) {
            stopPolling();
            holder.error = errorText(err);
        }
        render();
    };
    poll();
    poller = setInterval(poll, 2000);
}

export async function loadJobs() {
    try {
        const jobs = await api('GET', '/jobs');
        S.runningJobs = jobs.filter((j) => j.status === 'running');
    } catch (err) {
        S.runningJobs = [];
    }
    render();
}

export function showJob(jobId) {
    S.jobView = {jobId};
    watchJob(S.jobView, jobId, () => {
        loadJobs();
        load();
    });
    render();
}

// 409 "busy" names the job that holds the host: show its progress instead of an error
function attachBusy(holder, err) {
    const data = (err && err.data) || {};
    if (err && err.status === 409 && data.error === 'busy' && data.job) {
        holder.error = errorText(err);
        watchJob(holder, data.job);
        return true;
    }
    return false;
}

const STEP = {
    ok: ['erledigt', 'success'], warning: ['erledigt, mit Warnungen', 'warning'], failed: ['fehlgeschlagen', 'danger'],
    running: ['läuft', 'info'], skipped: ['übersprungen', 'default'], not_run: ['nicht ausgeführt', 'default'], pending: ['wartet', 'default'],
};
function stepLabel(status) {
    const s = STEP[status] || [status, 'default'];
    return label(s[0], s[1]);
}

function stepsTable(job, test) {
    return h('table', {class: 'table', test}, ((job && job.steps) || []).map((step) => h('tr', {test: test + '-' + step.id},
        h('td', {class: 'w32'}, step.label),
        h('td', {class: 'w18'}, stepLabel(step.status), ' ', step.status === 'running' ? spinner() : null),
        h('td', {}, step.detail ? h('pre', {class: 'step-detail'}, step.detail) : null))));
}

function jobDialog() {
    const v = S.jobView;
    if (!v) {
        return null;
    }
    const job = v.job || {};
    return dialog('dlg-job', 'Auftrag ' + (job.kind || '') + ' ' + (job.target || ''), [
        job.error ? alert('danger', job.error) : null,
        v.error ? alert('danger', v.error) : null,
        stepsTable(job, 'table-job'),
    ], [
        button('btn-job-close', 'Schließen', () => { stopPolling(); S.jobView = null; render(); }, {kind: 'flat'}),
    ], 'lg');
}

// ------------------------------------------------------------------ setup assistant
export function openWizard() {
    S.wizard = {
        step: 'input',
        data: {school: (S.site && S.site.schools && S.site.schools[0]) || 'default-school', user: 'root', keytab: true},
        dc: newDc(),
        errors: {},
    };
    if (!S.site) {
        loadSite();
    }
    render();
}

function closeWizard() {
    stopPolling();
    if (S.wizard) {
        S.wizard.data.password = '';
        S.wizard.data.sudo_password = '';
        dcClear(S.wizard.dc);
    }
    S.wizard = null;
    render();
}

function wizardInputChanged() {
    const w = S.wizard;
    w.precheck = null;
    w.hostkey = null;
    w.confirmed = false;
    render();
}

function wizardFqdnChanged() {
    const w = S.wizard;
    const short = String(w.data.fqdn || '').split('.')[0].toLowerCase();
    if (!w.nameTouched) {
        w.data.name = short;
    }
    wizardInputChanged();
}

async function wizardPrecheck() {
    const w = S.wizard;
    w.error = null;
    w.precheck = null;
    w.hostkey = null;
    w.confirmed = false;
    if (!dcReady(w.dc)) {
        w.error = 'Erst den Host-Key des Schulservers bestätigen und das SSH-Passwort für den Schulserver eingeben.';
        render();
        return;
    }
    w.busy = true;
    render();
    const body = {school: w.data.school, fqdn: w.data.fqdn, ip: w.data.ip, name: w.data.name, dc: dcValue(w.dc)};
    try {
        w.precheck = await api('POST', '/setup/precheck', {body});
    } catch (err) {
        dcFailed(w.dc, err);
        w.error = errorText(err);
    }
    dcClear(w.dc);
    body.dc = null;
    w.busy = false;
    render();
}

async function wizardHostkey() {
    const w = S.wizard;
    w.error = null;
    w.confirmed = false;
    w.busy = true;
    render();
    try {
        w.hostkey = await api('POST', '/setup/hostkey', {body: {ip: w.data.ip}});
    } catch (err) {
        w.error = errorText(err);
    }
    w.busy = false;
    render();
}

async function wizardStart() {
    const w = S.wizard;
    w.error = null;
    if (!w.data.password) {
        w.error = 'Das SSH-Passwort fehlt.';
        render();
        return;
    }
    if (w.data.keytab && !dcReady(w.dc)) {
        w.error = 'Für den Keytab-Schritt das SSH-Passwort des Schulservers erneut eingeben (es wurde nach der Vorprüfung verworfen).';
        render();
        return;
    }
    const body = copy(w.data);
    body.fingerprint = w.hostkey.fingerprint;
    if (dcReady(w.dc)) {
        body.dc = dcValue(w.dc);
    }
    // the passwords leave the browser once, with this request
    w.data.password = '';
    w.data.sudo_password = '';
    dcClear(w.dc);
    w.busy = true;
    render();
    try {
        const data = await api('POST', '/setup/start', {body});
        w.busy = false;
        w.step = 'run';
        watchJob(w, data.job, (job) => {
            if (job.status === 'ok') {
                toast('Der Proxy-Server ist eingerichtet und verbunden.', 'success');
                load();
            }
        });
    } catch (err) {
        w.busy = false;
        if (attachBusy(w, err)) {
            w.step = 'run';
        } else {
            dcFailed(w.dc, err);
            w.error = errorText(err);
            if (err.data && err.data.precheck) {
                w.precheck = err.data.precheck;
            }
        }
    }
    body.password = '';
    body.sudo_password = '';
    render();
}

function wizardCreateInstance() {
    const w = S.wizard;
    const conn = w.job && w.job.result && w.job.result.connection;
    const school = w.data.school;
    closeWizard();
    createInstance(conn, school);
}

function checkIcon(status) {
    if (status === 'ok') {
        return h('span', {class: 'text-success'}, icon('check'));
    }
    if (status === 'error') {
        return h('span', {class: 'text-danger'}, icon('x'));
    }
    return h('span', {class: 'text-info'}, icon('info'));
}

function wizardDialog() {
    const w = S.wizard;
    if (!w) {
        return null;
    }
    const d = w.data;
    const job = w.job || {};
    const noSite = !S.site;
    const schools = (S.site && S.site.schools) || [d.school];
    const body = [w.error ? alert('danger', w.error) : null];
    if (w.step !== 'run') {
        body.push(
            noSite ? alert('warning', S.siteError || 'Erst Schulserver und Verzeichnis einrichten (Reiter „Schulserver und Verzeichnis“).') : null,
            h('p', {class: 'muted'}, 'Aus einer frischen Ubuntu-24.04-VM wird ein verbundener Proxy-Server. Vorher braucht der Proxy eine Zeile in der devices.csv mit der Rolle iponly und einen Import (das Plugin ändert die devices.csv nicht); die Vorprüfung sagt, was fehlt. Vorprüfung und Keytab laufen per SSH auf dem Schulserver.'),
            dcBlock('wiz', w.dc, 'Für die Vorprüfung (devices.csv, DNS, Konten) und den Keytab-Schritt.'),
            h('div', {class: 'grid grid-3'},
                field('Schule (devices.csv)', select('sel-wiz-school', d, 'school', schools.map((s) => [s, s]), wizardInputChanged)),
                field('Hostname (FQDN)', textInput('in-wiz-fqdn', d, 'fqdn', {placeholder: 'z. B. proxy.schule.example', onInput: wizardFqdnChanged})),
                field('IP-Adresse', textInput('in-wiz-ip', d, 'ip', {placeholder: 'z. B. 10.0.0.5', onInput: wizardInputChanged}))),
            h('div', {class: 'toolbar'},
                button('btn-wiz-precheck', 'Vorprüfung ausführen', wizardPrecheck, {kind: 'primary', icon: 'check',
                    disabled: w.busy || !d.fqdn || !d.ip || noSite || !dcReady(w.dc)}),
                spinner(!!w.busy)),
            w.precheck ? h('table', {class: 'table', test: 'table-wiz-precheck'}, (w.precheck.checks || []).map((c) => h('tr', {test: 'precheck-' + c.id},
                h('td', {class: 'w1'}, checkIcon(c.status)),
                h('td', {class: c.status === 'error' ? 'text-danger' : ''}, c.message)))) : null);
        if (w.precheck && w.precheck.ok) {
            body.push(h('hr'),
                h('h3', {}, 'Die neue VM'),
                h('div', {class: 'grid grid-3'},
                    field('SSH-Benutzer (root oder mit sudo)', textInput('in-wiz-user', d, 'user', {onInput: render})),
                    field('SSH-Passwort', textInput('in-wiz-password', d, 'password', {type: 'password', autocomplete: 'new-password', onInput: render})),
                    d.user !== 'root' ? field('sudo-Passwort (leer: dasselbe)', textInput('in-wiz-sudo', d, 'sudo_password', {type: 'password', autocomplete: 'new-password'})) : h('div')),
                h('div', {class: 'grid grid-3'},
                    field('Name der Verbindung', textInput('in-wiz-name', d, 'name', {onInput: () => { w.nameTouched = true; }})),
                    field('Anzeigename', textInput('in-wiz-display', d, 'display_name', {placeholder: 'z. B. Proxy Schule A'})),
                    h('div', {class: 'field field-check'}, checkbox('chk-wiz-keytab', d, 'keytab', 'Keytab gleich mit erzeugen und übertragen', render))),
                h('p', {class: 'muted'}, 'Die Passwörter dienen nur dieser Einrichtung: nie gespeichert, nie protokolliert, auf der VM bleibt kein Schlüssel zurück. Der TLS-Listener des Proxys lässt danach den edulution-Host (und den Schulserver) als Clients zu.'),
                d.keytab && !dcReady(w.dc) ? alert('info', 'Für den Keytab-Schritt oben das SSH-Passwort des Schulservers erneut eingeben.') : null,
                button('btn-wiz-hostkey', 'SSH-Host-Key holen', wizardHostkey, {icon: 'finger', disabled: w.busy}),
                w.hostkey ? alert('warning',
                    h('p', {}, h('strong', {}, 'Host-Key vergleichen, bevor es weitergeht:')),
                    h('p', {}, h('code', {}, w.hostkey.keytype), ' ', h('code', {class: 'break', test: 'wiz-vm-fingerprint'}, w.hostkey.fingerprint)),
                    h('p', {}, 'Auf der Konsole der VM: ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub (bzw. die Datei des angezeigten Schlüsseltyps). Nur wenn beide gleich sind, sitzt niemand dazwischen.'),
                    checkbox('chk-wiz-confirm', w, 'confirmed', 'Der Fingerprint ist derselbe wie auf der Konsole der VM', render)) : null);
        }
    } else {
        const kind = job.status === 'ok' ? 'success' : (job.status === 'failed' ? 'danger' : 'info');
        body.push(
            h('p', {}, h('strong', {}, d.fqdn), ' (' + d.ip + ') – ', stepLabel(job.status === 'failed' ? 'failed' : (job.status === 'ok' ? 'ok' : 'running'))),
            job.error ? alert('danger', job.error) : null,
            job.status === 'running' || !job.status ? h('p', {class: 'muted'}, 'Die Einrichtung läuft im edulution-Plugin-Container; das Schließen dieses Dialogs bricht sie nicht ab.') : null,
            stepsTable(job, 'table-wiz-steps'),
            kind ? null : null);
    }
    const canStart = !w.busy && w.precheck && w.precheck.ok && w.hostkey && w.confirmed && d.password && (!d.keytab || dcReady(w.dc));
    return dialog('dlg-wizard', 'Neuen Proxy-Server einrichten', body, [
        spinner(!!w.busy),
        w.step !== 'run' ? button('btn-wiz-start', 'Einrichtung starten', wizardStart, {kind: 'success', icon: 'play', disabled: !canStart}) : null,
        job.status === 'ok' ? button('btn-wiz-new-instance', 'Neue Proxy-Instanz', wizardCreateInstance, {kind: 'primary', icon: 'plus'}) : null,
        button('btn-wiz-close', 'Schließen', closeWizard, {kind: 'flat'}),
    ], 'lg');
}

// ------------------------------------------------------------------ keytab of an existing host (D2)
export function openKeytab(conn) {
    S.keytabForm = {conn, fqdn: conn.fqdn || '', dropOld: false, dc: newDc(), errors: {}};
    render();
}

function closeKeytab() {
    stopPolling();
    if (S.keytabForm) {
        dcClear(S.keytabForm.dc);
    }
    S.keytabForm = null;
    render();
}

async function startKeytab() {
    const k = S.keytabForm;
    k.error = null;
    k.precheck = null;
    k.busy = true;
    const body = {fqdn: k.fqdn, drop_old_key: !!k.dropOld, dc: dcValue(k.dc)};
    dcClear(k.dc);
    render();
    try {
        const data = await api('POST', '/' + enc(k.conn.name) + '/keytab', {body});
        k.busy = false;
        watchJob(k, data.job, (job) => {
            loadServer(k.conn.name);
            if (job.status === 'ok') {
                toast('Keytab übertragen, Instanzen neu gestartet.', 'success');
            }
        });
    } catch (err) {
        k.busy = false;
        if (!attachBusy(k, err)) {
            dcFailed(k.dc, err);
            k.error = errorText(err);
            k.precheck = (err.data && err.data.precheck) || null;
        }
    }
    body.dc = null;
    render();
}

function keytabDialog() {
    const k = S.keytabForm;
    if (!k) {
        return null;
    }
    return dialog('dlg-keytab', 'Keytab für ' + k.conn.display_name, [
        k.error ? alert('danger', k.error, k.precheck ? h('ul', {}, (k.precheck.checks || []).filter((c) => c.status === 'error').map((c) => h('li', {}, c.message))) : null) : null,
        !k.jobId ? [
            h('p', {}, 'Legt bei Bedarf das Dienstkonto dieses Hosts auf dem Schulserver an (per SSH), gibt ihm einen neuen Zufallsschlüssel (die Schlüsselversion steigt, eine ältere Kopie der Keytab bekommt keine Tickets mehr), sendet die Keytab über die gepinnte Verbindung und startet die Instanzen des Hosts nacheinander neu, jede, bis sie gesund ist.'),
            field('Hostname (FQDN) des Proxys', textInput('in-keytab-fqdn', k, 'fqdn', {placeholder: 'z. B. proxy.schule.example', onInput: render})),
            checkbox('chk-keytab-dropold', k, 'dropOld', 'Bisherigen Schlüssel sofort ungültig machen (nach einer Kompromittierung; Clients mit einem Ticket müssen sich neu anmelden)', render),
            h('p', {class: 'muted'}, 'Ohne diese Option enthält die Keytab auch den bisherigen Schlüssel, damit Tickets, die die Clients schon haben, bis zu ihrem Ablauf weiter funktionieren.'),
            dcBlock('keytab', k.dc, 'Das Dienstkonto und die Keytab entstehen auf dem Schulserver.'),
        ] : null,
        stepsTable(k.job, 'table-keytab-steps'),
    ], [
        spinner(!!k.busy),
        !k.jobId ? button('btn-keytab-start', 'Keytab erzeugen und übertragen', startKeytab, {kind: 'primary', icon: 'key',
            disabled: k.busy || !k.fqdn || !dcReady(k.dc)}) : null,
        button('btn-keytab-close', 'Schließen', closeKeytab, {kind: 'flat'}),
    ], 'lg');
}

// ------------------------------------------------------------------ remove a connection
export function removeConnection(conn) {
    S.removeConnDialog = {conn, disable: {account: false}, dc: newDc()};
    render();
}

async function confirmRemoveConnection() {
    const d = S.removeConnDialog;
    const body = d.disable.account ? {disable_account: true, dc: dcValue(d.dc)} : {};
    dcClear(d.dc);
    d.busy = true;
    render();
    try {
        const data = await api('DELETE', '/connections/' + enc(d.conn.name), {body});
        S.removeConnDialog = null;
        delete S.servers[d.conn.name];
        const account = data && data.account;
        if (account && account.ok) {
            toast(account.message, 'success');
        } else if (account) {
            toast(account.message, 'warning');
        }
        load();
    } catch (err) {
        d.busy = false;
        dcFailed(d.dc, err);
        d.error = errorText(err);
    }
    body.dc = null;
    render();
}

function removeConnDialog() {
    const d = S.removeConnDialog;
    if (!d) {
        return null;
    }
    const close = () => {
        dcClear(d.dc);
        S.removeConnDialog = null;
        render();
    };
    return dialog('dlg-remove-connection', 'Verbindung entfernen ' + d.conn.display_name, [
        d.error ? alert('danger', d.error) : null,
        h('p', {}, 'Entfernt die Verbindung aus dieser Liste. Der Proxy-Server und seine Instanzen bleiben unverändert.'),
        !d.conn.broken ? [
            checkbox('chk-remove-disable-account', d.disable, 'account', 'Dienstkonto im AD deaktivieren', render),
            h('p', {class: 'muted'}, 'Nur das Konto, das dieses Plugin für den Host angelegt hat (squid-<host>); seine Keytab funktioniert danach nicht mehr. Konto und SPN bleiben im AD, bis Sie sie löschen (samba-tool user delete).'),
            d.disable.account ? dcBlock('remove', d.dc, 'Das Deaktivieren geschieht auf dem Schulserver.') : null,
        ] : null,
    ], [
        spinner(!!d.busy),
        button('btn-remove-confirm', 'Verbindung entfernen', confirmRemoveConnection, {kind: 'danger', icon: 'link',
            disabled: d.busy || (d.disable.account && !dcReady(d.dc))}),
        button('btn-remove-cancel', 'Abbrechen', close, {kind: 'flat'}),
    ], d.disable.account ? 'lg' : null);
}

export function dialogs() {
    return [wizardDialog(), keytabDialog(), removeConnDialog(), jobDialog()];
}
