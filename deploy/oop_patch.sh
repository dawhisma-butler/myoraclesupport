#!/bin/bash
# =============================================================================
# oop_patch.sh - out-of-place patching of an Oracle Database home (19c, 21c)
#
# Runs on the database server as the home's owner (oracle). opatchbot will copy
# it there and run its phases over ssh; until then a DBA runs them by hand.
#
#   oop_patch.sh check    --sid SID --patches DIR --base-zip ZIP [--new-home DIR]
#   oop_patch.sh prepare  --sid SID --patches DIR --base-zip ZIP [--new-home DIR]
#   oop_patch.sh switch   --sid SID
#   oop_patch.sh rollback --sid SID
#   oop_patch.sh finish   --sid SID
#
# check    reads only: the database, its home, the listener, the recovery area,
#          the staged patches and disk space. Exit 0 = ready, 1 = a blocking
#          problem (listed as BLOCK), 2 = wrong usage.
# prepare  no outage: builds a new, patched home beside the current one from the
#          base software (--base-zip), the newest OPatch, the Release Update
#          (-applyRU) and OJVM, JDK and any one-off patches (-applyOneOffs).
#          It stops before root.sh, which must be run once as root.
# switch   THE OUTAGE: stops the listener(s) and the database in the current
#          home, copies the spfile, password file and network files (with the
#          home path changed) to the new home, updates oratab, starts the
#          listener(s) and the database from the new home, creates a guaranteed
#          restore point while mounted (ARCHIVELOG databases only; Oracle does
#          not allow one in NOARCHIVELOG), opens all PDBs, runs datapatch and
#          utlrp, then checks every container. The old home is not changed.
# rollback goes back after a switch: stops the database in the new home, puts
#          oratab back and starts it from the old home. ARCHIVELOG: flashback to
#          the restore point and open resetlogs (every change since the switch
#          is lost). NOARCHIVELOG: datapatch from the old home removes the new
#          patches' SQL changes; data is kept.
# finish   accepts the patch: drops the restore point, if any (its flashback
#          logs fill the recovery area otherwise). The old home is kept.
#
# --patches is the cycle folder opatchbot distributed, e.g. /opt/data/patch/Dec26,
# with one sub-folder per item: <x>-opatch, <x>-ru, <x>-ojvm, <x>-jdk, and any
# other folder holding one-off patches. Only zips for this home's release
# (p<number>_190000_... for 19c) are used.
#
# --new-home defaults to $ORACLE_BASE/product/<RU version>, e.g. 19.33.0.0, next
# to the current home. Logs go to <patches>/oop-work/logs/.
# =============================================================================
set -u
umask 022

PROG=$(basename "$0")
BLOCKS=0
WARNS=0

say()   { printf '%s\n' "$*"; }
ok()    { printf '  ok     %s\n' "$*"; }
warn()  { printf '  WARN   %s\n' "$*"; WARNS=$((WARNS + 1)); }
block() { printf '  BLOCK  %s\n' "$*"; BLOCKS=$((BLOCKS + 1)); }
die()   { printf '%s: %s\n' "$PROG" "$*" >&2; exit 1; }
usage() {
  cat >&2 <<EOF
usage: $PROG check    --sid SID --patches DIR --base-zip ZIP [--new-home DIR] [--edition EE|SE2]
       $PROG prepare  --sid SID --patches DIR --base-zip ZIP [--new-home DIR] [--edition EE|SE2]
       $PROG switch   --sid SID
       $PROG rollback --sid SID
       $PROG finish   --sid SID
EOF
  exit 2
}

# -- arguments -----------------------------------------------------------------
PHASE=${1:-}
[ -n "$PHASE" ] || usage
shift
SID="" PATCHES="" BASE_ZIP="" NEW_HOME="" EDITION=""
while [ $# -gt 0 ]; do
  case "$1" in
    --sid) SID=${2:-}; shift 2 ;;
    --patches) PATCHES=${2%/}; shift 2 ;;
    --base-zip) BASE_ZIP=${2:-}; shift 2 ;;
    --new-home) NEW_HOME=${2%/}; shift 2 ;;
    --edition) EDITION=${2:-}; shift 2 ;;
    -h|--help) usage ;;
    *) printf '%s: unknown argument %s\n' "$PROG" "$1" >&2; usage ;;
  esac
done
case "$PHASE" in
  check|prepare) [ -n "$SID" ] && [ -n "$PATCHES" ] && [ -n "$BASE_ZIP" ] || usage ;;
  switch|rollback|finish) [ -n "$SID" ] || usage ;;
  *) usage ;;
esac
[ "$(id -u)" -ne 0 ] || die "run as the Oracle home owner (oracle), not root"

ORATAB=${ORATAB:-/etc/oratab}
ORAINST=${ORAINST:-/etc/oraInst.loc}
MIN_HOME_GB=${OOP_MIN_HOME_GB:-20}   # free space needed for the new home
MIN_WORK_GB=${OOP_MIN_WORK_GB:-15}   # free space needed for the unzipped patches

# -- helpers -------------------------------------------------------------------
# Patch number from a zip name: p39915792_190000_Linux-x86-64.zip -> 39915792
patch_no() { basename "$1" | sed -n 's/^p\([0-9][0-9]*\)_.*/\1/p'; }

# Zips for this release in one item folder (none, one or several)
zips_in() { ls "$1"/p*_"${REL_CODE}"_*.zip 2>/dev/null; }

# Run SQL as sysdba against $SID with $SQL_HOME (default: the current home); prints rows only.
sql() {
  local h=${SQL_HOME:-$OLD_HOME}
  ORACLE_HOME=$h ORACLE_SID=$SID "$h/bin/sqlplus" -s -L / as sysdba <<EOF
set heading off feedback off pagesize 0 linesize 400 trimspool on verify off echo off
whenever sqlerror exit 1
$1
exit
EOF
}

# Run statements as sysdba with a given home, showing their output; fails on any ORA-/SP2- error.
sysdba() {
  ORACLE_HOME=$1 ORACLE_SID=$SID "$1/bin/sqlplus" -s -L / as sysdba 2>&1 <<EOF
whenever sqlerror exit 1
$2
exit
EOF
}
act() {
  local h=$1 out rc
  out=$(sysdba "$h" "$2")
  rc=$?
  printf '%s\n' "$out" | grep -v '^ *$' | sed 's/^/    /'
  [ $rc -eq 0 ] || return 1
  printf '%s\n' "$out" | grep -qE '(ORA|SP2)-[0-9]' && return 1
  return 0
}

# OPEN, MOUNTED or STARTED; empty when the instance is down
db_status() { SQL_HOME=$1 sql "select status from v\$instance;" 2>/dev/null | grep -E '^(OPEN|MOUNTED|STARTED)$' | head -1; }

# Listeners running from a home (OOP_LISTENERS=A,B overrides, e.g. when one is down)
listeners_of() {
  if [ -n "${OOP_LISTENERS:-}" ]; then printf '%s\n' "$OOP_LISTENERS" | tr ',' ' '; return; fi
  ps -eo args | awk -v h="$1/bin/tnslsnr" '$1 == h {print $2}' | sort -u | xargs
}
lsnr() { ORACLE_HOME=$1 TNS_ADMIN=${TNS_ADMIN:-$1/network/admin} "$1/bin/lsnrctl" "$2" "$3" | sed 's/^/    /'; }

# root.sh makes bin/oradism owned by root
root_done() { [ "$(ls -ln "$1/bin/oradism" 2>/dev/null | awk '{print $3}')" = "${OOP_ROOT_UID:-0}" ]; }

# Change this SID's home in oratab (keeps the file's owner and mode)
set_oratab() {
  local tmp="$LOGS/oratab.new.$$"
  awk -F: -v OFS=: -v s="$SID" -v from="$1" -v to="$2" '$1 == s && $2 == from {$2 = to} {print}' "$ORATAB" > "$tmp" \
    && cat "$tmp" > "$ORATAB" && rm -f "$tmp"
}

# Read a value from the state file a prepared home carries (.oop_patch)
state_get() { sed -n "s/^$1=//p" "$STATE" | tail -1 | sed 's/ *$//'; }

set_work() { WORK="$PATCHES/oop-work"; LOGS="$WORK/logs"; }

start_log() {
  mkdir -p "$LOGS" || die "cannot create $LOGS"
  LOG="$LOGS/$1-$SID-$(date +%Y%m%d-%H%M%S).log"
  exec > >(tee -a "$LOG") 2>&1
}

step() { say ""; say "== $(date '+%H:%M:%S') $*"; }

# Free space in GB on the file system holding a path (its nearest existing parent)
free_gb() {
  local p=$1
  while [ ! -e "$p" ]; do p=$(dirname "$p"); done
  df -Pk "$p" | awk 'NR==2 {printf "%d", $4/1048576}'
}

# The version a Release Update brings, from the description inside its zip
ru_version() {
  unzip -p "$1" '*/etc/config/inventory.xml' 2>/dev/null \
    | sed -n 's/.*Release Update[^0-9]*\([0-9][0-9]*\.[0-9][0-9]*\)\.[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*.*/\1/p' | head -1
}

# -- facts: the database and its home -------------------------------------------
facts() {
  OLD_HOME=$(awk -F: -v s="$SID" '$1 == s {print $2}' "$ORATAB" 2>/dev/null | head -1)
  [ -n "$OLD_HOME" ] || die "$SID is not in $ORATAB"
  [ -x "$OLD_HOME/bin/sqlplus" ] || die "$OLD_HOME (from $ORATAB) has no bin/sqlplus"
  ORACLE_BASE=${ORACLE_BASE:-$(ORACLE_HOME=$OLD_HOME "$OLD_HOME/bin/orabase" 2>/dev/null)}
  [ -n "$ORACLE_BASE" ] || die "cannot tell ORACLE_BASE; set it in the environment"
  MAJOR=$(ORACLE_HOME=$OLD_HOME "$OLD_HOME/bin/oraversion" -majorVersion 2>/dev/null)
  [ -n "$MAJOR" ] || die "cannot read the release of $OLD_HOME (bin/oraversion)"
  REL_CODE="${MAJOR}0000"   # zip names: _190000_ for 19c, _210000_ for 21c
  INVENTORY=$(sed -n 's/^inventory_loc=//p' "$ORAINST" 2>/dev/null)
  INST_GROUP=$(sed -n 's/^inst_group=//p' "$ORAINST" 2>/dev/null)
  set_work
}

# OS groups the current home was linked with (the new home must use the same)
groups_of_home() {
  local c="$OLD_HOME/rdbms/lib/config.c"
  G_DBA=$(sed -n 's/.*SS_DBA_GRP *"\([^"]*\)".*/\1/p' "$c" 2>/dev/null)
  G_OPER=$(sed -n 's/.*SS_OPER_GRP *"\([^"]*\)".*/\1/p' "$c" 2>/dev/null)
  G_BKP=$(sed -n 's/.*SS_BKP_GRP *"\([^"]*\)".*/\1/p' "$c" 2>/dev/null)
  G_DGD=$(sed -n 's/.*SS_DGD_GRP *"\([^"]*\)".*/\1/p' "$c" 2>/dev/null)
  G_KMT=$(sed -n 's/.*SS_KMT_GRP *"\([^"]*\)".*/\1/p' "$c" 2>/dev/null)
  G_RAC=$(sed -n 's/.*SS_RAC_GRP *"\([^"]*\)".*/\1/p' "$c" 2>/dev/null)
}

# Installed edition of the current home: EE or SE2
edition_of_home() {
  [ -n "$EDITION" ] && return
  EDITION=$(grep -h 'oracle_install_db_InstallType' "$OLD_HOME"/inventory/globalvariables/*/globalvariables.xml 2>/dev/null \
            | sed -n 's/.*VALUE="\([^"]*\)".*/\1/p' | head -1)
}

# -- facts: the staged patches -------------------------------------------------
# Sets OPATCH_ZIP, RU_ZIP, ONEOFF_ZIPS (space separated: OJVM, JDK, others)
staged() {
  OPATCH_ZIP="" RU_ZIP="" OJVM_ZIP="" JDK_ZIP="" OTHER_ZIPS=""
  local d z n
  for d in "$PATCHES"/*/; do
    d=${d%/}
    [ "$(basename "$d")" = "oop-work" ] && continue
    n=$(zips_in "$d" | wc -l | tr -d ' ')
    [ "$n" -gt 0 ] || continue
    case "$(basename "$d")" in
      *-opatch) OPATCH_ZIP=$(zips_in "$d" | tail -1) ;;
      *-ru)     RU_ZIP=$(zips_in "$d" | tail -1) ;;
      *-ojvm)   OJVM_ZIP=$(zips_in "$d" | tail -1) ;;
      *-jdk)    JDK_ZIP=$(zips_in "$d" | tail -1) ;;
      *)        for z in $(zips_in "$d"); do OTHER_ZIPS="$OTHER_ZIPS $z"; done ;;
    esac
  done
  ONEOFF_ZIPS=$(echo "$OJVM_ZIP $JDK_ZIP $OTHER_ZIPS" | xargs)
}

# =============================================================================
# check
# =============================================================================
check() {
  say "Out-of-place patch check for $SID on $(hostname) - $(date '+%Y-%m-%d %H:%M')"
  say ""
  say "Current home"
  ok "$SID runs from $OLD_HOME (release $MAJOR, ORACLE_BASE $ORACLE_BASE)"
  if pgrep -f "ora_pmon_${SID}( |\$)" >/dev/null 2>&1; then ok "$SID is running"; else block "$SID is not running (ora_pmon_$SID not found)"; fi
  local others
  others=$(awk -F: -v s="$SID" -v h="$OLD_HOME" '$1 !~ /^#/ && $1 != s && $2 == h {print $1}' "$ORATAB" | xargs)
  [ -z "$others" ] || warn "other databases in $ORATAB use this home too: $others (switch each one; remove the old home only when none is left)"

  groups_of_home
  [ -n "$G_DBA" ] && ok "OS groups: dba=$G_DBA oper=${G_OPER:-none} backup=${G_BKP:-none} dg=${G_DGD:-none} km=${G_KMT:-none} rac=${G_RAC:-none}" \
                  || block "cannot read the OS groups from $OLD_HOME/rdbms/lib/config.c"
  edition_of_home
  case "$EDITION" in
    EE|SE2) ok "edition $EDITION" ;;
    "") block "cannot tell the edition (EE or SE2) of $OLD_HOME; give --edition EE or --edition SE2" ;;
    *) warn "edition is '$EDITION'; the installer expects EE or SE2 (give --edition)" ;;
  esac
  [ -n "$INVENTORY" ] && [ -n "$INST_GROUP" ] && ok "central inventory $INVENTORY (group $INST_GROUP)" \
                      || block "cannot read inventory_loc/inst_group from $ORAINST"

  local current
  current=$(ORACLE_HOME=$OLD_HOME "$OLD_HOME/OPatch/opatch" lspatches 2>&1)
  say ""
  say "Patches in the current home (opatch lspatches)"
  printf '%s\n' "$current" | grep -E '^[0-9]+;' | sed 's/^/         /'
  printf '%s\n' "$current" | grep -qi "no interim patches" && say "         none: base release"
  local oneoffs
  oneoffs=$(printf '%s\n' "$current" | grep -E '^[0-9]+;' \
            | grep -viE 'Database Release Update|OJVM RELEASE UPDATE|JDK BUNDLE PATCH|OCW RELEASE UPDATE|Release Update Revision' || true)
  if [ -n "$oneoffs" ]; then
    warn "one-off patches above that are not part of an RU/OJVM/JDK will NOT be in the new home unless staged in a folder of their own under $PATCHES:"
    printf '%s\n' "$oneoffs" | sed 's/^/           /'
  else
    ok "no one-off patches to carry over"
  fi

  # Database Gateways (separate installer) leave a dg4<name> folder per gateway in the home
  local extra
  extra=$(cd "$OLD_HOME" && ls -d dg4* 2>/dev/null | grep -v '^dg4odbc$' | xargs)
  if [ -n "$extra" ]; then
    warn "Database Gateways installed into this home ($extra); the base software does not include them, so install them into the new home too before the switch (not automated yet)"
  else
    ok "no Database Gateways installed in this home"
  fi

  say ""
  say "Database"
  local db
  if db=$(sql "select name||'|'||cdb||'|'||log_mode||'|'||flashback_on from v\$database;" 2>&1); then
    db=$(printf '%s\n' "$db" | grep '|' | head -1)
    local name cdb logm fb
    IFS='|' read -r name cdb logm fb <<EOF
$db
EOF
    ok "$name: cdb=$cdb, $logm, flashback $fb"
    local fra fra_free
    fra=$(sql "select value from v\$parameter where name='db_recovery_file_dest';" | xargs)
    if [ "$logm" = "NOARCHIVELOG" ]; then
      ok "noarchivelog: no restore point (Oracle allows none); rollback runs datapatch from the old home and keeps the data"
    elif [ -z "$fra" ]; then
      block "no fast recovery area (db_recovery_file_dest is empty); the guaranteed restore point needs one: alter system set db_recovery_file_dest_size=20G; alter system set db_recovery_file_dest='<dir>';"
    else
      fra_free=$(sql "select round((space_limit - space_used + space_reclaimable)/1073741824) from v\$recovery_file_dest;" | xargs)
      if [ "${fra_free:-0}" -ge 10 ] 2>/dev/null; then ok "recovery area $fra, ${fra_free} GB free"
      else warn "recovery area $fra has only ${fra_free:-?} GB free; flashback logs for the restore point need room (10 GB or more advised)"; fi
    fi
    [ "$logm" = "ARCHIVELOG" ] && ok "archivelog: switch creates a guaranteed restore point; rollback flashes back to it"
    local pdbs closed
    pdbs=$(sql "select name||' '||open_mode from v\$pdbs where name <> 'PDB\$SEED' order by name;")
    ok "PDBs: $(printf '%s' "$pdbs" | tr '\n' ',' | sed 's/,$//; s/,/, /g')"
    closed=$(printf '%s\n' "$pdbs" | grep -v 'READ WRITE' | awk 'NF {print $1}' | xargs)
    [ -z "$closed" ] || warn "not open read write: $closed (datapatch patches open PDBs only; handle these by hand)"
    local invalid
    invalid=$(sql "select count(*) from cdb_objects where status <> 'VALID';" | xargs)
    ok "invalid objects now, all containers: $invalid (compared after patching)"
  else
    block "cannot connect as sysdba: $(printf '%s' "$db" | tr '\n' ' ' | cut -c1-200)"
  fi

  say ""
  say "Listener and files that name the current home"
  local lsn
  lsn=$(listeners_of "$OLD_HOME")
  [ -n "$lsn" ] && ok "listener(s) running from this home: $lsn" || warn "no listener runs from $OLD_HOME"
  local tns=${TNS_ADMIN:-$OLD_HOME/network/admin}
  ok "network files in $tns: $(ls "$tns" 2>/dev/null | grep -E '\.ora$' | xargs)"
  [ -f "$OLD_HOME/dbs/spfile$SID.ora" ] && ok "spfile $OLD_HOME/dbs/spfile$SID.ora" \
    || warn "no spfile$SID.ora in $OLD_HOME/dbs (pfile or ASM?); it must be reachable from the new home"
  [ -f "$OLD_HOME/dbs/orapw$SID" ] && ok "password file $OLD_HOME/dbs/orapw$SID" || warn "no orapw$SID in $OLD_HOME/dbs"
  local refs f
  refs=""
  for f in "$tns"/*.ora "$HOME/.bash_profile" "$HOME/.bashrc" "$HOME/.profile"; do
    [ -f "$f" ] && grep -q "$OLD_HOME" "$f" 2>/dev/null && refs="$refs $f"
  done
  crontab -l 2>/dev/null | grep -q "$OLD_HOME" && refs="$refs crontab"
  if [ -n "$refs" ]; then
    warn "these name $OLD_HOME and will need the new home after the switch:$refs"
  else
    ok "no profile, crontab or network file names $OLD_HOME"
  fi
  [ -w "$ORATAB" ] && ok "$ORATAB is writable by $(id -un)" || warn "$ORATAB is not writable by $(id -un); the switch will print the line to change"

  say ""
  say "Staged patches in $PATCHES (release $MAJOR: *_${REL_CODE}_*.zip)"
  [ -d "$PATCHES" ] || { block "$PATCHES does not exist"; say ""; say "NOT READY."; return 1; }
  staged
  [ -n "$OPATCH_ZIP" ] && ok "OPatch $(unzip -p "$OPATCH_ZIP" OPatch/version.txt 2>/dev/null | sed 's/.*://' | xargs) in $(basename "$OPATCH_ZIP")" \
                       || block "no OPatch zip (folder *-opatch)"
  if [ -n "$RU_ZIP" ]; then
    RU_VER=$(ru_version "$RU_ZIP")
    ok "Release Update $(patch_no "$RU_ZIP")${RU_VER:+ ($MAJOR.${RU_VER#*.})}"
  else
    block "no Release Update zip (folder *-ru)"
  fi
  [ -n "$OJVM_ZIP" ] && ok "OJVM $(patch_no "$OJVM_ZIP")" || warn "no OJVM zip (folder *-ojvm); the new home will not have it"
  [ -n "$JDK_ZIP" ] && ok "JDK bundle $(patch_no "$JDK_ZIP")" || warn "no JDK bundle zip (folder *-jdk)"
  for f in $OTHER_ZIPS; do ok "one-off $(patch_no "$f") ($(basename "$(dirname "$f")"))"; done
  for f in $OPATCH_ZIP $RU_ZIP $ONEOFF_ZIPS; do
    unzip -tqq "$f" >/dev/null 2>&1 || block "$(basename "$f") is damaged (unzip -t failed)"
  done
  [ -f "$BASE_ZIP" ] && ok "base software $BASE_ZIP ($(du -h "$BASE_ZIP" | cut -f1))" || block "base software zip $BASE_ZIP not found"

  say ""
  say "New home"
  if [ -z "$NEW_HOME" ]; then
    [ -n "${RU_VER:-}" ] && NEW_HOME="$ORACLE_BASE/product/${MAJOR}.${RU_VER#*.}.0.0"
  fi
  if [ -z "$NEW_HOME" ]; then
    block "cannot tell the RU version to name the new home; give --new-home"
  elif [ "$NEW_HOME" = "$OLD_HOME" ]; then
    block "the new home is the current home ($NEW_HOME)"
  elif [ -e "$NEW_HOME" ] && [ -n "$(ls -A "$NEW_HOME" 2>/dev/null)" ]; then
    if [ -x "$NEW_HOME/bin/oracle" ]; then warn "$NEW_HOME already exists with software in it (prepared earlier?)"
    else block "$NEW_HOME exists and is not empty"; fi
  else
    ok "new home will be $NEW_HOME"
  fi
  local g
  g=$(free_gb "${NEW_HOME:-$ORACLE_BASE}")
  [ "$g" -ge "$MIN_HOME_GB" ] && ok "${g} GB free for the new home" || block "only ${g} GB free for the new home ($MIN_HOME_GB GB needed)"
  g=$(free_gb "$PATCHES")
  [ "$g" -ge "$MIN_WORK_GB" ] && ok "${g} GB free for unzipped patches in $WORK" || block "only ${g} GB free in $PATCHES for unzipped patches ($MIN_WORK_GB GB needed)"

  say ""
  if [ "$BLOCKS" -gt 0 ]; then
    say "NOT READY: $BLOCKS blocking problem(s), $WARNS warning(s)."
    return 1
  fi
  say "READY: $WARNS warning(s). Next: $PROG prepare (no outage)."
  return 0
}

# =============================================================================
# prepare
# =============================================================================
prepare() {
  check || die "check found blocking problems; nothing was changed"
  [ -n "$NEW_HOME" ] || die "no new home"
  if [ -x "$NEW_HOME/bin/oracle" ]; then
    die "$NEW_HOME already has software; remove it (rm -rf as $(id -un)) to prepare again"
  fi
  mkdir -p "$LOGS" || die "cannot create $LOGS"
  local log="$LOGS/prepare-$(date +%Y%m%d-%H%M%S).log"
  say ""
  say "Preparing $NEW_HOME (log: $log)"
  exec > >(tee -a "$log") 2>&1

  # 1. unzip the patches (each zip into its own folder; a zip may hold several patches)
  local unz="$WORK/unzipped" z dir
  mkdir -p "$unz"
  RU_DIRS="" ONEOFF_DIRS=""
  for z in $RU_ZIP $ONEOFF_ZIPS; do
    dir="$unz/$(patch_no "$z")"
    if [ ! -d "$dir" ]; then
      say "  unzip $(basename "$z")"
      mkdir -p "$dir.tmp" && unzip -q -o "$z" -d "$dir.tmp" && mv "$dir.tmp" "$dir" || die "unzip of $z failed"
    fi
    # patch folders are the ones with etc/config/inventory.xml; an RU has one, a combo several
    local found
    found=$(find "$dir" -maxdepth 5 -path '*/etc/config/inventory.xml' 2>/dev/null | sed 's#/etc/config/inventory.xml$##' | sort)
    [ -n "$found" ] || die "no patch folder (etc/config/inventory.xml) inside $(basename "$z")"
    if [ "$z" = "$RU_ZIP" ]; then
      [ "$(printf '%s\n' "$found" | wc -l | tr -d ' ')" -eq 1 ] || die "the Release Update zip holds several patches; expected one:
$found"
      RU_DIRS=$found
    else
      ONEOFF_DIRS="$ONEOFF_DIRS $(printf '%s ' $found)"
    fi
  done
  ONEOFF_DIRS=$(echo $ONEOFF_DIRS | tr ' ' ',')

  # 2. base software into the new home
  say "  unzip base software into $NEW_HOME"
  mkdir -p "$NEW_HOME" || die "cannot create $NEW_HOME"
  unzip -q -o "$BASE_ZIP" -d "$NEW_HOME" || die "unzip of $BASE_ZIP failed"

  # 3. newest OPatch (the installer uses it to apply the RU)
  say "  replace OPatch with $(basename "$OPATCH_ZIP")"
  mv "$NEW_HOME/OPatch" "$NEW_HOME/OPatch.base" && unzip -q -o "$OPATCH_ZIP" -d "$NEW_HOME" || die "OPatch replacement failed"

  # 4. install the software, applying the RU and the one-offs first
  groups_of_home
  local args="-silent -ignorePrereqFailure -waitforcompletion -applyRU $RU_DIRS"
  [ -n "$ONEOFF_DIRS" ] && args="$args -applyOneOffs $ONEOFF_DIRS"
  local rsp="oracle.install.option=INSTALL_DB_SWONLY UNIX_GROUP_NAME=$INST_GROUP INVENTORY_LOCATION=$INVENTORY"
  rsp="$rsp ORACLE_HOME=$NEW_HOME ORACLE_BASE=$ORACLE_BASE oracle.install.db.InstallEdition=$EDITION"
  rsp="$rsp oracle.install.db.OSDBA_GROUP=$G_DBA oracle.install.db.OSOPER_GROUP=${G_OPER:-$G_DBA}"
  rsp="$rsp oracle.install.db.OSBACKUPDBA_GROUP=${G_BKP:-$G_DBA} oracle.install.db.OSDGDBA_GROUP=${G_DGD:-$G_DBA}"
  rsp="$rsp oracle.install.db.OSKMDBA_GROUP=${G_KMT:-$G_DBA} oracle.install.db.OSRACDBA_GROUP=${G_RAC:-$G_DBA}"
  # The 19.3 installer does not know Oracle Linux 8 or later; this is Oracle's documented workaround.
  if [ "$MAJOR" = "19" ] && grep -qE '^VERSION_ID="?(8|9)' /etc/os-release 2>/dev/null; then
    export CV_ASSUME_DISTID=OEL7.8
  fi
  say "  runInstaller $args"
  say "               $rsp"
  ( cd "$NEW_HOME" && unset ORACLE_HOME ORACLE_SID TNS_ADMIN && ./runInstaller $args $rsp )
  local rc=$?
  # 0 = success; 6 = success with ignored prerequisite failures
  if [ $rc -ne 0 ] && [ $rc -ne 6 ]; then
    die "runInstaller failed (exit $rc); see $log and $INVENTORY/logs/. $OLD_HOME and $SID are untouched."
  fi

  # 5. what the new home has
  say ""
  say "Patches in the new home:"
  ORACLE_HOME=$NEW_HOME "$NEW_HOME/OPatch/opatch" lspatches | sed 's/^/  /'
  cat > "$NEW_HOME/.oop_patch" <<EOF
sid=$SID
old_home=$OLD_HOME
new_home=$NEW_HOME
patches=$PATCHES
ru=$(patch_no "$RU_ZIP")
oneoffs=$(for z in $ONEOFF_ZIPS; do printf '%s ' "$(patch_no "$z")"; done)
prepared=$(date '+%Y-%m-%d %H:%M:%S')
EOF
  say ""
  say "PREPARED. $SID still runs from $OLD_HOME; nothing has been stopped."
  say "Next, as root on $(hostname) (once):"
  say "  $NEW_HOME/root.sh"
  say "Then the outage, when you are ready:"
  say "  $0 switch --sid $SID"
}

# =============================================================================
# switch (the outage)
# =============================================================================
switch() {
  # the prepared home for this SID and its current home
  local f
  STATE=""
  for f in "$ORACLE_BASE"/product/*/.oop_patch; do
    [ -f "$f" ] && grep -qx "sid=$SID" "$f" && grep -qx "old_home=$OLD_HOME" "$f" && ! grep -q '^switched=' "$f" && STATE=$f
  done
  [ -n "$STATE" ] || die "no prepared home for $SID from $OLD_HOME under $ORACLE_BASE/product (run prepare first)"
  NEW_HOME=$(dirname "$STATE")
  PATCHES=$(state_get patches); set_work
  local ru rp sqlpatches p
  ru=$(state_get ru)
  rp="OOP_BEFORE_$ru"
  [ -x "$NEW_HOME/bin/oracle" ] || die "$NEW_HOME has no bin/oracle; prepare it again"
  root_done "$NEW_HOME" || die "root.sh has not been run for $NEW_HOME. As root on $(hostname): $NEW_HOME/root.sh"
  [ -w "$ORATAB" ] || die "$ORATAB is not writable by $(id -un)"
  [ "$(db_status "$OLD_HOME")" = "OPEN" ] || die "$SID is not open from $OLD_HOME; nothing was changed"
  # SQL patches datapatch must apply: those the new home holds SQL for
  sqlpatches=""
  for p in $ru $(state_get oneoffs); do [ -d "$NEW_HOME/sqlpatch/$p" ] && sqlpatches="$sqlpatches $p"; done

  start_log switch
  say "Switching $SID from $OLD_HOME to $NEW_HOME on $(hostname) (log: $LOG)"
  local invalid_before lsn l logm
  invalid_before=$(sql "select count(*) from cdb_objects where status <> 'VALID';" | xargs)
  logm=$(sql "select log_mode from v\$database;" | xargs)
  [ "$logm" = "ARCHIVELOG" ] || rp=""
  lsn=$(listeners_of "$OLD_HOME")
  say "  invalid objects before: $invalid_before; listener(s): ${lsn:-none}; SQL patches:${sqlpatches:- none}"
  if [ -n "$rp" ]; then say "  $logm: guaranteed restore point $rp before datapatch"
  else say "  $logm: no restore point; rollback would run datapatch from $OLD_HOME (data kept)"; fi

  step "OUTAGE STARTS: stop listener(s) and $SID in $OLD_HOME"
  for l in $lsn; do lsnr "$OLD_HOME" stop "$l"; done
  act "$OLD_HOME" "shutdown immediate" || die "shutdown failed. $SID is still in $OLD_HOME; start the listener(s) again with lsnrctl start"

  step "copy configuration to $NEW_HOME"
  for f in "spfile$SID.ora" "init$SID.ora" "orapw$SID"; do
    [ -f "$OLD_HOME/dbs/$f" ] && cp -p "$OLD_HOME/dbs/$f" "$NEW_HOME/dbs/$f" && say "    dbs/$f"
  done
  if [ -n "${TNS_ADMIN:-}" ]; then
    say "    TNS_ADMIN=$TNS_ADMIN is outside the home: network files not copied"
  else
    local esc
    esc=$(printf '%s' "$OLD_HOME" | sed 's/[.[\*^$#]/\\&/g')
    mkdir -p "$NEW_HOME/network/admin"
    for f in "$OLD_HOME"/network/admin/*.ora; do
      [ -f "$f" ] || continue
      sed "s#$esc#$NEW_HOME#g" "$f" > "$NEW_HOME/network/admin/$(basename "$f")" && say "    network/admin/$(basename "$f") (home path changed)"
    done
  fi
  cp -p "$ORATAB" "$LOGS/oratab.before-switch"
  set_oratab "$OLD_HOME" "$NEW_HOME" || die "cannot update $ORATAB; $SID is down. To go back: $0 rollback --sid $SID"
  printf 'switched=%s\ninvalid_before=%s\nlisteners=%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$invalid_before" "$lsn" >> "$STATE"
  say "    $ORATAB: $SID:$NEW_HOME"

  local back="To go back to $OLD_HOME: $0 rollback --sid $SID"
  step "start listener(s) and $SID (mount) from $NEW_HOME"
  for l in $lsn; do lsnr "$NEW_HOME" start "$l"; done
  act "$NEW_HOME" "startup mount" || die "startup mount from $NEW_HOME failed. $back"
  if [ -n "$rp" ]; then
    step "guaranteed restore point $rp"
    act "$NEW_HOME" "create restore point $rp guarantee flashback database;" || die "cannot create the restore point. $back"
    printf 'restore_point=%s\n' "$rp" >> "$STATE"
  fi
  step "open $SID and all PDBs"
  act "$NEW_HOME" "alter database open;
alter pluggable database all open;" || die "open failed. $back"

  step "datapatch"
  printf 'datapatch_started=%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" >> "$STATE"
  ( export ORACLE_HOME=$NEW_HOME ORACLE_SID=$SID; cd "$NEW_HOME/OPatch" && ./datapatch -verbose ) \
    || die "datapatch failed (logs: $ORACLE_BASE/cfgtoollogs/sqlpatch). $SID is open from $NEW_HOME. Fix and run datapatch again, or: $0 rollback --sid $SID"
  step "recompile invalid objects (utlrp, all containers)"
  ( export ORACLE_HOME=$NEW_HOME ORACLE_SID=$SID
    "$NEW_HOME/perl/bin/perl" "$NEW_HOME/rdbms/admin/catcon.pl" -n 1 -d "$NEW_HOME/rdbms/admin" -l "$LOGS" -b utlrp utlrp.sql ) \
    || warn "utlrp reported errors (logs: $LOGS/utlrp*)"

  step "verify"
  SQL_HOME=$NEW_HOME
  local problems=0 pdbs bad missing viol invalid_after
  pdbs=$(sql "select name||' '||open_mode||' '||restricted from v\$pdbs where name <> 'PDB\$SEED' order by name;")
  bad=$(printf '%s\n' "$pdbs" | awk 'NF && ($2" "$3 != "READ WRITE" || $4 != "NO") {print $1}' | xargs)
  if [ -n "$bad" ]; then say "  PROBLEM PDBs not open read write or open restricted: $bad"; problems=$((problems + 1))
  else say "  ok     PDBs open read write: $(printf '%s\n' "$pdbs" | awk 'NF {print $1}' | xargs)"; fi
  for p in $sqlpatches; do
    missing=$(sql "select c.name from v\$containers c where c.open_mode like 'READ%' and not exists (select 1 from cdb_registry_sqlpatch r where r.con_id = c.con_id and r.patch_id = $p and r.action = 'APPLY' and r.status = 'SUCCESS') order by c.name;" | xargs)
    if [ -n "$missing" ]; then say "  PROBLEM patch $p is not SUCCESS in dba_registry_sqlpatch of: $missing"; problems=$((problems + 1))
    else say "  ok     patch $p SUCCESS in every open container"; fi
  done
  viol=$(sql "select name||': '||message from pdb_plug_in_violations where status <> 'RESOLVED' and type = 'ERROR';")
  if [ -n "$viol" ]; then say "  PROBLEM PDB plug-in violations:"; printf '%s\n' "$viol" | sed 's/^/           /'; problems=$((problems + 1))
  else say "  ok     no unresolved PDB plug-in errors"; fi
  invalid_after=$(sql "select count(*) from cdb_objects where status <> 'VALID';" | xargs)
  if [ "${invalid_after:-0}" -gt "${invalid_before:-0}" ] 2>/dev/null; then
    say "  WARN   invalid objects: $invalid_before before, $invalid_after now"
  else
    say "  ok     invalid objects: $invalid_before before, $invalid_after now"
  fi
  ORACLE_HOME=$NEW_HOME "$NEW_HOME/OPatch/opatch" lspatches | grep -E '^[0-9]+;' | sed 's/^/         /'

  say ""
  if [ "$problems" -gt 0 ]; then
    say "SWITCHED WITH $problems PROBLEM(S): $SID is open from $NEW_HOME.${rp:+ Restore point $rp is kept.}"
    say "Fix them, or go back: $0 rollback --sid $SID"
    exit 1
  fi
  say "SWITCHED: $SID is open from $NEW_HOME. OUTAGE ENDS (start dependent applications)."
  [ -n "$rp" ] && say "Restore point $rp is kept."
  say "Test, then either:"
  say "  accept:  $0 finish --sid $SID"
  if [ -n "$rp" ]; then say "  go back: $0 rollback --sid $SID   (flashback: loses every change made since the switch)"
  else say "  go back: $0 rollback --sid $SID   (datapatch from the old home; data kept)"; fi
}

# State for rollback/finish: oratab now points at the new home, which carries .oop_patch
switched_state() {
  NEW_HOME=$OLD_HOME
  STATE="$NEW_HOME/.oop_patch"
  [ -f "$STATE" ] && grep -qx "sid=$SID" "$STATE" && grep -q '^switched=' "$STATE" \
    || die "$SID (oratab: $NEW_HOME) has not been switched by $PROG"
  grep -q '^finished=' "$STATE" && die "$SID was finished on $(state_get finished); rollback is no longer offered"
  OLD_HOME=$(state_get old_home)
  PATCHES=$(state_get patches); set_work
  RP=$(state_get restore_point)
}

# =============================================================================
# rollback
# =============================================================================
rollback() {
  switched_state
  [ -x "$OLD_HOME/bin/oracle" ] || die "the old home $OLD_HOME is gone; cannot roll back"
  start_log rollback
  say "Rolling $SID back from $NEW_HOME to $OLD_HOME on $(hostname) (log: $LOG)"
  local dp_ran
  dp_ran=$(state_get datapatch_started)
  if [ -n "$RP" ]; then say "Flashback to restore point $RP discards every change made since $(state_get switched)."
  elif [ -n "$dp_ran" ]; then say "No restore point: datapatch from $OLD_HOME removes the new patches' SQL changes; data is kept."; fi
  local lsn l st
  lsn=$(listeners_of "$NEW_HOME"); [ -n "$lsn" ] || lsn=$(state_get listeners)

  step "stop listener(s) and $SID in $NEW_HOME"
  for l in $(listeners_of "$NEW_HOME"); do lsnr "$NEW_HOME" stop "$l"; done
  st=$(db_status "$NEW_HOME")
  case "$st" in
    OPEN) act "$NEW_HOME" "shutdown immediate" || die "shutdown from $NEW_HOME failed" ;;
    MOUNTED|STARTED) act "$NEW_HOME" "shutdown abort" || die "shutdown from $NEW_HOME failed" ;;
  esac
  cp -p "$ORATAB" "$LOGS/oratab.before-rollback"
  set_oratab "$NEW_HOME" "$OLD_HOME" || die "cannot update $ORATAB"
  say "    $ORATAB: $SID:$OLD_HOME"

  if [ -n "$RP" ]; then
    step "flashback $SID to $RP in $OLD_HOME"
    act "$OLD_HOME" "startup mount" || die "startup mount from $OLD_HOME failed"
    act "$OLD_HOME" "flashback database to restore point $RP;" || die "flashback failed; $SID is mounted from $OLD_HOME"
    act "$OLD_HOME" "alter database open resetlogs;
alter pluggable database all open;" || die "open resetlogs failed; $SID is mounted from $OLD_HOME"
    act "$OLD_HOME" "drop restore point $RP;" || warn "drop restore point $RP failed; drop it by hand"
  else
    step "start $SID and all PDBs from $OLD_HOME"
    act "$OLD_HOME" "startup
alter pluggable database all open;" || die "startup from $OLD_HOME failed"
    if [ -n "$dp_ran" ]; then
      step "datapatch from $OLD_HOME (rolls back the SQL of patches the old home does not have)"
      ( export ORACLE_HOME=$OLD_HOME ORACLE_SID=$SID; cd "$OLD_HOME/OPatch" && ./datapatch -verbose ) \
        || die "datapatch from $OLD_HOME failed (logs: $ORACLE_BASE/cfgtoollogs/sqlpatch). $SID is open from $OLD_HOME; fix and run $OLD_HOME/OPatch/datapatch -verbose again"
      step "recompile invalid objects (utlrp, all containers)"
      ( export ORACLE_HOME=$OLD_HOME ORACLE_SID=$SID
        "$OLD_HOME/perl/bin/perl" "$OLD_HOME/rdbms/admin/catcon.pl" -n 1 -d "$OLD_HOME/rdbms/admin" -l "$LOGS" -b utlrp utlrp.sql ) \
        || warn "utlrp reported errors (logs: $LOGS/utlrp*)"
    else
      say "    datapatch never ran from $NEW_HOME: nothing to roll back in the database"
    fi
  fi
  step "start listener(s) from $OLD_HOME"
  for l in $lsn; do lsnr "$OLD_HOME" start "$l"; done

  # the new home is prepared again: switch can be retried
  grep -vE '^(switched|invalid_before|listeners|restore_point|datapatch_started)=' "$STATE" > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
  printf 'rolled_back=%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" >> "$STATE"
  say ""
  say "ROLLED BACK: $SID is open from $OLD_HOME. $NEW_HOME is untouched; switch again when ready."
  if [ -n "$RP" ] && [ "$(SQL_HOME=$OLD_HOME sql "select log_mode from v\$database;" | xargs)" = "ARCHIVELOG" ]; then
    say "ARCHIVELOG: open resetlogs started a new incarnation. Take a new RMAN backup now; older backups need the old incarnation to restore."
  fi
}

# =============================================================================
# finish
# =============================================================================
finish() {
  switched_state
  [ "$(db_status "$NEW_HOME")" = "OPEN" ] || die "$SID is not open from $NEW_HOME"
  start_log finish
  if [ -n "$RP" ]; then
    step "drop restore point $RP"
    act "$NEW_HOME" "drop restore point $RP;" || die "drop restore point $RP failed"
  fi
  printf 'finished=%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" >> "$STATE"
  say ""
  say "FINISHED: $SID stays on $NEW_HOME; rollback is no longer possible."
  local others
  others=$(awk -F: -v h="$OLD_HOME" '$1 !~ /^#/ && $2 == h {print $1}' "$ORATAB" | xargs)
  if [ -n "$others" ]; then say "The old home $OLD_HOME is still used by: $others"
  else say "Nothing in $ORATAB uses $OLD_HOME now; remove it when you no longer want it: $OLD_HOME/deinstall/deinstall"; fi
}

facts
case "$PHASE" in
  check) check; exit $? ;;
  prepare) prepare ;;
  switch) switch ;;
  rollback) rollback ;;
  finish) finish ;;
esac
