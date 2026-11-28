// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// The building blocks of both pages, on top of @edulution-io/ui-kit and in edulution's
// patterns: header with icon/title/description, glass section cards, its table, tabs, dialog
// layout (title, scrolling body, footer buttons, never taller than the window), buttons,
// inputs, checkboxes, drop-down menus. `test` is the data-test attribute of the browser test.
import { BASE } from '../lib/api';
import React, { useCallback } from 'react';
import { FontAwesomeIcon } from '@fortawesome/react-fontawesome';
import type { IconDefinition } from '@fortawesome/fontawesome-svg-core';
import {
  faArrowsRotate,
  faCheck,
  faChevronDown,
  faChevronLeft,
  faChevronRight,
  faChild,
  faCircleCheck,
  faCircleInfo,
  faCircleXmark,
  faClock,
  faCopy,
  faDownload,
  faEllipsis,
  faFileCsv,
  faFilter,
  faFingerprint,
  faFloppyDisk,
  faKey,
  faLink,
  faList,
  faMagnifyingGlass,
  faPen,
  faPlay,
  faPlus,
  faServer,
  faShieldHalved,
  faTrash,
  faTriangleExclamation,
  faUsers,
  faWandMagicSparkles,
  faXmark,
} from '@fortawesome/free-solid-svg-icons';
import {
  Button,
  Checkbox,
  CircleLoader,
  cn,
  Dialog,
  DialogContent,
  DialogTitle,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
  Input,
  INPUT_BASE_CLASSES,
  SectionCard,
  Table,
  TableCell,
  TableHead,
  TableRow,
  Tabs,
  TabsList,
  TabsTrigger,
} from '@edulution-io/ui-kit';
import type { ButtonVariant } from '@edulution-io/ui-kit';
import { render } from '../lib/store';

// ------------------------------------------------------------------ icons
const ICONS: Record<string, IconDefinition> = {
  plus: faPlus,
  sync: faArrowsRotate,
  trash: faTrash,
  edit: faPen,
  play: faPlay,
  back: faChevronLeft,
  next: faChevronRight,
  down: faChevronDown,
  right: faChevronRight,
  key: faKey,
  filter: faFilter,
  server: faServer,
  link: faLink,
  search: faMagnifyingGlass,
  info: faCircleInfo,
  warn: faTriangleExclamation,
  clock: faClock,
  check: faCheck,
  x: faXmark,
  dots: faEllipsis,
  save: faFloppyDisk,
  download: faDownload,
  copy: faCopy,
  magic: faWandMagicSparkles,
  shield: faShieldHalved,
  users: faUsers,
  child: faChild,
  finger: faFingerprint,
  list: faList,
  csv: faFileCsv,
  ok: faCircleCheck,
  error: faCircleXmark,
};

export type IconName = keyof typeof ICONS;

export function Icon({ name, className }: { name: IconName; className?: string }) {
  return <FontAwesomeIcon icon={ICONS[name]} className={cn('h-3.5 w-3.5', className)} aria-hidden="true" />;
}

// ------------------------------------------------------------------ buttons
export type Kind = 'primary' | 'danger' | 'success' | 'default' | 'flat';
const VARIANT: Record<Kind, ButtonVariant> = {
  primary: 'btn-collaboration',
  danger: 'btn-attention',
  success: 'btn-infrastructure',
  default: 'btn-outline',
  flat: 'btn-outline',
};

interface BtnProps {
  test?: string;
  onClick?: () => void;
  kind?: Kind;
  small?: boolean;
  large?: boolean;
  icon?: IconName;
  title?: string;
  disabled?: boolean;
  active?: boolean;
  className?: string;
  children?: React.ReactNode;
}

export const Btn = React.forwardRef<HTMLButtonElement, BtnProps & React.ButtonHTMLAttributes<HTMLButtonElement>>(
  ({ test, onClick, kind, small, large, icon, title, disabled, active, className, children, ...rest }, ref) => (
    <Button
      ref={ref}
      type="button"
      variant={VARIANT[kind || 'default']}
      size={small ? 'sm' : large ? 'lg' : 'md'}
      data-test={test}
      title={title || undefined}
      disabled={!!disabled}
      onClick={onClick}
      className={cn(
        'gap-1.5',
        // edulution's green button carries white text at 2.1:1; dark text reaches 8.6:1 (MA1)
        kind === 'success' && 'text-gray-950',
        !children && (small ? 'w-8 px-0' : 'w-9 px-0'),
        active && 'bg-primary text-primary-foreground hover:bg-primary',
        className,
      )}
      {...rest}
    >
      {icon ? <Icon name={icon} /> : null}
      {children}
    </Button>
  ),
);
Btn.displayName = 'Btn';

// an action link (a real anchor where the old page had one)
export function LinkBtn({
  test,
  onClick,
  href,
  title,
  className,
  children,
}: {
  test?: string;
  onClick: (e: React.MouseEvent<HTMLAnchorElement>) => void;
  href?: string;
  title?: string;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <a
      href={href || '#'}
      data-test={test}
      title={title || undefined}
      className={cn('cursor-pointer text-link hover:underline', className)}
      onClick={(e) => {
        if (!href) {
          e.preventDefault();
        }
        onClick(e);
      }}
    >
      {children}
    </a>
  );
}

// ------------------------------------------------------------------ labels, alerts, spinner
export type TagKind = 'success' | 'warning' | 'danger' | 'info' | 'default';
const TAG: Record<TagKind, string> = {
  success: 'border-colorSuccess/40 bg-colorSuccess/10 text-ok',
  warning: 'border-colorWarningLight/50 bg-colorWarningLight/10 text-warn',
  danger: 'border-colorDanger/60 bg-colorDanger/15 text-bad',
  info: 'border-primary/60 bg-primary/20 text-foreground',
  default: 'border-transparent bg-accent text-foreground',
};

export function Tag({
  kind,
  title,
  test,
  wrap,
  className,
  children,
}: {
  kind?: TagKind;
  title?: string;
  test?: string;
  wrap?: boolean;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <span
      data-test={test}
      title={title || undefined}
      className={cn(
        'inline-flex max-w-full items-center rounded-lg border px-2 py-0.5 text-xs font-semibold leading-5',
        wrap ? 'whitespace-normal' : 'whitespace-nowrap',
        TAG[kind || 'default'],
        className,
      )}
    >
      {children}
    </span>
  );
}

export function TagButton({ test, onClick, children }: { test: string; onClick: () => void; children: React.ReactNode }) {
  return (
    <button
      type="button"
      data-test={test}
      onClick={onClick}
      className={cn(
        'inline-flex items-center rounded-lg border px-2 py-0.5 text-xs font-semibold leading-5 hover:opacity-80',
        TAG.danger,
      )}
    >
      {children}
    </button>
  );
}

export type AlertKind = 'info' | 'warning' | 'danger' | 'success';
const ALERT: Record<AlertKind, { box: string; icon: IconName; iconClass: string }> = {
  info: { box: 'border-ciDarkBlue bg-ciDarkBlue/10 text-foreground', icon: 'info', iconClass: 'text-ciDarkBlue' },
  warning: {
    box: 'border-colorWarningLight bg-colorWarningLight/10 text-warn',
    icon: 'warn',
    iconClass: '',
  },
  danger: { box: 'border-colorDanger bg-colorDanger/10 text-bad', icon: 'error', iconClass: '' },
  success: { box: 'border-colorSuccess bg-colorSuccess/10 text-ok', icon: 'ok', iconClass: '' },
};

export function Alert({
  kind,
  test,
  className,
  children,
}: {
  kind: AlertKind;
  test?: string;
  className?: string;
  children: React.ReactNode;
}) {
  const a = ALERT[kind];
  return (
    <div
      data-test={test}
      role={kind === 'danger' ? 'alert' : undefined}
      className={cn('flex items-start gap-2.5 rounded-lg border px-3 py-2.5 text-sm', a.box, className)}
    >
      <Icon name={a.icon} className={cn('mt-0.5 h-4 w-4 shrink-0', a.iconClass)} />
      <div className="min-w-0 flex-1 [&_p+p]:mt-2">{children}</div>
    </div>
  );
}

export function Spinner({ show }: { show?: boolean }) {
  if (show === false) {
    return null;
  }
  return (
    <span role="status" aria-label="lädt" className="inline-flex shrink-0 items-center">
      <CircleLoader height="h-4" width="w-4" className="inline-block" />
    </span>
  );
}

export function Code({ children, test, className }: { children: React.ReactNode; test?: string; className?: string }) {
  return (
    <code
      data-test={test}
      className={cn('break-all rounded bg-accent px-1 py-0.5 font-mono text-xs text-foreground', className)}
    >
      {children}
    </code>
  );
}

export function Muted({ children, className }: { children: React.ReactNode; className?: string }) {
  return <span className={cn('text-muted-foreground', className)}>{children}</span>;
}

export function Toolbar({ children, className }: { children: React.ReactNode; className?: string }) {
  return <div className={cn('flex flex-wrap items-center gap-2', className)}>{children}</div>;
}

export function Right({ children }: { children: React.ReactNode }) {
  return <div className="ml-auto flex flex-wrap items-center gap-2">{children}</div>;
}

// ------------------------------------------------------------------ form controls
// Old-style bindings: the control writes obj[key] and re-renders the page.
export type Bag = Record<string, any>;

export function Field({
  label,
  help,
  error,
  className,
  children,
}: {
  label?: React.ReactNode;
  help?: React.ReactNode;
  error?: string | null;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <div className={cn('flex min-w-0 flex-col gap-1.5', className)}>
      {label ? <span className="text-sm font-bold leading-tight">{label}</span> : null}
      {children}
      {error ? (
        <span className="text-xs text-bad">{error}</span>
      ) : help ? (
        <span className="text-xs text-muted-foreground">{help}</span>
      ) : null}
    </div>
  );
}

interface TextInProps {
  test: string;
  obj: Bag;
  k: string;
  type?: 'text' | 'number' | 'password' | 'date';
  placeholder?: string;
  disabled?: boolean;
  readOnly?: boolean;
  autoComplete?: string;
  min?: number | string;
  max?: number | string;
  className?: string;
  onInput?: () => void;
  onEnter?: () => void;
  noRender?: boolean;
}

export function TextIn({
  test,
  obj,
  k,
  type,
  placeholder,
  disabled,
  readOnly,
  autoComplete,
  min,
  max,
  className,
  onInput,
  onEnter,
  noRender,
}: TextInProps) {
  const v = obj[k];
  return (
    <Input
      data-test={test}
      type={type || 'text'}
      value={v === undefined || v === null ? '' : v}
      placeholder={placeholder || ''}
      disabled={!!disabled}
      readOnly={!!readOnly}
      autoComplete={autoComplete || 'off'}
      min={min}
      max={max}
      className={cn('h-9', className)}
      onChange={(e) => {
        const raw = (e.target as { value: unknown }).value;
        obj[k] = type === 'number' ? (raw === '' ? '' : Number(raw)) : String(raw);
        if (onInput) {
          onInput();
        }
        if (!noRender) {
          render();
        }
      }}
      onKeyDown={(e) => {
        if (e.key === 'Enter' && onEnter) {
          e.preventDefault();
          onEnter();
        }
      }}
    />
  );
}

export function Check({
  test,
  obj,
  k,
  label,
  onChange,
  disabled,
}: {
  test: string;
  obj: Bag;
  k: string;
  label: string;
  onChange?: () => void;
  disabled?: boolean;
}) {
  return (
    <Checkbox
      data-test={test}
      checked={!!obj[k]}
      disabled={!!disabled}
      label={label}
      onCheckedChange={(c) => {
        obj[k] = c === true;
        if (onChange) {
          onChange();
        }
        render();
      }}
    />
  );
}

// A native <select> in the look of edulution's inputs (keyboard and screen readers for free).
export function Sel({
  test,
  obj,
  k,
  options,
  onChange,
  className,
  title,
  disabled,
}: {
  test: string;
  obj: Bag;
  k: string;
  options: [string, string][];
  onChange?: () => void;
  className?: string;
  title?: string;
  disabled?: boolean;
}) {
  const v = obj[k];
  return (
    <select
      data-test={test}
      title={title || undefined}
      disabled={!!disabled}
      value={v === undefined || v === null ? '' : v}
      className={cn(INPUT_BASE_CLASSES, 'liquid-glass-soft h-9 w-auto pr-8 text-foreground', className)}
      onChange={(e) => {
        obj[k] = e.target.value;
        if (onChange) {
          onChange();
        }
        render();
      }}
    >
      {options.map((o) => (
        <option key={o[0]} value={o[0]} className="bg-background text-foreground">
          {o[1]}
        </option>
      ))}
    </select>
  );
}

// ------------------------------------------------------------------ drop-down menus
export type MenuItem = [string, string, () => void, { danger?: boolean; title?: string }?] | 'divider' | null | false;

export function Menu({
  test,
  label,
  items,
  kind,
  small,
  disabled,
  title,
  alignStart,
  icon,
}: {
  test: string;
  label?: React.ReactNode;
  items: MenuItem[];
  kind?: Kind;
  small?: boolean;
  disabled?: boolean;
  title?: string;
  alignStart?: boolean;
  icon?: IconName;
}) {
  const list = items.filter((i) => i !== null && i !== false) as Exclude<MenuItem, null | false>[];
  return (
    <DropdownMenu modal={false}>
      <DropdownMenuTrigger asChild disabled={!!disabled}>
        <Btn test={test} kind={kind} small={small} title={title} icon={icon} disabled={disabled} aria-haspopup="true">
          {label}
          <Icon name="down" className="h-2.5 w-2.5 opacity-70" />
        </Btn>
      </DropdownMenuTrigger>
      <DropdownMenuContent data-test={test + '-items'} align={alignStart ? 'start' : 'end'} className="z-50 min-w-[14rem]">
        {list.map((i, idx) => {
          if (i === 'divider') {
            return <DropdownMenuSeparator key={'d' + idx} className="bg-foreground/15" />;
          }
          const [itemTest, text, fn, extra] = i;
          return (
            <DropdownMenuItem
              key={itemTest}
              data-test={itemTest}
              title={(extra && extra.title) || undefined}
              className={cn('py-2', extra && extra.danger && 'text-bad')}
              onSelect={() => {
                fn();
                render();
              }}
            >
              {text}
            </DropdownMenuItem>
          );
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

// ------------------------------------------------------------------ dialogs
// edulution's dialog layout: title, a body that scrolls, the footer buttons in view; at most
// 90 % of the window high (1366x768). Closing (X, Escape) calls onClose; a click beside the
// dialog does not close it (typed passwords and forms survive).
export function Modal({
  test,
  title,
  onClose,
  size,
  footer,
  children,
}: {
  test: string;
  title: string;
  onClose: () => void;
  size?: 'lg' | 'xl';
  footer: React.ReactNode;
  children: React.ReactNode;
}) {
  // the overlay (rendered by the ui-kit right before the content) keeps the old test hook
  const content = useCallback(
    (node: HTMLDivElement | null) => {
      const overlay = node && node.previousElementSibling;
      if (overlay) {
        overlay.setAttribute('data-test', test + '-overlay');
      }
    },
    [test],
  );
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) {
          onClose();
        }
      }}
    >
      <DialogContent
        ref={content}
        data-test={test}
        variant="primary"
        closeLabel="Schließen"
        aria-describedby={undefined}
        onPointerDownOutside={(e) => e.preventDefault()}
        onInteractOutside={(e) => e.preventDefault()}
        className={cn(
          'flex max-h-[min(90vh,740px)] flex-col overflow-hidden text-foreground',
          size === 'xl' ? 'max-w-6xl' : size === 'lg' ? 'max-w-4xl' : 'max-w-xl',
        )}
      >
        <DialogTitle className="shrink-0 pr-8 text-base font-bold leading-snug">{title}</DialogTitle>
        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto pr-1 text-sm scrollbar-thin">{children}</div>
        <div className="flex shrink-0 flex-wrap items-center justify-end gap-3 pt-2">{footer}</div>
      </DialogContent>
    </Dialog>
  );
}

// ------------------------------------------------------------------ cards, tables, tabs, header
export function Panel({
  test,
  header,
  className,
  bodyClassName,
  children,
}: {
  test?: string;
  header?: React.ReactNode;
  className?: string;
  bodyClassName?: string;
  children?: React.ReactNode;
}) {
  return (
    <SectionCard
      data-test={test}
      padding="compact"
      className={cn('min-w-0', className)}
      bodyClassName={cn(header ? 'pt-0' : '', bodyClassName)}
      header={
        header ? (
          <div className="flex flex-wrap items-center gap-2 px-4 py-3 text-sm font-semibold">{header}</div>
        ) : undefined
      }
    >
      {children}
    </SectionCard>
  );
}

export function Tbl({
  test,
  className,
  children,
}: {
  test?: string;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <div className="w-full min-w-0 overflow-x-auto scrollbar-thin">
      <Table data-test={test} className={cn('table-auto', className)}>
        <tbody>{children}</tbody>
      </Table>
    </div>
  );
}

export function Tr({
  test,
  className,
  hover,
  selected,
  children,
}: {
  test?: string;
  className?: string;
  hover?: boolean;
  selected?: boolean;
  children: React.ReactNode;
}) {
  return (
    <TableRow
      data-test={test}
      variant={hover ? 'default' : 'none'}
      data-state={selected ? 'selected' : undefined}
      className={cn('whitespace-normal border-b border-foreground/10', selected && 'bg-primary/25', className)}
    >
      {children}
    </TableRow>
  );
}

export function Th({ className, children }: { className?: string; children?: React.ReactNode }) {
  return (
    <TableHead className={cn('h-9 w-auto whitespace-nowrap text-xs font-bold uppercase tracking-wide', className)}>
      {children}
    </TableHead>
  );
}

// a header cell at the side of a row (property tables)
export function RowHead({ className, children }: { className?: string; children?: React.ReactNode }) {
  return <th className={cn('px-2 py-2 text-left align-top font-bold text-muted-foreground', className)}>{children}</th>;
}

export function Td({ className, children }: { className?: string; children?: React.ReactNode }) {
  return (
    <TableCell className={cn('h-auto whitespace-normal py-2 align-middle hover:bg-transparent', className)}>
      {children}
    </TableCell>
  );
}

export function TabBar({
  value,
  tabs,
  onChange,
  className,
}: {
  value: string;
  tabs: [string, string, string][]; // [value, data-test, text]
  onChange: (v: string) => void;
  className?: string;
}) {
  return (
    // manual: focus coming back to a tab (after a confirmation dialog) must not switch tabs
    <Tabs value={value} onValueChange={onChange} activationMode="manual">
      <TabsList className={className}>
        {tabs.map(([v, test, text]) => (
          <TabsTrigger key={v + test} value={v} data-test={test}>
            {text}
          </TabsTrigger>
        ))}
      </TabsList>
    </Tabs>
  );
}

// edulution's app header: icon, title, description on the left, actions on the right
export function PageHeader({
  icon,
  title,
  description,
  actions,
}: {
  icon: IconName;
  title: string;
  description?: React.ReactNode;
  actions?: React.ReactNode;
}) {
  return (
    <div className="flex min-h-[4.5rem] flex-wrap items-start gap-x-4 gap-y-2 pb-3 pt-4">
      <div className="flex min-w-0 flex-col">
        <div className="flex h-10 items-center gap-3">
          <Icon name={icon} className="h-7 w-7 text-link" />
          <h1 className="truncate text-lg font-semibold leading-none">{title}</h1>
        </div>
        {description ? <div className="mt-1 text-sm text-muted-foreground">{description}</div> : null}
      </div>
      {actions ? <div className="ml-auto flex min-h-10 items-center gap-2">{actions}</div> : null}
    </div>
  );
}

// The offer of the corresponding source (AGPL-3.0 section 13 for the bundled ui-kit, GPL-3.0
// for the rest; cold check ui-kit m1): on every page, small, as edulution's own footer line.
export const SOURCE_URL = 'https://github.com/faircomp/linuxmuster-squid';

export function PageFooter() {
  return (
    <footer
      data-test="page-footer"
      className="mt-6 flex flex-wrap gap-x-4 gap-y-1 border-t border-muted-light/40 pt-3 text-xs text-muted-foreground"
    >
      <span>linuxmuster-squid · Oberfläche mit @edulution-io/ui-kit (AGPL-3.0) · GPL-3.0-or-later</span>
      <a data-test="link-source" className="text-link hover:underline" href={SOURCE_URL} target="_blank" rel="noopener noreferrer">
        Quellcode
      </a>
      <a
        data-test="link-licenses"
        className="text-link hover:underline"
        href={BASE + '/static/THIRD-PARTY-LICENSES.txt'}
        target="_blank"
        rel="noopener"
      >
        Lizenzen der enthaltenen Bibliotheken
      </a>
    </footer>
  );
}

export function Page({ children }: { children: React.ReactNode }) {
  return (
    <div className="mx-auto flex w-full max-w-[1600px] flex-col gap-4 px-3 pb-10 md:px-6">
      {children}
      <PageFooter />
    </div>
  );
}
