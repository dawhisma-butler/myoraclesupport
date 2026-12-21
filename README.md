# opatchbot — Oracle CPU/CSPU patch monitor and stager

`opatchbot` watches Oracle's security-alerts page for each Critical Patch Update (CPU, quarterly) and
Critical Security Patch Update (CSPU, monthly), works out exactly which patches this site needs
(PeopleTools, PeopleTools middleware, PeopleSoft HCM/FSCM/CS, Oracle Database 19c/21c), downloads
them from My Oracle Support with SHA-256 verification into a per-cycle stage folder, and emails
the result. With `MOS_TOTP_SEED` set it signs in to Oracle by itself whenever needed; a human is needed only
when the Oracle password or authenticator enrollment changes (the run then emails "needs human").

Design: `docs/superpowers/specs/2026-11-09-oracle-cpu-patch-automation-design.md`.
Prototype scripts and the authentication findings that led here: `prototype/README.md`.

## How it works

| step | command | what happens |
|---|---|---|
| sign in | `opatchbot login` | Headless Chromium signs in to login.oracle.com with `MOS_USER`/`MOS_PASS` and the authenticator code (generated from `MOS_TOTP_SEED`, or typed). Saves the session to `secrets_dir/session.json`. Run once at setup; the weekly `opatchbot-login.timer` repeats it so the session never goes stale, and with `auto_login: true` any command that needs a token signs in again by itself (once per run) if Oracle has expired the session. |
| mint a token | `opatchbot token` | Uses the saved session to open Oracle's token page and store a 1-hour download token. Runs automatically whenever a token is needed. |
| daily | `opatchbot monitor` | Parses https://www.oracle.com/security-alerts/, marks cycles released, runs due cycles once per day each until their window closes (even after everything visible is fetched, because Oracle adds CPU-dated patchsets for up to two weeks), emails late/needs-human notices, then runs the out-of-band check (below). |
| between cycles | `opatchbot oob [--dry-run]`, `opatchbot watch <bug> --item <item>` | Out-of-band patches: bundles Oracle releases between cycles, watched add-on patches and Security Alerts. Part of the daily `monitor`; `oob` runs it now. See "Out-of-band patches". |
| one cycle | `opatchbot run 2026-10-CPU [--type DB,MW,PT,AP] [--refetch]` | Resolve the manifest from Oracle's ARU patch services, download with resume, verify, write `MANIFEST.md`, email. A file downloaded before is never downloaded again: it is hardlinked from its earlier copy, or, if that copy is gone, listed as "downloaded before" (`--refetch` downloads it again). With `--type`, only those patch types (see below). |
| what to search | `opatchbot list`, `add`, `del`, `discover` | Show and maintain the inventory (software versions) in `config.yaml`; Oracle ids are looked up once at `add` time and pinned. |
| look | `opatchbot status` | Cycle table and token expiry. `opatchbot resolve <cycle> [--type ...] [--email]` searches and prints the manifest without downloading or changing state (writes `manifest.review.json`/`MANIFEST.review.md` only); `--email` also mails it to `notify.recipients`. |
| distribute | `opatchbot distribute 2026-11-CSPU [--host ...] [--dry-run]` | Copy each server's items (from `distribute.targets` in `config.yaml`) to `<dest>/Nov26/<item>/` (rsync over ssh to Linux, scp to Windows OpenSSH), check every file's SHA-256 on the server, record what each server has. See "Distributing to servers". |
| what to apply | `opatchbot pending [--host ...] [--email]` | For each server, the newest downloaded patch of each of its items against what is installed there (`opatch lspatches`; the PeopleTools release per domain). Reads only. See "What still needs applying". |
| housekeeping | `opatchbot prune [--host ...] [--yes]`, `opatchbot heartbeat` | Keep the newest `keep_bundles` bundles of each item and remove older ones, on the staging server or the servers (see "Removing old bundles"); monthly "alive" email. |

Stage layout: `<stage_root>/<YYYY-MM-CPU|CSPU|OOB>/<area>/<item>/<file>` with `MANIFEST.md` and `manifest.json` per
cycle. `YYYY-MM-OOB` holds the month's out-of-band downloads.

## Server layout (Oracle Linux 8/9)

| what | where |
|---|---|
| application home: venv, `config.yaml`, `state/` (cycles.json, downloaded.json, `log/opatchbot.log`), `src/` checkout | `/opt/app/patch` |
| downloaded patches (`stage_root`) | `/opt/data/patch/<YYYY-MM-CPU\|CSPU>/<area>/<item>/` |
| runs as | `oracle` (home `/home/oracle`) |
| `secrets.env`, `session.json`, `token.txt` (`secrets_dir`, dir 0700, files 0600) | `/home/oracle/.mos` |
| headless Chromium (no desktop, no display) | `/home/oracle/.cache/ms-playwright` |
| command | `/usr/local/bin/opatchbot`, a wrapper that clears `LD_LIBRARY_PATH` and runs `/opt/app/patch/venv/bin/opatchbot` |

`opatchbot` reads `/opt/app/patch/config.yaml` and `/home/oracle/.mos/secrets.env` by default (override with
`--config`/`--secrets` or `OPATCHBOT_CONFIG`/`OPATCHBOT_SECRETS`). It refuses to run as root, so every file it
writes stays owned by `oracle`.

## 10-minute setup

```bash
sudo -u oracle git clone <this repo> /opt/app/patch/src
sudo /opt/app/patch/src/deploy/install_ol.sh   # dirs, venv, Chromium + libraries, templates, timers
sudo -u oracle vi /opt/app/patch/config.yaml   # notify: smtp_host, recipients
sudo -u oracle vi /home/oracle/.mos/secrets.env   # MOS_USER, MOS_PASS, MOS_TOTP_SEED ; keep 0600
sudo -u oracle opatchbot login                 # unattended with MOS_TOTP_SEED; prints the token expiry
sudo -u oracle opatchbot list                  # what will be searched
sudo -u oracle opatchbot resolve 2026-10-CPU   # search only, nothing downloaded
sudo -u oracle opatchbot run 2026-10-CPU --notify stdout
sudo systemctl enable --now opatchbot.timer opatchbot-heartbeat.timer opatchbot-login.timer
```

Upgrade: `cd /opt/app/patch/src && sudo -u oracle git pull && sudo deploy/install_ol.sh`.

Capturing the authenticator seed: during enrollment choose "Can't scan? / enter key manually" and store that
text key as `MOS_TOTP_SEED`. Verify once that `/opt/app/patch/venv/bin/python -c "import pyotp;print(pyotp.TOTP('<seed>').now())"`
matches the phone app.

## Choosing what to download

### Patch types (`--type`)

| code | area | items |
|---|---|---|
| `DB` | database | Release Update, OJVM Release Update, JDK bundle patch, OPatch, per database version |
| `MW` | middleware | PT-MW-DPK (WebLogic, Tuxedo, JDK bundle for PeopleSoft), per PeopleTools version |
| `PT` | peopletools | PeopleTools product patch DPK, per PeopleTools version |
| `AP` | apps | PeopleSoft HCM / FSCM release patchsets; CS update image (opt-in) |

No `--type` means everything. `--item pt-8.61` (names from `opatchbot list`, comma separated) narrows a
`resolve`/`run` to single items, e.g. `opatchbot run 2026-10-CPU --item pt-8.61`. `opatchbot resolve 2026-10-CPU --type DB` searches database patches only;
`opatchbot run 2026-10-CPU --type PT,MW` downloads only PeopleTools and middleware. A filtered run updates only
those items in the cycle's `manifest.json`, prints its summary instead of emailing, and leaves the cycle status and
the daily monitor alone, so it never makes a cycle look complete. The daily `monitor` always covers every type.

### Software versions (`add`, `del`, `list`, `discover`)

The inventory in `config.yaml` lists every software version to patch, with Oracle's product, release and platform
ids pinned. The ids are looked up once, when a version is added, so every `monitor` and `run` searches for
exactly the same software.

```bash
opatchbot list                      # what is configured
opatchbot add DB 26ai               # database: adds ru, ojvm, jdk, opatch (--components ru,jdk for fewer)
opatchbot add PT 8.63               # PeopleTools product DPK
opatchbot add MW 8.63               # middleware DPK for that PeopleTools version
opatchbot add AP HCM 9.2            # application release patchsets (HCM, FSCM; CS = update image)
opatchbot del DB 19                 # after the 19c upgrade: removes db19-ru, -ojvm, -jdk, -opatch
opatchbot del db21-ojvm             # remove a single item
opatchbot discover database 23      # search Oracle's release/product names (--table platforms|all)
```

`add` looks up the release and platform ids (database on Linux x86-64, PeopleSoft on Windows x64 unless
`--platform` says otherwise), then runs each new item's real search and shows what it would download today,
e.g. `db26ai-ru -> patch 3xxxxxxx: DATABASE RELEASE UPDATE 23.26...`. Nothing is written until you confirm.
If several Oracle releases match, they are listed and you pick one with `--release-id`; nothing is guessed.
Oracle AI Database 26ai is version 23.26, so `add DB 26ai` tries release "26" and then "23". If an item's search
finds nothing now, it is flagged; with `--yes` (scripts) that refuses unless `--force` is added.

`add`/`del` change only the inventory lines involved (every comment is kept), save a dated backup
(`config.yaml.bak-YYYYmmdd-HHMMSS`), check the result loads, and replace the file atomically. Hand edits work too,
as long as each inventory item stays on one line.

## Distributing to servers

`opatchbot distribute <cycle>` copies a downloaded cycle to the servers listed under `distribute.targets` in
`config.yaml`. Each server gets only its items, in `<dest>/<Nov26>/<item>/<file>` (folder name from
`dir_format`), plus the cycle's `MANIFEST.md`. Every copied file is checked against the manifest's SHA-256 on the
server. `state_dir/distributed.json` records what each server has, so a re-run copies only missing or changed files
and does not re-hash files already verified there. Files are staged only; nothing is applied.

```yaml
distribute:
  user: oracle
  ssh_key: /home/oracle/.ssh/opatchbot_ed25519
  dir_format: "{mon}{yy}"     # Nov26
  targets:
    - {host: psfn-prd-db,  dest: /opt/data/patch, items: [db19-*]}
    - {host: pscs-dev-db1, dest: /opt/data/patch, items: [db21-*], local: true}   # the staging server: hardlinks
    - {host: cs-dev-app1,  os: windows, user: opatchbot, dest: "E:/patch", items: [pt-8.61, ptmw-8.61]}
```

```bash
opatchbot distribute 2026-11-CSPU --dry-run          # what goes where; connects to nothing
opatchbot distribute 2026-11-CSPU --host psfn-prd-db # one server
opatchbot distribute 2026-11-CSPU                    # every server
```

One-time setup per **Linux** server, as `oracle` on the staging server:

1. `ssh-keygen -t ed25519 -f ~/.ssh/opatchbot_ed25519 -N "" -C "opatchbot key from pscs-dev-db1"` (once).
2. `ssh-copy-id -i ~/.ssh/opatchbot_ed25519.pub oracle@<server>`; optionally prefix that line in the server's
   `~/.ssh/authorized_keys` with `from="<staging server IP>"`.
3. `ssh -i ~/.ssh/opatchbot_ed25519 oracle@<server> true` once, to accept the host key.
4. `rsync` must be installed on both servers, and `oracle` must be allowed to log in by ssh from the staging server.

One-time setup per **Windows** server (Windows Server 2019 or later). No rsync on Windows: opatchbot copies with
`scp` to Windows' OpenSSH Server and checks each file with `certutil -hashfile`. `deploy/setup_windows_target.ps1`
does all of it in one go (safe to re-run), in PowerShell as administrator on the Windows server:

```powershell
.\setup_windows_target.ps1 -StagingIP <staging IP> -PublicKey '<the line from ~/.ssh/opatchbot_ed25519.pub>'
```

It installs and starts sshd, limits port 22 to the staging server, creates the unprivileged `opatchbot` account,
creates `E:\patch` with Modify for it, and installs the key (with `from="<staging IP>"`) in the account's profile.
`-UserName` and `-PatchDir` change the defaults. The same steps by hand:

1. `Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0`, then
   `Start-Service sshd; Set-Service -Name sshd -StartupType Automatic`.
2. Allow port 22 from the staging server only: `Set-NetFirewallRule -Name OpenSSH-Server-In-TCP -RemoteAddress <staging IP>`.
3. An unprivileged local account (not in Administrators): `New-LocalUser -Name opatchbot -Password (Read-Host -AsSecureString) -PasswordNeverExpires`.
4. `New-Item -ItemType Directory -Force E:\patch` and `icacls E:\patch /grant "opatchbot:(OI)(CI)M"`.

Then, as `oracle` on the staging server:

5. `ssh opatchbot@<server> "mkdir .ssh"` (password once; creates the profile and accepts the host key).
6. `printf 'from="%s" %s\n' "<staging IP>" "$(cat ~/.ssh/opatchbot_ed25519.pub)" > /tmp/ak` then
   `scp /tmp/ak opatchbot@<server>:.ssh/authorized_keys`.
7. `ssh -i ~/.ssh/opatchbot_ed25519 -o BatchMode=yes opatchbot@<server> "hostname && whoami"` must not prompt.

Windows paths go to scp as `/E:/patch/...` (with the leading slash; without it the copy lands elsewhere). The
account's default shell must be cmd.exe (the OpenSSH default). If group policy blocks local accounts from network
logons, use an unprivileged domain account as `user` instead.

Exit 0 when every server has every file verified, 1 otherwise. One unreachable server does not stop the others;
the report names the cause (key not accepted, host key unknown, port 22 blocked, rsync missing). Items not shipped
this cycle (e.g. quarterly database items in a CSPU month) are listed as notes. Copies to Windows do not resume: an
interrupted file is sent again in full on the next run.

## What still needs applying

`opatchbot pending` answers "what do I still have to apply, and where?" after any download, including months
that were skipped. For each server in `distribute.targets` it takes the newest downloaded patch of each of the
server's items, from every cycle folder and out-of-band folder, and compares it with what is installed there.
Release Updates, OJVM, JDK bundles and PeopleTools patches are cumulative, so skipped months collapse into one
line: the newest patch. Each line names the cycle the patch was first downloaded in, so a Release Update that a
monthly cycle found again still points to the CPU that brought it.

```bash
opatchbot pending                       # every server
opatchbot pending --host psfn-prd-db    # one server
opatchbot pending --email               # also email the report to notify.recipients
```

```text
psfn-prd-db: 3 to apply
  APPLY       db19-opatch: 6880880 OPatch 12.2.0.1.55 for DB 19.0.0.0.0 (from 2026-10-CPU); installed: OPatch 12.2.0.1.47 (install the newer OPatch first)
  APPLY       db19-ru: 40000001 DATABASE RELEASE UPDATE 19.33.0.0.0 (from 2026-10-CPU); installed: 19.32.0.0.260721
  APPLY       db19-jdk: 40245318 JDK BUNDLE PATCH 19.0.0.0.261117 (from 2026-12-OOB); installed: 19.0.0.0.261023
  ok          db19-ojvm: 40000002 OJVM RELEASE UPDATE 19.33.0.0.0 (from 2026-10-CPU); installed: 19.33.0.0.261020
hrfn-prd-app1: 1 to apply
  APPLY       pt-8.62 HRPRD: 40000200 PT 8.62.16 PRODUCT PATCH DPK (from 2026-12-CSPU); installed: runs 8.62.15 (install PeopleTools 8.62.16)
  not checked ptmw-8.62: 40000300 PT-MW-DPK (from 2026-12-CSPU) (installed version not readable yet; check by hand)
```

Lines are listed in the order patches go on: OPatch, Release Update, OJVM, JDK, add-on patches. `ok` means the
patch, or a newer one of the same kind, is installed; `not checked` means opatchbot was not told where to look
(or cannot read that kind yet); `unknown` means it could not read the server (the reason follows).

What it reads, per server in `distribute.targets` (nothing is changed on the server):

* **Database servers:** add `oracle_homes`, item pattern to Oracle home. opatchbot runs `opatch lspatches` and
  `opatch version` in each home over the same ssh access `distribute` uses (as `distribute.user`, which must own
  the home):
  `- {host: psfn-prd-db, dest: /opt/data/patch, items: [db19-*], oracle_homes: {db19-*: /u01/app/oracle/product/19.0.0/dbhome_1}}`
* **Windows PeopleSoft servers:** add `domains_cfg`, the domains.cfg that setEnv.bat reads. Column 1 is the
  domain and column 6 its PeopleTools release; each domain gets its own line, and the report says whether the new
  `ps_home<release>` is already installed under `pt_base` (default `E:/ps/pt`), so only the switch is left:
  `- {host: hrfn-prd-app1, os: windows, user: opatchbot, dest: "E:/patch", items: [pt-8.62, ptmw-8.62], domains_cfg: "E:/admin/domains.cfg"}`
* **Middleware DPKs and application patchsets** are listed as `not checked`: their installed version is not
  readable from outside yet.

Exit 0 when the report was produced, 1 when a server could not be checked at all, 6 when the email failed.

## Applying database patches (out-of-place)

`deploy/oop_patch.sh` patches an Oracle Database home (19c or 21c) **out of place**: it builds a new, patched
home next to the current one while the database keeps running, so the outage is only the switch to the new
home. It runs on the database server as `oracle`, copied to `/opt/app/patch/` (code lives under `/opt/app`, data such as patches under `/opt/data`). For now it is run by hand;
later, opatchbot will copy and drive it.

| Phase | Outage | What it does |
|---|---|---|
| `check` | no | Reads only: database and PDBs, recovery area, listener, files that name the current home, one-off patches and Database Gateways that would not carry over, staged zips (tested with `unzip -t`), disk space. Exit 0 = ready, 1 = blocked. |
| `prepare` | no | Builds `$ORACLE_BASE/product/<RU version>` (e.g. `19.33.0.0`) from the base software zip with the newest OPatch, `-applyRU` and `-applyOneOffs` (OJVM, JDK, other one-offs). Stops before `root.sh`. |
| `switch` | yes | Stops the listener(s) and database in the old home; copies spfile, password file and `network/admin/*.ora` (home path changed) to the new home; updates oratab; starts from the new home; creates guaranteed restore point `OOP_BEFORE_<RU>` while mounted (ARCHIVELOG only: Oracle allows none in NOARCHIVELOG, ORA-38785); opens all PDBs; datapatch; utlrp; checks every container's `dba_registry_sqlpatch`, PDB open modes, plug-in violations and invalid objects. Needs `root.sh` done. |
| `rollback` | yes | After a switch: stops the database in the new home, puts oratab back and starts from the old home. ARCHIVELOG: flashback to the restore point and open resetlogs (every change since the switch is lost; take a new RMAN backup). NOARCHIVELOG: datapatch and utlrp from the old home remove the new patches' SQL changes; data is kept. The new home stays prepared. |
| `finish` | no | Accepts the patch: drops the restore point, if any, whose flashback logs otherwise fill the recovery area. The old home is kept; remove it later with its `deinstall`. |

```bash
/opt/app/patch/oop_patch.sh check --sid ihdcdb19 --patches /opt/data/patch/Dec26 \
    --base-zip /opt/data/download/LINUX.X64_193000_db_home.zip
```

`prepare` takes the same arguments; `switch`, `rollback` and `finish` take only `--sid` (they find the prepared
home from its `.oop_patch` state file). Only zips for the home's release are used (`_190000_` for 19c). Unzipped
patches and logs go to `<patches>/oop-work/`. After `prepare`, run the printed `root.sh` once as root. Stop the
applications that use the database before `switch`; it shuts the database down with `shutdown immediate`.

## Out-of-band patches

Oracle also releases fixes between the scheduled cycles: Security Alerts for flaws too critical to wait, and
bundles released early or re-issued (e.g. a PT-MW-DPK with a WebLogic fix). The daily `monitor` checks for them
after the scheduled cycles; `opatchbot oob` runs the same check now (`--dry-run` shows what it would download and
changes nothing).

1. **Newer bundles.** For each item with the check on, Oracle is searched as a cycle would search, without the
   date window, and the result is compared with the newest bundle already staged for that item. A newer patch, or
   the same patch re-issued with different files, is downloaded at once. The check is on for PeopleTools,
   middleware and database bundles and off for application release patchsets (they ship weekly), PUM images and
   OPatch, which wait for the next cycle; set `oob: true` or `oob: false` on an inventory item to change that.
   An item is skipped while a scheduled cycle that includes it is in its window, since that cycle's run picks up
   anything new.
2. **Watched add-on patches.** When a Security Alert's fix is a separate patch to apply on top of a bundle,
   have opatchbot fetch it as soon as Oracle publishes it:

   ```bash
   opatchbot watch 38123456 --item ptmw-8.61 --note CVE-2026-1234
   opatchbot watch                      # list watched patches and whether they are downloaded
   opatchbot unwatch 38123456
   ```

   The `--item` decides its folder (`<item>-<bug>`), which servers receive it (those that receive the item) and
   how long it is kept (as long as the bundle it was downloaded for).
3. **Security Alerts.** New alerts on https://www.oracle.com/security-alerts/ (and new revisions of them) are
   read; when an alert names an item's products (by area: PeopleTools; WebLogic, Tuxedo, Java SE for middleware;
   Oracle Database for database items; override with `alert_products: [...]` on an item), an **URGENT** email
   gives the CVE, its CVSS score, the items concerned and whether a new bundle was downloaded. The first check
   only records the alerts already listed.

Downloads go into the month's folder `<stage_root>/YYYY-MM-OOB/` and are distributed like a cycle:
`opatchbot distribute 2026-12-OOB` copies them to `<dest>/Dec26-OOB/<item>/` on the servers that receive those
items. A download that fails part way is retried every day. Emails: `[opatchbot] out-of-band patch: <item>
<patch>` and `[opatchbot] URGENT Security Alert: <CVE> (<items>)`.

## Removing old bundles

Bundles are cumulative, so only the newest few of each item are worth keeping. `prune` keeps the newest
`keep_bundles` (default 2: the current bundle and the one before it, for servers patched later and for rollback)
of **each item**, wherever they are, and removes older ones:

```bash
opatchbot prune                      # staging server: show what would be removed
opatchbot prune --yes                # ... and remove it
opatchbot prune --host all           # every server in distribute.targets: show
opatchbot prune --host cs-dev-app1 --yes
```

* Counting is per item, not per folder: a quarterly item's current bundle stays in its CPU folder however many
  CSPU folders come after it.
* A bundle counts toward the ones kept only once all its files are verified (on the staging server) or all were
  copied and checked (on a server), so a download in progress never pushes out a good copy.
* Add-on patches go with the bundle they were downloaded for. Patch numbers listed in `keep_patches` are never
  removed. A server can keep a different number with `keep: N` on its target.
* On the staging server, removed files stay in the download record (they are never downloaded again by mistake;
  `--refetch` gets one back) and their manifest entry says "removed by prune"; empty folders, and cycle folders
  with nothing left, are removed. Files in `superseded/` folders are removed too.
* On the servers, `prune --host` uses `distributed.json` (what each server was sent) and removes empty item
  folders and cycle folders left with only `MANIFEST.md`.
* With `auto_prune: true` the staging server is pruned automatically after a cycle, or an out-of-band download,
  is fully verified, and the email lists what was removed. Servers are only pruned by `prune --host`.

## Testing email

```bash
opatchbot test-email                 # to notify.recipients
opatchbot test-email --to someone@butler.edu
```

Sends one message and prints each step: DNS lookup of `smtp_host`, TCP connect to `smtp_port`, the relay's greeting,
`MAIL FROM`, each `RCPT TO`, and `DATA`, with the relay's reply codes. Exit 0 when the relay accepted the message,
6 otherwise. A failure at DNS means a wrong `smtp_host`; at connect, a firewall; at `RCPT TO` (e.g. 550 relaying
denied), the relay does not accept mail from this host or sender.

## Testing PeopleSoft

`opatchbot test <name>` is a smoke test of a PeopleSoft environment after patching, run from this server in
headless Chromium. It signs in as a test operator, runs the checks below, and signs out. A failing check is
reported and the next one still runs; only a failed sign-in stops the test.

| Check | What passes | Covers |
|---|---|---|
| sign-in | sign-in page loads, the operator signs in, a homepage loads | WebLogic, PIA, app server |
| `prcs` | Process Monitor > Server List shows a server `Running` | Process Scheduler domain |
| `batch` | each process on the run control (default SYSAUDIT, AEMINITEST, PTPDBTST) is submitted and ends `Success` with output `Posted` (or `N/A`) within `batch_timeout_min` | SQR, Application Engine, COBOL, report posting |
| `remotecall` | PeopleTools Test Utilities > Remote Call Test returns without "Could not start child program" | Tuxedo, COBOL runtime |
| `gateway` | `/PSIGW/PeopleSoftListeningConnector` answers `Status: ACTIVE` | Integration Broker gateway |

Setup, once per environment (create the run control once under PeopleTools > Process Scheduler > Schedule
Process Requests > Add a New Value; the processes need not be saved on it):

```yaml
test:
  environments:
    - name: pum
      url: "http://pscs-pum.butler.edu:8000/ps/signon.html"
      user: PS
      run_control: CLAUDE_TEST                         # default OPATCHBOT
      # checks: [prcs, batch, remotecall, gateway]     # default: all, in this order
      # processes: [SYSAUDIT, AEMINITEST, PTPDBTST]    # default: SQR, App Engine, COBOL
      # batch_timeout_min: 15
      # content_path: EMPLOYEE/SA                      # portal/node in /psc/<site>/<content_path>/c/... URLs
```

```bash
sudo -u oracle vi /home/oracle/.mos/secrets.env   # add PIA_PUM_PASS=<password> ; keep 0600
opatchbot test                                     # lists the environments
opatchbot test pum                                 # PASS/FAIL per step; exit 0 when all pass, 1 otherwise
opatchbot test pum --only gateway,prcs             # just these checks (--only none: sign-in only)
opatchbot test pum --email                         # also email the result
```

The batch check runs real (read-only) processes: SYSAUDIT and AEMINITEST change no data, PTPDBTST only tests the
COBOL database connection. Pages are opened by their `/psc/` address, not through the menus. Use a dedicated
operator id with only the access the tests need, on test/dev systems. The password is never printed or logged,
and no screenshot is taken while it is on screen. The browser identifies as ordinary Chrome.

Each run writes `report.pdf` into `state_dir/test/<name>/<time>/` (newest 20 runs kept): the overall result and a
table of every step, then the screen behind each step (homepage, server list, submitted request, Process Monitor,
Remote Call message, gateway), failures first. `--email` attaches it (reports over 10 MB stay on the server and the
email gives their path).

## What each email means

| subject | meaning | action |
|---|---|---|
| `[opatchbot] <cycle>: fetched` | every expected file verified | copy from the stage folder |
| `[opatchbot] <cycle>: partial` | some items missing or failed; retried daily until the window closes | read the manifest table; usually nothing |
| `[opatchbot] <cycle>: ... (window closed)` | final state for the cycle | handle leftovers by hand |
| `[opatchbot] <cycle>: needs human` | Oracle session expired and unattended re-login was off or failed (e.g. password changed) | fix `secrets.env`, run `opatchbot login` on the server |
| `[opatchbot] <cycle>: no release detected` | scheduled date passed with no advisory | check the security-alerts page / page format |
| `[opatchbot] URGENT Security Alert: <CVE> (<items>)` | Oracle published an out-of-band fix for software in the inventory | read the alert; distribute and apply the `YYYY-MM-OOB` download, or `opatchbot watch` the patch it names |
| `[opatchbot] out-of-band patch: <item> <patch>` | Oracle released a newer bundle between cycles; it is downloaded into `YYYY-MM-OOB` | `opatchbot distribute YYYY-MM-OOB` |
| `[opatchbot] heartbeat` | monthly alive signal | none |

## Inventory and selectors

Edit `inventory:` in `config.yaml`. Each item has an `area`, a `selector`, a `cadence` (`monthly` or
`quarterly`), ARU `product_id` / `release_id` / `platform_id`, and `params`. Discovery notes and the ids
in use are commented in `config.example.yaml`. Selectors:

* `pt_product_dpk` — newest `PEOPLETOOLS-WIN-<ver>...` DPK (always the newest, even if older than the window)
* `pt_mw_dpk` — newest `PT-MW-DPK`
* `app_release_patchset` — newest `PEOPLESOFT RELEASE PATCHSET: <APP> - MMDDYYYY` released inside the window (these ship weekly)
* `app_update_image` — newest `PEOPLESOFT CS UPDATE IMAGE ... - NATIVE OS`. Campus Solutions has no release patchsets (checked under the CS family and all 17 CS component products), so this ~22 GB PUM image is shipped commented out in `config.example.yaml`; enable it only if your CS patching uses the image.
* `db_release_update`, `db_ojvm`, `db_jdk` — newest matching abstract with `search: {patch_type: all}` (RUs are plain patches)
* `opatch` — current OPatch (patch 6880880) for the release prefix and platform

Quarterly items are reported as "not expected" in CSPU months.

## Operations

* Moving the stage folder: stop the timers, move the folder, set `stage_root` in `config.yaml`, start the timers.
  Cycle manifests hold no paths and `downloaded.json` stores them relative to `stage_root` (older absolute entries
  are found in the new location), so nothing else changes. `distributed.json` holds paths on the receiving servers.
* Logs: `state_dir/log/opatchbot.log` (`/opt/app/patch/state/log/opatchbot.log`, rotating). Never contains tokens or passwords.
* If Chromium will not start on the server, run `opatchbot login` on a workstation with the same `secrets.env`
  and copy `session.json` to `/home/oracle/.mos/` (owner oracle, mode 0600); `token`, `monitor` and `run` only need
  that file while the session lasts.
* Token lifetime is 60 minutes; the client refreshes from the saved session when < 10 minutes remain.
* `opatchbot --today YYYY-MM-DD ...` replays a date for testing; `--notify stdout` prints emails instead of sending.
* Re-running `opatchbot run <cycle>` is safe: verified files are skipped, partial downloads resume, and files superseded by a newer pick move to `<item>/superseded/`.
* Nothing is downloaded twice. `state_dir/downloaded.json` records every file opatchbot has downloaded and verified
  (file name + SHA-256, patch, first cycle, date, where the copy is). A later cycle that needs the same file gets a
  hardlink to the copy still on disk (no transfer, no extra space). If that copy has been pruned, moved or deleted,
  the file is not downloaded again: the manifest marks it `downloaded before` with the cycle and date, and the cycle
  still counts as complete. To get such a file back, run `opatchbot run <cycle> --refetch` (or `fetch --refetch`).
  The record is seeded from the existing cycle folders the first time it is needed, and `prune --yes` records every
  verified file before deleting anything. A file whose name or SHA-256 changes is a new file and is downloaded.
* Always run `opatchbot` through `/usr/local/bin/opatchbot` (or with `env -u LD_LIBRARY_PATH`). oracle's profile
  usually puts `$ORACLE_HOME/lib` on `LD_LIBRARY_PATH`; its older libraries (e.g. libexpat) make Python fail with
  `undefined symbol: XML_SetBillionLaughsAttackProtectionMaximumAmplification`. The systemd units unset it too.
* Release detection: `monitor` reads https://www.oracle.com/security-alerts/. When Oracle's web filter answers 403 to a
  plain HTTP request from this server, the page (and any Security Alert page) is loaded in headless Chromium instead,
  the same browser `opatchbot login` uses. If even that fails, it tracks this month's and next month's cycles from Oracle's rule (third
  Tuesday) and detects a release through the patch service instead: a new PeopleTools product DPK for the first
  PeopleTools item in the inventory, released no earlier than `window_before_days` before the scheduled date.
* Exit codes: 0 fetched, 1 partial, 2 needs human (run `opatchbot login`), 3 failed (window closed with gaps), 4 error (transient; retried next day), 5 another run in progress, 6 email relay failed.
* `monitor`, `run`, `fetch`, `add`, `del`, `distribute`, `prune`, `oob`, `watch` and `unwatch` take a lock (`state_dir/opatchbot.lock`), so they never run at the same
  time; a second one exits 5. Session and token files are replaced atomically, so the weekly login cannot
  disturb a running download.
* A 401 from Oracle triggers one forced token refresh from the saved session and a retry before a "needs human" email is sent.
* Follow-on (not built): an Ansible role to deploy this, and a playbook to push a cycle's files to the DB/app hosts.

## Development

```bash
python3.12 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]' && playwright install chromium
pytest -q                                   # unit tests (fixtures captured from live ARU responses)
OPATCHBOT_LIVE=1 OPATCHBOT_SESSION_FILE=/home/oracle/.mos/session.json pytest tests/integration -q
```
