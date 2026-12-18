"""opatchbot pending: newest downloaded patch per item against what each server has installed."""
import subprocess
from datetime import date, datetime, timezone

import pytest

from opatchbot import cli
from opatchbot.aru import PatchFile
from opatchbot.config import (Config, ConfigError, DistributeConfig, InventoryItem, NotifyConfig, Target,
                              load_config)
from opatchbot.manifest import Manifest, ManifestEntry
from opatchbot.notify import Notifier
from opatchbot.pending import (APPLY, NOT_CHECKED, OK, UNKNOWN, available, available_version, parse_db, parse_win,
                               pending, report)
from opatchbot.run import Services
from opatchbot.state import StateStore

H19 = "/u01/app/oracle/product/19.0.0/dbhome_1"
H21 = "/u01/app/oracle/product/21.0.0/dbhome_1"

LSPATCHES_19 = """@@HOME {h}
39900001;Database Release Update : 19.32.0.0.260721 (39900001)
39900002;OJVM RELEASE UPDATE: 19.33.0.0.261020 (39900002)
39900003;JDK BUNDLE PATCH 19.0.0.0.261023
29585399;OCW RELEASE UPDATE 19.3.0.0.0 (29585399)

OPatch succeeded.
@@OPATCH
OPatch Version: 12.2.0.1.47

OPatch succeeded.
"""

DOMAINS_CFG = """# DOMAIN    APPSRV    PRCS      WEBSRV    AUTOSTART PEOPLETOOLS
HRUPG       HRUPG     HRUPG     hrupg     Y         8.62.14
HRPRD       HRPRD     HRPRD     hrprd     Y         8.62.15
OLD         OLD       OLD       old       N
@@HOMES
ps_home8.62.14
ps_home8.62.15
ps_home8.62.16
"""


def item(name, area, selector):
    return InventoryItem(name, area, selector, "monthly", 226, 9480, 1)


INVENTORY = [item("db19-ru", "database", "db_release_update"), item("db19-ojvm", "database", "db_ojvm"),
             item("db19-jdk", "database", "db_jdk"), item("db19-opatch", "database", "opatch"),
             item("db21-ru", "database", "db_release_update"),
             item("pt-8.62", "peopletools", "pt_product_dpk"), item("ptmw-8.62", "middleware", "pt_mw_dpk")]


def entry(name, area, patch, abstract, day, files=("f.zip",), base=None):
    files = [PatchFile(f, 10, "https://x/" + f, None) for f in files]
    return ManifestEntry(name, area, "resolved", patch, abstract, 226, datetime(2026, *day, tzinfo=timezone.utc),
                         "newest", files, [f.name for f in files], base=base)


def write(cfg, cycle, kind, entries):
    m = Manifest(cycle, kind, date(2026, int(cycle[5:7]), 15), datetime.now(timezone.utc), entries)
    m.to_json(cfg.stage_root / cycle / "manifest.json")


@pytest.fixture
def cfg(tmp_path):
    c = Config(tmp_path / "stage", tmp_path / "state", 3, 7, 14, NotifyConfig("h", 25, "a@b", ["c@d"], "stdout"),
               INVENTORY)
    write(c, "2026-10-CPU", "CPU", [
        entry("db19-ru", "database", "40000001", "DATABASE RELEASE UPDATE 19.33.0.0.0", (10, 20)),
        entry("db19-ojvm", "database", "40000002", "OJVM RELEASE UPDATE 19.33.0.0.0", (10, 20)),
        entry("db19-jdk", "database", "40000003", "JDK BUNDLE PATCH 19.0.0.0.261023", (10, 20)),
        entry("db19-opatch", "database", "6880880", "OPatch 12.2.0.1.55 for DB 19.0.0.0.0 (Oct 2026)", (10, 10)),
        entry("db21-ru", "database", "40000021", "DATABASE RELEASE UPDATE 21.20.0.0.0", (10, 20)),
        entry("pt-8.62", "peopletools", "40000100", "PT 8.62.15 PRODUCT PATCH DPK", (10, 20),
              files=("PEOPLETOOLS-WIN-8.62.15_1of4.zip",)),
    ])
    write(c, "2026-12-CSPU", "CSPU", [
        # same Release Update again (monthly cadence): must not count twice
        entry("db19-ru", "database", "40000001", "DATABASE RELEASE UPDATE 19.33.0.0.0", (10, 20)),
        entry("pt-8.62", "peopletools", "40000200", "PT 8.62.16 PRODUCT PATCH DPK", (12, 15),
              files=("PEOPLETOOLS-WIN-8.62.16_1of4.zip",)),
        entry("ptmw-8.62", "middleware", "40000300", "PT-MW-DPK", (12, 15)),
    ])
    write(c, "2026-12-OOB", "OOB", [
        entry("db19-jdk", "database", "40245318", "JDK BUNDLE PATCH 19.0.0.0.261117", (11, 17)),
        entry("bug-41111111", "database", "41111111", "ONE-OFF FIX", (12, 1), base="db19-ru"),
    ])
    c.distribute = DistributeConfig(targets=[
        Target("psfn-prd-db", "/opt/data/patch", ["db19-*"], oracle_homes={"db19-*": H19}),
        Target("pscs-dev-db1", "/opt/data/patch", ["db21-*"], local=True),
        Target("hrfn-prd-app1", "E:/patch", ["pt-8.62", "ptmw-8.62"], os="windows", user="opatchbot",
               domains_cfg="E:/admin/domains.cfg"),
    ], ssh_key="/home/oracle/.ssh/opatchbot_ed25519")
    return c


class Fake:
    """Stands in for ssh: answers by host; records each script."""
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        for host, (code, out) in self.answers.items():
            if any(host in a for a in args):
                return subprocess.CompletedProcess(args, code, out if code == 0 else "", out if code else "")
        return subprocess.CompletedProcess(args, 255, "", "ssh: Could not resolve hostname")


def by_item(rep):
    return {ln.item: ln for ln in rep.lines}


def test_available_keeps_newest_per_item(cfg):
    a = available(cfg)
    assert a["db19-ru"].patch == "40000001" and a["db19-ru"].cycle == "2026-10-CPU"  # first downloaded, not repeated
    assert a["db19-jdk"].patch == "40245318" and a["db19-jdk"].cycle == "2026-12-OOB"
    assert a["pt-8.62"].patch == "40000200"
    assert a["bug-41111111"].target_item == "db19-ru" and a["bug-41111111"].selector is None


def test_versions_from_descriptions(cfg):
    a = available(cfg)
    assert available_version(a["db19-ru"]) == "19.33.0.0.0"
    assert available_version(a["db19-opatch"]) == "12.2.0.1.55"
    assert available_version(a["pt-8.62"]) == "8.62.16"


def test_parse_db_and_win():
    homes = parse_db(LSPATCHES_19.format(h=H19))
    assert homes[H19].opatch == "12.2.0.1.47" and "39900001" in homes[H19].patches
    domains, ps_homes = parse_win(DOMAINS_CFG)
    assert domains == {"HRUPG": "8.62.14", "HRPRD": "8.62.15", "OLD": None}
    assert ps_homes == {"8.62.14", "8.62.15", "8.62.16"}


def test_marker_glued_to_last_line():
    # domains.cfg without a final line break: `type` leaves the marker on its last line
    out = "# cfg\nCSDEV CSDEV CSDEV csdev Y 8.61.23\nCSTST CSTST CSTST cstst Y 8.61.21@@HOMES\nps_home8.61.21\nps_home8.61.23\n"
    domains, homes = parse_win(out)
    assert domains == {"CSDEV": "8.61.23", "CSTST": "8.61.21"}
    assert homes == {"8.61.21", "8.61.23"}


def test_wrong_oracle_home_said_once(cfg):
    out = f"@@HOME {H19}\nbash: {H19}/OPatch/opatch: No such file or directory\n@@OPATCH\nbash: {H19}/OPatch/opatch: No such file or directory\n"
    subject, body = report(pending(cfg, {"psfn-prd-db"}, run=Fake({"psfn-prd-db": (0, out)})))
    assert body.count("not found; check oracle_homes against /etc/oratab") == 1
    assert "cannot read:" in body


def test_base_release_home(cfg):
    out = (f"@@HOME {H19}\nThere are no Interim patches installed in this Oracle Home \"{H19}\".\n\nOPatch succeeded.\n"
           "@@OPATCH\nOPatch Version: 12.2.0.1.55\n\nOPatch succeeded.\n")
    rep = pending(cfg, {"psfn-prd-db"}, run=Fake({"psfn-prd-db": (0, out)}))[0]
    lines = by_item(rep)
    assert lines["db19-ru"].state == APPLY and lines["db19-ru"].installed == "no patches installed (base release)"
    assert lines["db19-opatch"].state == OK


def test_database_server(cfg):
    fake = Fake({"psfn-prd-db": (0, LSPATCHES_19.format(h=H19))})
    rep = pending(cfg, {"psfn-prd-db"}, run=fake)[0]
    lines = by_item(rep)
    assert lines["db19-ru"].state == APPLY and lines["db19-ru"].installed == "19.32.0.0.260721"
    assert lines["db19-ojvm"].state == OK                 # 19.33 installed under another patch number
    assert lines["db19-jdk"].state == APPLY               # 261023 installed, 261117 downloaded
    assert lines["db19-opatch"].state == APPLY and "12.2.0.1.47" in lines["db19-opatch"].installed
    assert lines["bug-41111111"].state == APPLY
    assert rep.to_apply == 4
    assert "OPatch/opatch lspatches" in fake.calls[0][-1] and H19 in fake.calls[0][-1]
    assert fake.calls[0][:3] == ["ssh", "-o", "BatchMode=yes"]


def test_already_installed_by_number(cfg):
    out = LSPATCHES_19.format(h=H19).replace("39900001;Database Release Update : 19.32.0.0.260721 (39900001)",
                                             "40000001;Database Release Update : 19.33.0.0.261020 (40000001)")
    rep = pending(cfg, {"psfn-prd-db"}, run=Fake({"psfn-prd-db": (0, out)}))[0]
    assert by_item(rep)["db19-ru"].state == OK


def test_no_oracle_homes_is_not_checked_and_connects_to_nothing(cfg):
    fake = Fake({})
    rep = pending(cfg, {"pscs-dev-db1"}, run=fake)[0]
    assert by_item(rep)["db21-ru"].state == NOT_CHECKED and "oracle_homes" in by_item(rep)["db21-ru"].note
    assert fake.calls == []


def test_unreachable_server(cfg):
    rep = pending(cfg, {"psfn-prd-db"}, run=Fake({"psfn-prd-db": (255, "Permission denied (publickey).")}))[0]
    assert {ln.state for ln in rep.lines} == {UNKNOWN}
    assert "authorized_keys" in rep.lines[0].note


def test_opatch_error_in_one_home(cfg):
    out = f"@@HOME {H19}\nbash: {H19}/OPatch/opatch: No such file or directory\n@@OPATCH\nbash: no such file\n"
    rep = pending(cfg, {"psfn-prd-db"}, run=Fake({"psfn-prd-db": (0, out)}))[0]
    assert {ln.state for ln in rep.lines} == {UNKNOWN}
    assert "OPatch/opatch not found" in rep.lines[0].note


def test_peopletools_per_domain(cfg):
    fake = Fake({"hrfn-prd-app1": (0, DOMAINS_CFG)})
    rep = pending(cfg, {"hrfn-prd-app1"}, run=fake)[0]
    lines = by_item(rep)
    assert lines["pt-8.62 HRUPG"].state == APPLY and "switch the domain" in lines["pt-8.62 HRUPG"].note
    assert lines["pt-8.62 HRPRD"].state == APPLY and lines["pt-8.62 HRPRD"].installed == "runs 8.62.15"
    assert lines["ptmw-8.62"].state == NOT_CHECKED
    script = fake.calls[0][-1]
    assert 'type "E:\\admin\\domains.cfg"' in script and "ps_home*" in script


def test_peopletools_not_installed_yet(cfg):
    rep = pending(cfg, {"hrfn-prd-app1"}, run=Fake({"hrfn-prd-app1": (0, DOMAINS_CFG.replace("ps_home8.62.16\n", ""))}))[0]
    assert "install PeopleTools 8.62.16" in by_item(rep)["pt-8.62 HRPRD"].note


def test_peopletools_up_to_date(cfg):
    out = DOMAINS_CFG.replace("8.62.14", "8.62.16").replace("Y         8.62.15", "Y         8.62.16")
    rep = pending(cfg, {"hrfn-prd-app1"}, run=Fake({"hrfn-prd-app1": (0, out)}))[0]
    assert by_item(rep)["pt-8.62 HRUPG"].state == OK and by_item(rep)["pt-8.62 HRPRD"].state == OK


def test_missing_domains_cfg_on_server(cfg):
    rep = pending(cfg, {"hrfn-prd-app1"}, run=Fake({"hrfn-prd-app1": (0, "@@HOMES\n")}))[0]
    assert by_item(rep)["pt-8.62"].state == UNKNOWN and "missing or empty" in by_item(rep)["pt-8.62"].note


def test_report_text(cfg):
    fake = Fake({"psfn-prd-db": (0, LSPATCHES_19.format(h=H19)), "hrfn-prd-app1": (0, DOMAINS_CFG)})
    subject, body = report(pending(cfg, run=fake))
    assert subject == "[opatchbot] pending: 6 to apply"
    assert "psfn-prd-db: 4 to apply" in body and "hrfn-prd-app1: 2 to apply" in body
    assert "6 patch(es) to apply on 2 server(s)" in body
    assert body.index("APPLY") < body.index("not checked")


def test_config_validation(tmp_path):
    with pytest.raises(ValueError, match="absolute"):
        Target("x", "/opt/p", ["db19-*"], oracle_homes={"db19-*": "u01/x"})
    with pytest.raises(ValueError, match="only supported on linux"):
        Target("x", "E:/patch", ["pt-*"], os="windows", oracle_homes={"db19-*": "/u01/x"})
    with pytest.raises(ValueError, match="only supported on windows"):
        Target("x", "/opt/p", ["pt-*"], domains_cfg="E:/admin/domains.cfg")
    t = Target("x", "E:/patch", ["pt-*"], os="windows", domains_cfg="E:\\admin\\domains.cfg")
    assert t.domains_cfg == "E:/admin/domains.cfg"


def test_cli(cfg, capsys, monkeypatch):
    import opatchbot.pending as p
    fake = Fake({"psfn-prd-db": (0, LSPATCHES_19.format(h=H19)), "hrfn-prd-app1": (0, DOMAINS_CFG)})
    monkeypatch.setattr(p, "_run", fake)
    monkeypatch.setattr(p.pending, "__defaults__", (None, fake))
    svc = Services(cfg=cfg, store=StateStore(cfg.state_dir), client=None, notifier=Notifier(cfg.notify))
    assert cli.main(["pending", "--email"], services=svc) == 0
    out = capsys.readouterr().out
    assert "6 patch(es) to apply" in out and "=== [opatchbot] pending: 6 to apply ===" in out
    assert cli.main(["pending", "--host", "nope"], services=svc) == 1
