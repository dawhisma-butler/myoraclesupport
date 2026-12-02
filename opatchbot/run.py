"""Orchestration: run one cycle (resolve → fetch → state → notify) and the daily monitor pass."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .aru import AruClient, AuthError
from .config import Config
from .fetch import FetchResult, fetch_manifest, write_manifest
from .manifest import Manifest
from .monitor import (aru_fallback_released, detect, expected_cycles, fetch_alerts_page, late_cycles,  # noqa: F401
                      parse_alerts_page,
                      third_tuesday)
from .notify import (Notifier, summary, msg_changed, msg_first_pass, msg_heartbeat, msg_late, msg_needs_human,
                     msg_oob, msg_window_closed)
from .resolve import resolve_cycle
from .state import LEGAL, CycleRecord, StateStore
from .token import SessionExpired

log = logging.getLogger(__name__)
LOGIN_HINT = "opatchbot login"
EXIT = {"fetched": 0, "partial": 1, "needs_human": 2, "failed": 3, "error": 4, "email_failed": 6}


@dataclass
class Services:
    cfg: Config
    store: StateStore
    client: AruClient
    notifier: Notifier
    page_fetch: Callable[[], str] = fetch_alerts_page
    alert_fetch: Callable[[str], str] = fetch_alerts_page  # one Security Alert page by URL
    browser: Any = None
    token_store: Any = None
    secrets_path: Any = None
    pia_run: Any = None  # runs the PeopleSoft test (piatest.run_browser); replaced in tests
    config_path: Any = None


def peek_record(svc: Services, cycle_id: str) -> CycleRecord:
    """Existing record, or an in-memory one (NOT saved) for ad-hoc commands such as `resolve`."""
    rec = svc.store.load().get(cycle_id)
    if rec:
        return rec
    year, month, kind = cycle_id.split("-")
    return CycleRecord(cycle_id, kind, third_tuesday(int(year), int(month)), "released", None, None, None, None, [])


def _ensure_record(svc: Services, cycle_id: str) -> CycleRecord:
    rec = peek_record(svc, cycle_id)
    if cycle_id not in svc.store.load():
        svc.store.upsert(rec)
    return rec


def carry_verified(new: Manifest, prior_path: Path) -> tuple[set[str], dict[str, str | None]]:
    """Copy verified file names from the previous manifest of this cycle (same patch only).
    Returns (verified set as 'item/file', previous picks as {item: patch})."""
    before: set[str] = set()
    picks: dict[str, str | None] = {}
    if not prior_path.exists():
        return before, picks
    try:
        prior = Manifest.from_json(prior_path)
    except Exception:
        return before, picks
    by_item = {e.item: e for e in prior.entries}
    for e in new.entries:
        p = by_item.get(e.item)
        if p is None:
            continue
        picks[e.item] = p.patch
        if p.patch == e.patch:
            names = {f.name for f in e.files}
            e.verified = [n for n in p.verified if n in names]
            e.earlier = {n: note for n, note in p.earlier.items() if n in names and n not in e.verified}
            before.update(f"{e.item}/{n}" for n in e.verified)
            before.update(f"{e.item}/{n}" for n in e.earlier)
    return before, picks


def _refresh_token_or_raise(svc: Services) -> None:
    """After a 401: force a new token. If the saved session has expired and auto_login is on, the token
    provider signs in again unattended (password + TOTP seed) once and retries; otherwise SessionExpired
    propagates and the operator gets a needs-human email."""
    provider = getattr(svc.client, "_token", None)
    if callable(getattr(provider, "force_refresh", None)):
        provider.force_refresh()  # type: ignore[union-attr]
        return
    if svc.browser is None or svc.token_store is None:
        raise SessionExpired("no browser session configured")
    from .token import fetch_token_with_relogin, make_relogin
    relogin = make_relogin(svc.browser, svc.secrets_path, getattr(svc.cfg, "auto_login", True))
    svc.token_store.write(fetch_token_with_relogin(svc.browser, relogin))


def _resolve_and_fetch(svc: Services, cycle_id: str, scheduled: date, stage: Path, areas: set[str] | None = None,
                       items: set[str] | None = None, refetch: bool = False) -> tuple[Manifest, FetchResult, set[str], dict]:
    manifest = resolve_cycle(cycle_id, scheduled, svc.cfg, svc.client, areas, items)
    before, prev_picks = carry_verified(manifest, stage / "manifest.json")
    if refetch:  # forget "downloaded before" notes so those files are fetched again
        for e in manifest.entries:
            e.earlier.clear()
    result = fetch_manifest(manifest, svc.cfg, svc.client, write=areas is None and items is None, refetch=refetch)
    if result.auth_failed:
        raise AuthError("token rejected during download")
    return manifest, result, before, prev_picks


def run_filtered(cycle_id: str, svc: Services, areas: set[str] | None, items: set[str] | None = None,
                 refetch: bool = False) -> int:
    """Manual `run --type ... / --item ...`: resolve and fetch only the selected items, merge them into the cycle's
    manifest.json, print a summary. Cycle status, the monitor's once-per-day marker and email are left alone,
    so a partial run never looks like a completed cycle. 0 all selected items verified, 1 not all, 2 needs
    human, 4 error."""
    rec = peek_record(svc, cycle_id)
    stage = svc.cfg.stage_root / cycle_id
    try:
        try:
            manifest, result, _, _ = _resolve_and_fetch(svc, cycle_id, rec.scheduled, stage, areas, items, refetch)
        except AuthError as e:
            log.warning("%s: %s; refreshing token and retrying once", cycle_id, e)
            _refresh_token_or_raise(svc)
            manifest, result, _, _ = _resolve_and_fetch(svc, cycle_id, rec.scheduled, stage, areas, items, refetch)
    except (AuthError, SessionExpired) as e:
        log.error("%s: %s", cycle_id, e)
        print(f"needs human: {e}\nRun: {LOGIN_HINT}")
        return EXIT["needs_human"]
    except Exception as e:
        log.exception("%s: filtered run failed: %s", cycle_id, e)
        print(f"error: {type(e).__name__}: {e}")
        return EXIT["error"]
    prior = None
    if (stage / "manifest.json").exists():
        try:
            prior = Manifest.from_json(stage / "manifest.json")
        except Exception:
            prior = None
    write_manifest(svc.cfg, manifest.merged_into(prior))
    label = ", ".join(sorted(areas or set()) + sorted(items or set()))
    print(f"Filtered run ({label}); cycle status and email unchanged.\n")
    print(summary(manifest, result))
    complete = manifest.all_verified() and not any(e.status == "missing" for e in manifest.entries)
    return 0 if complete else 1


def run_cycle(cycle_id: str, svc: Services, today: date, areas: set[str] | None = None,
              items: set[str] | None = None, refetch: bool = False) -> int:
    """0 fetched, 1 partial, 2 needs human, 3 failed (window closed with gaps), 4 error, 6 email failed.
    With `areas` (--type) or `items` (--item) this is a manual partial run: see run_filtered."""
    if areas or items:
        return run_filtered(cycle_id, svc, areas, items, refetch)
    rec = _ensure_record(svc, cycle_id)
    stage = svc.cfg.stage_root / cycle_id
    try:
        try:
            manifest, result, before, prev_picks = _resolve_and_fetch(svc, cycle_id, rec.scheduled, stage, refetch=refetch)
        except AuthError as e:
            log.warning("%s: %s; refreshing token and retrying once", cycle_id, e)
            _refresh_token_or_raise(svc)
            manifest, result, before, prev_picks = _resolve_and_fetch(svc, cycle_id, rec.scheduled, stage, refetch=refetch)
    except (AuthError, SessionExpired) as e:
        log.error("%s: %s", cycle_id, e)
        records = svc.store.load(); rec = records[cycle_id]
        rec.last_run, rec.last_result = datetime.now(timezone.utc), f"needs human: {e}"
        svc.store.save(records)
        svc.notifier.send(*msg_needs_human(cycle_id, LOGIN_HINT))
        return EXIT["needs_human"]
    except Exception as e:  # transient network/ARU/browser failure: record, report, retry tomorrow
        log.exception("%s: run failed: %s", cycle_id, e)
        records = svc.store.load(); rec = records[cycle_id]
        rec.last_run, rec.last_result = datetime.now(timezone.utc), f"error: {type(e).__name__}: {str(e)[:200]}"
        svc.store.save(records)
        return EXIT["error"]

    after = {f"{e.item}/{n}" for e in manifest.entries for n in [*e.verified, *e.earlier]}
    picks = {e.item: e.patch for e in manifest.entries}
    picks_changed = any(prev_picks.get(k) is not None and prev_picks.get(k) != v for k, v in picks.items())
    complete = manifest.all_verified() and not any(e.status == "missing" for e in manifest.entries)
    window_end = rec.scheduled + timedelta(days=svc.cfg.window_after_days)
    closed = today > window_end

    records = svc.store.load(); rec = records[cycle_id]
    new_status = "fetched" if complete else ("failed" if closed else "partial")
    if rec.status != new_status and (rec.status, new_status) in LEGAL:
        rec.status = new_status
    rec.last_run = datetime.now(timezone.utc)
    rec.last_result = (f"{result.verified} downloaded, {result.linked} linked, {result.skipped} present, "
                       f"{result.earlier} downloaded before, {len(result.failed)} failed")

    extra = _auto_prune(svc) if complete else ""
    sent_ok = True
    if closed and "window_closed" not in rec.notified:
        sent_ok = svc.notifier.send(*msg_window_closed(manifest, result, extra))
        if sent_ok:
            rec.notified.append("window_closed")
    elif "first_pass" not in rec.notified:
        sent_ok = svc.notifier.send(*msg_first_pass(manifest, result, extra))
        if sent_ok:
            rec.notified.append("first_pass")
    elif (after - before) or picks_changed:
        changed = sorted(after - before) or [f"{k}: {prev_picks.get(k)} -> {v}" for k, v in picks.items() if prev_picks.get(k) != v]
        sent_ok = svc.notifier.send(*msg_changed(manifest, result, changed, extra))
    rc = EXIT[new_status]
    if not sent_ok:
        rec.last_result += "; email failed"
        rc = rc or EXIT["email_failed"]
    svc.store.save(records)
    return rc


def monitor_once(svc: Services, today: date) -> int:
    html = None
    try:
        html = svc.page_fetch()
        cycles = parse_alerts_page(html, today)
        if not cycles:
            raise ValueError("no cycles parsed from security-alerts page")
        newly = detect(cycles, svc.store, today)
    except Exception as e:  # page unreachable or format changed: ARU fallback for due cycles
        log.warning("security-alerts page unusable (%s); using ARU fallback", e)
        newly = []
        records = svc.store.load()
        for c in expected_cycles(today):  # make sure this month's and next month's cycles are tracked
            if c.cycle_id not in records:
                records[c.cycle_id] = CycleRecord(c.cycle_id, c.kind, c.scheduled, "scheduled", None, None, None, None, [])
        for rec in records.values():
            if rec.status == "scheduled" and rec.scheduled <= today:
                try:
                    if aru_fallback_released(svc.client, rec.scheduled, svc.cfg.inventory, svc.cfg.window_before_days):
                        rec.status, rec.released_seen = "released", today
                        newly.append(rec.cycle_id)
                except Exception as e2:
                    log.warning("ARU fallback failed for %s: %s", rec.cycle_id, e2)
        svc.store.save(records)

    worst = 0
    records = svc.store.load()
    for rec in sorted(records.values(), key=lambda r: r.scheduled):
        if rec.kind == "OOB" or rec.status not in ("released", "partial", "failed", "fetched"):
            continue  # out-of-band folders are handled by oob_pass below
        window_end = rec.scheduled + timedelta(days=svc.cfg.window_after_days)
        if rec.cycle_id in newly and today > window_end:
            rec.status, rec.last_result = "failed", "missed: first seen after window closed"
            svc.store.upsert(rec)
            continue
        if today > window_end and "window_closed" in rec.notified:
            continue  # window closed and final email sent; nothing more to do
        if today > window_end + timedelta(days=3):
            continue  # long closed (e.g. historical); never ran, nothing to report
        if rec.last_run and rec.last_run.date() == today:
            continue  # at most one run per cycle per day
        try:
            worst = max(worst, run_cycle(rec.cycle_id, svc, today))
        except Exception as e:  # belt and braces: one cycle must not stop the others
            log.exception("%s: unexpected failure: %s", rec.cycle_id, e)
            worst = max(worst, EXIT["error"])

    try:
        worst = max(worst, oob_pass(svc, today, html=html))
    except Exception as e:  # never let the out-of-band check stop the late-cycle check
        log.exception("out-of-band check failed: %s", e)
        worst = max(worst, EXIT["error"])

    records = svc.store.load()
    for rec in late_cycles(svc.store, today):
        if "late" not in records[rec.cycle_id].notified and svc.notifier.send(*msg_late(rec)):
            records[rec.cycle_id].notified.append("late")
    svc.store.save(records)
    return worst


def heartbeat(svc: Services, today: date) -> int:
    upcoming = sorted((r for r in svc.store.load().values() if r.scheduled >= today and r.kind != "OOB"),
                      key=lambda r: r.scheduled)
    return 0 if svc.notifier.send(*msg_heartbeat(upcoming[0] if upcoming else None)) else 1


def _auto_prune(svc: Services) -> str:
    """After a verified download: prune the staging server when auto_prune is on. Returns text for the email."""
    if not getattr(svc.cfg, "auto_prune", False):
        return ""
    from .retention import prune_staging, report
    try:
        res = prune_staging(svc.cfg, apply=True)
    except Exception as e:
        log.exception("automatic prune failed: %s", e)
        return f"Automatic prune failed: {type(e).__name__}: {e}"
    if not res.removed and not res.folders:
        return ""
    log.info("pruned %d file(s), %d folder(s)", len(res.removed), len(res.folders))
    return (f"Older bundles removed from the staging server (keep_bundles: {svc.cfg.keep_bundles}):\n"
            + report([res], apply=True))


def oob_pass(svc: Services, today: date, dry_run: bool = False, html: str | None = None) -> int:
    """Out-of-band check (see oob.py): newer bundles, watched add-on patches, Security Alerts. Downloads into the
    month's YYYY-MM-OOB folder and emails. 0 ok/nothing new, 1 incomplete, 2 needs human, 6 email failed."""
    from . import oob
    cfg = svc.cfg
    alerts, alert_record = [], None
    alert_status = "not checked (security-alerts page not read)"
    if html is not None:
        try:
            alerts, alert_record, alert_status = oob.new_alerts(cfg, html, svc.alert_fetch)
        except Exception as e:
            log.warning("Security Alerts check failed: %s", e)
            alert_status = f"check failed ({e})"
    relevant = [a for a in alerts if a.items]

    def look():
        newer, notes = oob.find_newer(cfg, svc.client, today)
        return newer, oob.check_watches(cfg, svc.client), notes

    def download(found):
        cid = oob.oob_cycle_id(today)
        out = []
        if found:
            m = oob.stage_manifest(cfg, cid, [f.entry for f in found], today)
            out.append((m, fetch_manifest(m, cfg, svc.client)))
        for other in sorted({c for c, _ in oob.incomplete(cfg)} - {m.cycle_id for m, _ in out}):
            m = Manifest.from_json(cfg.stage_root / other / "manifest.json")
            out.append((m, fetch_manifest(m, cfg, svc.client)))
        if any(r.auth_failed for _, r in out):
            raise AuthError("token rejected during download")
        return out

    try:
        try:
            newer, watched, notes = look()
            if dry_run:
                return _oob_dry_run(alerts, newer, watched, notes, alert_status)
            results = download(newer + watched)
        except AuthError as e:
            log.warning("out-of-band check: %s; refreshing token and retrying once", e)
            _refresh_token_or_raise(svc)
            newer, watched, notes = look()
            if dry_run:
                return _oob_dry_run(alerts, newer, watched, notes, alert_status)
            results = download(newer + watched)
    except (AuthError, SessionExpired) as e:
        log.error("out-of-band check: %s", e)
        svc.notifier.send(*msg_needs_human("the out-of-band check", LOGIN_HINT))
        return EXIT["needs_human"]

    found = newer + watched
    records = svc.store.load()
    newly_complete = []
    for m, r in results:
        complete = m.all_verified()
        rec = records.get(m.cycle_id) or CycleRecord(m.cycle_id, "OOB", today, "partial", None, today, None, None, [])
        was = rec.status
        rec.status = "fetched" if complete else "partial"
        rec.last_run = datetime.now(timezone.utc)
        rec.last_result = (f"{r.verified} downloaded, {r.linked} linked, {r.skipped} present, "
                           f"{r.earlier} downloaded before, {len(r.failed)} failed")
        records[m.cycle_id] = rec
        if complete and was != "fetched":
            newly_complete.append(m.cycle_id)
    svc.store.save(records)
    if watched:
        watches = oob.load_watches(cfg)
        done = {e.item for m, _ in results for e in m.entries if e.base and e.all_verified}
        for f in watched:
            bug = f.entry.item.rsplit("-", 1)[1]
            if f.entry.item in done and bug in watches:
                watches[bug].update(status="downloaded", patch=f.entry.patch, cycle=oob.oob_cycle_id(today),
                                    when=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        oob.save_watches(cfg, watches)
    complete_all = all(m.all_verified() for m, _ in results)
    extra = _auto_prune(svc) if results and complete_all and (found or newly_complete) else ""
    rc = 0 if complete_all else EXIT["partial"]
    if found or relevant or newly_complete:
        if not svc.notifier.send(*msg_oob(relevant, found, results, extra, oob.oob_cycle_id(today))):
            return rc or EXIT["email_failed"]  # alert record not saved: the alert is reported again tomorrow
    if alert_record is not None:
        oob.save_alerts(cfg, alert_record)
    return rc


def _oob_dry_run(alerts, newer, watched, notes, alert_status="") -> int:
    print("Out-of-band check (dry run: nothing downloaded):")
    for f in newer:
        print(f"  newer bundle   {f.entry.item:<14} patch {f.entry.patch}  {f.entry.abstract}  "
              f"(released {f.entry.released.date()}; {f.why})")
        for c in f.changes:
            print(f"                   {c}")
    for f in watched:
        print(f"  watched add-on {f.entry.item:<14} patch {f.entry.patch}  {f.entry.abstract}  ({f.why})")
    if not newer and not watched:
        print("  nothing newer than what is staged")
    for n in notes:
        print(f"  note: {n}")
    print(f"  Security Alerts: {alert_status}")
    for a in alerts:
        print(f"  Security Alert {a.cve} ({a.version}): " + (", ".join(a.items) if a.items else "not relevant to the inventory"))
    return 0
