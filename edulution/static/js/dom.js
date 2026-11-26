// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// A tiny DOM builder for the two pages of the edulution plugin. No framework, no innerHTML:
// every text from the server becomes a text node (the page runs under a strict CSP and shows
// names, domains and messages that come from the proxies and the AD).
//
// The pages keep their state in a plain object and rebuild their DOM from it after every change
// (mount). Focus, caret and the scroll position of marked areas survive a rebuild, so an input
// can re-render on every keystroke.

const SVG_NS = 'http://www.w3.org/2000/svg';

function append(el, child) {
    if (child === null || child === undefined || child === false || child === true) {
        return;
    }
    if (Array.isArray(child)) {
        child.forEach((c) => append(el, c));
        return;
    }
    if (child instanceof Node) {
        el.appendChild(child);
        return;
    }
    el.appendChild(document.createTextNode(String(child)));
}

// h('button', {class: 'btn', test: 'btn-x', on: {click: fn}, disabled: true}, 'Text', ...)
//   class   string or array (falsy entries dropped)
//   test    the data-test attribute (stable hooks for the browser test)
//   on      {event: handler}
//   attrs   raw attributes (aria-*, for, ...)
//   style   object, set through CSSOM (allowed by the CSP, unlike style="")
//   value   set after the children (a <select> needs its options first)
//   others  DOM properties (type, placeholder, href, title, checked, disabled, min, max, ...)
export function h(tag, props, ...children) {
    const el = document.createElement(tag);
    const p = props || {};
    let value;
    let hasValue = false;
    Object.keys(p).forEach((key) => {
        const v = p[key];
        if (v === undefined) {
            return;
        }
        if (key === 'class') {
            const list = Array.isArray(v) ? v.filter(Boolean).join(' ') : v;
            if (list) {
                el.className = list;
            }
        } else if (key === 'test') {
            if (v) {
                el.setAttribute('data-test', v);
            }
        } else if (key === 'on') {
            Object.keys(v).forEach((ev) => el.addEventListener(ev, v[ev]));
        } else if (key === 'attrs') {
            Object.keys(v).forEach((a) => {
                if (v[a] !== null && v[a] !== undefined && v[a] !== false) {
                    el.setAttribute(a, v[a] === true ? '' : String(v[a]));
                }
            });
        } else if (key === 'style') {
            Object.assign(el.style, v);
        } else if (key === 'value') {
            value = v;
            hasValue = true;
        } else {
            el[key] = v;
        }
    });
    append(el, children);
    if (hasValue) {
        el.value = value === null ? '' : value;
    }
    return el;
}

// A small inline icon (stroke paths, 16x16 viewBox 0 0 24 24); unknown names render nothing.
const ICONS = {
    plus: 'M12 5v14M5 12h14',
    sync: 'M20 11a8 8 0 0 0-14.9-3.9M4 4v4h4M4 13a8 8 0 0 0 14.9 3.9M20 20v-4h-4',
    trash: 'M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13',
    edit: 'M4 20h4L19 9l-4-4L4 16v4z',
    play: 'M7 4l13 8-13 8z',
    stop: 'M6 6h12v12H6z',
    back: 'M15 5l-7 7 7 7',
    next: 'M9 5l7 7-7 7',
    down: 'M6 9l6 6 6-6',
    right: 'M9 6l6 6-6 6',
    key: 'M14 10a4 4 0 1 0-4 4l1 1h2v2h2v2h3v-3l-4-4z',
    filter: 'M4 5h16l-6 8v6l-4-2v-4z',
    server: 'M4 4h16v6H4zM4 14h16v6H4z',
    link: 'M10 14a4 4 0 0 0 6 0l3-3a4 4 0 0 0-6-6l-1 1M14 10a4 4 0 0 0-6 0l-3 3a4 4 0 0 0 6 6l1-1',
    search: 'M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4',
    info: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 11v6M12 7v1',
    warn: 'M12 3l10 18H2zM12 10v5M12 18v1',
    clock: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 7v5l3 3',
    check: 'M5 12l5 5 9-10',
    x: 'M6 6l12 12M18 6L6 18',
    dots: 'M5 12h.01M12 12h.01M19 12h.01',
    save: 'M5 4h11l3 3v13H5zM8 4v5h7V4M8 20v-6h8v6',
    download: 'M12 4v11M7 10l5 5 5-5M5 20h14',
    undo: 'M9 14L4 9l5-5M4 9h10a6 6 0 0 1 0 12h-3',
    copy: 'M8 8h11v11H8zM5 16V5h11',
    magic: 'M4 20L16 8M14 4v3M18 6h3M19 10v2M10 4h2',
    shield: 'M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z',
    users: 'M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM2 21v-1a6 6 0 0 1 12 0v1M16 3a4 4 0 0 1 0 8M22 21v-1a6 6 0 0 0-4-5.6',
    child: 'M12 2a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM7 22l2-9h6l2 9M6 11l6 2 6-2',
    finger: 'M12 3a8 8 0 0 0-8 8v3M20 11a8 8 0 0 0-8-8M8 21v-8a4 4 0 0 1 8 0v4M12 13v8M16 21v-1',
    list: 'M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01',
    csv: 'M6 3h9l4 4v14H6zM9 13h6M9 17h6',
    folder: 'M3 6h6l2 2h10v11H3z',
};

export function icon(name, cls) {
    const path = ICONS[name];
    if (!path) {
        return null;
    }
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('class', 'icon' + (cls ? ' ' + cls : ''));
    svg.setAttribute('aria-hidden', 'true');
    const p = document.createElementNS(SVG_NS, 'path');
    p.setAttribute('d', path);
    svg.appendChild(p);
    return svg;
}

export function spinner(show) {
    return show === false ? null : h('span', {class: 'spinner', attrs: {role: 'status', 'aria-label': 'lädt'}});
}

// ------------------------------------------------------------------ mount with focus keeping
// Rebuilds `root` from build(); the focused element (by its data-test) gets focus and caret
// back, and every element marked data-keep-scroll keeps its scroll position.
export function mount(root, build) {
    const active = document.activeElement;
    let focusKey = null;
    let caret = null;
    if (active && root.contains(active) && active.getAttribute) {
        focusKey = active.getAttribute('data-test');
        try {
            if (typeof active.selectionStart === 'number') {
                caret = [active.selectionStart, active.selectionEnd];
            }
        } catch (e) {
            caret = null;  // number inputs have no selection
        }
    }
    const scrolls = {};
    root.querySelectorAll('[data-keep-scroll]').forEach((el) => {
        scrolls[el.getAttribute('data-keep-scroll')] = [el.scrollTop, el.scrollLeft];
    });
    const fresh = build();
    root.replaceChildren(...(Array.isArray(fresh) ? fresh.flat(Infinity).filter(Boolean) : [fresh]));
    root.querySelectorAll('[data-keep-scroll]').forEach((el) => {
        const s = scrolls[el.getAttribute('data-keep-scroll')];
        if (s) {
            el.scrollTop = s[0];
            el.scrollLeft = s[1];
        }
    });
    if (focusKey) {
        const again = root.querySelector('[data-test="' + CSS.escape(focusKey) + '"]');
        if (again && typeof again.focus === 'function') {
            again.focus({preventScroll: true});
            if (caret) {
                try {
                    again.setSelectionRange(caret[0], caret[1]);
                } catch (e) {
                    // not a text field
                }
            }
        }
    }
}

// ------------------------------------------------------------------ dialogs
// A modal: header, a body that scrolls, a footer that stays in view (1366x768). `size` 'lg'.
export function dialog(test, title, body, footer, size) {
    return h('div', {class: 'overlay', test: test + '-overlay'},
        h('div', {class: ['dialog', size === 'lg' ? 'dialog-lg' : ''], test,
            attrs: {role: 'dialog', 'aria-modal': 'true'}},
        h('div', {class: 'dialog-header'}, h('h2', {}, title)),
        h('div', {class: 'dialog-body', attrs: {'data-keep-scroll': test + '-body'}}, body),
        h('div', {class: 'dialog-footer'}, footer)));
}

// ------------------------------------------------------------------ toasts
let toastBox = null;
export function toast(text, kind) {
    if (!toastBox) {
        toastBox = h('div', {class: 'toasts', attrs: {'aria-live': 'polite'}});
        document.body.appendChild(toastBox);
    }
    const item = h('div', {class: ['toast', 'toast-' + (kind || 'info')], test: 'toast-' + (kind || 'info')},
        h('span', {}, String(text || '')),
        h('button', {type: 'button', class: 'toast-close', title: 'Schließen', test: 'btn-toast-close',
            on: {click: () => item.remove()}}, '×'));
    toastBox.appendChild(item);
    setTimeout(() => item.remove(), kind === 'error' ? 12000 : 6000);
}

// a text field bound to obj[key]; every keystroke updates the object and calls onInput
export function textInput(test, obj, key, opts) {
    const o = opts || {};
    return h('input', {
        class: ['input', o.class], test, type: o.type || 'text', value: obj[key] === undefined || obj[key] === null ? '' : obj[key],
        placeholder: o.placeholder || '', disabled: !!o.disabled, autocomplete: o.autocomplete || 'off',
        min: o.min, max: o.max, readOnly: !!o.readOnly,
        on: {
            input: (e) => {
                obj[key] = o.type === 'number' ? (e.target.value === '' ? '' : Number(e.target.value)) : e.target.value;
                if (o.onInput) {
                    o.onInput(e);
                }
            },
            keydown: (e) => {
                if (e.key === 'Enter' && o.onEnter) {
                    e.preventDefault();
                    o.onEnter(e);
                }
            },
        },
    });
}

export function checkbox(test, obj, key, label, onChange, disabled) {
    return h('label', {class: 'check'},
        h('input', {type: 'checkbox', test, checked: !!obj[key], disabled: !!disabled,
            on: {change: (e) => {
                obj[key] = e.target.checked;
                if (onChange) {
                    onChange(e);
                }
            }}}),
        ' ', label);
}

export function select(test, obj, key, options, onChange, cls) {
    return h('select', {class: ['input', cls], test, value: obj[key] === undefined || obj[key] === null ? '' : obj[key],
        on: {change: (e) => {
            obj[key] = e.target.value;
            if (onChange) {
                onChange(e);
            }
        }}},
    options.map((o) => h('option', {value: o[0]}, o[1])));
}

export function field(label, control, help, error) {
    return h('div', {class: ['field', error ? 'has-error' : '']},
        label ? h('label', {class: 'field-label'}, label) : null,
        control,
        error ? h('div', {class: 'help error'}, error) : (help ? h('div', {class: 'help'}, help) : null));
}

export function button(test, label, onClick, opts) {
    const o = opts || {};
    return h('button', {type: 'button', class: ['btn', o.kind ? 'btn-' + o.kind : 'btn-default', o.small ? 'btn-sm' : '', o.class],
        test, disabled: !!o.disabled, title: o.title || '', on: {click: onClick}},
    o.icon ? icon(o.icon) : null, label ? (o.icon ? ' ' : '') : null, label);
}

export function label(text, kind, opts) {
    const o = opts || {};
    return h('span', {class: ['label', 'label-' + (kind || 'default'), o.class], title: o.title || '', test: o.test}, text);
}

export function alert(kind, ...children) {
    return h('div', {class: ['alert', 'alert-' + kind]}, ...children);
}
