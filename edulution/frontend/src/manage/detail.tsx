// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// The page of one instance: overview, category filter (filter.tsx), lists, logs, internet use.
import { BASE } from '../lib/api';
import type { Json } from '../lib/api';
import * as F from '../lib/fmt';
import { toast } from '../ui/toast';
import {
  Alert,
  Btn,
  Code,
  Muted,
  Panel,
  Right,
  RowHead,
  Spinner,
  TabBar,
  Tag,
  Tbl,
  Td,
  TextIn,
  Toolbar,
  Tr,
} from '../ui/kit';
import { S, api, confirmBox, enc, errorText, render, yesNo } from './core';
import { action, problemText, setRoute, stateClass, stateText } from './servers';
import { editInstance } from './forms';
import { activityProblem, askDisable, askEnable, loadActivity, QUARANTINE_TEXT, saveRetention } from './activity';
import { FilterTab, filterForm, loadCatalog } from './filter';

export const TABS = ['status', 'filter', 'blocklist', 'allowlist', 'noauth', 'logs', 'access', 'activity'];

export function base(d: Json): string {
  return '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name);
}

// ------------------------------------------------------------------ open / close / tabs
export function filterDirty(): boolean {
  const d = S.detail;
  return !!(d && d.tab === 'filter' && d.filter && d.filter.dirty);
}

async function confirmDiscard(): Promise<boolean> {
  if (!filterDirty()) {
    return true;
  }
  if (await confirmBox('Ungespeicherte Filteränderungen verwerfen?', 'Verwerfen')) {
    S.detail.filter.dirty = false;
    return true;
  }
  return false;
}

export function openDetail(conn: Json, inst: Json, tab?: string, fromRoute?: boolean) {
  S.detail = { conn, inst, tab: tab || 'status', logQuery: { tail: 200, grep: '' }, newDomain: '' };
  const server = S.servers[conn.name] || {};
  if (server.activity) {
    S.detail.activity = (server.activity.instances || []).find((a: Json) => a.name === inst.name) || null;
    S.detail.activityTz = server.activity.timezone;
  }
  if (!fromRoute) {
    setRoute({ conn: conn.name, name: inst.name, tab: S.detail.tab });
  }
  loadTab(S.detail.tab);
  window.scrollTo(0, 0);
}

async function showTab(tab: string) {
  if (!S.detail || tab === S.detail.tab) {
    return;
  }
  if (await confirmDiscard()) {
    setRoute({ conn: S.detail.conn.name, name: S.detail.inst.name, tab }, true);
    loadTab(tab);
  }
}

async function closeDetail() {
  if (await confirmDiscard()) {
    S.detail = null;
    setRoute({});
    render();
  }
}

export async function loadTab(tab: string) {
  const d = S.detail;
  d.tab = tab;
  d.error = null;
  d.data = null;
  d.loading = true;
  render();
  try {
    if (tab === 'filter') {
      const view = await api('GET', base(d) + '/filter');
      const catalog = await loadCatalog(d.conn.name);
      d.filter = filterForm(view, catalog);
    } else if (tab === 'activity') {
      loadActivity(d.conn.name);
    } else if (tab === 'status') {
      d.data = await api('GET', base(d) + '/status');
    } else if (tab === 'logs' || tab === 'access') {
      d.data = await api('GET', base(d) + (tab === 'logs' ? '/logs' : '/logs/access'), {
        query: { tail: d.logQuery.tail, grep: d.logQuery.grep || null },
      });
    } else {
      d.data = await api('GET', base(d) + '/' + tab);
    }
  } catch (err) {
    d.error = errorText(err);
  }
  if (S.detail === d) {
    d.loading = false;
  }
  render();
}

// ------------------------------------------------------------------ lists
async function addDomain() {
  const d = S.detail;
  d.error = null;
  if (!(d.newDomain || '').trim()) {
    return;
  }
  try {
    d.data = await api('POST', base(d) + '/' + d.tab, { body: { domain: d.newDomain } });
    d.newDomain = '';
    d.dirty = true;
    await reloadList(); // applied at once, no second step
  } catch (err) {
    d.error = errorText(err) + ' Bitte eine Domain wie example.org eingeben.';
    render();
  }
}

async function removeDomain(domain: string) {
  const d = S.detail;
  try {
    d.data = await api('DELETE', base(d) + '/' + d.tab + '/' + enc(domain), { body: {} });
    d.dirty = true;
    await reloadList();
  } catch (err) {
    d.error = errorText(err);
    render();
  }
}

async function reloadList() {
  const d = S.detail;
  try {
    const data = await api('POST', base(d) + '/' + d.tab + '/reload', { body: {} });
    d.dirty = false;
    const notices: string[] = (data && data.notices) || [];
    toast('Der Proxy hat seine Listen neu eingelesen.' + (notices.length ? ' ' + notices.join(' ') : ''), 'success');
  } catch (err) {
    d.error = errorText(err);
  }
  render();
}

function ListsTab() {
  const d = S.detail;
  const domains: string[] = (d.data && d.data.domains) || [];
  return (
    <div data-test={'tab-content-' + d.tab} className="flex flex-col gap-3">
      {d.tab === 'noauth' ? (
        <Alert kind="warning">
          <strong>Vor dem Hinzufügen lesen:</strong>
          <ul className="ml-5 mt-1 list-disc">
            <li>
              Prüfungsmodus: Prüfungskonten (und jedes andere Gerät in den Schulnetzen) erreichen eine gelistete Domain
              während einer Prüfung ohne Ticket.
            </li>
            <li>
              Die Internetsperre gilt nicht für gelistete Domains: ein Benutzer ohne Internet-Gruppe erreicht sie
              weiterhin.
            </li>
            <li>Diese Anfragen erscheinen im Zugriffslog ohne Benutzer.</li>
            <li>
              Nur aus den Client-Netzen der Instanz. Mit dem Standard 0.0.0.0/0 ist das jeder, der den Proxy-Port
              erreicht: zuerst die echten Client-Netze setzen.
            </li>
          </ul>
        </Alert>
      ) : null}
      {d.tab === 'blocklist' ? (
        <p className="text-muted-foreground">
          Eine Domain sperrt sich selbst und alle Subdomains. Bei HTTPS erscheint eine Zertifikatswarnung, keine
          Sperrseite.
        </p>
      ) : null}
      {d.tab === 'allowlist' ? (
        <p className="text-muted-foreground">
          Eine hier eingetragene Domain und ihre Subdomains sind erreichbar, auch wenn die Sperrliste oder eine
          Filterkategorie sie nennt.
        </p>
      ) : null}
      <Toolbar>
        <TextIn
          test="in-list-domain"
          obj={d}
          k="newDomain"
          placeholder="z. B. example.org"
          className="w-72"
          onEnter={addDomain}
        />
        <Btn test="btn-list-add" icon="plus" onClick={addDomain}>
          Domain hinzufügen
        </Btn>
        <Right>
          {d.dirty ? <Tag kind="warning">Geändert: zum Anwenden neu laden</Tag> : null}
          <Btn test="btn-list-reload" kind="primary" icon="sync" onClick={reloadList}>
            Liste im Proxy neu laden
          </Btn>
        </Right>
      </Toolbar>
      {d.data && !domains.length ? <Alert kind="info">Die Liste ist leer.</Alert> : null}
      {domains.length ? (
        <Tbl test="table-list">
          {domains.map((domain) => (
            <Tr key={domain} hover>
              <Td>{domain}</Td>
              <Td className="text-right">
                <Btn
                  test={'btn-list-remove-' + domain}
                  small
                  icon="trash"
                  title="Domain entfernen"
                  onClick={() => removeDomain(domain)}
                />
              </Td>
            </Tr>
          ))}
        </Tbl>
      ) : null}
    </div>
  );
}

function LogsTab() {
  const d = S.detail;
  return (
    <div data-test={'tab-content-' + d.tab} className="flex flex-col gap-3">
      <Toolbar>
        <span className="text-sm font-bold">Zeilen</span>
        <TextIn
          test="in-log-tail"
          obj={d.logQuery}
          k="tail"
          type="number"
          min={1}
          max={10000}
          className="w-24"
          onEnter={() => loadTab(d.tab)}
        />
        <span className="text-sm font-bold">Suchtext</span>
        <TextIn
          test="in-log-grep"
          obj={d.logQuery}
          k="grep"
          placeholder="z. B. lehrer1"
          className="w-72"
          onEnter={() => loadTab(d.tab)}
        />
        <Btn test="btn-log-show" kind="primary" icon="search" onClick={() => loadTab(d.tab)}>
          Log anzeigen
        </Btn>
      </Toolbar>
      {d.data && !d.data.logs ? <Alert kind="info">Keine Einträge.</Alert> : null}
      {d.data && d.data.logs ? (
        <pre
          data-test="log-output"
          className="max-h-[max(160px,calc(100vh-330px))] overflow-auto whitespace-pre rounded-lg border border-foreground/15 bg-muted-background p-2 font-mono text-xs scrollbar-thin"
        >
          {d.data.logs}
        </pre>
      ) : null}
    </div>
  );
}

function ActivityTab() {
  const d = S.detail;
  const a = d.activity;
  if (!a) {
    return (
      <div data-test="tab-content-activity">
        <Spinner />
      </div>
    );
  }
  const problem = activityProblem(a, d.activityTz);
  const usage = a.usage || {};
  return (
    <div data-test="tab-content-activity" className="flex flex-col gap-3">
      <p className="flex flex-wrap items-center gap-2">
        <Tag kind={a.enabled ? 'success' : 'default'}>{a.enabled ? 'an' : 'aus'}</Tag>
        {a.ack_by ? <Muted>{'Bestätigt von ' + a.ack_by + ', ' + F.time(a.ack_at, d.activityTz, 'datetime')}</Muted> : null}
      </p>
      <p>{'Gespeichert: ' + F.num(usage.days) + ' Tage · ' + F.num((usage.bytes || 0) / 1048576) + ' MB'}</p>
      {problem ? <Alert kind="warning">{problem}</Alert> : null}
      {usage.quarantined ? (
        <Alert kind="danger">
          {F.num(usage.quarantined) +
            ' Spool-Datei(en) in Quarantäne: ' +
            QUARANTINE_TEXT +
            ' Sie liegen auf dem Proxy-Host in /var/spool/linuxmuster-squid/activity/.quarantine/; zum erneuten Versuch zurück in den Spool der Instanz verschieben oder löschen.'}
        </Alert>
      ) : null}
      <Toolbar>
        <span className="text-sm font-bold">Aufbewahrung (Tage)</span>
        <TextIn test="in-detail-retention" obj={a} k="newRetention" type="number" min={1} max={365} className="w-24" />
        {a.newRetention !== a.retention_days ? (
          <Btn test="btn-detail-retention-save" small onClick={() => saveRetention(d.conn, a)}>
            Aufbewahrung speichern
          </Btn>
        ) : null}
        {a.enabled ? (
          <Btn test="btn-detail-activity-off" kind="danger" small onClick={() => askDisable(d.conn, a)}>
            Ausschalten
          </Btn>
        ) : (
          <Btn test="btn-detail-activity-on" kind="primary" small onClick={() => askEnable(d.conn, a)}>
            Einschalten
          </Btn>
        )}
      </Toolbar>
      <p>
        <a
          href={BASE + '/activity/'}
          data-test="link-activity-view"
          target="_top"
          className="text-primary hover:underline"
        >
          Ansicht „Internetnutzung“ öffnen
        </a>
      </p>
    </div>
  );
}

function StatusTab() {
  const d = S.detail;
  const s = d.data;
  if (!s) {
    return null;
  }
  return (
    <Tbl test="tab-content-status">
      <Tr>
        <RowHead className="w-[30%]">Container vorhanden</RowHead>
        <Td>{yesNo(s.exists)}</Td>
      </Tr>
      {s.problem ? (
        <Tr>
          <RowHead>Problem</RowHead>
          <Td>
            <span className="text-colorDangerLight">{problemText(s.problem)}</span>
            <br />
            <small className="text-muted-foreground">{s.problem_detail || ''}</small>
          </Td>
        </Tr>
      ) : null}
      <Tr>
        <RowHead>Container läuft</RowHead>
        <Td>{yesNo(s.running)}</Td>
      </Tr>
      <Tr>
        <RowHead>Health-Check</RowHead>
        <Td>
          <Tag kind={stateClass({ state: s })}>{s.health || '–'}</Tag>
        </Td>
      </Tr>
      <Tr>
        <RowHead>Laufendes Image</RowHead>
        <Td>
          <Code>{s.image || '–'}</Code>
        </Td>
      </Tr>
      <Tr>
        <RowHead>Konfiguriertes Image</RowHead>
        <Td>
          <Code>{d.inst.image || '–'}</Code>
        </Td>
      </Tr>
    </Tbl>
  );
}

export function DetailPage() {
  const d = S.detail;
  const isList = ['blocklist', 'allowlist', 'noauth'].indexOf(d.tab) >= 0;
  const isLog = d.tab === 'logs' || d.tab === 'access';
  let content = null;
  if (!d.loading) {
    if (d.tab === 'status') {
      content = <StatusTab />;
    } else if (d.tab === 'filter' && d.filter) {
      content = <FilterTab />;
    } else if (isList) {
      content = <ListsTab />;
    } else if (isLog) {
      content = <LogsTab />;
    } else if (d.tab === 'activity') {
      content = <ActivityTab />;
    }
  }
  const top = isList ? 'lists' : isLog ? 'logsgroup' : d.tab;
  return (
    <div data-test="page-detail" className="flex flex-col gap-4">
      <Toolbar>
        <Btn test="btn-detail-back" small icon="back" onClick={closeDetail}>
          Squid-Proxy
        </Btn>
        <strong className="text-base">{d.conn.display_name + ' / ' + d.inst.name}</strong>
        <Tag kind={stateClass(d.inst)}>{stateText(d.inst)}</Tag>
        <Right>
          <Btn test="btn-detail-restart" small icon="sync" onClick={() => action(d.conn, d.inst, 'restart')}>
            Container neu starten
          </Btn>
          <Btn test="btn-detail-edit" small icon="edit" onClick={() => editInstance(d.conn, d.inst)}>
            Instanz bearbeiten
          </Btn>
        </Right>
      </Toolbar>
      <TabBar
        value={top}
        onChange={(v) => showTab(v === 'lists' ? 'blocklist' : v === 'logsgroup' ? 'logs' : v)}
        tabs={[
          ['status', 'dtab-status', 'Übersicht'],
          ['filter', 'dtab-filter', 'Filter'],
          ['lists', 'dtab-blocklist', 'Listen'],
          ['logsgroup', 'dtab-logs', 'Logs'],
          ['activity', 'dtab-activity', 'Internetnutzung'],
        ]}
      />
      {isList ? (
        <TabBar
          value={d.tab}
          onChange={showTab}
          className="self-start"
          tabs={[
            ['blocklist', 'dtab-blocklist', 'Sperrliste'],
            ['allowlist', 'dtab-allowlist', 'Ausnahmen'],
            ['noauth', 'dtab-noauth', 'Ohne Proxy-Anmeldung'],
          ]}
        />
      ) : null}
      {isLog ? (
        <TabBar
          value={d.tab}
          onChange={showTab}
          tabs={[
            ['logs', 'dtab-logs', 'Container-Log'],
            ['access', 'dtab-access', 'Zugriffslog'],
          ]}
        />
      ) : null}
      <Panel>
        <div className="flex flex-col gap-3">
          {d.error ? <Alert kind="danger">{d.error}</Alert> : null}
          {d.loading ? <Spinner /> : null}
          {content}
        </div>
      </Panel>
    </div>
  );
}
