"""opatchbot command line."""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__
from .aru import AruClient, AruError, AuthError
from .config import TYPES, ConfigError, load_config, load_secrets, parse_types
from .notify import Notifier
from .run import Services, heartbeat, monitor_once, oob_pass, run_cycle
from .state import StateStore
from .token import BrowserSession, SessionExpired, TokenStore, fetch_token_with_relogin, make_relogin, make_token_provider

DEFAULT_CONFIG = "/opt/app/patch/config.yaml"
DEFAULT_SECRETS = "/home/oracle/.mos/secrets.env"
LOCKED = ("monitor", "run", "fetch", "add", "del", "distribute", "prune", "oob", "watch", "unwatch")  # one at a time: they download or edit shared files
EXIT_BUSY = 5

COMMANDS = ("login", "token", "status", "monitor", "resolve", "fetch", "run", "heartbeat", "prune",
            "add", "del", "list", "discover", "test-email", "distribute", "oob", "watch", "unwatch", "test", "pending")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="opatchbot", description="Oracle CPU/CSPU patch monitor and stager")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--config", default=os.environ.get("OPATCHBOT_CONFIG", DEFAULT_CONFIG))
    ap.add_argument("--secrets", default=os.environ.get("OPATCHBOT_SECRETS", DEFAULT_SECRETS))
    # --notify/--today are accepted before or after the subcommand. The subcommand copies use SUPPRESS so
    # they do not overwrite a value given before the subcommand (argparse subparser defaults win otherwise).
    ap.add_argument("--notify", choices=["smtp", "stdout"], default=None, help="override notify mode")
    ap.add_argument("--today", default=None, help="override today's date (YYYY-MM-DD) for testing")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--notify", choices=["smtp", "stdout"], default=argparse.SUPPRESS)
    common.add_argument("--today", default=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", parents=[common], help="sign in to Oracle once (TOTP seed or typed code) and save the session")
    sub.add_parser("token", parents=[common], help="mint a download token from the saved session")
    sub.add_parser("status", parents=[common], help="show cycle states")
    sub.add_parser("monitor", parents=[common], help="daily: detect releases and run due cycles")
    type_help = ("patch types to include, comma separated: " + ", ".join(f"{k}={v}" for k, v in TYPES.items())
                 + " (default: everything). A filtered run updates only those items and sends no email.")
    for name in ("resolve", "fetch", "run"):
        p = sub.add_parser(name, parents=[common], help=f"{name} one cycle"); p.add_argument("cycle_id")
        p.add_argument("--type", dest="types", default=None, metavar="DB,MW,PT,AP", help=type_help)
        p.add_argument("--item", dest="items", default=None, metavar="NAME[,NAME]",
                       help="only these inventory items, comma separated, as `opatchbot list` names them "
                            "(e.g. pt-8.61). Same rules as --type; with both, an item must match both.")
        if name in ("fetch", "run"):
            p.add_argument("--refetch", action="store_true",
                           help="download again files opatchbot downloaded before whose copy is no longer on disk")
        if name == "resolve":
            p.add_argument("--email", action="store_true",
                           help="also email the patch list to notify.recipients (nothing is downloaded)")
    p = sub.add_parser("distribute", parents=[common],
                       help="copy a cycle's verified files to the servers in config.yaml (distribute.targets)",
                       description="Copies each server's items to <dest>/<Nov26>/<item>/ with rsync over ssh and checks "
                                   "every file's SHA-256 there. Re-running sends only what is missing.")
    p.add_argument("cycle_id")
    p.add_argument("--host", dest="hosts", default=None, metavar="HOST[,HOST]", help="only these servers")
    p.add_argument("--dry-run", action="store_true", help="show what would be copied where; connect to nothing")
    p = sub.add_parser("pending", parents=[common],
                       help="what each server still needs: newest downloaded patches against what is installed",
                       description="For each server in distribute.targets, compares the newest downloaded patch of each "
                                   "of its items with what is installed there (opatch lspatches in oracle_homes; the "
                                   "PeopleTools release per domain from domains_cfg). Reads only; changes nothing.")
    p.add_argument("--host", dest="hosts", default=None, metavar="HOST[,HOST]", help="only these servers")
    p.add_argument("--email", action="store_true", help="also email the report to notify.recipients")
    sub.add_parser("heartbeat", parents=[common], help="send the monthly alive email")
    p = sub.add_parser("prune", parents=[common], help="remove bundles older than the newest keep_bundles of each item",
                       description="Keeps the newest keep_bundles (default 2) verified bundles of every item and removes "
                                   "older ones, on the staging server or (--host) on the servers they were distributed to. "
                                   "Shows what it would remove unless --yes is given.")
    p.add_argument("--yes", action="store_true", help="delete (default: only show what would be deleted)")
    p.add_argument("--host", dest="hosts", default=None, metavar="HOST[,HOST]|all",
                   help="prune these servers (all = every server in distribute.targets) instead of the staging server")
    p = sub.add_parser("oob", parents=[common], help="out-of-band check now: newer bundles, watched patches, Security Alerts",
                       description="What the daily monitor does between cycles: downloads bundles Oracle released since the "
                                   "newest staged one, and watched add-on patches, into YYYY-MM-OOB; reports new Security "
                                   "Alerts that name inventory software.")
    p.add_argument("--dry-run", action="store_true", help="show what is newer; download nothing, send no email")
    p = sub.add_parser("watch", parents=[common], help="download an add-on patch (bug number) as soon as Oracle publishes it",
                       description="Examples: watch 38123456 --item ptmw-8.61 --note CVE-2026-1234 | watch (lists watches)")
    p.add_argument("bug", nargs="?", help="patch (bug) number; omit to list watched patches")
    p.add_argument("--item", help="inventory item the patch goes on top of (decides folder, servers and retention)")
    p.add_argument("--note", default="", help="free text shown in emails, e.g. the CVE")
    p = sub.add_parser("unwatch", parents=[common], help="stop watching a patch number")
    p.add_argument("bug")

    p = sub.add_parser("add", parents=[common], help="add a software version to config.yaml (looks up Oracle ids once)",
                       description="Examples: add DB 26ai | add PT 8.63 | add MW 8.63 | add AP HCM 9.2. Looks up the "
                                   "Oracle release and platform ids, runs each new item's search once to show what it "
                                   "would download, then writes config.yaml after confirmation (dated backup kept).")
    p.add_argument("type", metavar="TYPE", help="DB, PT, MW or AP")
    p.add_argument("args", nargs="+", metavar="VERSION", help="version (DB/PT/MW) or application and release (AP)")
    p.add_argument("--platform", help="platform name or id (default: Linux x86-64 for DB, Microsoft Windows x64 otherwise)")
    p.add_argument("--release-id", type=int, help="Oracle release id, when the version name matches several releases")
    p.add_argument("--components", help="DB only: subset of ru,ojvm,jdk,opatch (default all)")
    p.add_argument("--product-id", type=int, help="override the Oracle product family id")
    p.add_argument("--file-prefix", help="PT only: DPK file name prefix (default PEOPLETOOLS-WIN-<version>)")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p.add_argument("--force", action="store_true", help="with --yes: write even if an item's search finds nothing now")
    p = sub.add_parser("del", parents=[common], help="remove a software version (or one item) from config.yaml",
                       description="Examples: del DB 19 | del PT 8.61 | del AP CS 9.2 | del db19-ojvm")
    p.add_argument("targets", nargs="+", metavar="TARGET", help="TYPE VERSION..., or an item name from `opatchbot list`")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p = sub.add_parser("test", parents=[common], help="PeopleSoft smoke test: sign in to a test environment and back out",
                       description="Signs in to the environment's PIA in headless Chromium as its test user (password "
                                   "PIA_<NAME>_PASS in the secrets file), runs the checks (Process Scheduler server, "
                                   "batch processes, Remote Call, Integration Broker gateway) and signs out. Screenshots "
                                   "are kept in state_dir/test/<name>/. Environments: config.yaml test.environments.")
    p.add_argument("env", nargs="?", help="environment name; omit to list them")
    p.add_argument("--email", action="store_true", help="also email the result to notify.recipients")
    p.add_argument("--only", default=None, metavar="CHECK[,CHECK]",
                   help="run only these checks after sign-in: prcs, batch, remotecall, gateway "
                        "(default: the environment's checks); --only none signs in and out only")
    sub.add_parser("list", parents=[common], help="show the configured inventory")
    p = sub.add_parser("test-email", parents=[common], help="send a test email and show each SMTP step (relay check)")
    p.add_argument("--to", default=None, help="recipient(s), comma separated (default: notify.recipients)")
    p = sub.add_parser("discover", parents=[common], help="search Oracle's catalogue for release/product/platform ids")
    p.add_argument("text", nargs="+", help="words that must all appear in the name, e.g. Database 23")
    p.add_argument("--table", choices=["releases", "products", "platforms", "all"], default=None,
                   help="what to search (default: releases and products)")
    return ap


def _confirm(args, question: str) -> bool:
    if getattr(args, "yes", False):
        return True
    if not sys.stdin.isatty():
        print("not running in a terminal; re-run with --yes to apply", file=sys.stderr)
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def _apply_plan(svc, args, plan) -> int:
    from . import inventory
    backup = inventory.apply(Path(svc.config_path), plan)
    try:
        load_config(Path(svc.config_path))
    except Exception as e:  # never leave a config the daily run cannot read
        import shutil
        shutil.copy2(backup, svc.config_path)
        print(f"the edited config.yaml did not load ({e}); restored it from {backup}", file=sys.stderr)
        return 1
    print(f"config.yaml updated (previous version saved as {backup.name})")
    return 0


def inventory_command(svc, args, today) -> int:
    from . import inventory
    try:
        if args.cmd == "list":
            print(inventory.list_rows(svc.cfg.inventory)); return 0
        if args.cmd == "discover":
            tables = ("releases", "products", "platforms") if args.table == "all" else \
                     ((args.table,) if args.table else ("releases", "products"))
            rows = inventory.discover(svc.client, " ".join(args.text), tables)
            for kind, i, name in rows:
                print(f"{kind:<9}{i:>17}  {name}")
            print(f"{len(rows)} match(es)"); return 0
        if args.cmd == "del":
            plan = inventory.plan_del(Path(svc.config_path), args.targets)
        else:
            comps = [c.strip().lower() for c in args.components.split(",")] if args.components else None
            plan = inventory.plan_add(svc.client, Path(svc.config_path), args.type, args.args, today,
                                      platform=args.platform, release_id=args.release_id, components=comps,
                                      product_id=args.product_id, file_prefix=args.file_prefix)
    except inventory.InventoryError as e:
        print(e, file=sys.stderr); return 1
    print(inventory.describe(plan))
    if plan.missing:
        print(f"\nWARNING: no current patch found for {', '.join(plan.missing)}. The version may be new, the name may "
              "not match Oracle's, or the platform may be wrong. Check with `opatchbot discover` before relying on it.")
        if args.yes and not args.force:
            print("refusing with --yes; add --force to write anyway", file=sys.stderr); return 1
    if not _confirm(args, "Write these changes to config.yaml?"):
        print("no changes made"); return 1
    return _apply_plan(svc, args, plan)


def distribute_command(svc, args) -> int:
    from .distribute import distribute, report
    targets = svc.cfg.distribute.targets
    if not targets:
        print("no servers configured: add a `distribute:` section with targets to config.yaml (see config.example.yaml)",
              file=sys.stderr)
        return 1
    hosts = {h.strip() for h in args.hosts.split(",") if h.strip()} if args.hosts else None
    unknown = sorted((hosts or set()) - {t.host for t in targets})
    if unknown:
        print(f"unknown server(s): {', '.join(unknown)}; configured: {', '.join(t.host for t in targets)}", file=sys.stderr)
        return 1
    try:
        results = distribute(svc.cfg, args.cycle_id, hosts, dry_run=args.dry_run)
    except FileNotFoundError as e:
        print(e, file=sys.stderr)
        return 1
    print(report(args.cycle_id, results, args.dry_run))
    return 0 if all(r.ok for r in results) else 1


def pending_command(svc, args) -> int:
    from .pending import pending, report
    targets = svc.cfg.distribute.targets
    if not targets:
        print("no servers configured: add a `distribute:` section with targets to config.yaml (see config.example.yaml)",
              file=sys.stderr)
        return 1
    hosts = {h.strip() for h in args.hosts.split(",") if h.strip()} if args.hosts else None
    unknown = sorted((hosts or set()) - {t.host for t in targets})
    if unknown:
        print(f"unknown server(s): {', '.join(unknown)}; configured: {', '.join(t.host for t in targets)}", file=sys.stderr)
        return 1
    results = pending(svc.cfg, hosts)
    subject, body = report(results)
    print(body, end="")
    if args.email and not svc.notifier.send(subject, body):
        print("email failed; see the log, or run `opatchbot test-email`", file=sys.stderr)
        return 6
    return 1 if any(r.error and not r.lines for r in results) else 0


def build_services(args) -> Services:
    cfg = load_config(Path(args.config))
    if args.notify:
        cfg.notify.mode = args.notify
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    cfg.secret_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    logdir = cfg.state_dir / "log"; logdir.mkdir(exist_ok=True)
    handler = RotatingFileHandler(logdir / "opatchbot.log", maxBytes=5_000_000, backupCount=5)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger(); root.setLevel(logging.INFO); root.addHandler(handler)
    err = logging.StreamHandler(sys.stderr); err.setLevel(logging.WARNING); root.addHandler(err)
    store = StateStore(cfg.state_dir)
    token_store = TokenStore(cfg.secret_dir / "token.txt")
    browser = BrowserSession(cfg.secret_dir / "session.json")
    relogin = make_relogin(browser, Path(args.secrets), cfg.auto_login)
    client = AruClient(make_token_provider(token_store, browser, relogin=relogin))
    from .monitor import ALERTS_URL, page_fetcher
    fetch = page_fetcher(browser)  # oracle.com pages: plain HTTP, headless Chromium when Oracle answers 403
    return Services(cfg=cfg, store=store, client=client, notifier=Notifier(cfg.notify), browser=browser,
                    token_store=token_store, secrets_path=Path(args.secrets), config_path=Path(args.config),
                    page_fetch=lambda: fetch(ALERTS_URL), alert_fetch=fetch)


def _single_instance(state_dir: Path):
    """Exclusive lock on state_dir/opatchbot.lock, or None if another locked command is running."""
    import fcntl
    state_dir.mkdir(parents=True, exist_ok=True)
    fh = open(state_dir / "opatchbot.lock", "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh  # held until the process exits


def main(argv: list[str] | None = None, services: Services | None = None) -> int:
    args = build_parser().parse_args(argv)
    if services is None and hasattr(os, "geteuid") and os.geteuid() == 0 and not os.environ.get("OPATCHBOT_ALLOW_ROOT"):
        print("opatchbot must not run as root (files it writes must stay owned by the service user). "
              "Run it as oracle, e.g. `sudo -u oracle opatchbot ...`.", file=sys.stderr)
        return 1
    try:
        svc = services or build_services(args)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 1
    if services is None and args.cmd in LOCKED:
        lock = _single_instance(svc.cfg.state_dir)
        if lock is None:
            print("another opatchbot run is in progress (monitor/run/fetch/add/del); try again later", file=sys.stderr)
            return EXIT_BUSY
    today = date.fromisoformat(args.today) if args.today else date.today()
    try:
        return _dispatch(args, svc, today)
    except (AuthError, SessionExpired) as e:
        print(f"Oracle refused the request: {e}. A fresh token was already tried once; see "
              f"{svc.cfg.state_dir / 'log' / 'opatchbot.log'} for Oracle's reply. If it persists, run `opatchbot login`.",
              file=sys.stderr)
        return 2
    except AruError as e:
        print(f"Oracle patch service error: {e}", file=sys.stderr)
        return 4


def _dispatch(args, svc, today) -> int:

    if args.cmd == "login":
        try:
            secrets = load_secrets(svc.secrets_path)
        except (OSError, ValueError) as e:  # missing file, wrong mode, MOS_USER/MOS_PASS empty
            print(f"secrets error: {e}", file=sys.stderr)
            return 1
        svc.browser.login(secrets, code_prompt=lambda: input("Code from authenticator app: "))
        svc.token_store.write(svc.browser.fetch_token())
        print("login ok; token expires", svc.token_store.expires_at().astimezone().strftime("%Y-%m-%d %H:%M %Z"))
        return 0
    if args.cmd == "token":
        try:
            relogin = make_relogin(svc.browser, svc.secrets_path, getattr(svc.cfg, "auto_login", True))
            svc.token_store.write(fetch_token_with_relogin(svc.browser, relogin))
        except SessionExpired as e:
            print(f"session expired: {e}", file=sys.stderr); return 2
        print("token expires", svc.token_store.expires_at().astimezone().strftime("%Y-%m-%d %H:%M %Z")); return 0
    if args.cmd == "status":
        records = svc.store.load()
        if svc.token_store is not None and svc.token_store.expires_at():
            print("token expires:", svc.token_store.expires_at().astimezone().strftime("%Y-%m-%d %H:%M %Z"))
        print(f"{'cycle':<14}{'scheduled':<12}{'status':<10}{'last run':<18}last result")
        for r in sorted(records.values(), key=lambda r: r.scheduled):
            lr = r.last_run.astimezone().strftime("%Y-%m-%d %H:%M") if r.last_run else "-"
            print(f"{r.cycle_id:<14}{r.scheduled.isoformat():<12}{r.status:<10}{lr:<18}{r.last_result or ''}")
        return 0
    if args.cmd == "monitor":
        return monitor_once(svc, today)
    areas = items = None
    if args.cmd in ("resolve", "fetch", "run", "distribute"):
        from .state import CYCLE_ID
        if not CYCLE_ID.fullmatch(args.cycle_id):
            print(f"{args.cycle_id!r} is not a cycle: use YYYY-MM-CPU, YYYY-MM-CSPU (or YYYY-MM-OOB for distribute)",
                  file=sys.stderr)
            return 1
        if args.cycle_id.endswith("-OOB") and args.cmd != "distribute":
            print("out-of-band folders are filled by the daily monitor or `opatchbot oob`, not by run/fetch/resolve",
                  file=sys.stderr)
            return 1
    if args.cmd in ("resolve", "fetch", "run"):
        try:
            areas = parse_types(args.types)
        except ValueError as e:
            print(e, file=sys.stderr); return 1
        if args.items:
            items = {n.strip() for n in args.items.split(",") if n.strip()}
            known = {i.name for i in svc.cfg.inventory}
            unknown = sorted(items - known)
            if unknown:
                print(f"unknown item(s): {', '.join(unknown)}; `opatchbot list` shows the names", file=sys.stderr)
                return 1
    if args.cmd == "resolve":  # review only: no state change, never touches manifest.json
        from .resolve import resolve_cycle
        from .run import carry_verified, peek_record
        rec = peek_record(svc, args.cycle_id)
        m = resolve_cycle(args.cycle_id, rec.scheduled, svc.cfg, svc.client, areas, items)
        out = svc.cfg.stage_root / args.cycle_id; out.mkdir(parents=True, exist_ok=True)
        carry_verified(m, out / "manifest.json")
        m.to_json(out / "manifest.review.json"); (out / "MANIFEST.review.md").write_text(m.to_markdown(), encoding="utf-8")
        print(m.to_markdown())
        if args.email:
            from .notify import msg_review
            if not svc.notifier.send(*msg_review(m)):
                print("email failed; see the log, or run `opatchbot test-email`", file=sys.stderr)
                return 6
        return 0
    if args.cmd in ("fetch", "run"):
        return run_cycle(args.cycle_id, svc, today, areas, items, refetch=args.refetch)
    if args.cmd == "test":
        return test_command(svc, args)
    if args.cmd == "test-email":
        from .notify import send_test_email
        to = [a.strip() for a in args.to.split(",") if a.strip()] if args.to else None
        ok, lines = send_test_email(svc.cfg.notify, to)
        print("\n".join(lines))
        return 0 if ok else 6
    if args.cmd in ("add", "del", "list", "discover"):
        return inventory_command(svc, args, today)
    if args.cmd == "distribute":
        return distribute_command(svc, args)
    if args.cmd == "pending":
        return pending_command(svc, args)
    if args.cmd == "heartbeat":
        return heartbeat(svc, today)
    if args.cmd == "prune":
        return prune_command(svc, args)
    if args.cmd == "oob":
        return oob_pass(svc, today, dry_run=args.dry_run, html=_alerts_page(svc))
    if args.cmd in ("watch", "unwatch"):
        return watch_command(svc, args, today)
    return 1


def _alerts_page(svc) -> str | None:
    try:
        return svc.page_fetch()
    except Exception as e:
        print(f"note: cannot read Oracle's security-alerts page ({e}); Security Alerts not checked", file=sys.stderr)
        return None


def test_command(svc, args) -> int:
    from . import piatest
    from .config import read_secret
    envs = {e.name: e for e in svc.cfg.test_envs}
    if not args.env:
        if not envs:
            print("no test environments; add test.environments to config.yaml (see README: Testing PeopleSoft)")
        for e in envs.values():
            print(f"{e.name:<16} {e.user:<12} {e.url}  checks: {', '.join(e.checks) or 'sign-in only'}")
        return 0
    env = envs.get(args.env)
    if env is None:
        print(f"unknown test environment {args.env!r}; configured: {', '.join(envs) or 'none'}", file=sys.stderr)
        return 1
    try:
        password = read_secret(svc.secrets_path, env.password_key)
    except (OSError, ValueError) as e:
        print(f"secrets error: {e}. Add {env.password_key}=<password> to {svc.secrets_path} (mode 0600).",
              file=sys.stderr)
        return 1
    checks = env.checks
    if args.only:
        from .config import PIA_CHECKS
        checks = [] if args.only.strip().lower() == "none" else [c.strip().lower() for c in args.only.split(",") if c.strip()]
        bad = [c for c in checks if c not in PIA_CHECKS]
        if bad:
            print(f"unknown check(s) {', '.join(bad)}; use {', '.join(PIA_CHECKS)} or none", file=sys.stderr)
            return 1
    outdir = piatest.run_dir(svc.cfg.state_dir, env)
    run = svc.pia_run or piatest.run_browser
    steps = run(env, password, outdir, checks=checks)
    subject, body = piatest.report(env, steps, outdir)
    pdf = outdir / "report.pdf"
    attach = []
    if pdf.exists():
        body += f"\nPDF report: {pdf}"
        if pdf.stat().st_size <= piatest.MAX_ATTACH:
            attach = [pdf]
        else:
            body += f" ({pdf.stat().st_size // 1_000_000} MB: too large to attach; it stays on the server)"
    print(body)
    logging.getLogger(__name__).info("%s", subject)
    if args.email and not svc.notifier.send(subject, body, attach):
        print("email failed; see the log, or run `opatchbot test-email`", file=sys.stderr)
        return 6
    return 0 if subject.endswith("PASS") else 1


def prune_command(svc, args) -> int:
    from .retention import prune_staging, prune_targets, report
    if args.hosts:
        targets = svc.cfg.distribute.targets
        hosts = None if args.hosts.strip() == "all" else {h.strip() for h in args.hosts.split(",") if h.strip()}
        unknown = sorted((hosts or set()) - {t.host for t in targets})
        if unknown or not targets:
            print(f"unknown server(s): {', '.join(unknown) or args.hosts}; configured: "
                  f"{', '.join(t.host for t in targets) or 'none'}", file=sys.stderr)
            return 1
        results = prune_targets(svc.cfg, hosts, apply=args.yes)
    else:
        results = [prune_staging(svc.cfg, apply=args.yes)]
    print(report(results, apply=args.yes))
    return 0 if all(r.error is None and not r.failed for r in results) else 1


def watch_command(svc, args, today) -> int:
    from datetime import datetime, timezone
    from .oob import load_watches, save_watches
    watches = load_watches(svc.cfg)
    if args.cmd == "unwatch":
        if watches.pop(args.bug, None) is None:
            print(f"{args.bug} is not watched", file=sys.stderr); return 1
        save_watches(svc.cfg, watches)
        print(f"no longer watching {args.bug}"); return 0
    if not args.bug:
        if not watches:
            print("no watched patches"); return 0
        for bug, w in sorted(watches.items()):
            state = (f"downloaded {w.get('when', '')[:10]} into {w.get('cycle')}" if w.get("status") == "downloaded"
                     else "waiting for Oracle to publish it")
            print(f"{bug:<10} {w.get('item', ''):<12} {state}" + (f"  ({w['note']})" if w.get("note") else ""))
        return 0
    if not args.bug.isdigit():
        print("the patch number must be digits, e.g. 38123456", file=sys.stderr); return 1
    items = {i.name for i in svc.cfg.inventory}
    if args.item not in items:
        print(f"--item is required and must be one of: {', '.join(sorted(items))}", file=sys.stderr); return 1
    watches[args.bug] = {"item": args.item, "note": args.note, "added": today.isoformat(), "status": "waiting"}
    save_watches(svc.cfg, watches)
    print(f"watching {args.bug} for {args.item}; the daily monitor (or `opatchbot oob`) downloads it into this "
          f"month's out-of-band folder as soon as Oracle publishes it")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
