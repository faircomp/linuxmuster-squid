// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// The category filter of an instance (ADR-022) and the dialogs that belong to it: apply to
// other instances, filter per school, own lists.
import { Textarea, cn } from '@edulution-io/ui-kit';
import type { Json } from '../lib/api';
import * as F from '../lib/fmt';
import { toast } from '../ui/toast';
import {
  Alert,
  Btn,
  Check,
  Code,
  Field,
  Icon,
  Menu,
  Modal,
  Muted,
  Panel,
  Right,
  RowHead,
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
import type { TagKind } from '../ui/kit';
import { S, api, confirmBox, copy, enc, errorText, fail, fieldErrors, render, schoolOrder, yesNo } from './core';
import { loadServer } from './servers';
import { base, openDetail } from './detail';

const DAY_IDS = ['mo', 'tu', 'we', 'th', 'fr', 'sa', 'su'];
const DAY_NAMES: Record<string, string> = { mo: 'Mo', tu: 'Di', we: 'Mi', th: 'Do', fr: 'Fr', sa: 'Sa', su: 'So' };
const NO_SAFESEARCH = { google: false, youtube: 'off', bing: false, duckduckgo: false, ecosia: false, brave: false };

// ------------------------------------------------------------------ catalog (ADR-022)
export async function loadCatalog(connName: string): Promise<Json> {
  const info = await api('GET', '/' + enc(connName) + '/catalog');
  info.byId = {};
  (info.categories || []).forEach((c: Json) => {
    c.variantById = {};
    (c.variants || []).forEach((v: Json) => {
      c.variantById[v.id] = v;
    });
    c.defaultVariant = (c.variants || []).find((v: Json) => v.default) || null;
    info.byId[c.id] = c;
  });
  info.grouped = (info.groups || [])
    .map((g: Json) => ({ group: g, categories: (info.categories || []).filter((c: Json) => c.group === g.id) }))
    .filter((g: Json) => g.categories.length);
  S.catalogs[connName] = info;
  return info;
}

async function refreshCatalog() {
  const d = S.detail;
  try {
    const info = await loadCatalog(d.conn.name);
    if (d.filter) {
      d.filter.catalog = info;
    }
    render();
  } catch (err) {
    fail(err);
  }
}

async function catalogUpdate(connName: string) {
  try {
    await api('POST', '/' + enc(connName) + '/catalog/update', { body: {} });
    toast(
      'Katalog-Aktualisierung gestartet; sie dauert etwa eine Minute. Danach den Katalogstatus neu laden.',
      'success',
    );
    const info = S.catalogs[connName];
    if (info) {
      info.building = true;
    }
    render();
  } catch (err) {
    fail(err);
  }
}

function suggestedProfile(inst: Json): string | null {
  const role = String((inst && inst.role) || '').toLowerCase();
  if (/grundschul|primary/.test(role)) {
    return 'primary';
  }
  if (/student|schueler|schuler|pupil/.test(role)) {
    return 'students';
  }
  if (/teacher|lehrer/.test(role)) {
    return 'teachers';
  }
  if (/staff|verwaltung|admin|mitarbeit/.test(role)) {
    return 'staff';
  }
  if (/guest|gast/.test(role)) {
    return 'guests';
  }
  return null;
}

function scheduleForm(schedules: Json): Json {
  const out: Json = {};
  Object.keys(schedules || {}).forEach((c) => {
    out[c] = schedules[c].map((w: Json) => {
      const days: Record<string, boolean> = {};
      (w.days || []).forEach((day: string) => {
        days[day] = true;
      });
      return { days, start: w.start, end: w.end };
    });
  });
  return out;
}

function withDefaults(catalog: Json, chosen: Json): Json {
  const out: Json = {};
  ((catalog && catalog.categories) || []).forEach((c: Json) => {
    if (c.defaultVariant) {
      out[c.id] = c.defaultVariant.id;
    }
  });
  Object.keys(chosen || {}).forEach((k) => {
    out[k] = chosen[k];
  });
  return out;
}

export function filterForm(view: Json, catalog: Json): Json {
  const settings = view.settings || { categories: [], variants: {}, schedules: {}, safesearch: NO_SAFESEARCH };
  const checked: Record<string, boolean> = {};
  (settings.categories || []).forEach((c: string) => {
    checked[c] = true;
  });
  const open: Record<string, boolean> = {};
  // only groups with an active category start open (an empty filter: youth protection)
  const anyOn = Object.keys(checked).some((k) => checked[k]);
  ((catalog && catalog.grouped) || []).forEach((g: Json) => {
    open[g.group.id] = anyOn ? g.categories.some((c: Json) => checked[c.id]) : g.group.id === 'youth';
  });
  return {
    view,
    catalog,
    checked,
    variants: withDefaults(catalog, settings.variants),
    schedules: scheduleForm(settings.schedules),
    safesearch: copy(settings.safesearch || NO_SAFESEARCH),
    ui: { query: '', open, info: {} },
    preview: null,
    lookup: { domain: '', result: null },
    stats: null,
    dirty: false,
  };
}

// The settings the form describes, in the API's shape (categories in catalog order).
export function filterBody(f: Json): Json {
  const cats: string[] = ((f.catalog && f.catalog.categories) || []).map((c: Json) => c.id).filter((id: string) => f.checked[id]);
  const schedules: Json = {};
  const variants: Json = {};
  cats.forEach((id) => {
    const windows = (f.schedules[id] || []).map((w: Json) => ({
      days: DAY_IDS.filter((day) => w.days[day]),
      start: w.start,
      end: w.end,
    }));
    if (windows.length) {
      schedules[id] = windows;
    }
  });
  Object.keys(f.variants || {}).forEach((id) => {
    const cat = f.catalog && f.catalog.byId[id];
    if (cat && cat.variantById[f.variants[id]] && !cat.variantById[f.variants[id]].default) {
      variants[id] = f.variants[id];
    }
  });
  return { categories: cats, variants, schedules, safesearch: copy(f.safesearch) };
}

function catMatches(f: Json, c: Json): boolean {
  const q = String((f && f.ui.query) || '')
    .toLowerCase()
    .trim();
  if (!q) {
    return true;
  }
  const text = [c.id, c.label, c.description, (c.examples || []).join(' ')];
  (c.variants || []).forEach((v: Json) => {
    text.push(v.label);
    (v.sources || []).forEach((s: Json) => text.push(s.name));
  });
  return text.join(' ').toLowerCase().indexOf(q) >= 0;
}

function scheduleZone(f: Json): string {
  return (f && ((f.view && f.view.timezone) || (f.catalog && f.catalog.timezone))) || 'Europe/Berlin';
}

function catState(f: Json, c: Json): string {
  if (!c || !f || !f.checked[c.id]) {
    return 'off';
  }
  return ((f.schedules || {})[c.id] || []).length ? 'scheduled' : 'on';
}
const CAT_STATE: Record<string, [string, TagKind]> = {
  on: ['an', 'success'],
  off: ['aus', 'default'],
  scheduled: ['zeitgesteuert', 'info'],
};

function variantOf(f: Json, c: Json): Json {
  if (!c) {
    return null;
  }
  return (f && c.variantById[(f.variants || {})[c.id]]) || c.defaultVariant;
}

function profileDiff(f: Json, profile: Json): Json {
  const now = filterBody(f);
  const target: string[] = profile.categories || [];
  const labels = (f.catalog && f.catalog.byId) || {};
  const lab = (id: string) => (labels[id] && labels[id].label) || id;
  const safeNow = now.safesearch || {};
  const safeNew = profile.safesearch || {};
  return {
    on: target.filter((c) => now.categories.indexOf(c) < 0).map(lab),
    off: now.categories.filter((c: string) => target.indexOf(c) < 0).map(lab),
    variants: Object.keys(now.variants)
      .filter((c) => target.indexOf(c) >= 0)
      .map(lab),
    schedules: Object.keys(now.schedules).map(lab),
    safesearch: Object.keys(safeNew)
      .filter((k) => safeNow[k] !== safeNew[k])
      .map((k) => ({ key: k, from: safeNow[k], to: safeNew[k] })),
  };
}

function previewProfile(id: string) {
  const f = S.detail.filter;
  const profile = ((f.catalog && f.catalog.profiles) || {})[id];
  if (profile) {
    f.preview = { id, profile, diff: profileDiff(f, profile) };
  }
}

function applyPreview() {
  const f = S.detail.filter;
  const profile = f.preview.profile;
  f.checked = {};
  (profile.categories || []).forEach((c: string) => {
    f.checked[c] = true;
  });
  f.variants = withDefaults(f.catalog, profile.variants);
  f.schedules = {};
  f.safesearch = copy(profile.safesearch || NO_SAFESEARCH);
  f.preview = null;
  f.dirty = true;
  render();
}

export function safesearchOn(s: Json): boolean {
  return !!(s && (s.google || (s.youtube && s.youtube !== 'off') || s.bing || s.duckduckgo));
}

export function safesearchOnInst(inst: Json): boolean {
  const ss = (((inst && inst.state) || {}).filter || {}).safesearch || {};
  return Object.keys(ss).some((k) => ss[k] && ss[k] !== 'off');
}

// SafeSearch on: "search engines without SafeSearch" is pre-selected (decision 6).
function safesearchChanged() {
  const f = S.detail.filter;
  f.dirty = true;
  if (safesearchOn(f.safesearch) && !f.checked.nosafesearch) {
    f.checked.nosafesearch = true;
    toast(
      'Suchmaschinen ohne SafeSearch werden jetzt ebenfalls gesperrt (empfohlen). Kategorie abwählen, wenn das nicht gewünscht ist.',
      'warning',
    );
  }
  render();
}

function addWindow(catId: string) {
  const f = S.detail.filter;
  f.schedules[catId] = (f.schedules[catId] || []).concat([
    { days: { mo: true, tu: true, we: true, th: true, fr: true }, start: '07:45', end: '13:15' },
  ]);
  f.dirty = true;
  render();
}

function removeWindow(catId: string, index: number) {
  const f = S.detail.filter;
  f.schedules[catId].splice(index, 1);
  f.dirty = true;
  render();
}

function applyResult(data: Json) {
  if (data.applied) {
    toast('Filter gespeichert und auf dem Proxy aktiv.', 'success');
  } else if (data.reason === 'not_running') {
    toast('Filter gespeichert. Die Instanz läuft nicht: er wirkt, sobald sie startet.', 'warning');
  } else if (data.reason === 'image') {
    toast(
      'Filter gespeichert, aber diese Instanz läuft mit einem Image ohne Kategorienfilter: er wirkt erst nach „Image aktualisieren“.',
      'warning',
    );
  }
  if ((data.missing_sources || []).length) {
    toast(
      'Einige gewählte Listen sind noch nicht im Katalog; sie werden geladen (etwa zwei Minuten): ' +
        data.missing_sources.join(', '),
      'warning',
    );
  }
}

async function saveFilter() {
  const d = S.detail;
  const f = d.filter;
  d.error = null;
  f.busy = true;
  render();
  try {
    const data = await api('PUT', base(d) + '/filter', { body: filterBody(f) });
    f.busy = false;
    applyResult(data || {});
    const ui = f.ui;
    d.filter = filterForm(data, f.catalog);
    d.filter.ui = ui;
    loadServer(d.conn.name);
  } catch (err) {
    f.busy = false;
    d.error = errorText(err);
  }
  render();
}

async function lookupDomain() {
  const d = S.detail;
  const f = d.filter;
  f.lookup.result = null;
  f.lookup.error = null;
  if (!String(f.lookup.domain || '').trim()) {
    render();
    return;
  }
  try {
    f.lookup.result = await api('GET', base(d) + '/filter/lookup', {
      query: { domain: String(f.lookup.domain).trim() },
    });
  } catch (err) {
    f.lookup.error = errorText(err);
  }
  render();
}

function ruleText(rule: string): string {
  return (
    (
      {
        exception: 'erlaubt: Ausnahme dieser Instanz',
        protected: 'erlaubt: auf der Schutzliste (nie durch eine Kategorie gesperrt)',
        category: 'gesperrt: Filterkategorie',
        catalog_unavailable:
          'gesperrt: der Katalog fehlt oder ist defekt und eine Jugendschutz-Kategorie ist aktiv (fail-closed)',
        blocklist: 'gesperrt: eigene Sperrliste dieser Instanz',
        none: 'nicht durch den Filter gesperrt',
      } as Record<string, string>
    )[rule] || rule
  );
}

async function loadStats(days: number) {
  const d = S.detail;
  const f = d.filter;
  try {
    const data = await api('GET', base(d) + '/filter/stats', { query: { days: days || 30 } });
    const total: Record<string, number> = data.total || {};
    const labels = (f.catalog && f.catalog.byId) || {};
    let max = 0;
    Object.keys(total).forEach((k) => {
      max = Math.max(max, total[k]);
    });
    f.stats = {
      days: data.days || [],
      bars: Object.keys(total)
        .sort((a, b) => total[b] - total[a])
        .map((k) => ({
          id: k,
          label: (labels[k] && labels[k].label) || ruleText(k),
          count: total[k],
          width: max ? Math.round((100 * total[k]) / max) : 0,
        })),
    };
  } catch (err) {
    d.error = errorText(err);
  }
  render();
}

function variantLabels(f: Json, row: Json): string {
  const cat = f.catalog && f.catalog.byId[row.category];
  return (row.variants || [])
    .map((v: string) => (cat && cat.variantById[v] && cat.variantById[v].label) || v)
    .join(', ');
}

export function filterProblemText(problem: string): string {
  return (
    (
      {
        catalog_missing_fail_closed:
          'Kein Katalog: Anfragen werden abgelehnt (Jugendschutz sperrt im Fehlerfall). Katalog aktualisieren.',
        catalog_missing: 'Kein Katalog: die Kategorien wirken noch nicht. Katalog aktualisieren.',
        catalog_old: 'Der Katalog ist älter als 7 Tage: nächtliche Aktualisierung prüfen.',
        safesearch_unresolved:
          'SafeSearch ist an, aber die SafeSearch-Adresse einer Suchmaschine ist unbekannt: diese Suchmaschine ist gesperrt, bis die Adresse aufgelöst werden kann.',
        image_without_filter:
          'Filter konfiguriert, aber das Image der Instanz kann nicht filtern: nach Kategorien wird nichts gesperrt. Image aktualisieren (Container-Aktionen → Image aktualisieren).',
        catalog_lists_old:
          'Einige Listen konnten seit mehr als 7 Tagen nicht aktualisiert werden; der letzte gute Stand ist in Gebrauch. Siehe Katalogstatus.',
        broken: 'filter.json auf dem Proxy-Host ist beschädigt: Anfragen werden abgelehnt. Filter erneut speichern.',
      } as Record<string, string>
    )[problem] || problem
  );
}

function CatalogLabel({ catalog }: { catalog: Json }) {
  if (!catalog) {
    return null;
  }
  const kind: TagKind = catalog.available ? (catalog.old ? 'warning' : 'success') : 'danger';
  const text = catalog.available
    ? 'Katalog: ' + F.timeText(catalog.checked || catalog.built, catalog.timezone) + ', ' + F.int(catalog.domains) + ' Domains'
    : 'Katalog: nicht verfügbar' + (catalog.error ? ': ' + catalog.error : '');
  return (
    <Tag kind={kind} test="label-catalog" wrap>
      {text}
    </Tag>
  );
}

function markDirty() {
  S.detail.filter.dirty = true;
}

// ------------------------------------------------------------------ filter tab
export function FilterTab() {
  const d = S.detail;
  const f = d.filter;
  const cat = f.catalog || {};
  const summary = (f.view && f.view.summary) || {};
  const profiles = cat.profiles || {};
  const suggested = suggestedProfile(d.inst);
  const zone = scheduleZone(f);
  const ss = f.safesearch;
  const r = f.lookup.result;
  const df = f.preview && f.preview.diff;
  const none =
    df && !df.on.length && !df.off.length && !df.variants.length && !df.schedules.length && !df.safesearch.length;
  return (
    <div data-test="tab-content-filter" className="flex flex-col gap-3">
      {!(f.view && f.view.configured) ? (
        <Alert kind="info">
          <strong>Filter noch nicht eingerichtet. </strong>
          Diese Instanz sperrt nur ihre eigene Sperrliste. Vorlage anwenden, prüfen und speichern.
        </Alert>
      ) : null}
      {summary.problem ? (
        <Alert kind="danger">
          {filterProblemText(summary.problem)}
          {summary.problem_detail ? <small>{' (' + summary.problem_detail + ')'}</small> : null}
        </Alert>
      ) : null}
      <Toolbar>
        <CatalogLabel catalog={cat} />
        {cat.building ? <Tag kind="info">Aktualisierung läuft</Tag> : null}
        {cat.last_run && cat.last_run.state === 'failed' ? (
          <span className="text-sm text-colorDangerLight">
            {'Letzte Aktualisierung fehlgeschlagen: ' + (cat.last_run.error || '')}
          </span>
        ) : null}
        <Right>
          <Btn test="btn-catalog-refresh" small icon="sync" onClick={refreshCatalog}>
            Katalogstatus neu laden
          </Btn>
          <Btn
            test="btn-catalog-update"
            small
            icon="download"
            disabled={!!cat.building}
            onClick={() => catalogUpdate(d.conn.name)}
          >
            Katalog jetzt aktualisieren
          </Btn>
          <Btn test="btn-own-open" small icon="list" onClick={() => openOwn(d.conn)}>
            Eigene Listen
          </Btn>
        </Right>
      </Toolbar>
      {(cat.problems || []).length ? (
        <div className="text-xs">
          {cat.problems.map((p: Json) => (
            <div
              key={p.name}
              className={cn('flex items-center gap-1.5', p.old ? 'text-colorDangerLight' : 'text-colorWarningLight')}
            >
              <Icon name="warn" />
              {p.name +
                ': ' +
                (p.state === 'stale' ? 'letzter guter Stand in Gebrauch' : 'nicht im Katalog') +
                ' (seit ' +
                F.timeText(p.since, cat.timezone) +
                ') – ' +
                (p.error || '')}
            </div>
          ))}
        </div>
      ) : null}
      {f.preview ? (
        <Panel
          test="panel-preview"
          className="border-ciDarkBlue"
          header={
            <span>
              <strong>{'Vorschau der Vorlage „' + f.preview.profile.label + '“'}</strong>
              <Muted className="font-normal">{' – ' + (f.preview.profile.description || '')}</Muted>
            </span>
          }
        >
          <div className="flex flex-col gap-2">
            {df.on.length ? (
              <p>
                <Tag kind="success">wird eingeschaltet</Tag> {df.on.join(', ')}
              </p>
            ) : null}
            {df.off.length ? (
              <p>
                <Tag>wird abgeschaltet</Tag> {df.off.join(', ')}
              </p>
            ) : null}
            {df.variants.length ? (
              <p>
                <Tag kind="warning">zurück auf die empfohlenen Listen</Tag> {df.variants.join(', ')}
              </p>
            ) : null}
            {df.schedules.length ? (
              <p>
                <Tag kind="warning">Zeitfenster entfallen</Tag> {df.schedules.join(', ')}
              </p>
            ) : null}
            {df.safesearch.length ? (
              <p>
                <Tag kind="info">SafeSearch</Tag>{' '}
                {df.safesearch.map((x: Json) => x.key + ': ' + x.from + ' → ' + x.to).join(', ')}
              </p>
            ) : null}
            {none ? <p>Keine Änderungen: die Einstellungen entsprechen schon der Vorlage.</p> : null}
            <Toolbar>
              <Btn
                test="btn-preview-cancel"
                kind="flat"
                small
                onClick={() => {
                  f.preview = null;
                  render();
                }}
              >
                Abbrechen
              </Btn>
              <Btn test="btn-preview-apply" kind="primary" small icon="check" onClick={applyPreview}>
                Vorlage übernehmen (danach speichern)
              </Btn>
            </Toolbar>
          </div>
        </Panel>
      ) : null}
      <Toolbar>
        <div className="relative w-[26rem] max-w-full">
          <Icon
            name="search"
            className="pointer-events-none absolute left-3 top-1/2 z-10 -translate-y-1/2 text-muted-foreground"
          />
          <TextIn
            test="in-filter-search"
            obj={f.ui}
            k="query"
            placeholder="Kategorien, Quellen, Beispiel-Domains suchen"
            className="pl-9"
          />
        </div>
        <Menu
          test="menu-template"
          icon="magic"
          label="Vorlage"
          alignStart
          items={Object.keys(profiles).map((id) => [
            'menu-template-' + id,
            profiles[id].label + (suggested === id ? ' (empfohlen)' : ''),
            () => previewProfile(id),
            { title: profiles[id].description },
          ])}
        />
        <Btn
          test="btn-filter-fold"
          icon="down"
          title="Alle Gruppen zuklappen"
          onClick={() => {
            ((f.catalog && f.catalog.grouped) || []).forEach((g: Json) => {
              f.ui.open[g.group.id] = false;
            });
            render();
          }}
        />
        <Btn test="btn-filter-save-top" kind="primary" icon="save" disabled={!!f.busy} onClick={saveFilter}>
          Filter speichern
        </Btn>
      </Toolbar>
      <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
        {'Zeitfenster in ' + zone + '. Details einer Kategorie (Beschreibung, Beispiele, Quellen und Lizenzen): '}
        <Icon name="info" />
      </p>

      {/* categories by group: collapsible, counters, all on/off; a scroll area of its own */}
      <div
        data-test="filter-groups"
        className="flex max-h-[max(140px,calc(100vh-400px))] flex-col gap-2 overflow-y-auto pr-1 scrollbar-thin"
      >
        {(cat.grouped || [])
          .filter((g: Json) => g.categories.some((c: Json) => catMatches(f, c)))
          .map((g: Json) => {
            const open = !!(f.ui.query || f.ui.open[g.group.id]);
            const active = g.categories.filter((c: Json) => f.checked[c.id]).length;
            return (
              <div
                key={g.group.id}
                data-test={'group-' + g.group.id}
                className="rounded-lg border border-foreground/15 bg-foreground/[0.03]"
              >
                <div
                  data-test={'group-toggle-' + g.group.id}
                  role="button"
                  tabIndex={0}
                  className="flex cursor-pointer flex-wrap items-center gap-2 px-3 py-2 hover:bg-foreground/5"
                  onClick={() => {
                    f.ui.open[g.group.id] = !f.ui.open[g.group.id];
                    render();
                  }}
                  onKeyDown={(e) => {
                    if ((e.key === 'Enter' || e.key === ' ') && e.target === e.currentTarget) {
                      e.preventDefault();
                      f.ui.open[g.group.id] = !f.ui.open[g.group.id];
                      render();
                    }
                  }}
                >
                  <Icon name={open ? 'down' : 'right'} className="h-3 w-3" />
                  <strong>{g.group.label}</strong>
                  <Tag>{active + ' / ' + g.categories.length}</Tag>
                  <span className="ml-auto flex gap-1.5" onClick={(e) => e.stopPropagation()}>
                    <Btn
                      test={'btn-group-on-' + g.group.id}
                      small
                      onClick={() => {
                        g.categories
                          .filter((c: Json) => catMatches(f, c))
                          .forEach((c: Json) => {
                            f.checked[c.id] = true;
                          });
                        f.dirty = true;
                        render();
                      }}
                    >
                      alle an
                    </Btn>
                    <Btn
                      test={'btn-group-off-' + g.group.id}
                      small
                      onClick={() => {
                        g.categories
                          .filter((c: Json) => catMatches(f, c))
                          .forEach((c: Json) => {
                            f.checked[c.id] = false;
                          });
                        f.dirty = true;
                        render();
                      }}
                    >
                      alle aus
                    </Btn>
                  </span>
                </div>
                {open ? (
                  <div className="px-3 pb-2">
                    {g.group.description ? (
                      <p className="pb-1 text-xs text-muted-foreground">{g.group.description}</p>
                    ) : null}
                    {g.categories
                      .filter((c: Json) => catMatches(f, c))
                      .map((c: Json) => (
                        <CategoryRow key={c.id} f={f} c={c} zone={zone} />
                      ))}
                  </div>
                ) : null}
              </div>
            );
          })}
      </div>

      <h3 className="pt-2 text-base font-bold">SafeSearch</h3>
      <Toolbar className="gap-4">
        <Check test="chk-ss-google" obj={ss} k="google" label="Google-Suche" onChange={safesearchChanged} />
        <span className="inline-flex items-center gap-2">
          <span className="text-sm">YouTube</span>
          <Sel
            test="sel-ss-youtube"
            obj={ss}
            k="youtube"
            options={[
              ['off', 'aus'],
              ['moderate', 'eingeschränkt (moderat)'],
              ['strict', 'eingeschränkt (streng)'],
            ]}
            onChange={safesearchChanged}
          />
        </span>
        <Check test="chk-ss-bing" obj={ss} k="bing" label="Bing" onChange={safesearchChanged} />
        <Check test="chk-ss-duckduckgo" obj={ss} k="duckduckgo" label="DuckDuckGo" onChange={safesearchChanged} />
        <Check test="chk-ss-ecosia" obj={ss} k="ecosia" label="Ecosia" onChange={safesearchChanged} />
        <Check test="chk-ss-brave" obj={ss} k="brave" label="Brave Search" onChange={safesearchChanged} />
      </Toolbar>
      <p className="text-xs text-muted-foreground">
        Der Proxy verbindet zur SafeSearch-Adresse des Dienstes; das Zertifikat bleibt gültig, nichts wird entschlüsselt.
        Suchmaschinen, bei denen sich SafeSearch nicht erzwingen lässt, stehen in der Kategorie „Suchmaschinen ohne
        SafeSearch“.
      </p>
      <div className="liquid-glass liquid-glass-panel sticky bottom-0 z-10 flex flex-wrap items-center gap-2 rounded-lg px-3 py-2">
        {f.dirty ? (
          <Tag kind="warning" test="label-filter-dirty">
            Geändert: zum Übernehmen speichern
          </Tag>
        ) : null}
        <Btn test="btn-filter-save" kind="primary" icon="save" disabled={!!f.busy} onClick={saveFilter}>
          Filter speichern
        </Btn>
        <Btn test="btn-bulk-open" icon="copy" onClick={openBulk}>
          Auf weitere Instanzen anwenden
        </Btn>
        <Spinner show={!!f.busy} />
        <small className="text-muted-foreground">
          Ausnahmen: Reiter „Ausnahmen“. Sperrseite nur bei HTTP; bei HTTPS erscheint eine Zertifikatswarnung.
        </small>
      </div>

      <h3 className="pt-2 text-base font-bold">Warum ist eine Seite gesperrt?</h3>
      <Toolbar>
        <TextIn
          test="in-lookup-domain"
          obj={f.lookup}
          k="domain"
          placeholder="z. B. example.org"
          className="w-72"
          onEnter={lookupDomain}
        />
        <Btn test="btn-lookup" icon="search" onClick={lookupDomain}>
          Prüfen
        </Btn>
      </Toolbar>
      {f.lookup.error ? <Alert kind="danger">{f.lookup.error}</Alert> : null}
      {r ? (
        <Tbl test="table-lookup">
          <Tr>
            <RowHead className="w-[30%]">Ergebnis</RowHead>
            <Td>
              <span className="inline-flex flex-wrap items-center gap-2">
                <Tag kind={r.blocked ? 'danger' : 'success'}>{ruleText(r.rule)}</Tag>
                <strong>{r.category_label || ''}</strong>
              </span>
            </Td>
          </Tr>
          {r.entry ? (
            <Tr>
              <RowHead>Passender Eintrag</RowHead>
              <Td>
                <Code>{r.entry}</Code>
              </Td>
            </Tr>
          ) : null}
          {(r.listed_in || []).length ? (
            <Tr>
              <RowHead>Gelistet in Kategorien</RowHead>
              <Td>
                {r.listed_in
                  .map(
                    (l: Json) =>
                      l.label +
                      (!l.active ? ' (nicht aktiv)' : '') +
                      (l.active && !l.in_variant ? ' (nur gelistet in ' + variantLabels(f, l) + ', nicht aktiv)' : ''),
                  )
                  .join(', ')}
              </Td>
            </Tr>
          ) : null}
          {(r.sources || []).length ? (
            <Tr>
              <RowHead>Quellen</RowHead>
              <Td>{r.sources.map((s: Json) => s.name + ' (' + s.license + ')').join(', ')}</Td>
            </Tr>
          ) : null}
        </Tbl>
      ) : null}

      <h3 className="pt-2 text-base font-bold">
        {'Statistik '}
        <small className="text-xs font-normal text-muted-foreground">
          gefilterte Anfragen je Kategorie, ohne Benutzer oder Adressen
        </small>
      </h3>
      <div>
        <Btn test="btn-stats" small onClick={() => loadStats(30)}>
          Letzte 30 Tage
        </Btn>
      </div>
      {f.stats && !f.stats.bars.length ? <Alert kind="info">Keine gefilterten Anfragen in diesem Zeitraum.</Alert> : null}
      {f.stats && f.stats.bars.length ? (
        <Tbl test="table-stats">
          {f.stats.bars.map((b: Json) => (
            <Tr key={b.id}>
              <Td className="w-[35%]">{b.label}</Td>
              <Td>
                <span className="flex items-center gap-2">
                  <span
                    className="inline-block h-3 min-w-[2px] rounded-sm bg-primary"
                    style={{ width: Math.max(b.width, 1) + '%' }}
                  />
                  <span className="whitespace-nowrap">{F.int(b.count)}</span>
                </span>
              </Td>
            </Tr>
          ))}
        </Tbl>
      ) : null}
    </div>
  );
}

function CategoryRow({ f, c, zone }: { f: Json; c: Json; zone: string }) {
  const st = catState(f, c);
  const v = variantOf(f, c) || {};
  return (
    <div data-test={'cat-' + c.id} className="border-b border-foreground/10 py-1 last:border-0">
      <div className="flex flex-wrap items-center gap-2">
        <Check
          test={'chk-cat-' + c.id}
          obj={f.checked}
          k={c.id}
          label={c.label}
          onChange={markDirty}
        />
        <Tag kind={CAT_STATE[st][1]}>{CAT_STATE[st][0]}</Tag>
        {c.fail_closed ? (
          <span className="text-colorDangerLight" title="Jugendschutz: Anfragen werden abgelehnt, solange der Katalog fehlt">
            <Icon name="child" />
          </span>
        ) : null}
        {c.warning || v.warning ? (
          <span className="text-colorWarningLight" title={(c.warning || '') + ' ' + (v.warning || '')}>
            <Icon name="warn" />
          </span>
        ) : null}
        <span className="ml-auto inline-flex items-center gap-1.5">
          <small className="text-muted-foreground">
            {c.own ? F.int(c.own_entries || 0) : v.count !== null && v.count !== undefined ? F.int(v.count) : ''}
          </small>
          {(c.variants || []).length > 1 ? (
            <Sel
              test={'sel-variant-' + c.id}
              title={'Listen: ' + (v.label || '')}
              obj={f.variants}
              k={c.id}
              className="h-8 text-xs"
              options={c.variants.map((x: Json) => [x.id, x.label + (x.default ? ' – empfohlen' : '')] as [string, string])}
              onChange={markDirty}
            />
          ) : null}
          {f.checked[c.id] ? (
            <Btn
              test={'btn-window-add-' + c.id}
              small
              kind="flat"
              icon="clock"
              title="Nur zu diesen Zeiten sperren"
              onClick={() => addWindow(c.id)}
            />
          ) : null}
          <Btn
            test={'btn-cat-info-' + c.id}
            small
            kind="flat"
            icon="info"
            title="Beschreibung, Beispiele, Quellen"
            onClick={() => {
              f.ui.info[c.id] = !f.ui.info[c.id];
              render();
            }}
          />
        </span>
      </div>
      {f.ui.info[c.id] ? (
        <div data-test={'cat-info-' + c.id} className="ml-6 mt-1 flex flex-col gap-0.5 pb-1 text-xs">
          {c.description ? <div className="text-muted-foreground">{c.description}</div> : null}
          {(c.examples || []).length ? (
            <div className="text-muted-foreground">
              {'Beispiele: '}
              {c.examples.map((x: string) => (
                <Code key={x} className="mr-1">
                  {x}
                </Code>
              ))}
            </div>
          ) : null}
          {c.warning ? (
            <div className="flex items-center gap-1 text-colorWarningLight">
              <Icon name="warn" /> {c.warning}
            </div>
          ) : null}
          {v.warning ? (
            <div className="flex items-center gap-1 text-colorWarningLight">
              <Icon name="warn" /> {v.warning}
            </div>
          ) : null}
          {(v.sources || []).map((src: Json) => (
            <div key={src.name} className="text-muted-foreground">
              {src.name +
                ' – ' +
                src.license +
                (src.count !== null && src.count !== undefined ? ', ' + F.int(src.count) + ' Einträge' : '') +
                (src.last_modified || src.fetched
                  ? ', Stand ' + (src.last_modified || F.timeText(src.fetched, f.catalog.timezone))
                  : '')}
              {!src.in_catalog ? <span className="text-colorWarningLight">, noch nicht geladen</span> : null}
            </div>
          ))}
        </div>
      ) : null}
      {(f.schedules[c.id] || []).map((w: Json, idx: number) => (
        <div
          key={idx}
          data-test={'window-' + c.id + '-' + idx}
          className="ml-6 mt-1 flex flex-wrap items-center gap-2 pb-1 text-xs"
        >
          {DAY_IDS.map((day) => (
            <Check
              key={day}
              test={'chk-window-' + c.id + '-' + idx + '-' + day}
              obj={w.days}
              k={day}
              label={DAY_NAMES[day]}
              onChange={markDirty}
            />
          ))}
          <TextIn
            test={'in-window-start-' + c.id + '-' + idx}
            obj={w}
            k="start"
            className="h-8 w-20 text-xs"
            onInput={markDirty}
          />
          –
          <TextIn
            test={'in-window-end-' + c.id + '-' + idx}
            obj={w}
            k="end"
            className="h-8 w-20 text-xs"
            onInput={markDirty}
          />
          <Muted>{'(' + zone + ')'}</Muted>
          <Btn
            test={'btn-window-remove-' + c.id + '-' + idx}
            small
            icon="x"
            title="Zeitfenster entfernen"
            onClick={() => removeWindow(c.id, idx)}
          />
        </div>
      ))}
    </div>
  );
}

// ------------------------------------------------------------------ apply to other instances
function bulkDiff(inst: Json, settings: Json) {
  const active: string[] = (inst.state && inst.state.filter && inst.state.filter.active) || [];
  return {
    on: settings.categories.filter((c: string) => active.indexOf(c) < 0).length,
    off: active.filter((c) => settings.categories.indexOf(c) < 0).length,
    now: active.length,
  };
}

function openBulk() {
  const d = S.detail;
  const settings = filterBody(d.filter);
  const rows: Json[] = [];
  S.connections.forEach((conn) => {
    ((S.servers[conn.name] || {}).instances || []).forEach((inst: Json) => {
      rows.push({
        conn,
        inst,
        diff: bulkDiff(inst, settings),
        selected: conn.name === d.conn.name && inst.name === d.inst.name,
      });
    });
  });
  const catalog = d.filter.catalog;
  S.bulk = {
    settings,
    summary: (catalog.grouped || [])
      .map((g: Json) => ({
        group: g.group,
        items: g.categories
          .filter((c: Json) => settings.categories.indexOf(c.id) >= 0)
          .map((c: Json) => {
            const v = settings.variants[c.id] && c.variantById[settings.variants[c.id]];
            return { label: c.label, variant: v ? v.label : '', scheduled: !!settings.schedules[c.id] };
          }),
      }))
      .filter((g: Json) => g.items.length),
    rows,
    role: d.inst.role,
    query: '',
    results: null,
  };
  render();
}

function bulkRowVisible(r: Json): boolean {
  const q = String((S.bulk && S.bulk.query) || '')
    .toLowerCase()
    .trim();
  return (
    !q || [r.inst.name, r.inst.school, r.inst.role, r.conn.display_name].join(' ').toLowerCase().indexOf(q) >= 0
  );
}

async function runBulk() {
  const b = S.bulk;
  const targets = b.rows.filter((r: Json) => r.selected).map((r: Json) => ({ conn: r.conn.name, name: r.inst.name }));
  if (!targets.length) {
    return;
  }
  b.busy = true;
  b.error = null;
  render();
  try {
    const data = await api('POST', '/filter/bulk', { body: { targets, settings: b.settings } });
    b.results = data.results || [];
    if (b.results.some((r: Json) => !r.ok)) {
      toast('Nicht überall angewendet, siehe Liste.', 'warning');
    } else {
      toast('Auf alle gewählten Instanzen angewendet.', 'success');
    }
    S.connections.forEach((c) => loadServer(c.name));
  } catch (err) {
    b.error = errorText(err);
  }
  b.busy = false;
  render();
}

function bulkResultText(r: Json): string {
  if (!r.ok) {
    return (
      (r.message || r.error || '') +
      (r.detail ? ' ' + (typeof r.detail === 'string' ? r.detail : JSON.stringify(r.detail)) : '')
    );
  }
  if (r.applied) {
    return 'aktiv';
  }
  return r.reason === 'image' ? 'gespeichert, Image ohne Filter' : 'gespeichert, Instanz läuft nicht';
}

function BulkDialog() {
  const b = S.bulk;
  if (!b) {
    return null;
  }
  const selected = b.rows.filter((r: Json) => r.selected).length;
  const close = () => {
    S.bulk = null;
    render();
  };
  return (
    <Modal
      test="dlg-bulk"
      title="Filter auf weitere Instanzen anwenden"
      onClose={close}
      size="lg"
      footer={
        <>
          <Spinner show={!!b.busy} />
          <Btn test="btn-bulk-close" kind="flat" large onClick={close}>
            Schließen
          </Btn>
          <Btn test="btn-bulk-apply" kind="primary" large icon="copy" disabled={b.busy || !selected} onClick={runBulk}>
            {'Anwenden (' + selected + ')'}
          </Btn>
        </>
      }
    >
      {b.error ? <Alert kind="danger">{b.error}</Alert> : null}
      <div className="flex flex-col gap-1">
        <p>
          <strong>Zu übernehmende Einstellungen:</strong>
        </p>
        {b.summary.map((g: Json) => (
          <p key={g.group.id}>
            <strong>{g.group.label + ': '}</strong>
            {g.items
              .map((i: Json) => i.label + (i.variant ? ' (' + i.variant + ')' : '') + (i.scheduled ? ' ⏱' : ''))
              .join(', ')}
          </p>
        ))}
        {!b.summary.length ? (
          <p className="text-muted-foreground">
            Keine Kategorie: die gewählten Instanzen sperren dann nur ihre eigene Sperrliste.
          </p>
        ) : null}
        <p>{'SafeSearch: ' + yesNo(safesearchOn(b.settings.safesearch))}</p>
      </div>
      <Toolbar>
        <TextIn test="in-bulk-query" obj={b} k="query" placeholder="Filtern: Schule, Rolle, Server" className="w-64" />
        <Btn
          test="btn-bulk-select-shown"
          small
          onClick={() => {
            b.rows.filter(bulkRowVisible).forEach((r: Json) => {
              r.selected = true;
            });
            render();
          }}
        >
          angezeigte wählen
        </Btn>
        <Btn
          test="btn-bulk-clear-shown"
          small
          onClick={() => {
            b.rows.filter(bulkRowVisible).forEach((r: Json) => {
              r.selected = false;
            });
            render();
          }}
        >
          angezeigte abwählen
        </Btn>
        <span className="text-sm font-bold">Rolle</span>
        <TextIn test="in-bulk-role" obj={b} k="role" className="w-32" />
        <Btn
          test="btn-bulk-select-role"
          small
          icon="check"
          onClick={() => {
            b.rows.forEach((r: Json) => {
              r.selected = r.inst.role === b.role;
            });
            render();
          }}
        >
          Alle Instanzen mit dieser Rolle wählen
        </Btn>
      </Toolbar>
      <Tbl test="table-bulk">
        <Tr>
          {['', 'Instanz', 'Proxy-Server', 'Änderung', 'Ergebnis'].map((t, i) => (
            <Th key={i}>{t}</Th>
          ))}
        </Tr>
        {b.rows.filter(bulkRowVisible).map((r: Json) => {
          const key = r.conn.name + '-' + r.inst.name;
          const res = (b.results || []).find((x: Json) => x.conn === r.conn.name && x.name === r.inst.name);
          return (
            <Tr key={key} hover>
              <Td className="w-8">
                <Check test={'chk-bulk-' + key} obj={r} k="selected" label="" />
              </Td>
              <Td>{r.inst.name}</Td>
              <Td>{r.conn.display_name}</Td>
              <Td>
                <small>
                  <span className="text-colorSuccess">{'+' + r.diff.on}</span>
                  {' / '}
                  <Muted>{'−' + r.diff.off}</Muted>
                  <Muted>{' (jetzt ' + r.diff.now + ')'}</Muted>
                </small>
              </Td>
              <Td>
                {res ? (
                  <Tag kind={res.ok ? (res.applied ? 'success' : 'warning') : 'danger'} wrap>
                    {bulkResultText(res)}
                  </Tag>
                ) : null}
              </Td>
            </Tr>
          );
        })}
      </Tbl>
    </Modal>
  );
}

// ------------------------------------------------------------------ filter per school / group
function overviewGroups(conn: Json, flt: Json): Json[] {
  const catalog = S.catalogs[conn.name];
  if (!catalog || !flt || !flt.active) {
    return [];
  }
  return (catalog.grouped || [])
    .map((g: Json) => {
      const items = g.categories
        .filter((c: Json) => flt.active.indexOf(c.id) >= 0)
        .map((c: Json) => {
          const v = flt.variants && flt.variants[c.id] && c.variantById[flt.variants[c.id]];
          return { label: c.label, variant: v ? v.label : '', scheduled: (flt.scheduled || []).indexOf(c.id) >= 0 };
        });
      return { group: g.group, items, total: g.categories.length };
    })
    .filter((g: Json) => g.items.length);
}

export function openFilterOverview() {
  const rows: Json[] = [];
  S.connections.forEach((conn) => {
    ((S.servers[conn.name] || {}).instances || []).forEach((inst: Json) => {
      rows.push({ conn, inst, filter: (inst.state && inst.state.filter) || null });
    });
  });
  rows.sort(
    (a, b) =>
      schoolOrder(a.inst.school, b.inst.school) || (a.inst.role < b.inst.role ? -1 : a.inst.role > b.inst.role ? 1 : 0),
  );
  S.filterOverview = { rows };
  render();
  S.connections.forEach((conn) => {
    loadCatalog(conn.name).then(render, () => null);
  });
}

function filterText(inst: Json): string {
  const flt = inst && inst.state && inst.state.filter;
  if (!flt) {
    return '–';
  }
  return flt.configured ? flt.categories + ' Kategorien' : 'nicht eingerichtet';
}

function OverviewDialog() {
  const o = S.filterOverview;
  if (!o) {
    return null;
  }
  const close = () => {
    S.filterOverview = null;
    render();
  };
  return (
    <Modal
      test="dlg-filter-overview"
      title="Filter je Schule und Gruppe"
      onClose={close}
      size="xl"
      footer={
        <Btn test="btn-overview-close" kind="flat" large onClick={close}>
          Schließen
        </Btn>
      }
    >
      <Tbl test="table-filter-overview">
        <Tr>
          {['Schule', 'Rolle', 'Proxy-Server', 'Aktive Kategorien', 'SafeSearch', 'Katalog'].map((t) => (
            <Th key={t}>{t}</Th>
          ))}
          <Th className="sticky right-0 z-20" />
        </Tr>
        {o.rows.map((row: Json) => {
          const groups = overviewGroups(row.conn, row.filter);
          const catalog = S.catalogs[row.conn.name];
          return (
            <Tr key={row.conn.name + '/' + row.inst.name} hover>
              <Td>{row.inst.school}</Td>
              <Td>{row.inst.role}</Td>
              <Td>{row.conn.display_name}</Td>
              <Td>
                <div className="flex flex-col gap-1">
                  {!(row.filter && row.filter.configured) ? <Muted>{filterText(row.inst)}</Muted> : null}
                  {groups.map((g: Json) => (
                    <div key={g.group.id} className="flex flex-wrap items-center gap-1 text-xs">
                      <strong>{g.group.label}</strong>
                      {' (' + g.items.length + '/' + g.total + '): '}
                      {g.items.map((i: Json) => (
                        <Tag key={i.label} kind={i.scheduled ? 'info' : 'success'} title={i.variant}>
                          {i.label + (i.variant ? ' *' : '') + (i.scheduled ? ' ⏱' : '')}
                        </Tag>
                      ))}
                    </div>
                  ))}
                  {row.filter && row.filter.problem ? (
                    <span>
                      <Tag kind="warning" title={filterProblemText(row.filter.problem)}>
                        Problem
                      </Tag>
                    </span>
                  ) : null}
                </div>
              </Td>
              <Td>{yesNo(safesearchOn(row.filter && row.filter.safesearch))}</Td>
              <Td>
                {catalog ? (
                  <Tag
                    kind={catalog.available ? (catalog.old ? 'warning' : 'success') : 'danger'}
                    wrap
                  >
                    {catalog.available ? F.timeText(catalog.checked || catalog.built, catalog.timezone) : 'fehlt'}
                  </Tag>
                ) : null}
              </Td>
              <Td className="sticky right-0 bg-[rgb(18,20,24)] text-right">
                <Btn
                  test={'btn-overview-filter-' + row.conn.name + '-' + row.inst.name}
                  small
                  icon="filter"
                  onClick={() => {
                    S.filterOverview = null;
                    openDetail(row.conn, row.inst, 'filter');
                  }}
                >
                  Filter
                </Btn>
              </Td>
            </Tr>
          );
        })}
      </Tbl>
      <p className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <Tag kind="success">an</Tag> <Tag kind="info">⏱ zeitgesteuert</Tag> * = andere Listen als empfohlen
      </p>
      {!o.rows.length ? <Alert kind="info">Keine Proxy-Instanzen.</Alert> : null}
    </Modal>
  );
}

// ------------------------------------------------------------------ own categories and sources
const NEW_CAT = () => ({ id: 'own_', label: '', description: '' });
const NEW_SRC = () => ({
  id: 'own-',
  name: '',
  url: 'https://',
  format: 'domains',
  category: '',
  license: '',
  min_entries: 10,
  max_mb: 50,
});

function openOwn(conn: Json) {
  S.own = { conn, data: null, newCat: NEW_CAT(), newSrc: NEW_SRC(), edit: null, errors: {} };
  loadOwn();
  loadCatalog(conn.name).then(render, () => null);
  render();
}

async function loadOwn() {
  const o = S.own;
  try {
    o.data = await api('GET', '/' + enc(o.conn.name) + '/catalog/custom');
  } catch (err) {
    o.error = errorText(err);
  }
  render();
}

async function addOwn(kind: 'categories' | 'sources') {
  const o = S.own;
  o.error = null;
  o.errors = {};
  const body = kind === 'categories' ? o.newCat : o.newSrc;
  try {
    await api('POST', '/' + enc(o.conn.name) + '/catalog/custom/' + kind, { body });
    toast(
      kind === 'categories'
        ? 'Eigene Kategorie angelegt.'
        : 'Eigene Quelle hinzugefügt; der Katalog wird im Hintergrund aktualisiert.',
      'success',
    );
    if (kind === 'categories') {
      o.newCat = NEW_CAT();
    } else {
      o.newSrc = NEW_SRC();
    }
    loadOwn();
    loadCatalog(o.conn.name).then(render, () => null);
  } catch (err) {
    o.errors = fieldErrors(err);
    o.error = errorText(err);
    render();
  }
}

async function removeOwn(kind: string, id: string) {
  const o = S.own;
  if (
    !(await confirmBox(
      'Wirklich entfernen? Instanzen, die eine eigene Kategorie nutzen, ignorieren sie danach.',
      'Entfernen',
      { danger: true },
    ))
  ) {
    return;
  }
  try {
    await api('DELETE', '/' + enc(o.conn.name) + '/catalog/custom/' + kind + '/' + enc(id), { body: {} });
    loadOwn();
    loadCatalog(o.conn.name).then(render, () => null);
  } catch (err) {
    o.error = errorText(err);
    render();
  }
}

async function editOwnDomains(cat: Json) {
  const o = S.own;
  try {
    const data = await api(
      'GET',
      '/' + enc(o.conn.name) + '/catalog/custom/categories/' + enc(cat.id) + '/domains',
    );
    o.edit = { id: cat.id, label: cat.label, text: (data.domains || []).join('\n') };
  } catch (err) {
    o.error = errorText(err);
  }
  render();
}

async function saveOwnDomains() {
  const o = S.own;
  const domains = String(o.edit.text || '')
    .split(/[\s,]+/)
    .filter((x) => x);
  try {
    await api('PUT', '/' + enc(o.conn.name) + '/catalog/custom/categories/' + enc(o.edit.id) + '/domains', {
      body: { domains },
    });
    toast('Liste gespeichert; wirkt nach spätestens etwa einer Minute in jeder Instanz, die sie nutzt.', 'success');
    o.edit = null;
    loadOwn();
  } catch (err) {
    o.error = errorText(err);
    render();
  }
}

function OwnDialog() {
  const o = S.own;
  if (!o) {
    return null;
  }
  const catalog = S.catalogs[o.conn.name] || {};
  const e = o.errors || {};
  const cats: Json[] = (o.data && o.data.categories) || [];
  const srcs: Json[] = (o.data && o.data.sources) || [];
  const close = () => {
    S.own = null;
    render();
  };
  return (
    <Modal
      test="dlg-own"
      title={'Eigene Listen – ' + o.conn.display_name}
      onClose={close}
      size="lg"
      footer={
        <Btn test="btn-own-close" kind="flat" large onClick={close}>
          Schließen
        </Btn>
      }
    >
      {o.error ? <Alert kind="danger">{o.error}</Alert> : null}
      <h3 className="text-base font-bold">
        {'Eigene Kategorien '}
        <small className="text-xs font-normal text-muted-foreground">
          eine Domainliste der Schul-IT, wirkt nach spätestens etwa einer Minute, nutzbar wie jede Kategorie
        </small>
      </h3>
      {cats.length ? (
        <Tbl test="table-own-categories">
          {cats.map((c) => (
            <Tr key={c.id} hover>
              <Td>
                <strong>{c.label}</strong> <Code>{c.id}</Code>
                <br />
                <small className="text-muted-foreground">{c.description || ''}</small>
              </Td>
              <Td>{F.int(c.domains) + ' Domains'}</Td>
              <Td className="whitespace-nowrap text-right">
                <span className="inline-flex gap-1.5">
                  <Btn test={'btn-own-edit-' + c.id} small icon="edit" onClick={() => editOwnDomains(c)}>
                    Domains bearbeiten
                  </Btn>
                  <Btn
                    test={'btn-own-remove-cat-' + c.id}
                    small
                    kind="danger"
                    icon="trash"
                    title="Entfernen"
                    onClick={() => removeOwn('categories', c.id)}
                  />
                </span>
              </Td>
            </Tr>
          ))}
        </Tbl>
      ) : null}
      {o.edit ? (
        <Panel test="panel-own-edit" header={o.edit.label + ': eine Domain pro Zeile (mit allen Subdomains)'}>
          <div className="flex flex-col gap-2">
            <Textarea
              data-test="in-own-domains"
              rows={8}
              className="min-h-40 font-mono text-sm"
              value={o.edit.text}
              onChange={(ev) => {
                o.edit.text = ev.target.value;
                render();
              }}
            />
            <div>
              <Btn test="btn-own-save-domains" kind="primary" small icon="save" onClick={saveOwnDomains}>
                Liste speichern
              </Btn>
            </div>
          </div>
        </Panel>
      ) : null}
      <Toolbar>
        <TextIn test="in-own-cat-id" obj={o.newCat} k="id" placeholder="own_name" className="w-36" />
        <TextIn test="in-own-cat-label" obj={o.newCat} k="label" placeholder="Name" className="w-44" />
        <TextIn
          test="in-own-cat-description"
          obj={o.newCat}
          k="description"
          placeholder="Beschreibung (optional)"
          className="w-72"
        />
        <Btn test="btn-own-add-category" small icon="plus" onClick={() => addOwn('categories')}>
          Kategorie anlegen
        </Btn>
      </Toolbar>
      <h3 className="text-base font-bold">
        {'Eigene Quellen '}
        <small className="text-xs font-normal text-muted-foreground">
          eine Liste im Internet (nur https), bei jeder Katalog-Aktualisierung geladen und geprüft wie die
          mitgelieferten
        </small>
      </h3>
      {srcs.length ? (
        <Tbl test="table-own-sources">
          {srcs.map((s) => (
            <Tr key={s.id} hover>
              <Td>
                <strong>{s.name}</strong> <Code>{s.id}</Code>
                <br />
                <small className="break-all text-muted-foreground">{s.url}</small>
              </Td>
              <Td>{((catalog.byId || {})[s.category] || {}).label || s.category}</Td>
              <Td>
                <small>{s.license}</small>
              </Td>
              <Td className="text-right">
                <Btn
                  test={'btn-own-remove-src-' + s.id}
                  small
                  kind="danger"
                  icon="trash"
                  title="Entfernen"
                  onClick={() => removeOwn('sources', s.id)}
                />
              </Td>
            </Tr>
          ))}
        </Tbl>
      ) : null}
      <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
        <Field label="Kennung" error={e.id}>
          <TextIn test="in-own-src-id" obj={o.newSrc} k="id" />
        </Field>
        <Field label="Name" error={e.name}>
          <TextIn test="in-own-src-name" obj={o.newSrc} k="name" />
        </Field>
        <Field label="Lizenz der Liste" error={e.license}>
          <TextIn test="in-own-src-license" obj={o.newSrc} k="license" placeholder="z. B. CC BY-SA 4.0" />
        </Field>
      </div>
      <Field label="URL (https)" error={e.url}>
        <TextIn test="in-own-src-url" obj={o.newSrc} k="url" />
      </Field>
      <div className="grid grid-cols-1 gap-3 md:grid-cols-4">
        <Field label="Format">
          <Sel
            test="sel-own-src-format"
            obj={o.newSrc}
            k="format"
            className="w-full"
            options={[
              ['domains', 'eine Domain pro Zeile'],
              ['hosts', 'hosts-Datei'],
              ['wildcard', 'Wildcard (*.example.org)'],
              ['adblock', 'Adblock (||example.org^)'],
              ['rpz', 'RPZ'],
            ]}
          />
        </Field>
        <Field label="Kategorie" error={e.category}>
          <Sel
            test="sel-own-src-category"
            obj={o.newSrc}
            k="category"
            className="w-full"
            options={([['', '–']] as [string, string][]).concat(
              (catalog.categories || []).map((c: Json) => [c.id, c.label] as [string, string]),
            )}
          />
        </Field>
        <Field label="Min. Einträge" error={e.min_entries}>
          <TextIn test="in-own-src-min" obj={o.newSrc} k="min_entries" type="number" />
        </Field>
        <Field label="Max. MB" error={e.max_mb}>
          <TextIn test="in-own-src-max" obj={o.newSrc} k="max_mb" type="number" />
        </Field>
      </div>
      <div>
        <Btn test="btn-own-add-source" small icon="plus" onClick={() => addOwn('sources')}>
          Quelle hinzufügen
        </Btn>
      </div>
      <p className="text-xs text-muted-foreground">
        Nur Listen, deren Lizenz die automatische Nutzung durch die Schule erlaubt; ein Download mit weniger als den
        Mindesteinträgen oder eine Liste, die um die Hälfte schrumpft, wird abgelehnt und der alte Katalog bleibt.
      </p>
    </Modal>
  );
}

export function FilterDialogs() {
  return (
    <>
      <BulkDialog />
      <OverviewDialog />
      <OwnDialog />
    </>
  );
}
