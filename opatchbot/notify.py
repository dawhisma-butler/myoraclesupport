"""Plain-text email notifications via an unauthenticated relay, or stdout for testing."""
from __future__ import annotations

import logging
import smtplib
from pathlib import Path
from email.message import EmailMessage

from .config import NotifyConfig
from .fetch import FetchResult
from .manifest import Manifest
from .state import CycleRecord

log = logging.getLogger(__name__)
PREFIX = "[opatchbot]"


class Notifier:
    def __init__(self, cfg: NotifyConfig):
        self.cfg = cfg

    def send(self, subject: str, body: str, attachments: list | None = None) -> bool:
        """attachments: files (e.g. the PeopleSoft test's report.pdf) attached as they are."""
        files = [Path(a) for a in attachments or []]
        if self.cfg.mode == "stdout":
            print(f"=== {subject} ===\n{body}" + "".join(f"\n[attachment: {f.name}]" for f in files))
            return True
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, self.cfg.sender, ", ".join(self.cfg.recipients)
        msg.set_content(body)
        import mimetypes
        for f in files:
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            main, sub = ctype.split("/", 1)
            msg.add_attachment(f.read_bytes(), maintype=main, subtype=sub, filename=f.name)
        try:
            with smtplib.SMTP(self.cfg.smtp_host, self.cfg.smtp_port, timeout=30) as s:
                s.send_message(msg)
            return True
        except (OSError, smtplib.SMTPException) as e:
            log.error("email send failed: %s", e)
            return False


def send_test_email(cfg: NotifyConfig, to: list[str] | None = None, timeout: int = 15) -> tuple[bool, list[str]]:
    """Send one test message step by step and report each SMTP stage, to diagnose a relay.
    Returns (delivered_to_relay, report lines). No authentication is used (campus relay)."""
    import socket
    from datetime import datetime
    rcpts = to or cfg.recipients
    out = [f"relay {cfg.smtp_host}:{cfg.smtp_port}, from {cfg.sender}, to {', '.join(rcpts)}"]

    def say(step: str, ok: bool, detail: str) -> None:
        out.append(f"  [{'ok' if ok else 'FAIL'}] {step}: {detail}")

    try:
        addrs = sorted({a[4][0] for a in socket.getaddrinfo(cfg.smtp_host, cfg.smtp_port, proto=socket.IPPROTO_TCP)})
        say("DNS", True, f"{cfg.smtp_host} -> {', '.join(addrs)}")
    except OSError as e:
        say("DNS", False, f"cannot resolve {cfg.smtp_host!r} ({e}); check smtp_host in config.yaml")
        return False, out
    try:
        socket.create_connection((cfg.smtp_host, cfg.smtp_port), timeout=timeout).close()
        say("connect", True, f"port {cfg.smtp_port} reachable")
    except OSError as e:
        say("connect", False, f"cannot reach port {cfg.smtp_port} ({e}); a firewall may block outbound SMTP from this host")
        return False, out
    try:
        s = smtplib.SMTP(timeout=timeout)
        code, msg = s.connect(cfg.smtp_host, cfg.smtp_port)
        say("greeting", code == 220, f"{code} {msg.decode(errors='replace')}")
        code, msg = s.ehlo()
        if code != 250:
            code, msg = s.helo()
        say("EHLO/HELO", code == 250, f"{code} {msg.decode(errors='replace').splitlines()[0] if msg else ''}"
            + ("; relay offers STARTTLS" if s.has_extn("starttls") else ""))
        code, msg = s.mail(cfg.sender)
        say("MAIL FROM", code == 250, f"{code} {msg.decode(errors='replace')}")
        if code != 250:
            s.quit(); return False, out
        accepted = []
        for r in rcpts:
            code, msg = s.rcpt(r)
            ok = code in (250, 251)
            say(f"RCPT TO {r}", ok, f"{code} {msg.decode(errors='replace')}")
            if ok:
                accepted.append(r)
        if not accepted:
            s.quit(); return False, out
        m = EmailMessage()
        host = socket.getfqdn()
        m["Subject"], m["From"], m["To"] = f"{PREFIX} test email from {host}", cfg.sender, ", ".join(accepted)
        m.set_content(f"Test message from opatchbot on {host} at {datetime.now().astimezone():%Y-%m-%d %H:%M %Z}.\n"
                      "If you can read this, notifications work.")
        code, msg = s.data(m.as_bytes())
        say("DATA", code == 250, f"{code} {msg.decode(errors='replace')}")
        s.quit()
        if code == 250:
            out.append("The relay accepted the message. If it does not arrive within a few minutes, check spam/quarantine "
                       "(Proofpoint) and ask the mail team to allow this host and sender.")
        return code == 250, out
    except (OSError, smtplib.SMTPException) as e:
        say("SMTP", False, f"{type(e).__name__}: {e}")
        return False, out


def _outcome(manifest: Manifest, result: FetchResult) -> str:
    if result.auth_failed:
        return "needs human"
    missing = any(e.status == "missing" for e in manifest.entries)
    return "partial" if (result.failed or missing or not manifest.all_verified()) else "fetched"


def summary(manifest: Manifest, result: FetchResult) -> str:
    lines = [f"Cycle {manifest.cycle_id} ({manifest.kind}), scheduled {manifest.scheduled.isoformat()}.",
             f"Downloaded now: {result.verified}; linked from earlier downloads: {result.linked}; "
             f"already present: {result.skipped}; downloaded before (not fetched again): {result.earlier}; "
             f"failed: {len(result.failed)}.", ""]
    if result.failed:
        lines += ["Failures:"] + [f"  - {name}: {err}" for name, err in result.failed] + [""]
    missing = [e for e in manifest.entries if e.status == "missing"]
    if missing:
        lines += ["Not found yet (will retry daily until the window closes):"] + [f"  - {e.item}: {e.reason}" for e in missing] + [""]
    lines += ["Manifest:", "", manifest.to_markdown()]
    return "\n".join(lines)


def _extra(extra: str) -> str:
    return f"\n{extra}\n" if extra else ""


def msg_first_pass(manifest: Manifest, result: FetchResult, extra: str = "") -> tuple[str, str]:
    return (f"{PREFIX} {manifest.cycle_id}: {_outcome(manifest, result)}",
            "First pass for this cycle.\n\n" + summary(manifest, result) + _extra(extra))


def msg_changed(manifest: Manifest, result: FetchResult, newly_verified: list[str], extra: str = "") -> tuple[str, str]:
    body = "Progress since the last run. Newly verified:\n" + "".join(f"  - {n}\n" for n in newly_verified) + "\n" + summary(manifest, result)
    return f"{PREFIX} {manifest.cycle_id}: {_outcome(manifest, result)}", body + _extra(extra)


def msg_window_closed(manifest: Manifest, result: FetchResult, extra: str = "") -> tuple[str, str]:
    return (f"{PREFIX} {manifest.cycle_id}: {_outcome(manifest, result)} (window closed)",
            "Cycle window closed; final state.\n\n" + summary(manifest, result) + _extra(extra))


def msg_oob(alerts: list, found: list, results: list, extra: str, cycle_id: str) -> tuple[str, str]:
    """Out-of-band email: relevant Security Alerts, bundles released between cycles, watched add-on patches."""
    lines = []
    if alerts:
        lines.append("Oracle published Security Alert(s) that name software in the inventory. Security Alerts are")
        lines.append("fixes Oracle considers too critical to wait for the next scheduled update; apply them ASAP.")
        lines.append("")
        for a in alerts:
            lines.append(f"  {a.cve} ({a.version})" + (f", CVSS base score {a.score}" if a.score else ""))
            lines.append(f"    affects: {', '.join(a.items)}")
            lines.append(f"    {a.url}")
        lines.append("")
        if not found:
            lines += ["No new bundle for these items was found on Oracle's patch service today. Read the alert's patch",
                      "availability document; if the fix is a separate patch, have opatchbot fetch it as soon as it is",
                      "published with:  opatchbot watch <patch number> --item <item> --note <CVE>", ""]
    if found:
        lines.append(f"Downloaded into {cycle_id} (distribute with: opatchbot distribute {cycle_id}):")
        for f in found:
            e = f.entry
            when = e.released.date().isoformat() if e.released else "?"
            lines.append(f"  {e.item:<16} patch {e.patch}  {e.abstract}  (released {when}; {f.why})")
            lines += [f"      {c}" for c in getattr(f, "changes", [])]
        lines.append("")
    for m, r in results:
        lines += [summary(m, r), ""]
    body = "\n".join(lines) + _extra(extra)
    if alerts:
        subject = f"{PREFIX} URGENT Security Alert: " + ", ".join(f"{a.cve} ({', '.join(a.items)})" for a in alerts)
    elif found:
        subject = f"{PREFIX} out-of-band patch: " + ", ".join(f"{f.entry.item} {f.entry.patch}" for f in found)
    else:
        subject = f"{PREFIX} {results[0][0].cycle_id}: " + ("fetched" if all(m.all_verified() for m, _ in results) else "partial")
    if found and any(not m.all_verified() for m, _ in results):
        subject += " (incomplete; retried daily)"
    return subject, body


def msg_review(manifest: Manifest) -> tuple[str, str]:
    """`opatchbot resolve --email`: what Oracle has for this cycle right now; nothing downloaded."""
    found = [e for e in manifest.entries if e.status == "resolved"]
    missing = [e for e in manifest.entries if e.status == "missing"]
    lines = [f"Patches available for {manifest.cycle_id} ({manifest.kind}, scheduled {manifest.scheduled.isoformat()}) "
             f"as of {manifest.created.astimezone().strftime('%Y-%m-%d %H:%M %Z')}.",
             "Review only: nothing was downloaded and the cycle's state is unchanged.", ""]
    for e in found:
        size = sum(f.size for f in e.files) / 1e9
        when = e.released.date().isoformat() if e.released else "?"
        lines.append(f"  {e.item:<14} patch {e.patch:<10} {e.abstract}  (released {when}, {len(e.files)} file(s), {size:.1f} GB)")
    if missing:
        lines += ["", "Not found:"] + [f"  {e.item:<14} {e.reason}" for e in missing]
    lines += ["", "Full manifest:", "", manifest.to_markdown()]
    return f"{PREFIX} {manifest.cycle_id}: available patches ({len(found)} found, {len(missing)} not found)", "\n".join(lines)


def msg_needs_human(cycle_id: str, command: str) -> tuple[str, str]:
    body = (f"The Oracle sign-in session has expired, so {cycle_id} cannot be fetched unattended.\n\n"
            f"On the staging server run:\n\n    {command}\n\nThe next scheduled run will resume automatically.")
    return f"{PREFIX} {cycle_id}: needs human", body


def msg_late(cycle: CycleRecord) -> tuple[str, str]:
    body = (f"{cycle.cycle_id} was scheduled for {cycle.scheduled.isoformat()} but no advisory has appeared on "
            f"https://www.oracle.com/security-alerts/ yet. Either Oracle is late or the page format changed; "
            f"check the page and `opatchbot status`.")
    return f"{PREFIX} {cycle.cycle_id}: no release detected", body


def msg_heartbeat(next_cycle: CycleRecord | None) -> tuple[str, str]:
    nxt = f"next expected cycle {next_cycle.cycle_id} on {next_cycle.scheduled.isoformat()}" if next_cycle else "no upcoming cycle known"
    return f"{PREFIX} heartbeat", f"opatchbot is alive; {nxt}."
