"""Per-cycle manifest: what this site needs, how each choice was made, and what is verified."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

from .aru import PatchFile

STATUSES = ("resolved", "missing", "not_expected")


@dataclass
class ManifestEntry:
    item: str
    area: str
    status: str
    patch: str | None
    abstract: str | None
    platform_id: int
    released: datetime | None
    reason: str
    files: list[PatchFile] = field(default_factory=list)
    verified: list[str] = field(default_factory=list)
    # files downloaded in an earlier run whose copy is gone (pruned/moved); not fetched again: {file: note}
    earlier: dict[str, str] = field(default_factory=dict)
    # add-on patch (a watched bug number) that goes on top of an inventory item's bundle: the item's name and the
    # bundle patch that was current when it was downloaded. None for the item's own bundle.
    base: str | None = None
    base_patch: str | None = None

    @property
    def target_item(self) -> str:
        """The inventory item this entry belongs to (for distribution and retention)."""
        return self.base or self.item

    def has(self, name: str) -> bool:
        """The file is in this cycle folder (verified) or was downloaded before and deliberately not refetched."""
        return name in self.verified or name in self.earlier

    @property
    def all_verified(self) -> bool:
        return self.status == "resolved" and bool(self.files) and all(self.has(f.name) for f in self.files)


@dataclass
class Manifest:
    cycle_id: str
    kind: str
    scheduled: date
    created: datetime
    entries: list[ManifestEntry] = field(default_factory=list)

    # -- persistence ---------------------------------------------------------------------------
    def to_json(self, path: Path) -> None:
        def enc(o):
            if isinstance(o, (datetime, date)):
                return o.isoformat()
            raise TypeError(type(o))
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(path).with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), default=enc, indent=2), encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def from_json(cls, path: Path) -> "Manifest":
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        entries = []
        for e in d["entries"]:
            e["files"] = [PatchFile(**f) for f in e.get("files", [])]
            e["released"] = datetime.fromisoformat(e["released"]) if e.get("released") else None
            entries.append(ManifestEntry(**e))
        return cls(d["cycle_id"], d["kind"], date.fromisoformat(d["scheduled"]),
                   datetime.fromisoformat(d["created"]), entries)

    def merged_into(self, prior: "Manifest | None") -> "Manifest":
        """Prior manifest with this manifest's entries replacing the same items (a --type run updates only
        its own items). Prior order is kept; items new to the manifest are appended."""
        if prior is None:
            return self
        mine = {e.item: e for e in self.entries}
        entries = [mine.pop(e.item, e) for e in prior.entries] + [e for e in self.entries if e.item in mine]
        return Manifest(prior.cycle_id, prior.kind, prior.scheduled, self.created, entries)

    # -- views ---------------------------------------------------------------------------------
    def expected(self) -> list[ManifestEntry]:
        return [e for e in self.entries if e.status != "not_expected"]

    def all_verified(self) -> bool:
        exp = self.expected()
        return bool(exp) and all(e.all_verified for e in exp)

    def to_markdown(self) -> str:
        lines = [f"# {self.cycle_id} ({self.kind}) — scheduled {self.scheduled.isoformat()}",
                 f"Manifest created {self.created.strftime('%Y-%m-%d %H:%M %Z')}", "",
                 "| item | area | status | patch | description | released | files | verified | reason |",
                 "|---|---|---|---|---|---|---|---|---|"]
        for e in self.entries:
            status = e.status.replace("_", " ")
            if e.status == "resolved":
                if e.all_verified:
                    status = "verified" if all(f.name in e.verified for f in e.files) else "downloaded before"
                else:
                    status = "partial" if (e.verified or e.earlier) else "resolved"
            size = sum(f.size for f in e.files)
            earlier = [f.name for f in e.files if f.name in e.earlier and f.name not in e.verified]
            counts = f"{len(e.verified)}/{len(e.files)}" + (f" (+{len(earlier)} downloaded before)" if earlier else "")
            reason = e.reason + ("; not downloaded again: " + "; ".join(f"{n} {e.earlier[n]}" for n in earlier)
                                 if earlier else "")
            lines.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                e.item, e.area, status, e.patch or "", (e.abstract or "").replace("|", "/"),
                e.released.date().isoformat() if e.released else "", f"{len(e.files)} ({size / 1e9:.1f} GB)" if e.files else "",
                counts, reason.replace("|", "/")))
        return "\n".join(lines) + "\n"
