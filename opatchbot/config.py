"""Configuration, inventory schema and secrets loading."""
from __future__ import annotations

import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SELECTORS = {
    "pt_product_dpk", "pt_mw_dpk", "app_release_patchset", "app_update_image",
    "db_release_update", "db_ojvm", "db_jdk", "opatch",
}
OOB_DEFAULT_ON = {"pt_product_dpk", "pt_mw_dpk", "db_release_update", "db_ojvm", "db_jdk"}
CADENCES = {"quarterly", "monthly"}
# Patch type codes used on the command line (--type, add, del) and the inventory area each one covers.
TYPES = {"DB": "database", "MW": "middleware", "PT": "peopletools", "AP": "apps"}
AREAS = set(TYPES.values())


def parse_types(value: str | None) -> set[str] | None:
    """'DB,PT' -> {'database', 'peopletools'}; None/'' -> None (everything)."""
    if not value:
        return None
    areas = set()
    for code in value.replace(" ", "").upper().split(","):
        if not code:
            continue
        if code not in TYPES:
            raise ValueError(f"unknown patch type {code!r}; use one or more of {', '.join(TYPES)} (comma separated)")
        areas.add(TYPES[code])
    return areas or None


@dataclass
class InventoryItem:
    name: str
    area: str
    selector: str
    cadence: str
    platform_id: int
    product_id: int | None
    release_id: int | None
    params: dict[str, Any] = field(default_factory=dict)
    # daily out-of-band check (download a newer bundle as soon as Oracle releases it). None = the default for the
    # selector: on for PeopleTools, middleware and database bundles; off for application patchsets (weekly), PUM
    # images and OPatch, which wait for the next cycle.
    oob: bool | None = None
    # Oracle product names that make a Security Alert relevant to this item (default by area, see oob.py)
    alert_products: list[str] | None = None

    @property
    def oob_enabled(self) -> bool:
        return self.oob if self.oob is not None else self.selector in OOB_DEFAULT_ON

    def __post_init__(self) -> None:
        if self.selector not in SELECTORS:
            raise ValueError(f"{self.name}: unknown selector {self.selector!r}")
        if self.area not in AREAS:
            raise ValueError(f"{self.name}: unknown area {self.area!r} (one of {', '.join(sorted(AREAS))})")
        if self.cadence not in CADENCES:
            raise ValueError(f"{self.name}: unknown cadence {self.cadence!r}")


@dataclass
class NotifyConfig:
    smtp_host: str
    smtp_port: int
    sender: str
    recipients: list[str]
    mode: str = "smtp"


@dataclass
class Target:
    """One server that receives patch files (`opatchbot distribute`)."""
    host: str
    dest: str                      # base folder on the server: /opt/data/patch (linux) or E:/patch (windows)
    items: list[str]               # inventory item names or patterns, e.g. [db19-*]
    os: str = "linux"              # linux (rsync over ssh) or windows (scp to Windows OpenSSH, certutil check)
    user: str | None = None        # defaults to distribute.user
    local: bool = False            # the staging server itself: copy (hardlink) locally, no ssh
    keep: int | None = None        # bundles kept per item by `prune --host` (default: keep_bundles)
    # `opatchbot pending`: where to read what is installed (nothing is changed on the server)
    oracle_homes: dict[str, str] | None = None  # item pattern -> Oracle home, e.g. {db19-*: /u01/app/oracle/product/19.0.0/dbhome_1}
    domains_cfg: str | None = None              # Windows: the domains.cfg setEnv.bat reads, e.g. E:/admin/domains.cfg
    pt_base: str = "E:/ps/pt"                   # Windows: folder holding ps_home<release> folders

    def __post_init__(self) -> None:
        self.os = str(self.os).lower()
        if self.os not in ("linux", "windows"):
            raise ValueError(f"{self.host}: os must be linux or windows, got {self.os!r}")
        if self.os == "windows":
            self.dest = self.dest.replace("\\", "/").rstrip("/")
            if not re.fullmatch(r"[A-Za-z]:(/[A-Za-z0-9._-]+)+", self.dest):
                raise ValueError(f"{self.host}: dest must be a drive path without spaces, e.g. E:/patch, got {self.dest!r}")
            if self.local:
                raise ValueError(f"{self.host}: a windows server cannot be local")
        elif not self.dest.startswith("/"):
            raise ValueError(f"{self.host}: dest must be an absolute path, got {self.dest!r}")
        if not self.items:
            raise ValueError(f"{self.host}: items is empty")
        if self.keep is not None and int(self.keep) < 1:
            raise ValueError(f"{self.host}: keep must be 1 or more")
        if self.oracle_homes is not None:
            if not isinstance(self.oracle_homes, dict) or not self.oracle_homes:
                raise ValueError(f"{self.host}: oracle_homes must map item patterns to Oracle homes, "
                                 f"e.g. {{db19-*: /u01/app/oracle/product/19.0.0/dbhome_1}}")
            if self.os != "linux":
                raise ValueError(f"{self.host}: oracle_homes is only supported on linux servers")
            self.oracle_homes = {str(k): str(v).rstrip("/") for k, v in self.oracle_homes.items()}
            bad = [v for v in self.oracle_homes.values() if not v.startswith("/")]
            if bad:
                raise ValueError(f"{self.host}: oracle_homes paths must be absolute, got {', '.join(bad)}")
        for name in ("domains_cfg", "pt_base"):
            v = getattr(self, name)
            if v is None:
                continue
            v = str(v).replace("\\", "/").rstrip("/")
            if not re.fullmatch(r"[A-Za-z]:(/[A-Za-z0-9._ -]+)+", v):
                raise ValueError(f"{self.host}: {name} must be a drive path, e.g. E:/admin/domains.cfg, got {v!r}")
            setattr(self, name, v)
        if self.domains_cfg and self.os != "windows":
            raise ValueError(f"{self.host}: domains_cfg is only supported on windows servers")


@dataclass
class DistributeConfig:
    targets: list[Target] = field(default_factory=list)
    user: str = "oracle"
    ssh_key: str | None = None     # e.g. /home/oracle/.ssh/opatchbot_ed25519
    dir_format: str = "{mon}{yy}"  # cycle folder name on the servers: Nov26 (fields: mon yy yyyy mm kind cycle)
    connect_timeout: int = 20


PIA_CHECKS = ("prcs", "batch", "remotecall", "gateway")  # `opatchbot test` checks after sign-in, see piatest.py


@dataclass
class PiaEnv:
    """A PeopleSoft environment `opatchbot test` signs in to (a dev/test system, never production data by default)."""
    name: str
    url: str                       # PIA sign-in page, e.g. https://cs-dev-app1.butler.edu:8443/psp/csdev/?cmd=login
    user: str                      # operator id used for the test; its password is PIA_<NAME>_PASS in the secrets file
    ignore_tls_errors: bool = False  # accept a certificate the server's trust store does not know (internal CA)
    # checks run after sign-in, in this order (default: all of PIA_CHECKS)
    checks: list[str] | None = None
    # batch check: processes submitted from `run_control` (Schedule Process Requests); SQR, App Engine and COBOL
    processes: list[str] = field(default_factory=lambda: ["SYSAUDIT", "AEMINITEST", "PTPDBTST"])
    run_control: str = "OPATCHBOT"
    batch_timeout_min: int = 15
    content_path: str = "EMPLOYEE/SA"  # portal/node in component URLs: /psc/<site>/<content_path>/c/<component>
    gateway_url: str | None = None     # default <scheme://host:port>/PSIGW/PeopleSoftListeningConnector

    def __post_init__(self) -> None:
        if self.checks is None:
            self.checks = list(PIA_CHECKS)
        self.checks = [str(c).lower() for c in self.checks]
        bad = [c for c in self.checks if c not in PIA_CHECKS]
        if bad:
            raise ValueError(f"test environment {self.name}: unknown check(s) {', '.join(bad)}; "
                             f"use {', '.join(PIA_CHECKS)}")
        self.processes = [str(x).upper() for x in self.processes]
        self.run_control = str(self.run_control).upper()
        self.content_path = str(self.content_path).strip("/")
        if int(self.batch_timeout_min) < 1:
            raise ValueError(f"test environment {self.name}: batch_timeout_min must be 1 or more")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", str(self.name)):
            raise ValueError(f"test environment name {self.name!r}: use letters, digits, - and _")
        if not str(self.url).startswith(("https://", "http://")):
            raise ValueError(f"test environment {self.name}: url must start with https:// (got {self.url!r})")
        if not self.user:
            raise ValueError(f"test environment {self.name}: user is empty")

    @property
    def password_key(self) -> str:
        return "PIA_" + re.sub(r"[^A-Z0-9]", "_", self.name.upper()) + "_PASS"


@dataclass
class Config:
    stage_root: Path
    state_dir: Path
    keep_cycles: int
    window_before_days: int
    window_after_days: int
    notify: NotifyConfig
    inventory: list[InventoryItem]
    cpu_months: tuple[int, ...] = (1, 4, 7, 10)
    auto_login: bool = True  # re-run the unattended login when the saved session has expired
    secrets_dir: Path | None = None  # session.json + token.txt; defaults to state_dir
    distribute: DistributeConfig = field(default_factory=DistributeConfig)
    keep_bundles: int = 2            # per item: the newest N verified bundles are kept, older ones removed by prune
    auto_prune: bool = False         # prune the staging server after a cycle (or out-of-band download) is verified
    keep_patches: list[str] = field(default_factory=list)  # patch numbers prune never removes
    test_envs: list[PiaEnv] = field(default_factory=list)  # `opatchbot test` targets (config: test.environments)

    @property
    def secret_dir(self) -> Path:
        return self.secrets_dir or self.state_dir


@dataclass
class Secrets:
    mos_user: str
    mos_pass: str
    totp_seed: str | None = None


class ConfigError(ValueError):
    """config.yaml is missing, unreadable or invalid; the message says where and how to fix it."""


def load_config(path: Path) -> Config:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(f"cannot read config file {path}: {e.strerror or e}") from e
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        hint = ""
        if "\t" in text:
            tabs = [str(n) for n, l in enumerate(text.splitlines(), 1) if "\t" in l]
            hint = (f"\nThe file contains TAB characters (line {', '.join(tabs[:10])}); YAML needs spaces. Fix with:\n"
                    f"  sed -i 's/\\t/    /g' {path}")
        raise ConfigError(f"{path}{where}: {getattr(e, 'problem', None) or e}{hint}") from e
    try:
        notify = NotifyConfig(**raw["notify"])
        inventory = [InventoryItem(**item) for item in raw.get("inventory", [])]
        dist = dict(raw.get("distribute") or {})
        dist["targets"] = [Target(**t) for t in dist.get("targets") or []]
        distribute = DistributeConfig(**dist)
        test_envs = [PiaEnv(**e) for e in (raw.get("test") or {}).get("environments") or []]
        names = [e.name for e in test_envs]
        if len(names) != len(set(names)):
            raise ValueError("test.environments: each name must be unique")
    except KeyError as e:
        raise ConfigError(f"{path}: missing setting {e}") from e
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from e
    cfg = _config(raw, notify, inventory, distribute)
    cfg.test_envs = test_envs
    return cfg


def _config(raw: dict, notify: NotifyConfig, inventory: list, distribute: "DistributeConfig | None" = None) -> Config:
    if "stage_root" not in raw or "state_dir" not in raw:
        raise ConfigError("config.yaml needs stage_root and state_dir")
    return Config(
        stage_root=Path(raw["stage_root"]),
        state_dir=Path(raw["state_dir"]),
        keep_cycles=int(raw.get("keep_cycles", 3)),
        window_before_days=int(raw.get("window_before_days", 7)),
        window_after_days=int(raw.get("window_after_days", 14)),
        notify=notify,
        inventory=inventory,
        cpu_months=tuple(raw.get("cpu_months", (1, 4, 7, 10))),
        auto_login=bool(raw.get("auto_login", True)),
        secrets_dir=Path(raw["secrets_dir"]) if raw.get("secrets_dir") else None,
        distribute=distribute or DistributeConfig(),
        keep_bundles=max(1, int(raw.get("keep_bundles", 2))),
        auto_prune=bool(raw.get("auto_prune", False)),
        keep_patches=[str(p) for p in raw.get("keep_patches") or []],
    )


def load_secrets(path: Path) -> Secrets:
    path = Path(path)
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise PermissionError(f"{path} must be mode 0600 (is {oct(mode)})")
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    if not values.get("MOS_USER") or not values.get("MOS_PASS"):
        raise ValueError(f"{path}: MOS_USER and MOS_PASS are required")
    return Secrets(values["MOS_USER"], values["MOS_PASS"], values.get("MOS_TOTP_SEED") or None)


def read_secret(path: Path, key: str) -> str:
    """One KEY=value from the secrets file (mode 0600), e.g. PIA_CS_DEV_PASS."""
    path = Path(path)
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise PermissionError(f"{path} must be mode 0600 (is {oct(mode)})")
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == key and v.strip():
                return v.strip()
    raise ValueError(f"{path}: {key} is not set")


def cycle_kind(month: int, cfg: Config) -> str:
    return "CPU" if month in cfg.cpu_months else "CSPU"
