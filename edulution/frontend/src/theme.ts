// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Inside edulution (app type "frame", same origin) the pages take edulution's theme: the class
// `light` or `dark` that edulution sets on its own <html> (useThemeStore), followed live, and a
// transparent background so edulution's own background shows through, as on its native pages.
// Standalone (or if the parent cannot be read) they stay dark, edulution's default.
const root = document.documentElement;

function apply(light: boolean): void {
  root.classList.toggle('light', light);
  root.classList.toggle('dark', !light);
}

try {
  if (window.parent !== window) {
    const parent = window.parent.document.documentElement;
    root.classList.add('in-frame');
    const sync = () => apply(parent.classList.contains('light'));
    sync();
    new MutationObserver(sync).observe(parent, { attributes: true, attributeFilter: ['class'] });
  }
} catch {
  // another origin: keep the default theme
}
