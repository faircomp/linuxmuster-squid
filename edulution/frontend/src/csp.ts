// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Radix' scroll lock (react-style-singleton) inserts <style> elements. The plugin's CSP allows
// styles from 'self' and from one nonce per page answer, which the server writes into
// <meta property="csp-nonce"> and the header; get-nonce hands it to the library. Imported
// first by every page, before any component.
import { setNonce } from 'get-nonce';

const meta = document.querySelector('meta[property="csp-nonce"]');
const nonce = meta?.getAttribute('content') ?? '';
if (nonce && nonce !== '__CSP_NONCE__') {
  setNonce(nonce);
}
