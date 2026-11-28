// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// What every page loads first: the CSP nonce, edulution's fonts (Lato, bundled files) and
// theme, and FontAwesome without its own <style> injection (its CSS is in styles.css).
import './csp';
import './theme';
import '@edulution-io/ui-kit/styles/fonts';
import { config } from '@fortawesome/fontawesome-svg-core';
import './styles.css';

config.autoAddCss = false;
