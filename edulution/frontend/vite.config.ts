// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Two pages (manage.html, activity.html), relative asset paths: the plugin serves a page at
// /plugin/lmn-squid/<page>/ and its assets at <page>/assets/... (server.py). No inline script,
// no inline style: the CSP of the plugin is script-src 'self' and style-src 'self' + a nonce
// for the style elements some UI libraries insert (src/csp.ts).
import { resolve } from 'node:path';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

export default defineConfig({
  base: './',
  plugins: [react()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    assetsInlineLimit: 0, // no data: URLs for scripts; fonts and images as files
    sourcemap: false,
    // React, Radix and framer-motion in one shared chunk (~720 kB, 224 kB gzip): the ui-kit is
    // one bundle that does not tree-shake further; loaded once per page, from the plugin.
    chunkSizeWarningLimit: 900,
    rollupOptions: {
      input: {
        manage: resolve(__dirname, 'manage.html'),
        activity: resolve(__dirname, 'activity.html'),
      },
    },
  },
});
