// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Each page keeps its state in one plain object (as the WebUI controllers do) and calls render()
// after a change; the page's root component subscribes with useRendered() and draws the whole
// page from that object. Small pages, few rows: one re-render per change is cheap and keeps the
// logic a straight port of the tested vanilla code.
import { useSyncExternalStore } from 'react';

let version = 0;
const listeners = new Set<() => void>();

export function render(): void {
  version += 1;
  listeners.forEach((l) => l());
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useRendered(): number {
  return useSyncExternalStore(subscribe, () => version);
}
