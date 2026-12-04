# shellcheck shell=bash
# Kalillac AI release tooling: shared functions. Sourced by check.sh, stage.sh, activate.sh, window.sh
# and rollback.sh; never executed directly.
#
# Principles (see README.md):
#   * Git-tracked source is verified by content, not by stat caches: every tracked file is re-hashed
#     against the release commit through a throwaway index (verify_release_tree).
#   * Deployment-only artifacts (the root-only production launcher) are an explicit allowlist
#     (DEPLOY_ARTIFACTS). Anything else untracked, and any ignored file other than Python bytecode,
#     is refused. The launcher is never treated as a source modification and never added to Git.
#   * The running release is identified from the service's main process (/proc/<pid>/cwd, cmdline)
#     and its Git tree, never from a health response alone.
#   * Nothing here prints an environment value except the allowlisted, non-secret FLAG_VALUES;
#     configuration is compared by hash only.

set -Eeuo pipefail
shopt -s inherit_errexit
umask 077

KD_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
readonly KD_DIR
readonly PRODUCTION_SERVICE=kalillac-ai-fastapi-staging.service
readonly CONFIG_VARS='^(KALILLAC_|OPENAI_|BRAVE_|TAVILY_|GROQ_|STRIPE_|RESEND_|CREDENTIALS_DIRECTORY=)'

log()  { printf '[%s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
truthy() { case "${1,,}" in 1|true|yes|on) return 0 ;; *) return 1 ;; esac; }
expect_dir()  { [[ -d $1 && ! -L $1 ]] || die "expected a real directory: $1"; }
expect_file() { [[ -f $1 && ! -L $1 ]] || die "expected a regular file: $1"; }
sha256() { sha256sum -- "$1" | cut -d' ' -f1; }

# Git object resolution is pinned for every security-relevant Git operation:
#   * no inherited GIT_* variable (GIT_DIR, GIT_REPLACE_REF_BASE, GIT_OBJECT_DIRECTORY,
#     GIT_ALTERNATE_OBJECT_DIRECTORIES, GIT_CONFIG_*, ...) reaches git;
#   * replacement refs and grafts are never honoured (GIT_NO_REPLACE_OBJECTS, --no-replace-objects,
#     an empty graft file);
#   * no system, global or user configuration or attributes (only the repository's own, which
#     verify_repo_hygiene restricts to the keys a plain clone writes); no hooks, fsmonitor or
#     untracked cache, which could run programs or change what git reports.
while IFS= read -r _var; do unset "$_var"; done < <(compgen -e | grep '^GIT_' || true)
unset _var
export GIT_NO_REPLACE_OBJECTS=1 GIT_GRAFT_FILE=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
    GIT_ATTR_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0
gx() {
    HOME=/nonexistent XDG_CONFIG_HOME=/nonexistent git --no-replace-objects -c core.hooksPath=/dev/null \
        -c core.fsmonitor=false -c core.untrackedCache=false -c core.attributesFile=/dev/null -c advice.graftFileDeprecated=false "$@"
}
g() { local dir=$1; shift; gx -c safe.directory="$dir" --no-optional-locks -C "$dir" "$@"; }

# ---------------------------------------------------------------- configuration
# KEY=VALUE files, parsed (never sourced). Unknown, duplicate or missing keys are refused, as are
# CR characters and the shell metacharacters $ ` \ in values. A key written ?KEY is optional: when the
# file does not set it, it is set to the empty string.
load_conf() {   # load_conf <file> <key>...
    local file=$1; shift
    expect_file "$file"
    local -A allowed=() seen=()
    local key value line n=0
    for key in "$@"; do allowed[${key#\?}]=1; done
    while IFS= read -r line || [[ -n $line ]]; do
        n=$((n + 1))
        [[ $line != *$'\r'* ]] || die "$file:$n: CR character (the file must use LF line endings)"
        [[ $line =~ ^[[:space:]]*(#.*)?$ ]] && continue
        [[ $line =~ ^([A-Z][A-Z0-9_]*)=(.*)$ ]] || die "$file:$n: expected KEY=VALUE"
        key=${BASH_REMATCH[1]}; value=${BASH_REMATCH[2]}
        [[ -n ${allowed[$key]:-} ]] || die "$file:$n: unknown key $key"
        [[ -z ${seen[$key]:-} ]] || die "$file:$n: duplicate key $key"
        [[ $value != *[\$\`\\]* ]] || die "$file:$n: forbidden character in $key"
        seen[$key]=1
        printf -v "$key" '%s' "$value"
    done <"$file"
    for key in "$@"; do
        if [[ $key == \?* ]]; then [[ -n ${seen[${key#\?}]:-} ]] || printf -v "${key#\?}" '%s' ""
        else [[ -n ${seen[$key]:-} ]] || die "$file: missing key $key"; fi
    done
}

readonly ENV_KEYS=(ENVIRONMENT_KIND SERVICE RELEASE_PARENT RELEASE_PREFIX VENV DROPIN_DIR ROLLBACK_PARENT
    LISTEN_HOST LISTEN_PORT HEALTH_PATH HEALTH_BODY HEALTH_TIMEOUT_SECONDS HEALTH_STABLE_CHECKS
    WEBROOT LAUNCHER_NAME LAUNCHER_OWNER LAUNCHER_MODE DEPLOY_ARTIFACTS PROCESS_ARGV LAUNCHER_ENV_VARS REQUIRED_UNITS
    PUBLIC_BASE APP_PREFLIGHT DB_CHECK DB_OS_USER DB_NAME DB_SCHEMA
    ?WRITER_UNITS ?DB_FENCE_ROLES ?MIGRATION_DB_ROLE ?MIGRATION_OS_USER ?MIGRATION_ENV_FILE ?MIGRATION_LOCK_TIMEOUT
    ?MIGRATION_STATEMENT_TIMEOUT ?RECOVERY_TOOL ?RECOVERY_COLLECTION ?RECOVERY_ALLOWED_SIGNERS ?RECOVERY_IDENTITY
    ?RECOVERY_CUSTODY ?ENCRYPTED_PATHS ?RECOVERY_OPERATOR_SIGNERS ?REHEARSAL_RECEIPT ?REHEARSAL_MAX_AGE_DAYS
    ?RECOVERY_OS_USER ?BACKUP_SOURCE_PROFILE ?BACKUP_RECIPIENTS ?BACKUP_SIGNING_KEY ?BACKUP_FILES_ROOT ?BACKUP_RO_MOUNT
    ?BACKUP_QUIET_UNITS ?BACKUP_ATTESTATION_KEY ?BACKUP_MAX_FENCE_SECONDS ?OPS_USER ?OPS_STATE_DIR)
readonly RELEASE_KEYS=(RELEASE_COMMIT RELEASE_SHORT RELEASE_TITLE PREVIOUS_COMMIT PREVIOUS_SHORT
    APP_BLOB PREVIOUS_APP_BLOB IDENTICAL_PATHS MIGRATION_HEAD DB_REVISION EMPTY_TABLES
    FLAGS_OFF FLAGS_ON FLAG_VALUES OPENAI_MODEL_ALLOWED INACTIVE_GET INACTIVE_POST INACTIVE_PREFIXES
    ?PREVIOUS_DB_REVISION ?WEBROOT_POLICY)

load_all_conf() {
    local env_file=${KALILLAC_DEPLOY_ENV:-$KD_DIR/production.env}
    load_conf "$env_file" "${ENV_KEYS[@]}"
    load_conf "$KD_DIR/release.env" "${RELEASE_KEYS[@]}"
    ENV_FILE=$env_file
    # A test environment can never be mistaken for production and vice versa.
    if [[ -n ${KALILLAC_DEPLOY_ENV:-} ]]; then
        [[ $ENVIRONMENT_KIND == disposable-test ]] || die "KALILLAC_DEPLOY_ENV may only name a disposable-test environment"
        [[ $SERVICE =~ ^kalillac-deploytest-[a-z0-9-]+\.service$ ]] || die "a test environment must use a kalillac-deploytest-* service"
        [[ $RELEASE_PARENT != /opt && $ROLLBACK_PARENT != /opt/* && $VENV != /opt/* && $WEBROOT != /var/www/* ]] \
            || die "a test environment must not use production paths"
    else
        [[ $ENVIRONMENT_KIND == production && $SERVICE == "$PRODUCTION_SERVICE" ]] || die "production.env is not the production environment"
        [[ $APP_PREFLIGHT == import && $DB_CHECK == psql-peer && -n $PUBLIC_BASE ]] \
            || die "production requires APP_PREFLIGHT=import, DB_CHECK=psql-peer and PUBLIC_BASE"
    fi
    [[ $APP_PREFLIGHT == import || $APP_PREFLIGHT == skip ]] || die "APP_PREFLIGHT must be import or skip"
    [[ $DB_CHECK == psql-peer || $DB_CHECK == none ]] || die "DB_CHECK must be psql-peer or none"
    [[ $RELEASE_COMMIT =~ ^[0-9a-f]{40}$ && $PREVIOUS_COMMIT =~ ^[0-9a-f]{40}$ ]] || die "release commits must be full SHAs"
    [[ $RELEASE_COMMIT == "$RELEASE_SHORT"* && $PREVIOUS_COMMIT == "$PREVIOUS_SHORT"* ]] || die "short names do not match the commits"
    [[ $LISTEN_PORT =~ ^[0-9]+$ && $HEALTH_TIMEOUT_SECONDS =~ ^[0-9]+$ && $HEALTH_STABLE_CHECKS =~ ^[1-9]$ ]] || die "bad numeric setting"
    # Schema: the revision the previous release runs on (PREVIOUS_DB_REVISION, by default DB_REVISION) and the
    # one this release runs on (DB_REVISION). When they differ the release migrates: only window.sh may
    # activate it (writers stopped, logins fenced, a verified recovery point, then the migration).
    PREVIOUS_DB_REVISION=${PREVIOUS_DB_REVISION:-$DB_REVISION}
    [[ $DB_REVISION =~ ^[A-Za-z0-9_.-]{1,32}$ && $PREVIOUS_DB_REVISION =~ ^[A-Za-z0-9_.-]{1,32}$ ]] || die "bad database revision"
    WEBROOT_POLICY=${WEBROOT_POLICY:-release}
    [[ $WEBROOT_POLICY == release || $WEBROOT_POLICY == unchanged ]] || die "WEBROOT_POLICY must be release or unchanged"
    local role unit
    for role in $DB_FENCE_ROLES; do
        [[ $role =~ ^[a-z_][a-z0-9_]{0,62}$ && $role != pg_* && $role != "$DB_OS_USER" ]] || die "DB_FENCE_ROLES: invalid role $role"
    done
    for unit in $WRITER_UNITS; do
        [[ $unit =~ ^[A-Za-z0-9@_.:-]+\.(service|timer)$ && $unit != "$SERVICE" ]] || die "WRITER_UNITS: invalid unit $unit"
    done
    [[ -z $MIGRATION_DB_ROLE || ( $MIGRATION_DB_ROLE =~ ^[a-z_][a-z0-9_]{0,62}$ && " $DB_FENCE_ROLES " != *" $MIGRATION_DB_ROLE "* ) ]] \
        || die "MIGRATION_DB_ROLE must be a role name that is not fenced"
    MIGRATION_LOCK_TIMEOUT=${MIGRATION_LOCK_TIMEOUT:-30s}
    MIGRATION_STATEMENT_TIMEOUT=${MIGRATION_STATEMENT_TIMEOUT:-0}
    [[ $MIGRATION_LOCK_TIMEOUT =~ ^[1-9][0-9]*(ms|s|min)$ && $MIGRATION_STATEMENT_TIMEOUT =~ ^(0|[1-9][0-9]*(ms|s|min))$ ]] \
        || die "MIGRATION_LOCK_TIMEOUT must be a positive duration, MIGRATION_STATEMENT_TIMEOUT 0 or a positive duration"
    BACKUP_MAX_FENCE_SECONDS=${BACKUP_MAX_FENCE_SECONDS:-900}
    [[ $BACKUP_MAX_FENCE_SECONDS =~ ^[1-9][0-9]{1,4}$ && $BACKUP_MAX_FENCE_SECONDS -le 14400 ]] || die "BACKUP_MAX_FENCE_SECONDS must be 10 to 14400"
    REHEARSAL_MAX_AGE_DAYS=${REHEARSAL_MAX_AGE_DAYS:-14}
    [[ $REHEARSAL_MAX_AGE_DAYS =~ ^[1-9][0-9]?$ && $REHEARSAL_MAX_AGE_DAYS -le 90 ]] || die "REHEARSAL_MAX_AGE_DAYS must be 1 to 90"
    for path in $ENCRYPTED_PATHS; do
        [[ $path =~ ^/[A-Za-z0-9._/-]*$ && $path != *..* ]] || die "ENCRYPTED_PATHS: invalid path $path"
    done
    VENV_PYTHON=$VENV/bin/python3
    # The approved server process: the launcher replaces itself (exec) with exactly this argv. It
    # must start with the venv interpreter and bind exactly LISTEN_HOST and LISTEN_PORT.
    local -a argv; read -r -a argv <<<"$PROCESS_ARGV"
    [[ ${argv[0]:-} == "$VENV/bin/python3" ]] || die "PROCESS_ARGV must start with $VENV/bin/python3"
    [[ " $PROCESS_ARGV " == *" --host $LISTEN_HOST "* && " $PROCESS_ARGV " == *" --port $LISTEN_PORT "* ]] \
        || die "PROCESS_ARGV must bind --host $LISTEN_HOST --port $LISTEN_PORT"
    [[ $PROCESS_ARGV != *"$RELEASE_PARENT/$RELEASE_PREFIX"* ]] || die "PROCESS_ARGV must not name a release directory (the release is the process cwd)"
    # Names the launcher may add or override (their values are not systemd's to compare). A flag,
    # ceiling, model or interpreter-control name can never be launcher-supplied: those must come
    # from systemd's configuration, where the next-start check can see them.
    local name pair
    for name in $LAUNCHER_ENV_VARS; do
        [[ $name =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "LAUNCHER_ENV_VARS: invalid name $name"
        [[ ! $name =~ ^(KALILLAC_|OPENAI_|PYTHON|LD_) && $name != PATH ]] || die "LAUNCHER_ENV_VARS may not contain $name"
        for pair in $FLAGS_OFF $FLAGS_ON $FLAG_VALUES; do [[ ${pair%%=*} != "$name" ]] || die "LAUNCHER_ENV_VARS may not contain $name"; done
    done
    load_active_profile
    NEW_RELEASE=$RELEASE_PARENT/$RELEASE_PREFIX$RELEASE_SHORT
    OLD_RELEASE_EXPECTED=$RELEASE_PARENT/$RELEASE_PREFIX$PREVIOUS_SHORT
    NEW_CWD=$NEW_RELEASE/candidate
    LOCAL_BASE=http://$LISTEN_HOST:$LISTEN_PORT
    readonly ENV_FILE VENV_PYTHON NEW_RELEASE OLD_RELEASE_EXPECTED NEW_CWD LOCAL_BASE
}

# ---------------------------------------------------------------- configuration profiles (reconfigure.sh)
# A profile is the flag policy of one release commit after an authorized reconfiguration: the same keys
# as release.env's policy, plus its name, commit and PROFILE_CHANGES (non-flag names the operator adds
# to the EnvironmentFile for it). The release's own policy stays in RELEASE_POLICY_*; once reconfigure.sh
# has recorded a profile as active for THIS release commit, every script judges the running service by
# the profile instead. A profile recorded for another commit is ignored (the next release's release.env
# must then state the policy it runs under).
readonly PROFILE_KEYS=(PROFILE_NAME PROFILE_RELEASE PROFILE_TITLE FLAGS_OFF FLAGS_ON FLAG_VALUES EMPTY_TABLES
    INACTIVE_GET INACTIVE_POST INACTIVE_PREFIXES ?PROFILE_CHANGES)
readonly POLICY_KEYS=(FLAGS_OFF FLAGS_ON FLAG_VALUES EMPTY_TABLES INACTIVE_GET INACTIVE_POST INACTIVE_PREFIXES)
policy_save() {   # policy_save <prefix>: copy the policy variables to <prefix><name>
    local key; for key in "${POLICY_KEYS[@]}"; do printf -v "$1$key" '%s' "${!key-}"; done
}
policy_load() {   # policy_load <prefix>: make <prefix><name> the policy in force
    local key ref; for key in "${POLICY_KEYS[@]}"; do ref=$1$key; printf -v "$key" '%s' "${!ref-}"; done
}
# read_profile <file>: validate a profile and keep it in PROFILE_POLICY_*, PROFILE_NAME, PROFILE_RELEASE,
# PROFILE_CHANGES; the policy in force is unchanged.
read_profile() {
    local name pair
    policy_save PROFILE_HELD_
    load_conf "$1" "${PROFILE_KEYS[@]}"
    policy_save PROFILE_POLICY_
    policy_load PROFILE_HELD_
    [[ $PROFILE_NAME =~ ^[A-Z][A-Z0-9]{0,15}$ ]] || die "PROFILE_NAME must be 1-16 upper-case letters or digits"
    [[ $PROFILE_RELEASE =~ ^[0-9a-f]{40}$ ]] || die "PROFILE_RELEASE must be a full commit SHA"
    for name in $PROFILE_POLICY_FLAGS_OFF $PROFILE_POLICY_FLAGS_ON; do
        [[ $name =~ ^KALILLAC_[A-Z0-9_]+_ENABLED$ ]] || die "profile flag $name is not a KALILLAC_*_ENABLED name"
    done
    for pair in $PROFILE_POLICY_FLAG_VALUES; do
        [[ $pair =~ ^KALILLAC_[A-Z0-9_]+=[A-Za-z0-9._:-]*$ ]] || die "profile value $pair is not KALILLAC_NAME=<plain value>"
    done
    for name in $PROFILE_POLICY_FLAGS_ON; do [[ " $PROFILE_POLICY_FLAGS_OFF " != *" $name "* ]] || die "$name is both on and off"; done
    for name in KALILLAC_PROVIDER_CEILINGS_ENABLED KALILLAC_DB_ENABLED; do
        [[ " $PROFILE_POLICY_FLAGS_ON " == *" $name "* ]] || die "a profile must keep $name on"
    done
    for name in $PROFILE_CHANGES; do
        [[ $name =~ ^[A-Z][A-Z0-9_]*$ && ! $name =~ _ENABLED$ ]] || die "PROFILE_CHANGES: $name (flags change only through the profile's flag lists)"
    done
}
load_active_profile() {
    policy_save RELEASE_POLICY_
    ACTIVE_PROFILE=""
    local active=$ROLLBACK_PARENT/profile/active.env
    [[ -e $active ]] || return 0
    [[ -f $active && ! -L $active && "$(stat -c '%U %a' -- "$active")" == "root 600" ]] \
        || die "$active must be a regular root-owned file with mode 600"
    read_profile "$active"
    if [[ $PROFILE_RELEASE == "$RELEASE_COMMIT" ]]; then
        policy_load PROFILE_POLICY_
        ACTIVE_PROFILE=$PROFILE_NAME
    fi
}

banner() {   # banner <script name>
    log "$1: release $RELEASE_SHORT ($RELEASE_TITLE), previous $PREVIOUS_SHORT"
    log "environment: $ENVIRONMENT_KIND ($(basename "$ENV_FILE") sha256 $(sha256 "$ENV_FILE" | cut -c1-16)), service $SERVICE"
    [[ -f $KD_DIR/PACKAGE.txt ]] && log "package: $(tr '\n' ' ' <"$KD_DIR/PACKAGE.txt")"
    [[ -z ${ACTIVE_PROFILE:-} ]] || log "configuration profile in force: $ACTIVE_PROFILE (reconfigure.sh)"
    return 0
}

require_root_and_tools() {
    [[ $(id -u) -eq 0 ]] || die "must run as root"
    local tool
    for tool in git systemctl busctl flock curl sha256sum cmp comm sed awk grep sort tr readlink stat ss runuser find install mktemp; do
        command -v "$tool" >/dev/null || die "missing tool: $tool"
    done
}

# ---------------------------------------------------------------- the process and the unit
main_pid()      { systemctl show -p MainPID --value "$SERVICE"; }
active_state()  { systemctl show -p ActiveState --value "$SERVICE"; }
unit_wd()       { systemctl show -p WorkingDirectory --value "$SERVICE"; }
need_reload()   { systemctl show -p NeedDaemonReload --value "$SERVICE"; }
dropin_paths()  { systemctl show -p DropInPaths --value "$SERVICE" | tr ' ' '\n' | sed '/^$/d'; }
# ExecStart argv entries, one per line, trailing blanks removed.
unit_execstart() { systemctl show -p ExecStart --value "$SERVICE" | { grep -o 'argv\[\]=[^;]*' || true; } | sed -e 's/^argv\[\]=//' -e 's/[[:space:]]*$//'; }
proc_cwd()      { [[ $1 =~ ^[1-9][0-9]*$ ]] && readlink "/proc/$1/cwd"; }
proc_cmdline()  { [[ $1 =~ ^[1-9][0-9]*$ ]] && tr '\0' ' ' <"/proc/$1/cmdline" | sed 's/ $//'; }
# The process argv is exactly PROCESS_ARGV: same number of arguments, each identical (an argument
# containing a space cannot pass, because the counts would differ). Not a substring test.
proc_argv_ok() {
    local -a actual expected
    [[ $1 =~ ^[1-9][0-9]*$ ]] || return 1
    mapfile -d '' -t actual <"/proc/$1/cmdline" || return 1
    read -r -a expected <<<"$PROCESS_ARGV"
    ((${#actual[@]} == ${#expected[@]})) || return 1
    local i
    for i in "${!expected[@]}"; do [[ ${actual[$i]} == "${expected[$i]}" ]] || return 1; done
}
# The process executable is the venv interpreter (resolved), i.e. the image the launcher exec'd into.
proc_exe_ok() { [[ "$(readlink "/proc/$1/exe" 2>/dev/null)" == "$(readlink -f -- "$VENV_PYTHON")" ]]; }
# Names (never values) of environment variables that point into another release directory.
proc_env_other_releases() {   # proc_env_other_releases <pid> <release dir>
    tr '\0' '\n' <"/proc/$1/environ" | { grep -F -- "$RELEASE_PARENT/$RELEASE_PREFIX" || true; } \
        | { grep -vF -- "$2/" || true; } | { grep -vE "=$2\$" || true; } | cut -d= -f1 | sort -u | tr '\n' ' '
}
proc_env()      { tr '\0' '\n' <"/proc/$1/environ" | sed -n "/^$2=/{s/^$2=//p;q;}"; }
proc_has_env()  { local e; e=$(tr '\0' '\n' <"/proc/$1/environ"); [[ $'\n'$e == *$'\n'"$2="* ]]; }
config_hash()   { tr '\0' '\n' <"/proc/$1/environ" | { grep -E "$CONFIG_VARS" || true; } | LC_ALL=C sort | sha256sum | cut -d' ' -f1; }
launch_cmd()    { printf '%s %s/%s' "$VENV_PYTHON" "$1" "$LAUNCHER_NAME"; }   # launch_cmd <release dir>

# Everything about the unit except WorkingDirectory and ExecStart, hashed (Environment may hold
# secrets, so it is never printed). Exec* runtime fields (pid, times, status) are excluded.
unit_fingerprint() {
    {
        systemctl show "$SERVICE" -p FragmentPath -p User -p Group -p Type -p Restart -p EnvironmentFiles \
            -p Environment -p UMask -p KillMode -p TimeoutStopUSec -p LimitNOFILE
        local p
        for p in ExecStartPre ExecStartPost ExecStop ExecStopPost ExecReload; do
            printf '%s:' "$p"; systemctl show -p "$p" --value "$SERVICE" | grep -o 'argv\[\]=[^;]*' || true
        done
    } | sha256sum | cut -d' ' -f1
}

# Every drop-in systemd loads, in order, with its content hash.
dropin_snapshot() {
    local path
    while IFS= read -r path; do
        [[ -f $path ]] || die "drop-in listed by systemd is missing: $path"
        printf '%s  %s\n' "$(sha256 "$path")" "$path"
    done < <(dropin_paths)
}

# The release pointer drop-in: [Service] WorkingDirectory=<release>/candidate, a reset ExecStart= and
# ExecStart=<venv python> <release>/<launcher>. Comment lines are ignored.
pointer_body() { printf '[Service]\nWorkingDirectory=%s/candidate\nExecStart=\nExecStart=%s\n' "$1" "$(launch_cmd "$1")"; }
is_pointer_for() {   # is_pointer_for <file> <release dir>
    [[ -f $1 && ! -L $1 ]] && cmp -s <(grep -v '^#' "$1") <(pointer_body "$2")
}
# The release a drop-in points at, if it is exactly a release pointer (for any release directory,
# existing or not); prints nothing otherwise.
pointer_release() {
    local wd
    wd=$(sed -nE '/^WorkingDirectory=.*\/candidate$/{s/^WorkingDirectory=(.*)\/candidate$/\1/p;q;}' -- "$1")
    [[ -n $wd ]] && is_pointer_for "$1" "$wd" && printf '%s' "$wd"
    return 0
}
# Does a drop-in assign WorkingDirectory or ExecStart (the keys that select what runs and where)?
dropin_sets_exec() { grep -Eq '^[[:space:]]*(WorkingDirectory|ExecStart)[[:space:]]*=' -- "$1"; }
# Key names a drop-in assigns (never values), e.g. "Environment EnvironmentFile".
dropin_keys() { sed -nE 's/^[[:space:]]*([A-Za-z][A-Za-z0-9]*)[[:space:]]*=.*/\1/p' -- "$1" | LC_ALL=C sort -u | tr '\n' ' ' | sed 's/ $//'; }
# The EFFECTIVE release pointer: the last loaded drop-in that assigns WorkingDirectory or ExecStart.
# It need not be the last drop-in: later drop-ins (such as provider-ceilings.conf) may follow it, as
# long as they assign neither key. Prints nothing if no drop-in assigns them.
effective_pointer() {
    local path found=""
    while IFS= read -r path; do dropin_sets_exec "$path" && found=$path; done < <(dropin_paths)
    printf '%s' "$found"
}

# Assert the effective unit runs exactly <release dir>, before any restart.
verify_effective_unit() {   # verify_effective_unit <release dir>
    local release=$1 wd exec
    [[ $(need_reload) == no ]] || die "systemd reports unit files changed on disk without a reload (NeedDaemonReload=yes)"
    wd=$(unit_wd); exec=$(unit_execstart)
    [[ $wd == "$release/candidate" ]] || die "effective WorkingDirectory is '$wd', expected $release/candidate"
    [[ $(printf '%s\n' "$exec" | sed '/^$/d' | wc -l) -eq 1 ]] || die "effective ExecStart has $(printf '%s\n' "$exec" | sed '/^$/d' | wc -l) entries, expected exactly one"
    [[ $exec == "$(launch_cmd "$release")" ]] || die "effective ExecStart is '$exec', expected '$(launch_cmd "$release")'"
}

# ---------------------------------------------------------------- Git-tracked source integrity
# verify_repo_hygiene <dir>: nothing in the release repository can change which objects Git
# resolves or run code during verification. Refused: replacement refs, a graft file, alternates,
# a shallow or linked repository, and any repository configuration key a plain clone does not write
# (core.fsmonitor, core.worktree, filter.*, include.*, extensions.*, ...). Key names are printed,
# never values.
verify_repo_hygiene() {
    local dir=$1 path refs keys bad
    for path in info/grafts objects/info/alternates objects/info/http-alternates shallow commondir; do
        [[ ! -e $dir/.git/$path ]] || die "$dir: .git/$path exists (it can change which objects Git resolves)"
    done
    refs=$(g "$dir" for-each-ref --format='%(refname)' refs/replace/)
    [[ -z $refs ]] || die "$dir: Git replacement refs present: $(echo $refs | cut -c1-200)"
    keys=$(g "$dir" config --local --name-only --list)
    bad=$(printf '%s\n' "$keys" | sed '/^$/d' | grep -vE '^(core\.(repositoryformatversion|filemode|bare|logallrefupdates)|remote\.origin\.(url|fetch)|branch\.[A-Za-z0-9._-]+\.(remote|merge))$' || true)
    [[ -z $bad ]] || die "$dir: unexpected repository configuration: $(echo $bad | cut -c1-200)"
}

# verify_release_perms <dir>: one owner for every entry and no group/other write anywhere, so only
# that owner (the previous release's owner, normally root) and root can add files such as bytecode
# between verification and start-up.
verify_release_perms() {
    local dir=$1 owner bad
    owner=$(stat -c '%U' -- "$dir")
    # The launcher is excluded: verify_launcher requires it to be exactly LAUNCHER_OWNER LAUNCHER_MODE.
    bad=$(find "$dir" -path "$dir/$LAUNCHER_NAME" -prune -o \( \( ! -type l -perm /022 \) -o ! -user "$owner" \) -print -quit)
    [[ -z $bad ]] || die "$dir: entry not owned by $owner or writable by group/others: ${bad#"$dir"/}"
}

# verify_bytecode <dir>: every *.pyc is exactly its tracked source, compiled by the service's own
# interpreter (bytecheck.py). Python executes a pyc whose header matches the source instead of the
# source, with or without -B, so names alone prove nothing.
verify_bytecode() {
    local out
    out=$("$VENV_PYTHON" -I -B "$KD_DIR/bytecheck.py" "$1" 2>&1) || die "$1: $(tail -n 1 <<<"$out")"
    [[ $(tail -n 1 <<<"$out") == BYTECODE_OK* ]] || die "$1: bytecode check did not confirm"
}

# verify_release_tree <dir> <commit> [pristine]
#   Repository hygiene (no replacement objects, grafts, alternates or unexpected configuration);
#   HEAD must be <commit>; every tracked file must hash to its blob in <commit> (re-hashed through a
#   throwaway index with replacement objects disabled, so neither the stat cache, the repository's
#   own index nor a substituted object is trusted); untracked files must be exactly DEPLOY_ARTIFACTS
#   (none when "pristine"); ignored files may only be __pycache__/*.pyc, and each must be its source
#   compiled (none at all when "pristine"); one owner, no group/other write.
verify_release_tree() {
    local dir=$1 commit=$2 mode=${3:-} index status untracked ignored expected
    expect_dir "$dir"; expect_dir "$dir/.git"
    verify_repo_hygiene "$dir"
    [[ "$(g "$dir" rev-parse --verify -q HEAD)" == "$commit" ]] || die "$dir HEAD is not $commit"
    index=$(mktemp)
    status=0
    GIT_INDEX_FILE=$index g "$dir" read-tree "$commit" || status=1
    GIT_INDEX_FILE=$index g "$dir" update-index -q --refresh >/dev/null || true
    GIT_INDEX_FILE=$index g "$dir" diff-files --quiet || status=2
    untracked=$(GIT_INDEX_FILE=$index g "$dir" ls-files --others --exclude-standard | LC_ALL=C sort)
    ignored=$(GIT_INDEX_FILE=$index g "$dir" ls-files --others --ignored --exclude-standard | LC_ALL=C sort)
    rm -f -- "$index"
    ((status != 1)) || die "$dir: cannot read the tree of $commit"
    ((status != 2)) || die "$dir: tracked files differ from $commit (modified, deleted or mode-changed)"
    if [[ $mode == pristine ]]; then
        expected=""
    else
        expected=$(printf '%s\n' $DEPLOY_ARTIFACTS | LC_ALL=C sort)
    fi
    [[ $untracked == "$expected" ]] || die "$dir: untracked files are [$(echo $untracked)], expected exactly [$(echo $expected)]"
    if [[ $mode == pristine ]]; then
        [[ -z $ignored ]] || die "$dir: unexpected ignored files in a fresh checkout"
    elif [[ -n $ignored ]]; then
        local bad
        bad=$(printf '%s\n' "$ignored" | grep -vE '(^|/)__pycache__/[^/]+\.pyc$' || true)
        [[ -z $bad ]] || die "$dir: ignored files other than Python bytecode: $(echo $bad | cut -c1-300)"
    fi
    verify_bytecode "$dir"
    verify_release_perms "$dir"
}

# The launcher: an explicit deployment artifact. Never tracked, root-only, compared by content.
verify_launcher() {   # verify_launcher <release dir> [expected sha256]
    local launcher=$1/$LAUNCHER_NAME
    expect_file "$launcher"
    [[ "$(stat -c '%U:%G %a' "$launcher")" == "$LAUNCHER_OWNER $LAUNCHER_MODE" ]] || die "$launcher is not $LAUNCHER_OWNER $LAUNCHER_MODE"
    ! g "$1" ls-files --error-unmatch -- "$LAUNCHER_NAME" >/dev/null 2>&1 || die "$LAUNCHER_NAME is tracked in $1 (it must be a deployment artifact)"
    [[ -z ${2:-} || "$(sha256 "$launcher")" == "$2" ]] || die "$launcher sha256 is not the approved $2"
}

# Migration head of a commit, from its revision files (revision not named as any down_revision).
migration_head() {   # migration_head <dir> <commit>
    # Every revision file must declare exactly one revision; the result must be exactly one head.
    local files f n revs="" downs="" head
    files=$(g "$1" ls-tree --name-only "$2" candidate/migrations/versions/ | grep '\.py$')
    for f in $files; do
        n=$(g "$1" show "$2:$f" | grep -cE '^revision = "[^"]+"' || true)
        [[ $n == 1 ]] || die "migration head: $f declares $n revision lines"
        revs+=$(g "$1" show "$2:$f" | sed -nE 's/^revision = "([^"]+)".*/\1/p')$'\n'
        downs+=$(g "$1" show "$2:$f" | sed -nE 's/^down_revision = "([^"]+)".*/\1/p')$'\n'
    done
    [[ $(printf '%s' "$revs" | sort | uniq -d | wc -l) -eq 0 ]] || die "migration head: duplicate revision IDs"
    head=$(comm -23 <(printf '%s' "$revs" | sed '/^$/d' | sort -u) <(printf '%s' "$downs" | sed '/^$/d' | sort -u))
    [[ -n $head && $(wc -l <<<"$head") -eq 1 ]] || die "migration head: expected exactly one head, found [$(echo $head)]"
    printf '%s\n' "$head"
}

# ---------------------------------------------------------------- health and identity
health_ok() { [[ "$(curl -fsS --max-time 5 "$LOCAL_BASE$HEALTH_PATH" 2>/dev/null)" == "$HEALTH_BODY" ]]; }
is_self_or_descendant() {   # is_self_or_descendant <pid> <ancestor>
    local p=$1
    while [[ $p =~ ^[0-9]+$ && $p -gt 1 ]]; do
        [[ $p == "$2" ]] && return 0
        p=$(awk '/^PPid:/{print $2}' "/proc/$p/status" 2>/dev/null) || return 1
    done
    return 1
}
# The health port is held only by <pid> (or its children): the answer comes from that process.
listener_owned_by() {
    local pids p
    pids=$(ss -Hltnp "sport = :$LISTEN_PORT" 2>/dev/null | grep -F "$LISTEN_HOST:$LISTEN_PORT" | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u)
    [[ -n $pids ]] || return 1
    for p in $pids; do is_self_or_descendant "$p" "$1" || return 1; done
}

# wait_healthy <expected cwd> <new|same> <pid>
#   new:  wait for a main process other than <pid>; same: the main process must remain <pid>.
#   Healthy = unit active, process cwd as expected, listener owned by the process, health body exact,
#   for HEALTH_STABLE_CHECKS consecutive checks with an unchanged main PID. Fails fast if the unit
#   enters "failed"; otherwise allows HEALTH_TIMEOUT_SECONDS for application start-up.
wait_healthy() {
    local cwd=$1 mode=$2 ref=$3 deadline=$((SECONDS + HEALTH_TIMEOUT_SECONDS)) stable=0 last="" pid state
    while ((SECONDS < deadline)); do
        state=$(active_state); pid=$(main_pid)
        [[ $state == failed ]] && { log "unit entered the failed state"; return 1; }
        if [[ $state == active && $pid =~ ^[1-9][0-9]*$ ]] \
            && { [[ $mode == new && $pid != "$ref" ]] || [[ $mode == same && $pid == "$ref" ]]; } \
            && [[ "$(proc_cwd "$pid" 2>/dev/null)" == "$cwd" ]] && listener_owned_by "$pid" && health_ok; then
            if [[ $pid == "$last" ]]; then stable=$((stable + 1)); else stable=1; last=$pid; fi
            ((stable >= HEALTH_STABLE_CHECKS)) && { HEALTHY_PID=$pid; return 0; }
        else
            stable=0
            [[ $mode == same && $pid != "$ref" ]] && { log "main PID changed from $ref to $pid"; return 1; }
        fi
        sleep 2
    done
    log "not healthy within ${HEALTH_TIMEOUT_SECONDS}s (state=$state pid=$pid)"
    return 1
}

# The process actually running is <release dir> at <commit>: cwd, command line, launcher, Git tree.
verify_running() {   # verify_running <pid> <release dir> <commit> <app blob>
    local pid=$1 release=$2
    local others
    [[ "$(proc_cwd "$pid")" == "$release/candidate" ]] || die "process $pid cwd is not $release/candidate"
    # The launcher exec()s the server, so the main process keeps systemd's PID but carries the
    # server's argv: the approved invocation, exactly, run by the venv interpreter.
    proc_argv_ok "$pid" || die "process $pid argv is not exactly the approved invocation: '$PROCESS_ARGV' (actual: '$(proc_cmdline "$pid")')"
    proc_exe_ok "$pid" || die "process $pid executable is not $(readlink -f -- "$VENV_PYTHON")"
    others=$(proc_env_other_releases "$pid" "$release")
    [[ -z $others ]] || die "process $pid environment points into another release directory: $others"
    # ...and systemd started it through this release's launcher.
    [[ "$(unit_wd)" == "$release/candidate" && "$(unit_execstart)" == "$(launch_cmd "$release")" ]] \
        || die "the unit's effective WorkingDirectory/ExecStart are not $release's launcher"
    verify_release_tree "$release" "$3"
    verify_launcher "$release"
    [[ "$(g "$release" rev-parse "$3:candidate/app_fastapi_candidate.py")" == "$4" ]] || die "application blob of $3 is not $4"
}

# Feature flags: everything in FLAGS_OFF off, FLAGS_ON on, FLAG_VALUES exact, model allowed.
verify_flags() {   # verify_flags <pid>
    local pid=$1 flag pair name want model
    for flag in $FLAGS_OFF; do ! truthy "$(proc_env "$pid" "$flag")" || die "$flag is enabled (must be off)"; done
    for flag in $FLAGS_ON; do truthy "$(proc_env "$pid" "$flag")" || die "$flag is not enabled (must stay on)"; done
    for pair in $FLAG_VALUES; do
        name=${pair%%=*}; want=${pair#*=}
        [[ "$(proc_env "$pid" "$name")" == "$want" ]] || die "$name is not $want"
    done
    if proc_has_env "$pid" OPENAI_MODEL; then
        model=$(proc_env "$pid" OPENAI_MODEL)
        [[ $model == "$OPENAI_MODEL_ALLOWED" ]] || die "OPENAI_MODEL is not $OPENAI_MODEL_ALLOWED"
    fi
}

# Provider attempt ceilings in the live process: enabled, every provider limit an explicit integer;
# ceiling_hash fingerprints all ceiling settings so "unchanged" is proven without printing values.
readonly CEILING_VARS='^KALILLAC_(PROVIDER_CEILINGS_ENABLED|ANONYMOUS_ABUSE_ENABLED|ANONYMOUS_SESSION_[A-Z_]+|(OPENAI|BRAVE|TAVILY)_(TOTAL_ATTEMPTS|ANONYMOUS_ATTEMPTS|PERIOD_SECONDS))='
ceiling_hash() { tr '\0' '\n' <"/proc/$1/environ" | { grep -E "$CEILING_VARS" || true; } | LC_ALL=C sort | sha256sum | cut -d' ' -f1; }
verify_ceilings() {   # verify_ceilings <pid>
    local provider kind name
    truthy "$(proc_env "$1" KALILLAC_PROVIDER_CEILINGS_ENABLED)" || die "provider attempt ceilings are not enabled"
    for provider in OPENAI BRAVE TAVILY; do
        for kind in TOTAL_ATTEMPTS ANONYMOUS_ATTEMPTS PERIOD_SECONDS; do
            name=KALILLAC_${provider}_$kind
            [[ "$(proc_env "$1" "$name")" =~ ^[0-9]{1,10}$ ]] || die "$name is not an explicit integer"
        done
    done
}

flag_report() {   # flag_report <pid>: names with on/off, and the allowlisted non-secret values
    local pid=$1 flag pair out=""
    for flag in $FLAGS_OFF $FLAGS_ON; do
        if truthy "$(proc_env "$pid" "$flag")"; then out+=" $flag=on"; else out+=" $flag=off"; fi
    done
    for pair in $FLAG_VALUES; do out+=" ${pair%%=*}=$(proc_env "$pid" "${pair%%=*}")"; done
    echo "${out# }" | tr ' ' '\n' | sed 's/^/  /'
}

webroot_hash() { (cd "$WEBROOT" && find . -type f -exec sha256sum {} + | LC_ALL=C sort -k2 | sha256sum | cut -d' ' -f1); }
# The web root is never written by this tooling. WEBROOT_POLICY=release: the live /app/ must already be
# this release's frontend/ (the operator published it beforehand). WEBROOT_POLICY=unchanged: the release
# runs behind the web root that is live now (its frontend/ may differ, for example while the redesign is
# a separate workstream); it is only fingerprinted and must stay byte-identical throughout.
verify_webroot_policy() {   # verify_webroot_policy <release dir>
    if [[ $WEBROOT_POLICY == unchanged ]]; then log "web root: kept as it is (WEBROOT_POLICY=unchanged); fingerprint $(webroot_hash)"
    else verify_webroot_app "$1"; log "live /app/ equals frontend/ at $RELEASE_SHORT"; fi
}
# At-rest protection (docs/LAUNCH_ENCRYPTION_BOUNDARY.md): with ENCRYPTED_PATHS set, every path in it (the
# database cluster, the file store, the application state, the backup collection) must sit on a dm-crypt
# volume (volumecheck.py, read-only). Empty: not required by this environment, and said so; except that
# `verify_volume_encryption required` (the migration window and commercial activation) refuses an empty
# ENCRYPTED_PATHS in production: the launch requires verified encryption at rest.
verify_volume_encryption() {
    if [[ -z $ENCRYPTED_PATHS ]]; then
        [[ ${1:-} != required || $ENVIRONMENT_KIND != production ]] \
            || die "volume encryption: ENCRYPTED_PATHS is empty in $ENV_FILE; production launch requires verified encryption at rest"
        log "volume encryption: not required (ENCRYPTED_PATHS is empty in $ENV_FILE)"; return 0
    fi
    local out
    out=$(/usr/bin/python3 -I -B "$KD_DIR/volumecheck.py" $ENCRYPTED_PATHS) || die "volume encryption required but not in place: $(tr '\n' ' ' <<<"$out")"
    log "volume encryption: $(tail -n1 <<<"$out") for $ENCRYPTED_PATHS"
}
verify_webroot_app() {   # /app/ is the release's frontend/, byte for byte
    local entry
    expect_dir "$WEBROOT/app"
    while IFS= read -r entry; do
        cmp -s "$1/frontend/$entry" "$WEBROOT/app/$entry" || die "live /app/$entry is not this release's frontend/$entry"
    done < <(g "$1/frontend" ls-files)
}

# ---------------------------------------------------------------- application and database checks
# The new code imported with the live service's environment, as the service user, in a separate
# short process: no port, no request, no provider call, no database connection.
app_preflight() {   # app_preflight <live pid> <release dir>
    if [[ $APP_PREFLIGHT == skip ]]; then log "application import preflight SKIPPED (disposable test environment)"; return 0; fi
    local user out
    user=$(systemctl show -p User --value "$SERVICE"); user=${user:-root}
    out=$(runuser -u "$user" -- "$VENV_PYTHON" - "$1" "$VENV_PYTHON" "$2/candidate" "$OPENAI_MODEL_ALLOWED" \
        "$MIGRATION_HEAD" "$INACTIVE_PREFIXES" <"$KD_DIR/preflight.py" 2>&1) || { log "preflight: $(tail -n 1 <<<"$out")"; die "application preflight failed"; }
    [[ $(tail -n 1 <<<"$out") == APP_PREFLIGHT_OK* ]] || die "application preflight did not confirm"
    log "$(tail -n 1 <<<"$out")"
}

# Database sessions through local peer authentication as the database OS user: no password is read,
# passed or printed. psql_ro runs read-only; psql_admin is used only by the migration window's login
# fence (window.sh).
psql_ro() { runuser -u "$DB_OS_USER" -- psql -X -A -t -q -v ON_ERROR_STOP=1 -d "$DB_NAME" \
    -c 'SET default_transaction_read_only = on' -c "$1" 2>/dev/null; }
psql_admin() { runuser -u "$DB_OS_USER" -- psql -X -A -t -q -v ON_ERROR_STOP=1 -d "$DB_NAME" -c "$1"; }

# The database's recorded revision (read-only; several heads are joined with commas).
db_revision() {
    psql_ro "SELECT string_agg(version_num, ',') FROM $DB_SCHEMA.alembic_version" \
        || die "cannot read $DB_SCHEMA.alembic_version (read-only psql as $DB_OS_USER)"
}

# Read-only database facts. Revision exact: DB_REVISION, or the revision given (a migrating release is
# staged while the database is still at PREVIOUS_DB_REVISION). Financial Safeguards tables empty.
db_check() {   # db_check [expected revision]
    if [[ $DB_CHECK == none ]]; then log "database check SKIPPED (disposable test environment)"; return 0; fi
    local expected=${1:-$DB_REVISION} rev table n
    rev=$(db_revision)
    [[ $rev == "$expected" ]] || die "database revision is '$rev', expected $expected"
    for table in $EMPTY_TABLES; do
        n=$(psql_ro "SELECT to_regclass('$DB_SCHEMA.$table') IS NULL") || die "cannot read the catalog for $DB_SCHEMA.$table"
        # A migrating release names tables its migration creates: absent before the migration counts as empty.
        if [[ $n == t ]]; then
            [[ $expected != "$DB_REVISION" ]] || die "$DB_SCHEMA.$table does not exist at $DB_REVISION"
            continue
        fi
        n=$(psql_ro "SELECT count(*) FROM $DB_SCHEMA.$table") || die "cannot read $DB_SCHEMA.$table"
        [[ $n == 0 ]] || die "$DB_SCHEMA.$table has $n rows (expected 0 while Financial Safeguards are off)"
    done
    log "database: revision $rev; Financial Safeguards tables empty or not yet created (read-only check)"
}

# migrating_release: true when this release moves the schema (only window.sh may activate it).
migrating_release() { [[ $DB_REVISION != "$PREVIOUS_DB_REVISION" ]]; }

# Inactive routes must not be mounted (loopback only).
verify_inactive_routes() {
    local path code
    for path in $INACTIVE_GET; do
        code=$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' "$LOCAL_BASE$path") || true
        [[ $code == 404 ]] || die "GET $path returned $code (expected 404 while inactive)"
    done
    for path in $INACTIVE_POST; do
        code=$(curl -sS --max-time 10 -X POST -H 'Content-Type: application/json' --data '{}' -o /dev/null -w '%{http_code}' "$LOCAL_BASE$path") || true
        [[ $code == 404 ]] || die "POST $path returned $code (expected 404 while inactive)"
    done
}

verify_public() {   # public health and /app/ through the edge (GET only, cache-busted)
    [[ -n $PUBLIC_BASE ]] || { log "public checks SKIPPED (disposable test environment)"; return 0; }
    local bust body key
    bust=kcv=$(date -u +%Y%m%dT%H%M%SZ)
    body=$(curl -sS --proto '=https' --max-time 20 -H 'Cache-Control: no-cache' "$PUBLIC_BASE$HEALTH_PATH?$bust") || die "public health request failed"
    [[ $body == "$HEALTH_BODY" ]] || die "public health body is not $HEALTH_BODY"
    key=$(grep -m1 -oE 'app\.js\?v=[A-Za-z0-9._-]+' "$WEBROOT/app/index.html")
    [[ -n $key ]] || die "web root /app/index.html has no app.js cache key"
    # Body captured first: piping curl into grep -q can fail under pipefail (SIGPIPE) after a match.
    body=$(curl -sS --proto '=https' --max-time 20 -H 'Cache-Control: no-cache' "$PUBLIC_BASE/app/?$bust") || die "public /app/ request failed"
    [[ $body == *"$key"* ]] || die "public /app/ does not reference $key"
}

# ---------------------------------------------------------------- the next-start environment
# env_check <pid | -> [approved snapshot] [snapshot out]: the environment systemd will give the
# NEXT start (envcheck.py: manager environment, Environment=, EnvironmentFile contents as they are
# now) must satisfy the flag and ceiling policy, equal process <pid>'s environment (except per-start
# and approved launcher-supplied names), and equal the approved snapshot when one is given. With
# [snapshot out], writes the next-start snapshot there (names and per-variable hashes; no value).
# Only variable names are ever printed.
env_check() {
    local out
    out=$("$VENV_PYTHON" -I -B "$KD_DIR/envcheck.py" --service "$SERVICE" --pid "${1#-}" --approved "${2:-}"         --snapshot-out "${3:-}" --flags-off "$FLAGS_OFF" --flags-on "$FLAGS_ON" --flag-values "$FLAG_VALUES"         --model "$OPENAI_MODEL_ALLOWED" --launcher-vars "$LAUNCHER_ENV_VARS" --allow-changes "${ENV_ALLOW_CHANGES:-}" 2>&1)         || { log "$(tail -n 1 <<<"$out")"; die "the next start would not use the approved configuration"; }
    log "$(tail -n 1 <<<"$out")"
}

# ---------------------------------------------------------------- mutual exclusion
# One stage, activate or rollback at a time: an exclusive, non-blocking flock on a root-only file.
# The kernel releases it when the process exits for any reason (including SIGKILL); a second
# invocation fails before changing anything.
acquire_deploy_lock() {
    local lock=$ROLLBACK_PARENT/.deploy.lock
    install -d -m 700 -- "$ROLLBACK_PARENT"
    expect_dir "$ROLLBACK_PARENT"
    [[ "$(stat -c '%U' -- "$ROLLBACK_PARENT")" == root && -z "$(find "$ROLLBACK_PARENT" -maxdepth 0 -perm /022)" ]] \
        || die "$ROLLBACK_PARENT must be owned by root and not writable by group or others"
    [[ ! -L $lock ]] || die "$lock is a symbolic link"
    exec {DEPLOY_LOCK_FD}>>"$lock"
    flock -n "$DEPLOY_LOCK_FD" || die "another stage, activate or rollback is running ($lock is held); nothing was changed"
    log "deploy lock held: $lock"
}

# ---------------------------------------------------------------- the live release
# identify_live <expected release dir> <commit> <app blob>
# Sets LIVE_PID, LIVE_RELEASE, LIVE_POINTER. Proves, from the running process, its Git tree and
# systemd's loaded drop-ins (not from health alone), that the service runs exactly the expected
# release through a recognised release pointer, healthy, with the required flags and ceilings.
identify_live() {
    local unit
    systemctl is-active --quiet "$SERVICE" || die "$SERVICE is not active"
    for unit in $REQUIRED_UNITS; do systemctl is-active --quiet "$unit" || die "$unit is not active"; done
    LIVE_PID=$(main_pid)
    [[ $LIVE_PID =~ ^[1-9][0-9]*$ ]] || die "$SERVICE has no main process"
    LIVE_RELEASE=$(dirname "$(proc_cwd "$LIVE_PID")")
    [[ $LIVE_RELEASE == "$1" ]] || die "the running release is $LIVE_RELEASE, expected $1"
    verify_effective_unit "$LIVE_RELEASE"
    verify_running "$LIVE_PID" "$LIVE_RELEASE" "$2" "$3"
    listener_owned_by "$LIVE_PID" || die "port $LISTEN_PORT is not held by the main process $LIVE_PID"
    health_ok || die "local health is not $HEALTH_BODY"
    verify_flags "$LIVE_PID"
    verify_ceilings "$LIVE_PID"
    # The effective pointer is found by content, not by position: later drop-ins that assign neither
    # WorkingDirectory nor ExecStart (such as provider-ceilings.conf) may follow it.
    LIVE_POINTER=$(effective_pointer)
    [[ -n $LIVE_POINTER ]] || die "no loaded drop-in assigns WorkingDirectory/ExecStart: no release pointer found"
    [[ "$(dirname "$LIVE_POINTER")" == "$DROPIN_DIR" ]] || die "the effective release pointer $LIVE_POINTER is outside $DROPIN_DIR"
    is_pointer_for "$LIVE_POINTER" "$LIVE_RELEASE" \
        || die "the last drop-in assigning WorkingDirectory/ExecStart, $LIVE_POINTER, is not exactly the release pointer for $LIVE_RELEASE (unknown override)"
    # The NEXT start must get the environment the running process has (no pending drift).
    env_check "$LIVE_PID"
}

# ---------------------------------------------------------------- the writer fence (window.sh, backup-window.sh)
# The fenced roles are recorded in $ROLLBACK_DIR/state/fenced-roles by the caller.

# The DR tool (deploy/recovery) refuses root and needs its collection private to the user running it: every
# create and inspect runs as RECOVERY_OS_USER, which must own RECOVERY_COLLECTION (mode 700).
recovery_user_ok() {
    [[ $RECOVERY_OS_USER =~ ^[a-z_][a-z0-9_-]{0,31}$ && $RECOVERY_OS_USER != root ]] \
        || die "RECOVERY_OS_USER must be an unprivileged user name"
    id -u "$RECOVERY_OS_USER" >/dev/null 2>&1 || die "no OS user $RECOVERY_OS_USER"
    expect_dir "$RECOVERY_COLLECTION"
    [[ "$(stat -c '%U' -- "$RECOVERY_COLLECTION")" == "$RECOVERY_OS_USER" \
        && -z "$(find "$RECOVERY_COLLECTION" -maxdepth 0 -perm /077)" ]] \
        || die "$RECOVERY_COLLECTION must be owned by $RECOVERY_OS_USER with mode 700 (the DR tool's private collection)"
}

sql_names() { local n out=""; for n in "$@"; do out+="${out:+,}'$n'"; done; printf 'ARRAY[%s]::name[]' "${out:-NULL}"; }

# Login roles to fence: the configured roles and every non-superuser role that is a member of one.
fence_targets() {
    local fence; fence=$(sql_names $DB_FENCE_ROLES)
    psql_ro "SELECT coalesce(string_agg(r.rolname, ' ' ORDER BY r.rolname), '') FROM pg_catalog.pg_roles r
             WHERE NOT r.rolsuper AND r.rolcanlogin
               AND (r.rolname = ANY ($fence) OR EXISTS (
                    SELECT 1 FROM pg_catalog.pg_roles g WHERE g.rolname = ANY ($fence)
                      AND pg_catalog.pg_has_role(r.oid, g.oid, 'MEMBER')))"
}

# Sessions in this database of any non-superuser role (other than this one).
foreign_sessions() {
    psql_ro "SELECT coalesce(string_agg(DISTINCT a.usename::text, ' '), '-') FROM pg_catalog.pg_stat_activity a
             JOIN pg_catalog.pg_roles r ON r.oid = a.usesysid
             WHERE a.datname = pg_catalog.current_database() AND a.pid <> pg_catalog.pg_backend_pid() AND NOT r.rolsuper"
}

fence_logins() {   # NOLOGIN for every recorded role, then terminate their sessions in this database
    local roles; roles=$(cat "$ROLLBACK_DIR/state/fenced-roles")
    [[ -n $roles ]] || return 0
    local sql="" r
    for r in $roles; do sql+="ALTER ROLE $r NOLOGIN; "; done
    psql_admin "$sql" >/dev/null
    psql_admin "SELECT count(pg_catalog.pg_terminate_backend(pid)) FROM pg_catalog.pg_stat_activity
                WHERE datname = pg_catalog.current_database() AND pid <> pg_catalog.pg_backend_pid()
                  AND usename = ANY ($(sql_names $roles))" >/dev/null
}

unfence_logins() {   # LOGIN again for exactly the roles this run set NOLOGIN
    local roles; roles=$(cat "$ROLLBACK_DIR/state/fenced-roles" 2>/dev/null) || return 1
    [[ -n $roles ]] || return 0
    local sql="" r
    for r in $roles; do sql+="ALTER ROLE $r LOGIN; "; done
    psql_admin "$sql" >/dev/null
}

fence_holds() {   # every recorded role NOLOGIN and no non-superuser session in this database
    local roles n
    roles=$(cat "$ROLLBACK_DIR/state/fenced-roles")
    if [[ -n $roles ]]; then
        n=$(psql_ro "SELECT count(*) FROM pg_catalog.pg_roles WHERE rolcanlogin AND rolname = ANY ($(sql_names $roles))")
        [[ $n == 0 ]] || { log "fence: $n fenced role(s) can log in again"; return 1; }
    fi
    # '-' means none; an empty answer means the query failed (this function may run where errexit is off).
    n=$(foreign_sessions)
    [[ $n == - ]] || { log "fence: sessions of [${n:-unknown: the check failed}] are open in $DB_NAME"; return 1; }
}

release_processes() {   # processes whose working directory is inside a release directory
    local proc cwd
    for proc in /proc/[0-9]*; do
        cwd=$(readlink "$proc/cwd" 2>/dev/null) || continue
        case $cwd in "$OLD_RELEASE"|"$OLD_RELEASE"/*|"$NEW_RELEASE"|"$NEW_RELEASE"/*) echo "${proc#/proc/}" ;; esac
    done
}

# ---------------------------------------------------------------- the release pointer and rollback
readonly POINTER_SUFFIX=-kalillac-active-release.conf
state_get() { sed -n "/^$1=/{s/^$1=//p;q;}" "$ROLLBACK_DIR/state/state.txt"; }

# Put the drop-ins back exactly as recorded before activation (from the byte copy in ROLLBACK_DIR).
# Needs OLD_POINTER, NEW_POINTER, ROLLBACK_DIR.
restore_pointer() {
    local saved=$ROLLBACK_DIR/systemd/old-pointer.conf tmp=$DROPIN_DIR/.kalillac-restore-$$.tmp
    [[ -f $saved ]] || { log "ROLLBACK: saved pointer $saved missing"; return 1; }
    if [[ $NEW_POINTER != "$OLD_POINTER" ]]; then rm -f -- "$NEW_POINTER" || return 1; fi
    [[ -z ${POINTER_TMP:-} ]] || rm -f -- "$POINTER_TMP"   # only this activation's own temporary file
    cp -p -- "$saved" "$tmp" && mv -T -- "$tmp" "$OLD_POINTER" || return 1
    cmp -s -- "$saved" "$OLD_POINTER" && [[ ! -e $NEW_POINTER || $NEW_POINTER == "$OLD_POINTER" ]]
}

# rollback_to_previous <restart: yes|no>
# Restores the previous drop-ins, reloads systemd, proves the effective unit is the previous release
# again and then either restarts and proves the previous release is what runs (yes), or proves the
# original, never-restarted process is still the one serving (no). Returns 0 only when every check
# holds. Needs OLD_* state (incl. OLD_CEILING_HASH), ROLLBACK_DIR, OLD_POINTER, NEW_POINTER.
rollback_to_previous() {
    local restart=$1 ok=1 pid ref
    log "ROLLBACK: restoring drop-ins from $ROLLBACK_DIR"
    if restore_pointer; then log "ROLLBACK: pointer restored: $OLD_POINTER"; else log "ROLLBACK: pointer restore FAILED"; ok=0; fi
    systemctl daemon-reload || { log "ROLLBACK: daemon-reload FAILED"; ok=0; }
    if [[ "$(dropin_snapshot 2>/dev/null)" == "$(cat "$ROLLBACK_DIR/state/dropins.before")" ]]; then
        log "ROLLBACK: drop-ins identical to before activation"
    else log "ROLLBACK: drop-ins differ from before activation"; ok=0; fi
    if (verify_effective_unit "$OLD_RELEASE"); then log "ROLLBACK: effective WorkingDirectory and ExecStart are $OLD_RELEASE again"
    else ok=0; fi
    [[ "$(unit_fingerprint)" == "$BEFORE_UNIT_FP" ]] || { log "ROLLBACK: other unit settings differ from before"; ok=0; }
    local approved=$ROLLBACK_DIR/state/env.approved
    if [[ $restart == yes ]]; then
        # Never restart the previous release under a configuration other than the approved one.
        if ((ok)) && ! (env_check - "$approved"); then
            log "ROLLBACK: NOT restarting $OLD_RELEASE: its next start would not use the approved configuration"
            ok=0
        fi
        if ((ok)); then
            ref=$(main_pid)
            log "ROLLBACK: restarting $SERVICE"
            systemctl restart "$SERVICE" || { log "ROLLBACK: restart command failed"; ok=0; }
            if wait_healthy "$OLD_RELEASE/candidate" new "$ref"; then pid=$HEALTHY_PID; log "ROLLBACK: healthy, pid $pid"
            else ok=0; pid=$(main_pid); fi
            if ((ok)) && ! (env_check "$pid" "$approved"); then log "ROLLBACK: the restarted process's configuration is not the approved one"; ok=0; fi
        else
            log "ROLLBACK: NOT restarting: the unit is not verifiably back on $OLD_RELEASE with the approved configuration"; pid=$(main_pid)
        fi
    else
        pid=$OLD_PID
        if wait_healthy "$OLD_RELEASE/candidate" same "$OLD_PID"; then log "ROLLBACK: no restart was needed; original pid $OLD_PID still serving"
        else ok=0; fi
        (env_check "$OLD_PID" "$approved") \
            || log "ROLLBACK: WARNING: the running process is unchanged, but its NEXT start would not use the approved configuration (pending change above)"
    fi
    if ((ok)) && (verify_running "$pid" "$OLD_RELEASE" "$PREVIOUS_COMMIT" "$PREVIOUS_APP_BLOB"); then
        log "ROLLBACK: running process $pid is $OLD_RELEASE at $PREVIOUS_COMMIT (tracked files exact)"
    else ok=0; fi
    if ((ok)) && [[ "$(sha256 "$OLD_RELEASE/$LAUNCHER_NAME")" == "$OLD_LAUNCHER_SHA" ]]; then :; else ok=0; fi
    if ((ok)) && [[ "$(config_hash "$pid")" == "$OLD_CONFIG_HASH" ]] && (verify_flags "$pid") \
        && [[ "$(ceiling_hash "$pid")" == "$OLD_CEILING_HASH" ]] && (verify_ceilings "$pid"); then
        log "ROLLBACK: configuration identical to before; feature flags as required; provider ceilings enabled and unchanged"
    else ok=0; fi
    if ((ok)) && listener_owned_by "$pid" && health_ok; then log "ROLLBACK: local health $HEALTH_BODY from pid $pid"; else ok=0; fi
    if [[ "$(webroot_hash)" == "$OLD_WEBROOT_HASH" ]]; then log "ROLLBACK: web root unchanged"; else log "ROLLBACK: web root differs"; ok=0; fi
    ((ok))
}

# ---------------------------------------------------------------- the pointer swap (activate.sh, window.sh)
names_in_order() { local p; for p in "$@"; do basename "$p"; done; }

# plan_pointer_swap: from LIVE_POINTER (identify_live), OLD_PID, TS and ROLLBACK_DIR, sets OLD_POINTER,
# DROPINS, NEW_POINTER, EXPECTED_DROPINS, POINTER_TMP, BEFORE_DROPINS, BEFORE_UNIT_FP and OLD_CEILING_HASH.
# Changes nothing.
plan_pointer_swap() {
    # The effective release pointer (identify_live: the last drop-in assigning WorkingDirectory or
    # ExecStart, recognised exactly). Drop-ins loaded after it, such as provider-ceilings.conf, assign
    # neither key; they are kept byte-for-byte and must still load after the new pointer.
    OLD_POINTER=$LIVE_POINTER
    mapfile -t DROPINS < <(dropin_paths)
    idx=-1
    local i path old_base zs
    for i in "${!DROPINS[@]}"; do [[ ${DROPINS[$i]} == "$OLD_POINTER" ]] && idx=$i; done
    ((idx >= 0)) || die "the effective pointer is not among the loaded drop-ins"
    for path in "${DROPINS[@]:idx+1}"; do
        ! dropin_sets_exec "$path" || die "$path assigns WorkingDirectory/ExecStart after the pointer"
        log "later drop-in kept byte-for-byte and still loaded after the pointer: $(basename "$path") (assigns: $(dropin_keys "$path"))"
    done
    # Stable pointer name at exactly the old pointer's place in the load order: same z prefix, fixed
    # suffix. Later releases rewrite it in place, so no per-release override accumulates.
    old_base=$(basename "$OLD_POINTER")
    if [[ $old_base =~ ^z+${POINTER_SUFFIX//./\\.}$ ]]; then
        NEW_POINTER=$OLD_POINTER
    else
        zs=${old_base%%[!z]*}
        ((${#zs} > 0)) || die "the current pointer name $old_base has no z prefix; no stable name can take its place"
        NEW_POINTER=$DROPIN_DIR/$zs$POINTER_SUFFIX
        [[ ! -e $NEW_POINTER ]] || die "$NEW_POINTER already exists but is not the effective pointer"
        for path in "${DROPINS[@]}"; do [[ $(basename "$path") != "$(basename "$NEW_POINTER")" ]] || die "a drop-in named $(basename "$NEW_POINTER") is already loaded"; done
    fi
    EXPECTED_DROPINS=("${DROPINS[@]}")
    EXPECTED_DROPINS[idx]=$NEW_POINTER
    # systemd applies drop-ins in file-name order. Refuse unless the current order is plain byte order
    # and the new name keeps every drop-in where it was (verified again from systemd after the reload).
    [[ "$(names_in_order "${DROPINS[@]}")" == "$(names_in_order "${DROPINS[@]}" | LC_ALL=C sort)" ]] \
        || die "the loaded drop-ins are not in byte order of their names; cannot predict where a new pointer would load"
    [[ "$(names_in_order "${EXPECTED_DROPINS[@]}")" == "$(names_in_order "${EXPECTED_DROPINS[@]}" | LC_ALL=C sort)" ]] \
        || die "the stable pointer name $(basename "$NEW_POINTER") would not take the current pointer's place in the load order"
    POINTER_TMP=$DROPIN_DIR/.kalillac-active-release-$TS.tmp
    BEFORE_DROPINS=$(dropin_snapshot)
    BEFORE_UNIT_FP=$(unit_fingerprint)
    OLD_CEILING_HASH=$(ceiling_hash "$OLD_PID")
    [[ ! -e $ROLLBACK_DIR && ! -e $POINTER_TMP ]] || die "a target path already exists"
    log "effective pointer: $OLD_POINTER -> $OLD_RELEASE (drop-in $((idx + 1)) of ${#DROPINS[@]})"
    log "new pointer:       $NEW_POINTER -> $NEW_RELEASE, same position ($([[ $NEW_POINTER == "$OLD_POINTER" ]] && echo 'rewritten in place' || echo 'replaces the legacy per-release pointer; drop-in count unchanged'))"
}

# write_activation_state: the rollback directory (drop-in copies, state.txt, the new pointer, the approved
# next-start configuration). No production change. Needs everything plan_pointer_swap sets, and the OLD_*
# facts and NEW_RELEASE.
write_activation_state() {
    install -d -m 700 "$ROLLBACK_PARENT"
    install -d -m 700 "$ROLLBACK_DIR" "$ROLLBACK_DIR/systemd" "$ROLLBACK_DIR/systemd/all" "$ROLLBACK_DIR/state"
    local i=0 path
    for path in "${DROPINS[@]}"; do i=$((i + 1)); cp -p -- "$path" "$ROLLBACK_DIR/systemd/all/$(printf '%02d' $i)-$(basename "$path")"; done
    cp -p -- "$OLD_POINTER" "$ROLLBACK_DIR/systemd/old-pointer.conf"
    printf '%s\n' "$BEFORE_DROPINS" >"$ROLLBACK_DIR/state/dropins.before"
    {
        echo "timestamp=$TS"
        echo "service=$SERVICE"
        echo "release_commit=$RELEASE_COMMIT"
        echo "previous_commit=$PREVIOUS_COMMIT"
        echo "old_pid=$OLD_PID"
        echo "old_release=$OLD_RELEASE"
        echo "old_launcher_sha256=$OLD_LAUNCHER_SHA"
        echo "old_config_sha256=$OLD_CONFIG_HASH"
        echo "old_ceiling_sha256=$OLD_CEILING_HASH"
        echo "old_webroot_sha256=$OLD_WEBROOT_HASH"
        echo "old_pointer=$OLD_POINTER"
        echo "new_pointer=$NEW_POINTER"
        echo "new_release=$NEW_RELEASE"
        echo "unit_fingerprint=$BEFORE_UNIT_FP"
    } >"$ROLLBACK_DIR/state/state.txt"
    {
        printf '# Kalillac AI active release pointer. Managed by deploy/release/activate.sh; do not edit by hand.\n'
        printf '# release=%s previous=%s activated=%s\n' "$RELEASE_COMMIT" "$PREVIOUS_COMMIT" "$TS"
        pointer_body "$NEW_RELEASE"
    } >"$ROLLBACK_DIR/systemd/new-pointer.conf"
    # The approved next-start configuration (names and per-variable hashes; no value): rollback
    # restarts and post-restart checks are compared with it.
    env_check "$OLD_PID" "" "$ROLLBACK_DIR/state/env.approved"
}

# install_pointer: the first production change; the new pointer replaces the old one in place.
install_pointer() {
    cp -- "$ROLLBACK_DIR/systemd/new-pointer.conf" "$POINTER_TMP"
    chown --reference="$OLD_POINTER" -- "$POINTER_TMP"
    chmod --reference="$OLD_POINTER" -- "$POINTER_TMP"
    if [[ $NEW_POINTER != "$OLD_POINTER" ]]; then
        install -d -m 700 "$ROLLBACK_DIR/systemd/displaced"
        mv -T -- "$OLD_POINTER" "$ROLLBACK_DIR/systemd/displaced/$(basename "$OLD_POINTER")"
    fi
    mv -T -- "$POINTER_TMP" "$NEW_POINTER"
    cmp -s -- "$ROLLBACK_DIR/systemd/new-pointer.conf" "$NEW_POINTER" || die "installed pointer differs"
    log "pointer installed: $NEW_POINTER"
}

# verify_pointer_reloaded: after daemon-reload, systemd loads exactly the planned drop-ins, the new
# pointer is effective and nothing else changed. The running process (if any) is not touched.
verify_pointer_reloaded() {   # verify_pointer_reloaded [expected main pid]
    verify_effective_unit "$NEW_RELEASE"
    [[ "$(dropin_paths)" == "$(printf '%s\n' "${EXPECTED_DROPINS[@]}")" ]] \
        || die "systemd's loaded drop-ins are not exactly the previous ones with the pointer replaced in place"
    [[ "$(effective_pointer)" == "$NEW_POINTER" ]] || die "the effective pointer is not $NEW_POINTER"
    [[ "$(dropin_snapshot | grep -vF "  $NEW_POINTER" || true)" == "$(printf '%s\n' "$BEFORE_DROPINS" | grep -vF "  $OLD_POINTER" || true)" ]] \
        || die "drop-ins other than the pointer changed"
    [[ "$(unit_fingerprint)" == "$BEFORE_UNIT_FP" ]] || die "unit settings other than WorkingDirectory/ExecStart changed"
    [[ "$(main_pid)" == "${1:-$OLD_PID}" ]] || die "the main process changed during reload"
    log "effective unit verified BEFORE restart: WorkingDirectory=$NEW_CWD; ExecStart=$(launch_cmd "$NEW_RELEASE") (single entry);"
    log "  all other drop-ins byte-identical and in the same order; other unit settings unchanged"
}

# ---------------------------------------------------------------- the stage marker
readonly STAGE_MARKER=kalillac-staged
# verify_staged <release dir> <launcher sha256>: produced by stage.sh for this commit and launcher,
# with the same ownership as the previous release.
verify_staged() {
    local marker=$1/.git/$STAGE_MARKER
    [[ -f $marker && ! -L $marker ]] || die "$1 was not produced by stage.sh (no stage marker)"
    grep -qxF "release_commit=$RELEASE_COMMIT" "$marker" || die "$1 was staged for another commit"
    grep -qxF "launcher_sha256=$2" "$marker" || die "$1 was staged with another launcher"
    grep -qxF "owner=$(stat -c '%U:%G' "$1/candidate")" "$marker" || die "$1 ownership changed since staging"
}
