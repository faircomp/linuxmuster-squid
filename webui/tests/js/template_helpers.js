// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Lab 2026-11-25, B2: a function the template evaluates on every digest threw on an undefined
// argument (stateText(detail.inst) while no instance page was open); each throw became an
// error toast, the toast a new digest: "infdig", the page never started. Every function a
// template evaluates in a binding (not in ng-click and the like) must therefore answer on the
// freshly started page with undefined arguments, and a function an ng-repeat iterates must
// return the same collection twice (no new array per digest).
'use strict';
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const PARTIALS = path.join(__dirname, '..', '..', 'lmn_squid', 'resources', 'partial');
const EVALUATED = /(?:ng[:-](?:show|hide|if|class|style|repeat|disabled|readonly|checked|selected|href|src|bind|switch|options|value|attr-[a-z-]+)|class|title|href|style|value|placeholder)="([^"]*)"|\{\{([^}]*)\}\}/g;

function evaluatedCalls(files) {
    const any = new Set();
    const repeated = new Set();
    files.forEach((f) => {
        const text = fs.readFileSync(path.join(PARTIALS, f), 'utf8');
        let m;
        while ((m = EVALUATED.exec(text)) !== null) {
            const expr = m[1] !== undefined ? m[1] : m[2];
            const isRepeat = /^ng[:-]repeat=/.test(m[0]);
            (expr.match(/\b([A-Za-z_$][\w$]*)\s*\(/g) || []).forEach((call) => {
                const name = call.replace(/\s*\($/, '');
                any.add(name);
                if (isRepeat) { repeated.add(name); }
            });
        }
    });
    return {any, repeated};
}

module.exports = function checkTemplateHelpers(scope, files, label) {
    const {any, repeated} = evaluatedCalls(files);
    const checked = [];
    const failed = [];
    any.forEach((name) => {
        if (typeof scope[name] !== 'function') { return; }
        checked.push(name);
        [[], [undefined, undefined, undefined]].forEach((args) => {
            try {
                scope[name](...args);
            } catch (e) {
                failed.push(`${name}(${args.length ? 'undefined' : ''}): ${e.message}`);
            }
        });
        if (repeated.has(name)) {
            try {
                const a = scope[name]();
                if (a !== null && typeof a === 'object' && scope[name]() !== a) {
                    failed.push(`${name}(): a new collection per digest in ng-repeat`);
                }
            } catch (e) { /* reported above */ }
        }
    });
    assert.deepStrictEqual(failed, [], `${label}: template helpers that fail on the started page`);
    assert.ok(checked.length > 5, `${label}: template helpers found (${checked.length})`);
    return checked;
};
