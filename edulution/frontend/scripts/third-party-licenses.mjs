// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// dist/THIRD-PARTY-LICENSES.txt: name, version, licence and licence text of every npm package
// that can end up in the bundle (the production closure of package-lock.json, plus vite, whose
// preload helper is part of the output). Sorted, no dates: two builds write the same file.
import { readFileSync, readdirSync, writeFileSync, existsSync } from 'node:fs';
import { join } from 'node:path';

const lock = JSON.parse(readFileSync('package-lock.json', 'utf8'));
const entries = Object.entries(lock.packages)
  .filter(([path, meta]) => path.startsWith('node_modules/') && (!meta.dev || path === 'node_modules/vite'))
  .filter(([path]) => existsSync(path))
  .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));

const out = [
  'Third-party software bundled in the pages of linuxmuster-squid-edulution',
  '(the pages as a whole: GPL-3.0-or-later combined with AGPL-3.0-or-later parts, GPLv3 section 13;',
  ' corresponding source: https://github.com/faircomp/linuxmuster-squid, edulution/frontend/ and',
  ' its package-lock.json; @edulution-io/ui-kit: https://github.com/edulution-io/ui-kit)',
  '',
];
for (const [path, meta] of entries) {
  const pkg = JSON.parse(readFileSync(join(path, 'package.json'), 'utf8'));
  const files = readdirSync(path, { withFileTypes: true })
    .filter((d) => d.isFile() && /^(licen[cs]e|copying|notice)/i.test(d.name))
    .map((d) => d.name)
    .sort();
  out.push('='.repeat(78), `${pkg.name} ${pkg.version} — ${pkg.license ?? meta.license ?? 'UNKNOWN'}`, '='.repeat(78));
  if (!files.length) {
    out.push(`(no licence file in the package; declared licence: ${pkg.license ?? 'UNKNOWN'})`, '');
  }
  for (const f of files) {
    out.push(`--- ${f}`, readFileSync(join(path, f), 'utf8').trimEnd(), '');
  }
}
writeFileSync(join('dist', 'THIRD-PARTY-LICENSES.txt'), out.join('\n') + '\n');
console.log(`THIRD-PARTY-LICENSES.txt: ${entries.length} packages`);

// dist/build-info.json: the ui-kit version the pages are built with (doctor names it and warns
// when edulution runs another version, ANLEITUNG section 8).
const uiKit = lock.packages['node_modules/@edulution-io/ui-kit'];
writeFileSync(
  join('dist', 'build-info.json'),
  JSON.stringify({ 'ui-kit': uiKit.version, react: lock.packages['node_modules/react'].version }) + '\n',
);
