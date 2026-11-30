"""Retention: keep the newest `keep_bundles` verified bundles of each inventory item, remove older ones.

Patch bundles are cumulative, so an item's older bundles are only kept for a while (the default 2 keeps the
current bundle and the one before it, for servers that are patched later and for rollback). The rule counts
bundles per item, wherever they sit: a quarterly item's current bundle lives in its CPU folder, an out-of-band
bundle in a YYYY-MM-OOB folder, and a monthly item's bundle may be hardlinked into several cycle folders.

* A bundle counts toward the N kept only once all its files are verified. Bundles newer than the oldest kept one
  are never removed (a new download that is still in progress does not push out a good copy).
* An add-on patch (a watched bug number, see oob.py) is removed together with the bundle it was downloaded for.
* Patch numbers listed in `keep_patches` are never removed.

On the staging server the files are deleted, their manifest entries note "removed by prune", empty folders go,
and the download record is kept (a removed file is never downloaded again by mistake). On the servers
(`prune --host`) the same rule is applied to what `distributed.json` says each server received.
"""
from __future__ import annotations

import fnmatch
import logging
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from .config import Config, Target
from .ledger import Ledger, key
from .manifest import Manifest, ManifestEntry
from .state import CYCLE_ID

log = logging.getLogger(__name__)
KEEP_FILES = {"manifest.json", "MANIFEST.md", "manifest.review.json", "MANIFEST.review.md"}


@dataclass
class Bundle:
    item: str
    patch: str
    released: datetime | None
    complete: bool = False


@dataclass
class PruneResult:
    where: str
    removed: list[str] = field(default_factory=list)   # files (staging: relative to stage_root; server: remote path)
    freed: int = 0                                     # bytes actually freed (hardlinked copies elsewhere excluded)
    folders: list[str] = field(default_factory=list)   # cycle folders removed (staging)
    kept: dict[str, list[str]] = field(default_factory=dict)  # item -> kept bundle patch numbers, newest first
    failed: list[tuple[str, str]] = field(default_factory=list)
    error: str | None = None


def choose(bundles: list[Bundle], keep: int, pinned: set[str]) -> tuple[set[str], set[str]]:
    """(kept, removable) patch numbers for one item's bundles."""
    ranked = sorted({b.patch: b for b in bundles}.values(),
                    key=lambda b: (b.released or datetime.min.replace(tzinfo=None)).replace(tzinfo=None), reverse=True)
    complete = [b for b in ranked if b.complete]
    kept = {b.patch for b in complete[:keep]}
    if len(complete) < keep:  # not enough good copies yet: remove nothing
        return {b.patch for b in ranked}, set()
    cutoff = complete[keep - 1].released
    cut = cutoff.replace(tzinfo=None) if cutoff else None
    removable = {b.patch for b in ranked if b.patch not in kept and b.patch not in pinned
                 and cut is not None and b.released is not None and b.released.replace(tzinfo=None) < cut}
    return {b.patch for b in ranked} - removable, removable


def _manifests(stage_root: Path) -> list[tuple[Path, Manifest]]:
    out = []
    if not stage_root.exists():
        return out
    for d in sorted(p for p in stage_root.iterdir() if p.is_dir() and CYCLE_ID.fullmatch(p.name)):
        if (d / "manifest.json").exists():
            try:
                out.append((d, Manifest.from_json(d / "manifest.json")))
            except Exception as e:
                log.warning("%s: unreadable manifest (%s); left alone", d, e)
    return out


def _bundles(manifests: list[tuple[Path, Manifest]]) -> dict[str, list[Bundle]]:
    by_item: dict[str, dict[str, Bundle]] = {}
    for _, m in manifests:
        for e in m.entries:
            if e.base or e.status != "resolved" or not e.patch or not e.files:
                continue
            b = by_item.setdefault(e.item, {}).setdefault(e.patch, Bundle(e.item, e.patch, e.released))
            b.complete = b.complete or all(f.name in e.verified for f in e.files)
    return {item: list(v.values()) for item, v in by_item.items()}


def _rmdir_empty(d: Path, stop: Path) -> None:
    while d != stop and d.is_dir():
        try:
            d.rmdir()
        except OSError:
            return
        d = d.parent


def prune_staging(cfg: Config, apply: bool, today: date | None = None) -> PruneResult:
    today = today or date.today()
    res = PruneResult("staging server")
    manifests = _manifests(cfg.stage_root)
    pinned = set(cfg.keep_patches)
    removable: dict[str, set[str]] = {}
    for item, bundles in _bundles(manifests).items():
        kept, rem = choose(bundles, cfg.keep_bundles, pinned)
        res.kept[item] = [b.patch for b in sorted(bundles, key=lambda b: str(b.released), reverse=True) if b.patch in kept]
        removable[item] = rem

    def goes(e: ManifestEntry) -> bool:
        if e.status != "resolved" or not e.patch:
            return False
        if e.base:  # add-on: goes with its bundle
            return e.patch not in pinned and e.base_patch is not None and e.base_patch in removable.get(e.base, set())
        return e.patch in removable.get(e.item, set())

    if apply:
        led = Ledger.load(cfg.state_dir, cfg.stage_root)
        led.seed(cfg.stage_root)  # every verified file is recorded first, so nothing pruned is downloaded again
        led.save()
        _backfill_distributed(cfg, manifests)
    for d, m in manifests:
        changed = False
        for e in m.entries:
            item_dir = d / e.area / e.item
            sup = item_dir / "superseded"
            if sup.is_dir():  # files replaced by a newer patch within the cycle window
                for f in sup.iterdir():
                    res.removed.append(str(f.relative_to(cfg.stage_root)))
                    res.freed += _size_if_last(f)
                if apply:
                    shutil.rmtree(sup, ignore_errors=True)
            if not goes(e):
                continue
            for f in e.files:
                p = item_dir / f.name
                if p.is_file():
                    res.removed.append(str(p.relative_to(cfg.stage_root)))
                    res.freed += _size_if_last(p)
                    if apply:
                        p.unlink()
                if f.name in e.verified:
                    e.verified.remove(f.name)
                    e.earlier[f.name] = f"removed by prune {today.isoformat()} (older than the {cfg.keep_bundles} kept)"
                    changed = True
            if apply:
                _rmdir_empty(item_dir, d)
        if not apply:
            continue
        if changed:
            m.to_json(d / "manifest.json")
            (d / "MANIFEST.md").write_text(m.to_markdown(), encoding="utf-8")
        leftover = [p for p in d.rglob("*") if p.is_file() and p.name not in KEEP_FILES]
        if not leftover:  # nothing left but the manifests: the whole cycle folder goes
            shutil.rmtree(d)
            res.folders.append(d.name)
    if not apply:
        res.folders = [d.name for d, m in manifests if _would_empty(cfg, d, m, goes)]
    return res


def _would_empty(cfg: Config, d: Path, m: Manifest, goes) -> bool:
    going = {d / e.area / e.item / f.name for e in m.entries if goes(e) for f in e.files}
    files = [p for p in d.rglob("*") if p.is_file() and p.name not in KEEP_FILES and p.parent.name != "superseded"]
    return bool(going) and all(p in going for p in files)


def _size_if_last(p: Path) -> int:
    try:
        st = p.stat()
        return st.st_size if st.st_nlink <= 1 else 0
    except OSError:
        return 0


# -- servers ----------------------------------------------------------------------------------------------
def _index(manifests: list[tuple[Path, Manifest]]) -> dict[str, dict]:
    """file key -> what it is (item, patch, released, files, addon, base_patch), from every manifest on disk."""
    from .distribute import file_info
    out: dict[str, dict] = {}
    for _, m in manifests:
        for e in m.entries:
            for f in e.files:
                out.setdefault(key(f), file_info(e))
    return out


def _backfill_distributed(cfg: Config, manifests: list[tuple[Path, Manifest]] | None = None) -> dict:
    """Add item/patch/released to distributed.json entries written before those fields existed (needs the
    manifests, so it runs before the staging prune removes any cycle folder)."""
    from .distribute import _load_record, _save_record
    record = _load_record(cfg.state_dir)
    idx = _index(manifests if manifests is not None else _manifests(cfg.stage_root))
    changed = False
    for host_rec in record.values():
        for k, v in host_rec.items():
            if not v.get("item") and k in idx:
                v.update(idx[k])
                changed = True
    if changed:
        _save_record(cfg.state_dir, record)
    return record


def prune_target(cfg: Config, t: Target, record: dict, apply: bool, run=None) -> PruneResult:
    from .distribute import remove_files
    res = PruneResult(t.host)
    host_rec = record.get(t.host, {})
    keep = t.keep or cfg.keep_bundles
    pinned = set(cfg.keep_patches)
    entries = {k: v for k, v in host_rec.items() if v.get("item") and v.get("patch")
               and any(fnmatch.fnmatchcase(v["item"], pat) for pat in t.items)}
    by_item: dict[str, dict[str, Bundle]] = {}
    counts: dict[tuple[str, str], int] = {}
    for v in entries.values():
        if v.get("addon"):
            continue
        rel = datetime.fromisoformat(v["released"]) if v.get("released") else None
        by_item.setdefault(v["item"], {}).setdefault(v["patch"], Bundle(v["item"], v["patch"], rel))
        counts[(v["item"], v["patch"])] = counts.get((v["item"], v["patch"]), 0) + 1
    for v in entries.values():
        b = by_item.get(v["item"], {}).get(v["patch"])
        if b is not None and not v.get("addon"):
            b.complete = counts[(v["item"], v["patch"])] >= int(v.get("files") or 1)
    removable: dict[str, set[str]] = {}
    for item, bundles in by_item.items():
        kept, removable[item] = choose(list(bundles.values()), keep, pinned)
        res.kept[item] = [b.patch for b in sorted(bundles.values(), key=lambda b: str(b.released), reverse=True)
                          if b.patch in kept]
    victims = []
    for k, v in entries.items():
        if v.get("addon"):
            gone = v["patch"] not in pinned and v.get("base_patch") in removable.get(v["item"], set())
        else:
            gone = v["patch"] in removable.get(v["item"], set())
        if gone:
            victims.append(k)
    paths = sorted({host_rec[k]["path"] for k in victims})
    res.removed = paths
    if not apply or not paths:
        return res
    try:
        left = set(remove_files(cfg, t, paths, run))
    except RuntimeError as e:
        res.error = str(e)
        res.removed = []
        return res
    res.failed = [(p, "still there after delete") for p in paths if p in left]
    res.removed = [p for p in paths if p not in left]
    for k in victims:
        if host_rec[k]["path"] not in left:
            del host_rec[k]
    return res


def prune_targets(cfg: Config, hosts: set[str] | None, apply: bool, run=None) -> list[PruneResult]:
    from .distribute import _save_record
    record = _backfill_distributed(cfg)
    out = []
    for t in cfg.distribute.targets:
        if hosts and t.host not in hosts:
            continue
        try:
            out.append(prune_target(cfg, t, record, apply, run))
        except Exception as e:  # one server must not stop the others
            log.exception("%s: prune failed", t.host)
            out.append(PruneResult(t.host, error=f"{type(e).__name__}: {e}"))
        if apply:
            _save_record(cfg.state_dir, record)
    return out


def report(results: list[PruneResult], apply: bool) -> str:
    lines = []
    for r in results:
        verb = "removed" if apply else "would remove"
        head = f"{r.where}: " + (f"FAILED: {r.error}" if r.error else
                                f"{verb} {len(r.removed)} file(s)" + (f", {r.freed / 1e9:.1f} GB freed" if r.freed and apply else
                                                                     f" ({r.freed / 1e9:.1f} GB)" if r.freed else ""))
        lines.append(head)
        for p in r.removed:
            lines.append(f"    - {p}")
        for f in r.folders:
            lines.append(f"    folder {f} {'removed' if apply else 'would be removed'} (nothing left in it)")
        for p, why in r.failed:
            lines.append(f"    failed: {p}: {why}")
        if r.kept and not r.error:
            lines.append("    kept: " + "; ".join(f"{i} {', '.join(p) or '-'}" for i, p in sorted(r.kept.items())))
    if not apply:
        lines.append("\nNothing was deleted; add --yes to apply.")
    return "\n".join(lines)
