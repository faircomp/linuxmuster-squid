// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// The management page "Squid-Proxy" of the edulution plugin (global administrators only; the
// server checks the role on every request). Servers and instances, the settings and the access
// log of the internet use, and the school server / directory settings of the plugin.
import { useRendered } from '../lib/store';
import { Toaster } from '../ui/toast';
import { Alert, Btn, Page, PageHeader, Spinner, TabBar } from '../ui/kit';
import { S, api, ConfirmDialog, errorText, render } from './core';
import { ServersSection, SECTIONS, load, openRoutedDetail, route, setSection } from './servers';
import { ConnFormDialog, DeleteDialog, InstFormDialog } from './forms';
import { ActivitySection, AuditSection, DisableDialog, EnableDialog, loadActivity, loadAudit } from './activity';
import * as D from './detail';
import { FilterDialogs } from './filter';
import * as SETUP from './setup';

window.addEventListener('popstate', () => {
  const r = route();
  if (!r.conn) {
    S.detail = null;
    S.section = SECTIONS.indexOf(r.section) >= 0 ? r.section : 'servers';
  } else if (S.detail && S.detail.conn.name === r.conn && S.detail.inst.name === r.name) {
    if (r.tab && r.tab !== S.detail.tab && D.TABS.indexOf(r.tab) >= 0) {
      D.loadTab(r.tab);
    }
  } else {
    openRoutedDetail();
  }
  render();
});

window.addEventListener('beforeunload', (e) => {
  if (D.filterDirty()) {
    e.preventDefault();
    e.returnValue = '';
  }
});

const TITLE = 'Squid-Proxy';

function Body() {
  if (S.who && !S.who.manage) {
    return (
      <Alert kind="danger">
        <strong>Nur für Global-Administratoren. </strong>
        Diese Verwaltung steht nur globalen Administratoren zur Verfügung; die Internetnutzung ist eine eigene App.
      </Alert>
    );
  }
  if (S.fatal) {
    return <Alert kind="danger">{S.fatal}</Alert>;
  }
  return (
    <>
      {!S.loaded ? <Spinner /> : null}
      {S.loadError ? <Alert kind="danger">{S.loadError}</Alert> : null}
      {S.loaded && S.detail ? <D.DetailPage /> : null}
      {S.loaded && !S.detail ? (
        <>
          {S.who && S.who.directory_error ? (
            // the AD cannot be read: only the directory settings work until it is repaired
            <Alert kind="danger">
              <span className="inline-flex flex-wrap items-center gap-2">
                {S.who.directory_error}
                {' Danach die Seite neu laden. '}
                <Btn test="btn-directory-reload" small onClick={() => window.location.reload()}>
                  Neu laden
                </Btn>
              </span>
            </Alert>
          ) : null}
          {S.settings && !S.settings.configured && S.section !== 'settings' ? (
            <Alert kind="warning">
              <span className="inline-flex flex-wrap items-center gap-2">
                Schulserver und Verzeichnis sind noch nicht eingerichtet: ohne sie gibt es keine Internetnutzung, keinen
                Assistenten und keine Keytab.
                <Btn test="btn-goto-settings" small kind="primary" onClick={() => setSection('settings')}>
                  Jetzt einrichten
                </Btn>
              </span>
            </Alert>
          ) : null}
          <TabBar
            value={S.section}
            onChange={setSection}
            className="self-start"
            tabs={[
              ['servers', 'tab-servers', 'Server und Instanzen'],
              ['activity', 'tab-activity', 'Internetnutzung: Einstellungen'],
              ['audit', 'tab-audit', 'Zugriffsprotokoll der Internetnutzung'],
              ['settings', 'tab-settings', 'Schulserver und Verzeichnis'],
            ]}
          />
          {S.section === 'servers' ? <ServersSection /> : null}
          {S.section === 'activity' ? <ActivitySection /> : null}
          {S.section === 'audit' ? <AuditSection /> : null}
          {S.section === 'settings' ? <SETUP.SettingsSection /> : null}
        </>
      ) : null}
    </>
  );
}

export function App() {
  useRendered();
  return (
    <Page>
      <PageHeader
        icon="shield"
        title={TITLE}
        actions={S.who && S.who.user ? <span className="text-sm text-muted-foreground">{'Angemeldet als ' + S.who.user}</span> : null}
      />
      <Body />
      <ConnFormDialog />
      <InstFormDialog />
      <DeleteDialog />
      <EnableDialog />
      <DisableDialog />
      <SETUP.SetupDialogs />
      <FilterDialogs />
      <ConfirmDialog />
      <Toaster />
    </Page>
  );
}

export async function start() {
  render();
  try {
    S.who = await api('GET', '/whoami');
  } catch (err) {
    const status = (err as { status?: number }).status;
    if (status === 403 || status === 401) {
      S.who = { manage: false, user: '' };
      if (status === 401) {
        S.fatal = errorText(err);
      }
    } else {
      S.fatal = errorText(err);
    }
    S.loaded = true;
    render();
    return;
  }
  if (!S.who.manage) {
    S.loaded = true;
    render();
    return;
  }
  const r = route();
  S.section = SECTIONS.indexOf(r.section) >= 0 ? r.section : 'servers';
  if (S.who.directory_error) {
    S.section = 'settings';
    await SETUP.loadSettings();
    S.loaded = true;
    render();
    return;
  }
  await SETUP.loadSettings();
  if (S.settings && !S.settings.configured && !r.section && !r.conn) {
    S.section = 'settings';
  }
  SETUP.loadSite();
  await load();
  SETUP.loadJobs();
  if (S.section === 'activity') {
    S.connections.forEach((c) => loadActivity(c.name));
  } else if (S.section === 'audit') {
    loadAudit(0);
  }
}
