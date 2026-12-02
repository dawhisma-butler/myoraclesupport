"""opatchbot test: the PeopleSoft sign-in smoke test, driven against a fake PIA page."""
import os
from datetime import datetime
from pathlib import Path

import pytest

from opatchbot import cli
from opatchbot.config import ConfigError, PiaEnv, load_config
from opatchbot.notify import Notifier
from opatchbot.piatest import logout_url, report, run_dir, sign_in_test
from opatchbot.run import Services
from opatchbot.state import StateStore

URL = "https://cs-dev-app1.example.edu:8443/psp/csdev/?cmd=login"
SECRET = "s3cret-Pa55"
ENV = PiaEnv("cs-dev", URL, "PTTEST")


class Resp:
    def __init__(self, status):
        self.status = status


class Loc:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel

    @property
    def first(self):
        return self

    def count(self):
        return 1 if self.sel in self.page.visible() else 0

    def is_visible(self):
        return self.sel in self.page.visible()

    def fill(self, value):
        self.page.filled[self.sel] = value

    def press(self, key):
        self.page.submit()

    def click(self):
        self.page.submit()

    def inner_text(self):
        return "Your User ID and/or Password are invalid."


class FakePia:
    """signin -> (good password) home | (bad) signin with error; ?cmd=logout -> signin."""
    def __init__(self, password=SECRET, signin_status=200, form=True):
        self.password, self.signin_status, self.form = password, signin_status, form
        self.state, self.url, self.filled, self.shots = "blank", "about:blank", {}, []

    def visible(self):
        form = {"#userid", "#pwd", "input[name='Submit']"} if self.form else set()
        return {"signin": form, "error": form | {"#login_error"}}.get(self.state, set())

    def goto(self, url, wait_until=None):
        self.url = url
        self.state = "signin"
        return Resp(self.signin_status)

    def locator(self, sel):
        return Loc(self, sel)

    def submit(self):
        if self.filled.get("#pwd") == self.password:
            self.state, self.url = "home", "https://cs-dev-app1.example.edu:8443/psp/csdev/EMPLOYEE/SA/h/?tab=DEFAULT"
        else:
            self.state, self.url = "error", URL + "&errorCode=105&languageCd=ENG"

    def title(self):
        return "Homepage" if self.state == "home" else "Oracle PeopleSoft Sign-in"

    def screenshot(self, path, full_page=False):
        Path(path).write_bytes(b"png")
        self.shots.append(Path(path).name)

    def wait_for_timeout(self, ms):
        pass

    def wait_for_load_state(self, state=None):
        pass


def test_sign_in_and_out(tmp_path):
    page = FakePia()
    steps = sign_in_test(page, ENV, SECRET, tmp_path, timeout_ms=500)
    assert [s.ok for s in steps] == [True, True, True]
    assert "Homepage" in steps[1].detail and page.filled == {"#userid": "PTTEST", "#pwd": SECRET}
    assert page.shots == ["02-homepage.png"]  # nothing captured while the password was on screen
    subject, body = report(ENV, steps, tmp_path)
    assert subject == "[opatchbot] test cs-dev: PASS" and "3 passed, 0 failed" in body and SECRET not in body


def test_wrong_password_reports_peoplesofts_message(tmp_path):
    steps = sign_in_test(FakePia(password="other"), ENV, SECRET, tmp_path, timeout_ms=500)
    assert [s.ok for s in steps] == [True, False]
    assert steps[1].detail == "Your User ID and/or Password are invalid." and steps[1].screenshot
    subject, body = report(ENV, steps, tmp_path)
    assert subject.endswith("FAIL") and "later steps not run" in body


def test_http_error_on_the_sign_in_page(tmp_path):
    steps = sign_in_test(FakePia(signin_status=503), ENV, SECRET, tmp_path, timeout_ms=500)
    assert len(steps) == 1 and not steps[0].ok and "HTTP 503" in steps[0].detail


def test_page_without_a_sign_in_form(tmp_path):
    steps = sign_in_test(FakePia(form=False), ENV, SECRET, tmp_path, timeout_ms=300)
    assert len(steps) == 1 and "no PeopleSoft sign-in form" in steps[0].detail


def test_logout_url():
    assert logout_url(URL) == "https://cs-dev-app1.example.edu:8443/psp/csdev/?cmd=logout"
    assert logout_url("http://pscs-pum.example.edu:8000/ps/signon.html") == "http://pscs-pum.example.edu:8000/psp/ps/?cmd=logout"


def test_run_dir_keeps_the_newest_runs(tmp_path):
    for i in range(25):
        run_dir(tmp_path, ENV, datetime(2026, 12, 1, 10, 0, i))
    runs = sorted((tmp_path / "test" / "cs-dev").iterdir())
    assert len(runs) == 20 and runs[-1].name == "20261201-100024"


CONFIG = f"""
stage_root: {{root}}/stage
state_dir: {{root}}/state
notify: {{{{smtp_host: h, smtp_port: 25, sender: a@b, recipients: [c@d], mode: stdout}}}}
test:
  environments:
    - name: cs-dev
      url: {URL}
      user: PTTEST
"""


def test_config_reads_test_environments(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(CONFIG.format(root=tmp_path))
    cfg = load_config(p)
    assert cfg.test_envs == [ENV] and ENV.password_key == "PIA_CS_DEV_PASS"
    p.write_text(CONFIG.format(root=tmp_path).replace("https://", "ftp://"))
    with pytest.raises(ConfigError, match="url must start with https://"):
        load_config(p)


@pytest.fixture
def svc(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(CONFIG.format(root=tmp_path))
    cfg = load_config(p)
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"MOS_USER=x\nMOS_PASS=y\nPIA_CS_DEV_PASS={SECRET}\n")
    os.chmod(secrets, 0o600)
    return Services(cfg=cfg, store=StateStore(cfg.state_dir), client=None, notifier=Notifier(cfg.notify),
                    secrets_path=secrets, pia_run=lambda env, pw, out: sign_in_test(FakePia(), env, pw, out, 500))


def test_cli_runs_the_test_and_emails(svc, capsys):
    assert cli.main(["test", "cs-dev", "--email"], services=svc) == 0
    out = capsys.readouterr().out
    assert "PASS  sign in as PTTEST" in out and "=== [opatchbot] test cs-dev: PASS ===" in out and SECRET not in out


def test_cli_lists_environments_and_explains_a_missing_password(svc, capsys):
    assert cli.main(["test"], services=svc) == 0
    assert "cs-dev" in capsys.readouterr().out
    svc.secrets_path.write_text("MOS_USER=x\nMOS_PASS=y\n")
    assert cli.main(["test", "cs-dev"], services=svc) == 1
    assert "Add PIA_CS_DEV_PASS=<password>" in capsys.readouterr().err
    assert cli.main(["test", "hr-dev"], services=svc) == 1


def test_cli_fails_when_sign_in_fails(svc, capsys):
    svc.pia_run = lambda env, pw, out: sign_in_test(FakePia(password="other"), env, pw, out, 500)
    assert cli.main(["test", "cs-dev"], services=svc) == 1
    assert "FAIL  sign in as PTTEST" in capsys.readouterr().out
