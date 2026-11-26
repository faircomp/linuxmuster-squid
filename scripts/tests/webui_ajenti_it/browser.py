# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Every page of the plugin in a real browser (headless Chromium) against the real ajenti-panel,
for every role; run by webui_ajenti_it.sh (lab 2026-11-25, B2: the management page did not
boot, which no test without a browser could see).

A step fails on: a console error, an uncaught page error, an Angular bootstrap failure or
digest loop, Ajenti's "Server error occured" dialog, any HTTP 5xx, and any 4xx the role does not
expect (a teacher is refused the management page: 403 there is expected). Dialogs are opened
through the page controller's own functions, the way their buttons do; nothing is confirmed.
"""

import os
import re
import sys

from playwright.sync_api import sync_playwright

# Lab mode (the real WebUI on the school server): WEBUI_BASE=https://10.250.0.10, WEBUI_PASSWORD,
# and the lab's names for the connection, a class with data, a student and a domain of theirs,
# a student of another class; IT_TEACHER=0 when no test teacher is in a class (the lab's AD).
BASE = os.environ.get("WEBUI_BASE", "http://127.0.0.1:8000")
PASSWORD = os.environ.get("WEBUI_PASSWORD", "x")
CONN = os.environ.get("IT_CONN", "lab")
CLASS = os.environ.get("IT_CLASS", "5a")
STUDENT = os.environ.get("IT_STUDENT", "s5a1")
DOMAIN = os.environ.get("IT_DOMAIN", "lotto.example")
OTHER = os.environ.get("IT_OTHER_STUDENT", "s6b1")
TEACHER_IN_CLASS = os.environ.get("IT_TEACHER", "1") == "1"
# The lab keeps two connections to proxies with an older control plane (lmnt-sqa/sqb): their
# activity endpoint answers 409 too_old, which the page shows as such. IT_ALLOW_409=1 accepts it.
EXTRA_ALLOWED = {409} if os.environ.get("IT_ALLOW_409") == "1" else set()
FAILS: list[str] = []
COVERED: list[str] = []
MGMT = "/view/lmn/squid"
# the page's inline message for a person outside the scope, and the toast text it replaces
NOT_YOURS = "Diese Person gehört nicht zu Ihren Klassen."
NO_TOAST = "Nicht in Ihren Klassen und Projekten."
ACT = "/view/lmn/squid-activity"


def scope_call(page, expr):
    """Run ``expr`` with ``s`` = the plugin controller's scope, inside $apply."""
    page.evaluate(
        """(expr) => {
            let s = null;
            document.querySelectorAll('.ng-scope').forEach((e) => {
                const sc = angular.element(e).scope();
                if (!s && sc && (typeof sc.setSection === 'function' || typeof sc.toggleAgg === 'function')) { s = sc; }
            });
            if (!s) { throw new Error('plugin scope not found'); }
            s.$apply(() => { (new Function('s', expr))(s); });
        }""",
        expr,
    )


class Probe:
    def __init__(self, page, role):
        self.page = page
        self.role = role
        self.errors: list[str] = []
        page.on("console", self._console)
        page.on(
            "pageerror", lambda e: self.errors.append(f"page error: {str(e)[:300]}")
        )
        page.on("response", self._response)
        self.allowed: set[int] = set()

    def _console(self, msg):
        if msg.type != "error":
            return
        if msg.text.startswith("Failed to load resource"):
            return  # judged by _response with the URL and status
        self.errors.append(f"console: {msg.text[:300]}")

    def _response(self, resp):
        if "/api/" not in resp.url and resp.status < 500:
            return
        if resp.status >= 500 or (
            resp.status >= 400 and resp.status not in self.allowed
        ):
            self.errors.append(
                f"HTTP {resp.status} {resp.request.method} {resp.url[len(BASE) :]}"
            )

    def step(
        self,
        label,
        url=None,
        action=None,
        allowed=(),
        wait=900,
        expect=None,
        core_refusal=False,
        forbid=(),
    ):
        self.errors.clear()
        self.allowed = set(allowed) | EXTRA_ALLOWED
        try:
            if url is not None:
                self.page.goto(BASE + url, wait_until="networkidle")
            if action is not None:
                action(self.page)
            self.page.wait_for_load_state("networkidle")
            self.page.wait_for_timeout(wait)
        except Exception as exc:  # noqa: BLE001 - a step that cannot run is a failure
            self.errors.append(f"step failed: {str(exc)[:300]}")
        try:
            body = str(
                self.page.evaluate("() => document.body ? document.body.innerText : ''")
            ).lower()
        except Exception as exc:  # noqa: BLE001 - a page that does not answer is a failure
            body = ""
            self.errors.append(f"page does not answer: {str(exc)[:200]}")
        if expect and expect.lower() not in body:
            self.errors.append(f"expected text missing: {expect!r}")
        for text in forbid:
            if text.lower() in body:
                self.errors.append(f"text that must not show: {text!r}")
        # a 403 of aj's own permission check (a page the role may not use, opened by its URL)
        # shows the core's "Security error" toast: upstream, not the plugin's (cold check m2)
        if not core_refusal and (
            "sicherheitsfehler" in body or "security error" in body
        ):
            self.errors.append("Ajenti's 'Security error' toast")
        if "likely a bug" in body:
            self.errors.append("Ajenti's 'Server error occured' dialog")
        if "bootstrap" in body and (
            "fehler" in body or "error" in body or "failed" in body
        ):
            self.errors.append("bootstrap failure shown")
        name = f"{self.role}: {label}"
        COVERED.append(name)
        if self.errors:
            FAILS.append(name)
            print(f"  [FAIL] {name}")
            if os.path.isdir("/out"):
                shot = "/out/" + re.sub(r"[^A-Za-z0-9]+", "-", name)[:80] + ".png"
                try:
                    self.page.screenshot(path=shot, timeout=5000)
                except Exception as exc:  # noqa: BLE001 - evidence only
                    print(f"           (no screenshot: {str(exc)[:80]})")
            for e in sorted(set(self.errors))[:8]:
                print(f"           {e}")
        else:
            print(f"  [PASS] {name}")


def login(page, user):
    page.goto(BASE + "/view/login/normal", wait_until="networkidle")
    r = page.request.post(
        BASE + "/api/core/auth",
        data={"username": user, "password": PASSWORD, "mode": "normal"},
    )
    if r.status != 200 or not r.json().get("success"):
        raise RuntimeError(f"login {user}: {r.status} {r.text()[:200]}")


def dialog(probe, label, opener, var, check=None):
    def act(p):
        scope_call(p, opener)
        if check is not None:
            p.wait_for_timeout(500)
            check(p)

    probe.step(f"management dialog: {label}", action=act)
    scope_call(probe.page, f"s.{var} = null;")


def actions_in_view(page):
    """The row buttons of a dialog table that scrolls sideways stay inside the visible area
    (cold recheck m5: "Filter per school" at 1366 px). Also at 900 px, where the table surely
    scrolls (the check would prove nothing without it)."""
    probe_js = """(mustScroll) => {
        const out = [];
        let scrolls = false;
        document.querySelectorAll('dialog.lmn-squid-dialog div[style*="overflow-x"]').forEach((box) => {
            if (box.offsetParent === null) { return; }
            scrolls = scrolls || box.scrollWidth > box.clientWidth + 1;
            const c = box.getBoundingClientRect();
            box.querySelectorAll('td.lmn-squid-sticky-action button, td:last-child button').forEach((b) => {
                const r = b.getBoundingClientRect();
                if (r.right > c.right + 1 || r.left < c.left - 1) { out.push(b.innerText.trim()); }
            });
        });
        if (mustScroll && !scrolls) { out.push('(the table does not scroll: nothing checked)'); }
        return out;
    }"""
    off = page.evaluate(probe_js, False)
    size = page.viewport_size
    page.set_viewport_size({"width": 900, "height": 768})
    page.wait_for_timeout(400)
    off += [f"{t} (900 px)" for t in page.evaluate(probe_js, True)]
    page.set_viewport_size(size)
    if off:
        raise AssertionError(f"row buttons outside the visible area: {off}")


def management_admin(probe):
    probe.step("management: servers", MGMT, expect="default-school")
    probe.step("management: section internet use settings", MGMT + "?section=activity")
    probe.step(
        "management: section access log of the internet use", MGMT + "?section=audit"
    )
    inst = probe.page.evaluate(
        """(CONN) => { let n = null; document.querySelectorAll('.ng-scope').forEach((e) => {
            const s = angular.element(e).scope();
            if (!n && s && s.servers && s.servers[CONN] && (s.servers[CONN].instances || []).length) {
                n = s.servers[CONN].instances[0].name; } }); return n; }""",
        CONN,
    )
    if not inst:
        FAILS.append(f"{probe.role}: management: no instance listed")
        print("  [FAIL] management lists no instance")
        return
    for tab in (
        "status",
        "filter",
        "blocklist",
        "allowlist",
        "noauth",
        "logs",
        "access",
        "activity",
    ):
        probe.step(
            f"instance page, tab {tab}", f"{MGMT}?conn={CONN}&name={inst}&tab={tab}"
        )
    # the bulk dialog lives on the filter tab (it starts from the open instance's filter)
    probe.step(
        "instance page, tab filter again", f"{MGMT}?conn={CONN}&name={inst}&tab=filter"
    )
    dialog(
        probe, "apply the filter to several instances (bulk)", "s.openBulk();", "bulk"
    )
    probe.step("management: servers again", MGMT)
    c = f"s.connections.find((x) => x.name === '{CONN}')"
    i = f"s.servers['{CONN}'].instances[0]"
    a = f"({i}.activity || {{name: {i}.name, retention_days: 7}})"
    for entry in [
        ("add connection", "s.addConnection();", "connForm"),
        ("edit connection", f"s.editConnection({c});", "connForm"),
        ("remove connection", f"s.removeConnection({c});", "removeConnDialog"),
        ("keytab", f"s.openKeytab({c});", "keytabForm"),
        ("set up a new server (wizard)", "s.openWizard();", "wizard"),
        ("create instance", f"s.createInstance({c}.name);", "instForm"),
        ("edit instance", f"s.editInstance({c}, {i});", "instForm"),
        ("delete instance", f"s.deleteInstance({c}, {i});", "deleteDialog"),
        (
            "filter overview",
            "s.openFilterOverview();",
            "filterOverview",
            actions_in_view,
        ),
        ("own categories and sources", f"s.openOwn({c});", "own"),
        ("switch internet use on", f"s.askEnable({c}, {a});", "enableDialog"),
        ("switch internet use off", f"s.askDisable({c}, {a});", "disableDialog"),
    ]:
        dialog(probe, *entry)


def management_refused(probe):
    probe.step("management page refused", MGMT, allowed=(403,), core_refusal=True)


def activity_views(probe, teacher=False, school=""):
    # a global administrator chooses the school first (the page's links then carry it)
    q = f"school={school}&" if school else ""
    probe.step("internet use: start", ACT + (f"?school={school}" if school else ""))
    probe.step(
        f"internet use: class {CLASS}", ACT + f"?{q}group=class:{CLASS}", expect=STUDENT
    )
    for kind in ("blocked", "domains"):
        probe.step(
            f"internet use: class {CLASS}, {kind}",
            action=lambda p, k=kind: scope_call(p, f"s.toggleAgg('{k}');"),
        )
    probe.step(
        f"internet use: class {CLASS}, who was on",
        action=lambda p: scope_call(p, f"s.searchFor('{DOMAIN}');"),
    )
    if not teacher:
        probe.step(
            f"internet use: class {CLASS} with teachers",
            action=lambda p: scope_call(p, "s.toggleTeachers();"),
        )
    probe.step(
        f"internet use: student {STUDENT}, day",
        ACT + f"?{q}user={STUDENT}",
        expect=DOMAIN,
    )
    probe.step(
        f"internet use: student {STUDENT}, school hours",
        action=lambda p: scope_call(p, "s.setPart('school');"),
    )
    probe.step(
        f"internet use: student {STUDENT}, a domain",
        action=lambda p: scope_call(p, f"s.openDomain({{domain: '{DOMAIN}'}});"),
    )
    probe.step(
        f"internet use: student {STUDENT}, previous day",
        action=lambda p: scope_call(p, "s.shiftDay(-1);"),
    )
    if teacher:
        probe.step(
            "internet use: student of another class refused",
            ACT + f"?user={OTHER}",
            allowed=(404,),
            expect=NOT_YOURS,
            forbid=(NO_TOAST,),
        )
    else:
        probe.step(f"internet use: student {OTHER}", ACT + f"?{q}user={OTHER}")
        # a person outside the scope: the page's own message, no toast (cold recheck m1)
        probe.step(
            "internet use: person outside the scope refused",
            ACT + f"?{q}user=global-admin",
            allowed=(404,),
            expect=NOT_YOURS,
            forbid=(NO_TOAST,),
        )


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        plans = {
            "global-admin": lambda p: (
                management_admin(p),
                activity_views(p, school="default-school"),
            ),
            "pgmadmin": lambda p: (management_refused(p), activity_views(p)),
            "dslehr01": lambda p: (
                management_refused(p),
                activity_views(p, teacher=True)
                if TEACHER_IN_CLASS
                else p.step("internet use: start (teacher without a class)", ACT),
            ),
            "dsextra01": lambda p: (
                management_refused(p),
                p.step(
                    "internet use page refused", ACT, allowed=(403,), core_refusal=True
                ),
            ),
        }
        for user, plan in plans.items():
            ctx = browser.new_context(
                locale="de-DE",
                viewport={"width": 1366, "height": 768},
                ignore_https_errors=True,
            )
            page = ctx.new_page()
            login(page, user)
            plan(Probe(page, user))
            ctx.close()
        browser.close()
    print(f"browser: {len(COVERED)} steps, {len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
