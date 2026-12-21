"""deploy/oop_patch.sh against a fake Oracle home: stand-ins for sqlplus, opatch and runInstaller, real zips."""
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "oop_patch.sh"
SID = "TSTCDB19"

pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("unzip") and shutil.which("pgrep")),
                                reason="needs bash, unzip and pgrep")


def exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def make_zip(path: Path, files: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name, (text, mode) in files.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (mode | stat.S_IFREG) << 16
            z.writestr(info, text)


LSPATCHES_OLD = """34765931;OJVM RELEASE UPDATE: 19.18.0.0.230117 (34765931)
35643107;Database Release Update : 19.21.0.0.231017 (35643107)
33333333;ONE-OFF FIX FOR BUG 33333333
"""
FAKE_SQLPLUS = r"""
q=$(cat)
d=$FAKE_DB
mkdir -p "$d"
st=$(cat "$d/status" 2>/dev/null || echo OPEN)
printf '%s: %s\n' "$ORACLE_HOME" "$(printf '%s' "$q" | grep -v -e '^set ' -e '^whenever' -e '^exit' | tr '\n' ' ')" >> "$d/sql.log"
down() { echo "ORA-01034: ORACLE not available"; exit 1; }
case "$q" in
  *'shutdown immediate'*) [ "$st" = DOWN ] && down; echo DOWN > "$d/status"; echo "ORACLE instance shut down." ;;
  *'shutdown abort'*) echo DOWN > "$d/status"; echo "ORACLE instance shut down." ;;
  *'startup mount'*) if [ -n "${FAKE_FAIL_MOUNT:-}" ]; then echo "ORA-01078: failure in processing system parameters"; exit 0; fi
                     echo MOUNTED > "$d/status"; echo "Database mounted." ;;
  *startup*) echo OPEN > "$d/status"; echo "Database opened." ;;
  *'create restore point'*) echo "$q" | grep -o 'OOP_BEFORE_[0-9]*' > "$d/rp"; echo "Restore point created." ;;
  *'flashback database'*) echo "Flashback complete." ;;
  *'drop restore point'*) rm -f "$d/rp"; echo "Restore point dropped." ;;
  *'alter database open'*) echo OPEN > "$d/status"; echo "Database altered." ;;
  *'v$instance'*) [ "$st" = DOWN ] && down; echo "$st" ;;
  *cdb_registry_sqlpatch*) [ -n "${FAKE_SQLPATCH_MISSING:-}" ] && echo IHDEV ;;
  *pdb_plug_in_violations*) ;;
  *restricted*) printf 'IHDEV READ WRITE NO\nIHTST READ WRITE NO\n' ;;
  *'select log_mode from v$database'*) echo "${FAKE_LOGMODE:-NOARCHIVELOG}" ;;
  *'from v$database'*) echo "TSTCDB19|YES|${FAKE_LOGMODE:-NOARCHIVELOG}|NO" ;;
  *"name='db_recovery_file_dest'"*) echo "${FAKE_FRA-/fra}" ;;
  *'v$recovery_file_dest'*) echo 50 ;;
  *'v$pdbs'*) printf 'IHDEV READ WRITE\nIHTST MOUNTED\n' ;;
  *cdb_objects*) echo "${FAKE_INVALID:-12}" ;;
esac
"""


@pytest.fixture
def env(tmp_path):
    base = tmp_path / "oracle"
    old = base / "product" / "19.3.0.0"
    exe(old / "bin" / "sqlplus", FAKE_SQLPLUS)
    exe(old / "bin" / "oraversion", "echo 19\n")
    exe(old / "bin" / "orabase", f"echo {base}\n")
    exe(old / "bin" / "lsnrctl", 'echo "$ORACLE_HOME $*" >> "$FAKE_DB/lsnr.log"\n')
    exe(old / "bin" / "oracle", "")
    exe(old / "OPatch" / "datapatch", 'echo "datapatch $ORACLE_HOME $ORACLE_SID $*" >> "$FAKE_DB/run.log"\n')
    exe(old / "perl" / "bin" / "perl", 'echo "perl $*" >> "$FAKE_DB/run.log"\n')
    exe(old / "OPatch" / "opatch", f"cat <<'EOF'\n{LSPATCHES_OLD}\nOPatch succeeded.\nEOF\n")
    (old / "rdbms" / "lib").mkdir(parents=True)
    (old / "rdbms" / "lib" / "config.c").write_text(
        '#define SS_DBA_GRP "dba"\n#define SS_OPER_GRP "oper"\n#define SS_BKP_GRP "backupdba"\n'
        '#define SS_DGD_GRP "dgdba"\n#define SS_KMT_GRP "kmdba"\n#define SS_RAC_GRP "racdba"\n')
    gv = old / "inventory" / "globalvariables" / "oracle.server" / "globalvariables.xml"
    gv.parent.mkdir(parents=True)
    gv.write_text('<VARIABLE NAME="oracle_install_db_InstallType" TYPE="String" DESCRIPTION="x" VALUE="EE"/>\n')
    (old / "dg4msql").mkdir()
    (old / "dg4odbc").mkdir()
    (old / "dbs").mkdir()
    (old / "dbs" / f"spfile{SID}.ora").write_text("x")
    (old / "dbs" / f"orapw{SID}").write_text("x")
    (old / "network" / "admin").mkdir(parents=True)
    (old / "network" / "admin" / "listener.ora").write_text(f"SID_LIST_LISTENER=(ORACLE_HOME={old})\n")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bash_profile").write_text(f"export ORACLE_HOME={old}\n")
    (tmp_path / "oratab").write_text(f"# comment\n{SID}:{old}:Y\n")
    (tmp_path / "oraInst.loc").write_text(f"inventory_loc={tmp_path / 'oraInventory'}\ninst_group=oinstall\n")

    patches = tmp_path / "patch" / "Dec26"
    make_zip(patches / "db19-opatch" / "p6880880_190000_Linux-x86-64.zip", {
        "OPatch/version.txt": ("OPATCH_VERSION:12.2.0.1.55\n", 0o644),
        "OPatch/opatch": ("#!/bin/bash\nls \"$ORACLE_HOME/applied\" 2>/dev/null | sed 's/$/;applied/'\n"
                          "echo; echo 'OPatch succeeded.'\n", 0o755)})
    make_zip(patches / "db19-ru" / "p39915792_190000_Linux-x86-64.zip", {
        "39915792/etc/config/inventory.xml":
            ("<patch_description>Database Release Update : 19.33.0.0.261020 (39915792)</patch_description>", 0o644),
        "39915792/README.html": ("ru", 0o644)})
    make_zip(patches / "db19-ojvm" / "p39803650_190000_Linux-x86-64.zip", {
        "39803650/etc/config/inventory.xml": ("<patch_description>OJVM</patch_description>", 0o644)})
    make_zip(patches / "db19-jdk" / "p40192005_190000_Linux-x86-64.zip", {
        "40192005/etc/config/inventory.xml": ("<patch_description>JDK</patch_description>", 0o644)})
    make_zip(patches / "db21-ru" / "p40017330_210000_Linux-x86-64.zip", {"x/y": ("21c", 0o644)})
    base_zip = tmp_path / "download" / "LINUX.X64_193000_db_home.zip"
    make_zip(base_zip, {
        "OPatch/opatch": ("#!/bin/bash\necho old opatch\n", 0o755),
        "runInstaller": ("#!/bin/bash\n"
                         "printf '%s\\n' \"$@\" > \"$PWD/runInstaller.args\"\n"
                         "mkdir -p bin applied && printf '#!/bin/bash\\n' > bin/oracle && chmod +x bin/oracle\n"
                         "for a in \"$@\"; do case $a in */39915792|*/39803650|*/40192005) touch applied/$(basename $a);; esac; done\n"
                         "IFS=,; for a in $(printf '%s\\n' \"$@\" | grep ,); do touch applied/$(basename $a); done\n"
                         "exit ${FAKE_RC:-6}\n", 0o755)})

    pmon = subprocess.Popen([f"ora_pmon_{SID}", "300"], executable="/bin/sleep")
    e = dict(os.environ, HOME=str(home), FAKE_DB=str(tmp_path / "db"), ORACLE_BASE=str(base), ORATAB=str(tmp_path / "oratab"),
             ORAINST=str(tmp_path / "oraInst.loc"), OOP_MIN_HOME_GB="0", OOP_MIN_WORK_GB="0", PATH=os.environ["PATH"])
    e.pop("ORACLE_HOME", None); e.pop("TNS_ADMIN", None)
    yield {"env": e, "old": old, "base": base, "patches": patches, "base_zip": base_zip, "tmp": tmp_path}
    pmon.kill()


def run(env, phase, *extra, **overrides):
    e = dict(env["env"], **overrides)
    args = ["bash", str(SCRIPT), phase, "--sid", SID, "--patches", str(env["patches"]), "--base-zip", str(env["base_zip"]),
            *extra]
    return subprocess.run(args, capture_output=True, text=True, env=e, timeout=120)


def test_check_ready(env):
    r = run(env, "check")
    out = r.stdout
    assert r.returncode == 0, out + r.stderr
    assert f"{SID} runs from {env['old']}" in out and f"{SID} is running" in out
    assert "edition EE" in out and "dba=dba oper=oper backup=backupdba" in out
    assert "33333333;ONE-OFF FIX" in out.split("will NOT be in the new home")[1]       # one-off listed as a warning
    assert "Database Gateways installed into this home (dg4msql)" in out
    assert "noarchivelog: no restore point" in out
    assert "not open read write: IHTST" in out
    assert "invalid objects now, all containers: 12" in out
    assert "listener.ora" in out and ".bash_profile" in out
    assert "Release Update 39915792 (19.33)" in out and "OJVM 39803650" in out and "JDK bundle 40192005" in out
    assert "OPatch 12.2.0.1.55" in out
    assert "40017330" not in out                       # the 21c zip is ignored on a 19c home
    assert f"new home will be {env['base']}/product/19.33.0.0" in out
    assert "READY" in out


def test_check_blocks_without_recovery_area_and_base_zip(env):
    os.remove(env["base_zip"])
    r = run(env, "check", FAKE_FRA="", FAKE_LOGMODE="ARCHIVELOG")
    assert r.returncode == 1
    assert "BLOCK  no fast recovery area" in r.stdout and "BLOCK  base software zip" in r.stdout
    assert "NOT READY: 2 blocking" in r.stdout


def test_check_blocks_unknown_sid(env):
    r = subprocess.run(["bash", str(SCRIPT), "check", "--sid", "NOPE", "--patches", str(env["patches"]),
                        "--base-zip", str(env["base_zip"])], capture_output=True, text=True, env=env["env"])
    assert r.returncode == 1 and "NOPE is not in" in r.stderr


def test_usage(env):
    r = subprocess.run(["bash", str(SCRIPT), "switch"], capture_output=True, text=True, env=env["env"])
    assert r.returncode == 2 and "usage:" in r.stderr


def test_prepare_builds_new_home(env):
    r = run(env, "prepare")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    new = env["base"] / "product" / "19.33.0.0"
    assert (new / "bin" / "oracle").exists()
    assert (new / "OPatch" / "version.txt").read_text().strip().endswith("12.2.0.1.55")   # newest OPatch in place
    assert (new / "OPatch.base" / "opatch").exists()
    args = (new / "runInstaller.args").read_text().split("\n")
    assert args[args.index("-applyRU") + 1].endswith("unzipped/39915792/39915792")
    oneoffs = args[args.index("-applyOneOffs") + 1].split(",")
    assert [Path(p).name for p in oneoffs] == ["39803650", "40192005"]
    assert "oracle.install.option=INSTALL_DB_SWONLY" in args and "oracle.install.db.InstallEdition=EE" in args
    assert f"ORACLE_HOME={new}" in args and "oracle.install.db.OSBACKUPDBA_GROUP=backupdba" in args
    assert "PREPARED" in out and f"{new}/root.sh" in out
    state = (new / ".oop_patch").read_text()
    assert f"old_home={env['old']}" in state and "ru=39915792" in state
    assert list((env["patches"] / "oop-work" / "logs").glob("prepare-*.log"))


def test_prepare_stops_when_installer_fails(env):
    r = run(env, "prepare", FAKE_RC="1")
    assert r.returncode == 1 and "runInstaller failed (exit 1)" in r.stdout + r.stderr
    assert "untouched" in r.stdout + r.stderr


def test_prepare_refuses_existing_home(env):
    assert run(env, "prepare").returncode == 0
    r = run(env, "prepare")
    assert r.returncode == 1
    assert "already" in r.stdout + r.stderr


# ---- switch / rollback / finish ---------------------------------------------------------------

@pytest.fixture
def prepared(env):
    """A prepared new home (as prepare + root.sh leave it) and a listener running from the old home."""
    old, new = env["old"], env["base"] / "product" / "19.33.0.0"
    shutil.copytree(old / "bin", new / "bin")
    exe(new / "bin" / "oradism", "")
    exe(new / "OPatch" / "opatch", "echo '39915792;Database Release Update : 19.33.0.0.261020 (39915792)'\n")
    exe(new / "OPatch" / "datapatch", 'echo "datapatch $ORACLE_HOME $ORACLE_SID $*" >> "$FAKE_DB/run.log"; exit ${FAKE_DATAPATCH_RC:-0}\n')
    exe(new / "perl" / "bin" / "perl", 'echo "perl $*" >> "$FAKE_DB/run.log"\n')
    (new / "dbs").mkdir()
    for p in ("39915792", "39803650"):          # SQL patches; the JDK bundle has none
        (new / "sqlpatch" / p).mkdir(parents=True)
    (new / ".oop_patch").write_text(f"sid={SID}\nold_home={old}\nnew_home={new}\npatches={env['patches']}\n"
                                    "ru=39915792\noneoffs=39803650 40192005 \nprepared=2026-12-21 14:00:00\n")
    env["env"].update(OOP_ROOT_UID=str(os.getuid()), OOP_LISTENERS="LISTENER")
    env["new"] = new
    return env


def phase(env, name, **overrides):
    return subprocess.run(["bash", str(SCRIPT), name, "--sid", SID], capture_output=True, text=True,
                          env=dict(env["env"], **overrides), timeout=60)


def db(env, name):
    p = env["tmp"] / "db" / name
    return p.read_text() if p.exists() else ""


def oratab_home(env):
    return [l for l in (env["tmp"] / "oratab").read_text().splitlines() if l.startswith(SID)][0].split(":")[1]


def test_switch(prepared):
    env, old, new = prepared, prepared["old"], prepared["new"]
    r = phase(env, "switch")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert oratab_home(env) == str(new)
    assert (new / "dbs" / f"spfile{SID}.ora").exists() and (new / "dbs" / f"orapw{SID}").exists()
    lsn = (new / "network" / "admin" / "listener.ora").read_text()
    assert str(new) in lsn and str(old) not in lsn
    sql = db(env, "sql.log").splitlines()
    order = [next(i for i, l in enumerate(sql) if l.startswith(f"{home}: ") and stmt in l)
             for home, stmt in [(old, "shutdown immediate"), (new, "startup mount"), (new, "alter database open")]]
    assert order == sorted(order)
    assert "restore point" not in db(env, "sql.log") and "no restore point" in out
    assert db(env, "lsnr.log").splitlines() == [f"{old} stop LISTENER", f"{new} start LISTENER"]
    run = db(env, "run.log")
    assert f"datapatch {new} {SID} -verbose" in run and "utlrp.sql" in run
    assert "patch 39915792 SUCCESS" in out and "patch 39803650 SUCCESS" in out and "40192005 SUCCESS" not in out
    assert "SWITCHED:" in out and "finish --sid" in out
    state = (new / ".oop_patch").read_text()
    assert "switched=" in state and "restore_point=" not in state and "datapatch_started=" in state
    assert "datapatch from the old home; data kept" in out
    assert list((env["patches"] / "oop-work" / "logs").glob(f"switch-{SID}-*.log"))


def test_switch_needs_root_sh(prepared):
    r = phase(prepared, "switch", OOP_ROOT_UID="99999")
    assert r.returncode == 1 and "root.sh has not been run" in r.stderr
    assert oratab_home(prepared) == str(prepared["old"]) and db(prepared, "sql.log").count("shutdown") == 0


def test_switch_needs_prepared_home(env):
    r = phase(env, "switch")
    assert r.returncode == 1 and "run prepare first" in r.stderr


def test_switch_reports_unpatched_container(prepared):
    r = phase(prepared, "switch", FAKE_SQLPATCH_MISSING="1", FAKE_LOGMODE="ARCHIVELOG")
    assert r.returncode == 1
    assert "PROBLEM patch 39915792 is not SUCCESS in dba_registry_sqlpatch of: IHDEV" in r.stdout
    assert "rollback --sid" in r.stdout and db(prepared, "rp").strip() == "OOP_BEFORE_39915792"


def test_noarchivelog_rollback_runs_datapatch_from_old_home(prepared):
    env, old, new = prepared, prepared["old"], prepared["new"]
    r = phase(env, "switch", FAKE_DATAPATCH_RC="1")
    assert r.returncode == 1 and "datapatch failed" in r.stdout + r.stderr
    r = phase(env, "rollback")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert oratab_home(env) == str(old)
    assert "flashback" not in db(env, "sql.log") and f"{old}: startup alter pluggable database all open" in db(env, "sql.log")
    assert db(env, "run.log").splitlines()[-2:][0] == f"datapatch {old} {SID} -verbose"   # then utlrp from the old home
    assert f"{old}/rdbms/admin" in db(env, "run.log").splitlines()[-1]
    assert db(env, "lsnr.log").splitlines()[-1] == f"{old} start LISTENER"
    state = (new / ".oop_patch").read_text()
    assert "switched=" not in state and "datapatch_started=" not in state and "rolled_back=" in state
    assert "data is kept" in out and "ROLLED BACK" in out and "RMAN" not in out
    r = phase(env, "switch")                     # the prepared home can be switched to again
    assert r.returncode == 0, r.stdout + r.stderr


def test_archivelog_switch_and_flashback_rollback(prepared):
    env, old, new = prepared, prepared["old"], prepared["new"]
    r = phase(env, "switch", FAKE_LOGMODE="ARCHIVELOG")
    assert r.returncode == 0, r.stdout + r.stderr
    sql = db(env, "sql.log").splitlines()
    order = [next(i for i, l in enumerate(sql) if l.startswith(f"{home}: ") and stmt in l)
             for home, stmt in [(new, "startup mount"),
                                (new, "create restore point OOP_BEFORE_39915792 guarantee flashback database"),
                                (new, "alter database open")]]
    assert order == sorted(order)
    assert "restore_point=OOP_BEFORE_39915792" in (new / ".oop_patch").read_text()
    r = phase(env, "rollback", FAKE_LOGMODE="ARCHIVELOG")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    sql = db(env, "sql.log")
    assert f"{old}: flashback database to restore point OOP_BEFORE_39915792" in sql
    assert f"{old}: alter database open resetlogs" in sql and db(env, "rp") == ""
    assert f"datapatch {old}" not in db(env, "run.log")
    assert "Take a new RMAN backup" in out


def test_rollback_without_restore_point(prepared):
    env, old = prepared, prepared["old"]
    r = phase(env, "switch", FAKE_FAIL_MOUNT="1", FAKE_LOGMODE="ARCHIVELOG")
    assert r.returncode == 1 and "startup mount" in r.stdout + r.stderr
    r = phase(env, "rollback", FAKE_LOGMODE="ARCHIVELOG")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "flashback" not in db(env, "sql.log") and f"{old}: startup" in db(env, "sql.log")
    assert f"datapatch {old}" not in db(env, "run.log") and "nothing to roll back" in r.stdout
    assert oratab_home(env) == str(old)


def test_finish(prepared):
    env = prepared
    assert phase(env, "switch", FAKE_LOGMODE="ARCHIVELOG").returncode == 0
    r = phase(env, "finish")
    assert r.returncode == 0, r.stdout + r.stderr
    assert db(env, "rp") == "" and "FINISHED" in r.stdout and "deinstall" in r.stdout
    assert "finished=" in (env["new"] / ".oop_patch").read_text()
    r = phase(env, "rollback")
    assert r.returncode == 1 and "was finished" in r.stderr


def test_rollback_needs_switch(prepared):
    r = phase(prepared, "rollback")
    assert r.returncode == 1 and "has not been switched" in r.stderr


def test_check_warns_shared_home(env):
    with open(env["tmp"] / "oratab", "a") as f:
        f.write(f"OTHERDB:{env['old']}:N\n")
    assert "use this home too: OTHERDB" in run(env, "check").stdout
