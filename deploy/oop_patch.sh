#!/bin/bash
# =============================================================================
# oop_patch.sh - out-of-place patching of an Oracle Database home (19c, 21c)
#
# Runs on the database server as the home's owner (oracle). opatchbot will copy
# it there and run its phases over ssh; until then a DBA runs them by hand.
#
#   oop_patch.sh check   --sid SID --patches DIR --base-zip ZIP [--new-home DIR]
#   oop_patch.sh prepare --sid SID --patches DIR --base-zip ZIP [--new-home DIR]
#
# check    reads only: the database, its home, the listener, the recovery area,
#          the staged patches and disk space. Exit 0 = ready, 1 = a blocking
#          problem (listed as BLOCK), 2 = wrong usage.
# prepare  no outage: builds a new, patched home beside the current one from the
#          base software (--base-zip), the newest OPatch, the Release Update
#          (-applyRU) and OJVM, JDK and any one-off patches (-applyOneOffs).
#          It stops before root.sh, which must be run once as root.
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
usage: $PROG check   --sid SID --patches DIR --base-zip ZIP [--new-home DIR] [--edition EE|SE2]
       $PROG prepare --sid SID --patches DIR --base-zip ZIP [--new-home DIR] [--edition EE|SE2]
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
case "$PHASE" in check|prepare) ;; *) usage ;; esac
[ -n "$SID" ] && [ -n "$PATCHES" ] && [ -n "$BASE_ZIP" ] || usage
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

# Run SQL as sysdba against $SID with the current home; prints rows only.
sql() {
  ORACLE_HOME=$OLD_HOME ORACLE_SID=$SID "$OLD_HOME/bin/sqlplus" -s -L / as sysdba <<EOF
set heading off feedback off pagesize 0 linesize 400 trimspool on verify off echo off
whenever sqlerror exit 1
$1
exit
EOF
}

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
  WORK="$PATCHES/oop-work"
  LOGS="$WORK/logs"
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
    if [ -z "$fra" ]; then
      block "no fast recovery area (db_recovery_file_dest is empty); the guaranteed restore point needs one: alter system set db_recovery_file_dest_size=20G; alter system set db_recovery_file_dest='<dir>';"
    else
      fra_free=$(sql "select round((space_limit - space_used + space_reclaimable)/1073741824) from v\$recovery_file_dest;" | xargs)
      if [ "${fra_free:-0}" -ge 10 ] 2>/dev/null; then ok "recovery area $fra, ${fra_free} GB free"
      else warn "recovery area $fra has only ${fra_free:-?} GB free; flashback logs for the restore point need room (10 GB or more advised)"; fi
    fi
    [ "$logm" = "NOARCHIVELOG" ] && ok "noarchivelog: the restore point will be created with the database mounted after a clean shutdown"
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
  lsn=$(ps -eo args | awk -v h="$OLD_HOME/bin/tnslsnr" '$1 == h {print $2}' | sort -u | xargs)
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
  say "Then the outage step (switch), which is not written yet."
}

facts
case "$PHASE" in
  check) check; exit $? ;;
  prepare) prepare ;;
esac
