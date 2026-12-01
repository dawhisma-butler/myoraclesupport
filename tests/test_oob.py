"""Out-of-band patches: newer bundles between cycles, watched add-on patches, Security Alerts."""
import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from opatchbot import cli
from opatchbot.aru import AuthError, Patch, PatchFile
from opatchbot.config import Config, DistributeConfig, InventoryItem, NotifyConfig, Target
from opatchbot.distribute import cycle_dirname, distribute
from opatchbot.manifest import Manifest
from opatchbot.notify import Notifier
from opatchbot.oob import cycle_window_covering, find_newer, parse_alerts
from opatchbot.run import Services, monitor_once, oob_pass
from opatchbot.state import CycleRecord, StateStore

from .test_distribute import FakeHosts

BODY = b"o" * 800
SHA = hashlib.sha256(BODY).hexdigest()
PT = InventoryItem("pt-8.61", "peopletools", "pt_product_dpk", "monthly", 233, 21917, 600000000204773,
                   {"file_prefix": "PEOPLETOOLS-WIN-8.61"})
HCM = InventoryItem("hcm-9.2", "apps", "app_release_patchset", "monthly", 233, 21858, 27001300090200, {"app_code": "HCM"})
DB = InventoryItem("db19-ru", "database", "db_release_update", "quarterly", 226, 9480, 600000000101150,
                   {"abstract_regex": "^DATABASE RELEASE UPDATE 19\\."})
QUIET = date(2026, 12, 3)  # Nov CSPU window ended Dec 1, Dec CSPU window opens Dec 8


def pt_patch(number, version, released, sha=SHA):
    files = [PatchFile(f"PEOPLETOOLS-WIN-{version}_{i}of2.zip", len(BODY), f"https://u/{number}/{i}", sha) for i in (1, 2)]
    when = datetime(*released, tzinfo=timezone.utc)
    return Patch(number, f"PEOPLETOOLS {version} PRODUCT PATCH DPK", 21917, 600000000204773, "8.61", 233, when, when,
                 2 * len(BODY), files)


def addon_patch(number, released, platform=2000):
    when = datetime(*released, tzinfo=timezone.utc)
    return Patch(number, "WLS OVERLAY PATCH FOR CVE-2026-1", 21917, None, "14.1.1", platform, when, when, len(BODY),
                 [PatchFile(f"p{number}_141100_Generic.zip", len(BODY), f"https://u/{number}", SHA)])


class Client:
    def __init__(self, patches, bugs=None):
        self.patches, self.bugs, self.downloads, self.searches = patches, bugs or {}, [], []

    def search(self, **params):
        self.searches.append(params)
        if "bug" in params:
            return self.bugs.get(params["bug"], [])
        return self.patches

    def download(self, file, dest, resume=True):
        self.downloads.append(file.name)
        Path(dest).parent.mkdir(parents=True, exist_ok=True); Path(dest).write_bytes(BODY); return Path(dest)


ALERTS = """<table><tbody>
<tr> <td><a href="/security-alerts/alert-CVE-2026-109618.html" target="">Alert for CVE-2026-109618</a></td> <td>Rev 3, 6 November 2026</td> </tr>
<tr> <td><a href="/security-alerts/alert-cve-2025-61882.html" target="">Alert for CVE-2025-61882</a></td> <td>Rev 2, 06 October 2025</td> </tr>
</tbody></table>"""
NEW_ROW = ('<tr> <td><a href="/security-alerts/alert-CVE-2026-120001.html" target="">Alert for CVE-2026-120001</a></td>'
           ' <td>Rev 1, 2 December 2026</td> </tr>')
ALERT_PAGE = """<html><nav>Oracle Database Oracle E-Business Suite</nav><h2>Description</h2>
<p>This Security Alert addresses CVE-2026-120001 in Oracle WebLogic Server. CVSS v3.1 Base Score 9.8.</p>
<h2>Affected Products and Patch Information</h2><p>Oracle WebLogic Server 14.1.1.0.0</p>
<h2>Modification History</h2><p>Oracle Database is great</p></html>"""


@pytest.fixture
def svc(tmp_path):
    cfg = Config(tmp_path / "stage", tmp_path / "state", 3, 7, 14, NotifyConfig("h", 25, "a@b", ["c@d"], "stdout"), [PT])
    s = Services(cfg=cfg, store=StateStore(cfg.state_dir), client=Client([pt_patch("40014041", "8.61.24", (2026, 10, 19))]),
                 notifier=Notifier(cfg.notify), page_fetch=lambda: ALERTS, alert_fetch=lambda url: ALERT_PAGE)
    # what the October CPU run staged
    from opatchbot.run import run_cycle
    s.store.upsert(CycleRecord("2026-10-CPU", "CPU", date(2026, 10, 20), "released", "https://x", date(2026, 10, 20), None, None, []))
    assert run_cycle("2026-10-CPU", s, date(2026, 10, 21)) == 0
    return s


def test_cycle_window_detection():
    cfg = Config(Path("/s"), Path("/t"), 3, 7, 14, NotifyConfig("h", 25, "a", ["b"]), [])
    assert cycle_window_covering(PT, QUIET, cfg) is None
    assert cycle_window_covering(PT, date(2026, 12, 10), cfg) == "2026-12-CSPU"
    assert cycle_window_covering(PT, date(2026, 11, 28), cfg) == "2026-11-CSPU"
    assert cycle_window_covering(DB, date(2026, 12, 10), cfg) is None  # quarterly: not in a CSPU
    assert cycle_window_covering(DB, date(2027, 1, 14), cfg) == "2027-01-CPU"


def test_nothing_newer_is_quiet(svc, capsys):
    capsys.readouterr()
    assert oob_pass(svc, QUIET, html=ALERTS) == 0
    assert capsys.readouterr().out == "" and not (svc.cfg.stage_root / "2026-12-OOB").exists()


def test_newer_bundle_is_downloaded_into_the_oob_folder_and_emailed(svc, capsys):
    svc.client.patches.append(pt_patch("40100001", "8.61.25", (2026, 12, 2)))
    capsys.readouterr()
    assert oob_pass(svc, QUIET, html=ALERTS) == 0
    out = capsys.readouterr().out
    assert "out-of-band patch: pt-8.61 40100001" in out and "opatchbot distribute 2026-12-OOB" in out
    m = Manifest.from_json(svc.cfg.stage_root / "2026-12-OOB" / "manifest.json")
    assert m.kind == "OOB" and m.entries[0].patch == "40100001" and m.all_verified()
    assert (svc.cfg.stage_root / "2026-12-OOB" / "peopletools" / "pt-8.61" / "PEOPLETOOLS-WIN-8.61.25_1of2.zip").exists()
    assert svc.store.load()["2026-12-OOB"].status == "fetched"
    n = len(svc.client.downloads)
    assert oob_pass(svc, date(2026, 12, 4), html=ALERTS) == 0  # next day: already staged
    assert capsys.readouterr().out == "" and len(svc.client.downloads) == n


def test_skipped_while_a_cycle_window_is_open(svc, capsys):
    svc.client.patches.append(pt_patch("40100001", "8.61.25", (2026, 12, 9)))
    newer, notes = find_newer(svc.cfg, svc.client, date(2026, 12, 10))
    assert newer == [] and "2026-12-CSPU is in its window" in notes[0]


def test_reissued_patch_with_new_files_is_found(svc):
    svc.client.patches = [pt_patch("40014041", "8.61.24", (2026, 10, 19), sha="ab" * 32)]
    newer, _ = find_newer(svc.cfg, svc.client, QUIET)
    assert len(newer) == 1 and "re-issued" in newer[0].why
    assert newer[0].changes == [f"PEOPLETOOLS-WIN-8.61.24_{i}of2.zip: checksum changed (size {len(BODY):,} -> {len(BODY):,} bytes)"
                                for i in (1, 2)]


def test_reissue_details_name_added_and_dropped_files(svc, capsys):
    p = pt_patch("40014041", "8.61.24", (2026, 10, 19))
    p.files = [p.files[0], PatchFile("PEOPLETOOLS-WIN-8.61.24_3of3.zip", 10, "https://u/x", SHA)]
    svc.client.patches = [p]
    capsys.readouterr()
    assert cli.main(["oob", "--dry-run", "--today", QUIET.isoformat()], services=svc) == 0
    out = capsys.readouterr().out
    assert "new file PEOPLETOOLS-WIN-8.61.24_3of3.zip (10 bytes)" in out
    assert "no longer listed: PEOPLETOOLS-WIN-8.61.24_2of2.zip" in out


def test_a_missing_checksum_alone_is_not_a_reissue(svc):
    svc.client.patches = [pt_patch("40014041", "8.61.24", (2026, 10, 19), sha=None)]
    newer, _ = find_newer(svc.cfg, svc.client, QUIET)
    assert newer == []


def test_application_patchsets_are_off_by_default():
    assert PT.oob_enabled and DB.oob_enabled and not HCM.oob_enabled
    assert InventoryItem("hcm-9.2", "apps", "app_release_patchset", "monthly", 233, 1, 1, {"app_code": "HCM"}, oob=True).oob_enabled


def test_failed_download_is_retried_next_day(svc, capsys):
    svc.client.patches.append(pt_patch("40100001", "8.61.25", (2026, 12, 2)))
    real = svc.client.download
    def flaky(file, dest, resume=True):
        if file.name.endswith("2of2.zip"):
            raise OSError("network")
        return real(file, dest, resume)
    svc.client.download = flaky
    assert oob_pass(svc, QUIET, html=ALERTS) == 1
    assert "incomplete; retried daily" in capsys.readouterr().out
    svc.client.download = real
    assert oob_pass(svc, date(2026, 12, 4), html=ALERTS) == 0
    assert "2026-12-OOB: fetched" in capsys.readouterr().out
    assert Manifest.from_json(svc.cfg.stage_root / "2026-12-OOB" / "manifest.json").all_verified()


def test_watched_addon_is_downloaded_and_distributed(svc, capsys, tmp_path):
    assert cli.main(["watch", "38123456", "--item", "pt-8.61", "--note", "CVE-2026-120001"], services=svc) == 0
    assert cli.main(["watch", "38123456", "--item", "nosuch"], services=svc) == 1
    capsys.readouterr()
    assert oob_pass(svc, QUIET, html=ALERTS) == 0 and capsys.readouterr().out == ""  # not published yet
    svc.client.bugs["38123456"] = [addon_patch("38123456", (2026, 12, 2))]
    assert oob_pass(svc, QUIET, html=ALERTS) == 0
    assert "pt-8.61-38123456 patch 38123456" in capsys.readouterr().out
    e = Manifest.from_json(svc.cfg.stage_root / "2026-12-OOB" / "manifest.json").entries[0]
    assert e.item == "pt-8.61-38123456" and e.base == "pt-8.61" and e.base_patch == "40014041" and e.all_verified
    assert cli.main(["watch"], services=svc) == 0
    assert "downloaded" in capsys.readouterr().out
    svc.cfg.distribute = DistributeConfig(targets=[Target("cs-dev-app1", str(tmp_path / "cs"), ["pt-8.61"])])
    res = distribute(svc.cfg, "2026-12-OOB", run=FakeHosts())
    assert res[0].ok and res[0].notes == [], res[0]
    assert (tmp_path / "cs" / "Dec26-OOB" / "pt-8.61-38123456" / "p38123456_141100_Generic.zip").exists()
    assert cli.main(["unwatch", "38123456"], services=svc) == 0


def test_security_alerts(svc, capsys):
    capsys.readouterr()
    assert oob_pass(svc, QUIET, html=ALERTS) == 0 and capsys.readouterr().out == ""  # first look: record, no email
    assert set(json.loads((svc.cfg.state_dir / "alerts.json").read_text())) == {"CVE-2026-109618", "CVE-2025-61882"}

    svc.cfg.inventory.append(InventoryItem("ptmw-8.61", "middleware", "pt_mw_dpk", "monthly", 233, 21917, 1,
                                           {"abstract_regex": "^PT-MW-DPK"}))
    page = ALERTS.replace("<tbody>", "<tbody>" + NEW_ROW)
    sent = []
    svc.notifier.send = lambda s, b: sent.append((s, b)) or False  # relay down
    assert oob_pass(svc, QUIET, html=page) == 6
    assert "CVE-2026-120001" not in json.loads((svc.cfg.state_dir / "alerts.json").read_text())  # reported again tomorrow
    svc.notifier.send = lambda s, b: sent.append((s, b)) or True
    assert oob_pass(svc, QUIET, html=page) == 0
    subject, body = sent[-1]
    assert subject == "[opatchbot] URGENT Security Alert: CVE-2026-120001 (ptmw-8.61)"  # nav/footer text ignored
    assert "CVSS base score 9.8" in body and "opatchbot watch" in body
    n = len(sent)
    assert oob_pass(svc, QUIET, html=page) == 0 and len(sent) == n  # once only

    page2 = page.replace("Rev 1, 2 December 2026", "Rev 2, 4 December 2026")  # new revision: reported again
    assert oob_pass(svc, QUIET, html=page2) == 0 and len(sent) == n + 1


def test_unreadable_page_records_nothing(svc, capsys):
    assert oob_pass(svc, QUIET, html="<html>changed layout</html>") == 0
    assert not (svc.cfg.state_dir / "alerts.json").exists()


def test_irrelevant_alert_is_not_emailed(svc, capsys):
    oob_pass(svc, QUIET, html=ALERTS)
    svc.alert_fetch = lambda url: "<h2>Description</h2><p>Oracle E-Business Suite</p>"
    capsys.readouterr()
    assert oob_pass(svc, QUIET, html=ALERTS.replace("<tbody>", "<tbody>" + NEW_ROW)) == 0
    assert capsys.readouterr().out == ""
    assert "CVE-2026-120001" in json.loads((svc.cfg.state_dir / "alerts.json").read_text())


def test_parse_alerts_from_real_page(fixtures_dir):
    alerts = parse_alerts((fixtures_dir / "security_alerts.html").read_text())
    by = {a.cve: a for a in alerts}
    assert by["CVE-2026-114820"].version == "Rev 2, 30 October 2026"
    assert by["CVE-2025-61882"].url == "https://www.oracle.com/security-alerts/alert-cve-2025-61882.html"


def test_dry_run_downloads_nothing(svc, capsys):
    svc.client.patches.append(pt_patch("40100001", "8.61.25", (2026, 12, 2)))
    capsys.readouterr()
    assert cli.main(["oob", "--dry-run", "--today", QUIET.isoformat()], services=svc) == 0
    out = capsys.readouterr().out
    assert "newer bundle   pt-8.61" in out and "40100001" in out
    assert "Security Alerts: 2 listed on Oracle's page; first check" in out
    assert not (svc.cfg.stage_root / "2026-12-OOB").exists() and not (svc.cfg.state_dir / "alerts.json").exists()


def test_auth_failure_is_retried_then_needs_human(svc, capsys):
    calls = []
    def boom(**params):
        calls.append(params); raise AuthError("401")
    svc.client.search = boom
    assert oob_pass(svc, QUIET) == 2  # no browser to refresh with: needs human
    assert "needs human" in capsys.readouterr().out


def test_monitor_runs_the_oob_check_and_skips_oob_records(svc, monkeypatch, capsys):
    svc.store.upsert(CycleRecord("2026-11-OOB", "OOB", date(2026, 11, 25), "fetched", None, None, None, None, []))
    ran = []
    monkeypatch.setattr("opatchbot.run.run_cycle", lambda cid, s, today: ran.append(cid) or 0)
    monkeypatch.setattr("opatchbot.run.oob_pass", lambda s, today, html=None: ran.append("oob") or 0)
    monitor_once(svc, QUIET)
    assert "2026-11-OOB" not in ran and ran[-1] == "oob"


def test_cli_refuses_run_on_oob_and_names_folders():
    assert cycle_dirname("2026-12-OOB") == "Dec26-OOB" and cycle_dirname("2026-12-OOB", "{yyyy}-{mm}-{kind}") == "2026-12-OOB"


def test_cli_run_oob_refused(svc, capsys):
    assert cli.main(["run", "2026-12-OOB"], services=svc) == 1
    assert "out-of-band folders" in capsys.readouterr().err
    assert cli.main(["run", "Dec26"], services=svc) == 1


def test_dry_run_says_when_alerts_were_not_checked(svc, capsys):
    def refuse():
        raise RuntimeError("403")
    svc.page_fetch = refuse
    capsys.readouterr()
    assert cli.main(["oob", "--dry-run", "--today", QUIET.isoformat()], services=svc) == 0
    assert "Security Alerts: not checked" in capsys.readouterr().out


def test_dry_run_counts_new_alerts_after_the_first_check(svc, capsys):
    oob_pass(svc, QUIET, html=ALERTS)
    capsys.readouterr()
    assert cli.main(["oob", "--dry-run", "--today", QUIET.isoformat()], services=svc) == 0
    assert "Security Alerts: 2 listed on Oracle's page, 0 new or revised since the last check" in capsys.readouterr().out
