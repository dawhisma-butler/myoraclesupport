"""`opatchbot test`: a PeopleSoft (PIA) smoke test in headless Chromium.

First check only: the sign-in page loads, the test operator can sign in, and sign-out works. Each run keeps its
screenshots in state_dir/test/<environment>/<time>/. The password is read from the secrets file
(PIA_<NAME>_PASS) and is never printed, logged or captured (screenshots are taken only after sign-in is submitted).
"""
from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .config import PiaEnv

# PeopleSoft's delivered sign-in page (signin.html): fields userid / pwd, button Submit.
USER_FIELDS = ["#userid", "input[name='userid']"]
PASS_FIELDS = ["#pwd", "input[name='pwd']"]
SUBMIT = ["input[name='Submit']", "button[name='Submit']", "#login input[type='submit']", "input[type='submit']"]
LOGIN_ERRORS = ["#login_error", "#ptloginerrorcont", ".ps_signinerror", "#errorText"]
KEEP_RUNS = 20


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


def sign_in_test(page, env: PiaEnv, password: str, outdir: Path, timeout_ms: int = 45_000) -> list[Step]:
    steps: list[Step] = []

    def step(name, ok, t0, detail, shot=None):
        steps.append(Step(name, ok, round(time.monotonic() - t0, 1), detail, shot))
        return ok

    # 1. sign-in page
    t0 = time.monotonic()
    try:
        resp = page.goto(env.url, wait_until="domcontentloaded")
    except Exception as e:
        step("sign-in page", False, t0, f"cannot open {env.url}: {e}".splitlines()[0])
        return steps
    status = resp.status if resp is not None else 0
    if status >= 400:
        step("sign-in page", False, t0, f"HTTP {status} from {env.url}", _shot(page, outdir, "01-signin-page"))
        return steps
    user = _wait_visible(page, USER_FIELDS, timeout_ms)
    pw = _visible(page, PASS_FIELDS)
    if user is None or pw is None:
        step("sign-in page", False, t0, "no PeopleSoft sign-in form (User ID / Password fields) on the page",
             _shot(page, outdir, "01-signin-page"))
        return steps
    step("sign-in page", True, t0, f"HTTP {status}, sign-in form found")

    # 2. sign in (no screenshot before submit: the password field is filled)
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
        step(f"sign in as {env.user}", False, t0, detail, _shot(page, outdir, "02-sign-in-failed"))
        return steps
    step(f"sign in as {env.user}", True, t0, f"homepage loaded (title {detail!r})", _shot(page, outdir, "02-homepage"))

    # 3. sign out
    t0 = time.monotonic()
    try:
        page.goto(logout_url(env.url), wait_until="domcontentloaded")
        back = _wait_visible(page, USER_FIELDS, timeout_ms) is not None
    except Exception as e:
        step("sign out", False, t0, f"{type(e).__name__}: {e}".splitlines()[0], _shot(page, outdir, "03-sign-out"))
        return steps
    step("sign out", back, t0, "back at the sign-in page" if back else "sign-in page did not come back",
         None if back else _shot(page, outdir, "03-sign-out"))
    return steps


def run_browser(env: PiaEnv, password: str, outdir: Path, timeout_ms: int = 45_000) -> list[Step]:
    """Run the test in headless Chromium, identifying as ordinary Chrome."""
    from playwright.sync_api import sync_playwright

    from .token import chrome_context, ensure_usable_tmpdir
    ensure_usable_tmpdir()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = chrome_context(browser, ignore_https_errors=env.ignore_tls_errors)
            ctx.set_default_timeout(timeout_ms)
            return sign_in_test(ctx.new_page(), env, password, outdir, timeout_ms)
        finally:
            browser.close()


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
    ok = failed == 0 and len(steps) == 3
    lines = [f"PeopleSoft test: {env.name} ({env.url})"]
    for s in steps:
        lines.append(f"  {'PASS' if s.ok else 'FAIL'}  {s.name:<24} {s.seconds:>5.1f}s  {s.detail}")
    if len(steps) < 3:
        lines.append("  (later steps not run)")
    lines.append(f"Result: {passed} passed, {failed} failed. Screenshots: {outdir}")
    return f"{PREFIX} test {env.name}: {'PASS' if ok else 'FAIL'}", "\n".join(lines)
