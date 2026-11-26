// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// The dialogs that edit the list: a connection (proxy server), an instance, deleting one.
import type { Json } from '../lib/api';
import { toast } from '../ui/toast';
import { Alert, Btn, Check, Code, Field, Modal, Muted, Sel, Spinner, TextIn } from '../ui/kit';
import {
  S,
  api,
  connByName,
  connLabel,
  copy,
  enc,
  errorText,
  fail,
  fieldErrors,
  fieldHint,
  render,
} from './core';
import { load, loadServer, setRoute } from './servers';

const NAME_FIELDS = ['school', 'role'];
const TEXT_FIELDS = ['ad_group', 'internet_group', 'realm', 'visible_hostname', 'school_subnets', 'keytab_secret', 'image'];
const NUMBER_FIELDS = ['http_port', 'cache_size_mb', 'log_retention_days', 'krb5_clockskew_seconds'];
// Same rules as webui/lmn_squid/connections.py, checked here first for a readable message.
const CONN_NAME_RE = /^[a-z0-9][a-z0-9-]{0,31}$/;
const TOKEN_RE = /^[\x21-\x7e]{16,512}$/;
const FINGERPRINT_RE = /^[0-9a-f]{64}$/;

// ------------------------------------------------------------------ connections
export function addConnection() {
  S.connForm = { mode: 'add', data: { schools: '' }, errors: {} };
  render();
}

export function editConnection(conn: Json) {
  const data = copy(conn);
  data.schools = (conn.schools || []).join(', ');
  data.token = '';
  S.connForm = { mode: 'edit', data, errors: {}, original: { url: conn.url, fingerprint: conn.fingerprint } };
  render();
}

function checkConnection(form: Json): Record<string, string> {
  const errors: Record<string, string> = {};
  const d = form.data;
  if (form.mode === 'add' && !CONN_NAME_RE.test(d.name || '')) {
    errors.name = fieldHint('name')!;
  }
  const url = (d.url || '').trim();
  if (!/^https:\/\/[^/?#@]+\/?$/.test(url) && !/^http:\/\/(127\.[0-9.]+|localhost|\[::1\])(:[0-9]+)?\/?$/.test(url)) {
    errors.url = fieldHint('url')!;
  }
  const token = d.token || '';
  const fp = (d.fingerprint || '').replace(/[\s:]/g, '').toLowerCase();
  if ((form.mode === 'add' || token) && !TOKEN_RE.test(token)) {
    errors.token = fieldHint('token')!;
  } else if (
    form.mode === 'edit' &&
    !token &&
    form.original &&
    (url.replace(/\/$/, '') !== form.original.url || fp !== form.original.fingerprint)
  ) {
    errors.token = fieldHint('token_reentry')!; // the stored token goes only to its server
  }
  if (fp && !FINGERPRINT_RE.test(fp)) {
    errors.fingerprint = fieldHint('fingerprint')!;
  }
  if ((d.display_name || '').length > 64) {
    errors.display_name = fieldHint('display_name')!;
  }
  return errors;
}

async function saveConnection() {
  const form = S.connForm;
  form.error = null;
  form.errors = checkConnection(form);
  if (Object.keys(form.errors).length) {
    form.error = 'Bitte die markierten Felder korrigieren.';
    render();
    return;
  }
  const body = {
    name: form.data.name,
    display_name: form.data.display_name,
    url: (form.data.url || '').trim(),
    token: form.data.token || '',
    fingerprint: form.data.fingerprint || '',
    schools: form.data.schools || '',
    fqdn: (form.data.fqdn || '').trim(),
  };
  form.busy = true;
  render();
  try {
    if (form.mode === 'add') {
      await api('POST', '/connections', { body });
    } else {
      await api('PUT', '/connections/' + enc(form.data.name), { body });
    }
    form.data.token = '';
    toast('Verbindung gespeichert.', 'success');
    S.connForm = null;
    load();
  } catch (err) {
    form.busy = false;
    form.errors = fieldErrors(err);
    form.error = errorText(err);
    render();
  }
}

function Fixed({ value }: { value: string }) {
  return (
    <p className="py-2">
      <strong>{value}</strong> <Muted>(nicht änderbar)</Muted>
    </p>
  );
}

export function ConnFormDialog() {
  const form = S.connForm;
  if (!form) {
    return null;
  }
  const d = form.data;
  const e = form.errors || {};
  const close = () => {
    S.connForm = null;
    render();
  };
  return (
    <Modal
      test="dlg-connection"
      title={form.mode === 'add' ? 'Proxy-Server hinzufügen' : 'Proxy-Server bearbeiten'}
      onClose={close}
      footer={
        <>
          <Spinner show={!!form.busy} />
          <Btn test="btn-conn-cancel" kind="flat" large onClick={close}>
            Abbrechen
          </Btn>
          <Btn test="btn-conn-save" kind="primary" large disabled={form.busy} onClick={saveConnection}>
            Speichern
          </Btn>
        </>
      }
    >
      {form.error ? <Alert kind="danger">{form.error}</Alert> : null}
      <Field
        label="Name (Kennung)"
        help="Kleinbuchstaben, Ziffern und Bindestriche, höchstens 32 Zeichen."
        error={e.name}
      >
        {form.mode === 'edit' ? (
          <Fixed value={d.name} />
        ) : (
          <TextIn test="in-conn-name" obj={d} k="name" placeholder="z. B. schule-a" />
        )}
      </Field>
      <Field label="Anzeigename" error={e.display_name}>
        <TextIn test="in-conn-display" obj={d} k="display_name" placeholder="z. B. Proxy Schule A" />
      </Field>
      <Field
        label="API-URL"
        help="https:// mit Adresse und Port des TLS-Listeners (tls_bind_host, tls_bind_port)."
        error={e.url}
      >
        <TextIn test="in-conn-url" obj={d} k="url" placeholder="z. B. https://10.0.0.5:8443" />
      </Field>
      <Field
        label="API-Token"
        help={
          form.mode === 'edit' && d.token_set
            ? 'Ein Token ist gesetzt. Leer lassen, um es zu behalten.'
            : form.mode === 'add'
              ? 'api_token aus /etc/linuxmuster-squid/config.yml auf dem Proxy-Host.'
              : null
        }
        error={e.token}
      >
        <TextIn test="in-conn-token" obj={d} k="token" type="password" autoComplete="new-password" />
      </Field>
      <Field
        label="Zertifikats-Fingerprint (SHA-256)"
        help='Ausgabe von "lmnsquid tls fingerprint" auf dem Proxy-Host. Leer: das Zertifikat muss von den System-CAs vertraut werden.'
        error={e.fingerprint}
      >
        <TextIn test="in-conn-fingerprint" obj={d} k="fingerprint" placeholder="z. B. AB:CD:EF:..." />
      </Field>
      <Field label="Schulen (optional, nur zum Filtern)" error={e.schools}>
        <TextIn test="in-conn-schools" obj={d} k="schools" placeholder="z. B. default-school, one" />
      </Field>
      <Field
        label="Hostname (FQDN) des Proxys"
        help="Optional: Keytab, neue Instanzen und das Deaktivieren des Dienstkontos verwenden ihn."
        error={e.fqdn}
      >
        <TextIn test="in-conn-fqdn" obj={d} k="fqdn" placeholder="z. B. proxy.schule.example" />
      </Field>
    </Modal>
  );
}

// ------------------------------------------------------------------ instances
async function withSchema(connName: string): Promise<Json> {
  try {
    const data = await api('GET', '/' + enc(connName) + '/schema');
    return (data && data.instance) || null;
  } catch (err) {
    fail(err);
    return null;
  }
}

function schemaDefault(form: Json, f: string): Json {
  const schema = form && form.schema;
  const prop = schema && schema.properties && schema.properties[f];
  return prop ? prop.default : undefined;
}

// Create asks for the server unless it is clear: given, the server filter, the only
// connection, or from a school panel the one connection tagged with that school.
export function createInstance(connName?: string | null, school?: string) {
  let target = connName || S.filter.server || '';
  if (!target && school) {
    const tagged = S.connections.filter((c) => (c.schools || []).indexOf(school) >= 0);
    target = tagged.length === 1 ? tagged[0].name : '';
  }
  if (!target && S.connections.length === 1) {
    target = S.connections[0].name;
  }
  const data: Json = { access_log_enabled: true };
  if (school) {
    data.school = school;
  }
  S.instForm = { mode: 'create', conn: target, data, errors: {} };
  if (target) {
    changeTarget();
  }
  render();
}

// The real defaults of the API as values (port, cache, retention, clock skew).
async function changeTarget() {
  const form = S.instForm;
  form.errors = {};
  if (!form.conn) {
    render();
    return;
  }
  const conn = connByName(form.conn);
  if (form.mode === 'create' && conn && conn.fqdn) {
    form.data.visible_hostname = form.data.visible_hostname || conn.fqdn;
    form.data.keytab_secret = form.data.keytab_secret || 'proxy.keytab';
  }
  if (form.mode === 'create' && S.site && S.site.realm) {
    form.data.realm = form.data.realm || S.site.realm;
  }
  render();
  const schema = await withSchema(form.conn);
  form.schema = schema;
  NUMBER_FIELDS.forEach((f) => {
    const def = schemaDefault(form, f);
    const v = form.data[f];
    if ((v === undefined || v === null || v === '') && typeof def === 'number') {
      form.data[f] = def;
    }
  });
  render();
}

export async function editInstance(conn: Json, inst: Json) {
  const data = copy(inst);
  delete data.state;
  delete data.busy;
  delete data.activity;
  S.instForm = { mode: 'edit', conn: conn.name, data, original: copy(data), errors: {} };
  render();
  const schema = await withSchema(conn.name);
  if (S.instForm) {
    S.instForm.schema = schema;
  }
  render();
}

function instanceBody(form: Json): Json {
  const body: Json = {};
  const fields = (form.mode === 'create' ? NAME_FIELDS : []).concat(TEXT_FIELDS);
  fields.forEach((f) => {
    let v = form.data[f];
    v = v === undefined || v === null ? '' : String(v).trim();
    if (form.mode === 'create') {
      if (v !== '') {
        body[f] = v;
      }
    } else if (v !== (form.original[f] === null || form.original[f] === undefined ? '' : String(form.original[f]))) {
      body[f] = v === '' ? null : v; // an emptied optional field is cleared by the API
    }
  });
  NUMBER_FIELDS.forEach((f) => {
    const v = form.data[f];
    if (v === undefined || v === null || v === '') {
      return;
    }
    const n = parseInt(v, 10);
    const value = isNaN(n) ? v : n;
    if (form.mode === 'create' || value !== form.original[f]) {
      body[f] = value;
    }
  });
  if (form.mode === 'create' || form.data.access_log_enabled !== form.original.access_log_enabled) {
    body.access_log_enabled = !!form.data.access_log_enabled;
  }
  return body;
}

function finishInstanceForm(conn: string, warning: string | null) {
  S.instForm = null;
  loadServer(conn);
  toast(warning || 'Instanz gespeichert.', warning ? 'warning' : 'success');
}

// The control plane stores a definition before it starts the container: a create or edit can
// fail AFTER it was saved. Then the dialog closes and says so.
async function storedAnyway(form: Json, body: Json, err: unknown): Promise<string | null> {
  const reason = errorText(err);
  if (form.mode === 'create') {
    const name = body.school + '-' + body.role;
    const instances = await loadServer(form.conn);
    return (instances || []).some((i: Json) => i.name === name)
      ? 'Instanz gespeichert, aber ihr Container läuft nicht: ' + reason
      : null;
  }
  try {
    const stored = await api('GET', '/' + enc(form.conn) + '/instances/' + enc(form.data.name));
    const same = Object.keys(body).every(
      (k) =>
        String(stored[k] === null || stored[k] === undefined ? '' : stored[k]) ===
        String(body[k] === null || body[k] === undefined ? '' : body[k]),
    );
    return same ? 'Änderung gespeichert, aber der Container läuft nicht: ' + reason : null;
  } catch {
    return null;
  }
}

async function saveInstance() {
  const form = S.instForm;
  form.error = null;
  form.errors = {};
  if (form.mode === 'create' && !form.conn) {
    form.errors._conn = 'Bitte zuerst den Proxy-Server auswählen.';
    form.error = 'Bitte die markierten Felder korrigieren.';
    render();
    return;
  }
  const body = instanceBody(form);
  const base = '/' + enc(form.conn) + '/instances';
  if (form.mode === 'edit' && Object.keys(body).length === 0) {
    S.instForm = null;
    render();
    return;
  }
  form.busy = true;
  render();
  try {
    if (form.mode === 'create') {
      await api('POST', base, { body });
    } else {
      await api('PATCH', base + '/' + enc(form.data.name), { body });
    }
    finishInstanceForm(form.conn, null);
  } catch (err) {
    const status = (err as { status?: number }).status;
    if (status === 422 || status === 400) {
      form.busy = false;
      form.errors = fieldErrors(err);
      form.error =
        errorText(err) + (Object.keys(form.errors).length ? ' Bitte die markierten Felder korrigieren.' : '');
      render();
      return;
    }
    const warning = await storedAnyway(form, body, err);
    if (warning) {
      finishInstanceForm(form.conn, warning);
    } else {
      form.busy = false;
      form.error = errorText(err);
      render();
    }
  }
}

export function InstFormDialog() {
  const form = S.instForm;
  if (!form) {
    return null;
  }
  const d = form.data;
  const e = form.errors || {};
  const locked = form.mode === 'create' && !form.conn;
  const num = (test: string, key: string) => <TextIn test={test} obj={d} k={key} type="number" disabled={locked} />;
  const txt = (test: string, key: string, ph: string) => (
    <TextIn test={test} obj={d} k={key} placeholder={ph} disabled={locked} />
  );
  const close = () => {
    S.instForm = null;
    render();
  };
  const image = schemaDefault(form, 'image') || '–';
  return (
    <Modal
      test="dlg-instance"
      title={form.mode === 'create' ? 'Neue Proxy-Instanz' : 'Instanz bearbeiten ' + d.name}
      onClose={close}
      size="lg"
      footer={
        <>
          <Spinner show={!!form.busy} />
          <Btn test="btn-inst-cancel" kind="flat" large onClick={close}>
            Abbrechen
          </Btn>
          {form.mode === 'edit' ? (
            <Btn test="btn-inst-save" kind="primary" large disabled={form.busy} onClick={saveInstance}>
              Speichern
            </Btn>
          ) : (
            <Btn
              test="btn-inst-create"
              kind="success"
              large
              icon="plus"
              disabled={form.busy || !form.conn}
              onClick={saveInstance}
            >
              Instanz anlegen
            </Btn>
          )}
        </>
      }
    >
      {form.error ? <Alert kind="danger">{form.error}</Alert> : null}
      <Field label="Proxy-Server" error={e._conn}>
        {form.mode === 'edit' ? (
          <Fixed value={connLabel(form.conn)} />
        ) : (
          <Sel
            test="sel-inst-conn"
            obj={form}
            k="conn"
            className="w-full"
            options={([['', '-- Proxy-Server auswählen --']] as [string, string][]).concat(
              S.connections.map((c) => [c.name, c.display_name + ' (' + c.url + ')'] as [string, string]),
            )}
            onChange={() => changeTarget()}
          />
        )}
      </Field>
      {locked ? (
        <Alert kind="info">
          Bitte zuerst den Proxy-Server auswählen; dann werden seine Standardwerte (Port, Cache, Log-Aufbewahrung,
          Zeitabweichung) eingetragen.
        </Alert>
      ) : null}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <Field label="Schule" error={e.school}>
          {form.mode === 'edit' ? <Fixed value={d.school} /> : txt('in-inst-school', 'school', 'z. B. default-school')}
        </Field>
        <Field label="Rolle" error={e.role}>
          {form.mode === 'edit' ? <Fixed value={d.role} /> : txt('in-inst-role', 'role', 'z. B. teachers')}
        </Field>
        <Field label="AD-Gruppe" error={e.ad_group}>
          {txt('in-inst-adgroup', 'ad_group', 'z. B. role-teacher')}
        </Field>
        <Field label="Internet-Gruppe(n), durch Doppelpunkt getrennt (optional)" error={e.internet_group}>
          {txt('in-inst-internet', 'internet_group', 'z. B. internet:one-internet')}
        </Field>
        <Field label="Kerberos-Realm" error={e.realm}>
          {txt('in-inst-realm', 'realm', 'z. B. SCHULE.EXAMPLE')}
        </Field>
        <Field label="Proxy-Hostname (FQDN des SPN)" error={e.visible_hostname}>
          {txt('in-inst-hostname', 'visible_hostname', 'z. B. proxy.schule.example')}
        </Field>
        <Field label="Keytab-Dateiname" error={e.keytab_secret}>
          {txt('in-inst-keytab', 'keytab_secret', 'z. B. proxy.keytab')}
        </Field>
        <Field label="Proxy-Port" error={e.http_port}>
          {num('in-inst-port', 'http_port')}
        </Field>
      </div>
      <Field
        label="Client-Netze (CIDR, durch Leerzeichen getrennt)"
        help="Die Netze dieser Schule. Leer: jede Adresse, die den Proxy-Port erreicht (0.0.0.0/0)."
        error={e.school_subnets}
      >
        {txt('in-inst-subnets', 'school_subnets', 'z. B. 10.0.0.0/16 10.1.0.0/16')}
      </Field>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <Field label="Cache-Größe (MB)" error={e.cache_size_mb}>
          {num('in-inst-cache', 'cache_size_mb')}
        </Field>
        <Field label="Log-Aufbewahrung (Tage)" error={e.log_retention_days}>
          {num('in-inst-logdays', 'log_retention_days')}
        </Field>
        <Field label="Kerberos-Zeitabweichung (s)" error={e.krb5_clockskew_seconds}>
          {num('in-inst-skew', 'krb5_clockskew_seconds')}
        </Field>
      </div>
      <Field
        label="Proxy-Image (optional)"
        help={
          e.image ? null : (
            <span>
              Leer: das gepflegte Image dieses Release: <Code>{image}</Code>
            </span>
          )
        }
        error={e.image}
      >
        {txt('in-inst-image', 'image', '')}
      </Field>
      <Check
        test="chk-inst-accesslog"
        obj={d}
        k="access_log_enabled"
        label="Zugriffslog (personenbezogene Daten, Aufbewahrung siehe oben)"
        disabled={locked}
      />
    </Modal>
  );
}

export function deleteInstance(conn: Json, inst: Json) {
  S.deleteDialog = { conn, inst, keep: { logs: false } };
  render();
}

async function confirmDelete() {
  const d = S.deleteDialog;
  S.deleteDialog = null;
  render();
  try {
    await api('DELETE', '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name), {
      query: { keep_logs: d.keep.logs ? 'true' : 'false' },
    });
    toast('Instanz gelöscht.', 'success');
    if (S.detail && S.detail.inst.name === d.inst.name && S.detail.conn.name === d.conn.name) {
      S.detail = null;
      setRoute({});
    }
  } catch (err) {
    fail(err);
  }
  loadServer(d.conn.name);
}

export function DeleteDialog() {
  const d = S.deleteDialog;
  if (!d) {
    return null;
  }
  const close = () => {
    S.deleteDialog = null;
    render();
  };
  return (
    <Modal
      test="dlg-delete-instance"
      title={'Instanz löschen ' + d.inst.name + ' (' + d.conn.display_name + ')'}
      onClose={close}
      footer={
        <>
          <Btn test="btn-delete-cancel" kind="flat" large onClick={close}>
            Abbrechen
          </Btn>
          <Btn test="btn-delete-confirm" kind="danger" large icon="trash" onClick={confirmDelete}>
            Instanz löschen
          </Btn>
        </>
      }
    >
      <p>Entfernt den Container, seinen Cache, seine Listen und seine Definition.</p>
      <Check test="chk-delete-keeplogs" obj={d.keep} k="logs" label="Zugriffslogs behalten" />
    </Modal>
  );
}
