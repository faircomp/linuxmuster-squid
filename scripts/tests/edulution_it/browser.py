# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Every page, tab and dialog of the edulution plugin in headless Chromium, through the real
Traefik with the forwardAuth middleware, for global admin, school admin, teacher and student
(run by edulution_it.sh after api_checks.py set the plugin up).

A step fails on: a console error, an uncaught page error, a CSP violation, any HTTP 5xx, any
4xx the role does not expect, or an element/dialog that does not appear. Dialogs are opened
with their buttons and closed with cancel/close; nothing is confirmed that changes data,
except opening and closing. Exit code = failed steps.
"""

import os
import sys

from playwright.sync_api import sync_playwright

# Lab mode (EDU_URL=https://10.250.0.20): log in through edulution's own login form (Keycloak)
# with EDU_PASSWORD; the plugin's pages are then opened top-level and inside the frame app.
EDU_URL = os.environ.get("EDU_URL", "https://edu.example")
BASE = EDU_URL + "/plugin/lmn-squid"
K = os.environ.get(
    "IT_INSTANCE", "lab-default-school-students"
)  # <connection>-<instance>
CONN = os.environ.get("IT_CONN", K.split("-", 1)[0])
CLASS_TILE = os.environ.get("IT_CLASS", "class-5a")
STUDENT = os.environ.get("IT_STUDENT", "dstest01")
FAILS: list[str] = []
# WCAG 2.x AA contrast of every visible text after every step (cold check ui-kit MA1): the text
# colour against the background it really sits on (the element's and its ancestors'
# background colours composited, translucent layers included). Normal text 4.5:1, large text
# (24 px, or 18.66 px bold) 3:1; disabled controls are exempt, as WCAG says. CONTRAST=0
# switches it off (the lab's frame walk cannot see through to edulution's background).
CONTRAST = os.environ.get("CONTRAST", "1") == "1"
CONTRAST_JS = r"""
() => {
  const parse = (c) => {
    const m = c.match(/rgba?\(([^)]+)\)/);
    if (!m) return [0, 0, 0, 0];
    const p = m[1].split(/[ ,\/]+/).filter(Boolean).map(Number);
    return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1];
  };
  const over = (top, under) => {
    const a = top[3] + under[3] * (1 - top[3]);
    if (a === 0) return [0, 0, 0, 0];
    return [0, 1, 2].map((i) => (top[i] * top[3] + under[i] * under[3] * (1 - top[3])) / a).concat([a]);
  };
  const lum = (c) => {
    const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]);
  };
  const background = (el) => {
    const layers = [];
    for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      const bg = parse(getComputedStyle(e).backgroundColor);
      if (bg[3] > 0) layers.push(bg);
      if (bg[3] >= 1) break;
    }
    let c = [255, 255, 255, 1];  // no opaque layer at all: the canvas
    if (layers.length && layers[layers.length - 1][3] >= 1) c = layers.pop();
    for (let i = layers.length - 1; i >= 0; i--) c = over(layers[i], c);
    return c;
  };
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    const own = [...el.childNodes].filter((n) => n.nodeType === 3 && n.textContent.trim()).map((n) => n.textContent.trim()).join(' ');
    if (!own || ['SCRIPT', 'STYLE', 'NOSCRIPT', 'OPTION', 'TITLE'].includes(el.tagName)) continue;
    const st = getComputedStyle(el);
    if (st.visibility !== 'visible' || !el.getClientRects().length) continue;
    if (el.closest('[disabled],[aria-disabled="true"],[data-disabled]')) continue;
    let opacity = 1;
    for (let e = el; e && e.nodeType === 1; e = e.parentElement) opacity *= Number(getComputedStyle(e).opacity);
    if (opacity < 0.95) continue;  // faded = inactive in this UI (disabled look)
    const bg = background(el);
    const fg = over(parse(st.color), bg);
    const [a, b] = [lum(fg), lum(bg)].sort((x, y) => y - x);
    const ratio = (a + 0.05) / (b + 0.05);
    const size = parseFloat(st.fontSize), bold = Number(st.fontWeight) >= 700;
    const need = size >= 24 || (size >= 18.66 && bold) ? 3 : 4.5;
    if (ratio + 0.005 < need) {
      const t = el.closest('[data-test]');
      out.push(`${ratio.toFixed(2)}<${need} "${own.slice(0, 40)}" in ${t ? t.getAttribute('data-test') : el.tagName}`
        + ` fg=${fg.slice(0, 3).map(Math.round)} bg=${bg.slice(0, 3).map(Math.round)}`);
    }
  }
  return [...new Set(out)];
}
"""
SHOTS = os.environ.get("SHOTS", "")


class Run:
    def __init__(self, browser, user, scheme="dark"):
        self.user = user
        self.scheme = scheme
        self.ctx = browser.new_context(
            ignore_https_errors=True,
            viewport={"width": 1366, "height": 768},
            color_scheme=scheme,
        )
        if "EDU_PASSWORD" not in os.environ:
            self.ctx.add_cookies(
                [
                    {
                        "name": "authToken",
                        "value": f"tok-{user}",
                        "domain": "edu.example",
                        "path": "/",
                        "secure": True,
                        "sameSite": "None",
                    }
                ]
            )
        self.page = self.ctx.new_page()
        self.errors: list[str] = []
        self.allowed: set[int] = set()
        self.page.on("console", self._console)
        self.page.on(
            "pageerror", lambda e: self.errors.append(f"page error: {str(e)[:300]}")
        )
        self.page.on("response", self._response)
        if "EDU_PASSWORD" in os.environ:
            self.login()

    def login(self):
        """edulution's login form; afterwards its frontend sets the authToken cookie.

        Retried up to three times: two lab runs of the cold recheck hit a blank page / 401 /
        a timeout at edulution's own login that could not be reproduced. Every failed try
        prints what the browser saw (URL, title, last answers, cookies) and keeps a
        screenshot, so a recurrence can be told apart from a plugin error."""
        answers: list[str] = []
        self.page.on("response", lambda r: answers.append(f"{r.status} {r.url[:100]}"))
        for attempt in range(1, 4):
            try:
                self.page.goto(EDU_URL + "/")
                self.page.locator("input[name=username]").fill(self.user, timeout=30000)
                self.page.locator("input[name=password]").fill(
                    os.environ["EDU_PASSWORD"]
                )
                self.page.locator("button[type=submit]").click()
                for _ in range(60):
                    if any(c["name"] == "authToken" for c in self.ctx.cookies()):
                        if attempt > 1:
                            print(f"note {self.user}: login succeeded on try {attempt}")
                        return
                    self.page.wait_for_timeout(500)
                raise RuntimeError("no authToken cookie after 30 s")
            except Exception as exc:  # noqa: BLE001 - diagnosed and retried
                print(
                    f"note {self.user}: login try {attempt} failed: {str(exc).splitlines()[0][:160]}"
                    f" | url={self.page.url} title={self.page.title()!r}"
                    f" | cookies={sorted(c['name'] for c in self.ctx.cookies())}"
                    f" | last answers={answers[-5:]}"
                )
                if SHOTS:
                    os.makedirs(SHOTS, exist_ok=True)
                    self.page.screenshot(
                        path=f"{SHOTS}/login-{self.user}-{attempt}.png"
                    )
                self.ctx.clear_cookies()
                self.page.wait_for_timeout(3000 * attempt)
        raise RuntimeError(f"login of {self.user} failed three times (see notes above)")

    def _console(self, msg):
        if msg.type == "error" and not msg.text.startswith("Failed to load resource"):
            self.errors.append(f"console: {msg.text[:300]}")

    def _response(self, resp):
        if resp.status >= 500 or (
            resp.status >= 400 and resp.status not in self.allowed
        ):
            self.errors.append(
                f"HTTP {resp.status} {resp.request.method} {resp.url[len(BASE) :]}"
            )

    def t(self, name):
        return self.page.locator(f'[data-test="{name}"]').first

    def step(self, label, fn, allowed=()):
        self.allowed = set(allowed)
        self.errors.clear()
        try:
            fn()
            self.page.wait_for_timeout(500)
            self.check_contrast()
        except Exception as exc:  # noqa: BLE001 - every failure is one failed step
            self.errors.append(
                f"{type(exc).__name__}: {str(exc).splitlines()[0][:300]}"
            )
        if self.errors:
            FAILS.append(f"{self.user}: {label}: {'; '.join(self.errors)}")
            print(f"FAIL {self.user}: {label}: {self.errors[:3]}")
            if SHOTS:
                os.makedirs(SHOTS, exist_ok=True)
                self.page.screenshot(
                    path=f"{SHOTS}/{self.user}-{len(FAILS)}.png", full_page=True
                )
        else:
            print(f"ok   {self.user}: {label}")

    def check_contrast(self):
        """Every visible text of the current state against WCAG AA (see CONTRAST_JS)."""
        if not CONTRAST:
            return
        for line in self.page.evaluate(CONTRAST_JS):
            self.errors.append(f"contrast ({self.scheme}): {line}")

    def goto(self, path, expect):
        self.page.goto(BASE + path)
        self.t(expect).wait_for(state="visible", timeout=15000)

    def click(self, name, expect=None):
        self.t(name).click(timeout=10000)
        if expect:
            self.t(expect).wait_for(state="visible", timeout=15000)

    def dialog(self, opener, dlg, closer, menu=None):
        """Open a dialog (through a menu), check it scrolls inside the window, close it."""
        if menu:
            self.click(menu)
        self.click(opener, dlg)
        box = self.t(dlg).bounding_box()
        if box and box["height"] > 768 + 2:
            raise AssertionError(
                f"{dlg} is {box['height']:.0f}px high, taller than the window"
            )
        self.page.wait_for_timeout(400)  # the opening animation (fade-in) is over
        self.check_contrast()
        self.click(closer)
        self.t(dlg).wait_for(state="hidden", timeout=10000)

    def close(self):
        self.ctx.close()


def source_offer(r):
    """The AGPL section 13 offer (cold check ui-kit m1): a visible link to the public source and
    one to the licence texts, which must answer."""
    src, lic = r.t("link-source"), r.t("link-licenses")
    src.wait_for(state="visible", timeout=10000)
    lic.wait_for(state="visible", timeout=10000)
    if src.get_attribute("href") != "https://github.com/faircomp/linuxmuster-squid":
        raise AssertionError(f"source link {src.get_attribute('href')}")
    res = r.page.request.get(
        r.page.url.split("/plugin/lmn-squid/")[0] + lic.get_attribute("href")
    )
    if res.status != 200 or "@edulution-io/ui-kit 2.3.117" not in res.text():
        raise AssertionError(f"licence file: HTTP {res.status}")


def theme_follows_the_browser(r):
    """Outside the frame the page takes the browser's prefers-color-scheme, and follows a
    change live (cold re-check of dc2491a, n1; before 82e3568 it was always dark)."""
    cls = lambda: r.page.evaluate("document.documentElement.className")
    first = r.scheme
    if first not in cls().split():
        raise AssertionError(f"context {first}, page {cls()!r}")
    other = "light" if first == "dark" else "dark"
    r.page.emulate_media(color_scheme=other)
    r.page.wait_for_timeout(300)
    if other not in cls().split() or first in cls().split():
        raise AssertionError(f"after switching to {other}: page {cls()!r}")
    r.page.emulate_media(color_scheme=first)
    r.page.wait_for_timeout(300)


def global_admin(r):
    r.step("manage page", lambda: r.goto("/manage/", "section-servers"))
    r.step("theme follows prefers-color-scheme", lambda: theme_follows_the_browser(r))
    r.step("source and licence links", lambda: source_offer(r))
    r.step(
        "by school view",
        lambda: (
            r.click("btn-view-school", "view-by-school"),
            r.click("btn-view-server", "view-by-server"),
        ),
    )
    r.step(
        "dialog connection",
        lambda: r.dialog(
            "menu-add-connection", "dlg-connection", "btn-conn-cancel", menu="menu-add"
        ),
    )
    r.step(
        "dialog new instance",
        lambda: r.dialog(
            "menu-add-instance", "dlg-instance", "btn-inst-cancel", menu="menu-add"
        ),
    )
    r.step(
        "dialog wizard",
        lambda: r.dialog(
            "menu-add-wizard", "dlg-wizard", "btn-wiz-close", menu="menu-add"
        ),
    )
    r.step(
        "server: test",
        lambda: (
            r.click("menu-server-" + CONN + ""),
            r.click("menu-server-" + CONN + "-test"),
        ),
    )
    r.step(
        "dialog edit server",
        lambda: r.dialog(
            "menu-server-" + CONN + "-edit",
            "dlg-connection",
            "btn-conn-cancel",
            menu="menu-server-" + CONN + "",
        ),
    )
    r.step(
        "dialog keytab",
        lambda: r.dialog(
            "menu-server-" + CONN + "-keytab",
            "dlg-keytab",
            "btn-keytab-close",
            menu="menu-server-" + CONN + "",
        ),
    )
    r.step(
        "dialog remove connection",
        lambda: r.dialog(
            "menu-server-" + CONN + "-remove",
            "dlg-remove-connection",
            "btn-remove-cancel",
            menu="menu-server-" + CONN + "",
        ),
    )
    r.step(
        "dialog edit instance",
        lambda: r.dialog(
            f"menu-inst-{K}-edit",
            "dlg-instance",
            "btn-inst-cancel",
            menu=f"menu-inst-{K}",
        ),
    )
    r.step(
        "dialog delete instance",
        lambda: r.dialog(
            f"menu-inst-{K}-delete",
            "dlg-delete-instance",
            "btn-delete-cancel",
            menu=f"menu-inst-{K}",
        ),
    )
    r.step(
        "dialog filter per school",
        lambda: r.dialog(
            "btn-filter-overview", "dlg-filter-overview", "btn-overview-close"
        ),
    )
    r.step("instance page", lambda: r.click(f"link-inst-{K}", "page-detail"))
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
        r.step(
            f"instance tab {tab}",
            lambda tab=tab: r.click(f"dtab-{tab}", f"tab-content-{tab}"),
        )
    r.step(
        "filter: own lists dialog",
        lambda: (
            r.click("dtab-filter", "tab-content-filter"),
            r.dialog("btn-own-open", "dlg-own", "btn-own-close"),
        ),
    )
    r.step(
        "filter: bulk dialog",
        lambda: r.dialog("btn-bulk-open", "dlg-bulk", "btn-bulk-close"),
    )
    r.step("filter: statistics", lambda: r.click("btn-stats"))
    r.step("back", lambda: r.click("btn-detail-back", "section-servers"))
    r.step("internet use settings", lambda: r.click("tab-activity", "section-activity"))
    r.step(
        "dialog switch on or off (whichever the instance offers)",
        lambda: switch_dialog(r),
    )
    r.step(
        "access log",
        lambda: (
            r.click("tab-audit", "section-audit"),
            r.click("btn-audit-show", "table-audit"),
        ),
    )
    r.step(
        "settings",
        lambda: (r.click("tab-settings", "section-settings"), r.click("btn-set-test")),
    )
    r.step("activity page", lambda: r.goto("/activity/", "page-start"))


def activity(r, class_tile):
    r.step("activity page", lambda: r.goto("/activity/", "page-start"))
    r.step("source and licence links", lambda: source_offer(r))
    r.step("class page", lambda: r.click(f"tile-{class_tile}", "page-group"))
    for agg in ("blocked", "domains", "search"):
        r.step(f"class panel {agg}", lambda agg=agg: r.click(f"agg-toggle-{agg}"))
    r.step("student page", lambda: r.click("link-user-" + STUDENT, "page-user"))
    r.step("student: previous day (or the retention limit)", lambda: previous_day(r))
    r.step("student: back", lambda: r.click("btn-back"))
    r.step(
        "person outside the scope",
        lambda: r.goto("/activity/?user=fremd99", "app-activity"),
        allowed=(404,),
    )


def switch_dialog(r):
    """The internet use of the instance is on (switch-off dialog) or off (switch-on dialog
    with the privacy confirmation): open the one the page offers and cancel it (cold
    recheck finding 4: the lab instance had logging off)."""
    off, on = r.t(f"btn-activity-off-{K}"), r.t(f"btn-activity-on-{K}")
    off.or_(on).wait_for(state="visible", timeout=15000)
    if off.is_visible():
        r.dialog(f"btn-activity-off-{K}", "dlg-activity-disable", "btn-disable-cancel")
    else:
        r.dialog(f"btn-activity-on-{K}", "dlg-activity-enable", "btn-enable-cancel")


def previous_day(r):
    """◀ goes back a day, or is disabled with the retention hint when today is the oldest day
    with data (as in the WebUI)."""
    prev = r.t("btn-day-prev")
    prev.wait_for(state="visible", timeout=10000)
    if prev.is_disabled():
        if "Aufbewahrung" not in (prev.get_attribute("title") or ""):
            raise AssertionError("previous day disabled without the retention hint")
        return
    prev.click()
    r.t("text-day").wait_for(state="visible", timeout=10000)


def denied_manage(r):
    r.step(
        "management page refused",
        lambda: r.goto("/manage/", "app-manage"),
        allowed=(403,),
    )
    r.page.wait_for_timeout(800)
    r.step(
        "says global admins only",
        lambda: r.page.get_by_text("Global-Admin", exact=False).first.wait_for(
            timeout=5000
        ),
    )


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        # the whole management walk in both themes (cold check ui-kit MA1)
        for scheme in ("dark", "light"):
            r = Run(browser, "global-admin", scheme)
            global_admin(r)
            r.close()
        # the lab's AD has no teacher in a class (AD changes need Kevin's OK): IT_TEACHER=0
        walkers = [("pgmadmin", CLASS_TILE)]
        if os.environ.get("IT_TEACHER", "1") == "1":
            walkers.append(("dslehr01", CLASS_TILE))
        for n, (user, tile) in enumerate(walkers):
            r = Run(browser, user, ("light", "dark")[n % 2])
            denied_manage(r)
            activity(r, tile)
            r.close()
        r = Run(browser, "dslehr02")
        r.step("teacher without classes", lambda: r.goto("/activity/", "page-start"))
        r.close()
        r = Run(browser, "dstest01")
        denied_manage(r)
        r.step(
            "activity refused",
            lambda: r.goto("/activity/", "page-denied"),
            allowed=(403,),
        )
        r.close()
        browser.close()
    print(f"browser: {len(FAILS)} failed step(s)")
    sys.exit(len(FAILS))


if __name__ == "__main__":
    main()
