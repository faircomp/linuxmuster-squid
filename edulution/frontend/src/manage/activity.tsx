// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Internet use in the management page: switching it on and off per instance (with the privacy
// notice), the retention, and the audit log of every look at the data.
import type { Json } from '../lib/api';
import * as F from '../lib/fmt';
import { toast } from '../ui/toast';
import {
  Alert,
  Btn,
  Check,
  Code,
  Field,
  Modal,
  Muted,
  Panel,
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
import { S, api, enc, errorText, render } from './core';

// ------------------------------------------------------------------ internet use per server
export async function loadActivity(name: string) {
  const server = S.servers[name] || {};
  S.servers[name] = server;
  try {
    const data = await api('GET', '/' + enc(name) + '/activity');
    const byName: Record<string, Json> = {};
    (data.instances || []).forEach((a: Json) => {
      a.newRetention = a.retention_days;
      byName[a.name] = a;
    });
    server.activity = data;
    server.activityError = null;
    (server.instances || []).forEach((inst: Json) => {
      inst.activity = byName[inst.name] || null;
    });
    if (S.detail && S.detail.conn.name === name) {
      S.detail.activity = byName[S.detail.inst.name] || null;
      S.detail.activityTz = data.timezone;
    }
  } catch (err) {
    server.activity = null;
    server.activityError = errorText(err);
  }
  render();
}

function activityError(err: unknown): string {
  const detail = ((err as Json) && (err as Json).data && (err as Json).data.detail) || {};
  if (detail.code === 'ack_missing') {
    return 'Bitte zuerst den Datenschutz-Hinweis bestätigen.';
  }
  if (detail.code === 'apply_failed') {
    let why = detail.message || '';
    if (why.indexOf('KeytabMissing') >= 0) {
      why = 'Die Keytab der Instanz fehlt (mit dem Keytab-Knopf des Servers erzeugen).';
    } else if (why.indexOf('did not become healthy') >= 0) {
      why = 'Der neue Container wurde nicht gesund; der bisherige läuft weiter.';
    }
    return 'Die Internetnutzung wurde nicht geändert; die Instanz läuft wie vorher. ' + why;
  }
  return errorText(err);
}

function putActivity(conn: Json, a: Json, body: Json) {
  return api('PUT', '/' + enc(conn.name) + '/instances/' + enc(a.name) + '/activity', { body });
}

export async function saveRetention(conn: Json, a: Json) {
  try {
    await putActivity(conn, a, { enabled: a.enabled, retention_days: a.newRetention });
    toast('Aufbewahrung gespeichert', 'success');
    loadActivity(conn.name);
  } catch (err) {
    toast(activityError(err), 'error');
  }
}

export function askEnable(conn: Json, a: Json) {
  S.enableDialog = {
    conn,
    inst: a,
    retention: a.newRetention || a.retention_days,
    confirmed: false,
    busy: false,
    error: '',
  };
  render();
}

async function confirmEnable() {
  const dlg = S.enableDialog;
  dlg.busy = true;
  dlg.error = '';
  render();
  try {
    await putActivity(dlg.conn, dlg.inst, {
      enabled: true,
      retention_days: dlg.retention,
      privacy_confirmed: dlg.confirmed === true,
    });
    S.enableDialog = null;
    toast('Internetnutzung eingeschaltet', 'success');
    loadActivity(dlg.conn.name);
  } catch (err) {
    dlg.busy = false;
    dlg.error = activityError(err);
    render();
  }
}

export function askDisable(conn: Json, a: Json) {
  S.disableDialog = { conn, inst: a, deleteData: false, busy: false, error: '' };
  render();
}

async function confirmDisable() {
  const dlg = S.disableDialog;
  dlg.busy = true;
  dlg.error = '';
  render();
  try {
    await putActivity(dlg.conn, dlg.inst, { enabled: false, delete_data: dlg.deleteData === true });
    S.disableDialog = null;
    toast('Internetnutzung ausgeschaltet', 'success');
    loadActivity(dlg.conn.name);
  } catch (err) {
    dlg.busy = false;
    dlg.error = activityError(err);
    render();
  }
}

export function EnableDialog() {
  const d = S.enableDialog;
  if (!d) {
    return null;
  }
  const close = () => {
    S.enableDialog = null;
    render();
  };
  return (
    <Modal
      test="dlg-activity-enable"
      title={'Internetnutzung einschalten: ' + d.inst.name}
      onClose={close}
      footer={
        <>
          <Spinner show={!!d.busy} />
          <Btn test="btn-enable-cancel" kind="flat" large onClick={close}>
            Abbrechen
          </Btn>
          <Btn test="btn-enable-confirm" kind="primary" large disabled={!d.confirmed || d.busy} onClick={confirmEnable}>
            Einschalten
          </Btn>
        </>
      }
    >
      <Alert kind="warning">
        <p>
          Die Internetnutzung wird je Benutzer, Domain und Minute gespeichert (keine vollständigen Adressen). Das sind
          personenbezogene Daten.
        </p>
        <p>
          Vor dem Einschalten: Rechtsgrundlage klären (Schulgesetz, Nutzungsordnung, Einwilligung oder
          Dienstvereinbarung), die Betroffenen informieren (Schülerinnen und Schüler, Eltern, Beschäftigte) und bei
          Beschäftigten den Personalrat beteiligen. Die Aufbewahrung so kurz wählen, wie der Zweck es erlaubt. Jeder
          Abruf der Daten wird im Zugriffsprotokoll festgehalten.
        </p>
        <p>Dieser Hinweis ist keine Rechtsberatung.</p>
      </Alert>
      <Field label="Aufbewahrung (Tage)">
        <TextIn test="in-enable-retention" obj={d} k="retention" type="number" min={1} max={365} className="w-28" />
      </Field>
      <Check
        test="chk-enable-confirm"
        obj={d}
        k="confirmed"
        label="Ich bestätige, dass die genannten Punkte für diese Instanz geklärt sind."
      />
      {d.error ? <Alert kind="danger">{d.error}</Alert> : null}
    </Modal>
  );
}

export function DisableDialog() {
  const d = S.disableDialog;
  if (!d) {
    return null;
  }
  const close = () => {
    S.disableDialog = null;
    render();
  };
  return (
    <Modal
      test="dlg-activity-disable"
      title={'Internetnutzung ausschalten: ' + d.inst.name}
      onClose={close}
      footer={
        <>
          <Spinner show={!!d.busy} />
          <Btn test="btn-disable-cancel" kind="flat" large onClick={close}>
            Abbrechen
          </Btn>
          <Btn test="btn-disable-confirm" kind="danger" large disabled={d.busy} onClick={confirmDisable}>
            Ausschalten
          </Btn>
        </>
      }
    >
      <p>
        Es werden keine neuen Daten erfasst. Die gespeicherten Daten laufen mit der Aufbewahrungsfrist ab oder werden
        jetzt gelöscht.
      </p>
      <Check test="chk-disable-delete" obj={d} k="deleteData" label="Gespeicherte Daten jetzt löschen" />
      {d.error ? <Alert kind="danger">{d.error}</Alert> : null}
    </Modal>
  );
}

// An instance with the log on whose data do not arrive (cold recheck N2); '' when all is well.
export function activityProblem(a: Json, tz?: string): string {
  if (!a || !a.enabled || !a.usage) {
    return '';
  }
  if (a.usage.spool_ok !== true) {
    return 'An, aber der Spool auf dem Proxy-Host fehlt oder ist nicht beschreibbar: Instanz neu starten, die Control Plane repariert ihn dabei.';
  }
  const nowSec = Date.now() / 1000;
  const since = a.usage.last_data;
  if (!since) {
    const on = a.ack_at ? Date.parse(a.ack_at) / 1000 : 0;
    return on && nowSec - on > 3600
      ? 'An, aber noch keine Daten seit dem Einschalten (' + F.timeText(on, tz) + ')'
      : '';
  }
  return nowSec - since > 86400 ? 'An, aber keine Daten seit ' + F.timeText(since, tz) : '';
}

export const QUARANTINE_TEXT =
  'Der Sammler hat diese Dateien des Proxys aufgegeben (journalctl -u linuxmuster-squid-activity auf dem Proxy-Host); ihre Anfragen fehlen in der Ansicht.';

export function ActivitySection() {
  return (
    <div data-test="section-activity" className="flex flex-col gap-4">
      <p className="text-sm text-muted-foreground">
        Die Internetnutzung wird für keine Instanz erfasst, bis sie hier eingeschaltet wird. Ein- und Ausschalten startet
        die Instanz neu (einige Sekunden). Die Aufbewahrung gilt sofort.
      </p>
      {S.connections.map((conn) => {
        const server = S.servers[conn.name] || {};
        const act = server.activity;
        return (
          <Panel
            key={conn.name}
            header={
              <>
                <strong>{conn.display_name}</strong>
                {act ? (
                  <Muted className="font-normal">
                    {act.timezone + ' · Unterrichtszeit ' + (act.lesson_hours || []).join('–')}
                  </Muted>
                ) : null}
                {server.activityError ? (
                  <Tag kind="danger" wrap>
                    {server.activityError}
                  </Tag>
                ) : null}
              </>
            }
          >
            {act ? (
              <Tbl>
                <Tr>
                  {['Instanz', 'Internetnutzung', 'Aufbewahrung (Tage)', 'Gespeichert', 'Bestätigt von', ''].map((t, i) => (
                    <Th key={i}>{t}</Th>
                  ))}
                </Tr>
                {(act.instances || []).map((a: Json) => {
                  const key = conn.name + '-' + a.name;
                  const problem = activityProblem(a, act.timezone);
                  const usage = a.usage || {};
                  return (
                    <Tr key={a.name} hover>
                      <Td>{a.name}</Td>
                      <Td>
                        <Tag kind={a.enabled ? 'success' : 'default'}>{a.enabled ? 'an' : 'aus'}</Tag>
                      </Td>
                      <Td className="whitespace-nowrap">
                        <span className="inline-flex items-center gap-2">
                          <TextIn
                            test={'in-retention-' + key}
                            obj={a}
                            k="newRetention"
                            type="number"
                            min={1}
                            max={365}
                            className="w-24"
                          />
                          {a.newRetention !== a.retention_days ? (
                            <Btn test={'btn-retention-save-' + key} small onClick={() => saveRetention(conn, a)}>
                              Aufbewahrung speichern
                            </Btn>
                          ) : null}
                        </span>
                      </Td>
                      <Td>
                        {F.num(usage.days) + ' Tage · ' + F.num((usage.bytes || 0) / 1048576) + ' MB'}
                        {problem ? (
                          <div className="mt-1">
                            <Tag kind="warning" wrap>
                              {problem}
                            </Tag>
                          </div>
                        ) : null}
                        {usage.quarantined ? (
                          <div className="mt-1">
                            <Tag kind="danger" title={QUARANTINE_TEXT}>
                              {F.num(usage.quarantined) + ' Spool-Datei(en) in Quarantäne'}
                            </Tag>
                          </div>
                        ) : null}
                      </Td>
                      <Td className="text-muted-foreground">
                        {a.ack_by ? a.ack_by + ', ' + F.time(a.ack_at, act.timezone, 'datetime') : ''}
                      </Td>
                      <Td className="text-right">
                        {a.enabled ? (
                          <Btn test={'btn-activity-off-' + key} kind="danger" small onClick={() => askDisable(conn, a)}>
                            Ausschalten
                          </Btn>
                        ) : (
                          <Btn test={'btn-activity-on-' + key} kind="primary" small onClick={() => askEnable(conn, a)}>
                            Einschalten
                          </Btn>
                        )}
                      </Td>
                    </Tr>
                  );
                })}
              </Tbl>
            ) : server.activityError ? null : (
              <Spinner />
            )}
          </Panel>
        );
      })}
    </div>
  );
}

// ------------------------------------------------------------------ audit log (per server)
const AUDIT_ACTIONS: [string, string][] = [
  ['users', 'Klassenliste'],
  ['day', 'Schülertag'],
  ['timeline', 'Heatmap oder Minuten'],
  ['domains', 'Häufigste Domains'],
  ['blocked', 'Gesperrt'],
  ['search', 'Domain-Suche'],
  ['export', 'Export'],
  ['settings', 'Einstellungen geändert'],
  ['delete_data', 'Daten gelöscht'],
];

function auditActionLabel(id: string): string {
  const found = AUDIT_ACTIONS.find((k) => k[0] === id);
  return found ? found[1] : id;
}

// "Whose data" of an audit line, stored machine-readable, shown in German (cold check m3)
export function auditScopeText(text: string): string {
  const t = String(text || '');
  let m: RegExpExecArray | null;
  if ((m = /^all visible users \((.*)\)$/.exec(t))) {
    return 'alle sichtbaren Personen (' + m[1] + ')';
  }
  if (t === 'all schools') {
    return 'alle Schulen';
  }
  if ((m = /^(school|class|project) (.+)$/.exec(t))) {
    return ({ school: 'Schule', class: 'Klasse', project: 'Projekt' } as Record<string, string>)[m[1]] + ' ' + m[2];
  }
  if ((m = /^user (\S+)(?: domain (\S+))?(?: (\d{4}-\d{2}-\d{2}))?$/.exec(t))) {
    return 'Person ' + m[1] + (m[2] ? ', Domain ' + m[2] : '') + (m[3] ? ', ' + m[3] : '');
  }
  return t;
}

export async function loadAudit(offset: number) {
  const a = S.audit;
  if (!a.conn && S.connections.length) {
    a.conn = S.connections[0].name;
  }
  if (!a.conn) {
    render();
    return;
  }
  a.error = null;
  a.loading = true;
  render();
  try {
    const data = await api('GET', '/' + enc(a.conn) + '/activity/audit', {
      query: { days: a.days || 7, offset: offset || 0, actor: a.actor || null },
    });
    a.entries = data.entries || [];
    a.total = data.total || 0;
    a.offset = offset || 0;
    a.loaded = true;
    a.tz = ((S.servers[a.conn] || {}).activity || {}).timezone;
  } catch (err) {
    a.error = errorText(err);
  }
  a.loading = false;
  render();
}

export function AuditSection() {
  const a = S.audit;
  const entries: Json[] = a.entries.filter((e: Json) => !a.action || e.action === a.action);
  return (
    <div data-test="section-audit" className="flex flex-col gap-4">
      <Toolbar>
        <span className="text-sm font-bold">Proxy-Server</span>
        <Sel
          test="sel-audit-conn"
          obj={a}
          k="conn"
          options={S.connections.map((c) => [c.name, c.display_name] as [string, string])}
        />
        <span className="text-sm font-bold">Letzte Tage</span>
        <TextIn
          test="in-audit-days"
          obj={a}
          k="days"
          type="number"
          min={1}
          max={3650}
          className="w-24"
          onEnter={() => loadAudit(0)}
        />
        <TextIn
          test="in-audit-actor"
          obj={a}
          k="actor"
          placeholder="nur diese Person"
          className="w-56"
          onEnter={() => loadAudit(0)}
        />
        <Sel
          test="sel-audit-action"
          obj={a}
          k="action"
          options={([['', 'alle Arten']] as [string, string][]).concat(AUDIT_ACTIONS)}
        />
        <Btn test="btn-audit-show" icon="sync" onClick={() => loadAudit(0)}>
          Anzeigen
        </Btn>
        <Spinner show={!!a.loading} />
      </Toolbar>
      {a.error ? <Alert kind="danger">{a.error}</Alert> : null}
      <Panel>
        <Tbl test="table-audit">
          <Tr>
            {['Zeitpunkt', 'Abgerufen von', 'Rolle', 'Abfrage', 'Wessen Daten', 'Abgefragter Zeitraum'].map((t) => (
              <Th key={t}>{t}</Th>
            ))}
          </Tr>
          {entries.map((e, i) => (
            <Tr key={i} hover>
              <Td className="whitespace-nowrap">{F.time(e.ts, a.tz, 'datetime')}</Td>
              <Td>{e.actor}</Td>
              <Td className="text-muted-foreground">{e.role}</Td>
              <Td>
                <span className="inline-flex flex-wrap items-center gap-1">
                  {auditActionLabel(e.action)} <Muted>{e.domain || e.user || e.instance || ''}</Muted>
                  {e.live ? <Tag>live</Tag> : null}
                </span>
              </Td>
              <Td>
                {auditScopeText(e.scope)}
                {e.users_count !== null && e.users_count !== undefined ? (
                  <Muted>{' (' + F.num(e.users_count) + ')'}</Muted>
                ) : null}
              </Td>
              <Td className="text-muted-foreground">
                {e.since ? F.time(e.since, a.tz, 'short') + ' – ' + F.time(e.until, a.tz, 'short') : ''}
              </Td>
            </Tr>
          ))}
        </Tbl>
        {a.loaded && !a.entries.length ? <p className="pt-3 text-muted-foreground">Keine Einträge.</p> : null}
      </Panel>
      {a.total > 100 ? (
        <Toolbar>
          <Btn test="btn-audit-prev" small disabled={a.offset === 0} onClick={() => loadAudit(a.offset - 100)}>
            ‹
          </Btn>
          <span>{F.num(a.offset + 1) + '–' + F.num(a.offset + a.entries.length) + ' / ' + F.num(a.total)}</span>
          <Btn
            test="btn-audit-next"
            small
            disabled={a.offset + 100 >= a.total}
            onClick={() => loadAudit(a.offset + 100)}
          >
            ›
          </Btn>
        </Toolbar>
      ) : null}
      <p className="text-sm text-muted-foreground">
        Abgelehnte Abrufe der Ansicht und solche ohne Daten stehen im Log des Plugin-Containers:{' '}
        <Code>docker logs edulution-plugin-lmn-squid</Code>
      </p>
    </div>
  );
}
