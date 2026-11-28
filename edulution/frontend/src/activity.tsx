// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
import './base';
import { createRoot } from 'react-dom/client';
import { App, start } from './activity/App';

createRoot(document.getElementById('app')!).render(<App />);
start();
