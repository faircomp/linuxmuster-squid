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
import type { Json } from '../lib/api';
import { toast } from '../ui/toast';
import {
  Alert,
  Btn,
  Check,
  Code,
  Field,
  Icon,
  Modal,
  Muted,
  Panel,
  Sel,
  Spinner,
  Tag,
  Tbl,
  Td,
  TextIn,
  Toolbar,
  Tr,
} from '../ui/kit';
import type { TagKind } from '../ui/kit';
import { S, api, copy, enc, errorText, fieldErrors, render } from './core';
import { load, loadServer } from './servers';
import { createInstance } from './forms';

const CREDENTIALS_NOTE = 'Die Zugangsdaten werden nur für diese Aktion verwendet: nie gespeichert, nie protokolliert.';

// ------------------------------------------------------------------ settings
export async function loadSettings() {
  try {
    S.settings = await api('GET', '/settings');
    S.settingsForm = Object.assign(copy(S.settings), { password: '' });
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
    f.cert = await api('POST', '/settings/ldap-cert', { body: { ldap_url: (f.ldap_url || '').trim() } });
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
  const body: Json = {
    dc_host: (f.dc_host || '').trim(),
    ldap_url: (f.ldap_url || '').trim(),
    base_dn: (f.base_dn || '').trim(),
    bind_dn: (f.bind_dn || '').trim(),
    ldap_fingerprint: f.cert && f.certConfirmed ? f.cert.fingerprint : f.ldap_fingerprint || '',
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
    S.settings = await api('PUT', '/settings', { body });
    f.password = '';
    S.settingsForm = Object.assign(copy(S.settings), { password: '', errors: {} });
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
    f.test = await api('POST', '/settings/test', { body: {} });
  } catch (err) {
    f.error = errorText(err);
  }
  f.busy = false;
  render();
}

export function SettingsSection() {
  const f = S.settingsForm;
  if (!f) {
    return (
      <div data-test="section-settings">
        {S.settingsError ? <Alert kind="danger">{S.settingsError}</Alert> : <Spinner />}
      </div>
    );
  }
  const e = f.errors || {};
  return (
    <div data-test="section-settings" className="flex flex-col gap-4">
      <p className="text-sm text-muted-foreground">
        Das Plugin läuft auf dem edulution-Host, nicht auf dem Schulserver. Wer welche Internetnutzung sehen darf, liest
        es aus dem AD (LDAPS, nur lesend). Für Keytab, Vorprüfung und Dienstkonto öffnet es pro Aktion eine SSH-Sitzung
        zum Schulserver; dafür werden hier keine Zugangsdaten gespeichert.
      </p>
      {!f.configured ? (
        <Alert kind="warning">
          Noch nicht eingerichtet: ohne Verzeichnis gibt es keine Internetnutzung, ohne Schulserver keinen Assistenten
          und keine Keytab.
        </Alert>
      ) : null}
      {f.error ? <Alert kind="danger">{f.error}</Alert> : null}
      <Panel>
        <div className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <Field label="Schulserver (Adresse für SSH)" help="Der Samba-AD-DC von linuxmuster.net." error={e.dc_host}>
              <TextIn test="in-set-dchost" obj={f} k="dc_host" placeholder="z. B. 10.0.0.1" />
            </Field>
            <Field label="Zeitzone" help="Für neue Proxy-VMs und die Zeitfenster." error={e.timezone}>
              <TextIn test="in-set-timezone" obj={f} k="timezone" placeholder="Europe/Berlin" />
            </Field>
            <Field label="LDAPS-URL" error={e.ldap_url}>
              <TextIn
                test="in-set-ldapurl"
                obj={f}
                k="ldap_url"
                placeholder="ldaps://10.0.0.1:636"
                onInput={() => {
                  f.cert = null;
                }}
              />
            </Field>
            <Field label="Basis-DN" error={e.base_dn}>
              <TextIn test="in-set-basedn" obj={f} k="base_dn" placeholder="DC=schule,DC=example" />
            </Field>
            <Field label="Bind-DN (nur lesend)" error={e.bind_dn}>
              <TextIn
                test="in-set-binddn"
                obj={f}
                k="bind_dn"
                placeholder="CN=global-binduser,OU=Management,OU=GLOBAL,DC=…"
              />
            </Field>
            <Field
              label="Bind-Passwort"
              help={
                f.password_set
                  ? 'Ein Passwort ist gesetzt. Es wird nie angezeigt.'
                  : 'Wird nur im Plugin-Container gespeichert (0600), nie an den Browser gesendet.'
              }
              error={e.password}
            >
              <TextIn
                test="in-set-password"
                obj={f}
                k="password"
                type="password"
                autoComplete="new-password"
                placeholder={f.password_set ? 'gesetzt – leer lassen, um es zu behalten' : ''}
              />
            </Field>
          </div>
          <Field label="Zertifikat des LDAPS-Servers (SHA-256, gepinnt)" error={e.ldap_fingerprint}>
            <Toolbar>
              <Code test="text-ldap-fingerprint">{f.ldap_fingerprint || '– noch keins –'}</Code>
              <Btn
                test="btn-set-fetch-cert"
                small
                icon="finger"
                disabled={!(f.ldap_url || '').trim() || f.busy}
                onClick={fetchLdapCert}
              >
                Zertifikat holen
              </Btn>
            </Toolbar>
          </Field>
          {f.cert ? (
            <Alert kind="warning">
              <p>
                <strong>Fingerprint vergleichen, bevor er gespeichert wird:</strong>
              </p>
              <p>
                <Code test="text-ldap-cert">{f.cert.fingerprint}</Code>
              </p>
              <p className="text-xs">
                {(f.cert.subject || '') + (f.cert.not_after ? ' · gültig bis ' + f.cert.not_after : '')}
              </p>
              <p className="text-xs">
                Auf dem Schulserver: openssl x509 -in /etc/linuxmuster/ssl/&lt;server&gt;.cert.pem -noout -fingerprint
                -sha256 (bzw. das Zertifikat, das Samba für LDAPS nutzt).
              </p>
              <div className="mt-2 text-foreground">
                <Check
                  test="chk-set-cert-confirm"
                  obj={f}
                  k="certConfirmed"
                  label="Der Fingerprint stimmt mit dem auf dem Schulserver überein"
                />
              </div>
            </Alert>
          ) : null}
          <Toolbar>
            <Btn test="btn-set-save" kind="primary" icon="save" disabled={f.busy} onClick={saveSettings}>
              Speichern
            </Btn>
            <Btn
              test="btn-set-test"
              icon="check"
              disabled={f.busy || !S.settings || !S.settings.configured}
              onClick={testSettings}
            >
              Verbindung zum Verzeichnis testen
            </Btn>
            <Spinner show={!!f.busy} />
          </Toolbar>
          {f.test ? (
            <Alert kind={f.test.ok ? 'success' : 'danger'}>
              {f.test.message || (f.test.ok ? 'Verzeichnis lesbar.' : 'Verzeichnis nicht lesbar.')}
              {f.test.ok
                ? ' Schulen: ' +
                  ((f.test.schools || []).join(', ') || '–') +
                  ' · Benutzer: ' +
                  (f.test.users === undefined ? '–' : f.test.users)
                : ''}
            </Alert>
          ) : null}
        </div>
      </Panel>
    </div>
  );
}

// ------------------------------------------------------------------ DC login block
// One state object per dialog: {hostkey, confirmed, user, password, sudo_password, busy, error}
export function newDc(): Json {
  return { hostkey: null, confirmed: false, user: 'root', password: '', sudo_password: '', busy: false, error: null };
}

export function dcReady(dc: Json): boolean {
  return !!(dc && dc.hostkey && dc.confirmed && dc.user && dc.password);
}

export function dcValue(dc: Json): Json {
  return {
    user: dc.user,
    password: dc.password,
    sudo_password: dc.sudo_password || '',
    fingerprint: dc.hostkey ? dc.hostkey.fingerprint : '',
  };
}

export function dcClear(dc: Json) {
  if (dc) {
    dc.password = '';
    dc.sudo_password = '';
  }
}

// a 409 dc_hostkey: the DC's key must be fetched and confirmed again
export function dcFailed(dc: Json, err: unknown) {
  const e = err as Json;
  if (e && e.data && e.data.error === 'dc_hostkey') {
    dc.hostkey = null;
    dc.confirmed = false;
  }
}

async function dcHostkey(dc: Json) {
  dc.error = null;
  dc.confirmed = false;
  dc.hostkey = null;
  dc.busy = true;
  render();
  try {
    dc.hostkey = await api('POST', '/dc/hostkey', { body: {} });
  } catch (err) {
    dc.error = errorText(err);
  }
  dc.busy = false;
  render();
}

export function DcBlock({ prefix, dc, why }: { prefix: string; dc: Json; why?: string }) {
  return (
    <div data-test={prefix + '-dc'} className="flex flex-col gap-3 rounded-lg border border-foreground/15 p-3">
      <h3 className="flex items-center gap-2 font-bold">
        <Icon name="key" /> Anmeldung am Schulserver (SSH)
      </h3>
      {why ? <p className="text-xs text-muted-foreground">{why}</p> : null}
      {dc.error ? <Alert kind="danger">{dc.error}</Alert> : null}
      <Toolbar>
        <Btn test={prefix + '-dc-hostkey'} icon="finger" disabled={dc.busy} onClick={() => dcHostkey(dc)}>
          Host-Key des Schulservers holen
        </Btn>
        <Spinner show={!!dc.busy} />
        {S.settings && S.settings.dc_host ? <Muted>{'Schulserver: ' + S.settings.dc_host}</Muted> : null}
      </Toolbar>
      {dc.hostkey ? (
        <Alert kind="warning">
          <p>
            <strong>Host-Key vergleichen, bevor es weitergeht:</strong>
          </p>
          <p>
            <Code>{dc.hostkey.keytype || ''}</Code> <Code test={prefix + '-dc-fingerprint'}>{dc.hostkey.fingerprint}</Code>
          </p>
          <p className="text-xs">
            {'Auf der Konsole des Schulservers (' +
              (dc.hostkey.host || '') +
              '): ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub (bzw. die Datei des angezeigten Schlüsseltyps). Nur wenn beide gleich sind, sitzt niemand dazwischen.'}
          </p>
          <div className="mt-2 text-foreground">
            <Check test={prefix + '-dc-confirm'} obj={dc} k="confirmed" label="Der Fingerprint stimmt überein" />
          </div>
        </Alert>
      ) : null}
      <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
        <Field label="SSH-Benutzer (root oder mit sudo)">
          <TextIn test={prefix + '-dc-user'} obj={dc} k="user" />
        </Field>
        <Field label="SSH-Passwort">
          <TextIn test={prefix + '-dc-password'} obj={dc} k="password" type="password" autoComplete="new-password" />
        </Field>
        {dc.user !== 'root' ? (
          <Field label="sudo-Passwort (leer: dasselbe)">
            <TextIn
              test={prefix + '-dc-sudo'}
              obj={dc}
              k="sudo_password"
              type="password"
              autoComplete="new-password"
            />
          </Field>
        ) : (
          <div />
        )}
      </div>
      <p className="text-xs text-muted-foreground">{CREDENTIALS_NOTE}</p>
    </div>
  );
}

// ------------------------------------------------------------------ jobs
let poller: ReturnType<typeof setInterval> | null = null;
function stopPolling() {
  if (poller) {
    clearInterval(poller);
    poller = null;
  }
}

// progress of a background job (setup or keytab), polled every 2 s until it ends
function watchJob(holder: Json, jobId: string, done?: (job: Json) => void) {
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
    const jobs: Json[] = await api('GET', '/jobs');
    S.runningJobs = jobs.filter((j) => j.status === 'running');
  } catch {
    S.runningJobs = [];
  }
  render();
}

export function showJob(jobId: string) {
  S.jobView = { jobId };
  watchJob(S.jobView, jobId, () => {
    loadJobs();
    load();
  });
  render();
}

// 409 "busy" names the job that holds the host: show its progress instead of an error
function attachBusy(holder: Json, err: unknown): boolean {
  const e = err as Json;
  const data = (e && e.data) || {};
  if (e && e.status === 409 && data.error === 'busy' && data.job) {
    holder.error = errorText(err);
    watchJob(holder, data.job);
    return true;
  }
  return false;
}

const STEP: Record<string, [string, TagKind]> = {
  ok: ['erledigt', 'success'],
  warning: ['erledigt, mit Warnungen', 'warning'],
  failed: ['fehlgeschlagen', 'danger'],
  running: ['läuft', 'info'],
  skipped: ['übersprungen', 'default'],
  not_run: ['nicht ausgeführt', 'default'],
  pending: ['wartet', 'default'],
};
function StepLabel({ status }: { status: string }) {
  const s = STEP[status] || [status, 'default'];
  return <Tag kind={s[1]}>{s[0]}</Tag>;
}

function StepsTable({ job, test }: { job: Json; test: string }) {
  return (
    <Tbl test={test}>
      {((job && job.steps) || []).map((step: Json) => (
        <Tr key={step.id} test={test + '-' + step.id}>
          <Td className="w-[32%] font-semibold">{step.label}</Td>
          <Td className="w-[18%]">
            <span className="inline-flex items-center gap-2">
              <StepLabel status={step.status} />
              {step.status === 'running' ? <Spinner /> : null}
            </span>
          </Td>
          <Td>
            {step.detail ? (
              <pre className="max-h-40 overflow-auto whitespace-pre-wrap font-mono text-xs text-muted-foreground">
                {step.detail}
              </pre>
            ) : null}
          </Td>
        </Tr>
      ))}
    </Tbl>
  );
}

function JobDialog() {
  const v = S.jobView;
  if (!v) {
    return null;
  }
  const job = v.job || {};
  const close = () => {
    stopPolling();
    S.jobView = null;
    render();
  };
  return (
    <Modal
      test="dlg-job"
      title={'Auftrag ' + (job.kind || '') + ' ' + (job.target || '')}
      onClose={close}
      size="lg"
      footer={
        <Btn test="btn-job-close" kind="flat" large onClick={close}>
          Schließen
        </Btn>
      }
    >
      {job.error ? <Alert kind="danger">{job.error}</Alert> : null}
      {v.error ? <Alert kind="danger">{v.error}</Alert> : null}
      <StepsTable job={job} test="table-job" />
    </Modal>
  );
}

// ------------------------------------------------------------------ setup assistant
export function openWizard() {
  S.wizard = {
    step: 'input',
    data: { school: (S.site && S.site.schools && S.site.schools[0]) || 'default-school', user: 'root', keytab: true },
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
  const body: Json = { school: w.data.school, fqdn: w.data.fqdn, ip: w.data.ip, name: w.data.name, dc: dcValue(w.dc) };
  try {
    w.precheck = await api('POST', '/setup/precheck', { body });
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
    w.hostkey = await api('POST', '/setup/hostkey', { body: { ip: w.data.ip } });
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
    w.error =
      'Für den Keytab-Schritt das SSH-Passwort des Schulservers erneut eingeben (es wurde nach der Vorprüfung verworfen).';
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
    const data = await api('POST', '/setup/start', { body });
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
      const e = err as Json;
      if (e.data && e.data.precheck) {
        w.precheck = e.data.precheck;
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

function CheckIcon({ status }: { status: string }) {
  if (status === 'ok') {
    return <Icon name="check" className="text-colorSuccess" />;
  }
  if (status === 'error') {
    return <Icon name="x" className="text-colorDangerLight" />;
  }
  return <Icon name="info" className="text-ciDarkBlue" />;
}

function WizardDialog() {
  const w = S.wizard;
  if (!w) {
    return null;
  }
  const d = w.data;
  const job = w.job || {};
  const noSite = !S.site;
  const schools: string[] = (S.site && S.site.schools) || [d.school];
  const canStart =
    !w.busy &&
    w.precheck &&
    w.precheck.ok &&
    w.hostkey &&
    w.confirmed &&
    d.password &&
    (!d.keytab || dcReady(w.dc));
  return (
    <Modal
      test="dlg-wizard"
      title="Neuen Proxy-Server einrichten"
      onClose={closeWizard}
      size="lg"
      footer={
        <>
          <Spinner show={!!w.busy} />
          <Btn test="btn-wiz-close" kind="flat" large onClick={closeWizard}>
            Schließen
          </Btn>
          {w.step !== 'run' ? (
            <Btn test="btn-wiz-start" kind="success" large icon="play" disabled={!canStart} onClick={wizardStart}>
              Einrichtung starten
            </Btn>
          ) : null}
          {job.status === 'ok' ? (
            <Btn test="btn-wiz-new-instance" kind="primary" large icon="plus" onClick={wizardCreateInstance}>
              Neue Proxy-Instanz
            </Btn>
          ) : null}
        </>
      }
    >
      {w.error ? <Alert kind="danger">{w.error}</Alert> : null}
      {w.step !== 'run' ? (
        <>
          {noSite ? (
            <Alert kind="warning">
              {S.siteError || 'Erst Schulserver und Verzeichnis einrichten (Reiter „Schulserver und Verzeichnis“).'}
            </Alert>
          ) : null}
          <p className="text-muted-foreground">
            Aus einer frischen Ubuntu-24.04-VM wird ein verbundener Proxy-Server. Vorher braucht der Proxy eine Zeile in
            der devices.csv mit der Rolle iponly und einen Import (das Plugin ändert die devices.csv nicht); die
            Vorprüfung sagt, was fehlt. Vorprüfung und Keytab laufen per SSH auf dem Schulserver.
          </p>
          <DcBlock prefix="wiz" dc={w.dc} why="Für die Vorprüfung (devices.csv, DNS, Konten) und den Keytab-Schritt." />
          <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
            <Field label="Schule (devices.csv)">
              <Sel
                test="sel-wiz-school"
                obj={d}
                k="school"
                className="w-full"
                options={schools.map((s) => [s, s] as [string, string])}
                onChange={wizardInputChanged}
              />
            </Field>
            <Field label="Hostname (FQDN)">
              <TextIn
                test="in-wiz-fqdn"
                obj={d}
                k="fqdn"
                placeholder="z. B. proxy.schule.example"
                onInput={wizardFqdnChanged}
              />
            </Field>
            <Field label="IP-Adresse">
              <TextIn test="in-wiz-ip" obj={d} k="ip" placeholder="z. B. 10.0.0.5" onInput={wizardInputChanged} />
            </Field>
          </div>
          <Toolbar>
            <Btn
              test="btn-wiz-precheck"
              kind="primary"
              icon="check"
              disabled={w.busy || !d.fqdn || !d.ip || noSite || !dcReady(w.dc)}
              onClick={wizardPrecheck}
            >
              Vorprüfung ausführen
            </Btn>
            <Spinner show={!!w.busy} />
          </Toolbar>
          {w.precheck ? (
            <Tbl test="table-wiz-precheck">
              {(w.precheck.checks || []).map((c: Json) => (
                <Tr key={c.id} test={'precheck-' + c.id}>
                  <Td className="w-8">
                    <CheckIcon status={c.status} />
                  </Td>
                  <Td className={c.status === 'error' ? 'text-colorDangerLight' : ''}>{c.message}</Td>
                </Tr>
              ))}
            </Tbl>
          ) : null}
          {w.precheck && w.precheck.ok ? (
            <>
              <hr className="border-foreground/15" />
              <h3 className="font-bold">Die neue VM</h3>
              <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
                <Field label="SSH-Benutzer (root oder mit sudo)">
                  <TextIn test="in-wiz-user" obj={d} k="user" />
                </Field>
                <Field label="SSH-Passwort">
                  <TextIn test="in-wiz-password" obj={d} k="password" type="password" autoComplete="new-password" />
                </Field>
                {d.user !== 'root' ? (
                  <Field label="sudo-Passwort (leer: dasselbe)">
                    <TextIn
                      test="in-wiz-sudo"
                      obj={d}
                      k="sudo_password"
                      type="password"
                      autoComplete="new-password"
                    />
                  </Field>
                ) : (
                  <div />
                )}
              </div>
              <div className="grid grid-cols-1 items-end gap-3 md:grid-cols-3">
                <Field label="Name der Verbindung">
                  <TextIn
                    test="in-wiz-name"
                    obj={d}
                    k="name"
                    onInput={() => {
                      w.nameTouched = true;
                    }}
                  />
                </Field>
                <Field label="Anzeigename">
                  <TextIn test="in-wiz-display" obj={d} k="display_name" placeholder="z. B. Proxy Schule A" />
                </Field>
                <div className="pb-2">
                  <Check
                    test="chk-wiz-keytab"
                    obj={d}
                    k="keytab"
                    label="Keytab gleich mit erzeugen und übertragen"
                  />
                </div>
              </div>
              <p className="text-muted-foreground">
                Die Passwörter dienen nur dieser Einrichtung: nie gespeichert, nie protokolliert, auf der VM bleibt kein
                Schlüssel zurück. Der TLS-Listener des Proxys lässt danach den edulution-Host (und den Schulserver) als
                Clients zu.
              </p>
              {d.keytab && !dcReady(w.dc) ? (
                <Alert kind="info">Für den Keytab-Schritt oben das SSH-Passwort des Schulservers erneut eingeben.</Alert>
              ) : null}
              <div>
                <Btn test="btn-wiz-hostkey" icon="finger" disabled={w.busy} onClick={wizardHostkey}>
                  SSH-Host-Key holen
                </Btn>
              </div>
              {w.hostkey ? (
                <Alert kind="warning">
                  <p>
                    <strong>Host-Key vergleichen, bevor es weitergeht:</strong>
                  </p>
                  <p>
                    <Code>{w.hostkey.keytype}</Code> <Code test="wiz-vm-fingerprint">{w.hostkey.fingerprint}</Code>
                  </p>
                  <p>
                    Auf der Konsole der VM: ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub (bzw. die Datei des
                    angezeigten Schlüsseltyps). Nur wenn beide gleich sind, sitzt niemand dazwischen.
                  </p>
                  <div className="mt-2 text-foreground">
                    <Check
                      test="chk-wiz-confirm"
                      obj={w}
                      k="confirmed"
                      label="Der Fingerprint ist derselbe wie auf der Konsole der VM"
                    />
                  </div>
                </Alert>
              ) : null}
            </>
          ) : null}
        </>
      ) : (
        <>
          <p className="flex flex-wrap items-center gap-2">
            <strong>{d.fqdn}</strong>
            {' (' + d.ip + ') – '}
            <StepLabel status={job.status === 'failed' ? 'failed' : job.status === 'ok' ? 'ok' : 'running'} />
          </p>
          {job.error ? <Alert kind="danger">{job.error}</Alert> : null}
          {job.status === 'running' || !job.status ? (
            <p className="text-muted-foreground">
              Die Einrichtung läuft im edulution-Plugin-Container; das Schließen dieses Dialogs bricht sie nicht ab.
            </p>
          ) : null}
          <StepsTable job={job} test="table-wiz-steps" />
        </>
      )}
    </Modal>
  );
}

// ------------------------------------------------------------------ keytab of an existing host (D2)
export function openKeytab(conn: Json) {
  S.keytabForm = { conn, fqdn: conn.fqdn || '', dropOld: false, dc: newDc(), errors: {} };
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
  const body: Json = { fqdn: k.fqdn, drop_old_key: !!k.dropOld, dc: dcValue(k.dc) };
  dcClear(k.dc);
  render();
  try {
    const data = await api('POST', '/' + enc(k.conn.name) + '/keytab', { body });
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
      const e = err as Json;
      k.precheck = (e.data && e.data.precheck) || null;
    }
  }
  body.dc = null;
  render();
}

function KeytabDialog() {
  const k = S.keytabForm;
  if (!k) {
    return null;
  }
  return (
    <Modal
      test="dlg-keytab"
      title={'Keytab für ' + k.conn.display_name}
      onClose={closeKeytab}
      size="lg"
      footer={
        <>
          <Spinner show={!!k.busy} />
          <Btn test="btn-keytab-close" kind="flat" large onClick={closeKeytab}>
            Schließen
          </Btn>
          {!k.jobId ? (
            <Btn
              test="btn-keytab-start"
              kind="primary"
              large
              icon="key"
              disabled={k.busy || !k.fqdn || !dcReady(k.dc)}
              onClick={startKeytab}
            >
              Keytab erzeugen und übertragen
            </Btn>
          ) : null}
        </>
      }
    >
      {k.error ? (
        <Alert kind="danger">
          {k.error}
          {k.precheck ? (
            <ul className="ml-5 mt-1 list-disc">
              {(k.precheck.checks || [])
                .filter((c: Json) => c.status === 'error')
                .map((c: Json) => (
                  <li key={c.id}>{c.message}</li>
                ))}
            </ul>
          ) : null}
        </Alert>
      ) : null}
      {!k.jobId ? (
        <>
          <p>
            Legt bei Bedarf das Dienstkonto dieses Hosts auf dem Schulserver an (per SSH), gibt ihm einen neuen
            Zufallsschlüssel (die Schlüsselversion steigt, eine ältere Kopie der Keytab bekommt keine Tickets mehr),
            sendet die Keytab über die gepinnte Verbindung und startet die Instanzen des Hosts nacheinander neu, jede,
            bis sie gesund ist.
          </p>
          <Field label="Hostname (FQDN) des Proxys">
            <TextIn test="in-keytab-fqdn" obj={k} k="fqdn" placeholder="z. B. proxy.schule.example" />
          </Field>
          <Check
            test="chk-keytab-dropold"
            obj={k}
            k="dropOld"
            label="Bisherigen Schlüssel sofort ungültig machen (nach einer Kompromittierung; Clients mit einem Ticket müssen sich neu anmelden)"
          />
          <p className="text-muted-foreground">
            Ohne diese Option enthält die Keytab auch den bisherigen Schlüssel, damit Tickets, die die Clients schon
            haben, bis zu ihrem Ablauf weiter funktionieren.
          </p>
          <DcBlock prefix="keytab" dc={k.dc} why="Das Dienstkonto und die Keytab entstehen auf dem Schulserver." />
        </>
      ) : null}
      <StepsTable job={k.job} test="table-keytab-steps" />
    </Modal>
  );
}

// ------------------------------------------------------------------ remove a connection
export function removeConnection(conn: Json) {
  S.removeConnDialog = { conn, disable: { account: false }, dc: newDc() };
  render();
}

async function confirmRemoveConnection() {
  const d = S.removeConnDialog;
  const body: Json = d.disable.account ? { disable_account: true, dc: dcValue(d.dc) } : {};
  dcClear(d.dc);
  d.busy = true;
  render();
  try {
    const data = await api('DELETE', '/connections/' + enc(d.conn.name), { body });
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

function RemoveConnDialog() {
  const d = S.removeConnDialog;
  if (!d) {
    return null;
  }
  const close = () => {
    dcClear(d.dc);
    S.removeConnDialog = null;
    render();
  };
  return (
    <Modal
      test="dlg-remove-connection"
      title={'Verbindung entfernen ' + d.conn.display_name}
      onClose={close}
      size={d.disable.account ? 'lg' : undefined}
      footer={
        <>
          <Spinner show={!!d.busy} />
          <Btn test="btn-remove-cancel" kind="flat" large onClick={close}>
            Abbrechen
          </Btn>
          <Btn
            test="btn-remove-confirm"
            kind="danger"
            large
            icon="link"
            disabled={d.busy || (d.disable.account && !dcReady(d.dc))}
            onClick={confirmRemoveConnection}
          >
            Verbindung entfernen
          </Btn>
        </>
      }
    >
      {d.error ? <Alert kind="danger">{d.error}</Alert> : null}
      <p>Entfernt die Verbindung aus dieser Liste. Der Proxy-Server und seine Instanzen bleiben unverändert.</p>
      {!d.conn.broken ? (
        <>
          <Check
            test="chk-remove-disable-account"
            obj={d.disable}
            k="account"
            label="Dienstkonto im AD deaktivieren"
          />
          <p className="text-muted-foreground">
            Nur das Konto, das dieses Plugin für den Host angelegt hat (squid-&lt;host&gt;); seine Keytab funktioniert
            danach nicht mehr. Konto und SPN bleiben im AD, bis Sie sie löschen (samba-tool user delete).
          </p>
          {d.disable.account ? (
            <DcBlock prefix="remove" dc={d.dc} why="Das Deaktivieren geschieht auf dem Schulserver." />
          ) : null}
        </>
      ) : null}
    </Modal>
  );
}

export function SetupDialogs() {
  return (
    <>
      <WizardDialog />
      <KeytabDialog />
      <RemoveConnDialog />
      <JobDialog />
    </>
  );
}
