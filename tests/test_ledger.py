"""A file downloaded once is never downloaded again (state_dir/downloaded.json), unless --refetch."""
import json
import shutil
from datetime import date

from opatchbot import cli
from opatchbot.fetch import fetch_manifest, stage_path
from opatchbot.ledger import Ledger
from opatchbot.manifest import Manifest
from opatchbot.run import carry_verified, run_cycle

from tests.test_cli import svc  # noqa: F401  (fixture)
from tests.test_fetch import BODY, FailingClient, OkClient, cfg, entry, file1, manifest  # noqa: F401


def _download_in(cfg, cycle):
    m = manifest([entry([file1()])], cycle)
    r = fetch_manifest(m, cfg, OkClient(), parallel=1)
    assert r.verified == 1
    return m


def test_download_is_recorded(cfg):
    _download_in(cfg, "2026-09-CSPU")
    rec = json.loads((cfg.state_dir / "downloaded.json").read_text())
    (k, v), = rec.items()
    assert v["file"] == file1().name and v["patch"] == "40014041" and v["cycle"] == "2026-09-CSPU"
    assert v["path"] == "2026-09-CSPU/peopletools/pt-8.61/" + file1().name  # relative to stage_root


def test_not_downloaded_again_after_folder_is_removed(cfg):
    _download_in(cfg, "2026-09-CSPU")
    shutil.rmtree(cfg.stage_root / "2026-09-CSPU")  # pruned or moved after distribution
    c = OkClient()
    m = manifest([entry([file1()])], "2026-10-CPU")
    r = fetch_manifest(m, cfg, c, parallel=1)
    assert c.calls == [] and r.earlier == 1 and r.verified == 0 and not r.failed
    e = m.entries[0]
    assert e.all_verified and m.all_verified() and file1().name in e.earlier and file1().name not in e.verified
    md = (cfg.stage_root / "2026-10-CPU" / "MANIFEST.md").read_text()
    assert "downloaded before" in md and "2026-09-CSPU" in md


def test_refetch_downloads_again_and_moves_the_record(cfg):
    _download_in(cfg, "2026-09-CSPU")
    shutil.rmtree(cfg.stage_root / "2026-09-CSPU")
    c = OkClient()
    m = manifest([entry([file1()])], "2026-10-CPU")
    r = fetch_manifest(m, cfg, c, parallel=1, refetch=True)
    assert len(c.calls) == 1 and r.verified == 1 and not m.entries[0].earlier
    rec = Ledger.load(cfg.state_dir).get(file1())
    assert rec.cycle == "2026-09-CSPU" and "2026-10-CPU" in rec.path  # first download kept, copy location updated


def test_copy_still_on_disk_is_linked_not_downloaded(cfg):
    _download_in(cfg, "2026-09-CSPU")
    (cfg.stage_root / "2026-09-CSPU" / "manifest.json").unlink()  # even without the old manifest
    c = OkClient()
    r = fetch_manifest(manifest([entry([file1()])], "2026-10-CPU"), cfg, c, parallel=1)
    assert c.calls == [] and r.linked == 1


def test_existing_cycle_folders_seed_the_record(cfg):
    _download_in(cfg, "2026-09-CSPU")
    (cfg.state_dir / "downloaded.json").unlink()  # as on a server upgraded to this version
    led = Ledger.load(cfg.state_dir, cfg.stage_root)
    assert led.get(file1()).cycle == "2026-09-CSPU"
    led.save()
    shutil.rmtree(cfg.stage_root / "2026-09-CSPU")
    c = OkClient()
    r = fetch_manifest(manifest([entry([file1()])], "2026-10-CPU"), cfg, c, parallel=1)
    assert c.calls == [] and r.earlier == 1


def test_damaged_copy_in_this_folder_is_downloaded_again(cfg):
    m = _download_in(cfg, "2026-10-CPU")
    dest = stage_path(cfg, "2026-10-CPU", m.entries[0], file1())
    dest.write_bytes(b"y" * len(BODY))  # same size, wrong content
    c = OkClient()
    r = fetch_manifest(manifest([entry([file1()])], "2026-10-CPU"), cfg, c, parallel=1)
    assert len(c.calls) == 1 and r.verified == 1 and dest.read_bytes() == BODY


def test_same_name_different_digest_is_a_new_file(cfg):
    _download_in(cfg, "2026-09-CSPU")
    shutil.rmtree(cfg.stage_root / "2026-09-CSPU")
    other = file1(sha="1" * 64)
    assert Ledger.load(cfg.state_dir).get(other) is None


def test_carry_verified_keeps_downloaded_before_notes(cfg):
    _download_in(cfg, "2026-09-CSPU")
    shutil.rmtree(cfg.stage_root / "2026-09-CSPU")
    fetch_manifest(manifest([entry([file1()])], "2026-10-CPU"), cfg, OkClient(), parallel=1)
    new = manifest([entry([file1()])], "2026-10-CPU")
    before, _ = carry_verified(new, cfg.stage_root / "2026-10-CPU" / "manifest.json")
    assert file1().name in new.entries[0].earlier and f"pt-8.61/{file1().name}" in before


def test_old_manifest_without_earlier_field_still_loads(cfg, tmp_path):
    m = manifest([entry([file1()])])
    m.to_json(tmp_path / "m.json")
    raw = json.loads((tmp_path / "m.json").read_text())
    for e in raw["entries"]:
        e.pop("earlier")
    (tmp_path / "m.json").write_text(json.dumps(raw))
    assert Manifest.from_json(tmp_path / "m.json").entries[0].earlier == {}


def test_cycle_completes_when_everything_was_downloaded_before(svc, capsys):  # noqa: F811
    assert run_cycle("2026-10-CPU", svc, date(2026, 10, 21)) == 0
    first = len(svc.client.downloads)
    assert first > 0
    shutil.rmtree(svc.cfg.stage_root / "2026-10-CPU")
    svc.store.upsert(svc.store.load()["2026-10-CPU"])
    capsys.readouterr()
    assert run_cycle("2026-10-CPU", svc, date(2026, 10, 22)) == 0
    assert len(svc.client.downloads) == first  # nothing fetched again
    assert "downloaded before" in svc.store.load()["2026-10-CPU"].last_result


def test_cli_refetch_flag(svc, monkeypatch):  # noqa: F811
    seen = {}
    monkeypatch.setattr(cli, "run_cycle", lambda cid, s, today, areas, items, refetch=False: seen.update(refetch=refetch) or 0)
    assert cli.main(["run", "2026-10-CPU", "--refetch"], services=svc) == 0 and seen["refetch"] is True
    assert cli.main(["run", "2026-10-CPU"], services=svc) == 0 and seen["refetch"] is False


def test_prune_records_files_before_deleting(svc):  # noqa: F811
    from opatchbot.run import prune
    assert run_cycle("2026-10-CPU", svc, date(2026, 10, 21)) == 0
    n = len(svc.client.downloads)
    (svc.cfg.state_dir / "downloaded.json").unlink()  # upgraded server: no record yet
    for cid in ("2026-11-CSPU", "2026-12-CSPU"):  # newer cycles so 2026-10-CPU is pruned
        (svc.cfg.stage_root / cid).mkdir(parents=True)
    assert "2026-10-CPU" in prune(svc, 1, apply=True)
    assert Ledger.load(svc.cfg.state_dir).records  # recorded before the folder went
    assert run_cycle("2026-10-CPU", svc, date(2026, 10, 22)) == 0 and len(svc.client.downloads) == n


def test_moving_stage_root_keeps_the_record_usable(cfg, tmp_path):
    _download_in(cfg, "2026-09-CSPU")
    new_root = tmp_path / "moved"
    shutil.move(str(cfg.stage_root), str(new_root))  # e.g. /opt/data2/download/patch -> /opt/data2/patch
    cfg.stage_root = new_root
    c = OkClient()
    r = fetch_manifest(manifest([entry([file1()])], "2026-10-CPU"), cfg, c, parallel=1)
    assert c.calls == [] and r.linked == 1


def test_old_absolute_paths_still_work(cfg):
    _download_in(cfg, "2026-09-CSPU")
    p = cfg.state_dir / "downloaded.json"
    raw = json.loads(p.read_text())
    for v in raw.values():
        v["path"] = str(cfg.stage_root / v["path"])  # as written by the previous version
    p.write_text(json.dumps(raw))
    assert Ledger.load(cfg.state_dir, cfg.stage_root).copy_on_disk(file1()) is not None


def test_absolute_paths_from_before_a_move_are_found_in_the_new_root(cfg, tmp_path):
    _download_in(cfg, "2026-09-CSPU")
    p = cfg.state_dir / "downloaded.json"
    raw = json.loads(p.read_text())
    for v in raw.values():
        v["path"] = "/opt/data2/download/patch/" + v["path"]  # old version, old location
    p.write_text(json.dumps(raw))
    assert Ledger.load(cfg.state_dir, cfg.stage_root).copy_on_disk(file1()) == \
        cfg.stage_root / "2026-09-CSPU" / "peopletools" / "pt-8.61" / file1().name
