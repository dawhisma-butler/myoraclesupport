"""Copy a cycle's verified patch files from the staging server to the servers that need them.

Each target in config.yaml (`distribute.targets`) names a server, its base folder and the inventory items it
receives. Files land in `<dest>/<cycle folder>/<item>/<file>` (cycle folder `Nov26` by default) together with
the cycle's MANIFEST.md. Linux servers are reached with rsync over ssh as `distribute.user` with
`distribute.ssh_key`; Windows servers with scp to Windows' OpenSSH Server (paths sent as /E:/patch/...; the
remote shell is cmd.exe) and checked with `certutil -hashfile`; the staging server itself (`local: true`) gets
hardlinks (or copies) without ssh.

Every copied file is checked against the manifest's SHA-256 on the receiving server. `state_dir/distributed.json`
records what each server has, so a re-run sends only files that are missing or changed and does not re-hash
multi-GB files that were already verified there.
"""
from __future__ import annotations

import calendar
import fnmatch
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .aru import PatchFile, sha256_of
from .config import Config, Target
from .ledger import Ledger, key
from .manifest import Manifest

log = logging.getLogger(__name__)
RECORD = "distributed.json"
Runner = Callable[[list[str]], subprocess.CompletedProcess]


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True)


def cycle_dirname(cycle_id: str, fmt: str = "{mon}{yy}") -> str:
    """'2026-11-CSPU' -> 'Nov26' with the default format."""
    year, month, kind = cycle_id.split("-")
    y, m = int(year), int(month)
    return fmt.format(mon=calendar.month_abbr[m], yy=f"{y % 100:02d}", yyyy=f"{y:04d}", mm=f"{m:02d}",
                      kind=kind, cycle=cycle_id)


@dataclass
class Send:
    item: str
    file: PatchFile
    source: Path | None  # None: not on the staging server
    remote_dir: str


@dataclass
class HostResult:
    host: str
    sent: list[str] = field(default_factory=list)       # copied and verified now
    present: list[str] = field(default_factory=list)    # already there and verified before
    failed: list[tuple[str, str]] = field(default_factory=list)
    unavailable: list[tuple[str, str]] = field(default_factory=list)  # nothing to send from the staging server
    notes: list[str] = field(default_factory=list)
    error: str | None = None                            # host-level failure (ssh, permissions)

    @property
    def ok(self) -> bool:
        return self.error is None and not self.failed and not self.unavailable


# -- record of what each server has -----------------------------------------------------------------------
def _load_record(state_dir: Path) -> dict:
    p = Path(state_dir) / RECORD
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception as e:
        log.warning("%s unreadable (%s); every file will be re-checked", p, e)
        return {}


def _save_record(state_dir: Path, rec: dict) -> None:
    p = Path(state_dir) / RECORD
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(p)


# -- planning ---------------------------------------------------------------------------------------------
def plan(cfg: Config, manifest: Manifest, target: Target, ledger: Ledger) -> tuple[list[Send], list[str]]:
    """Files this target should have for the cycle, with where to read each one on the staging server."""
    base = f"{target.dest.rstrip('/')}/{cycle_dirname(manifest.cycle_id, cfg.distribute.dir_format)}"
    sends: list[Send] = []
    notes: list[str] = []
    matched = set()
    for e in manifest.entries:
        if not any(fnmatch.fnmatchcase(e.item, pat) for pat in target.items):
            continue
        matched.add(e.item)
        if e.status != "resolved":
            notes.append(f"{e.item}: {e.status.replace('_', ' ')} this cycle ({e.reason})")
            continue
        for f in e.files:
            here = cfg.stage_root / manifest.cycle_id / e.area / e.item / f.name
            src = here if (f.name in e.verified and here.is_file()) else ledger.copy_on_disk(f)
            sends.append(Send(e.item, f, src, f"{base}/{e.item}"))
    for pat in target.items:
        if not any(fnmatch.fnmatchcase(i, pat) for i in matched):
            notes.append(f"{pat}: no such item in this cycle's manifest")
    return sends, notes


# -- transports -------------------------------------------------------------------------------------------
def _ssh_base(cfg: Config, t: Target) -> list[str]:
    d = cfg.distribute
    args = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={d.connect_timeout}"]
    if d.ssh_key:
        args += ["-i", d.ssh_key]
    return args


def _login(cfg: Config, t: Target) -> str:
    return f"{t.user or cfg.distribute.user}@{t.host}"


def _win(p: str) -> str:
    """E:/patch/Nov26 -> E:\\patch\\Nov26 (for cmd.exe)."""
    return p.replace("/", "\\")


def _norm(t: Target, p: str) -> str:
    """Comparable form of a path as the server reports it (Windows: forward slashes, case-insensitive)."""
    return p.replace("\\", "/").lower() if t.os == "windows" else p


def _remote(cfg: Config, t: Target, script: str, run: Runner) -> subprocess.CompletedProcess:
    if t.local:
        return run(["sh", "-c", script])
    return run(_ssh_base(cfg, t) + [_login(cfg, t), script])


def _prepare(cfg: Config, t: Target, sends: list[Send], run: Runner) -> dict[str, int]:
    """Create the folders and return {remote path: size} for files already there (one round trip)."""
    dirs = sorted({s.remote_dir for s in sends})
    paths = [f"{s.remote_dir}/{s.file.name}" for s in sends]
    if t.os == "windows":  # cmd.exe: mkdir makes parents; %~zF is the size, %~fF the full path
        # The loop is in ( ): otherwise cmd treats the trailing `& exit /b 0` as part of the loop body and stops
        # after the first file it lists (seen on cs-prd-app1: files already there were sent again).
        script = (" & ".join(f'(mkdir "{_win(d)}" 2>nul)' for d in dirs)
                  + " & (for %F in (" + " ".join(f'"{_win(p)}"' for p in paths) + ") do @if exist %F echo %~zF %~fF)"
                  + " & exit /b 0")
    else:
        script = ("set -e; mkdir -p " + " ".join(shlex.quote(d) for d in dirs) + "; for f in "
                  + " ".join(shlex.quote(p) for p in paths)
                  + '; do if [ -f "$f" ]; then printf "%s %s\\n" "$(wc -c < "$f" | tr -d " ")" "$f"; fi; done')
    r = _remote(cfg, t, script, run)
    if r.returncode != 0:
        raise RuntimeError(_explain(cfg, t, r))
    sizes = {}
    for line in r.stdout.splitlines():
        size, _, path = line.strip().partition(" ")
        if size.isdigit():
            sizes[_norm(t, path)] = int(size)
    return sizes


def _copy(cfg: Config, t: Target, sends: list[Send], run: Runner) -> list[tuple[str, str]]:
    """Copy files, one rsync per destination folder. Returns [(file, error)] for failures."""
    errors = []
    by_dir: dict[str, list[Send]] = {}
    for s in sends:
        by_dir.setdefault(s.remote_dir, []).append(s)
    for d, group in by_dir.items():
        if t.local:
            for s in group:
                dest = Path(d) / s.file.name
                try:
                    dest.unlink(missing_ok=True)
                    try:
                        os.link(s.source, dest)
                    except OSError:
                        shutil.copy2(s.source, dest)
                except OSError as e:
                    errors.append((s.file.name, str(e)))
            continue
        if t.os == "windows":  # Windows OpenSSH: the drive path needs a leading slash (/E:/patch/...)
            args = ["scp", "-q", *_ssh_base(cfg, t)[1:], *[str(s.source) for s in group], f"{_login(cfg, t)}:/{d}/"]
        else:
            args = ["rsync", "-a", "--partial", "--timeout=600", "-e", shlex.join(_ssh_base(cfg, t)),
                    *[str(s.source) for s in group], f"{_login(cfg, t)}:{d}/"]
        r = run(args)
        if r.returncode != 0:
            msg = _explain(cfg, t, r)
            errors += [(s.file.name, msg) for s in group]
    return errors


def _hashes(cfg: Config, t: Target, paths: list[str], run: Runner) -> dict[str, str]:
    if not paths:
        return {}
    if t.local:
        return {p: sha256_of(Path(p)) for p in paths if Path(p).is_file()}
    out = {}
    if t.os == "windows":
        r = _remote(cfg, t, " & ".join(f'certutil -hashfile "{_win(p)}" SHA256' for p in paths), run)
        current = None
        for line in r.stdout.splitlines():
            m = re.match(r"^SHA256 hash of (.+?):?\s*$", line.strip(), re.I)
            if m:
                current = _norm(t, m.group(1))
                continue
            h = line.strip().replace(" ", "").lower()
            if current and re.fullmatch(r"[0-9a-f]{64}", h):
                out[current] = h
                current = None
        return out
    r = _remote(cfg, t, "sha256sum -- " + " ".join(shlex.quote(p) for p in paths), run)
    for line in r.stdout.splitlines():
        h, _, p = line.strip().partition("  ")
        if len(h) == 64:
            out[p] = h.lower()
    return out


def _explain(cfg: Config, t: Target, r: subprocess.CompletedProcess) -> str:
    err = " ".join((r.stderr or r.stdout or "").split())[:300]
    hint = ""
    low = err.lower()
    if "permission denied (publickey" in low:
        hint = f" (the key is not accepted by {_login(cfg, t)}; check ~/.ssh/authorized_keys there)"
    elif "host key verification failed" in low:
        hint = f" (connect once by hand to accept the host key: ssh {_login(cfg, t)})"
    elif "could not resolve" in low:
        hint = " (host name not found; use the full DNS name in distribute.targets)"
    elif "timed out" in low or "no route" in low or "connection refused" in low:
        hint = " (cannot reach port 22; firewall?)"
    elif "rsync: command not found" in low or "rsync: not found" in low:
        hint = f" (install rsync on {t.host})"
    elif t.os == "windows" and "permission denied" in low:
        hint = (f" ({t.user or cfg.distribute.user} cannot write there; on {t.host}: "
                f"icacls {_win(t.dest)} /grant \"{t.user or cfg.distribute.user}:(OI)(CI)M\")")
    return f"exit {r.returncode}: {err}{hint}"


# -- one target -------------------------------------------------------------------------------------------
def distribute_target(cfg: Config, manifest: Manifest, t: Target, ledger: Ledger, record: dict,
                      dry_run: bool = False, run: Runner = _run) -> HostResult:
    res = HostResult(t.host)
    sends, res.notes = plan(cfg, manifest, t, ledger)
    for s in sends:
        if s.source is None:
            res.unavailable.append((s.file.name, f"{s.item}: not on the staging server (run --refetch to download it again)"))
    sends = [s for s in sends if s.source is not None]
    if dry_run:
        res.sent = [f"{s.remote_dir}/{s.file.name}" for s in sends]
        return res
    if not sends:
        return res
    host_rec = record.setdefault(t.host, {})
    try:
        sizes = _prepare(cfg, t, sends, run)
    except RuntimeError as e:
        res.error = str(e)
        return res

    def path(s: Send) -> str:
        return f"{s.remote_dir}/{s.file.name}"

    known = [s for s in sends if sizes.get(_norm(t, path(s))) == s.file.size
             and host_rec.get(key(s.file), {}).get("path") == path(s)]
    todo = [s for s in sends if s not in known]
    res.present = [path(s) for s in known]
    errors = dict(_copy(cfg, t, todo, run)) if todo else {}
    check = [s for s in todo if s.file.name not in errors]
    got = _hashes(cfg, t, [path(s) for s in check], run)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for s in todo:
        if s.file.name in errors:
            res.failed.append((s.file.name, errors[s.file.name]))
            continue
        want = (s.file.sha256 or "").lower()
        have = got.get(_norm(t, path(s)))
        if want and have != want:
            res.failed.append((s.file.name, "SHA-256 on the server does not match the manifest"
                               if have else "could not read the copied file to check it"))
            continue
        host_rec[key(s.file)] = {"path": path(s), "cycle": manifest.cycle_id, "when": now}
        res.sent.append(path(s))
    if not res.failed:  # the cycle's manifest next to the files, for whoever applies them
        mpath = cfg.stage_root / manifest.cycle_id / "MANIFEST.md"
        if mpath.exists():
            base = sends[0].remote_dir.rsplit("/", 1)[0]
            extra = Send("", PatchFile("MANIFEST.md", mpath.stat().st_size, ""), mpath, base)
            for name, err in _copy(cfg, t, [extra], run):
                res.notes.append(f"MANIFEST.md not copied: {err}")
    return res


def distribute(cfg: Config, cycle_id: str, hosts: set[str] | None = None, dry_run: bool = False,
               run: Runner = _run) -> list[HostResult]:
    mpath = cfg.stage_root / cycle_id / "manifest.json"
    if not mpath.exists():
        raise FileNotFoundError(f"no manifest for {cycle_id} at {mpath}; run `opatchbot run {cycle_id}` first")
    manifest = Manifest.from_json(mpath)
    ledger = Ledger.load(cfg.state_dir, cfg.stage_root)
    record = _load_record(cfg.state_dir)
    results = []
    for t in cfg.distribute.targets:
        if hosts and t.host not in hosts:
            continue
        try:
            results.append(distribute_target(cfg, manifest, t, ledger, record, dry_run, run))
        except Exception as e:  # one server must not stop the others
            log.exception("%s: distribution failed", t.host)
            results.append(HostResult(t.host, error=f"{type(e).__name__}: {e}"))
        if not dry_run:
            _save_record(cfg.state_dir, record)
    return results


def report(cycle_id: str, results: list[HostResult], dry_run: bool = False) -> str:
    lines = [f"Distribution of {cycle_id}" + (" (dry run: nothing copied)" if dry_run else "") + ":", ""]
    for r in results:
        if r.error:
            state = "FAILED"
        elif dry_run:
            state = f"would copy {len(r.sent)} file(s)"
        else:
            state = "ok" if r.ok else "incomplete"
        lines.append(f"{r.host}: {state}" + ("" if dry_run or r.error else
                     f" ({len(r.sent)} copied and verified, {len(r.present)} already there)"))
        if r.error:
            lines.append(f"    {r.error}")
        for p in r.sent if dry_run else []:
            lines.append(f"    -> {p}")
        for name, err in r.failed:
            lines.append(f"    failed: {name}: {err}")
        for name, why in r.unavailable:
            lines.append(f"    missing: {name}: {why}")
        for n in r.notes:
            lines.append(f"    note: {n}")
    ok = sum(1 for r in results if r.ok)
    lines += ["", f"{ok} of {len(results)} server(s) complete."]
    return "\n".join(lines)
