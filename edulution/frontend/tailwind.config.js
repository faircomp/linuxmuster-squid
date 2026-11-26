// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// edulution's own preset (the one its frontend uses, libs/ui-kit/tailwind.config of 2.3.117),
// plus tailwindcss-animate for the dialog/sheet animations, as edulution's frontend has it.
import uiKit from '@edulution-io/ui-kit/tailwind.config';
import animate from 'tailwindcss-animate';

export default {
  presets: [uiKit],
  darkMode: ['class'],
  content: ['./*.html', './src/**/*.{ts,tsx}', './node_modules/@edulution-io/ui-kit/**/*.js'],
  theme: {
    extend: {
      // text colours with WCAG AA contrast in both themes (src/styles.css, cold check MA1)
      colors: {
        ok: 'rgb(var(--lmn-ok) / <alpha-value>)',
        warn: 'rgb(var(--lmn-warn) / <alpha-value>)',
        bad: 'rgb(var(--lmn-bad) / <alpha-value>)',
        link: 'rgb(var(--lmn-link) / <alpha-value>)',
      },
    },
  },
  plugins: [animate],
};
