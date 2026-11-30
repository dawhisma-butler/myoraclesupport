"""Record of every file opatchbot has downloaded and verified (state_dir/downloaded.json).

A file is identified by its name and SHA-256 (name and size when Oracle gives no digest), so the same patch
file is recognised in any later cycle even after the cycle folder it was downloaded into has been pruned,
moved or deleted. The fetcher consults this record before downloading: a file already downloaded once is
never fetched again unless the operator asks for it (`run --refetch`).

On first use the record is seeded from the manifests of the cycle folders already in stage_root, so files
downloaded before this record existed count as downloaded too.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .aru import PatchFile

log = logging.getLogger(__name__)
FILENAME = "downloaded.json"


@dataclass
class Download:
    file: str
    patch: str | None
    size: int
    sha256: str | None
    cycle: str
    path: str
    when: str  # ISO timestamp (UTC) of the first verified download


def key(file: PatchFile) -> str:
    return f"{file.name}|{(file.sha256 or '').lower() or f'size={file.size}'}"


class Ledger:
    def __init__(self, path: Path, records: dict[str, Download] | None = None):
        self.path = Path(path)
        self.records = records or {}
        self._dirty = False

    # -- persistence -------------------------------------------------------------------------------------
    @classmethod
    def load(cls, state_dir: Path, stage_root: Path | None = None) -> "Ledger":
        path = Path(state_dir) / FILENAME
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                return cls(path, {k: Download(**v) for k, v in raw.items()})
            except Exception as e:  # never lose the run over a damaged record; rebuild it from the manifests
                log.warning("%s is unreadable (%s); rebuilding it from the cycle manifests", path, e)
        ledger = cls(path)
        if stage_root is not None:
            ledger.seed(Path(stage_root))
        return ledger

    def save(self) -> None:
        if not self._dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({k: asdict(v) for k, v in sorted(self.records.items())}, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        self._dirty = False

    def seed(self, stage_root: Path) -> int:
        """Add every verified file listed in the cycle manifests under stage_root. Returns how many were added."""
        from .manifest import Manifest
        added = 0
        if not stage_root.exists():
            return 0
        for d in sorted(p for p in stage_root.iterdir() if (p / "manifest.json").exists()):
            try:
                m = Manifest.from_json(d / "manifest.json")
            except Exception:
                continue
            for e in m.entries:
                for f in e.files:
                    if f.name in e.verified and key(f) not in self.records:
                        self.records[key(f)] = Download(f.name, e.patch, f.size, f.sha256, m.cycle_id,
                                                        str(d / e.area / e.item / f.name),
                                                        m.created.isoformat(timespec="seconds"))
                        added += 1
        if added:
            self._dirty = True
            log.info("download record seeded with %d file(s) from existing cycle folders", added)
        return added

    # -- queries and updates ------------------------------------------------------------------------------
    def get(self, file: PatchFile) -> Download | None:
        return self.records.get(key(file))

    def copy_on_disk(self, file: PatchFile) -> Path | None:
        """The recorded copy, if it is still on disk with the expected size."""
        rec = self.get(file)
        if rec is None:
            return None
        p = Path(rec.path)
        try:
            return p if p.is_file() and p.stat().st_size == file.size else None
        except OSError:
            return None

    def record(self, file: PatchFile, patch: str | None, cycle: str, path: Path) -> None:
        """Note a verified copy. The first download's cycle and date are kept; the path moves to this copy
        when the recorded one is gone, so later cycles can still hardlink instead of losing the file."""
        rec = self.get(file)
        if rec is None:
            self.records[key(file)] = Download(file.name, patch, file.size, file.sha256, cycle, str(path),
                                               datetime.now(timezone.utc).isoformat(timespec="seconds"))
            self._dirty = True
        elif self.copy_on_disk(file) is None and rec.path != str(path):
            rec.path = str(path)
            self._dirty = True

    def describe(self, file: PatchFile) -> str:
        rec = self.get(file)
        if rec is None:
            return ""
        return f"downloaded {rec.when[:10]} for {rec.cycle}; that copy is no longer on disk"
