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
# A staging environment (ENVIRONMENT_KIND=staging, named by KALILLAC_DEPLOY_ENV) rehearses production on a server
# of its own: every production safeguard applies (traffic fence, process isolation, encryption at rest), and
# everything it owns is its own (service, paths, credentials, database, deployment, public origin).
readonly STAGING_SERVICE_RE='^kalillac-rehearsal-[a-z0-9-]+\.service$'
readonly STAGING_FILES=/srv/kalillac-rehearsal STAGING_SECRETS=/etc/kalillac-rehearsal
readonly PRODUCTION_HOSTS_RE='^(www\.)?kalillac\.(ai|com)$'
readonly CONFIG_VARS='^(KALILLAC_|OPENAI_|BRAVE_|TAVILY_|GROQ_|STRIPE_|RESEND_|CREDENTIALS_DIRECTORY=)'

log()  { printf '[%s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
# Production and staging require every safeguard; only a disposable test environment may go without them.
strict_environment() { [[ $ENVIRONMENT_KIND == production || $ENVIRONMENT_KIND == staging ]]; }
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
    ?WRITER_UNITS ?DB_FENCE_ROLES ?MIGRATION_DB_ROLE ?MIGRATION_OWNER_ROLE ?MIGRATION_OS_USER ?MIGRATION_ENV_FILE ?MIGRATION_LOCK_TIMEOUT
    ?MIGRATION_STATEMENT_TIMEOUT ?RECOVERY_TOOL ?RECOVERY_COLLECTION ?RECOVERY_ALLOWED_SIGNERS ?RECOVERY_IDENTITY
    ?RECOVERY_CUSTODY ?ENCRYPTED_PATHS ?RECOVERY_OPERATOR_SIGNERS ?REHEARSAL_RECEIPT ?REHEARSAL_MAX_AGE_DAYS
    ?RECOVERY_OS_USER ?BACKUP_SOURCE_PROFILE ?BACKUP_RECIPIENTS ?BACKUP_SIGNING_KEY ?BACKUP_FILES_ROOT ?BACKUP_RO_MOUNT
    ?BACKUP_QUIET_UNITS ?BACKUP_ATTESTATION_KEY ?BACKUP_MAX_FENCE_SECONDS ?OPS_USER ?OPS_STATE_DIR
    ?POST_MIGRATION_LOGIN_ROLES ?RUNTIME_CREDENTIALS ?EDGE_USER ?V1_TRANSITION_ENV_FILE ?DEPLOYMENT_ID
    ?EDGE_ACCESS_CREDENTIAL ?RECOVERY_TARGET ?RECOVERY_FILES_ROOT ?REGISTRATION_PROTECTED_DIR ?REGISTRATION_ROLE)
readonly RELEASE_KEYS=(RELEASE_COMMIT RELEASE_SHORT RELEASE_TITLE PREVIOUS_COMMIT PREVIOUS_SHORT
    APP_BLOB PREVIOUS_APP_BLOB IDENTICAL_PATHS MIGRATION_HEAD DB_REVISION EMPTY_TABLES
    FLAGS_OFF FLAGS_ON FLAG_VALUES OPENAI_MODEL_ALLOWED INACTIVE_GET INACTIVE_POST INACTIVE_PREFIXES
    ?PREVIOUS_DB_REVISION ?WEBROOT_POLICY)

# staging_environment_ok: a staging environment is production's configuration with nothing of production's: its
# own kalillac-rehearsal-* service, files under $STAGING_FILES, secrets under $STAGING_SECRETS, a kalillac_rehearsal*
# database, a rehearsal-* deployment and an https origin that is not a production host, on a server where the
# production service is not installed. The production safeguards are required as in production (EDGE_USER for the
# traffic fence, the import preflight, the peer database check); none is skipped.
staging_environment_ok() {
    local key value entry host
    [[ $SERVICE =~ $STAGING_SERVICE_RE && $SERVICE != "$PRODUCTION_SERVICE" ]] \
        || die "a staging environment must use its own kalillac-rehearsal-* service (got $SERVICE)"
    [[ $APP_PREFLIGHT == import && $DB_CHECK == psql-peer ]] \
        || die "staging requires APP_PREFLIGHT=import and DB_CHECK=psql-peer, as production does"
    [[ -n $EDGE_USER ]] || die "staging requires EDGE_USER (the web server's worker user): the traffic fence is never skipped"
    [[ $PUBLIC_BASE =~ ^https://([a-z0-9.-]+)(:[0-9]+)?$ ]] || die "staging requires PUBLIC_BASE=https://<its own host>"
    host=${BASH_REMATCH[1]}
    [[ ! $host =~ $PRODUCTION_HOSTS_RE ]] || die "staging PUBLIC_BASE must not be a production host ($host)"
    # Its own kalillac_rehearsal* database or, after a recovery, the database deploy/recovery restored a staging
    # point into: kalillac_dr_<16 hex>, accepted only with the target it was registered for (under $STAGING_FILES,
    # its identity file naming exactly this database) and the served copy of that point's FileStore.
    if [[ $DB_NAME =~ ^kalillac_dr_[0-9a-f]{16}$ ]]; then
        [[ -n $RECOVERY_TARGET && -n $RECOVERY_FILES_ROOT ]] \
            || die "staging DB_NAME $DB_NAME is a recovery target's database: RECOVERY_TARGET and RECOVERY_FILES_ROOT are required"
    elif [[ ! $DB_NAME =~ ^kalillac_rehearsal[a-z0-9_]{0,40}$ ]]; then
        die "staging DB_NAME must be its own kalillac_rehearsal* database, or a registered kalillac_dr_* recovery target"
    fi
    [[ $DEPLOYMENT_ID =~ ^rehearsal-[A-Za-z0-9._-]{1,54}$ ]] || die "staging DEPLOYMENT_ID must be its own rehearsal-* identifier"
    for key in RELEASE_PARENT ROLLBACK_PARENT VENV WEBROOT OPS_STATE_DIR BACKUP_FILES_ROOT BACKUP_RO_MOUNT RECOVERY_COLLECTION \
               REHEARSAL_RECEIPT RECOVERY_TARGET RECOVERY_FILES_ROOT REGISTRATION_PROTECTED_DIR; do
        value=${!key}
        [[ -z $value && $key != RELEASE_PARENT && $key != ROLLBACK_PARENT && $key != VENV && $key != WEBROOT ]] && continue
        [[ $value == "$STAGING_FILES"/* && $value != *..* ]] || die "staging $key must lie under $STAGING_FILES (got ${value:-nothing})"
    done
    # Its own recovery keys, signers and backup source: a staging recovery point can never be read or signed with
    # production's, and production's can never be restored here.
    for key in MIGRATION_ENV_FILE V1_TRANSITION_ENV_FILE RECOVERY_IDENTITY RECOVERY_CUSTODY RECOVERY_ALLOWED_SIGNERS \
               RECOVERY_OPERATOR_SIGNERS BACKUP_SOURCE_PROFILE BACKUP_RECIPIENTS BACKUP_SIGNING_KEY BACKUP_ATTESTATION_KEY \
               EDGE_ACCESS_CREDENTIAL; do
        value=${!key}
        [[ -z $value || ( $value == "$STAGING_SECRETS"/* && $value != *..* ) ]] || die "staging $key must lie under $STAGING_SECRETS"
    done
    # Staging's origin answers only through Cloudflare Access: the public checks and the fence proof authenticate
    # with an Access service token (never a public bypass), read by curl from this root-only file.
    [[ -n $EDGE_ACCESS_CREDENTIAL ]] \
        || die "staging requires EDGE_ACCESS_CREDENTIAL (its Access service token): the public checks never use a bypass"
    for entry in $RUNTIME_CREDENTIALS; do
        [[ ${entry#*:} == "$STAGING_SECRETS"/* ]] || die "staging RUNTIME_CREDENTIALS must lie under $STAGING_SECRETS (got $entry)"
    done
    # The launcher runs after systemd's start checks (the staging guard's provider_gate.py startcheck). On staging it
    # may add no credential or setting at all: a billable key reaches the process only through the unit, where the
    # financial admission sees it. Production's launcher-supplied key (LAUNCHER_ENV_VARS) is unaffected.
    local launcher_name
    for launcher_name in ${LAUNCHER_ENV_VARS-}; do
        [[ ! $launcher_name =~ ^(KALILLAC_|OPENAI_|BRAVE_|TAVILY_|GROQ_|STRIPE_|RESEND_) ]] \
            || die "staging LAUNCHER_ENV_VARS may not contain $launcher_name: on staging every credential comes from the unit"
    done
    if [[ $DB_NAME == kalillac_dr_* ]]; then
        recovery_target_registered || die "staging DB_NAME $DB_NAME is not the database of the registered recovery target $RECOVERY_TARGET"
    fi
    staging_host_isolated
}
# deploy/recovery's own registration of RECOVERY_TARGET names DB_NAME (restore_binding.py target, read-only).
recovery_target_registered() {
    local out
    out=$("$SYSTEM_PYTHON" -I -B "$KD_DIR/restore_binding.py" target "$RECOVERY_TARGET" --database "$DB_NAME" 2>&1) \
        || { log "recovery target: ${out##*$'\n'}"; return 1; }
    log "recovery target: $RECOVERY_TARGET registered for $DB_NAME (${out#target=})"
}
# The production service must not be installed where staging runs (a unit file or a loaded unit of that name).
staging_host_isolated() {
    local state
    state=$(systemctl show -p LoadState --value -- "$PRODUCTION_SERVICE" 2>/dev/null) \
        || die "staging: cannot ask systemd whether $PRODUCTION_SERVICE is installed on this host"
    [[ $state == not-found ]] || die "staging must run on a server of its own: $PRODUCTION_SERVICE is $state on this host"
}

# One process with one worker: the request and recovery throttles and the file locks are in-process
# (candidate/ACCOUNT_RECOVERY.md). The approved argv (PROCESS_ARGV) names `--workers 1` exactly once and nothing
# that adds a worker or a reloader; every tool refuses any other, and the running process is compared with it
# argument by argument (verify_running), so a second worker never starts or passes unnoticed.
single_worker_argv_ok() {
    local arg prev="" workers=0
    for arg in "$@"; do
        case $arg in
            --workers) ;;
            --workers=*|-w|-w*|--reload|--reload=*|--reload-*) die "PROCESS_ARGV must run one worker without reload (got $arg)" ;;
        esac
        if [[ $prev == --workers ]]; then
            [[ $arg == 1 ]] || die "PROCESS_ARGV must run one worker (got --workers $arg)"
            ((++workers))
        fi
        prev=$arg
    done
    [[ $prev != --workers ]] || die "PROCESS_ARGV ends with --workers and no count"
    ((workers == 1)) || die "PROCESS_ARGV must name --workers 1 exactly once: production runs one process with one worker"
}

load_all_conf() {
    local env_file=${KALILLAC_DEPLOY_ENV:-$KD_DIR/production.env}
    load_conf "$env_file" "${ENV_KEYS[@]}"
    load_conf "$KD_DIR/release.env" "${RELEASE_KEYS[@]}"
    ENV_FILE=$env_file
    # A test environment can never be mistaken for production and vice versa.
    STAGING_ENV_VALIDATED=0
    if [[ -n ${KALILLAC_DEPLOY_ENV:-} && $ENVIRONMENT_KIND == staging ]]; then
        staging_environment_ok
        STAGING_ENV_VALIDATED=1
    elif [[ -n ${KALILLAC_DEPLOY_ENV:-} ]]; then
        [[ $ENVIRONMENT_KIND == disposable-test ]] || die "KALILLAC_DEPLOY_ENV may only name a disposable-test or staging environment"
        [[ $SERVICE =~ ^kalillac-deploytest-[a-z0-9-]+\.service$ ]] || die "a test environment must use a kalillac-deploytest-* service"
        [[ $RELEASE_PARENT != /opt && $ROLLBACK_PARENT != /opt/* && $VENV != /opt/* && $WEBROOT != /var/www/* ]] \
            || die "a test environment must not use production paths"
    else
        [[ $ENVIRONMENT_KIND == production && $SERVICE == "$PRODUCTION_SERVICE" ]] || die "production.env is not the production environment"
        [[ $APP_PREFLIGHT == import && $DB_CHECK == psql-peer && -n $PUBLIC_BASE ]] \
            || die "production requires APP_PREFLIGHT=import, DB_CHECK=psql-peer and PUBLIC_BASE"
        [[ -z $EDGE_ACCESS_CREDENTIAL ]] || die "production's public site is not behind Access: EDGE_ACCESS_CREDENTIAL must be empty"
        [[ $RECOVERY_TARGET != "$STAGING_FILES"/* && $RECOVERY_FILES_ROOT != "$STAGING_FILES"/* ]] \
            || die "production never serves a staging recovery target"
    fi
    local path_key
    for path_key in EDGE_ACCESS_CREDENTIAL RECOVERY_TARGET RECOVERY_FILES_ROOT; do
        [[ -z ${!path_key} || ( ${!path_key} =~ ^/[A-Za-z0-9._/-]+$ && ${!path_key} != *..* ) ]] \
            || die "$path_key must be an absolute path"
    done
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
    [[ $DB_SCHEMA =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || die "DB_SCHEMA must be a plain schema name"
    for role in $POST_MIGRATION_LOGIN_ROLES; do
        [[ $role =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || die "POST_MIGRATION_LOGIN_ROLES: invalid role $role"
    done
    for path in $RUNTIME_CREDENTIALS; do
        [[ $path =~ ^[a-z_][a-z0-9_]{0,62}:/[A-Za-z0-9._/-]+$ && $path != *..* ]] \
            || die "RUNTIME_CREDENTIALS: expected <role>:<absolute path>, got $path"
    done
    [[ -z $EDGE_USER || $EDGE_USER =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || die "EDGE_USER must be a user name"
    [[ -z $DEPLOYMENT_ID || $DEPLOYMENT_ID =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || die "DEPLOYMENT_ID must be a plain identifier"
    [[ -z $V1_TRANSITION_ENV_FILE || ( $V1_TRANSITION_ENV_FILE == /* && $V1_TRANSITION_ENV_FILE != *[[:space:]]* ) ]] \
        || die "V1_TRANSITION_ENV_FILE must be an absolute path without spaces"
    VENV_PYTHON=$VENV/bin/python3
    # The approved server process: the launcher replaces itself (exec) with exactly this argv. It
    # must start with the venv interpreter and bind exactly LISTEN_HOST and LISTEN_PORT.
    local -a argv; read -r -a argv <<<"$PROCESS_ARGV"
    [[ ${argv[0]:-} == "$VENV/bin/python3" ]] || die "PROCESS_ARGV must start with $VENV/bin/python3"
    [[ " $PROCESS_ARGV " == *" --host $LISTEN_HOST "* && " $PROCESS_ARGV " == *" --port $LISTEN_PORT "* ]] \
        || die "PROCESS_ARGV must bind --host $LISTEN_HOST --port $LISTEN_PORT"
    [[ $PROCESS_ARGV != *"$RELEASE_PARENT/$RELEASE_PREFIX"* ]] || die "PROCESS_ARGV must not name a release directory (the release is the process cwd)"
    single_worker_argv_ok "${argv[@]}"
    # Names the launcher may add or override (their values are not systemd's to compare). A flag,
    # ceiling, model or interpreter-control name can never be launcher-supplied: those must come
    # from systemd's configuration, where the next-start check can see them.
    local name pair
    for name in $LAUNCHER_ENV_VARS; do
        [[ $name =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "LAUNCHER_ENV_VARS: invalid name $name"
        [[ ! $name =~ ^(KALILLAC_|OPENAI_|PYTHON|LD_|UVICORN_) && $name != PATH && $name != WEB_CONCURRENCY ]] \
            || die "LAUNCHER_ENV_VARS may not contain $name"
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
    INACTIVE_GET INACTIVE_POST INACTIVE_PREFIXES ?PROFILE_CHANGES ?PROFILE_V1_LATCH ?PROFILE_IMPORTS ?PROFILE_AI_BEHAVIOUR)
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
    # V1 account security runs only against an active latch bound to this deployment and release.
    if [[ " $PROFILE_POLICY_FLAGS_ON " == *" KALILLAC_V1_ACCOUNT_SECURITY_ENABLED "* ]]; then
        [[ $PROFILE_V1_LATCH == active ]] || die "a profile with KALILLAC_V1_ACCOUNT_SECURITY_ENABLED on must state PROFILE_V1_LATCH=active"
    else
        [[ -z $PROFILE_V1_LATCH ]] || die "PROFILE_V1_LATCH is only for a profile with V1 account security on"
    fi
    for name in $PROFILE_IMPORTS; do
        [[ $name =~ ^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)*$ ]] || die "PROFILE_IMPORTS: $name is not a module name"
    done
    [[ -z $PROFILE_AI_BEHAVIOUR || $PROFILE_AI_BEHAVIOUR == owner-supervised ]] || die "PROFILE_AI_BEHAVIOUR must be empty or owner-supervised"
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
    for tool in git systemctl busctl flock curl sha256sum cmp comm sed awk grep sort tr readlink stat ss runuser find install mktemp pgrep; do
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
    # The launcher is excluded: verify_launcher requires it to be exactly what launcher_expected derives.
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

# The launcher: an explicit deployment artifact. Never tracked, owned by root and never writable by the service,
# compared by content. A service that runs as root (no User=) gets LAUNCHER_OWNER LAUNCHER_MODE (root:root 600). A
# service that runs as an unprivileged user (production requires one: verify_process_isolation) must be able to READ
# it and nothing more: root:<the service's group> 640, with that group private to the service user (no other member,
# no other user's primary group), so no other account can read it either.
launcher_expected() {   # prints "<owner:group> <mode>" for this service
    local user group gid others
    user=$(systemctl show -p User --value "$SERVICE" 2>/dev/null) || return 1
    if [[ -z $user || $user == root ]]; then printf '%s' "$LAUNCHER_OWNER $LAUNCHER_MODE"; return 0; fi
    [[ $user =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || return 1
    group=$(systemctl show -p Group --value "$SERVICE" 2>/dev/null) || return 1
    [[ -n $group ]] || group=$(id -gn -- "$user" 2>/dev/null) || return 1
    [[ $group =~ ^[a-z_][a-z0-9_-]{0,31}$ && $group != root ]] || return 1
    gid=$(getent group "$group" | cut -d: -f3) && [[ $gid =~ ^[1-9][0-9]*$ ]] || return 1
    others=$( { getent group "$group" | cut -d: -f4 | tr ',' '\n'; getent passwd | awk -F: -v g="$gid" '$4 == g {print $1}'; } \
              | grep -vx -e "$user" -e '' || true)
    [[ -z $others ]] || { log "the launcher group $group is shared with: $(echo $others)"; return 1; }
    printf 'root:%s 640' "$group"
}
verify_launcher() {   # verify_launcher <release dir> [expected sha256]
    local launcher=$1/$LAUNCHER_NAME want
    expect_file "$launcher"
    want=$(launcher_expected) || die "the launcher's owner and mode cannot be derived from $SERVICE (User=, Group=, a group private to the service user)"
    [[ "$(stat -c '%U:%G %a' "$launcher")" == "$want" ]] || die "$launcher is not $want"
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
# PSQL_ROUTE: empty (the cluster's default socket), or (-h <socket directory> -p <port>), which restore-handoff.sh
# sets to the registered recovery target's after verifying its custody and live cluster: every session then names it.
PSQL_ROUTE=()
psql_ro() { runuser -u "$DB_OS_USER" -- psql -X -A -t -q -v ON_ERROR_STOP=1 ${PSQL_ROUTE[@]+"${PSQL_ROUTE[@]}"} -d "$DB_NAME" \
    -c 'SET default_transaction_read_only = on' -c "$1" 2>/dev/null; }
psql_admin() { runuser -u "$DB_OS_USER" -- psql -X -A -t -q -v ON_ERROR_STOP=1 ${PSQL_ROUTE[@]+"${PSQL_ROUTE[@]}"} -d "$DB_NAME" -c "$1"; }

# The database's recorded revision (read-only; several heads are joined with commas).
db_revision() {
    psql_ro "SELECT string_agg(version_num, ',') FROM $DB_SCHEMA.alembic_version" \
        || die "cannot read $DB_SCHEMA.alembic_version (read-only psql as $DB_OS_USER)"
}

# Read-only database facts. Revision exact: DB_REVISION, or the revision given (a migrating release is
# staged while the database is still at PREVIOUS_DB_REVISION). Financial Safeguards tables empty.
db_check() {   # db_check [expected revision]
    if [[ $DB_CHECK == none ]]; then log "database check SKIPPED (disposable test environment)"; return 0; fi
    local expected=${1:-$DB_REVISION} rev table n empty=0 absent=0
    rev=$(db_revision)
    [[ $rev == "$expected" ]] || die "database revision is '$rev', expected $expected"
    for table in $EMPTY_TABLES; do
        n=$(psql_ro "SELECT to_regclass('$DB_SCHEMA.$table') IS NULL") || die "cannot read the catalog for $DB_SCHEMA.$table"
        # A migrating release names tables its migration creates: absent before the migration counts as empty.
        if [[ $n == t ]]; then
            [[ $expected != "$DB_REVISION" ]] || die "$DB_SCHEMA.$table does not exist at $DB_REVISION"
            absent=$((absent + 1))
            continue
        fi
        n=$(psql_ro "SELECT count(*) FROM $DB_SCHEMA.$table") || die "cannot read $DB_SCHEMA.$table"
        [[ $n == 0 ]] || die "$DB_SCHEMA.$table has $n rows (expected 0 while Financial Safeguards are off)"
        empty=$((empty + 1))
    done
    log "database: revision $rev; $empty Financial Safeguards tables empty, $absent not yet created (read-only check)"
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

# edge_get <path>: one GET through the real public path (PUBLIC_BASE: the CDN, Cloudflare Access where it applies,
# the local web server, then the service). Prints the body, a newline and the HTTP status (000 when no answer).
# A redirect is never followed (--max-redirs 0) and is a failure for every caller: behind Access it is the login
# page, never the service. Behind Access (staging) the request carries the service token as curl reads it from
# EDGE_ACCESS_CREDENTIAL (`-H @file`), so its values are on no command line, in no log, message or state file;
# curl's own diagnostics are discarded for the same reason.
edge_get() {
    local -a access=()
    [[ -z $EDGE_ACCESS_CREDENTIAL ]] || access=(-H "@$EDGE_ACCESS_CREDENTIAL")
    curl -sS --proto '=https' --max-redirs 0 --max-time 20 -H 'Cache-Control: no-cache' "${access[@]}" \
         -w $'\n%{http_code}' "$PUBLIC_BASE$1" 2>/dev/null || true
}
# The Access credential file (preflight): root's alone, a regular file, exactly the two Access header lines.
# Nothing of its content is printed.
edge_access_ready() {
    [[ -n $EDGE_ACCESS_CREDENTIAL ]] || return 0
    local file=$EDGE_ACCESS_CREDENTIAL
    [[ -f $file && ! -L $file && -s $file ]] || die "EDGE_ACCESS_CREDENTIAL $file is not a non-empty regular file"
    [[ "$(stat -c '%U %a' -- "$file")" =~ ^root\ [46]00$ ]] || die "EDGE_ACCESS_CREDENTIAL $file must be owned by root with mode 600 or 400"
    [[ "$(grep -c '' -- "$file")" == 2 && "$(grep -cxE 'CF-Access-Client-Id: [A-Za-z0-9._-]{8,200}' -- "$file")" == 1 \
       && "$(grep -cxE 'CF-Access-Client-Secret: [A-Za-z0-9._-]{16,200}' -- "$file")" == 1 ]] \
        || die "EDGE_ACCESS_CREDENTIAL $file must hold exactly the lines CF-Access-Client-Id: <id> and CF-Access-Client-Secret: <secret>"
}

verify_public() {   # public health and /app/ through the edge (GET only, cache-busted, no redirect)
    [[ -n $PUBLIC_BASE ]] || { log "public checks SKIPPED (disposable test environment)"; return 0; }
    local bust out code key
    bust=kcv=$(date -u +%Y%m%dT%H%M%SZ)
    out=$(edge_get "$HEALTH_PATH?$bust"); code=${out##*$'\n'}
    [[ $code == 200 ]] || die "public health answered HTTP ${code:-000} through the edge (a redirect is refused, never followed)"
    [[ ${out%$'\n'*} == "$HEALTH_BODY" ]] || die "public health body is not $HEALTH_BODY"
    key=$(grep -m1 -oE 'app\.js\?v=[A-Za-z0-9._-]+' "$WEBROOT/app/index.html")
    [[ -n $key ]] || die "web root /app/index.html has no app.js cache key"
    out=$(edge_get "/app/?$bust"); code=${out##*$'\n'}
    [[ $code == 200 ]] || die "public /app/ answered HTTP ${code:-000} through the edge (a redirect is refused, never followed)"
    [[ ${out%$'\n'*} == *"$key"* ]] || die "public /app/ does not reference $key"
}

# ---------------------------------------------------------------- the next-start environment
# env_check <pid | -> [approved snapshot] [snapshot out]: the environment systemd will give the
# NEXT start (envcheck.py: manager environment, Environment=, EnvironmentFile contents as they are
# now) must satisfy the flag and ceiling policy, hold exactly the non-secret NAME=value pairs in ENV_EXPECT
# (the release and deployment binding of commercial activation), equal process <pid>'s environment (except
# per-start and approved launcher-supplied names), and equal the approved snapshot when one is given. With
# [snapshot out], writes the next-start snapshot there (names and per-variable hashes; no value).
# Only variable names are ever printed.
# The staging guard drop-in's three exact ExecStartPre checks (envcheck.py --reviewed-pre staging-guards) are
# admitted only in a staging environment that staging_environment_ok accepted, for its kalillac-rehearsal-*
# service. Anywhere else nothing is admitted: production keeps refusing every ExecStartPre=.
reviewed_pre_set() {
    if [[ ${STAGING_ENV_VALIDATED:-0} == 1 && $ENVIRONMENT_KIND == staging && $SERVICE =~ $STAGING_SERVICE_RE
          && $SERVICE != "$PRODUCTION_SERVICE" ]]; then
        echo staging-guards
    fi
}
env_check() {
    local out
    out=$("$VENV_PYTHON" -I -B "$KD_DIR/envcheck.py" --service "$SERVICE" --reviewed-pre "$(reviewed_pre_set)" --pid "${1#-}" --approved "${2:-}"         --snapshot-out "${3:-}" --flags-off "$FLAGS_OFF" --flags-on "$FLAGS_ON" --flag-values "$FLAG_VALUES"         --model "$OPENAI_MODEL_ALLOWED" --launcher-vars "$LAUNCHER_ENV_VARS" --allow-changes "${ENV_ALLOW_CHANGES:-}" --expect "${ENV_EXPECT:-}" 2>&1)         || { log "$(tail -n 1 <<<"$out")"; die "the next start would not use the approved configuration"; }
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

# A subset of the fence: LOGIN again for exactly these roles, which this run must have fenced; every other
# fenced role stays NOLOGIN (after a migration, a role an old worker uses must not get back in).
unfence_only() {   # unfence_only <role>...
    local roles r sql=""
    roles=$(cat "$ROLLBACK_DIR/state/fenced-roles" 2>/dev/null) || return 1
    for r in "$@"; do
        [[ " $(echo $roles) " == *" $r "* ]] || { log "UNFENCE: $r was not fenced by this run"; return 1; }
        sql+="ALTER ROLE $r LOGIN; "
    done
    [[ -n $sql ]] || return 0
    psql_admin "$sql" >/dev/null
}

# ---------------------------------------------------------------- runtime access bound to the release (window.sh)
# LOGIN comes back after a migration only together with a NEW password for each POST_MIGRATION_LOGIN_ROLES role,
# generated by this window and written only to that role's credential file (RUNTIME_CREDENTIALS: role:/path ...),
# a root-only file that systemd hands (LoadCredential=) to exactly the service and the writer units that run the new
# release. A worker that still holds the previous password (a stale timer, another host, a copied configuration)
# cannot log in again; the database receives only the SCRAM-SHA-256 verifier, on standard input, never the password.
#
# One file per role, and no file reachable under another name: each path must be canonical (no symbolic link in any
# component, no "." or "//"), a regular file with exactly one link (no hard-link alias another unit could load), and
# no two entries the same file (same path or same device and inode). The units that load a file are found through
# every alias systemd would follow: each LoadCredential=/LoadCredentialEncrypted= source in the unit directories is
# resolved (symbolic links, credential-store lookups by name or relative path, a directory that contains the file)
# and compared with the canonical path. A credential file inside a credential store is refused (ImportCredential=
# could hand it to any unit). After the window starts the service (and restarts the writers), each one must be shown
# to run on the rotated file: its EFFECTIVE configuration loads the path, its main process started after the
# rotation, and the copy systemd gave that process is byte-identical to the rotated file.
#
# A mounted copy alone is not evidence of consumption. The effective configuration is read as typed D-Bus properties
# (credential_probe.py unit: busctl --json, never systemctl's text output): exactly one LoadCredential= of the path,
# under the name the application reads (kalillac_db_password for the service's database role), no other source of
# that name (LoadCredential*, SetCredential*, ImportCredential=), no pending daemon-reload, and no Environment=,
# EnvironmentFile= or PassEnvironment= that bypasses the file (KALILLAC_DATABASE_URL, KALILLAC_DB_PASSWORD, PG*).
# The rotation checks the server's stored verifier: the new password matches it and the previous one does not.
# After the start, the service's process environment has no bypass and its database user is the role, and the
# application's own configuration code, on that process's environment and the copy systemd handed it, logs in as
# the role while the previous password is refused by the server (credential_probe.py process, authenticate).
CREDENTIAL_APP_NAME=kalillac_db_password
credential_probe() { "$SYSTEM_PYTHON" -I -B "$KD_DIR/credential_probe.py" "$@"; }      # system python: unit, db-user, scram
credential_probe_app() { "$VENV_PYTHON" -I -B "$KD_DIR/credential_probe.py" "$@"; }   # the release venv: authenticate
UNIT_DIRS="/etc/systemd/system /run/systemd/system /usr/local/lib/systemd/system /usr/lib/systemd/system /lib/systemd/system"
CREDSTORE_DIRS="/etc/credstore /run/credstore /usr/local/lib/credstore /usr/lib/credstore"
runtime_credential_path() {   # runtime_credential_path <role>
    local entry
    for entry in $RUNTIME_CREDENTIALS; do [[ ${entry%%:*} == "$1" ]] && { printf '%s' "${entry#*:}"; return 0; }; done
    return 1
}
runtime_credential_facts() {   # <path>: "<type>|<owner>|<mode>|<links>|<device:inode>" of the path itself (never followed)
    stat -c '%F|%U|%a|%h|%d:%i' -- "$1"
}
runtime_credential_units() {   # <canonical path>: every unit whose unit file or drop-in names or loads that file
    local line file value src real dir store candidates
    {   # Named anywhere (any directive), or loaded under any alias:
        for file in $(grep -rlF -- "$1" $UNIT_DIRS 2>/dev/null); do
            dir=$(basename -- "$(dirname -- "$file")")
            if [[ $dir == *.d ]]; then echo "${dir%.d}"; else basename -- "$file"; fi
        done
    while IFS= read -r line; do
        [[ -n $line ]] || continue
        file=${line%%:*}
        value=${line#*:}; value=${value#*=}
        value=${value%"${value##*[![:space:]]}"}
        if [[ $value == *:* ]]; then src=${value#*:}; else src=${value}; fi
        if [[ $src == /* ]]; then candidates=$src
        else candidates=""; for store in $CREDSTORE_DIRS; do candidates+=" $store/$src"; done; fi
        for src in $candidates; do
            real=$(realpath -m -- "$src" 2>/dev/null) || continue
            [[ $real == "$1" || $1 == "$real"/* ]] || continue
            dir=$(basename -- "$(dirname -- "$file")")
            if [[ $dir == *.d ]]; then echo "${dir%.d}"; else basename -- "$file"; fi
        done
    done < <(grep -rHE '^[[:space:]]*LoadCredential(Encrypted)?=' $UNIT_DIRS 2>/dev/null)
    } | sort -u
}
runtime_app_role() {   # the service's database role from its effective configuration (typed); fails if disabled
    local out
    out=$(credential_probe db-user "${SERVICE%.service}.service" 2>&1) \
        || { log "CREDENTIAL: $(tail -n 1 <<<"$out")"; return 1; }
    [[ $out =~ ^[a-z_][a-z0-9_]{0,62}\ enabled$ ]] \
        || { log "CREDENTIAL: the service's database mode is off: it would consume no rotated credential"; return 1; }
    printf '%s' "${out%% *}"
}
runtime_credential_expectation() {   # <role> <app role>: "<name> <role>" for the service's own database role
    [[ $1 == "$2" ]] && printf '%s %s' "$CREDENTIAL_APP_NAME" "$1"
    return 0
}
runtime_credentials_ok() {   # preflight, read-only
    local role path unit units entry n facts store seen_paths=" " seen_files=" " service=${SERVICE%.service}.service
    local app_role=""
    if [[ -n ${POST_MIGRATION_LOGIN_ROLES// /} ]]; then
        app_role=$(runtime_app_role) || die "the service's database role cannot be read from its effective configuration"
        [[ " $POST_MIGRATION_LOGIN_ROLES " == *" $app_role "* ]] \
            || die "$service logs in as $app_role, which is not in POST_MIGRATION_LOGIN_ROLES: its password would not be rotated"
    fi
    for entry in $RUNTIME_CREDENTIALS; do
        [[ " $POST_MIGRATION_LOGIN_ROLES " == *" ${entry%%:*} "* ]] \
            || die "RUNTIME_CREDENTIALS names ${entry%%:*}, which is not in POST_MIGRATION_LOGIN_ROLES"
    done
    for role in $POST_MIGRATION_LOGIN_ROLES; do
        n=0
        for entry in $RUNTIME_CREDENTIALS; do [[ ${entry%%:*} == "$role" ]] && n=$((n + 1)); done
        ((n == 1)) || die "RUNTIME_CREDENTIALS must name exactly one credential file for $role (it names $n)"
        path=$(runtime_credential_path "$role")
        expect_file "$path"
        [[ ! -L $path && "$(realpath -e -- "$path" 2>/dev/null)" == "$path" ]] \
            || die "$path must be a canonical path: no symbolic link in it, no '.' or '//'"
        facts=$(runtime_credential_facts "$path") || die "cannot read $path"
        [[ $facts =~ ^regular(\ empty)?\ file\|root\|[46]00\|1\|[0-9]+:[0-9]+$ ]] \
            || die "$path must be owned by root with mode 600 or 400: a regular file with exactly one link (no alias)"
        [[ $seen_paths != *" $path "* && $seen_files != *" ${facts##*|} "* ]] \
            || die "$path is the credential file of another POST_MIGRATION_LOGIN_ROLES role: each role needs its own file"
        seen_paths+="$path "; seen_files+="${facts##*|} "
        for store in $CREDSTORE_DIRS; do
            [[ $path != "$store"/* ]] || die "$path is inside the credential store $store, where ImportCredential= could hand it to any unit"
        done
        units=$(runtime_credential_units "$path")
        [[ $'\n'$units$'\n' == *$'\n'"$service"$'\n'* ]] || die "$service does not load $path (LoadCredential=)"
        grep -rqE "^[[:space:]]*LoadCredential=[A-Za-z0-9_.-]+:${path//./[.]}[[:space:]]*$" $UNIT_DIRS 2>/dev/null \
            || die "$path is not handed to the service by a plain LoadCredential= line"
        for unit in $units; do
            [[ $unit == "$service" ]] && continue
            [[ " $WRITER_UNITS " == *" $unit "* || " $WRITER_UNITS " == *" ${unit%.service} "* ]] \
                || die "$unit loads the runtime credential $path but is neither $service nor a writer unit: it would receive the new password"
            writer_may_run_new "$unit" || die "$unit loads the runtime credential $path but would run the previous release"
        done
        # shellcheck disable=SC2046  # the expectation is "<name> <role>" or nothing
        runtime_credential_loaded_as "$service" "$path" $(runtime_credential_expectation "$role" "$app_role") >/dev/null \
            || die "the effective configuration of $service does not load $path as the application's only source (see above)"
    done
}
runtime_credential_loaded_as() {   # <unit> <path> [name role]: the one credential name under which the unit's EFFECTIVE
    local out                      # configuration (typed D-Bus properties) loads path, from no other source
    out=$(credential_probe unit "$1" "$2" ${3:+--name "$3"} ${4:+--role "$4"} 2>&1) \
        || { log "CREDENTIAL: $(tail -n 1 <<<"$out")"; return 1; }
    [[ $out =~ ^[A-Za-z0-9_.-]+$ ]] || { log "CREDENTIAL: unexpected credential name for $2 in $1"; return 1; }
    printf '%s\n' "$out"
}
runtime_credential_copy() {   # <unit> <pid> <name>: the copy systemd gave this invocation (seen from the process itself)
    local copy=/proc/$2/root/run/credentials/$1/$3
    [[ -e $copy ]] || copy=/run/credentials/$1/$3
    printf '%s' "$copy"
}
monotonic_us() { "$SYSTEM_PYTHON" -I -B -c 'import time; print(time.monotonic_ns() // 1000)'; }
runtime_credential_loaders() {   # every unit that loads any runtime credential file (the service and writers, after preflight)
    local role
    for role in $POST_MIGRATION_LOGIN_ROLES; do runtime_credential_units "$(runtime_credential_path "$role")"; done | sort -u
}
runtime_credential_loaders_stopped() {   # before the rotation: nothing that loads a credential file is running
    local unit ok=0
    for unit in $(runtime_credential_loaders); do
        if systemctl is-active --quiet "$unit"; then log "CREDENTIAL: $unit loads a runtime credential and is still running"; ok=1; fi
    done
    return $ok
}
runtime_credential_consumed() {   # <unit> <path> <rotated at, monotonic us> [pid] [name role]: its process runs on
    local unit=$1 path=$2 since=$3 want=${4:-} name=${5:-} role=${6:-} names line state="" pid="" start="" out
    names=$(runtime_credential_loaded_as "$unit" "$path" "$name" "$role") \
        || { log "CREDENTIAL: the effective configuration of $unit does not load $path from exactly one source"; return 1; }
    while IFS= read -r line; do
        case $line in
            ActiveState=*) state=${line#*=} ;;
            MainPID=*) pid=${line#*=} ;;
            ExecMainStartTimestampMonotonic=*) start=${line#*=} ;;
        esac
    done < <(systemctl show "$unit" -p ActiveState -p MainPID -p ExecMainStartTimestampMonotonic 2>/dev/null)
    [[ $state == active && $pid =~ ^[1-9][0-9]*$ && $start =~ ^[0-9]+$ && $since =~ ^[0-9]+$ ]] \
        || { log "CREDENTIAL: $unit is not running a main process whose start can be read (state '$state', pid '$pid')"; return 1; }
    [[ -z $want || $pid == "$want" ]] || { log "CREDENTIAL: $unit runs pid $pid, not the verified $want"; return 1; }
    ((start > since)) || { log "CREDENTIAL: $unit (pid $pid) started before the rotation: it holds the previous password"; return 1; }
    cmp -s -- "$(runtime_credential_copy "$unit" "$pid" "$names")" "$path" \
        || { log "CREDENTIAL: $unit (pid $pid) was not given the rotated $path"; return 1; }
    if [[ -n $role ]]; then   # the application's database role: actual authentication, the previous password refused
        local obsolete=$ROLLBACK_DIR/state/obsolete-$role not_before status=0
        local -a checks
        not_before=$(cat "$ROLLBACK_DIR/state/rotated-epoch" 2>/dev/null) && [[ $not_before =~ ^[0-9]+(\.[0-9]+)?$ ]] \
            || { log "CREDENTIAL: the rotation time was not recorded"; return 1; }
        checks=(--not-before "$not_before")
        [[ -s $obsolete ]] && checks+=(--obsolete "$obsolete")
        out=$(credential_probe_app authenticate "$unit" "$pid" "$role" "$names" \
                "$(proc_cwd "$pid")" "${checks[@]}" 2>&1) || status=$?
        rm -f -- "$obsolete"
        ((status == 0)) || { log "CREDENTIAL: $(tail -n 1 <<<"$out")"; return 1; }
        log "runtime credential: $(tail -n 1 <<<"$out")"
    fi
    log "runtime credential: $unit (pid $pid) runs on the rotated $path"
}
runtime_credentials_consumed() {   # <rotated at> <pid>: the service runs on every rotated file, and authenticates
    local role app_role service=${SERVICE%.service}.service
    app_role=$(runtime_app_role) || return 1
    for role in $POST_MIGRATION_LOGIN_ROLES; do
        # shellcheck disable=SC2046  # the expectation is "<name> <role>" or nothing
        runtime_credential_consumed "$service" "$(runtime_credential_path "$role")" "$1" "$2" \
            $(runtime_credential_expectation "$role" "$app_role") || return 1
    done
}
runtime_credential_writers_settled() {   # <rotated at>: every running writer that loads a credential file runs on the
    local role path unit ok=0 service=${SERVICE%.service}.service    # rotated one; any other is stopped (fail closed)
    for role in $POST_MIGRATION_LOGIN_ROLES; do
        path=$(runtime_credential_path "$role")
        for unit in $(runtime_credential_units "$path"); do
            [[ $unit == "$service" ]] && continue
            systemctl is-active --quiet "$unit" || continue
            runtime_credential_consumed "$unit" "$path" "$1" && continue
            systemctl stop "$unit" && log "CREDENTIAL: stopped $unit: it does not run on the rotated $path" \
                || log "CREDENTIAL: $unit does not run on the rotated $path and could not be stopped"
            ok=1
        done
    done
    return $ok
}
scram_verifier() {   # stdin: the password; stdout: the SCRAM-SHA-256 verifier PostgreSQL stores (a fresh salt)
    "$SYSTEM_PYTHON" -I -B -c 'import base64, hashlib, hmac, os, sys
password = sys.stdin.read().encode()
if not password or password != password.strip():
    raise SystemExit(1)
salt, rounds = os.urandom(16), 4096
salted = hashlib.pbkdf2_hmac("sha256", password, salt, rounds)
client = hmac.new(salted, b"Client Key", "sha256").digest()
server = hmac.new(salted, b"Server Key", "sha256").digest()
b64 = lambda raw: base64.b64encode(raw).decode()
sys.stdout.write("SCRAM-SHA-256$%d:%s$%s:%s" % (rounds, b64(salt), b64(hashlib.sha256(client).digest()), b64(server)))'
}
readonly SCRAM_RE='^SCRAM-SHA-256\$4096:[A-Za-z0-9+/]{22}==\$[A-Za-z0-9+/]{43}=:[A-Za-z0-9+/]{43}=$'
# GET /api/account/registration-contract through process <pid>'s listener: email-first-v1, echoing a fresh nonce.
verify_registration_contract() {
    local nonce out
    nonce=$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')
    out=$(curl -sS --max-time 10 -H "X-Kalillac-Registration-Nonce: $nonce" -w ' %{http_code}' \
          "$LOCAL_BASE/api/account/registration-contract") || return 1
    [[ $out == "{\"contract\":\"email-first-v1\",\"nonce\":\"$nonce\"} 200" ]] \
        || { log "registration contract: ${out:0:120}"; return 1; }
    log "registration contract: email-first-v1 (registration V2 started with the activated database)"
}
# Registration V2 (R-d): once the database's registration activation is recorded, the registration login's password is
# also in REGISTRATION_PROTECTED_DIR/registration-credential.json, the JSON credential registration V2 logs in with
# (format_version, role, database_instance_id, deployment_id, password: 32 random bytes in canonical unpadded
# base64url). That role's new password then takes that form, and the JSON credential is rewritten with it (its other
# fields, owner and mode kept) and moved into place with the LoadCredential file, so the two never disagree and
# registration V2 does not refuse the next start. registration_json_role prints the JSON credential's role, or nothing
# when no activation is recorded; it fails when one is recorded and the credential is missing or unreadable.
REGISTRATION_JSON_NAME=registration-credential.json
REGISTRATION_CREDENTIAL_DEPLOYMENT=""   # never inherited: set only by restore-handoff.sh after its verified preflight
registration_json_role() {
    local state json
    state=$(psql_ro "SELECT CASE WHEN pg_catalog.to_regclass('$DB_SCHEMA.account_registration_activation') IS NULL THEN 'absent'
                     ELSE (SELECT state FROM $DB_SCHEMA.account_registration_activation) END") || return 1
    [[ $state == active_zero_legacy ]] || return 0
    json=${REGISTRATION_PROTECTED_DIR:-}/$REGISTRATION_JSON_NAME
    [[ -n ${REGISTRATION_PROTECTED_DIR:-} && -f $json && ! -L $json ]] \
        || { log "CREDENTIAL: registration V2 is activated but REGISTRATION_PROTECTED_DIR/$REGISTRATION_JSON_NAME is missing" >&2; return 1; }
    "$SYSTEM_PYTHON" -I -B -c 'import json, sys
c = json.loads(open(sys.argv[1], "rb").read())
assert set(c) == {"format_version", "role", "database_instance_id", "deployment_id", "password"} and c["format_version"] == 1
sys.stdout.write(c["role"])' "$json" || { log "CREDENTIAL: $json is not a registration credential" >&2; return 1; }
}
# registration_json_stage <json> <password file> [deployment]: <json>.kalillac-new holding the new password, owner and
# mode kept. With a deployment (restore-handoff.sh only: REGISTRATION_CREDENTIAL_DEPLOYMENT, the recovery deployment
# its preflight verified the operator's signed rebind authorization for) the credential is issued for it; otherwise its
# deployment is kept.
registration_json_stage() {
    "$SYSTEM_PYTHON" -I -B -c 'import json, os, sys
path, password = sys.argv[1], open(sys.argv[2], "rb").read().decode()
c = json.loads(open(path, "rb").read())
c["password"] = password
if len(sys.argv) > 3 and sys.argv[3]:
    c["deployment_id"] = sys.argv[3]
st = os.stat(path)
tmp = path + ".kalillac-new"
if os.path.lexists(tmp):
    os.unlink(tmp)
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
os.write(fd, json.dumps(c, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode())
os.fsync(fd)
os.fchown(fd, st.st_uid, st.st_gid)
os.fchmod(fd, st.st_mode & 0o777)
os.close(fd)' "$1" "$2" "${3:-}"
}
rotate_runtime_credentials() {   # after `migrated`, before LOGIN comes back: a new password per role, for this release
    local role path new verifier stored obsolete reg_role json=""
    date +%s.%N >"$ROLLBACK_DIR/state/rotated-epoch" || { log "CREDENTIAL: cannot record the rotation time"; return 1; }
    reg_role=$(registration_json_role) || return 1
    if [[ -n $reg_role && " $POST_MIGRATION_LOGIN_ROLES " != *" $reg_role "* ]]; then
        log "CREDENTIAL: registration V2 is activated but its login $reg_role is not in POST_MIGRATION_LOGIN_ROLES: it would stay NOLOGIN"
        return 1
    fi
    for role in $POST_MIGRATION_LOGIN_ROLES; do
        path=$(runtime_credential_path "$role") || { log "CREDENTIAL: no credential file for $role"; return 1; }
        new=$path.kalillac-new
        obsolete=$ROLLBACK_DIR/state/obsolete-$role   # the previous password, to show the server refuses it
        rm -f -- "$new" "$obsolete"
        if [[ -s $path ]]; then (umask 077 && cp -- "$path" "$obsolete") || return 1; fi
        if [[ $role == "$reg_role" ]]; then
            json=$REGISTRATION_PROTECTED_DIR/$REGISTRATION_JSON_NAME
            (umask 077 && "$SYSTEM_PYTHON" -I -B -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(32))' >"$new") || return 1
            [[ $(wc -c <"$new") == 43 ]] || { log "CREDENTIAL: could not generate a password for $role"; return 1; }
            registration_json_stage "$json" "$new" "${REGISTRATION_CREDENTIAL_DEPLOYMENT:-}" \
                || { log "CREDENTIAL: the registration JSON credential could not be staged"; return 1; }
        else
            (umask 077 && od -An -tx1 -N32 /dev/urandom | tr -d ' \n' >"$new") || return 1
            [[ $(wc -c <"$new") == 64 ]] || { log "CREDENTIAL: could not generate a password for $role"; return 1; }
        fi
        verifier=$(scram_verifier <"$new") && [[ $verifier =~ $SCRAM_RE ]] \
            || { log "CREDENTIAL: could not derive the verifier for $role"; return 1; }
        runuser -u "$DB_OS_USER" -- psql -X -A -t -q -v ON_ERROR_STOP=1 ${PSQL_ROUTE[@]+"${PSQL_ROUTE[@]}"} -d "$DB_NAME" >/dev/null \
            <<<"ALTER ROLE $role PASSWORD '$verifier';" \
            || { log "CREDENTIAL: the password of $role was not replaced; $new holds the new one"; return 1; }
        stored=$(psql_ro "SELECT rolpassword FROM pg_catalog.pg_authid WHERE rolname = '$role'") \
            && [[ $(credential_probe scram "$new" <<<"$stored") == match ]] \
            || { log "CREDENTIAL: the server's verifier for $role does not accept the new password; $new holds it"; return 1; }
        if [[ -s $obsolete ]]; then
            [[ $(credential_probe scram "$obsolete" <<<"$stored") == nomatch ]] \
                || { log "CREDENTIAL: the server still accepts the previous password of $role"; return 1; }
        fi
        if [[ $role == "$reg_role" ]]; then
            mv -T -- "$json.kalillac-new" "$json" \
                || { log "CREDENTIAL: $role has the new password but $json was not replaced: $json.kalillac-new holds it"; return 1; }
            log "registration V2's JSON credential holds the new password of $role${REGISTRATION_CREDENTIAL_DEPLOYMENT:+, issued for recovery deployment $REGISTRATION_CREDENTIAL_DEPLOYMENT}"
        fi
        mv -T -- "$new" "$path" \
            || { log "CREDENTIAL: $role has the new password but $path was not replaced: $new holds it"; return 1; }
        echo "runtime_credential=$role release=$RELEASE_COMMIT deployment=${DEPLOYMENT_ID:-none}" >>"$ROLLBACK_DIR/state/state.txt"
        log "runtime access of $role bound to $RELEASE_SHORT (${DEPLOYMENT_ID:-no deployment id}): its previous password no longer logs in"
    done
}

# ---------------------------------------------------------------- deployment identity (window.sh, backup-window.sh)
# The cluster and database the tooling fences, as one line:
#   <system identifier> <database oid> <database name> <data directory> <port>
# read as the database OS user through local peer authentication. The migration login, the recovery point, the
# rehearsal and the DR source profile are all bound to it: a revision string or a timestamp alone proves nothing.
readonly DB_IDENTITY_RE='^[1-9][0-9]{0,19} [1-9][0-9]* [a-z_][a-z0-9_]* /[^[:space:]]+ [0-9]{2,5}$'
db_identity() {
    local id
    id=$(psql_ro "SELECT s.system_identifier::text || ' ' || d.oid::text || ' ' || d.datname::text || ' '
                         || pg_catalog.current_setting('data_directory') || ' ' || pg_catalog.current_setting('port')
                  FROM pg_catalog.pg_control_system() s
                  JOIN pg_catalog.pg_database d ON d.datname = pg_catalog.current_database()") || return 1
    [[ $id =~ $DB_IDENTITY_RE ]] || return 1
    printf '%s' "$id"
}
identity_field() { local -a f; read -r -a f <<<"$1"; printf '%s' "${f[$2]}"; }   # 0 system id, 1 oid, 2 name, 3 data, 4 port

# The schema the tooling migrates, as one SHA-256: every relation, column (type, nullability, default),
# constraint, index, trigger, routine (body digest, SECURITY DEFINER, settings), view and enum or domain type of
# DB_SCHEMA. Owners, grants and data are not part of it (they differ between production and an isolated
# rehearsal cluster); the revision is read separately. The rehearsal records it before and after the migration,
# and the migration window accepts no other schema on either side.
#
# The rehearsal digests a RESTORED copy, the window the live database, so one representation that PostgreSQL itself
# changes on restore is canonicalized (check_canonical_sql); nothing else is. A CHECK `col IN ('a', 'b')` on a
# character varying column is printed, as created, as
#   ((col)::text = ANY ((ARRAY['a'::character varying, 'b'::character varying])::text[]))
# and, after pg_dump and restore, as
#   ((col)::text = ANY (ARRAY[('a'::character varying)::text, ('b'::character varying)::text]))
# because restore re-parses the dumped cast of the whole array and applies it to each element. Both compare the
# column with the same text values. Only that second form, exactly `ANY (ARRAY[...])` with every element a string
# literal cast to character varying and then to text, is rewritten into the first; any other text, and any
# definition holding the control characters U+0001 or U+0002 (the markers used below), is digested exactly as
# printed. A definition already in the first form is unchanged, so the digest of a database that was never restored
# is unchanged too. The pattern must never be matched across a literal's boundary (a crafted literal could otherwise
# make two different constraints digest alike), so a definition is rewritten only when every quote in it delimits a
# plain literal: no double quote (no quoted identifier), no doubled quote (no quote inside a literal, no empty
# literal), and every literal's contents only letters, digits, space, '_', '.' or '-'. Then each quote alternately
# opens and closes a literal, and no part of the pattern ('(', '[', ':', ',') can lie inside one. Anything else is
# digested exactly as printed (fail-closed).
#
# Printed SQL alone does not say what a cast does: PostgreSQL resolves the cast of a character varying[] to text[]
# through pg_cast first, so with a user-defined function-backed cast the first form above prints identically while
# the stored constraint calls that function; and a restore then stores the ordinary per-element cast in its place.
# Two different functions print alike too. So the stored expression (pg_constraint.conbin) must prove the ordinary
# coercion, and where it does not there is NO digest: the query itself fails (an error naming the constraint), so
# schema_digest fails and nothing can record, compare or settle on a fingerprint of a schema it cannot vouch for.
#   * as created: every array of character varying literals in the tree must be the argument of an ArrayCoerceExpr
#     to text[] whose per-element expression is the binary relabel of character varying to text. Stored any other
#     way (a function-backed cast, even one since dropped; no cast at all), or in a tree that cannot be read as
#     evidence, the digest is refused;
#   * as restored: in a definition under the literal rule, every array printed in the second form must be stored as
#     a text[] ArrayExpr whose every element is an explicit binary relabel to text of a character varying literal
#     (as many such stored arrays as printed ones); then it is rewritten. Otherwise the digest is refused.
# The node patterns are PostgreSQL 16's own output (outfuncs); a tree holding a backslash (an escaped token) is
# never taken as evidence. The refusal is raised in plain SQL, by casting its message to an integer:
#   ERROR:  invalid input syntax for type integer: "schema digest refused: CHECK <table>.<constraint>: <reason>"
# (psql_ro discards it; run schema_digest_sql through psql by hand to read it). A definition outside the literal
# rule is still digested exactly as printed once its literal arrays passed the first test (a restore then prints,
# and digests, it differently).
# check_unplain_sql <SQL text expression>: true when the literal rule does not hold. check_rewrite_sql <SQL text
# expression>: the textual rewrite alone, under the literal rule (three passes: mark each matching array with
# U+0001 ... U+0002, drop the per-element ::text cast only inside a marked array, then restore the array cast).
# check_canonical_sql <definition expression> <conbin::text expression> <name expression>: the digested text, or
# the error.
sql_literal() { local quote="'"; printf "'%s'" "${1//$quote/$quote$quote}"; }
check_unplain_sql() {
    local lit="'[A-Za-z0-9_ .-]*'"
    printf '%s' "pg_catalog.strpos($1, pg_catalog.chr(1)) > 0 OR pg_catalog.strpos($1, pg_catalog.chr(2)) > 0
              OR pg_catalog.strpos($1, '\"') > 0 OR pg_catalog.strpos($1, '''''') > 0
              OR pg_catalog.strpos(pg_catalog.regexp_replace($1, $(sql_literal "$lit"), '', 'g'), '''') > 0"
}
check_rewrite_sql() {
    local lit="'[A-Za-z0-9_ .-]*'"
    local elem="\\(${lit}::character varying\\)::text"
    local array="ANY \\(ARRAY\\[${elem}(?:, ${elem})*\\]\\)"
    local inner="\\((${lit})::character varying\\)::text"
    printf '%s' "CASE WHEN $(check_unplain_sql "$1") THEN $1
         ELSE pg_catalog.replace(pg_catalog.replace(pg_catalog.regexp_replace(
                pg_catalog.regexp_replace($1, $(sql_literal "$array"), pg_catalog.chr(1) || '\\&' || pg_catalog.chr(2), 'g'),
                $(sql_literal "$inner") || '(?=[^' || pg_catalog.chr(1) || pg_catalog.chr(2) || ']*' || pg_catalog.chr(2) || ')',
                '\\1::character varying', 'g'),
              pg_catalog.chr(1) || 'ANY (ARRAY[', 'ANY ((ARRAY['), '])' || pg_catalog.chr(2), '])::text[])') END"
}
check_canonical_sql() {
    local lit="'[A-Za-z0-9_ .-]*'" num="-?[0-9]+"
    local elem="\\(${lit}::character varying\\)::text"
    local printed="ARRAY\\[${elem}(?:, ${elem})*\\]"
    local const="\\{CONST :consttype 1043 :consttypmod -1 :constcollid ${num} :constlen -1 :constbyval false :constisnull false :location ${num} :constvalue [0-9]+ \\[[ 0-9-]*\\]\\}"
    local literals="\\{ARRAYEXPR :array_typeid 1015 :array_collid ${num} :element_typeid 1043 :elements \\(${const}(?: ${const})*\\) :multidims false :location ${num}\\}"
    local created="\\{ARRAYCOERCEEXPR :arg ${literals} :elemexpr \\{RELABELTYPE :arg \\{CASETESTEXPR :typeId 1043 :typeMod -1 :collation ${num}\\} :resulttype 25 :resulttypmod -1 :resultcollid ${num} :relabelformat ${num} :location ${num}\\} :resulttype 1009 :resulttypmod -1 :resultcollid ${num} :coerceformat ${num} :location ${num}\\}"
    local relabel="\\{RELABELTYPE :arg ${const} :resulttype 25 :resulttypmod -1 :resultcollid ${num} :relabelformat 1 :location ${num}\\}"
    local restored="\\{ARRAYEXPR :array_typeid 1009 :array_collid ${num} :element_typeid 25 :elements \\(${relabel}(?: ${relabel})*\\) :multidims false :location ${num}\\}"
    local refuse="CAST(CAST('schema digest refused: CHECK ' || $3 || ': "
    printf '%s' "CASE WHEN pg_catalog.regexp_count($2, $(sql_literal "$literals")) <> pg_catalog.regexp_count($2, $(sql_literal "$created"))
              OR (pg_catalog.strpos($2, '\\') > 0 AND pg_catalog.strpos($2, '{ARRAYEXPR :array_typeid 1015 ') > 0)
           THEN ${refuse}character varying[] literals are not stored under the ordinary cast to text[]' AS pg_catalog.int4) AS pg_catalog.text)
         WHEN NOT ($(check_unplain_sql "$1"))
              AND CASE WHEN pg_catalog.strpos($2, '\\') > 0 THEN pg_catalog.regexp_count($1, $(sql_literal "$printed")) > 0
                       ELSE pg_catalog.regexp_count($2, $(sql_literal "$restored")) <> pg_catalog.regexp_count($1, $(sql_literal "$printed")) END
           THEN ${refuse}an array printed in the restored form is not stored as per-element relabels of character varying literals' AS pg_catalog.int4) AS pg_catalog.text)
         ELSE $(check_rewrite_sql "$1") END"
}
schema_digest_sql() {
    cat <<SQL
WITH n AS (SELECT oid FROM pg_catalog.pg_namespace WHERE nspname = '$DB_SCHEMA'),
items AS (
  SELECT 'relation ' || c.relkind::text || ' ' || c.relname::text AS item
    FROM pg_catalog.pg_class c WHERE c.relnamespace = (SELECT oid FROM n) AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
  UNION ALL
  SELECT 'column ' || c.relname::text || ' ' || a.attname::text || ' ' || pg_catalog.format_type(a.atttypid, a.atttypmod)
         || ' ' || a.attnotnull::text || ' ' || coalesce(pg_catalog.pg_get_expr(ad.adbin, ad.adrelid), '-')
    FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
    LEFT JOIN pg_catalog.pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
   WHERE c.relnamespace = (SELECT oid FROM n) AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND a.attnum > 0
     AND NOT a.attisdropped
  UNION ALL
  SELECT 'constraint ' || c.relname::text || ' ' || k.conname::text || ' '
         || CASE WHEN k.contype = 'c' THEN $(check_canonical_sql g.def g.tree "c.relname::text || '.' || k.conname::text") ELSE g.def END
    FROM pg_catalog.pg_constraint k JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
    CROSS JOIN LATERAL (SELECT pg_catalog.pg_get_constraintdef(k.oid) AS def, k.conbin::text AS tree) g
   WHERE k.connamespace = (SELECT oid FROM n)
  UNION ALL
  SELECT 'index ' || pg_catalog.pg_get_indexdef(i.indexrelid)
    FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
   WHERE c.relnamespace = (SELECT oid FROM n)
  UNION ALL
  SELECT 'trigger ' || pg_catalog.pg_get_triggerdef(t.oid)
    FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
   WHERE c.relnamespace = (SELECT oid FROM n) AND NOT t.tgisinternal
  UNION ALL
  SELECT 'routine ' || p.proname::text || '(' || pg_catalog.pg_get_function_identity_arguments(p.oid) || ') '
         || pg_catalog.md5(p.prosrc) || ' ' || p.prosecdef::text || ' ' || coalesce(pg_catalog.array_to_string(p.proconfig, ','), '-')
    FROM pg_catalog.pg_proc p WHERE p.pronamespace = (SELECT oid FROM n)
  UNION ALL
  SELECT 'view ' || c.relname::text || ' ' || pg_catalog.md5(pg_catalog.pg_get_viewdef(c.oid))
    FROM pg_catalog.pg_class c WHERE c.relnamespace = (SELECT oid FROM n) AND c.relkind IN ('v', 'm')
  UNION ALL
  SELECT 'type ' || t.typname::text || ' ' || t.typtype::text || ' ' || coalesce((SELECT string_agg(e.enumlabel::text, ','
         ORDER BY e.enumsortorder) FROM pg_catalog.pg_enum e WHERE e.enumtypid = t.oid), pg_catalog.format_type(t.typbasetype, t.typtypmod))
    FROM pg_catalog.pg_type t WHERE t.typnamespace = (SELECT oid FROM n) AND t.typtype IN ('e', 'd')
)
SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(coalesce(string_agg(item, E'\n' ORDER BY item COLLATE "C"), ''), 'UTF8')), 'hex')
  FROM items
SQL
}
schema_digest() {
    local digest
    digest=$(psql_ro "$(schema_digest_sql)") || return 1
    [[ $digest =~ ^[0-9a-f]{64}$ ]] || return 1
    printf '%s' "$digest"
}

# ---------------------------------------------------------------- the migration unit and its outcome (window.sh)
# The migration runs in one transient unit, MIGRATION_UNIT, as MIGRATION_OS_USER. Whatever its caller saw (an exit
# status, an interruption, a lost terminal), its outcome is known only once it has SETTLED:
#   * the unit has ended (inactive or failed; a unit still running is stopped first),
#   * no process of MIGRATION_OS_USER remains,
#   * no session of MIGRATION_DB_ROLE remains in the database (any left are terminated: once its backend is gone,
#     a transaction has committed or rolled back for good; PostgreSQL never commits half of one), and
#   * no prepared transaction of this database exists.
# Then, and only then, the database is read: the same cluster and database (DB_IDENTITY), and the revision AND the
# schema digest exactly one of the two states the rehearsal recorded. MIGRATION_OUTCOME becomes:
#   not_migrated  the source state (PREVIOUS_DB_REVISION, SOURCE_SCHEMA): the previous release may run again;
#   migrated      the release state (DB_REVISION, RELEASE_SCHEMA): only the new release may run;
#   unknown       anything else, including an unsettled unit or an unreadable database: NOTHING may run, the fence
#                 stays, and the operator decides (window.sh prints WINDOW_HALTED_OUTCOME_UNKNOWN).
SETTLE_TRIES=${SETTLE_TRIES:-30}     # two seconds apart
unit_state()  { local s; s=$(systemctl show -p ActiveState --value "$1" 2>/dev/null) || s=""; printf '%s' "${s:-unknown}"; }
migration_user_processes() { { pgrep -u "$MIGRATION_OS_USER" 2>/dev/null || true; } | tr '\n' ' ' | sed 's/ $//'; }
migration_sessions() {
    psql_ro "SELECT count(*) FROM pg_catalog.pg_stat_activity
             WHERE datname = pg_catalog.current_database() AND usename = '$MIGRATION_DB_ROLE'"
}
terminate_migration_sessions() {
    psql_admin "SELECT count(pg_catalog.pg_terminate_backend(pid)) FROM pg_catalog.pg_stat_activity
                WHERE datname = pg_catalog.current_database() AND usename = '$MIGRATION_DB_ROLE'" >/dev/null
}
prepared_transactions() {
    psql_ro "SELECT count(*) FROM pg_catalog.pg_prepared_xacts WHERE database = pg_catalog.current_database()"
}
read_revision() { psql_ro "SELECT coalesce(string_agg(version_num, ','), '') FROM $DB_SCHEMA.alembic_version"; }

migration_settle() {   # migration_settle <unit>: 0 settled; 1 not (the outcome stays unknown)
    local unit=$1 state left="" n="" i
    state=$(unit_state "$unit")
    case $state in
        inactive|failed) ;;
        *) log "SETTLE: the migration unit $unit is '$state': stopping it"
           systemctl stop "$unit" 2>/dev/null || log "SETTLE: stopping $unit failed" ;;
    esac
    for ((i = 0; i < SETTLE_TRIES; i++)); do
        state=$(unit_state "$unit"); left=$(migration_user_processes)
        [[ ($state == inactive || $state == failed) && -z $left ]] && break
        sleep 2
    done
    [[ $state == inactive || $state == failed ]] || { log "SETTLE: the migration unit $unit is still '$state'"; return 1; }
    [[ -z $left ]] || { log "SETTLE: processes of $MIGRATION_OS_USER remain: $left"; return 1; }
    for ((i = 0; i < SETTLE_TRIES; i++)); do
        n=$(migration_sessions) || n=unreadable
        [[ $n == 0 ]] && break
        if [[ $n =~ ^[0-9]+$ ]]; then
            log "SETTLE: $n session(s) of $MIGRATION_DB_ROLE remain: terminating them"
            terminate_migration_sessions || log "SETTLE: terminating them failed"
        fi
        sleep 2
    done
    [[ $n == 0 ]] || { log "SETTLE: sessions of $MIGRATION_DB_ROLE in $DB_NAME: $n"; return 1; }
    n=$(prepared_transactions) || n=unreadable
    [[ $n == 0 ]] || { log "SETTLE: prepared transactions in $DB_NAME: $n"; return 1; }
    log "SETTLE: $unit has ended; no process, session or prepared transaction of the migration remains"
}

migration_outcome() {   # sets MIGRATION_OUTCOME (not_migrated | migrated | unknown); never fails
    local id rev digest
    MIGRATION_OUTCOME=unknown
    migration_settle "$MIGRATION_UNIT" || { log "OUTCOME: unknown (the migration has not settled)"; return 0; }
    id=$(db_identity) || id=""
    if [[ -z $id || $id != "$DB_IDENTITY" ]]; then
        log "OUTCOME: unknown (the database identity reads '${id:-unreadable}', not the fenced database)"; return 0
    fi
    rev=$(read_revision) || rev=""
    digest=$(schema_digest) || digest=""
    if [[ -n $rev && $rev == "$PREVIOUS_DB_REVISION" && -n $digest && $digest == "$SOURCE_SCHEMA" ]]; then
        MIGRATION_OUTCOME=not_migrated
    elif [[ -n $rev && $rev == "$DB_REVISION" && -n $digest && $digest == "$RELEASE_SCHEMA" ]]; then
        MIGRATION_OUTCOME=migrated
    else
        log "OUTCOME: unknown (revision '${rev:-unreadable}' with schema ${digest:-unreadable} is neither the source nor the release state)"
        return 0
    fi
    log "OUTCOME: $MIGRATION_OUTCOME (revision $rev, schema $digest, database $(identity_field "$id" 2) in cluster $(identity_field "$id" 0))"
}

# A writer unit may start on the migrated database only if neither it nor any unit it triggers (a timer's
# service) runs the previous release; a unit that cannot be read is not started either.
writer_may_run_new() {   # writer_may_run_new <unit>
    local unit=$1 text t
    text=$(systemctl cat "$unit" 2>/dev/null) || { log "WRITER $unit cannot be read: left STOPPED"; return 1; }
    [[ $text != *"$OLD_RELEASE"* ]] || { log "WRITER $unit references $OLD_RELEASE: left STOPPED (it must not run on $DB_REVISION)"; return 1; }
    for t in $(systemctl show -p Triggers --value "$unit" 2>/dev/null); do
        text=$(systemctl cat "$t" 2>/dev/null) || { log "WRITER $unit triggers $t, which cannot be read: left STOPPED"; return 1; }
        [[ $text != *"$OLD_RELEASE"* ]] || { log "WRITER $unit triggers $t, which references $OLD_RELEASE: left STOPPED"; return 1; }
    done
}
old_release_processes() {   # processes whose working directory, executable or command line is in the previous release
    local proc cwd exe
    for proc in /proc/[0-9]*; do
        cwd=$(readlink "$proc/cwd" 2>/dev/null) || continue
        exe=$(readlink "$proc/exe" 2>/dev/null) || exe=""
        case "$cwd $exe" in *"$OLD_RELEASE/"*|*"$OLD_RELEASE "*) echo "${proc#/proc/}"; continue ;; esac
        [[ "$(tr '\0' ' ' <"$proc/cmdline" 2>/dev/null)" != *"$OLD_RELEASE/"* ]] || echo "${proc#/proc/}"
    done
}

# ---------------------------------------------------------------- the traffic fence (window.sh, backup-window.sh, reconfigure.sh)
# The edge (the local web server's workers, EDGE_USER) reaches the service only through LISTEN_PORT. While a
# release is started and verified, one transient nftables table rejects the edge user's connections to that port,
# so no customer request reaches a process that has not been verified; the tooling's own local checks run as root
# and pass. It is lifted only after the release, its configuration and its health are verified. On a failure it
# stays: an unqualified application never serves, and the public site answers with the edge's error page.
readonly TRAFFIC_TABLE=kalillac_traffic_fence
TRAFFIC_FENCED=0
traffic_fence_ready() {   # preflight: the edge user and nft exist, and no fence is left from an earlier run
    if [[ -z $EDGE_USER ]]; then
        ! strict_environment || die "$(basename "$ENV_FILE"): EDGE_USER (the web server's worker user) is not set: the traffic fence needs it"
        log "traffic fence: SKIPPED (EDGE_USER is empty in this $ENVIRONMENT_KIND environment)"; return 0
    fi
    command -v nft >/dev/null || die "missing tool: nft (the traffic fence)"
    [[ "$(id -u "$EDGE_USER" 2>/dev/null)" =~ ^[1-9][0-9]*$ ]] || die "EDGE_USER $EDGE_USER is not an unprivileged OS user"
    ! nft list table inet "$TRAFFIC_TABLE" >/dev/null 2>&1 \
        || die "a traffic fence from an earlier run is in place ($TRAFFIC_TABLE): $SERVICE gets no edge traffic. Investigate that run; remove it with: nft delete table inet $TRAFFIC_TABLE"
    if strict_environment; then
        [[ -n $PUBLIC_BASE ]] || die "the traffic fence must be shown on the public path: PUBLIC_BASE is not set"
        edge_access_ready
    fi
}
# The fence rule's own counter: how many of EDGE_USER's packets to LISTEN_PORT it has refused.
traffic_fence_count() {
    nft list table inet "$TRAFFIC_TABLE" 2>/dev/null | grep -m1 -oE 'counter packets [0-9]+' | grep -oE '[0-9]+$'
}
# traffic_fence_proven [running]: the fence shown to act on the edge's real path, never inferred from an installed
# rule or from a stopped service. A request through PUBLIC_BASE (the CDN, Access, the local web server) must fail
# at the edge with a 5xx (never the service's answer, never a redirect), and the fence rule's own counter must have
# counted the web server's refused connection during that request. With `running`, the service answers its health
# locally before and after, so the edge's failure can only be the fence's. Up to 3 attempts (a transient edge
# failure never counts as proof); each attempt's status and counter are logged, nothing else.
traffic_fence_proven() {
    local mode=${1:-} attempt before after out code
    if [[ -z $EDGE_USER || -z $PUBLIC_BASE ]]; then
        ! strict_environment || { log "traffic fence proof: impossible without EDGE_USER and PUBLIC_BASE"; return 1; }
        log "traffic fence proof: SKIPPED (no edge in this $ENVIRONMENT_KIND environment)"; return 0
    fi
    for attempt in 1 2 3; do
        traffic_fence_holds || { log "traffic fence proof: no reject rule in place"; return 1; }
        if [[ $mode == running ]] && ! health_ok; then
            log "traffic fence proof: $SERVICE does not answer locally, so a failing edge would prove nothing"; return 1
        fi
        before=$(traffic_fence_count)
        out=$(edge_get "$HEALTH_PATH?kfence=$(date -u +%Y%m%dT%H%M%S)-$attempt"); code=${out##*$'\n'}
        after=$(traffic_fence_count)
        if [[ $code =~ ^5[0-9]{2}$ && $before =~ ^[0-9]+$ && $after =~ ^[0-9]+$ ]] && ((after > before)) \
           && { [[ $mode != running ]] || health_ok; }; then
            log "traffic fence proven: the public path answered HTTP $code, the fence refused $((after - before)) packet(s) of $EDGE_USER$([[ $mode == running ]] && echo ", and $SERVICE answers locally")"
            return 0
        fi
        log "traffic fence proof attempt $attempt: public path HTTP ${code:-000}, fence counter ${before:-?} -> ${after:-?}"
    done
    log "traffic fence NOT shown effective on the public path"
    return 1
}
traffic_fence_holds() {
    [[ -n $EDGE_USER ]] || return 0
    local rules; rules=$(nft list table inet "$TRAFFIC_TABLE" 2>/dev/null) || return 1
    [[ $rules == *"dport $LISTEN_PORT"* && $rules == *reject* ]]
}
traffic_fence_on() {
    [[ -n $EDGE_USER ]] || { log "traffic fence: SKIPPED (no EDGE_USER in this $ENVIRONMENT_KIND environment)"; return 0; }
    local uid; uid=$(id -u "$EDGE_USER") || return 1
    traffic_fence_holds && { TRAFFIC_FENCED=1; return 0; }
    nft -f - <<NFT || return 1
table inet $TRAFFIC_TABLE {
    chain output {
        type filter hook output priority 0; policy accept;
        meta skuid $uid tcp dport $LISTEN_PORT counter reject with tcp reset
    }
}
NFT
    traffic_fence_holds || return 1
    TRAFFIC_FENCED=1
    log "traffic fence on: connections from $EDGE_USER to port $LISTEN_PORT are refused until verification"
}
traffic_fence_off() {
    [[ -n $EDGE_USER ]] || return 0
    nft delete table inet "$TRAFFIC_TABLE" || return 1
    TRAFFIC_FENCED=0
    log "traffic fence lifted: $SERVICE gets edge traffic again"
}

# ---------------------------------------------------------------- process identities (F-1 evidence)
# Separate state directories isolate nothing from a root process. Required (window, backup, commercial
# activation in production): the application runs, and will run at its next start, as one unprivileged uid with
# no capabilities, distinct from the monitoring user, the recovery user, the database OS user and the migration
# user; the monitoring state is private to the monitoring user; and every running monitoring or admin unit in
# BACKUP_QUIET_UNITS runs as an unprivileged user other than the application's.
proc_status_field() { awk -v k="$2:" '$1 == k { $1 = ""; sub(/^ +/, ""); print; exit }' "/proc/$1/status" 2>/dev/null; }
verify_process_isolation() {   # verify_process_isolation <application pid> [required]
    local pid=$1 mode=${2:-} uid user caps who unit unit_user unit_pid p
    local -a problems=() u
    read -r -a u <<<"$(proc_status_field "$pid" Uid)"
    uid=${u[0]:-}
    [[ ${#u[@]} -eq 4 && $uid =~ ^[0-9]+$ && ${u[1]} == "$uid" && ${u[2]} == "$uid" && ${u[3]} == "$uid" ]] \
        || problems+=("the application's real, effective, saved and file-system uids are not one uid (${u[*]:-unreadable})")
    [[ $uid != 0 ]] || problems+=("the application runs as root: no directory permission isolates monitoring or backups from it")
    caps=$(proc_status_field "$pid" CapEff)
    [[ $caps =~ ^0+$ ]] || problems+=("the application holds capabilities (CapEff ${caps:-unreadable})")
    user=$(systemctl show -p User --value "$SERVICE" 2>/dev/null) || user=""
    [[ -n $user && $user != root ]] || problems+=("$SERVICE sets no unprivileged User= (its next start would run as root)")
    [[ -z $user || "$(id -u "$user" 2>/dev/null)" == "$uid" ]] || problems+=("process $pid does not run as $SERVICE's User=$user")
    [[ -z "$(systemctl show -p AmbientCapabilities --value "$SERVICE" 2>/dev/null | tr -d '[:space:]')" ]] \
        || problems+=("$SERVICE grants ambient capabilities")
    for who in OPS_USER RECOVERY_OS_USER DB_OS_USER MIGRATION_OS_USER; do
        [[ -n ${!who} ]] || continue
        [[ "$(id -u "${!who}" 2>/dev/null)" != "$uid" ]] || problems+=("the application shares its uid with $who (${!who})")
    done
    if [[ -n $OPS_STATE_DIR ]]; then
        [[ -d $OPS_STATE_DIR && ! -L $OPS_STATE_DIR && "$(stat -c '%U %a' -- "$OPS_STATE_DIR")" == "$OPS_USER 700" ]] \
            || problems+=("$OPS_STATE_DIR is not a directory owned by $OPS_USER with mode 700")
    fi
    for unit in $BACKUP_QUIET_UNITS; do
        [[ $unit == *.service ]] || continue
        unit_user=$(systemctl show -p User --value "$unit" 2>/dev/null) || unit_user=""
        [[ -n $unit_user && $unit_user != root && $unit_user != "$user" ]] \
            || { problems+=("$unit runs as '${unit_user:-root}', not an unprivileged user of its own"); continue; }
        unit_pid=$(systemctl show -p MainPID --value "$unit" 2>/dev/null) || unit_pid=0
        if [[ $unit_pid =~ ^[1-9][0-9]*$ ]]; then
            read -r -a u <<<"$(proc_status_field "$unit_pid" Uid)"
            [[ ${u[1]:-} == "$(id -u "$unit_user" 2>/dev/null)" ]] || problems+=("$unit's process $unit_pid does not run as $unit_user")
        fi
    done
    if ((${#problems[@]})); then
        for p in "${problems[@]}"; do log "isolation: $p"; done
        [[ $mode != required ]] || ! strict_environment \
            || die "process isolation is not established (above): the application, monitoring and backups must run as separate unprivileged identities"
        log "process isolation: NOT established (not required in this $ENVIRONMENT_KIND environment)"
        return 0
    fi
    log "process isolation: application uid $uid ($user, no capabilities), monitoring as $OPS_USER, backups as $RECOVERY_OS_USER: distinct"
}

# ---------------------------------------------------------------- storage coverage (encryption at rest)
# What must be encrypted is derived from the deployment, never only from a configured list: the PostgreSQL data
# directory, the real location of its WAL, every tablespace and an absolute log directory (from the server itself);
# every KALILLAC_*_ROOT, *_DIR and *_DIRECTORY directory the application process is configured with (its FileStore,
# its state); where the application spools uploads and temporary files (its TMPDIR, else /tmp, and /var/tmp); the
# service's systemd State/Cache/Logs directories; the journal; the monitoring state; the tooling's own state; the
# FileStore the backups read; the backup collection; and the ENCRYPTED_PATHS the owner adds. volumecheck also checks
# every mount nested below each of them. Memory file systems pass only with every swap area encrypted (--swap).
storage_paths() {   # storage_paths <application pid>: "<what> <path>" lines; fails if anything cannot be read
    local pid=$1 data wal spaces ts name value
    data=$(psql_ro "SELECT pg_catalog.current_setting('data_directory')") || return 1
    [[ $data == /* ]] || return 1
    echo "postgres-data $data"
    wal=$(readlink -f -- "$data/pg_wal") || return 1
    echo "postgres-wal $wal"
    spaces=$(psql_ro "SELECT coalesce(string_agg(pg_catalog.pg_tablespace_location(oid), ' '), '') FROM pg_catalog.pg_tablespace
                      WHERE pg_catalog.pg_tablespace_location(oid) <> ''") || return 1
    for ts in $spaces; do echo "postgres-tablespace $ts"; done
    value=$(psql_ro "SELECT pg_catalog.current_setting('log_directory')") || return 1
    [[ $value != /* ]] || echo "postgres-log $value"
    [[ -r /proc/$pid/environ ]] || return 1
    for name in $(tr '\0' '\n' <"/proc/$pid/environ" | sed -nE 's/^(KALILLAC_[A-Z0-9_]*(_ROOT|_DIR|_DIRECTORY))=\/.*/\1/p' | LC_ALL=C sort -u); do
        value=$(proc_env "$pid" "$name"); echo "application:$name $value"
    done
    value=$(proc_env "$pid" TMPDIR 2>/dev/null || true); [[ $value == /* ]] || value=/tmp
    echo "application-temp $value"
    echo "application-temp /var/tmp"
    for name in StateDirectory:/var/lib CacheDirectory:/var/cache LogsDirectory:/var/log; do
        for value in $(systemctl show -p "${name%%:*}" --value "$SERVICE" 2>/dev/null); do
            [[ $value =~ ^[A-Za-z0-9._/-]+$ && $value != *..* ]] || return 1
            echo "service-${name%%:*} ${name#*:}/$value"
        done
    done
    if [[ -d /var/log/journal ]]; then echo "journal /var/log/journal"; else echo "journal /run/log/journal"; fi
    [[ -z $OPS_STATE_DIR ]] || echo "monitoring-state $OPS_STATE_DIR"
    echo "tooling-state $ROLLBACK_PARENT"
    [[ -z $BACKUP_FILES_ROOT ]] || echo "filestore $BACKUP_FILES_ROOT"
    [[ -z $RECOVERY_COLLECTION ]] || echo "backups $RECOVERY_COLLECTION"
    # Registration V2's keyring and database credential (created by registration_activation.py if absent: a path
    # that does not exist yet is checked on the mount that would hold it).
    [[ -z ${REGISTRATION_PROTECTED_DIR:-} ]] || echo "registration-protected $REGISTRATION_PROTECTED_DIR"
    for value in $ENCRYPTED_PATHS; do echo "configured $value"; done
}
# verify_volume_encryption [required] [application pid]
#   production: the derived coverage above, all of it, plus every swap area; `required` (the windows and commercial
#   activation) dies on any gap or on anything that cannot be read. Without a process (check.sh before staging) the
#   configured list only, and said so. Elsewhere: ENCRYPTED_PATHS only (empty: not required, and said so).
verify_volume_encryption() {
    local mode=${1:-} pid=${2:-} lines paths out what path
    if strict_environment && [[ -n $pid ]]; then
        lines=$(storage_paths "$pid") || {
            [[ $mode != required ]] || die "volume encryption: the storage this deployment uses could not be determined"
            log "volume encryption: storage could not be determined (not required here)"; return 0; }
    elif [[ -n $ENCRYPTED_PATHS ]]; then
        lines=$(for path in $ENCRYPTED_PATHS; do echo "configured $path"; done)
        ! strict_environment || log "volume encryption: no application process given: the configured paths only"
    else
        [[ $mode != required ]] || ! strict_environment \
            || die "volume encryption: no application process to derive the storage from; $ENVIRONMENT_KIND requires verified encryption at rest"
        log "volume encryption: not required (ENCRYPTED_PATHS is empty in $ENV_FILE)"; return 0
    fi
    paths=$(cut -d' ' -f2- <<<"$lines" | LC_ALL=C sort -u | tr '\n' ' ')
    while read -r what path; do log "storage to verify: $what $path"; done <<<"$lines"
    if out=$(/usr/bin/python3 -I -B "$KD_DIR/volumecheck.py" --swap --memory-ok $paths); then
        log "volume encryption: $(tail -n1 <<<"$out") ($(grep -c '' <<<"$lines") locations and every swap area)"
        return 0
    fi
    printf '%s\n' "$out" | sed 's/^/  volumecheck: /'
    [[ $mode != required ]] || die "volume encryption required but not in place (see volumecheck above)"
    log "volume encryption: NOT in place (not required here)"
}

# ---------------------------------------------------------------- recovery points under the fence (window.sh, backup-window.sh)
readonly SYSTEM_PYTHON=/usr/bin/python3
hex32() { od -An -tx1 -N16 /dev/urandom | tr -d ' \n'; }
as_recovery() { runuser -u "$RECOVERY_OS_USER" -- "$SYSTEM_PYTHON" -B -E -s "$RECOVERY_TOOL" "$@" </dev/null; }
last_status() { "$SYSTEM_PYTHON" -I -B -c 'import json,sys
lines=[l for l in sys.stdin.read().splitlines() if l.strip()]
try: v=json.loads(lines[-1]); print(v.get("status","")+" "+str(v.get(sys.argv[1],"")))
except Exception: print("unreadable ")' "$1"; }

# SYSTEM_PYTHON runs the DR tool as the recovery user and the recovery checks as root, so its path must be root's
# alone. It may be the distribution's own symlink: Ubuntu 24.04 ships /usr/bin/python3 -> python3.12, owned by its
# python3-minimal package, and replacing that link by hand is not a supported fix (a package upgrade restores it).
# Only the LAST component of a path may be a link. Every directory component, of the path itself and of each link
# target followed, is checked exactly as written, from / downwards and before anything resolves it: it must not be a
# symbolic link, and must be a directory owned by root that nobody else can write. "As written" must be what the
# kernel follows, so a link's target is read whole (NUL-terminated: a command substitution would drop trailing
# newlines and check another name than the one the kernel resolves), and a path or target is refused before any
# traversal unless it is made only of letters, digits, '.', '_', '+', '-' and '/', with no empty, '.' or '..'
# component (a relative target is taken from the link's own, already checked, directory).
# /usr/bin/python3 -> python3.12 passes; /bin/python3 does not where /bin is a link to usr/bin.
# root_parents_ok <label> <absolute path>: the directory components. root_interpreter_ok <absolute path>: following
# at most 8 links, each with checked directories and owned by root, the interpreter is a regular file owned by root
# that nobody else can write. Both return 0, or 1 with the reason on stderr (never the unsupported bytes themselves).
root_parents_ok() {
    local label=$1 path=$2 dir=/ rest LC_ALL=C
    [[ $path == /* ]] || { echo "$label: not an absolute path" >&2; return 1; }
    [[ $path != *[!A-Za-z0-9._/+-]* ]] \
        || { echo "$label: a path has a character other than letters, digits, '.', '_', '+', '-' and '/'" >&2; return 1; }
    case "$path/" in
        *//* | */./* | */../*) echo "$label: $path has an empty, '.' or '..' component" >&2; return 1 ;;
    esac
    rest=${path#/}
    while :; do
        [[ ! -L $dir ]] || { echo "$label: $dir is a symbolic link (a directory of $path)" >&2; return 1; }
        [[ -d $dir && $(stat -c '%u' -- "$dir" 2>/dev/null) == 0 && -z "$(find "$dir" -maxdepth 0 -perm /022 2>&1)" ]] \
            || { echo "$label: $dir (a directory of $path) is not root's alone" >&2; return 1; }
        [[ $rest == */* ]] || return 0
        dir=${dir%/}/${rest%%/*} rest=${rest#*/}
    done
}
root_interpreter_ok() {
    local path=$1 next hops=0 LC_ALL=C
    [[ $1 != *[!A-Za-z0-9._/+-]* ]] \
        || { echo "the interpreter path has a character other than letters, digits, '.', '_', '+', '-' and '/'" >&2; return 1; }
    while :; do
        root_parents_ok "$1" "$path" || return 1
        [[ $(stat -c '%u' -- "$path" 2>/dev/null) == 0 ]] || { echo "$1: $path is missing or not owned by root" >&2; return 1; }
        [[ -L $path ]] || break
        hops=$((hops + 1))
        ((hops <= 8)) || { echo "$1: more than 8 links" >&2; return 1; }
        next=""
        IFS= read -r -d '' next < <(readlink -z -- "$path") || { echo "$1: the link $path cannot be read" >&2; return 1; }
        [[ -n $next && $next != *[!A-Za-z0-9._/+-]* ]] \
            || { echo "$1: the target of the link $path is empty or has a character other than letters, digits, '.', '_', '+', '-' and '/'" >&2; return 1; }
        [[ $next == /* ]] || next=${path%/*}/$next
        path=$next
    done
    [[ -f $path && ! -L $path && -z "$(find "$path" -maxdepth 0 -perm /022 2>&1)" ]] \
        || { echo "$1: $path is not a regular file that only root can write" >&2; return 1; }
}

# Read-only checks of everything a recovery point under the fence needs (window.sh, backup-window.sh preflight).
dr_inputs_ok() {
    local key
    for key in RECOVERY_OS_USER RECOVERY_TOOL RECOVERY_COLLECTION RECOVERY_ALLOWED_SIGNERS RECOVERY_IDENTITY \
               RECOVERY_CUSTODY RECOVERY_OPERATOR_SIGNERS BACKUP_SOURCE_PROFILE BACKUP_RECIPIENTS BACKUP_SIGNING_KEY \
               BACKUP_FILES_ROOT BACKUP_RO_MOUNT; do
        [[ -n ${!key} ]] || die "production.env: $key is not set; no recovery point can be taken"
    done
    for key in RECOVERY_TOOL RECOVERY_COLLECTION RECOVERY_ALLOWED_SIGNERS RECOVERY_IDENTITY RECOVERY_CUSTODY \
               RECOVERY_OPERATOR_SIGNERS BACKUP_SOURCE_PROFILE BACKUP_RECIPIENTS BACKUP_SIGNING_KEY BACKUP_FILES_ROOT \
               BACKUP_RO_MOUNT; do
        [[ ${!key} == /* && ${!key} != *[[:space:]]* ]] || die "$key must be an absolute path without spaces"
    done
    for key in mount umount findmnt mountpoint od timeout; do command -v "$key" >/dev/null || die "missing tool: $key"; done
    recovery_user_ok
    expect_file "$RECOVERY_TOOL"; expect_file "$RECOVERY_ALLOWED_SIGNERS"; expect_file "$RECOVERY_OPERATOR_SIGNERS"
    root_interpreter_ok "$SYSTEM_PYTHON" || die "SYSTEM_PYTHON $SYSTEM_PYTHON must be root's alone through every link (above)"
    expect_file "$BACKUP_SOURCE_PROFILE"
    [[ "$(stat -c '%U' -- "$BACKUP_SOURCE_PROFILE")" == root && -z "$(find "$BACKUP_SOURCE_PROFILE" -maxdepth 0 -perm /077)" ]] \
        || die "BACKUP_SOURCE_PROFILE must be owned by root with mode 600 or stricter"
    for key in RECOVERY_IDENTITY RECOVERY_CUSTODY BACKUP_RECIPIENTS BACKUP_SIGNING_KEY; do
        runuser -u "$RECOVERY_OS_USER" -- test -r "${!key}" || die "$key is not readable by $RECOVERY_OS_USER"
    done
    expect_dir "$BACKUP_FILES_ROOT"; expect_dir "$BACKUP_RO_MOUNT"
    ! mountpoint -q -- "$BACKUP_RO_MOUNT" || die "$BACKUP_RO_MOUNT is already a mount point"
    [[ -z "$(ls -A -- "$BACKUP_RO_MOUNT")" ]] || die "$BACKUP_RO_MOUNT is not empty"
    runuser -u "$RECOVERY_OS_USER" -- test -r "$BACKUP_FILES_ROOT" -a -x "$BACKUP_FILES_ROOT" \
        || die "$BACKUP_FILES_ROOT is not readable by $RECOVERY_OS_USER"
    "$SYSTEM_PYTHON" -I -B -c 'import json,sys
p=json.load(open(sys.argv[1]))
need={"deployment","pg","socket","port","database","user","system_id","activation","configuration","required_keys","features"}
filled={"source_sha","revision","application","files","files_device","files_inode","maintenance_id"}
sys.exit(0 if isinstance(p,dict) and need<=set(p) and not set(p)&filled and set(p)<=need else 1)' "$BACKUP_SOURCE_PROFILE" \
        || die "BACKUP_SOURCE_PROFILE must hold exactly the fixed DR source fields (the per-run fields are filled here)"
}
# The DR source profile names exactly the database the tooling fences (system identifier, database, data
# directory, port), and its login is not fenced; prints that login.
dr_profile_user() {   # dr_profile_user <db identity>
    "$SYSTEM_PYTHON" -I -B -c 'import json,sys
p=json.load(open(sys.argv[1])); f=sys.argv[2].split(" ")
ok=(str(p.get("system_id"))==f[0] and p.get("database")==f[2] and p.get("pg")==f[3] and str(p.get("port"))==f[4])
print(p.get("user","") if ok else "")
sys.exit(0 if ok else 1)' "$BACKUP_SOURCE_PROFILE" "$1"
}
# The FileStore the backups read is the one the application uses: when the process is configured with
# KALILLAC_FILES_ROOT, BACKUP_FILES_ROOT must be that very directory (device and inode). A release without a
# FileStore setting (54e38ecf has none) stores no files; BACKUP_FILES_ROOT is then recorded as it is.
filestore_bound() {   # filestore_bound <application pid>
    local root
    if ! proc_has_env "$1" KALILLAC_FILES_ROOT; then
        log "FileStore: the running release sets no KALILLAC_FILES_ROOT; BACKUP_FILES_ROOT $(stat -c '%d:%i' -- "$BACKUP_FILES_ROOT") is backed up as it is"
        return 0
    fi
    root=$(proc_env "$1" KALILLAC_FILES_ROOT)
    [[ $root == /* && -d $root ]] || die "the application's KALILLAC_FILES_ROOT is not an existing absolute directory"
    [[ "$(stat -L -c '%d:%i' -- "$root")" == "$(stat -c '%d:%i' -- "$BACKUP_FILES_ROOT")" ]] \
        || die "BACKUP_FILES_ROOT is not the FileStore the application uses (KALILLAC_FILES_ROOT): the point would not match the database"
    log "FileStore: BACKUP_FILES_ROOT is the application's KALILLAC_FILES_ROOT (device and inode)"
}

# dr_create_point <commit> <revision> <release dir>: with the fence holding, one recovery point of the database
# and the read-only FileStore, as RECOVERY_OS_USER. Sets POINT, MAINTENANCE_ID, CREATE_OUT, CREATED_BY (the UTC
# time the creation was seen to finish). Needs RUN_DIR, MOUNTED and the fence state of the caller.
dr_create_point() {
    local commit=$1 revision=$2 release=$3 dry status token named
    fence_holds || die "the fence does not hold: no recovery point is taken"
    mount --bind -- "$BACKUP_FILES_ROOT" "$BACKUP_RO_MOUNT"
    MOUNTED=1
    mount -o remount,bind,ro -- "$BACKUP_RO_MOUNT"
    findmnt -n -o OPTIONS --mountpoint "$BACKUP_RO_MOUNT" | tr ',' '\n' | grep -qx ro || die "$BACKUP_RO_MOUNT is not read-only"
    install -d -m 700 -o "$RECOVERY_OS_USER" -- "$RUN_DIR"
    POINT=$(hex32)
    MAINTENANCE_ID=$(hex32)
    [[ $POINT =~ ^[0-9a-f]{32}$ && $MAINTENANCE_ID =~ ^[0-9a-f]{32}$ ]] || die "could not allocate ids"
    printf 'point=%s\nmaintenance_id=%s\n' "$POINT" "$MAINTENANCE_ID" >>"$ROLLBACK_DIR/state/state.txt"
    "$SYSTEM_PYTHON" -I -B -c 'import json,os,sys
base=json.load(open(sys.argv[1])); st=os.stat(sys.argv[5])
base.update(source_sha=sys.argv[2], revision=sys.argv[3], application=sys.argv[4], files=sys.argv[5],
            files_device=st.st_dev, files_inode=st.st_ino, maintenance_id=sys.argv[6])
fd=os.open(sys.argv[7], os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
os.write(fd, json.dumps(base, sort_keys=True).encode()); os.close(fd)' \
        "$BACKUP_SOURCE_PROFILE" "$commit" "$revision" "$release" "$BACKUP_RO_MOUNT" "$MAINTENANCE_ID" "$RUN_DIR/source.json"
    chown -- "$RECOVERY_OS_USER" "$RUN_DIR/source.json"
    local -a create_args=(create --source "$RUN_DIR/source.json" --destination "$RECOVERY_COLLECTION" --point "$POINT"
                          --recipients "$BACKUP_RECIPIENTS" --signing-key "$BACKUP_SIGNING_KEY"
                          --allowed-signers "$RECOVERY_ALLOWED_SIGNERS" --custody "$RECOVERY_CUSTODY")
    dry=$(as_recovery "${create_args[@]}" 2>&1) || { CREATE_OUT=$dry; die "the backup dry run failed: $(last_status reason <<<"$dry")"; }
    read -r status token <<<"$(last_status authorization <<<"$dry")"
    [[ $status == dry_run && $token =~ ^create:[0-9a-f]{64}$ ]] || { CREATE_OUT=$dry; die "the backup dry run gave no binding token"; }
    fence_holds || die "the fence no longer holds"
    CREATE_OUT=$(timeout --kill-after=30 "$BACKUP_MAX_FENCE_SECONDS" runuser -u "$RECOVERY_OS_USER" -- \
        "$SYSTEM_PYTHON" -B -E -s "$RECOVERY_TOOL" "${create_args[@]}" --apply --authorize "$token" </dev/null 2>&1) \
        || die "the backup failed: $(last_status reason <<<"$CREATE_OUT")"
    CREATED_BY=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    read -r status named <<<"$(last_status point <<<"$CREATE_OUT")"
    [[ $status == backup_created && $named == "$POINT" ]] || die "the backup did not report backup_created for $POINT"
    # The fence held from before the dry run to after the creation: the point holds every write and no later one.
    fence_holds || die "the fence did not hold through the backup: the point is not used"
    umount -- "$BACKUP_RO_MOUNT" && MOUNTED=0 || die "the read-only FileStore mount could not be released"
    log "recovery point $POINT created under the fence (maintenance id $MAINTENANCE_ID)"
}

# dr_inspect_point <point>: decrypt and verify it with the operator identity and custody (contents_verified);
# sets INSPECT_OUT.
dr_inspect_point() {
    local status named
    INSPECT_OUT=$(as_recovery inspect --collection "$RECOVERY_COLLECTION" --point "$1" \
        --allowed-signers "$RECOVERY_ALLOWED_SIGNERS" --identity "$RECOVERY_IDENTITY" --custody "$RECOVERY_CUSTODY" 2>&1) \
        || { log "inspection of $1 failed: $(last_status reason <<<"$INSPECT_OUT")"; return 1; }
    read -r status named <<<"$(last_status point <<<"$INSPECT_OUT")"
    [[ $status == contents_verified && $named == "$1" ]] || { log "inspection did not report contents_verified for $1"; return 1; }
}

# dr_bound <point> <commit> <revision> [fence]: recoverycheck.py on INSPECT_OUT. The point comes from this cluster
# and database (DB_IDENTITY) at <commit> and <revision>; with `fence`, it was taken under this run's own fence
# (its maintenance id, between FENCED_AT and CREATED_BY).
dr_bound() {
    local -a bind=(--point "$1" --source-sha "$2" --revision "$3" --system-id "$(identity_field "$DB_IDENTITY" 0)"
                   --database "$(identity_field "$DB_IDENTITY" 2)")
    [[ ${4:-} != fence ]] || bind+=(--maintenance-id "$MAINTENANCE_ID" --not-before "$FENCED_AT" --not-after "$CREATED_BY")
    local verdict
    verdict=$("$SYSTEM_PYTHON" -I -B "$KD_DIR/recoverycheck.py" "${bind[@]}" <<<"$INSPECT_OUT") || { log "$verdict"; return 1; }
    log "$verdict"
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
