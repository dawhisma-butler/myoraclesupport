"""What each server still needs: the newest downloaded patch of each of its items against what is installed there.

`opatchbot pending` reads every cycle manifest under stage_root (scheduled cycles and out-of-band folders) and
keeps, per inventory item, the newest patch downloaded so far. Database Release Updates, OJVM, JDK bundles and
PeopleTools patches are cumulative, so only the newest one matters: skipped months collapse into one line.

What is installed is read on each server in `distribute.targets`, over the same ssh access `distribute` uses,
and nothing is changed there:

* database servers (`oracle_homes`): `opatch lspatches` and `opatch version` in each Oracle home;
* Windows PeopleSoft servers (`domains_cfg`): the release in column 6 of that server's domains.cfg (the file
  setEnv.bat reads), per domain, and which ps_home<release> folders exist under `pt_base`.

Middleware DPKs and application patchsets are listed but not compared yet: their installed version is not
readable from outside.
"""
from __future__ import annotations

import fnmatch
import logging
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import Config, Target
from .distribute import Runner, _explain, _remote, _run, _win
from .manifest import Manifest
from .state import CYCLE_ID

log = logging.getLogger(__name__)

APPLY, OK, NOT_CHECKED, UNKNOWN = "APPLY", "ok", "not checked", "unknown"

# installed-patch descriptions in `opatch lspatches`, per selector (version is group 1)
INSTALLED_RX = {
    "db_release_update": re.compile(r"Database Release Update\s*:\s*([\d.]+)", re.I),
    "db_ojvm": re.compile(r"OJVM RELEASE UPDATE\s*:?\s*([\d.]+)", re.I),
    "db_jdk": re.compile(r"JDK BUNDLE PATCH\s*:?\s*([\d.]+)", re.I),
}
# how many leading version numbers decide "newer": 19.33.0.0.0 vs 19.32.0.0.260421 -> (19, 33)
SIGNIFICANT = {"db_release_update": 2, "db_ojvm": 2, "db_jdk": None, "opatch": None, "pt_product_dpk": None}


@dataclass
class Available:
    item: str            # inventory item or add-on name
    target_item: str     # inventory item it belongs to (for matching distribute.targets items)
    selector: str | None  # None for add-on patches
    area: str
    patch: str
    abstract: str
    released: datetime | None
    cycle: str           # cycle in which this patch was first downloaded
    downloaded: bool
    files: list[str] = field(default_factory=list)

    def describe(self) -> str:
        s = f"{self.patch} {self.abstract} (from {self.cycle})"
        return s if self.downloaded else s + " - not fully downloaded"


@dataclass
class Line:
    state: str
    item: str
    available: str
    installed: str = ""
    note: str = ""
    selector: str | None = "other"


@dataclass
class HostReport:
    host: str
    lines: list[Line] = field(default_factory=list)
    error: str | None = None

    @property
    def to_apply(self) -> int:
        return sum(1 for ln in self.lines if ln.state == APPLY)


# -- what has been downloaded ------------------------------------------------------------------------------
def available(cfg: Config) -> dict[str, Available]:
    """Newest resolved patch per item (and per add-on) across every cycle folder under stage_root."""
    selectors = {i.name: i.selector for i in cfg.inventory}
    best: dict[str, Available] = {}
    root = Path(cfg.stage_root)
    if not root.exists():
        return best
    for d in sorted(p for p in root.iterdir() if CYCLE_ID.fullmatch(p.name) and (p / "manifest.json").exists()):
        try:
            m = Manifest.from_json(d / "manifest.json")
        except Exception as e:
            log.warning("%s unreadable: %s", d / "manifest.json", e)
            continue
        for e in m.entries:
            if e.status != "resolved" or not e.patch:
                continue
            a = Available(e.item, e.target_item, None if e.base else selectors.get(e.item), e.area, e.patch,
                          e.abstract or "", e.released, m.cycle_id, e.all_verified, [f.name for f in e.files])
            old = best.get(e.item)
            if old is not None and old.patch == a.patch:
                old.downloaded = old.downloaded or a.downloaded  # same patch again in a later cycle: keep the first
                continue
            if old is None or _newer(a, old):
                best[e.item] = a
    return best


def _newer(a: Available, b: Available) -> bool:
    ka = (a.released or datetime.min.replace(tzinfo=None), a.cycle)
    kb = (b.released or datetime.min.replace(tzinfo=None), b.cycle)
    try:
        return ka > kb
    except TypeError:  # one aware, one naive datetime
        return (a.released.timestamp() if a.released else 0, a.cycle) > (b.released.timestamp() if b.released else 0, b.cycle)


# -- versions ----------------------------------------------------------------------------------------------
def vtuple(s: str | None, n: int | None = None) -> tuple[int, ...]:
    nums = tuple(int(x) for x in re.findall(r"\d+", s or ""))
    return nums[:n] if n else nums


def available_version(a: Available) -> str | None:
    """Version a patch brings, from its description: 19.33.0.0.0, 12.2.0.1.55 (OPatch), 8.62.15 (PeopleTools)."""
    if a.selector == "opatch":
        m = re.search(r"OPatch\s+([\d.]+\d)", a.abstract, re.I)
    elif a.selector == "pt_product_dpk":
        m = re.search(r"\bPT\s+(\d+\.\d+\.\d+)", a.abstract) or next(
            (r for r in (re.search(r"PEOPLETOOLS-\w+-(\d+\.\d+\.\d+)", f) for f in a.files) if r), None)
    else:
        m = re.search(r"(\d+(?:\.\d+){2,})\s*$", a.abstract)
    return m.group(1) if m else None


# -- database servers --------------------------------------------------------------------------------------
@dataclass
class Home:
    patches: dict[str, str] = field(default_factory=dict)  # patch number -> description
    opatch: str | None = None
    error: str | None = None
    base_only: bool = False  # "There are no Interim patches installed": nothing applied since install


def db_script(homes: list[str]) -> str:
    q = shlex.quote
    parts = []
    for h in homes:
        parts.append(f"echo {q('@@HOME ' + h)}; ORACLE_HOME={q(h)} {q(h + '/OPatch/opatch')} lspatches 2>&1; "
                     f"echo @@OPATCH; ORACLE_HOME={q(h)} {q(h + '/OPatch/opatch')} version 2>&1")
    return "; ".join(parts) + "; true"


def parse_db(out: str) -> dict[str, Home]:
    homes: dict[str, Home] = {}
    cur: Home | None = None
    section = ""
    text: dict[str, list[str]] = {}
    for raw in out.splitlines():
        line = raw.strip()
        if line.startswith("@@HOME "):
            name = line[7:]
            cur = homes.setdefault(name, Home())
            section, text[name] = "patches", []
            continue
        if cur is None:
            continue
        if line == "@@OPATCH":
            section = "opatch"
            continue
        text[name].append(line)
        if section == "patches":
            m = re.match(r"^(\d{6,});(.*)$", line)
            if m:
                cur.patches[m.group(1)] = m.group(2).strip()
            elif re.search(r"no interim patches installed", line, re.I):
                cur.base_only = True
        else:
            m = re.match(r"OPatch Version:\s*([\d.]+)", line, re.I)
            if m:
                cur.opatch = m.group(1)
    for name, h in homes.items():
        if not h.patches and h.opatch is None and not h.base_only:
            first = next((ln for ln in text.get(name, []) if ln), "")
            if "no such file" in first.lower():
                h.error = f"{name}/OPatch/opatch not found; check oracle_homes against /etc/oratab on the server"
            else:
                h.error = " ".join(first.split())[:200] or "no output from opatch"
    return homes


def compare_db(a: Available, home: Home) -> Line:
    want = available_version(a)
    if a.selector is None:  # add-on patch: installed or not, by number
        if a.patch in home.patches:
            return Line(OK, a.item, a.describe(), "installed")
        return Line(APPLY, a.item, a.describe(), "none")
    if a.selector == "opatch":
        have = home.opatch
        if have is None:
            return Line(UNKNOWN, a.item, a.describe(), "", "opatch version gave no answer")
        if want and vtuple(have) >= vtuple(want):
            return Line(OK, a.item, a.describe(), f"OPatch {have}")
        return Line(APPLY, a.item, a.describe(), f"OPatch {have}", "install the newer OPatch first")
    if a.patch in home.patches:
        return Line(OK, a.item, a.describe(), "installed")
    rx = INSTALLED_RX.get(a.selector)
    if rx is None:
        return Line(NOT_CHECKED, a.item, a.describe())
    found = [m.group(1) for d in home.patches.values() for m in [rx.search(d)] if m]
    if not found:
        return Line(APPLY, a.item, a.describe(), "none installed" if home.patches else "no patches installed (base release)")
    n = SIGNIFICANT.get(a.selector)
    have = max(found, key=lambda v: vtuple(v))
    if want and vtuple(have, n) >= vtuple(want, n):
        return Line(OK, a.item, a.describe(), have + (" (newer)" if vtuple(have, n) > vtuple(want, n) else ""))
    return Line(APPLY, a.item, a.describe(), have)


# -- Windows PeopleSoft servers ----------------------------------------------------------------------------
def win_script(t: Target) -> str:
    # echo. first: a domains.cfg without a final line break would otherwise swallow the marker
    return (f'(type "{_win(t.domains_cfg)}") & echo. & echo @@HOMES & (dir /b /ad "{_win(t.pt_base)}\\ps_home*" 2>nul)'
            " & exit /b 0")


def parse_win(out: str) -> tuple[dict[str, str | None], set[str]]:
    """{domain: release or None} from domains.cfg (column 1 and 6), and the installed ps_home releases."""
    domains: dict[str, str | None] = {}
    homes: set[str] = set()
    part = "cfg"
    for raw in out.splitlines():
        line = raw.strip()
        if "@@HOMES" in line:  # normally on its own line; tolerate it glued to the last line of domains.cfg
            before = line.split("@@HOMES", 1)[0].strip()
            if before and part == "cfg" and not before.startswith("#"):
                cols = before.split()
                domains[cols[0]] = cols[5] if len(cols) >= 6 else None
            part = "homes"
            continue
        if not line:
            continue
        if part == "cfg":
            if line.startswith("#"):
                continue
            cols = line.split()
            domains[cols[0]] = cols[5] if len(cols) >= 6 else None
        else:
            m = re.fullmatch(r"ps_home(\d+\.\d+\.\d+)", line, re.I)
            if m:
                homes.add(m.group(1))
    return domains, homes


def compare_pt(a: Available, domains: dict[str, str | None], homes: set[str]) -> list[Line]:
    want = available_version(a)
    if not want:
        return [Line(UNKNOWN, a.item, a.describe(), "", "cannot tell the release from the patch description")]
    family = vtuple(want, 2)
    lines = []
    for dom, rel in domains.items():
        if rel is None:
            continue
        if vtuple(rel, 2) != family:
            continue
        label = f"{a.item} {dom}"
        if vtuple(rel) >= vtuple(want):
            lines.append(Line(OK, label, a.describe(), f"runs {rel}"))
        elif want in homes:
            lines.append(Line(APPLY, label, a.describe(), f"runs {rel}",
                              f"ps_home{want} is installed: switch the domain (domains.cfg column 6) and reconfigure it"))
        else:
            lines.append(Line(APPLY, label, a.describe(), f"runs {rel}", f"install PeopleTools {want}"))
    if not lines:
        missing = [d for d, r in domains.items() if r is None]
        note = (f"no domain on {'.'.join(map(str, family))} in domains.cfg"
                + (f"; no release (column 6) for {', '.join(missing)}" if missing else ""))
        lines.append(Line(UNKNOWN, a.item, a.describe(), "", note))
    return lines


# -- one server --------------------------------------------------------------------------------------------
def _mine(t: Target, avail: dict[str, Available]) -> list[Available]:
    return [a for a in sorted(avail.values(), key=lambda a: (a.target_item, a.item))
            if any(fnmatch.fnmatchcase(a.target_item, p) for p in t.items)]


def _home_for(t: Target, a: Available) -> str | None:
    for pat, home in (t.oracle_homes or {}).items():
        if fnmatch.fnmatchcase(a.target_item, pat):
            return home
    return None


def check_target(cfg: Config, t: Target, avail: dict[str, Available], run: Runner = _run) -> HostReport:
    rep = HostReport(t.host)
    mine = _mine(t, avail)
    if not mine:
        rep.error = "nothing downloaded yet for this server's items"
        return rep
    db = [a for a in mine if a.area == "database"]
    pt = [a for a in mine if a.selector == "pt_product_dpk"]
    rest = [a for a in mine if a not in db and a not in pt]

    if db:
        homes_needed = sorted({h for a in db if (h := _home_for(t, a))})
        homes: dict[str, Home] = {}
        err = None
        if homes_needed:
            r = _remote(cfg, t, db_script(homes_needed), run)
            if r.returncode != 0:
                err = _explain(cfg, t, r)
            else:
                homes = parse_db(r.stdout)
        for a in db:
            h = _home_for(t, a)
            if h is None:
                rep.lines.append(Line(NOT_CHECKED, a.item, a.describe(), "",
                                      f"add oracle_homes for {a.target_item} to this server in config.yaml"))
            elif err:
                rep.lines.append(Line(UNKNOWN, a.item, a.describe(), "", f"cannot read {h}: {err}"))
            elif h not in homes or homes[h].error:
                why = homes[h].error if h in homes else f"no output from opatch in {h}"
                rep.lines.append(Line(UNKNOWN, a.item, a.describe(), "", why))
            else:
                ln = compare_db(a, homes[h])
                if len(homes_needed) > 1:
                    ln.note = "; ".join(x for x in (h, ln.note) if x)
                rep.lines.append(ln)

    if pt:
        if t.os != "windows" or not t.domains_cfg:
            for a in pt:
                rep.lines.append(Line(NOT_CHECKED, a.item, a.describe(), "",
                                      "add domains_cfg (path of the server's domains.cfg) to this server in config.yaml"))
        else:
            r = _remote(cfg, t, win_script(t), run)
            if r.returncode != 0:
                for a in pt:
                    rep.lines.append(Line(UNKNOWN, a.item, a.describe(), "", _explain(cfg, t, r)))
            else:
                domains, homes = parse_win(r.stdout)
                if not domains:
                    for a in pt:
                        rep.lines.append(Line(UNKNOWN, a.item, a.describe(), "",
                                              f"{t.domains_cfg} is missing or empty on {t.host}"))
                else:
                    for a in pt:
                        rep.lines.extend(compare_pt(a, domains, homes))

    for a in rest:
        rep.lines.append(Line(NOT_CHECKED, a.item, a.describe(), "", "installed version not readable yet; check by hand"))
    sel = {a.item: a.selector for a in mine}
    for ln in rep.lines:
        ln.selector = sel.get(ln.item.split(" ")[0], "other")
    return rep


def pending(cfg: Config, hosts: set[str] | None = None, run: Runner = _run) -> list[HostReport]:
    avail = available(cfg)
    out = []
    for t in cfg.distribute.targets:
        if hosts and t.host not in hosts:
            continue
        try:
            out.append(check_target(cfg, t, avail, run))
        except Exception as e:  # one server's surprise must not hide the others
            log.exception("pending check of %s failed", t.host)
            out.append(HostReport(t.host, error=f"check failed: {e}"))
    return out


# -- report ------------------------------------------------------------------------------------------------
ORDER = {APPLY: 0, UNKNOWN: 1, NOT_CHECKED: 2, OK: 3}
# within a state, the order patches are applied in: OPatch first, then the Release Update, OJVM, JDK, add-ons
APPLY_ORDER = {"opatch": 0, "db_release_update": 1, "db_ojvm": 2, "db_jdk": 3, None: 4}


def report(results: list[HostReport]) -> tuple[str, str]:
    """(subject, body)."""
    total = sum(r.to_apply for r in results)
    servers = sum(1 for r in results if r.to_apply)
    unread = sum(1 for r in results if r.error or any(ln.state == UNKNOWN for ln in r.lines))
    out = ["Patches to apply: the newest downloaded patch of each item against what each server has installed.",
           "Cumulative patches (Release Updates, OJVM, JDK, PeopleTools) need only the newest one.", ""]
    for r in results:
        out.append(r.host + (f": {r.to_apply} to apply" if r.to_apply else ""))
        if r.error:
            out.append(f"  {r.error}")
        # the same reason on several unreadable lines (e.g. a wrong Oracle home) is said once
        notes = [ln.note for ln in r.lines if ln.state == UNKNOWN]
        shared = notes[0] if len(notes) > 1 and len(set(notes)) == 1 else None
        if shared:
            out.append(f"  cannot read: {shared}")
        for ln in sorted(r.lines, key=lambda ln: (ORDER.get(ln.state, 9), APPLY_ORDER.get(ln.selector, 5), ln.item)):
            s = f"  {ln.state:<12}{ln.item}: {ln.available}"
            if ln.installed:
                s += f"; installed: {ln.installed}"
            if ln.note and not (shared and ln.state == UNKNOWN):
                s += f" ({ln.note})"
            out.append(s)
        out.append("")
    summary = (f"{total} patch(es) to apply on {servers} server(s)" if total else "nothing to apply")
    if unread:
        summary += f"; {unread} server(s) could not be fully read"
    out.append(summary + ".")
    subject = f"[opatchbot] pending: {total} to apply" if total else "[opatchbot] pending: nothing to apply"
    return subject, "\n".join(out) + "\n"
