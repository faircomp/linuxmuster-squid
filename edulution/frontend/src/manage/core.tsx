// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// State and helpers shared by the modules of the management page "Squid-Proxy" (global
// administrators). A port of the WebUI plugin's management page
// (webui/lmn_squid/resources/partial/index.html, index.controller.es).
import { ApiError, commonErrorText, encodePath, request } from '../lib/api';
import type { Json, RequestOpts } from '../lib/api';
import { render } from '../lib/store';
import { toast } from '../ui/toast';
import { Btn, Modal } from '../ui/kit';

export { render };
export const API = '/api/lmn/squid';
export const enc = encodePath;

export interface ManageState {
  who: Json;
  fatal: string | null;
  loaded: boolean;
  loadError: string | null;
  section: string;
  connections: Json[];
  broken: Json[];
  runningJobs: Json[];
  servers: Record<string, Json>;
  filter: { server: string; school: string };
  view: { mode: 'server' | 'school' };
  groups: { school: string; rows: { key: string; conn: Json; inst: Json }[] }[];
  downServers: Json[];
  schoolList: string[];
  detail: Json;
  catalogs: Record<string, Json>;
  site: Json;
  siteError: string | null;
  settings: Json;
  settingsForm: Json;
  settingsError: string | null;
  confirm: { text: string; positive: string; negative: string; danger: boolean; resolve: (ok: boolean) => void } | null;
  audit: Json;
  connForm: Json;
  instForm: Json;
  deleteDialog: Json;
  enableDialog: Json;
  disableDialog: Json;
  bulk: Json;
  filterOverview: Json;
  own: Json;
  wizard: Json;
  keytabForm: Json;
  removeConnDialog: Json;
  jobView: Json;
}

// One state object; the modules change it and call render().
export const S: ManageState = {
  who: null,
  fatal: null,
  loaded: false,
  loadError: null,
  section: 'servers',
  connections: [],
  broken: [],
  runningJobs: [],
  servers: {},
  filter: { server: '', school: '' },
  view: { mode: 'server' },
  groups: [],
  downServers: [],
  schoolList: [],
  detail: null,
  catalogs: {},
  site: null,
  siteError: null,
  settings: null,
  settingsForm: null,
  settingsError: null,
  confirm: null,
  audit: { conn: '', days: 7, actor: '', action: '', offset: 0, entries: [], total: 0, loaded: false },
  connForm: null,
  instForm: null,
  deleteDialog: null,
  enableDialog: null,
  disableDialog: null,
  bulk: null,
  filterOverview: null,
  own: null,
  wizard: null,
  keytabForm: null,
  removeConnDialog: null,
  jobView: null,
};

export function api(method: string, path: string, opts?: RequestOpts): Promise<Json> {
  return request(method, API + path, opts);
}

// ------------------------------------------------------------------ errors
const FIELD_HINTS: Record<string, string> = {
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
export function fieldHint(field: string): string | undefined {
  return FIELD_HINTS[field];
}

// One readable sentence for every failure the plugin reports (views.py, client.py).
export function errorText(err: unknown): string {
  const common = commonErrorText(err);
  if (common) {
    return common;
  }
  const e = err as ApiError | null;
  const data = (e && e.data) || {};
  if (e && e.status === 403 && !data.error) {
    return 'Zugriff verweigert: nur für globale Administratoren.';
  }
  const kinds: Record<string, string> = {
    too_old: 'Control Plane zu alt für diese Funktion: erst linuxmuster-squid auf diesem Proxy-Server aktualisieren.',
    unreachable: 'Der Proxy-Server ist nicht erreichbar.',
    timeout: 'Der Proxy-Server hat nicht rechtzeitig geantwortet.',
    fingerprint: 'Das Zertifikat des Proxy-Servers passt nicht zum hinterlegten Fingerprint. Es wurde nichts gesendet.',
    tls: 'TLS-Verbindung fehlgeschlagen.',
    auth: 'Der Proxy-Server hat das Token abgelehnt.',
    allowlist:
      'Der Proxy-Server lehnt die Adresse des edulution-Hosts ab (tls_allowed_clients). Die Adresse freigeben, mit der der edulution-Host ankommt: lmnsquid tls enable --allow <Adresse> auf dem Proxy-Host.',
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
    directory:
      'Das Benutzerverzeichnis (AD) konnte nicht gelesen werden; Einzelheiten im Log des Plugin-Containers.',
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
    const codes: Record<number, string> = {
      400: 'Fehlerhafte Anfrage.',
      404: 'Auf dem Proxy-Server nicht gefunden.',
      409: 'Konflikt auf dem Proxy-Server.',
      422: 'Ungültige Eingabe.',
    };
    out = codes[data.status || (e && e.status)] || 'Fehler auf dem Proxy-Server.';
  }
  let detail = data.detail;
  if (Array.isArray(detail)) {
    detail = ''; // field errors are shown at their fields
  } else if (detail && typeof detail !== 'string') {
    detail = JSON.stringify(detail);
  }
  if (data.field) {
    return out;
  }
  return out + (detail ? ' ' + detail : data.message ? ' ' + data.message : '');
}

export function fail(err: unknown): void {
  if (!(err instanceof ApiError)) {
    console.warn(err); // a bug of the page; the toast says so
  }
  toast(err instanceof ApiError ? errorText(err) : 'Interner Fehler der Seite.', 'error');
  render();
}

// API 422 details -> {field: readable message}
export function fieldErrors(err: unknown): Record<string, string> {
  const errors: Record<string, string> = {};
  const data = ((err as ApiError | null) && (err as ApiError).data) || {};
  if (data.field) {
    errors[data.field] = (data.code && fieldHint(data.code)) || fieldHint(data.field) || 'Ungültige Eingabe.';
  }
  if (Array.isArray(data.detail)) {
    data.detail.forEach((d: Json) => {
      const loc = d.loc || [];
      const f = loc[loc.length - 1] || '_';
      errors[f] = fieldHint(f) || String(d.msg || '').replace(/^Value error, /, '');
    });
  }
  return errors;
}

export function yesNo(value: unknown): string {
  if (value === true) {
    return 'ja';
  }
  if (value === false) {
    return 'nein';
  }
  return '–';
}

export function connByName(name: string): Json {
  return S.connections.find((c) => c.name === name);
}

export function connLabel(name: string): string {
  const found = connByName(name);
  return found ? found.display_name + ' (' + found.url + ')' : name;
}

// default-school first, then alphabetically
export function schoolOrder(a: string, b: string): number {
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

export function copy<T>(value: T): T {
  return value === undefined ? value : JSON.parse(JSON.stringify(value));
}

// ------------------------------------------------------------------ confirmation box
export function confirmBox(text: string, positive: string, opts?: { negative?: string; danger?: boolean }): Promise<boolean> {
  const o = opts || {};
  return new Promise((resolve) => {
    S.confirm = { text, positive, negative: o.negative || 'Abbrechen', danger: !!o.danger, resolve };
    render();
  });
}

export function ConfirmDialog() {
  const c = S.confirm;
  if (!c) {
    return null;
  }
  const close = (ok: boolean) => {
    S.confirm = null;
    render();
    c.resolve(ok);
  };
  return (
    <Modal
      test="dlg-confirm"
      title="Bitte bestätigen"
      onClose={() => close(false)}
      footer={
        <>
          <Btn test="btn-confirm-cancel" kind="flat" large onClick={() => close(false)}>
            {c.negative}
          </Btn>
          <Btn test="btn-confirm-ok" kind={c.danger ? 'danger' : 'primary'} large onClick={() => close(true)}>
            {c.positive}
          </Btn>
        </>
      }
    >
      <p>{c.text}</p>
    </Modal>
  );
}
