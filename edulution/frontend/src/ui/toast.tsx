// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Toasts in the style of edulution's toaster (glass panel, coloured icon, round close button).
// edulution uses sonner, which inserts a <style> element without a nonce; the plugin's CSP
// forbids that, so this is a small toaster of its own.
import { useSyncExternalStore } from 'react';
import { FontAwesomeIcon } from '@fortawesome/react-fontawesome';
import {
  faCircleCheck,
  faCircleInfo,
  faCircleXmark,
  faTriangleExclamation,
  faXmark,
} from '@fortawesome/free-solid-svg-icons';
import { cn } from '@edulution-io/ui-kit';

export type ToastKind = 'success' | 'info' | 'warning' | 'error';

interface Item {
  id: number;
  text: string;
  kind: ToastKind;
}

let items: Item[] = [];
let nextId = 1;
const listeners = new Set<() => void>();

function emit(): void {
  listeners.forEach((l) => l());
}

function remove(id: number): void {
  items = items.filter((i) => i.id !== id);
  emit();
}

export function toast(text: string, kind?: ToastKind): void {
  const k = kind || 'info';
  const item = { id: nextId++, text: String(text || ''), kind: k };
  items = [...items, item];
  emit();
  setTimeout(() => remove(item.id), k === 'error' ? 12000 : 6000);
}

const ICON = { success: faCircleCheck, info: faCircleInfo, warning: faTriangleExclamation, error: faCircleXmark };
const ICON_CLASS = {
  success: 'text-colorSuccess',
  info: 'text-ciDarkBlue',
  warning: 'text-colorWarning',
  error: 'text-destructive',
};

export function Toaster() {
  const list = useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => items,
  );
  return (
    // pointer-events: an open modal dialog turns them off for the rest of the page
    <div
      aria-live="polite"
      className="fixed bottom-4 right-4 z-[100] flex w-[min(380px,calc(100vw-2rem))] flex-col gap-2"
      style={{ pointerEvents: 'auto' }}
      onPointerDownCapture={(e) => e.stopPropagation()}
    >
      {list.map((t) => (
        <div
          key={t.id}
          data-test={'toast-' + t.kind}
          className="liquid-glass liquid-glass-panel relative flex w-full items-start gap-3 rounded-lg p-4 pr-9 text-foreground"
        >
          <FontAwesomeIcon icon={ICON[t.kind]} className={cn('mt-0.5 h-4 w-4 shrink-0', ICON_CLASS[t.kind])} />
          <span className="whitespace-pre-line text-sm">{t.text}</span>
          <button
            type="button"
            title="Schließen"
            data-test="btn-toast-close"
            className="absolute right-2 top-2 flex h-6 w-6 items-center justify-center rounded-full bg-foreground/10 text-foreground hover:bg-foreground/20"
            onClick={() => remove(t.id)}
          >
            <FontAwesomeIcon icon={faXmark} className="h-3 w-3" />
          </button>
        </div>
      ))}
    </div>
  );
}
