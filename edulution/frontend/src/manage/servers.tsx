// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Servers and instances: loading every proxy server on its own, the view by server or by
// school, the server and instance actions, routing of the page.
import type { Json } from '../lib/api';
import { toast } from '../ui/toast';
import {
  Alert,
  Btn,
  Icon,
  LinkBtn,
  Menu,
  Muted,
  Panel,
  Right,
  Sel,
  Spinner,
  Tag,
  TagButton,
  Tbl,
  Td,
  Th,
  Toolbar,
  Tr,
} from '../ui/kit';
import type { TagKind } from '../ui/kit';
import { S, api, confirmBox, enc, errorText, fail, render, schoolOrder } from './core';
import * as D from './detail';
import * as FLT from './filter';
import * as SETUP from './setup';
import { createInstance, editInstance, deleteInstance, addConnection, editConnection } from './forms';
import { loadActivity, loadAudit } from './activity';

export const SECTIONS = ['servers', 'activity', 'audit', 'settings'];

// ------------------------------------------------------------------ view mode (per browser)
const VIEW_KEY = 'lmn_squid.view';
try {
  S.view.mode = localStorage.getItem(VIEW_KEY) === 'school' ? 'school' : 'server';
} catch {
  S.view.mode = 'server';
}
function setView(mode: string) {
  S.view.mode = mode === 'school' ? 'school' : 'server';
  try {
    localStorage.setItem(VIEW_KEY, S.view.mode);
  } catch {
    // private mode: the choice lasts for this page only
  }
  rebuildGroups();
  render();
}

// ------------------------------------------------------------------ routing (?section, ?conn&name&tab)
export function route(): Record<string, string> {
  const p = new URLSearchParams(location.search);
  const out: Record<string, string> = {};
  p.forEach((v, k) => {
    out[k] = v;
  });
  return out;
}

export function setRoute(params: Record<string, string | null | undefined>, replace?: boolean) {
  const p = new URLSearchParams();
  Object.keys(params || {}).forEach((k) => {
    const v = params[k];
    if (v) {
      p.set(k, v);
    }
  });
  const url = location.pathname + (p.toString() ? '?' + p.toString() : '');
  if (replace) {
    history.replaceState(null, '', url);
  } else {
    history.pushState(null, '', url);
  }
}

export function setSection(name: string) {
  S.section = SECTIONS.indexOf(name) >= 0 ? name : 'servers';
  setRoute(S.section === 'servers' ? {} : { section: S.section });
  if (S.section === 'activity') {
    S.connections.forEach((c) => loadActivity(c.name));
  } else if (S.section === 'audit' && !S.audit.loaded) {
    loadAudit(0);
  } else if (S.section === 'settings') {
    SETUP.loadSettings();
  }
  render();
}

// ------------------------------------------------------------------ servers
export async function load() {
  S.loadError = null;
  render();
  try {
    const data: Json[] = await api('GET', '/connections');
    S.connections = data.filter((c) => !c.broken);
    S.broken = data.filter((c) => c.broken);
    S.loaded = true;
    rebuildGroups();
    render();
    S.connections.forEach((c) => loadServer(c.name));
  } catch (err) {
    S.loaded = true;
    S.loadError = errorText(err);
    render();
  }
}

// Each server on its own request: one that is down never holds up the others.
export async function loadServer(name: string): Promise<Json[]> {
  const server = S.servers[name] || {};
  server.loading = true;
  S.servers[name] = server;
  render();
  try {
    const data = await api('GET', '/' + enc(name) + '/overview');
    server.loading = false;
    server.error = null;
    server.version = data.version;
    server.instances = data.instances || [];
    rebuildGroups();
    render();
    loadActivity(name);
    openRoutedDetail();
    return server.instances;
  } catch (err) {
    server.loading = false;
    server.error = errorText(err);
    server.instances = [];
    rebuildGroups();
    render();
    return [];
  }
}

// One group per school: its instances from every server, plus schools named in a
// connection's school tags that have no instance yet.
export function rebuildGroups() {
  const bySchool: Record<string, { school: string; rows: { key: string; conn: Json; inst: Json }[] }> = {};
  const add = (school: string) => {
    if (!bySchool[school]) {
      bySchool[school] = { school, rows: [] };
    }
    return bySchool[school];
  };
  const down: Json[] = [];
  S.connections.forEach((conn) => {
    if (S.filter.server && S.filter.server !== conn.name) {
      return;
    }
    const server = S.servers[conn.name] || {};
    if (server.error) {
      down.push(conn);
    }
    (conn.schools || []).forEach((s: string) => add(s));
    (server.instances || []).forEach((inst: Json) => {
      add(inst.school).rows.push({ key: conn.name + '/' + inst.name, conn, inst });
    });
  });
  S.groups = Object.keys(bySchool)
    .sort(schoolOrder)
    .filter((s) => !S.filter.school || s === S.filter.school)
    .map((s) => {
      const g = bySchool[s];
      g.rows.sort((x, y) =>
        x.inst.name === y.inst.name
          ? x.conn.display_name < y.conn.display_name
            ? -1
            : 1
          : x.inst.name < y.inst.name
            ? -1
            : 1,
      );
      return g;
    });
  S.downServers = down;
  const seen: Record<string, boolean> = {};
  S.connections.forEach((conn) => {
    (conn.schools || []).forEach((s: string) => {
      seen[s] = true;
    });
    ((S.servers[conn.name] || {}).instances || []).forEach((i: Json) => {
      seen[i.school] = true;
    });
  });
  S.schoolList = Object.keys(seen).sort(schoolOrder);
}

function serverVisible(conn: Json): boolean {
  if (S.filter.server && S.filter.server !== conn.name) {
    return false;
  }
  if (!S.filter.school || (conn.schools || []).indexOf(S.filter.school) >= 0) {
    return true;
  }
  return ((S.servers[conn.name] || {}).instances || []).some((i: Json) => i.school === S.filter.school);
}

function instanceVisible(inst: Json): boolean {
  return !!inst && (!S.filter.school || inst.school === S.filter.school);
}

// label kind of a container state: green healthy/running, orange starting or unhealthy, red
// stopped or a problem, grey unknown or no container
export function stateClass(inst: Json): TagKind {
  const s = inst && inst.state;
  if (s && s.problem) {
    return 'danger';
  }
  if (!s || !s.exists) {
    return 'default';
  }
  if (!s.running) {
    return 'danger';
  }
  if (s.health && s.health !== 'healthy') {
    return 'warning';
  }
  return 'success';
}

export function stateText(inst: Json): string {
  const s = inst && inst.state;
  if (!s) {
    return 'unbekannt';
  }
  if (s.problem === 'keytab') {
    return 'Keytab fehlt';
  }
  if (!s.exists) {
    return 'kein Container';
  }
  if (!s.running) {
    return 'gestoppt';
  }
  return (
    ({ healthy: 'läuft, gesund', unhealthy: 'läuft, nicht gesund', starting: 'läuft, startet' } as Record<string, string>)[
      s.health
    ] || 'läuft'
  );
}

export function problemText(problem: string): string {
  return (
    (
      {
        keytab:
          'Die Keytab-Datei fehlt auf dem Proxy-Host oder ist unbrauchbar. Den Knopf „Keytab“ des Servers benutzen oder sie von Hand ablegen (docs/keytab-and-dns.md), dann die Instanz starten.',
      } as Record<string, string>
    )[problem] || 'Der Proxy-Server meldet ein Problem:'
  );
}

async function serverOp(conn: Json, op: string) {
  const text =
    op === 'update-all'
      ? 'Alle Instanzen dieses Servers auf das gepflegte Image aktualisieren? Jede Instanz rollt für sich zurück, wenn sie nicht hochkommt.'
      : 'Alle Instanzdefinitionen dieses Servers neu anwenden?';
  if (!(await confirmBox(text, 'Jetzt ausführen'))) {
    return;
  }
  const server = S.servers[conn.name];
  server.busy = true;
  render();
  try {
    const data = await api('POST', '/' + enc(conn.name) + '/' + op, { body: {} });
    server.busy = false;
    const failed: string[] =
      data.failed || (data.results || []).filter((r: Json) => r.error || r.failed_image).map((r: Json) => r.name);
    // update-all never downgrades (cold recheck N1)
    const kept: string[] = (data.results || []).filter((r: Json) => r.kept).map((r: Json) => r.name);
    if (kept.length) {
      toast(
        'Auf ihrem Image belassen (das gepflegte Image ist älter oder hat den Filter bzw. die Internetnutzung nicht, die sie verwenden): ' +
          kept.join(', '),
        'warning',
      );
    }
    if (failed.length) {
      toast('Fehlgeschlagene Instanzen: ' + failed.join(', '), 'warning');
    } else if (!kept.length) {
      toast('Erledigt.', 'success');
    }
  } catch (err) {
    server.busy = false;
    fail(err);
  }
  loadServer(conn.name);
}

async function testConnection(conn: Json) {
  try {
    const data = await api('GET', '/' + enc(conn.name) + '/test');
    toast('Verbindung funktioniert, Version ' + data.version, 'success');
  } catch (err) {
    fail(err);
  }
}

const ACTION_CONFIRM: Record<string, [string, string]> = {
  stop: ['Diese Proxy-Instanz stoppen? Ihre Clients verlieren den Webzugang.', 'Container stoppen'],
  restart: ['Diese Proxy-Instanz neu starten? Ihre Clients verlieren kurz den Webzugang.', 'Container neu starten'],
  rollback: ['Diese Instanz auf ihr vorheriges Image zurückrollen?', 'Image zurückrollen'],
  update: [
    'Diese Instanz auf das gepflegte Image aktualisieren? Sie rollt zurück, wenn sie nicht hochkommt.',
    'Image aktualisieren',
  ],
};

export async function action(conn: Json, inst: Json, act: string) {
  const c = ACTION_CONFIRM[act];
  if (c && !(await confirmBox(c[0], c[1]))) {
    return;
  }
  inst.busy = true;
  render();
  try {
    const data = await api('POST', '/' + enc(conn.name) + '/instances/' + enc(inst.name) + '/' + act, { body: {} });
    inst.busy = false;
    if (act === 'update' && data.updated === false && data.failed_image) {
      toast('Nicht übernommen, zurückgerollt: ' + (data.error || data.failed_image), 'warning');
    } else {
      toast('Erledigt.', 'success');
    }
  } catch (err) {
    inst.busy = false;
    fail(err);
  }
  loadServer(conn.name);
}

// opens the instance named in the address once its server has loaded (reload, a link)
export function openRoutedDetail() {
  const r = route();
  if (!r.conn || !r.name || (S.detail && S.detail.conn.name === r.conn && S.detail.inst.name === r.name)) {
    return;
  }
  const conn = S.connections.find((c) => c.name === r.conn);
  const inst = ((S.servers[r.conn] || {}).instances || []).find((i: Json) => i.name === r.name);
  if (conn && inst) {
    S.detail = null;
    D.openDetail(conn, inst, D.TABS.indexOf(r.tab) >= 0 ? r.tab : 'status', true);
  }
}

// ------------------------------------------------------------------ the page: servers
function InstanceRow({ conn, inst, bySchool }: { conn: Json; inst: Json; bySchool: boolean }) {
  const key = conn.name + '-' + inst.name;
  const st = inst.state || {};
  const flt = st.filter;
  return (
    <Tr test={'row-inst-' + key} hover>
      <Td>
        <LinkBtn test={'link-inst-' + key} className="font-semibold" onClick={() => D.openDetail(conn, inst, 'status')}>
          {inst.name}
        </LinkBtn>
      </Td>
      <Td>{bySchool ? conn.display_name : inst.school}</Td>
      <Td>{inst.role}</Td>
      <Td>{inst.http_port}</Td>
      <Td>
        <span className="inline-flex flex-wrap items-center gap-1">
          <Tag kind={stateClass(inst)}>{stateText(inst)}</Tag>
          {st.problem === 'keytab' ? (
            <TagButton test={'btn-inst-keytab-' + key} onClick={() => SETUP.openKeytab(conn)}>
              Keytab erzeugen
            </TagButton>
          ) : null}
        </span>
      </Td>
      <Td>
        <span className="inline-flex flex-wrap items-center gap-1">
          {flt && flt.configured ? (
            <span>
              {flt.categories + ' Kategorien'}
              {FLT.safesearchOnInst(inst) ? ' · SafeSearch' : ''}
            </span>
          ) : null}
          {flt && !flt.configured ? <Muted>nicht eingerichtet</Muted> : null}
          {flt && flt.problem ? (
            <Tag kind="warning" title={FLT.filterProblemText(flt.problem)}>
              Filterproblem
            </Tag>
          ) : null}
        </span>
      </Td>
      <Td>
        {inst.activity && inst.activity.enabled ? (
          <Tag kind="success">{'an · ' + inst.activity.retention_days + ' Tage'}</Tag>
        ) : null}
        {inst.activity && !inst.activity.enabled ? <Muted>aus</Muted> : null}
      </Td>
      <Td className="whitespace-nowrap text-right">
        <span className="inline-flex items-center justify-end gap-1.5">
          <Spinner show={!!inst.busy} />
          <Btn test={'btn-inst-filter-' + key} small icon="filter" onClick={() => D.openDetail(conn, inst, 'filter')}>
            Filter
          </Btn>
          <Menu
            test={'menu-inst-' + key}
            icon="dots"
            small
            disabled={!!inst.busy}
            title="Aktionen"
            items={[
              ['menu-inst-' + key + '-open', 'Öffnen', () => D.openDetail(conn, inst, 'status')],
              'divider',
              ['menu-inst-' + key + '-start', 'Container starten', () => action(conn, inst, 'start')],
              ['menu-inst-' + key + '-stop', 'Container stoppen', () => action(conn, inst, 'stop')],
              ['menu-inst-' + key + '-restart', 'Container neu starten', () => action(conn, inst, 'restart')],
              'divider',
              [
                'menu-inst-' + key + '-update',
                'Image aktualisieren',
                () => action(conn, inst, 'update'),
                { title: 'Auf das gepflegte Image aktualisieren; rollt zurück, wenn es nicht hochkommt' },
              ],
              [
                'menu-inst-' + key + '-rollback',
                'Image zurückrollen',
                () => action(conn, inst, 'rollback'),
                { title: 'Zurück auf das Image vor der letzten Aktualisierung' },
              ],
              'divider',
              ['menu-inst-' + key + '-edit', 'Instanz bearbeiten', () => editInstance(conn, inst)],
              ['menu-inst-' + key + '-delete', 'Instanz löschen', () => deleteInstance(conn, inst), { danger: true }],
            ]}
          />
        </span>
      </Td>
    </Tr>
  );
}

function ServerMenu({ conn }: { conn: Json }) {
  const k = 'menu-server-' + conn.name;
  return (
    <Menu
      test={k}
      icon="server"
      label="Server"
      small
      items={[
        [k + '-new', 'Neue Proxy-Instanz', () => createInstance(conn.name)],
        'divider',
        [k + '-test', 'Verbindung testen', () => testConnection(conn)],
        [
          k + '-keytab',
          'Keytab',
          () => SETUP.openKeytab(conn),
          { title: 'Keytab dieses Hosts auf dem Schulserver erzeugen (per SSH) und übertragen' },
        ],
        [
          k + '-update-all',
          'Alle Images aktualisieren',
          () => serverOp(conn, 'update-all'),
          { title: 'Alle Instanzen auf das gepflegte Image aktualisieren' },
        ],
        [
          k + '-reconcile',
          'Instanzen abgleichen',
          () => serverOp(conn, 'reconcile'),
          { title: 'Alle Instanzdefinitionen neu anwenden' },
        ],
        'divider',
        [k + '-edit', 'Verbindung bearbeiten', () => editConnection(conn)],
        [k + '-remove', 'Verbindung entfernen', () => SETUP.removeConnection(conn), { danger: true }],
      ]}
    />
  );
}

function InstHead({ bySchool }: { bySchool: boolean }) {
  return (
    <Tr>
      {['Instanz', bySchool ? 'Proxy-Server' : 'Schule', 'Rolle', 'Port', 'Container-Zustand', 'Filter', 'Internetnutzung', ''].map(
        (t, i) => (
          <Th key={i}>{t}</Th>
        ),
      )}
    </Tr>
  );
}

function ServersView() {
  return (
    <div data-test="view-by-server" className="flex flex-col gap-4">
      {S.connections.filter(serverVisible).map((conn) => {
        const server = S.servers[conn.name] || {};
        const instances = (server.instances || []).filter(instanceVisible);
        return (
          <Panel
            key={conn.name}
            test={'panel-server-' + conn.name}
            header={
              <>
                <Icon name="server" className="text-muted-foreground" />
                <strong>{conn.display_name}</strong>
                <Muted className="font-normal">{conn.url}</Muted>
                {(conn.schools || []).map((s: string) => (
                  <Tag key={s} kind="info">
                    {s}
                  </Tag>
                ))}
                {server.version ? <Tag kind="success">{server.version}</Tag> : null}
                {server.error ? <Tag kind="danger">nicht erreichbar</Tag> : null}
                <Spinner show={!!(server.loading || server.busy)} />
                <Right>
                  <ServerMenu conn={conn} />
                </Right>
              </>
            }
          >
            {server.error ? (
              <Alert kind="danger">
                {server.error}{' '}
                <LinkBtn test={'btn-server-retry-' + conn.name} onClick={() => loadServer(conn.name)}>
                  Erneut versuchen
                </LinkBtn>
              </Alert>
            ) : null}
            {!server.error && !server.loading && !(server.instances || []).length ? (
              <Toolbar>
                <Muted>Noch keine Proxy-Instanz auf diesem Server.</Muted>
                <Btn
                  test={'btn-server-new-' + conn.name}
                  kind="primary"
                  small
                  icon="plus"
                  onClick={() => createInstance(conn.name)}
                >
                  Neue Proxy-Instanz
                </Btn>
              </Toolbar>
            ) : null}
            {!server.error && instances.length ? (
              <Tbl>
                <InstHead bySchool={false} />
                {instances.map((inst: Json) => (
                  <InstanceRow key={inst.name} conn={conn} inst={inst} bySchool={false} />
                ))}
              </Tbl>
            ) : null}
          </Panel>
        );
      })}
    </div>
  );
}

function SchoolsView() {
  if (!S.connections.length) {
    return null;
  }
  return (
    <div data-test="view-by-school" className="flex flex-col gap-4">
      <Panel header={<strong>Proxy-Server</strong>}>
        <Tbl>
          {S.connections
            .filter((c) => !S.filter.server || S.filter.server === c.name)
            .map((conn) => {
              const server = S.servers[conn.name] || {};
              return (
                <Tr key={conn.name} hover>
                  <Td>
                    <strong>{conn.display_name}</strong> <Muted>{conn.url}</Muted>
                  </Td>
                  <Td>
                    <span className="inline-flex flex-wrap gap-1">
                      {(conn.schools || []).map((s: string) => (
                        <Tag key={s} kind="info">
                          {s}
                        </Tag>
                      ))}
                    </span>
                  </Td>
                  <Td>
                    <span className="inline-flex items-center gap-1">
                      <Spinner show={!!(server.loading || server.busy)} />
                      {server.version ? <Tag kind="success">{server.version}</Tag> : null}
                      {server.error ? <Tag kind="danger">nicht erreichbar</Tag> : null}
                    </span>
                  </Td>
                  <Td>{(server.instances || []).length + ' Proxy-Instanz(en)'}</Td>
                  <Td className="text-right">
                    <ServerMenu conn={conn} />
                  </Td>
                </Tr>
              );
            })}
        </Tbl>
      </Panel>
      {S.downServers.map((conn) => (
        <Alert key={conn.name} kind="warning">
          <strong>{conn.display_name}</strong>
          {': nicht erreichbar, seine Instanzen fehlen in dieser Ansicht. '}
          {(S.servers[conn.name] || {}).error || ''}
        </Alert>
      ))}
      {!S.groups.length ? <Alert kind="info">Noch keine Schule mit einer Proxy-Instanz.</Alert> : null}
      {S.groups.map((g) => (
        <Panel
          key={g.school}
          test={'panel-school-' + g.school}
          header={
            <>
              <Icon name="users" className="text-muted-foreground" />
              <strong>{'Schule ' + g.school}</strong>
              <Muted className="font-normal">{g.rows.length + ' Proxy-Instanz(en)'}</Muted>
              <Right>
                <Btn test={'btn-school-new-' + g.school} small icon="plus" onClick={() => createInstance('', g.school)}>
                  Neue Proxy-Instanz
                </Btn>
              </Right>
            </>
          }
        >
          {!g.rows.length ? (
            <Muted>Für diese Schule gibt es noch keine Proxy-Instanz.</Muted>
          ) : (
            <Tbl>
              <InstHead bySchool />
              {g.rows.map((r) => (
                <InstanceRow key={r.key} conn={r.conn} inst={r.inst} bySchool />
              ))}
            </Tbl>
          )}
        </Panel>
      ))}
    </div>
  );
}

export function ServersSection() {
  return (
    <div data-test="section-servers" className="flex flex-col gap-4">
      <Toolbar>
        <span className="text-sm font-bold">Proxy-Server</span>
        <Sel
          test="sel-filter-server"
          obj={S.filter}
          k="server"
          options={([['', 'alle Proxy-Server']] as [string, string][]).concat(
            S.connections.map((c) => [c.name, c.display_name] as [string, string]),
          )}
          onChange={rebuildGroups}
        />
        <span className="text-sm font-bold">Schule</span>
        <Sel
          test="sel-filter-school"
          obj={S.filter}
          k="school"
          options={([['', 'alle Schulen']] as [string, string][]).concat(
            S.schoolList.map((s) => [s, s] as [string, string]),
          )}
          onChange={rebuildGroups}
        />
        <div className="flex items-center gap-1" title="Seite nach Proxy-Server oder nach Schule gliedern">
          <Btn test="btn-view-server" icon="server" active={S.view.mode === 'server'} onClick={() => setView('server')}>
            nach Server
          </Btn>
          <Btn test="btn-view-school" icon="users" active={S.view.mode === 'school'} onClick={() => setView('school')}>
            nach Schule
          </Btn>
        </div>
        <Right>
          <Btn test="btn-reload" icon="sync" title="Neu laden" onClick={() => load()} />
          {S.connections.length ? (
            <Btn test="btn-filter-overview" icon="filter" onClick={FLT.openFilterOverview}>
              Filter je Schule
            </Btn>
          ) : null}
          <Menu
            test="menu-add"
            icon="plus"
            label="Hinzufügen"
            kind="primary"
            items={[
              S.connections.length
                ? ['menu-add-instance', 'Neue Proxy-Instanz', () => createInstance(S.filter.server)]
                : null,
              S.connections.length ? 'divider' : null,
              ['menu-add-wizard', 'Neue VM einrichten (SSH)', SETUP.openWizard],
              ['menu-add-connection', 'Vorhandenen Host verbinden', addConnection],
            ]}
          />
        </Right>
      </Toolbar>
      {S.runningJobs.map((job) => (
        <Alert key={job.id} kind="info">
          <span className="inline-flex flex-wrap items-center gap-2">
            <Spinner />
            {'Ein Auftrag läuft: ' + job.kind + ' ' + job.target}
            <Btn test={'btn-job-show-' + job.id} small icon="list" onClick={() => SETUP.showJob(job.id)}>
              Fortschritt anzeigen
            </Btn>
          </span>
        </Alert>
      ))}
      {S.broken.map((conn) => (
        <Alert key={conn.name} kind="danger">
          <span className="inline-flex flex-wrap items-center gap-2">
            <span>
              <strong>Ungültiger Eintrag in der Verbindungsdatei: </strong>
              {conn.display_name + ' – ' + conn.problem}
            </span>
            <Btn test={'btn-broken-remove-' + conn.name} small icon="trash" onClick={() => SETUP.removeConnection(conn)}>
              Eintrag entfernen
            </Btn>
          </span>
        </Alert>
      ))}
      {S.loaded && !S.loadError && !S.connections.length && !S.broken.length ? (
        <Alert kind="info">
          <span className="inline-flex flex-wrap items-center gap-2">
            <span>Noch kein Proxy-Server verbunden. </span>
            <Btn test="btn-empty-wizard" kind="primary" small icon="magic" onClick={SETUP.openWizard}>
              Neue VM einrichten (SSH)
            </Btn>
            <Btn test="btn-empty-connect" small icon="link" onClick={addConnection}>
              Vorhandenen Host verbinden
            </Btn>
          </span>
        </Alert>
      ) : null}
      {S.view.mode === 'server' ? <ServersView /> : <SchoolsView />}
    </div>
  );
}
