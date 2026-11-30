"""opatchbot distribute: copy verified files to servers, check SHA-256 there, send only what is missing."""
import hashlib
import json
import shutil
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from opatchbot import cli
from opatchbot.aru import PatchFile
from opatchbot.config import Config, ConfigError, DistributeConfig, NotifyConfig, Target, load_config
from opatchbot.distribute import cycle_dirname, distribute, report
from opatchbot.fetch import fetch_manifest
from opatchbot.manifest import Manifest, ManifestEntry
from opatchbot.run import Services
from opatchbot.notify import Notifier
from opatchbot.state import StateStore

ROOT = Path(__file__).resolve().parents[1]
BODY = b"p" * 2000
SHA = hashlib.sha256(BODY).hexdigest()
CYCLE = "2026-11-CSPU"


def pf(name):
    return PatchFile(name, len(BODY), f"https://updates.oracle.com/x/{name}", SHA)


def db_entry(item, files, status="resolved"):
    return ManifestEntry(item, "database", status, "39915792" if status == "resolved" else None, "DATABASE RU", 226,
                         datetime(2026, 11, 17, tzinfo=timezone.utc), "newest", files if status == "resolved" else [], [])


class OkClient:
    def download(self, file, dest, resume=True):
        Path(dest).parent.mkdir(parents=True, exist_ok=True); Path(dest).write_bytes(BODY); return Path(dest)


@pytest.fixture
def cfg(tmp_path):
    c = Config(tmp_path / "stage", tmp_path / "state", 3, 7, 14, NotifyConfig("h", 25, "a@b", ["c@d"], "stdout"), [])
    m = Manifest(CYCLE, "CSPU", date(2026, 11, 17), datetime.now(timezone.utc), [
        db_entry("db19-ru", [pf("p39915792_190000_Linux-x86-64.zip")]),
        db_entry("db19-opatch", [pf("p6880880_190000_Linux-x86-64.zip")]),
        db_entry("db21-ru", [pf("p40017330_210000_Linux-x86-64.zip")]),
        db_entry("db21-ojvm", [], status="missing"),
    ])
    fetch_manifest(m, c, OkClient(), parallel=1)  # stage + manifest.json + MANIFEST.md, as `opatchbot run` leaves them
    c.distribute = DistributeConfig(targets=[
        Target("psfn-prd-db", str(tmp_path / "psfn"), ["db19-*"]),
        Target("pscs-prd-db1", str(tmp_path / "pscs"), ["db21-*"]),
    ], ssh_key="/home/oracle/.ssh/opatchbot_ed25519")
    return c


class FakeHosts:
    """Stands in for ssh/rsync: remote paths are local tmp paths; records every call."""
    def __init__(self, corrupt=False, ssh_error=None):
        self.calls, self.corrupt, self.ssh_error = [], corrupt, ssh_error

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "ssh":
            if self.ssh_error:
                return subprocess.CompletedProcess(args, 255, "", self.ssh_error)
            script = args[-1]
            if shutil.which("sha256sum") is None:
                script = script.replace("sha256sum --", "shasum -a 256")
            return subprocess.run(["sh", "-c", script], capture_output=True, text=True)
        if args[0] == "rsync":
            dest = Path(args[-1].split(":", 1)[1])
            for src in args[args.index("-e") + 2:-1]:
                data = Path(src).read_bytes()
                (dest / Path(src).name).write_bytes(b"q" * len(data) if self.corrupt and src.endswith(".zip") else data)
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.run(args, capture_output=True, text=True)

    def count(self, prog):
        return sum(1 for a in self.calls if a[0] == prog)


def test_cycle_folder_names():
    assert cycle_dirname("2026-11-CSPU") == "Nov26" and cycle_dirname("2027-01-CPU") == "Jan27"
    assert cycle_dirname("2026-11-CSPU", "{yyyy}-{mm}-{kind}") == "2026-11-CSPU"


def test_dry_run_lists_files_and_connects_to_nothing(cfg, tmp_path):
    hosts = FakeHosts()
    res = distribute(cfg, CYCLE, dry_run=True, run=hosts)
    assert hosts.calls == []
    by = {r.host: r for r in res}
    assert by["psfn-prd-db"].sent == [f"{tmp_path}/psfn/Nov26/db19-ru/p39915792_190000_Linux-x86-64.zip",
                                      f"{tmp_path}/psfn/Nov26/db19-opatch/p6880880_190000_Linux-x86-64.zip"]
    assert any("db21-ojvm: missing" in n for n in by["pscs-prd-db1"].notes)
    assert "would copy 2 file(s)" in report(CYCLE, res, dry_run=True)


def test_copies_verifies_and_records(cfg, tmp_path):
    hosts = FakeHosts()
    res = distribute(cfg, CYCLE, run=hosts)
    assert all(r.ok for r in res if r.host == "psfn-prd-db")
    f = tmp_path / "psfn" / "Nov26" / "db19-ru" / "p39915792_190000_Linux-x86-64.zip"
    assert f.read_bytes() == BODY and (tmp_path / "psfn" / "Nov26" / "MANIFEST.md").exists()
    rec = json.loads((cfg.state_dir / "distributed.json").read_text())
    assert len(rec["psfn-prd-db"]) == 2 and len(rec["pscs-prd-db1"]) == 1
    ssh = [a for a in hosts.calls if a[0] == "ssh"][0]
    assert ssh[:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"] and "oracle@psfn-prd-db" in ssh
    assert "-i" in ssh and "/home/oracle/.ssh/opatchbot_ed25519" in ssh


def test_rerun_sends_nothing_already_there(cfg):
    distribute(cfg, CYCLE, run=FakeHosts())
    hosts = FakeHosts()
    res = distribute(cfg, CYCLE, run=hosts)
    psfn = next(r for r in res if r.host == "psfn-prd-db")
    assert psfn.ok and psfn.sent == [] and len(psfn.present) == 2
    rsyncs = [a for a in hosts.calls if a[0] == "rsync" and any(x.endswith(".zip") for x in a)]
    assert rsyncs == []  # only the small MANIFEST.md is refreshed; nothing re-hashed
    assert not any("sha256sum" in a[-1] for a in hosts.calls if a[0] == "ssh")


def test_deleted_file_on_server_is_sent_again(cfg, tmp_path):
    distribute(cfg, CYCLE, run=FakeHosts())
    (tmp_path / "psfn" / "Nov26" / "db19-ru" / "p39915792_190000_Linux-x86-64.zip").unlink()
    res = distribute(cfg, CYCLE, {"psfn-prd-db"}, run=FakeHosts())
    assert res[0].ok and len(res[0].sent) == 1 and len(res[0].present) == 1


def test_checksum_mismatch_is_reported_not_recorded(cfg):
    res = distribute(cfg, CYCLE, {"psfn-prd-db"}, run=FakeHosts(corrupt=True))
    assert not res[0].ok and len(res[0].failed) == 2 and "SHA-256" in res[0].failed[0][1]
    assert json.loads((cfg.state_dir / "distributed.json").read_text())["psfn-prd-db"] == {}


def test_ssh_failure_explains_itself(cfg):
    res = distribute(cfg, CYCLE, {"psfn-prd-db"},
                     run=FakeHosts(ssh_error="oracle@psfn-prd-db: Permission denied (publickey,password)."))
    assert res[0].error and "authorized_keys" in res[0].error and "FAILED" in report(CYCLE, res)


def test_one_failing_server_does_not_stop_the_others(cfg):
    class Mixed(FakeHosts):
        def __call__(self, args):
            if args[0] == "ssh" and "oracle@psfn-prd-db" in args:
                return subprocess.CompletedProcess(args, 255, "", "ssh: connect to host psfn-prd-db port 22: Connection timed out")
            return super().__call__(args)
    res = {r.host: r for r in distribute(cfg, CYCLE, run=Mixed())}
    assert "firewall" in res["psfn-prd-db"].error and res["pscs-prd-db1"].error is None and res["pscs-prd-db1"].sent


def test_local_target_hardlinks(cfg, tmp_path):
    cfg.distribute.targets = [Target("pscs-dev-db1", str(cfg.stage_root), ["db21-*"], local=True)]
    hosts = FakeHosts()
    res = distribute(cfg, CYCLE, run=hosts)
    assert res[0].ok and hosts.count("ssh") == 0 and hosts.count("rsync") == 0
    src = cfg.stage_root / CYCLE / "database" / "db21-ru" / "p40017330_210000_Linux-x86-64.zip"
    dst = cfg.stage_root / "Nov26" / "db21-ru" / "p40017330_210000_Linux-x86-64.zip"
    assert dst.stat().st_ino == src.stat().st_ino


def test_file_only_in_an_earlier_cycle_is_sent_from_there(cfg, tmp_path):
    # db19-ru's file was linked from an earlier cycle and then removed from this one: send the earlier copy
    shutil.copytree(cfg.stage_root / CYCLE, cfg.stage_root / "2026-10-CPU")
    shutil.rmtree(cfg.stage_root / CYCLE / "database" / "db19-ru")
    from opatchbot.ledger import Ledger
    led = Ledger.load(cfg.state_dir, cfg.stage_root)
    for rec in led.records.values():
        rec.path = rec.path.replace(CYCLE, "2026-10-CPU")
    led._dirty = True; led.save()
    res = distribute(cfg, CYCLE, {"psfn-prd-db"}, run=FakeHosts())
    assert res[0].ok and len(res[0].sent) == 2


def test_file_on_no_disk_is_reported_missing(cfg):
    shutil.rmtree(cfg.stage_root / CYCLE / "database" / "db19-ru")
    res = distribute(cfg, CYCLE, {"psfn-prd-db"}, run=FakeHosts())
    assert not res[0].ok and res[0].unavailable and "--refetch" in res[0].unavailable[0][1]


def test_no_manifest_is_a_clear_error(cfg):
    with pytest.raises(FileNotFoundError, match="opatchbot run 2026-12-CSPU"):
        distribute(cfg, "2026-12-CSPU", run=FakeHosts())


# -- config and command line ------------------------------------------------------------------------------
def test_example_config_has_the_linux_servers():
    cfg = load_config(ROOT / "config.example.yaml")
    hosts = {t.host: t for t in cfg.distribute.targets}
    assert {"psfn-prd-db", "advance-dev-db", "advance-prd-db", "pscs-prd-db1", "pscs-dev-db1"} <= set(hosts)
    assert hosts["pscs-dev-db1"].local and hosts["psfn-prd-db"].dest == "/opt/data/patch"
    assert cfg.distribute.ssh_key == "/home/oracle/.ssh/opatchbot_ed25519"


def test_windows_targets_are_refused_for_now(tmp_path):
    text = (ROOT / "config.example.yaml").read_text()
    text = text.replace("{host: psfn-prd-db,", "{host: psfn-prd-db, os: windows,")
    p = tmp_path / "c.yaml"; p.write_text(text)
    with pytest.raises(ConfigError, match="linux only"):
        load_config(p)


def _svc(cfg):
    return Services(cfg=cfg, store=StateStore(cfg.state_dir), client=None, notifier=Notifier(cfg.notify))


def test_cli_dry_run_and_unknown_host(cfg, capsys):
    assert cli.main(["distribute", CYCLE, "--dry-run"], services=_svc(cfg)) == 0
    out = capsys.readouterr().out
    assert "psfn-prd-db: would copy 2 file(s)" in out and "Nov26/db19-ru" in out
    assert cli.main(["distribute", CYCLE, "--host", "nosuch"], services=_svc(cfg)) == 1
    assert "unknown server" in capsys.readouterr().err


def test_cli_without_targets(cfg, capsys):
    cfg.distribute.targets = []
    assert cli.main(["distribute", CYCLE], services=_svc(cfg)) == 1
    assert "distribute:" in capsys.readouterr().err
