"""Out-of-band patches: what Oracle releases between the scheduled CPU/CSPU cycles.

Three sources, all checked by the daily `monitor` (and on demand by `opatchbot oob`):

1. Newer bundles. For each inventory item with the out-of-band check on (PeopleTools, middleware and database
   bundles by default), search Oracle for the item's patch exactly as a cycle would, without the date window,
   and compare with the newest bundle already staged. A newer patch (or a re-issue of the same patch with new
   files) is downloaded at once. Skipped while a scheduled cycle that covers the item is in its window; the cycle
   picks it up then.
2. Watched add-on patches (`opatchbot watch <bug> --item <item>`): bug numbers that go on top of an item's bundle,
   e.g. the interim patch named by a Security Alert. Downloaded as soon as Oracle publishes them.
3. Security Alerts on oracle.com/security-alerts. A new alert (or a new revision of one) whose page names one
   of an item's products is emailed as URGENT, with what was found to download.

Everything downloaded goes into the month's out-of-band folder, <stage_root>/YYYY-MM-OOB/<area>/<item>/, which
`opatchbot distribute YYYY-MM-OOB` sends to the servers as <dest>/<Mon><YY>-OOB/<item>/.
"""
from __future__ import annotations

import html as htmllib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .aru import Patch
from .config import Config, InventoryItem, cycle_kind
from .manifest import Manifest, ManifestEntry
from .monitor import third_tuesday
from .resolve import Window, resolve_item
from .retention import _manifests

log = logging.getLogger(__name__)
WATCH_FILE = "watch.json"
ALERTS_FILE = "alerts.json"
GENERIC_PLATFORM = 2000
# Oracle product names (as Security Alerts write them) that make an alert relevant, by inventory area
DEFAULT_ALERT_PRODUCTS = {
    "peopletools": ["PeopleSoft Enterprise PeopleTools", "PeopleTools"],
    "middleware": ["WebLogic Server", "Tuxedo", "Java SE", "Oracle HTTP Server", "PeopleSoft Enterprise PeopleTools"],
    "apps": ["PeopleSoft Enterprise"],
    "database": ["Oracle Database Server", "Oracle Database", "Java VM", "OJVM"],
}


def oob_cycle_id(today: date) -> str:
    return f"{today.year}-{today.month:02d}-OOB"


# -- what is staged now -----------------------------------------------------------------------------------
def current_bundles(cfg: Config) -> dict[str, ManifestEntry]:
    """item -> the newest bundle entry staged for it (any cycle or out-of-band folder)."""
    out: dict[str, ManifestEntry] = {}
    for _, m in _manifests(cfg.stage_root):
        for e in m.entries:
            if e.base or e.status != "resolved" or not e.patch or e.released is None:
                continue
            have = out.get(e.item)
            if have is None or e.released > have.released:
                out[e.item] = e
    return out


def cycle_window_covering(item: InventoryItem, today: date, cfg: Config) -> str | None:
    """The scheduled cycle whose window includes today and that includes this item, if any."""
    for delta in (-1, 0, 1):
        y, m = today.year, today.month + delta
        if m < 1:
            y, m = y - 1, 12
        elif m > 12:
            y, m = y + 1, 1
        kind = cycle_kind(m, cfg)
        if item.cadence == "quarterly" and kind == "CSPU":
            continue
        sched = third_tuesday(y, m)
        if sched - timedelta(days=cfg.window_before_days) <= today <= sched + timedelta(days=cfg.window_after_days):
            return f"{y}-{m:02d}-{kind}"
    return None


@dataclass
class Found:
    entry: ManifestEntry
    why: str
    changes: list[str] = field(default_factory=list)  # for a re-issued patch: which files differ


def _same_file(a, b) -> bool:
    """Same content as far as Oracle's listing tells: checksums when both sides have one, else the size."""
    if a.sha256 and b.sha256:
        return a.sha256.lower() == b.sha256.lower()
    return a.size == b.size


def file_changes(had, now) -> list[str]:
    """How a patch's file list differs from the staged one (empty if it doesn't)."""
    old, new = {f.name: f for f in had}, {f.name: f for f in now}
    out = [f"new file {n} ({new[n].size:,} bytes)" for n in sorted(new.keys() - old.keys())]
    out += [f"no longer listed: {n}" for n in sorted(old.keys() - new.keys())]
    for n in sorted(old.keys() & new.keys()):
        a, b = old[n], new[n]
        if not _same_file(a, b):
            what = "checksum" if a.sha256 and b.sha256 else "size"
            out.append(f"{n}: {what} changed (size {a.size:,} -> {b.size:,} bytes)")
    return out


def find_newer(cfg: Config, client, today: date) -> tuple[list[Found], list[str]]:
    """(newer bundles to download, notes on items skipped)."""
    have = current_bundles(cfg)
    found, notes = [], []
    for item in cfg.inventory:
        if not item.oob_enabled:
            continue
        cur = have.get(item.name)
        if cur is None:
            continue  # never staged: the next cycle fetches it
        cyc = cycle_window_covering(item, today, cfg)
        if cyc:
            notes.append(f"{item.name}: {cyc} is in its window; the cycle run picks up anything new")
            continue
        e = resolve_item(item, client, Window(cur.released.date() + timedelta(days=1), today), "OOB")
        if e.status != "resolved" or e.released is None:
            continue
        if e.patch != cur.patch and e.released > cur.released:
            found.append(Found(e, f"newer than {cur.patch} ({cur.abstract}, released {cur.released.date()})"))
        elif e.patch == cur.patch and (changes := file_changes(cur.files, e.files)):
            found.append(Found(e, f"Oracle re-issued patch {cur.patch} with different files", changes))
    return found, notes


# -- watched add-on patches -------------------------------------------------------------------------------
def load_watches(cfg: Config) -> dict[str, dict]:
    p = cfg.state_dir / WATCH_FILE
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception as e:
        log.warning("%s unreadable (%s)", p, e)
        return {}


def save_watches(cfg: Config, watches: dict[str, dict]) -> None:
    p = cfg.state_dir / WATCH_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(watches, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(p)


def _pick_for(item: InventoryItem, patches: list[Patch]) -> Patch | None:
    same = [p for p in patches if p.platform_id == item.platform_id] or \
           [p for p in patches if p.platform_id in (GENERIC_PLATFORM, None)] or patches
    same = [p for p in same if p.files]
    return max(same, key=lambda p: (p.released, p.updated)) if same else None


def check_watches(cfg: Config, client) -> list[Found]:
    have = current_bundles(cfg)
    items = {i.name: i for i in cfg.inventory}
    found = []
    for bug, w in sorted(load_watches(cfg).items()):
        if w.get("status") == "downloaded":
            continue
        item = items.get(w.get("item", ""))
        if item is None:
            log.warning("watch %s: item %s is not in the inventory; skipped", bug, w.get("item"))
            continue
        p = _pick_for(item, client.search(bug=bug))
        if p is None:
            continue
        base = have.get(item.name)
        e = ManifestEntry(f"{item.name}-{bug}", item.area, "resolved", p.number, p.abstract, p.platform_id or item.platform_id,
                          p.released, f"watched add-on for {item.name}" + (f": {w['note']}" if w.get("note") else ""),
                          list(p.files), [], base=item.name, base_patch=base.patch if base else None)
        found.append(Found(e, f"watched since {w.get('added', '?')}" + (f" ({w['note']})" if w.get("note") else "")))
    return found


# -- Security Alerts --------------------------------------------------------------------------------------
@dataclass
class Alert:
    cve: str
    url: str
    version: str                       # "Rev 2, 30 October 2026"
    items: list[str] = field(default_factory=list)  # inventory items whose products the alert names
    score: str | None = None           # CVSS base score, when the page states one


_ALERT_ROW = re.compile(r'<a[^>]+href="([^"]*alert-(cve-\d{4}-\d+)\.html)"[^>]*>.*?</a>\s*</td>\s*<td[^>]*>(.*?)</td>',
                        re.I | re.S)


def parse_alerts(html: str) -> list[Alert]:
    out = {}
    for href, cve, ver in _ALERT_ROW.findall(html):
        url = href if href.startswith("http") else "https://www.oracle.com" + href
        out.setdefault(cve.upper(), Alert(cve.upper(), url, " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", ver)).split())))
    return list(out.values())


def _alert_text(html: str) -> str:
    text = re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style|nav|header|footer)\b.*?</\1>", " ", html))))
    start = max(text.find("Description"), 0)
    end = text.find("Modification History", start)
    return text[start:end if end > 0 else None]


def assess(alert: Alert, page: str, inventory: list[InventoryItem]) -> Alert:
    text = _alert_text(page).lower()
    alert.items = [i.name for i in inventory
                   if any(p.lower() in text for p in (i.alert_products or DEFAULT_ALERT_PRODUCTS.get(i.area, [])))]
    m = re.search(r"base score\D{0,40}?(\d{1,2}\.\d)", text)
    alert.score = m.group(1) if m else None
    return alert


def new_alerts(cfg: Config, html: str, fetch) -> tuple[list[Alert], dict | None, str]:
    """Alerts that are new (or have a new revision) since the last check, assessed against the inventory, the
    updated {cve: version} record (saved by the caller once the email has gone) and a one-line status. The first
    check records what is already listed without reporting it."""
    p = cfg.state_dir / ALERTS_FILE
    first = not p.exists()
    try:
        seen = {} if first else json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        seen, first = {}, True
    listed = parse_alerts(html)
    if not listed:  # page unreadable or its format changed: never record "no alerts" (tomorrow all would look new)
        log.warning("no Security Alerts found on the security-alerts page; alert check skipped")
        return [], None, "page read, but no alerts found on it (format changed?); not checked"
    record = dict(seen)
    fresh = []
    for a in listed:
        record[a.cve] = a.version
        if first or seen.get(a.cve) == a.version:
            continue
        try:
            fresh.append(assess(a, fetch(a.url), cfg.inventory))
        except Exception as e:  # report it anyway: an unreadable alert is still an alert
            log.warning("%s: alert page unreadable (%s)", a.cve, e)
            a.items = ["(page unreadable; check it)"]
            fresh.append(a)
    if first:
        status = f"{len(listed)} listed on Oracle's page; first check, so they are recorded without being reported"
    else:
        status = f"{len(listed)} listed on Oracle's page, {len(fresh)} new or revised since the last check"
    return fresh, record, status


def save_alerts(cfg: Config, record: dict) -> None:
    p = cfg.state_dir / ALERTS_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(p)


# -- folder for the month's out-of-band downloads ---------------------------------------------------------
def incomplete(cfg: Config) -> list[tuple[str, ManifestEntry]]:
    """Out-of-band entries whose files are not all verified yet (retried every day)."""
    return [(m.cycle_id, e) for _, m in _manifests(cfg.stage_root) if m.kind == "OOB"
            for e in m.entries if e.status == "resolved" and not e.all_verified]


def stage_manifest(cfg: Config, cycle_id: str, entries: list[ManifestEntry], today: date) -> Manifest:
    """The cycle's out-of-band manifest with `entries` added or replacing the same items."""
    path = cfg.stage_root / cycle_id / "manifest.json"
    prior = Manifest.from_json(path) if path.exists() else None
    new = Manifest(cycle_id, "OOB", today, datetime.now(timezone.utc), entries)
    return new.merged_into(prior)
