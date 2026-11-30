"""prune: keep the newest keep_bundles verified bundles per item, on the staging server and on the servers."""
import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from opatchbot import cli
from opatchbot.aru import PatchFile
from opatchbot.config import Config, DistributeConfig, NotifyConfig, Target
from opatchbot.distribute import distribute
from opatchbot.fetch import fetch_manifest
from opatchbot.ledger import Ledger
from opatchbot.manifest import Manifest, ManifestEntry
from opatchbot.notify import Notifier
from opatchbot.retention import choose, Bundle, prune_staging, prune_targets
from opatchbot.run import Services
from opatchbot.state import StateStore

from .test_distribute import FakeHosts, FakeWindows

BODY = b"b" * 1500
SHA = hashlib.sha256(BODY).hexdigest()


def pf(name):
    return PatchFile(name, len(BODY), f"https://updates.oracle.com/x/{name}", SHA)


def entry(item, patch, released, nfiles=1, area=None, base=None, base_patch=None, status="resolved"):
    area = area or ("database" if item.startswith("db") else "peopletools")
    files = [pf(f"p{patch}_{i}of{nfiles}.zip") for i in range(1, nfiles + 1)]
    return ManifestEntry(item, area, status, patch, f"PATCH {patch}", 226, datetime(*released, tzinfo=timezone.utc),
                         "test", files, [], base=base, base_patch=base_patch)


class OkClient:
    def __init__(self, fail=()):
        self.fail = set(fail)

    def download(self, file, dest, resume=True):
        if file.name in self.fail:
            raise OSError("boom")
        Path(dest).parent.mkdir(parents=True, exist_ok=True); Path(dest).write_bytes(BODY); return Path(dest)


def stage(cfg, cycle_id, entries, fail=()):
    kind = cycle_id.rsplit("-", 1)[1]
    m = Manifest(cycle_id, kind, date(int(cycle_id[:4]), int(cycle_id[5:7]), 17), datetime.now(timezone.utc), entries)
    fetch_manifest(m, cfg, OkClient(fail), parallel=1)
    return m


@pytest.fixture
def cfg(tmp_path):
    return Config(tmp_path / "stage", tmp_path / "state", 3, 7, 14, NotifyConfig("h", 25, "a@b", ["c@d"], "stdout"), [])


def files_under(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*.zip"))


def test_choose_rule():
    b = lambda p, d, ok=True: Bundle("x", p, datetime(2026, d, 1, tzinfo=timezone.utc), ok)
    assert choose([b("1", 7), b("2", 8), b("3", 9)], 2, set()) == ({"2", "3"}, {"1"})
    assert choose([b("1", 7), b("2", 8), b("3", 9, ok=False)], 2, set()) == ({"1", "2", "3"}, set())  # new one in progress
    assert choose([b("1", 7), b("2", 8)], 2, set())[1] == set()
    assert choose([b("1", 7), b("2", 8), b("3", 9)], 1, {"1"}) == ({"1", "3"}, {"2"})  # pinned


def test_quarterly_bundle_in_an_old_cpu_folder_is_kept(cfg):
    """The old keep_cycles rule deleted whole cycle folders; per item, Jul's db19-ru stays (only 2 db bundles)."""
    stage(cfg, "2026-07-CPU", [entry("db19-ru", "100", (2026, 7, 15)), entry("pt-8.61", "200", (2026, 7, 14))])
    stage(cfg, "2026-08-CSPU", [entry("pt-8.61", "201", (2026, 8, 17))])
    stage(cfg, "2026-09-CSPU", [entry("pt-8.61", "202", (2026, 9, 14))])
    stage(cfg, "2026-10-CPU", [entry("db19-ru", "101", (2026, 10, 19)), entry("pt-8.61", "203", (2026, 10, 19))])
    before = files_under(cfg.stage_root)

    dry = prune_staging(cfg, apply=False)
    assert files_under(cfg.stage_root) == before  # dry run deletes nothing
    assert sorted(dry.removed) == ["2026-07-CPU/peopletools/pt-8.61/p200_1of1.zip",
                                   "2026-08-CSPU/peopletools/pt-8.61/p201_1of1.zip"]
    assert dry.folders == ["2026-08-CSPU"]

    res = prune_staging(cfg, apply=True, today=date(2026, 10, 25))
    assert sorted(res.removed) == sorted(dry.removed) and res.folders == ["2026-08-CSPU"]
    assert files_under(cfg.stage_root) == ["2026-07-CPU/database/db19-ru/p100_1of1.zip",
                                           "2026-09-CSPU/peopletools/pt-8.61/p202_1of1.zip",
                                           "2026-10-CPU/database/db19-ru/p101_1of1.zip",
                                           "2026-10-CPU/peopletools/pt-8.61/p203_1of1.zip"]
    assert not (cfg.stage_root / "2026-07-CPU" / "peopletools").exists()  # empty folders go
    m = Manifest.from_json(cfg.stage_root / "2026-07-CPU" / "manifest.json")
    pt = next(e for e in m.entries if e.item == "pt-8.61")
    assert pt.verified == [] and "removed by prune 2026-10-25" in pt.earlier["p200_1of1.zip"]
    assert "removed by prune" in (cfg.stage_root / "2026-07-CPU" / "MANIFEST.md").read_text()
    assert res.kept["pt-8.61"] == ["203", "202"] and res.kept["db19-ru"] == ["101", "100"]
    led = Ledger.load(cfg.state_dir, cfg.stage_root)
    assert led.get(pf("p201_1of1.zip")) is not None  # still recorded: never downloaded again by mistake


def test_files_are_recorded_before_they_are_deleted(cfg):  # upgraded server: no download record yet
    stage(cfg, "2026-08-CSPU", [entry("pt-8.61", "201", (2026, 8, 17))])
    stage(cfg, "2026-09-CSPU", [entry("pt-8.61", "202", (2026, 9, 14))])
    stage(cfg, "2026-10-CPU", [entry("pt-8.61", "203", (2026, 10, 19))])
    (cfg.state_dir / "downloaded.json").unlink()
    prune_staging(cfg, apply=True)
    assert Ledger.load(cfg.state_dir, cfg.stage_root).get(pf("p201_1of1.zip")) is not None


def test_incomplete_new_bundle_does_not_push_out_a_good_one(cfg):
    stage(cfg, "2026-09-CSPU", [entry("pt-8.61", "202", (2026, 9, 14))])
    stage(cfg, "2026-10-CPU", [entry("pt-8.61", "203", (2026, 10, 19), nfiles=2)], fail={"p203_2of2.zip"})
    assert prune_staging(cfg, apply=True).removed == []


def test_addon_goes_with_its_bundle_and_pinned_patches_stay(cfg):
    stage(cfg, "2026-08-CSPU", [entry("pt-8.61", "201", (2026, 8, 17))])
    stage(cfg, "2026-08-OOB", [entry("pt-8.61-555", "555", (2026, 8, 25), base="pt-8.61", base_patch="201")])
    stage(cfg, "2026-09-CSPU", [entry("pt-8.61", "202", (2026, 9, 14))])
    stage(cfg, "2026-10-CPU", [entry("pt-8.61", "203", (2026, 10, 19))])
    res = prune_staging(cfg, apply=True)
    assert sorted(res.folders) == ["2026-08-CSPU", "2026-08-OOB"]
    cfg2 = cfg
    stage(cfg2, "2026-11-CSPU", [entry("pt-8.61", "204", (2026, 11, 16))])
    cfg2.keep_patches = ["202"]
    res = prune_staging(cfg2, apply=True)
    assert res.removed == [] and (cfg.stage_root / "2026-09-CSPU" / "peopletools" / "pt-8.61" / "p202_1of1.zip").exists()


def test_superseded_files_are_removed(cfg):
    stage(cfg, "2026-10-CPU", [entry("pt-8.61", "203", (2026, 10, 19))])
    sup = cfg.stage_root / "2026-10-CPU" / "peopletools" / "pt-8.61" / "superseded"
    sup.mkdir(); (sup / "old.zip").write_bytes(b"o")
    res = prune_staging(cfg, apply=True)
    assert res.removed == ["2026-10-CPU/peopletools/pt-8.61/superseded/old.zip"] and not sup.exists()


def test_cli_prune_staging_dry_run_and_yes(cfg, capsys):
    stage(cfg, "2026-08-CSPU", [entry("pt-8.61", "201", (2026, 8, 17))])
    stage(cfg, "2026-09-CSPU", [entry("pt-8.61", "202", (2026, 9, 14))])
    stage(cfg, "2026-10-CPU", [entry("pt-8.61", "203", (2026, 10, 19))])
    svc = Services(cfg=cfg, store=StateStore(cfg.state_dir), client=None, notifier=Notifier(cfg.notify))
    assert cli.main(["prune"], services=svc) == 0
    out = capsys.readouterr().out
    assert "would remove 1 file(s)" in out and "add --yes" in out and (cfg.stage_root / "2026-08-CSPU").exists()
    assert cli.main(["prune", "--yes"], services=svc) == 0
    assert "removed 1 file(s)" in capsys.readouterr().out and not (cfg.stage_root / "2026-08-CSPU").exists()


# -- servers ----------------------------------------------------------------------------------------------
def three_db_cycles(cfg):
    stage(cfg, "2026-07-CPU", [entry("db19-ru", "100", (2026, 7, 15))])
    stage(cfg, "2026-10-CPU", [entry("db19-ru", "101", (2026, 10, 19))])
    stage(cfg, "2027-01-CPU", [entry("db19-ru", "102", (2027, 1, 18), nfiles=2)])


def test_prune_linux_server(cfg, tmp_path):
    three_db_cycles(cfg)
    cfg.distribute = DistributeConfig(targets=[Target("psfn-prd-db", str(tmp_path / "psfn"), ["db19-*"])])
    for cid in ("2026-07-CPU", "2026-10-CPU", "2027-01-CPU"):
        assert all(r.ok for r in distribute(cfg, cid, run=FakeHosts()))
    base = tmp_path / "psfn"
    assert (base / "Jul26" / "MANIFEST.md").exists()

    dry = prune_targets(cfg, None, apply=False, run=FakeHosts())
    assert dry[0].removed == [f"{base}/Jul26/db19-ru/p100_1of1.zip"] and (base / "Jul26").exists()

    res = prune_targets(cfg, {"psfn-prd-db"}, apply=True, run=FakeHosts())
    assert res[0].removed == [f"{base}/Jul26/db19-ru/p100_1of1.zip"] and not res[0].failed and not res[0].error
    assert not (base / "Jul26").exists()  # only MANIFEST.md was left: folder removed
    assert (base / "Oct26" / "db19-ru" / "p101_1of1.zip").exists() and (base / "Jan27" / "db19-ru" / "p102_2of2.zip").exists()
    rec = json.loads((cfg.state_dir / "distributed.json").read_text())["psfn-prd-db"]
    assert sorted(v["patch"] for v in rec.values()) == ["101", "102", "102"]
    assert prune_targets(cfg, None, apply=True, run=FakeHosts())[0].removed == []  # nothing more to do


def test_server_missing_part_of_the_new_bundle_keeps_the_old_ones(cfg, tmp_path):
    three_db_cycles(cfg)
    cfg.distribute = DistributeConfig(targets=[Target("psfn-prd-db", str(tmp_path / "psfn"), ["db19-*"])])
    for cid in ("2026-07-CPU", "2026-10-CPU", "2027-01-CPU"):
        distribute(cfg, cid, run=FakeHosts())
    p = cfg.state_dir / "distributed.json"
    rec = json.loads(p.read_text())
    k = next(k for k, v in rec["psfn-prd-db"].items() if v["path"].endswith("p102_2of2.zip"))
    del rec["psfn-prd-db"][k]  # only 1 of the 2 files of patch 102 made it
    p.write_text(json.dumps(rec))
    assert prune_targets(cfg, None, apply=True, run=FakeHosts())[0].removed == []


def test_old_records_are_filled_in_from_the_manifests(cfg, tmp_path):
    three_db_cycles(cfg)
    cfg.distribute = DistributeConfig(targets=[Target("psfn-prd-db", str(tmp_path / "psfn"), ["db19-*"])])
    for cid in ("2026-07-CPU", "2026-10-CPU", "2027-01-CPU"):
        distribute(cfg, cid, run=FakeHosts())
    p = cfg.state_dir / "distributed.json"
    rec = json.loads(p.read_text())
    for v in rec["psfn-prd-db"].values():  # as written before this version: path, cycle, when only
        for f in ("item", "patch", "released", "files", "addon", "base_patch"):
            v.pop(f, None)
    p.write_text(json.dumps(rec))
    assert len(prune_targets(cfg, None, apply=True, run=FakeHosts())[0].removed) == 1


class FakeWindowsDelete(FakeWindows):
    """FakeWindows plus the del / rmdir / dir|findstr commands `prune --host` sends."""
    def __call__(self, args):
        import re as _re
        if args[0] == "ssh" and "del /f /q" in args[-1]:
            script = args[-1]
            first = _re.match(r'\(del /f /q ((?:"[^"]+" ?)+) 2>nul\)', script)
            for w in _re.findall(r'"([^"]+)"', first.group(1)):
                self.local(w).unlink(missing_ok=True)
            for w in _re.findall(r'\(rmdir "([^"]+)" 2>nul\)', script):
                d = self.local(w)
                if d.is_dir() and not any(d.iterdir()):
                    d.rmdir()
            for b, mf, b2 in _re.findall(r'\(dir /b "([^"]+)" 2>nul \| findstr /v /i /x /c:"MANIFEST.md" >nul'
                                         r' \|\| \(del /f /q "([^"]+)" 2>nul & rmdir "([^"]+)" 2>nul\)\)', script):
                d = self.local(b)
                others = [p for p in d.iterdir() if p.name.lower() != "manifest.md"] if d.is_dir() else []
                if not others:
                    self.local(mf).unlink(missing_ok=True)
                    if d.is_dir() and not any(d.iterdir()):
                        d.rmdir()
            self.calls.append(args)
            return __import__("subprocess").CompletedProcess(args, 0, "", "")
        return super().__call__(args)


def test_prune_windows_server(cfg, tmp_path):
    for cid, patch, rel in (("2026-07-CPU", "200", (2026, 7, 14)), ("2026-10-CPU", "203", (2026, 10, 19)),
                            ("2027-01-CPU", "204", (2027, 1, 18))):
        stage(cfg, cid, [entry("pt-8.61", patch, rel)])
    cfg.distribute = DistributeConfig(targets=[Target("cs-dev-app1", "E:/patch", ["pt-8.61"], os="windows", user="opatchbot")])
    win = FakeWindowsDelete(tmp_path / "win")
    for cid in ("2026-07-CPU", "2026-10-CPU", "2027-01-CPU"):
        assert all(r.ok for r in distribute(cfg, cid, run=win))
    e = tmp_path / "win" / "E" / "patch"
    assert (e / "Jul26" / "pt-8.61" / "p200_1of1.zip").exists()
    res = prune_targets(cfg, None, apply=True, run=win)
    assert res[0].removed == ["E:/patch/Jul26/pt-8.61/p200_1of1.zip"] and not res[0].failed, res[0]
    assert not (e / "Jul26").exists() and (e / "Oct26" / "pt-8.61" / "p203_1of1.zip").exists()
    script = next(a[-1] for a in win.calls if a[0] == "ssh" and "del /f /q" in a[-1])
    assert script.startswith('(del /f /q "E:\\patch\\Jul26\\pt-8.61\\p200_1of1.zip" 2>nul)') and script.endswith("exit /b 0")


def test_target_keep_override(cfg, tmp_path):
    three_db_cycles(cfg)
    cfg.distribute = DistributeConfig(targets=[Target("psfn-prd-db", str(tmp_path / "psfn"), ["db19-*"], keep=1)])
    for cid in ("2026-07-CPU", "2026-10-CPU", "2027-01-CPU"):
        distribute(cfg, cid, run=FakeHosts())
    assert len(prune_targets(cfg, None, apply=True, run=FakeHosts())[0].removed) == 2


def test_cli_prune_host(cfg, tmp_path, capsys):
    three_db_cycles(cfg)
    cfg.distribute = DistributeConfig(targets=[Target("psfn-prd-db", str(tmp_path / "psfn"), ["db19-*"])])
    svc = Services(cfg=cfg, store=StateStore(cfg.state_dir), client=None, notifier=Notifier(cfg.notify))
    assert cli.main(["prune", "--host", "nosuch"], services=svc) == 1
    assert "unknown server" in capsys.readouterr().err
    assert cli.main(["prune", "--host", "all"], services=svc) == 0
    assert "psfn-prd-db: would remove 0 file(s)" in capsys.readouterr().out
