"""`opatchbot test`: a PeopleSoft (PIA) smoke test in headless Chromium.

Signs in as the environment's test operator, runs the configured checks, and signs out:
  prcs        a Process Scheduler server shows Running (Process Monitor, Server List)
  batch       the run control's processes (default SQR SYSAUDIT, App Engine AEMINITEST, COBOL PTPDBTST) are submitted
              and each ends Success with output Posted (or N/A)
  remotecall  PeopleTools Test Utilities, Remote Call Test: the COBOL program PTPNTEST starts and answers
  gateway     the Integration Broker gateway answers ACTIVE
Pages are opened by their /psc/ URL (no portal frame); field ids come from the CS PUM pilot (PeopleTools 8.61).
Each run keeps its screenshots and report.pdf (results table, then the screen of each step, failures first) in
state_dir/test/<environment>/<time>/. The password is read from the secrets file
(PIA_<NAME>_PASS) and is never printed, logged or captured (screenshots are taken only after sign-in is submitted).
"""
from __future__ import annotations

import html
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from .config import PiaEnv

# PeopleSoft's delivered sign-in page (signin.html): fields userid / pwd, button Submit.
USER_FIELDS = ["#userid", "input[name='userid']"]
PASS_FIELDS = ["#pwd", "input[name='pwd']"]
SUBMIT = ["input[name='Submit']", "button[name='Submit']", "#login input[type='submit']", "input[type='submit']"]
LOGIN_ERRORS = ["#login_error", "#ptloginerrorcont", ".ps_signinerror", "#errorText"]
KEEP_RUNS = 20
MAX_ATTACH = 10_000_000       # bytes: larger PDF reports are not attached to the email
POLL_S = 15                        # Process Monitor refresh interval while waiting for batch processes
BUSY = ["#processing", "#WAIT_win0"]  # PeopleSoft's "processing" indicators
MODAL = "iframe[id^='ptModFrame_']"   # PeopleSoft modal dialogs are iframes
NOT_AUTHORIZED = "not authorized"
RUN_BUTTON = ["[id='PRCSRQSTDLG_WRK_LOADPRCSRQSTDLGPB']", "input[value='Run']", "a.PSPUSHBUTTON:text-is('Run')"]
RESET_DTTM = ["input[value='Reset to Current Date/Time']", "a:text-is('Reset to Current Date/Time')"]
RUN_FINAL_BAD = {"Error", "No Success", "Cancelled", "Deleted", "Cancel", "Delete"}
RUN_STATUSES = RUN_FINAL_BAD | {"Success", "Queued", "Initiated", "Processing", "Pending", "Blocked", "Hold", "Restart"}
DIST_STATUSES = {"Posted", "N/A", "Not Posted", "Posting", "Generated", "Generating", "Delete", "Not Available"}


@dataclass
class Step:
    name: str
    ok: bool
    seconds: float
    detail: str
    screenshot: str | None = None


def logout_url(url: str) -> str:
    """https://h/psp/csdev/?cmd=login -> https://h/psp/csdev/?cmd=logout;
    http://h:8000/ps/signon.html (the static sign-in page) -> http://h:8000/psp/ps/?cmd=logout"""
    u = urlsplit(url)
    path = u.path
    parts = [x for x in path.split("/") if x]
    if parts and parts[-1].endswith(".html") and len(parts) >= 2 and parts[0] not in ("psp", "psc"):
        path = f"/psp/{parts[-2]}/"
    return urlunsplit((u.scheme, u.netloc, path, "cmd=logout", ""))


def _visible(page, selectors: list[str]):
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                return loc.first
        except Exception:
            continue
    return None


def _wait_visible(page, selectors: list[str], timeout_ms: int):
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        el = _visible(page, selectors)
        if el is not None or time.monotonic() >= deadline:
            return el
        page.wait_for_timeout(500)


def _error_text(page) -> str:
    el = _visible(page, LOGIN_ERRORS)
    if el is None:
        return ""
    try:
        return " ".join(el.inner_text().split())
    except Exception:
        return ""


def _wait_signed_in(page, timeout_ms: int) -> tuple[str, str]:
    """('ok', page title) | ('error', PeopleSoft's message) | ('timeout', what is on screen)."""
    deadline = time.monotonic() + timeout_ms / 1000
    page.wait_for_timeout(1000)
    while True:
        on_form = _visible(page, USER_FIELDS) is not None
        if on_form:
            err = _error_text(page)
            if err or "errorCode=" in page.url:
                return "error", err or f"PeopleSoft returned to the sign-in page ({page.url.split('?', 1)[-1]})"
        elif "cmd=login" not in page.url:
            try:
                page.wait_for_load_state("load")
            except Exception:
                pass
            return "ok", page.title()
        if time.monotonic() >= deadline:
            return "timeout", "still on the sign-in page" if on_form else f"no homepage at {page.url}"
        page.wait_for_timeout(500)


def _shot(page, outdir: Path, name: str) -> str | None:
    try:
        path = outdir / f"{name}.png"
        page.screenshot(path=str(path), full_page=True)
        return str(path)
    except Exception:
        return None




def site_of(url: str) -> tuple[str, str]:
    """('http://h:8000', 'ps') from .../psp/ps/?cmd=login or .../ps/signon.html"""
    u = urlsplit(url)
    parts = [x for x in u.path.split("/") if x]
    if parts and parts[0] in ("psp", "psc") and len(parts) > 1:
        site = parts[1]
    elif len(parts) >= 2 and parts[-1].endswith(".html"):
        site = parts[-2]
    else:
        site = parts[0] if parts else "ps"
    return f"{u.scheme}://{u.netloc}", site


def comp_url(env: PiaEnv, component: str) -> str:
    origin, site = site_of(env.url)
    return f"{origin}/psc/{site}/{env.content_path}/c/{component}"


def gateway_url(env: PiaEnv) -> str:
    return env.gateway_url or site_of(env.url)[0] + "/PSIGW/PeopleSoftListeningConnector"


def parse_instances(text: str) -> list[int]:
    """'Process Instance:103571,103572,103573' -> [103571, 103572, 103573]"""
    m = re.search(r"Process Instance[^0-9]*([0-9][0-9,\s]*)", text or "")
    return [int(x) for x in re.findall(r"\d+", m.group(1))] if m else []


def classify(cells: list[str]) -> tuple[str | None, str | None]:
    """Run Status and Distribution Status from one Process Monitor row's cell texts."""
    cells = [" ".join(c.split()) for c in cells]
    run = next((c for c in cells if c in RUN_STATUSES), None)
    dist = next((c for c in cells if c in DIST_STATUSES), None)
    return run, dist


def batch_done(run: str | None, dist: str | None) -> bool:
    return run in RUN_FINAL_BAD or (run == "Success" and dist in ("Posted", "N/A", "Not Posted", "Delete"))


def batch_ok(run: str | None, dist: str | None) -> bool:
    return run == "Success" and dist in ("Posted", "N/A")


def wait_idle(page, timeout_ms: int = 30_000, frame=None) -> None:
    """Wait until PeopleSoft's processing indicator is gone (postbacks are AJAX, not page loads)."""
    where = frame or page
    page.wait_for_timeout(300)
    deadline = time.monotonic() + timeout_ms / 1000
    while _visible(where, BUSY) is not None and time.monotonic() < deadline:
        page.wait_for_timeout(300)


def _open(page, url: str, timeout_ms: int) -> str | None:
    """Open a component page; None, or why it could not be used."""
    resp = page.goto(url, wait_until="domcontentloaded")
    if resp is not None and resp.status >= 400:
        return f"HTTP {resp.status} from {url}"
    wait_idle(page, timeout_ms)
    try:
        body = page.locator("body").inner_text(timeout=5000)
    except Exception:
        body = ""
    if NOT_AUTHORIZED in body.lower():
        return f"not authorized to open {url.split('/c/', 1)[-1]} (check the test user's roles)"
    if _visible(page, USER_FIELDS) is not None:
        return "sent back to the sign-in page (session ended?)"
    return None


def _texts(loc) -> list[str]:
    try:
        return [" ".join(t.split()) for t in loc.all_inner_texts()]
    except Exception:
        return []


# -- checks ---------------------------------------------------------------------------------------------------
def check_prcs(page, env: PiaEnv, outdir: Path, timeout_ms: int) -> list[Step]:
    t0 = time.monotonic()
    name = "Process Scheduler server"
    why = _open(page, comp_url(env, "PROCESSMONITOR.PROCESSMONITOR.GBL?Page=PMN_SRVRLIST"), timeout_ms)
    if why:
        return [Step(name, False, _secs(t0), why, _shot(page, outdir, "prcs"))]
    status = page.locator("[id^='PMN_SRVRLIST_SERVERSTATUSDESCR$']")
    try:
        status.first.wait_for(state="attached", timeout=timeout_ms)
    except Exception:
        return [Step(name, False, _secs(t0), "no servers listed on Process Monitor > Server List",
                     _shot(page, outdir, "prcs"))]
    servers = _texts(page.locator("[id^='SERVERACTIVITY_BTN$']"))
    states = _texts(status)
    pairs = [f"{servers[i] if i < len(servers) else '?'} {st}" for i, st in enumerate(states)]
    ok = "Running" in states
    return [Step(name, ok, _secs(t0), ", ".join(pairs) if ok else "no server Running: " + ", ".join(pairs),
                 _shot(page, outdir, "03-prcs-servers"))]


def _select_process(frame, name: str) -> bool:
    """Tick the process's checkbox on the Process Scheduler Request dialog (found by name, not row number)."""
    # a row with a cell whose whole text is the process name (row text runs cells together, so no word match)
    cell = frame.locator("td, span").filter(has_text=re.compile(rf"^\s*{re.escape(name)}\s*$"))
    rows = frame.locator("tr").filter(has=cell)
    box_sel = "input[type='checkbox'][id^='PRCSRQSTDLG_WRK_SELECT_FLAG$']"
    for i in range(rows.count()):
        boxes = rows.nth(i).locator(box_sel)
        if boxes.count() == 1:  # the innermost row: outer layout rows hold every checkbox
            boxes.first.check()
            return True
    return False


def check_batch(page, env: PiaEnv, outdir: Path, timeout_ms: int) -> list[Step]:
    t0 = time.monotonic()
    name = f"submit {', '.join(env.processes)}"
    url = comp_url(env, f"PROCESS_SCHEDULER.PRCSMULTI.GBL?Action=U&RUN_CNTL_ID={quote(env.run_control)}")
    why = _open(page, url, timeout_ms)
    if why:
        return [Step(name, False, _secs(t0), why, _shot(page, outdir, "batch"))]
    run = _wait_visible(page, RUN_BUTTON, timeout_ms)
    if run is None:
        return [Step(name, False, _secs(t0), f"run control {env.run_control} not found: create it once under "
                     "PeopleTools > Process Scheduler > Schedule Process Requests > Add a New Value",
                     _shot(page, outdir, "batch"))]
    run.click()
    frame = page.frame_locator(MODAL).last
    try:
        frame.locator("input[type='checkbox'][id^='PRCSRQSTDLG_WRK_SELECT_FLAG$']").first.wait_for(
            state="attached", timeout=timeout_ms)
    except Exception:
        return [Step(name, False, _secs(t0), "the Process Scheduler Request dialog did not open",
                     _shot(page, outdir, "batch"))]
    reset = _visible(frame, RESET_DTTM)
    if reset is not None:  # the dialog's run date/time is when the page loaded, not now
        reset.click()
        wait_idle(page, timeout_ms, frame)
    missing = [p for p in env.processes if not _select_process(frame, p)]
    if missing:
        shot = _shot(page, outdir, "batch")
        try:
            frame.locator("#ICCancel").click()
        except Exception:
            pass
        return [Step(name, False, _secs(t0), f"not on the request dialog's list: {', '.join(missing)}", shot)]
    frame.locator("#ICSave").click()
    msg = page.locator("[id='PRCSRQSTDLG_WRK_DESCR100']")
    deadline = time.monotonic() + timeout_ms / 1000
    text = ""
    while time.monotonic() < deadline:
        text = " ".join(_texts(msg))
        if parse_instances(text):
            break
        page.wait_for_timeout(500)
    instances = parse_instances(text)
    if len(instances) != len(env.processes):
        return [Step(name, False, _secs(t0), f"expected {len(env.processes)} process instance(s), got {text!r}",
                     _shot(page, outdir, "batch"))]
    steps = [Step(name, True, _secs(t0), "instances " + ", ".join(map(str, instances)),
                  _shot(page, outdir, "04-batch-submitted"))]

    # wait in Process Monitor (it lists the signed-in user's requests by default)
    t1 = time.monotonic()
    found: dict[int, tuple[str, str | None, str | None, float]] = {}
    last: dict[int, tuple[str, str | None, str | None]] = {}
    deadline = t1 + env.batch_timeout_min * 60
    while True:
        why = _open(page, comp_url(env, "PROCESSMONITOR.PROCESSMONITOR.GBL"), timeout_ms)
        if why is None:
            rows = page.locator("tr[id^='trPMN_PRCSLIST']")
            for i in range(rows.count()):
                cells = _texts(rows.nth(i).locator("td"))
                inst = next((int(c) for c in cells if c.isdigit() and int(c) in instances), None)
                if inst is None or inst in found:
                    continue
                pname = next((c for c in cells if c in env.processes), "?")
                run_st, dist = classify(cells)
                last[inst] = (pname, run_st, dist)
                if batch_done(run_st, dist):
                    found[inst] = (pname, run_st, dist, round(time.monotonic() - t1, 1))
        if len(found) == len(instances) or time.monotonic() >= deadline:
            break
        page.wait_for_timeout(POLL_S * 1000)
    shot = _shot(page, outdir, "05-batch-monitor")
    for inst in instances:
        if inst in found:
            pname, run_st, dist, secs = found[inst]
            ok = batch_ok(run_st, dist)
            steps.append(Step(f"{pname} (instance {inst})", ok, secs, f"{run_st} / {dist}", shot))
        else:
            pname, run_st, dist = last.get(inst, ("?", None, None))
            seen = f"last seen {run_st} / {dist}" if run_st else "not seen in Process Monitor"
            steps.append(Step(f"{pname} (instance {inst})", False, round(time.monotonic() - t1, 1),
                              f"not finished after {env.batch_timeout_min} min ({seen})", shot))
    return steps


def check_remotecall(page, env: PiaEnv, outdir: Path, timeout_ms: int) -> list[Step]:
    t0 = time.monotonic()
    name = "Remote Call (COBOL)"
    why = _open(page, comp_url(env, "UTILITIES.PSTESTUTIL.GBL"), timeout_ms)
    if why:
        return [Step(name, False, _secs(t0), why, _shot(page, outdir, "remotecall"))]
    btn = _wait_visible(page, ["[id='FUNCLIB_UTIL_RC_TEST_PB']"], timeout_ms)
    if btn is None:
        return [Step(name, False, _secs(t0), "Remote Call Test button not found on Test Utilities",
                     _shot(page, outdir, "remotecall"))]
    btn.click()
    alert = _wait_visible(page, ["#alertmsg"], max(timeout_ms, 60_000))
    if alert is None:
        return [Step(name, False, _secs(t0), "no result message after pressing Remote Call Test",
                     _shot(page, outdir, "remotecall"))]
    text = " ".join(alert.inner_text().split())
    bad = any(s in text.lower() for s in ("could not", "error", "(2,"))
    shot = _shot(page, outdir, "06-remotecall")
    ok_btn = _visible(page, ["#ICOK"])
    if ok_btn is not None:
        ok_btn.click()
    return [Step(name, not bad, _secs(t0), text[:300], shot)]


def check_gateway(page, env: PiaEnv, outdir: Path, timeout_ms: int) -> list[Step]:
    t0 = time.monotonic()
    url = gateway_url(env)
    try:
        resp = page.goto(url, wait_until="domcontentloaded")
        status = resp.status if resp is not None else 0
        text = " ".join(page.locator("body").inner_text(timeout=5000).split())
    except Exception as e:
        return [Step("Integration Broker gateway", False, _secs(t0), f"{url}: {e}".splitlines()[0],
                     _shot(page, outdir, "07-gateway"))]
    ok = status < 400 and re.search(r"Status:\s*ACTIVE", text, re.I) is not None
    detail = "Status: ACTIVE" if ok else f"HTTP {status}: {text[:200]}"
    return [Step("Integration Broker gateway", ok, _secs(t0), detail, _shot(page, outdir, "07-gateway"))]


CHECKS = {"prcs": check_prcs, "batch": check_batch, "remotecall": check_remotecall, "gateway": check_gateway}


def _secs(t0: float) -> float:
    return round(time.monotonic() - t0, 1)


def _sign_in(page, env: PiaEnv, password: str, outdir: Path, timeout_ms: int, steps: list[Step]) -> bool:
    def step(name, ok, t0, detail, shot=None):
        steps.append(Step(name, ok, _secs(t0), detail, shot))
        return ok

    t0 = time.monotonic()
    try:
        resp = page.goto(env.url, wait_until="domcontentloaded")
    except Exception as e:
        return step("sign-in page", False, t0, f"cannot open {env.url}: {e}".splitlines()[0])
    status = resp.status if resp is not None else 0
    if status >= 400:
        return step("sign-in page", False, t0, f"HTTP {status} from {env.url}", _shot(page, outdir, "01-signin-page"))
    user = _wait_visible(page, USER_FIELDS, timeout_ms)
    pw = _visible(page, PASS_FIELDS)
    if user is None or pw is None:
        return step("sign-in page", False, t0, "no PeopleSoft sign-in form (User ID / Password fields) on the page",
                    _shot(page, outdir, "01-signin-page"))
    step("sign-in page", True, t0, f"HTTP {status}, sign-in form found")

    # no screenshot before submit: the password field is filled
    t0 = time.monotonic()
    try:
        user.fill(env.user)
        pw.fill(password)
        btn = _visible(page, SUBMIT)
        btn.click() if btn is not None else pw.press("Enter")
        outcome, detail = _wait_signed_in(page, timeout_ms)
    except Exception as e:
        outcome, detail = "error", f"{type(e).__name__}: {e}".splitlines()[0]
    if outcome != "ok":
        return step(f"sign in as {env.user}", False, t0, detail, _shot(page, outdir, "02-sign-in-failed"))
    return step(f"sign in as {env.user}", True, t0, f"homepage loaded (title {detail!r})",
                _shot(page, outdir, "02-homepage"))


def run_suite(page, env: PiaEnv, password: str, outdir: Path, timeout_ms: int = 45_000,
              checks: list[str] | tuple = ()) -> list[Step]:
    """Sign in, run `checks` (names from CHECKS) in order, sign out. Stops early only if sign-in fails."""
    steps: list[Step] = []
    if not _sign_in(page, env, password, outdir, timeout_ms, steps):
        return steps
    for c in checks:
        t0 = time.monotonic()
        try:
            steps += CHECKS[c](page, env, outdir, timeout_ms)
        except Exception as e:  # one broken check must not hide the others
            steps.append(Step(c, False, _secs(t0), f"{type(e).__name__}: {e}".splitlines()[0], _shot(page, outdir, c)))
    t0 = time.monotonic()
    try:
        page.goto(logout_url(env.url), wait_until="domcontentloaded")
        back = _wait_visible(page, USER_FIELDS, timeout_ms) is not None
    except Exception as e:
        steps.append(Step("sign out", False, _secs(t0), f"{type(e).__name__}: {e}".splitlines()[0],
                          _shot(page, outdir, "99-sign-out")))
        return steps
    steps.append(Step("sign out", back, _secs(t0), "back at the sign-in page" if back else "sign-in page did not come back",
                      None if back else _shot(page, outdir, "99-sign-out")))
    return steps


def sign_in_test(page, env: PiaEnv, password: str, outdir: Path, timeout_ms: int = 45_000) -> list[Step]:
    """Sign in and out only."""
    return run_suite(page, env, password, outdir, timeout_ms, checks=())


def run_browser(env: PiaEnv, password: str, outdir: Path, timeout_ms: int = 45_000,
                checks: list[str] | None = None) -> list[Step]:
    """Run the test in headless Chromium, identifying as ordinary Chrome, and write report.pdf into outdir."""
    from playwright.sync_api import sync_playwright

    from .token import chrome_context, ensure_usable_tmpdir
    ensure_usable_tmpdir()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = chrome_context(browser, ignore_https_errors=env.ignore_tls_errors)
            ctx.set_default_timeout(timeout_ms)
            started = datetime.now()
            steps = run_suite(ctx.new_page(), env, password, outdir, timeout_ms,
                              env.checks if checks is None else checks)
            try:
                write_pdf(ctx, env, steps, outdir, started)
            except Exception as e:  # the test result stands without the PDF
                import logging
                logging.getLogger(__name__).warning("PDF report not written: %s", e)
            return steps
        finally:
            browser.close()


REPORT_CSS = """
@page { size: letter; margin: 0.6in 0.6in 0.7in; }
body { font-family: "Helvetica Neue", Helvetica, Arial, sans-serif; font-size: 10pt; color: #1a1a1a; margin: 0; }
h1 { font-size: 18pt; margin: 0 0 2pt; color: #12324f; font-weight: 600; }
h2 { font-size: 12.5pt; margin: 18pt 0 6pt; color: #12324f; }
h2.screens { break-before: page; margin-top: 0; }
.meta { color: #555; font-size: 9pt; margin-bottom: 10pt; }
.badge { display: inline-block; padding: 3pt 10pt; border-radius: 4pt; font-weight: 700; color: #fff; font-size: 11pt; }
.pass { background: #1e7d32; } .fail { background: #b3261e; }
.summary { margin: 8pt 0 4pt; font-size: 10.5pt; }
table { border-collapse: collapse; width: 100%; font-size: 9pt; }
th { text-align: left; background: #eef2f6; color: #12324f; padding: 5pt 6pt; border-bottom: 1px solid #c9d3dd; }
td { padding: 5pt 6pt; border-bottom: 1px solid #e3e8ee; vertical-align: top; }
td.s { font-weight: 700; white-space: nowrap; } td.s.ok { color: #1e7d32; } td.s.bad { color: #b3261e; }
td.t { white-space: nowrap; text-align: right; color: #555; }
.shot { break-inside: avoid; margin: 0 0 14pt; }
.shot h3 { font-size: 10.5pt; margin: 0 0 4pt; }
.shot p { margin: 0 0 4pt; color: #444; font-size: 9pt; }
.shot img { width: 100%; border: 1px solid #c9d3dd; }
"""


def report_html(env: PiaEnv, steps: list[Step], outdir: Path, started: datetime | None = None) -> str:
    """The test report as HTML: result, a table of steps, then the screenshot of each step (failures first)."""
    e = html.escape
    passed = sum(s.ok for s in steps)
    failed = len(steps) - passed
    ok = failed == 0 and bool(steps) and steps[-1].name == "sign out"
    when = (started or datetime.now()).strftime("%Y-%m-%d %H:%M")
    rows = "".join(
        f"<tr><td class='s {'ok' if s.ok else 'bad'}'>{'PASS' if s.ok else 'FAIL'}</td><td>{e(s.name)}</td>"
        f"<td class='t'>{s.seconds:.1f}s</td><td>{e(s.detail)}</td></tr>" for s in steps)
    if not steps or steps[-1].name != "sign out":
        rows += "<tr><td class='s bad'>-</td><td colspan='3'>later steps not run</td></tr>"
    shots, seen = [], set()
    for s in sorted(steps, key=lambda s: s.ok):  # failures first
        if s.screenshot and s.screenshot not in seen and Path(s.screenshot).exists():
            seen.add(s.screenshot)
            names = [x for x in steps if x.screenshot == s.screenshot]
            title = "; ".join(f"{x.name}: {'PASS' if x.ok else 'FAIL'}" for x in names)
            details = "<br>".join(e(x.detail) for x in names if not x.ok) or e(names[0].detail)
            shots.append(f"<div class='shot'><h3>{e(title)}</h3><p>{details}</p>"
                         f"<img src='{e(Path(s.screenshot).name)}'></div>")
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>PeopleSoft test {e(env.name)}</title>
<style>{REPORT_CSS}</style></head><body>
<h1>PeopleSoft post-patch test: {e(env.name)}</h1>
<div class="meta">{e(env.url)} &middot; signed in as {e(env.user)} &middot; {e(when)} &middot; opatchbot</div>
<span class="badge {'pass' if ok else 'fail'}">{'PASS' if ok else 'FAIL'}</span>
<div class="summary">{passed} passed, {failed} failed</div>
<h2>Results</h2>
<table><tr><th>Result</th><th>Step</th><th>Time</th><th>Detail</th></tr>{rows}</table>
<h2 class="screens">Screens</h2>
{''.join(shots) or '<p>No screenshots were taken.</p>'}
</body></html>"""


def write_pdf(ctx, env: PiaEnv, steps: list[Step], outdir: Path, started: datetime | None = None) -> Path:
    """report.html and report.pdf in outdir, printed by the same headless Chromium."""
    page_html = outdir / "report.html"
    page_html.write_text(report_html(env, steps, outdir, started), encoding="utf-8")
    page = ctx.new_page()
    page.goto(page_html.resolve().as_uri(), wait_until="load")
    pdf = outdir / "report.pdf"
    page.pdf(path=str(pdf), format="Letter", print_background=True,
             display_header_footer=True, header_template="<span></span>",
             footer_template="<div style='font-size:8px;width:100%;text-align:center;color:#888'>"
                             "<span class='pageNumber'></span> / <span class='totalPages'></span></div>")
    page.close()
    return pdf


def run_dir(state_dir: Path, env: PiaEnv, now: datetime | None = None) -> Path:
    """A new folder for this run's screenshots; older runs beyond KEEP_RUNS are removed."""
    base = Path(state_dir) / "test" / env.name
    out = base / (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    for old in sorted(p for p in base.iterdir() if p.is_dir())[:-KEEP_RUNS]:
        shutil.rmtree(old, ignore_errors=True)
    return out


def report(env: PiaEnv, steps: list[Step], outdir: Path) -> tuple[str, str]:
    from .notify import PREFIX
    passed = sum(s.ok for s in steps)
    failed = len(steps) - passed
    ok = failed == 0 and bool(steps) and steps[-1].name == "sign out"
    lines = [f"PeopleSoft test: {env.name} ({env.url})"]
    for s in steps:
        lines.append(f"  {'PASS' if s.ok else 'FAIL'}  {s.name:<34} {s.seconds:>6.1f}s  {s.detail}")
    if not steps or steps[-1].name != "sign out":
        lines.append("  (later steps not run)")
    lines.append(f"Result: {passed} passed, {failed} failed. Screenshots: {outdir}")
    return f"{PREFIX} test {env.name}: {'PASS' if ok else 'FAIL'}", "\n".join(lines)
