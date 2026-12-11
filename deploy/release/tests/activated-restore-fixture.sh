#!/usr/bin/env bash
# Builds a synthetic activated registration recovery target on a disposable hosted runner.
set -Eeuo pipefail
umask 077
export LC_ALL=C
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted &&
   $EUID == 0 && $# == 4 && $(ps -p 1 -o comm=) == systemd ]] || {
    echo 'Activated restore fixture requires root on a disposable GitHub-hosted systemd runner' >&2
    exit 2
}
package=$(realpath -e -- "$1")
runner_venv=$(realpath -e -- "$2")
release=$3 tooling=$4
[[ $release =~ ^[a-f0-9]{40}$ && $tooling =~ ^[a-f0-9]{40}$ ]]
(cd "$package" && sha256sum --check --strict --quiet SHA256SUMS)
grep -qx "release_commit=$release" "$package/PACKAGE.txt"
grep -qx "tooling_commit=$tooling" "$package/PACKAGE.txt"
pg=/usr/lib/postgresql/16/bin
"$pg/postgres" --version | grep -Eq '^postgres \(PostgreSQL\) 16\.'
for utility in age age-keygen ssh-keygen nginx nft mount openssl; do command -v "$utility" >/dev/null; done
script=$(dirname "$(realpath -e -- "$0")")
# Every isolated identity starts in a directory it can traverse. The workflow runs this script from the checkout
# beneath /home/runner (0750), runuser keeps the caller's working directory, and git resolves that directory while it
# discovers a repository: `git clone` as the recovery identity stopped there (hosted run 48707361898, exit 128,
# permission denied). Every path below is absolute; the steps that need the release's directory cd into it themselves.
cd /
fixture=$(mktemp -d /run/kalillac-activated-handoff.XXXXXXXX)
venv=""
private=$fixture/private
probe=$fixture/runtime-check.py
src=$fixture/source target=$fixture/target
vault=$fixture/vault snapshot=$fixture/snapshot
target3=$fixture/target3 snapshot2=$fixture/snapshot2
short=${release:0:8}
id=$(openssl rand -hex 5)
point=$(openssl rand -hex 16)
target_id=$(openssl rand -hex 16)
database=kalillac_dr_${target_id:0:16}
deployment=hosted-activated-handoff
# A recovery is a new deployment: the restored V1 latch and registration activation keep the source's (D1); the
# recovery runs as its own (D2), authorized by the operator's signed rebind and bound into V1 by the V1 rebind.
recovery_deployment=hosted-activated-recovery
# The second recovery restores D2's own state onto a fresh registered target (target3) as D3.
third_deployment=hosted-activated-recovery-d3
point3=$(openssl rand -hex 16)
target3_id=$(openssl rand -hex 16)
database3=kalillac_dr_${target3_id:0:16}
source_port=55381 target_port=55382 app_port=55383 tls_port=55384 target3_port=55385
app=khapp_$id rec=khrec_$id db=khdb_$id edge=khedge_$id
service=kalillac-deploytest-$id.service
service3=kalillac-deploytest-$id-d3.service
retired_decoy=kalillac-deploytest-$id-retired.service
edge_service=${service%.service}-nginx.service
egress=kh_fixture_$id
appdir=$fixture/releases/kalillac-release-$short
recovery_etc=/etc/kalillac/recovery
stage=admission
source_owner=$rec target_owner=$rec target3_owner=$rec
mounted=no mounted2=no
created_etc=no created_recovery_etc=no installed_signers=no
users=()
cleanup() {
    local rc=$? user unit
    trap - EXIT ERR
    set +e
    if ((rc != 0)); then
        printf 'ACTIVATED_FIXTURE_FAILED stage=%s exit=%s\n' "$stage" "$rc"
        systemctl show "$service" "$edge_service" -p Id -p ActiveState -p Result --no-pager 2>/dev/null
    fi
    systemctl stop "$edge_service" "$service" "$service3" "$retired_decoy" 2>/dev/null
    for unit in "$service" "$service3" "$retired_decoy" "$edge_service"; do
        rm -f -- "/run/systemd/system/$unit"
    done
    systemctl daemon-reload
    if [[ -f $src/pg/postmaster.pid ]]; then
        runuser -u "$source_owner" -- "$pg/pg_ctl" -D "$src/pg" -m immediate -w -t 15 stop >/dev/null
    fi
    if [[ -f $target/pg/postmaster.pid ]]; then
        runuser -u "$target_owner" -- "$pg/pg_ctl" -D "$target/pg" -m immediate -w -t 15 stop >/dev/null
    fi
    if [[ -f $target3/pg/postmaster.pid ]]; then
        runuser -u "$target3_owner" -- "$pg/pg_ctl" -D "$target3/pg" -m immediate -w -t 15 stop >/dev/null
    fi
    nft delete table inet "$egress" 2>/dev/null
    if [[ -f $private/fence-table ]]; then
        nft delete table inet kalillac_traffic_fence 2>/dev/null
    fi
    if [[ $installed_signers == yes ]]; then
        rm -f -- "$recovery_etc/operator_signers" "$recovery_etc/allowed_signers"
    fi
    [[ $created_recovery_etc == yes ]] && rmdir -- "$recovery_etc"
    [[ $created_etc == yes ]] && rmdir -- /etc/kalillac
    unmounted=yes
    if [[ $mounted == yes ]] && ! umount -- "$snapshot"; then unmounted=no; fi
    if [[ $mounted2 == yes ]] && ! umount -- "$snapshot2"; then unmounted=no; fi
    if [[ $unmounted == yes ]]; then        # never remove through a mount that is still in place
        [[ $fixture =~ ^/run/kalillac-activated-handoff\.[A-Za-z0-9]+$ ]] && rm -rf -- "$fixture"
    fi
    if [[ $venv =~ ^/var/lib/kalillac-activated-runtime\.[A-Za-z0-9]+$ ]]; then rm -rf -- "$venv"; fi
    for user in "${users[@]}"; do userdel "$user" 2>/dev/null; done
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 143' TERM HUP INT
fixture_error() {
    printf 'ACTIVATED_FIXTURE_ERROR stage=%s line=%s exit=%s\n' "$stage" "$1" "$2"
    if [[ -r $probe && -s $private/diagnostics ]]; then
        /usr/bin/python3 -I -B "$probe" diagnose "$private/diagnostics" || true
    fi
}
trap 'fixture_error "$LINENO" "$?"' ERR
mark() { stage=$1; printf 'ACTIVATED_FIXTURE_STAGE %s\n' "$stage"; }
as() { local user=$1; shift; runuser -u "$user" -- env -i PATH=/usr/bin:/bin HOME="$fixture" LC_ALL=C "$@"; }
fixture_step() {
    mark "$1"
    shift
    local rc=0 log=$private/$stage.log diagnostic_mode=summary
    "$@" >"$log" 2>&1 || rc=$?
    if [[ $stage == activated-handoff || $stage == second-recovery-handoff ]]; then
        /usr/bin/python3 -I -B "$probe" diagnose "$log" handoff
    fi
    if ((rc == 0)); then
        printf 'ACTIVATED_FIXTURE_SUBSTEP_PASS stage=%s\n' "$stage"
        return
    fi
    printf 'ACTIVATED_FIXTURE_SUBSTEP_FAILED stage=%s exit=%d\n' "$stage" "$rc"
    case $stage in identity-*|runtime-protected-ancestry) diagnostic_mode=probe ;; edge-check-*) diagnostic_mode=edge ;; esac
    /usr/bin/python3 -I -B "$probe" diagnose "$log" "$diagnostic_mode" || true
    return "$rc"
}
query() {
    local user=$1 role=$2 socket=$3 port=$4 dbname=$5; shift 5
    as "$user" "$pg/psql" -XAtqw -v ON_ERROR_STOP=1 -h "$socket" -p "$port" -U "$role" -d "$dbname" "$@"
}
source_sql() { query "$rec" "$rec" "$src/socket" "$source_port" kalillac "$@"; }
target_sql() { query "$target_owner" "$target_owner" "$target/socket" "$target_port" "$database" "$@"; }
protected() { install -o root -g "$app" -m 0440 /dev/stdin "$1"; }
v1_password() { "$venv/bin/python3" -I -B -c 'import secrets; print(secrets.token_urlsafe(32))'; }

mark stage-fixture
chmod 0755 "$fixture"
mkdir -m 0700 "$private"
exec 2>>"$private/diagnostics"
install -m 0644 -- "$script/activated-restore-fixture.py" "$probe"
mkdir -m 0755 "$fixture/releases" "$fixture/www" "$fixture/www/app"
mkdir -p "$fixture/rollbacks/profile"
fixture_step fixture-copy-package cp -a -- "$package" "$fixture/package"
package=$fixture/package
chown -hR root:root "$package"
chmod -R a+rX,go-w "$package"
bundle=$package/kalillac-source-$short.bundle
ref=$(git bundle list-heads "$bundle" | awk -v sha="$release" '$1 == sha && $2 ~ /^refs\/heads\// {print $2; exit}')
[[ -n $ref ]]
fixture_step fixture-clone-application git clone --quiet --branch "${ref#refs/heads/}" "$bundle" "$appdir"
fixture_step fixture-pin-application git -C "$appdir" -c advice.detachedHead=false checkout --quiet --detach "$release"
chmod -R a+rX "$appdir"
for user in "$app" "$rec" "$db" "$edge"; do
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$user"
    users+=("$user")
done
install -d -o "$rec" -g "$rec" -m 0700 "$src" "$target" "$vault" "$fixture/collection"
install -d -o "$rec" -g "$rec" -m 0700 "$src/socket" "$target/socket"
install -d -o "$rec" -g "$rec" -m 0755 "$src/files" "$snapshot"
install -d -o root -g "$app" -m 0750 "$fixture/protected" "$fixture/operator"
install -d -o "$app" -g "$app" -m 0700 "$fixture/records" "$fixture/served-files"
install -d -o "$app" -g "$app" -m 0700 "$fixture/metrics"
install -d -o "$edge" -g "$edge" -m 0700 "$fixture/ops"
install -d -m 0700 "$private/activation"
venv=$(mktemp -d /var/lib/kalillac-activated-runtime.XXXXXXXX)
fixture_step runtime-protected-ancestry /usr/bin/python3 -I -B "$probe" ancestry \
    "$fixture" "$venv" "$package" "$appdir/candidate" "$private" "$fixture/protected" "$fixture/operator"
fixture_step runtime-create /usr/bin/python3 -I -m venv --copies "$venv"
fixture_step runtime-dependencies env -i PATH=/usr/bin:/bin HOME="$private" LC_ALL=C PIP_CONFIG_FILE=/dev/null \
    "$venv/bin/python3" -I -m pip install --disable-pip-version-check --no-input --no-cache-dir \
    -r "$appdir/requirements-production-lock.txt" -r "$appdir/requirements-database.txt"
chmod -R a+rX,go-w "$venv"
printf '%s\n' "$point" >"$fixture/point"
fixture_step fixture-egress-fence nft -f - <<NFT
table inet $egress {
    chain output {
        type filter hook output priority -20; policy accept;
        meta skuid { $(id -u "$app"), $(id -u "$rec"), $(id -u "$db"), $(id -u "$edge") } oifname != "lo" reject
    }
}
NFT
for identity in "root:root" "application:$app" "recovery:$rec" "database:$db" "edge:$edge"; do
    role=${identity%%:*}
    user=${identity#*:}
    legacy_log=$private/legacy-$role.log
    if as "$user" /usr/bin/python3 -I -B "$probe" legacy "$runner_venv" >"$legacy_log" 2>&1 &&
       as "$user" "$runner_venv/bin/python3" -I -B -c 'pass' >>"$legacy_log" 2>&1; then
        printf 'ACTIVATED_FIXTURE_LEGACY_INTERPRETER role=%s access=ok\n' "$role"
    else
        printf 'ACTIVATED_FIXTURE_LEGACY_INTERPRETER role=%s access=refused\n' "$role"
        /usr/bin/python3 -I -B "$probe" diagnose "$legacy_log" probe || true
    fi
    # Running through runuser verifies exec and traversal, including native library imports.
    fixture_step "identity-$role-access" as "$user" /usr/bin/python3 -I -B "$probe" access \
        "$fixture" "$venv" "$package" "$appdir" "$role"
    fixture_step "identity-$role-imports" as "$user" "$venv/bin/python3" -I -B "$probe" imports "$venv"
done
# The execution context of the later recovery commands, before anything is built: each identity starts at /, and the
# recovery identity's git reads the package bundle (repository discovery included) as the recovery checkout will.
for identity in "application:$app" "recovery:$rec" "database:$db" "edge:$edge"; do
    # shellcheck disable=SC2016  # expanded by the identity's own shell
    fixture_step "identity-${identity%%:*}-working-directory" as "${identity#*:}" /bin/sh -c 'test "$(pwd -P)" = /'
done
fixture_step identity-recovery-git-bundle as "$rec" git ls-remote --heads "$bundle" "$ref"
fixture_step identity-recovery-provision-entrypoint as "$rec" "$venv/bin/python3" -I -B "$package/provision_roles.py" --help
printf '%s\n' ACTIVATED_FIXTURE_ISOLATED_RUNTIME_PASS
fixture_step postgres-init-source as "$rec" "$pg/initdb" -D "$src/pg" -U "$rec" \
    --auth-local=peer --auth-host=scram-sha-256 --no-locale --encoding=UTF8
fixture_step postgres-init-target as "$rec" "$pg/initdb" -D "$target/pg" -U "$rec" \
    --auth-local=peer --auth-host=scram-sha-256 --no-locale --encoding=UTF8
cat >"$target/pg/pg_hba.conf" <<HBA
local all $rec peer
local all $db peer
local all all scram-sha-256
HBA
# Append to the source's peer rules only for the bootstrap OS-user administrator.
cat >"$src/pg/pg_hba.conf" <<HBA
local all $rec peer
local all all scram-sha-256
host all all 127.0.0.1/32 scram-sha-256
HBA
pg_start() {
    as "$1" "$pg/pg_ctl" -D "$2/pg" -l "$2/pg/server.log" \
        -o "-c listen_addresses=$4 -k $2/socket -p $3" -w -t 20 start
}
fixture_step postgres-start-source pg_start "$rec" "$src" "$source_port" 127.0.0.1
fixture_step postgres-start-target pg_start "$rec" "$target" "$target_port" "''"
migrate_password=$(openssl rand -hex 24)
app_password=$(openssl rand -hex 24)
reg_password=$(openssl rand -hex 24)
source_admin_password=$(openssl rand -hex 24)
target_admin_password=$(openssl rand -hex 24)
printf '%s' "$app_password" >"$private/app-password"
printf '%s' "$reg_password" >"$private/registration-password"
fixture_step source-create-roles query "$rec" "$rec" "$src/socket" "$source_port" postgres <<SQL
CREATE ROLE kalillac_owner NOLOGIN NOINHERIT;
CREATE ROLE kalillac_v1_service NOLOGIN NOINHERIT;
CREATE ROLE kalillac_v1_executor NOLOGIN NOINHERIT;
CREATE ROLE kalillac_migrate LOGIN NOINHERIT PASSWORD '$migrate_password';
CREATE ROLE kalillac_app LOGIN NOINHERIT PASSWORD '$app_password';
CREATE ROLE kalillac_registration LOGIN NOINHERIT PASSWORD '$reg_password';
CREATE ROLE fixture_admin LOGIN SUPERUSER PASSWORD '$source_admin_password';
GRANT kalillac_owner TO kalillac_migrate;
GRANT kalillac_v1_executor TO kalillac_owner WITH INHERIT FALSE, SET TRUE;
CREATE DATABASE kalillac OWNER kalillac_owner;
REVOKE CONNECT ON DATABASE kalillac FROM PUBLIC;
GRANT CONNECT ON DATABASE kalillac TO kalillac_migrate, kalillac_app, kalillac_registration;
SQL
fixture_step source-create-schema source_sql <<'SQL'
SET ROLE kalillac_owner;
CREATE SCHEMA kalillac AUTHORIZATION kalillac_owner;
GRANT USAGE ON SCHEMA kalillac TO kalillac_app;
SQL
roles_env=(KALILLAC_DB_ENABLED=1 KALILLAC_MIGRATION_OWNER_ROLE=kalillac_owner KALILLAC_MIGRATION_APP_ROLE=kalillac_app
    KALILLAC_MIGRATION_REGISTRATION_ROLE=kalillac_registration KALILLAC_V1_SECURITY_SERVICE_ROLE=kalillac_v1_service
    KALILLAC_V1_SECURITY_EXECUTOR_ROLE=kalillac_v1_executor KALILLAC_V1_SECURITY_OPERATOR_ROLE=kalillac_v1_operator
    KALILLAC_ADMIN_ROLE=kalillac_admin)
fixture_alembic() (
    cd "$appdir/candidate" &&
        env -i PATH=/usr/bin:/bin HOME="$private" LC_ALL=C "${roles_env[@]}" \
        KALILLAC_DATABASE_URL="postgresql+psycopg://kalillac_migrate:$migrate_password@127.0.0.1:$source_port/kalillac" \
        "$venv/bin/python3" -B -m alembic -c alembic.ini upgrade "$1"
)
fixture_step migrate-0015 fixture_alembic 0015_finance_ledger
fixture_step provision-roles as "$rec" "$venv/bin/python3" -I -B "$package/provision_roles.py" apply \
    --socket "$src/socket" --port "$source_port" --database kalillac --operator-role kalillac_v1_operator \
    --admin-role kalillac_admin
fixture_step migrate-head fixture_alembic head
revision=$(source_sql -c 'SELECT version_num FROM kalillac.alembic_version')
instance=$(source_sql -c 'SELECT database_instance_id FROM kalillac.account_registration_activation')
# A verified synthetic legacy account, written before registration activation with the real guards enabled.
fixture_step source-insert-synthetic-account source_sql <<'SQL'
INSERT INTO kalillac.users (id, email, password_hash, created_at, updated_at, is_active, email_verified_at)
VALUES ('00000000-0000-4000-8000-0000000000a1', 'fixture@rehearsal.invalid', 'synthetic-never-used', now(), now(), false, now());
SQL
v1_credential() {   # v1_credential <role> [deployment, default the source's]
    printf '{"format_version":1,"role":"%s","database_instance_id":"%s","deployment_id":"%s","password":"%s"}\n' \
        "$1" "$instance" "${2:-$deployment}" "$(v1_password)"
}
v1_credential kalillac_v1_service | protected "$fixture/operator/source-service.json"
v1_credential kalillac_v1_operator | protected "$fixture/operator/source-operator.json"
printf 'postgresql+psycopg://fixture_admin:%s@127.0.0.1:%s/kalillac' "$source_admin_password" "$source_port" \
    | protected "$fixture/operator/source-admin.url"
activate_v1() (
    cd "$appdir/candidate" &&
        as "$app" env "${roles_env[@]}" KALILLAC_DEPLOYMENT_ID="$deployment" \
        KALILLAC_V1_TRANSITION_ADMIN_URL_FILE="$fixture/operator/source-admin.url" \
        KALILLAC_V1_SERVICE_CREDENTIALS_FILE="$fixture/operator/source-service.json" \
        KALILLAC_V1_OPERATOR_CREDENTIALS_FILE="$fixture/operator/source-operator.json" \
        KALILLAC_V1_OPERATOR_RECORD_FILE="$fixture/records/source.jsonl" \
        KALILLAC_DATABASE_URL="postgresql+psycopg://kalillac_app:$app_password@127.0.0.1:$source_port/kalillac" \
        "$venv/bin/python3" -B tools/v1_security_transition.py activate --release-sha "$release" --apply
)
fixture_step activate-v1 activate_v1
fixture_step activate-registration env PGHOST="$src/socket" PGPORT="$source_port" \
    "$venv/bin/python3" -I -B "$package/registration_activation.py" apply \
    --deployment-id "$deployment" --release-sha "$release" --stopped-release "$release" \
    --lease-id "$(cat /proc/sys/kernel/random/uuid)" --database kalillac --schema kalillac --owner-role kalillac_owner \
    --app-role kalillac_app --registration-role kalillac_registration --db-os-user "$rec" --db-host 127.0.0.1 \
    --db-port "$source_port" --service-user "$app" --service-group "$app" --protected-dir "$fixture/protected" \
    --login-credential "$private/registration-password" --run-dir "$private/activation" --release-cwd "$appdir/candidate" \
    --venv-python "$venv/bin/python3" --expect-latch active
[[ $(source_sql -c 'SELECT state FROM kalillac.account_registration_activation') == active_zero_legacy ]]
fixture_step source-login-fence source_sql -c "ALTER ROLE kalillac_migrate NOLOGIN; ALTER ROLE kalillac_app NOLOGIN; ALTER ROLE kalillac_registration NOLOGIN"
fixture_step postgres-stop-source-tcp as "$rec" "$pg/pg_ctl" -D "$src/pg" -m fast -w -t 20 stop
fixture_step postgres-start-source-peer pg_start "$rec" "$src" "$source_port" "''"

mark signed-encrypted-recovery
dr_checkout=$vault/release
fixture_step recovery-checkout-clone as "$rec" git clone --quiet --branch "${ref#refs/heads/}" "$bundle" "$dr_checkout"
fixture_step recovery-checkout-pin as "$rec" git -C "$dr_checkout" -c advice.detachedHead=false checkout --quiet --detach "$release"
sample=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/xxxxxxxxxxxxxxxxxxxxxx
install -d -o "$rec" -g "$rec" -m 0700 "$src/files/${sample%/*}"
printf 'synthetic recovery file\n' >"$src/files/$sample.bin"
printf '{"file_id":"xxxxxxxxxxxxxxxxxxxxxx","size":%s}\n' "$(stat -c %s "$src/files/$sample.bin")" >"$src/files/$sample.json"
chown "$rec:$rec" "$src/files/$sample."{bin,json}
fixture_step snapshot-bind mount --bind "$src/files" "$snapshot"
mounted=yes
fixture_step snapshot-read-only mount -o remount,bind,ro "$snapshot"
fixture_step recovery-age-key as "$rec" age-keygen -o "$vault/decrypt"
fixture_step recovery-age-recipient as "$rec" age-keygen -y "$vault/decrypt"
install -o "$rec" -g "$rec" -m 0600 "$private/recovery-age-recipient.log" "$vault/recipients"
fixture_step recovery-signing-key as "$rec" ssh-keygen -q -t ed25519 -N '' -f "$vault/signing"
printf 'kalillac-backup %s\n' "$(cut -d' ' -f1,2 "$vault/signing.pub")" >"$vault/allowed_signers"
install -o "$rec" -g "$rec" -m 0600 "$fixture/protected/registration-keyring.json" "$vault/registration-key"
system_id=$(source_sql -c 'SELECT system_identifier FROM pg_control_system()')
fixture_step recovery-descriptor python3 -I -B "$probe" source "$vault" "$src" "$snapshot" "$dr_checkout" \
    "$release" "$revision" "$deployment" "$point" "$source_port" "$rec" "$system_id" "$instance"
chown "$rec:$rec" "$vault/"{recipients,allowed_signers,source.json,custody.json}
dr() {
    as "$rec" "$venv/bin/python3" -B "$appdir/deploy/recovery/recovery.py" "$@"
}
authorized() {
    local response token rc
    if response=$(dr "$@"); then
        token=$(python3 -I -c 'import json,sys; r=json.load(sys.stdin); assert r["status"]=="dry_run"; print(r["authorization"])' <<<"$response") || return
    else
        rc=$?
        printf '%s\n' "$response"
        return "$rc"
    fi
    dr "$@" --authorize "$token" --apply
}
create=(create --source "$vault/source.json" --destination "$fixture/collection" --point "$point" --recipients "$vault/recipients"
    --signing-key "$vault/signing" --allowed-signers "$vault/allowed_signers" --custody "$vault/custody.json")
fixture_step recovery-create authorized "${create[@]}"
fixture_step recovery-inspect dr inspect --collection "$fixture/collection" --point "$point" --allowed-signers "$vault/allowed_signers" \
    --identity "$vault/decrypt" --custody "$vault/custody.json"
fixture_step target-db-initialize query "$rec" "$rec" "$target/socket" "$target_port" postgres \
    -c "CREATE ROLE $db SUPERUSER LOGIN" -c "CREATE DATABASE $database"
dump_roles() {
    as "$rec" "$pg/pg_dumpall" -h "$src/socket" -p "$source_port" -U "$rec" --roles-only \
        | sed -E "/^(CREATE|ALTER) ROLE $rec( |;)/d"
}
fixture_step recovery-export-roles dump_roles
fixture_step target-import-roles target_sql <"$private/recovery-export-roles.log"
fixture_step target-configure-roles target_sql -c "ALTER ROLE fixture_admin PASSWORD '$target_admin_password';
    ALTER ROLE kalillac_v1_service NOLOGIN; ALTER ROLE kalillac_v1_operator NOLOGIN;
    REVOKE CONNECT ON DATABASE $database FROM PUBLIC;
    GRANT CONNECT ON DATABASE $database TO kalillac_app, kalillac_registration, kalillac_migrate,
        kalillac_v1_service, kalillac_v1_operator"
target_system=$(target_sql -c 'SELECT system_identifier FROM pg_control_system()')
fixture_step recovery-register-target authorized register-target --target "$target" --target-id "$target_id" \
    --port "$target_port" --system-id "$target_system" --user "$rec"
fixture_step recovery-restore authorized restore --target "$target" --target-id "$target_id" --collection "$fixture/collection" --point "$point" \
    --allowed-signers "$vault/allowed_signers" --identity "$vault/decrypt" --custody "$vault/custody.json" \
    --application "$dr_checkout"
[[ $(target_sql -c 'SELECT version_num FROM kalillac.alembic_version') == "$revision" ]]
cmp "$src/files/$sample.bin" "$target/restore/files/$sample.bin"
cp -a "$target/restore/files/." "$fixture/served-files/"
chown -R "$app:$app" "$fixture/served-files"
printf '%s\n' ACTIVATED_FIXTURE_SIGNED_ENCRYPTED_RESTORE_PASS

mark establish-independent-custody
fixture_step postgres-stop-target-for-custody as "$rec" "$pg/pg_ctl" -D "$target/pg" -m fast -w -t 20 stop
chown root:root "$target"
chmod 0755 "$target"
chown -R root:root "$target/restore"
chown -R "$db:$db" "$target/pg" "$target/socket"
target_owner=$db
fixture_step postgres-start-target-custodian pg_start "$db" "$target" "$target_port" "''"
# initdb's bootstrap role must retain SUPERUSER. Clear its credentials and fence all new sessions.
fixture_step target-disable-recovery-db-role target_sql -c "ALTER ROLE $rec NOLOGIN PASSWORD NULL"
take_custody() {   # take_custody <target> <database> <target id>
    local receipt
    receipt=$(python3 -I -B "$package/registration_rebind.py" custody --recovery-target "$1" \
        --database "$2" --db-os-user "$db") || { printf '%s\n' "$receipt"; return 1; }
    [[ $receipt == "REGISTRATION_TARGET_CUSTODY $3" &&
       $(stat -c '%u:%g:%a' "$1") == 0:0:711 &&
       $(stat -c '%u:%g:%a' "$1/socket") == 0:0:711 &&
       $(stat -c '%u:%g:%a' "$1/.kalillac-dr-target.json") == 0:0:444 ]]
}
fixture_step target-custody take_custody "$target" "$database" "$target_id"
mark target-custody-assertions
[[ $(target_sql -c "SELECT NOT rolcanlogin AND rolpassword IS NULL FROM pg_authid WHERE rolname = '$rec'") == t ]]
target_rejects_recovery_login() {
    if query "$rec" "$rec" "$target/socket" "$target_port" "$database" -c 'SELECT 1'; then
        return 1
    fi
    return 0
}
fixture_step target-recovery-peer-refused target_rejects_recovery_login
grep -Fq 'is not permitted to log in' "$private/target-recovery-peer-refused.log"
if python3 -I -B "$package/registration_rebind.py" endpoint --recovery-target "$target" --database "$database" \
    >"$private/registered-user-endpoint.log" 2>&1; then exit 1; fi
grep -Fq 'the recovery target' "$private/registered-user-endpoint.log"
[[ $(target_sql -c 'SHOW listen_addresses') == "" ]]
[[ $(target_sql -c 'SHOW unix_socket_directories') == "$target/socket" ]]
[[ $("$venv/bin/python3" -I -B -c 'import os,sys; print(os.stat(sys.argv[1]).st_uid)' "$target/pg") == "$(id -u "$db")" ]]
for user in "$rec" "$app" "$db"; do
    if as "$user" test -w "$target" || as "$user" test -w "$target/socket" ||
        as "$user" test -w "$target/.kalillac-dr-target.json"; then exit 1; fi
done
for user in "$rec" "$app"; do
    if as "$user" test -w "$target/pg"; then exit 1; fi
done
printf '%s\n' ACTIVATED_FIXTURE_ROOT_CUSTODY_PASS
v1_credential kalillac_v1_operator "$recovery_deployment" | protected "$fixture/operator/target-operator.json"
v1_credential kalillac_v1_service "$recovery_deployment" | protected "$fixture/operator/target-service.json"
printf 'postgresql+psycopg://fixture_admin:%s@/%s?host=%s/socket&port=%s' \
    "$target_admin_password" "$database" "$target" "$target_port" | protected "$fixture/operator/target-admin.url"
cat >"$private/v1.env" <<ENV
KALILLAC_V1_TRANSITION_ADMIN_URL_FILE=$fixture/operator/target-admin.url
KALILLAC_V1_OPERATOR_CREDENTIALS_FILE=$fixture/operator/target-operator.json
KALILLAC_V1_OPERATOR_RECORD_FILE=$fixture/records/target.jsonl
ENV
mark signatures
[[ ! -e /etc/kalillac && ! -L /etc/kalillac ]] || {
    echo 'Refusing to use existing /etc/kalillac state on the disposable runner' >&2; exit 2;
}
mkdir -m 0755 /etc/kalillac
created_etc=yes
mkdir -m 0755 "$recovery_etc"
created_recovery_etc=yes
fixture_step operator-signing-key ssh-keygen -q -t ed25519 -N '' -f "$private/operator"
operator_key=$(cut -d' ' -f1,2 "$private/operator.pub")
printf 'kalillac-recovery-operator %s\n' "$operator_key" >"$recovery_etc/operator_signers"
installed_signers=yes
install -m 0644 "$vault/allowed_signers" "$recovery_etc/allowed_signers"
chmod 0644 "$recovery_etc/operator_signers"
target_identity=$(target_sql -c "SELECT system_identifier || ':' || (SELECT oid FROM pg_database WHERE datname=current_database()) FROM pg_control_system()")
target_sql -c 'SELECT row_to_json(r) FROM kalillac.account_registration_activation r' >"$private/row.json"
fixture_step handoff-authority-files python3 -I -B "$probe" authorization "$fixture" "$point" "$target_identity" "$target_id" \
    "$database" "$target_port" "$recovery_deployment"
fixture_step sign-registration ssh-keygen -q -Y sign -n kalillac-registration-rebind -f "$private/operator" "$fixture/authorization"
fixture_step sign-reconciliation ssh-keygen -q -Y sign -n kalillac-restore-reconciliation -f "$private/operator" "$fixture/reconciliation.json"
fixture_step sign-obligation-reconciliation ssh-keygen -q -Y sign -n kalillac-restore-reconciliation -f "$private/operator" "$fixture/reconciliation-obligation.json"

mark systemd-and-loopback-tls
fixture_step define-service-runtime python3 -I -B "$probe" runtime "$fixture" "$appdir" "$venv" "$release" \
    "$recovery_deployment" "$database" "$target_port" "$app_port" "$tls_port" "$app" "$rec" "$db" "$edge" "$service"
chgrp "$app" "$appdir/launch-production.py"
chmod 0640 "$appdir/launch-production.py"
fixture_step generate-edge-tls openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 1 -subj /CN=127.0.0.1 \
    -addext subjectAltName=IP:127.0.0.1 -keyout "$private/edge.key" -out "$fixture/edge-ca.pem"
printf '<!doctype html><script src="app.js?v=qualification"></script>\n' >"$fixture/www/app/index.html"
chmod 0644 "$fixture/www/app/index.html"
fixture_step install-application-unit install -m 0644 "$private/app.service" "/run/systemd/system/$service"
fixture_step install-edge-unit install -m 0644 "$private/edge.service" "/run/systemd/system/$edge_service"
fixture_step systemd-load-fixture-units systemctl daemon-reload
fixture_step systemd-start-edge systemctl start "$edge_service"
edge_status() {
    curl -sS --max-time 5 --cacert "$fixture/edge-ca.pem" -o /dev/null -w '%{http_code}\n' \
        "https://127.0.0.1:$tls_port/api/health"
}
# The edge unit is Type=exec: `systemctl start` returns once nginx is exec'd, before it listens (hosted run 48716408378,
# curl exit 7 under a millisecond later). The gate waits, bounded, for this unit's own 127.0.0.1 listener, then
# requires the fenced answer, exactly 502 over verified TLS. A stopped unit, a foreign listener, a TLS failure or any
# other answer refuses at once, with fixed diagnostic records kept in the qualification log.
fixture_step edge-check-before-handoff bash "$script/edge-readiness.sh" "$edge_service" "$tls_port" "$fixture/edge-ca.pem" 502
grep -Ex "EDGE_READY listener=127\.0\.0\.1:$tls_port status=502 waited_ms=[0-9]+" "$private/edge-check-before-handoff.log"
if nft list table inet kalillac_traffic_fence >/dev/null 2>&1; then exit 1; fi   # `!` alone never stops set -e
touch "$private/fence-table"
fixture_step activated-handoff bash "$script/activated-restore-handoff.sh" "$fixture" "$release" "$tooling"

clone_fence() (
    set -- "$short"
    export KALILLAC_DEPLOY_ENV="$fixture/disposable.env"
    # shellcheck source=/dev/null
    source "$package/lib.sh" &&
        load_all_conf &&
        traffic_fence_on
)
mark second-recovery-point
# A signed encrypted point of D2's own state, taken by the same recovery tool with the service stopped behind the edge
# fence. In custody the cluster's pg/ belongs to the database identity, which alone may read it (the tool admits only
# directories of root or its own user): the point is taken as that identity, from its own copy of the vault's keys,
# then handed by root to the recovery identity, as an operator moves a point between hosts.
fixture_step d2-edge-fence clone_fence
fixture_step d2-stop-app systemctl stop "$service"
vault2=$fixture/vault-d2 collection2=$fixture/collection-d2
install -d -o "$db" -g "$db" -m 0700 "$vault2" "$collection2"
for key in signing recipients allowed_signers registration-key; do
    install -o "$db" -g "$db" -m 0600 "$vault/$key" "$vault2/$key"
done
fixture_step d2-checkout-clone as "$db" git clone --quiet --branch "${ref#refs/heads/}" "$bundle" "$vault2/release"
fixture_step d2-checkout-pin as "$db" git -C "$vault2/release" -c advice.detachedHead=false checkout --quiet --detach "$release"
dump_d2_roles() {
    as "$db" "$pg/pg_dumpall" -h "$target/socket" -p "$target_port" -U "$db" --roles-only \
        | sed -E "/^(CREATE|ALTER) ROLE ($rec|$db)( |;)/d"
}
fixture_step d2-export-roles dump_d2_roles
install -d -o "$db" -g "$db" -m 0755 "$fixture/d2-files" "$snapshot2"
cp -a "$fixture/served-files/." "$fixture/d2-files/"
chown -R "$db:$db" "$fixture/d2-files"
fixture_step d2-snapshot-bind mount --bind "$fixture/d2-files" "$snapshot2"
mounted2=yes
fixture_step d2-snapshot-read-only mount -o remount,bind,ro "$snapshot2"
fixture_step d2-recovery-descriptor python3 -I -B "$probe" source "$vault2" "$target" "$snapshot2" "$vault2/release" \
    "$release" "$revision" "$recovery_deployment" "$point3" "$target_port" "$db" "$target_system" "$instance" \
    "$database" source.json
chown "$db:$db" "$vault2/"{source.json,custody.json}
d2_dr() {
    as "$db" "$venv/bin/python3" -B "$appdir/deploy/recovery/recovery.py" "$@"
}
d2_authorized() {
    local response token rc
    if response=$(d2_dr "$@"); then
        token=$(python3 -I -c 'import json,sys; r=json.load(sys.stdin); assert r["status"]=="dry_run"; print(r["authorization"])' <<<"$response") || return
    else
        rc=$?
        printf '%s\n' "$response"
        return "$rc"
    fi
    d2_dr "$@" --authorize "$token" --apply
}
fixture_step d2-recovery-create d2_authorized create --source "$vault2/source.json" --destination "$collection2" \
    --point "$point3" --recipients "$vault2/recipients" --signing-key "$vault2/signing" \
    --allowed-signers "$vault2/allowed_signers" --custody "$vault2/custody.json"
fixture_step d2-snapshot-unmount umount -- "$snapshot2"
mounted2=no
# The finished point, handed to the recovery identity, verified by it with its own keys before any restore.
chown -R "$rec:$rec" "$collection2"
fixture_step d2-recovery-inspect dr inspect --collection "$collection2" --point "$point3" \
    --allowed-signers "$vault/allowed_signers" --identity "$vault/decrypt" --custody "$vault/custody.json"
printf '%s\n' "$point3" >"$fixture/point3"
printf '%s\n' ACTIVATED_SECOND_RECOVERY_POINT_PASS

mark physical-cluster-substitution
fixture_step clone-edge-fence clone_fence
fixture_step clone-stop-app systemctl stop "$service"
fixture_step clone-stop-original-postgres as "$db" "$pg/pg_ctl" -D "$target/pg" -m fast -w -t 20 stop
rm -f -- "$target/socket/.s.PGSQL.$target_port" "$target/socket/.s.PGSQL.$target_port.lock"
chown "$db:$db" "$target/socket"
chmod 0700 "$target/socket"
mv "$target/pg" "$private/original-pg"
fixture_step clone-copy-stopped-postgres cp -a "$private/original-pg" "$target/substitute"
mv "$target/substitute" "$target/pg"
fixture_step clone-start-postgres pg_start "$db" "$target" "$target_port" "''"
fixture_step clone-custody take_custody "$target" "$database" "$target_id"
mark clone-identity-and-login
[[ $(target_sql -c "SELECT system_identifier || ':' || (SELECT oid FROM pg_database WHERE datname=current_database()) FROM pg_control_system()") == "$target_identity" ]]
{
    printf '%s:%s:%s:kalillac_app:' "$target/socket" "$target_port" "$database"
    cat "$private/app-password"
    printf '\n'
} | install -o "$app" -g "$app" -m 0600 /dev/stdin "$fixture/records/clone.pgpass"
clone_role=$(as "$app" env PGPASSFILE="$fixture/records/clone.pgpass" "$pg/psql" -XAtqw -v ON_ERROR_STOP=1 \
    -h "$target/socket" -p "$target_port" -U kalillac_app -d "$database" -c "SELECT current_user")
rm -f -- "$fixture/records/clone.pgpass"
[[ $clone_role == kalillac_app ]]
printf '%s\n' ACTIVATED_HANDOFF_CLONE_SAME_CONTROL_TUPLE
systemctl reset-failed "$service" || true
launch_clone_app() { systemctl start "$service" || printf '%s\n' 'Clone startup returned a failure; verify its journal verdict'; }
fixture_step clone-launch-app launch_clone_app
mark clone-verdict
invocation=$(systemctl show -p InvocationID --value "$service")
[[ $invocation =~ ^[a-f0-9]{32}$ && $invocation != 00000000000000000000000000000000 ]]
for ((attempt = 0; attempt < 30; ++attempt)); do
    if journalctl "_SYSTEMD_INVOCATION_ID=$invocation" --no-pager -o cat | grep -F 'REGISTRATION_CONFIG_INVALID' >/dev/null; then
        break
    fi
    if curl -fsS --max-time 1 "http://127.0.0.1:$app_port/api/health" >/dev/null 2>&1; then exit 1; fi
    sleep 1
done
((attempt < 30))
fixture_step clone-edge-remains-fenced edge_status
[[ $(<"$private/clone-edge-remains-fenced.log") =~ ^5[0-9][0-9]$ ]]
printf '%s\n' ACTIVATED_HANDOFF_COLD_CLONE_REFUSED

mark retire-d2-service
# D2's synthetic service is retired before D3's is installed: stopped and shown inactive, its unit configuration
# removed and systemd reloaded, so it no longer loads the runtime credentials the D3 handoff rotates (the production
# preflight, runtime_credentials_ok, refuses any other installed unit that loads them, running or not).
fixture_step d2-service-stop systemctl stop "$service"
d2_service_inactive() {
    if systemctl is-active --quiet "$service"; then return 1; fi
    [[ $(systemctl show -p ActiveState --value "$service") =~ ^(inactive|failed)$ ]]
}
fixture_step d2-service-inactive d2_service_inactive
systemctl reset-failed "$service" 2>/dev/null || true
rm -f -- "/run/systemd/system/$service"
[[ $service =~ ^kalillac-deploytest-[a-f0-9]{10}\.service$ ]]
rm -rf -- "/run/systemd/system/$service.d"
fixture_step d2-service-retire-reload systemctl daemon-reload
d2_service_retired() {
    [[ $(systemctl show -p LoadState --value "$service") == not-found && ! -e /run/systemd/system/$service ]]
}
fixture_step d2-service-retired d2_service_retired
printf '%s\n' ACTIVATED_D2_SERVICE_RETIRED

mark second-recovery-target
# D2's point restored onto a fresh target, registered and taken into independent root custody exactly as the first.
target3_sql() { query "$target3_owner" "$target3_owner" "$target3/socket" "$target3_port" "$database3" "$@"; }
install -d -o "$rec" -g "$rec" -m 0700 "$target3" "$target3/socket"
fixture_step postgres-init-target3 as "$rec" "$pg/initdb" -D "$target3/pg" -U "$rec" \
    --auth-local=peer --auth-host=scram-sha-256 --no-locale --encoding=UTF8
cat >"$target3/pg/pg_hba.conf" <<HBA
local all $rec peer
local all $db peer
local all all scram-sha-256
HBA
fixture_step postgres-start-target3 pg_start "$rec" "$target3" "$target3_port" "''"
fixture_step target3-db-initialize query "$rec" "$rec" "$target3/socket" "$target3_port" postgres \
    -c "CREATE ROLE $db SUPERUSER LOGIN" -c "CREATE DATABASE $database3"
fixture_step target3-import-roles target3_sql <"$private/d2-export-roles.log"
target3_admin_password=$(openssl rand -hex 24)
fixture_step target3-configure-roles target3_sql -c "ALTER ROLE fixture_admin PASSWORD '$target3_admin_password';
    ALTER ROLE kalillac_migrate NOLOGIN; ALTER ROLE kalillac_app NOLOGIN; ALTER ROLE kalillac_registration NOLOGIN;
    ALTER ROLE kalillac_v1_service NOLOGIN; ALTER ROLE kalillac_v1_operator NOLOGIN;
    REVOKE CONNECT ON DATABASE $database3 FROM PUBLIC;
    GRANT CONNECT ON DATABASE $database3 TO kalillac_app, kalillac_registration, kalillac_migrate,
        kalillac_v1_service, kalillac_v1_operator"
target3_system=$(target3_sql -c 'SELECT system_identifier FROM pg_control_system()')
fixture_step recovery-register-target3 authorized register-target --target "$target3" --target-id "$target3_id" \
    --port "$target3_port" --system-id "$target3_system" --user "$rec"
fixture_step recovery-restore-d2-point authorized restore --target "$target3" --target-id "$target3_id" \
    --collection "$collection2" --point "$point3" --allowed-signers "$vault/allowed_signers" \
    --identity "$vault/decrypt" --custody "$vault/custody.json" --application "$dr_checkout"
[[ $(target3_sql -c 'SELECT version_num FROM kalillac.alembic_version') == "$revision" ]]
cmp "$fixture/d2-files/$sample.bin" "$target3/restore/files/$sample.bin"
install -d -o "$app" -g "$app" -m 0700 "$fixture/served-files3"
cp -a "$target3/restore/files/." "$fixture/served-files3/"
chown -R "$app:$app" "$fixture/served-files3"
fixture_step postgres-stop-target3-for-custody as "$rec" "$pg/pg_ctl" -D "$target3/pg" -m fast -w -t 20 stop
chown root:root "$target3"
chmod 0755 "$target3"
chown -R root:root "$target3/restore"
chown -R "$db:$db" "$target3/pg" "$target3/socket"
target3_owner=$db
fixture_step postgres-start-target3-custodian pg_start "$db" "$target3" "$target3_port" "''"
fixture_step target3-disable-recovery-db-role target3_sql -c "ALTER ROLE $rec NOLOGIN PASSWORD NULL"
fixture_step target3-custody take_custody "$target3" "$database3" "$target3_id"
for user in "$rec" "$app" "$db"; do
    if as "$user" test -w "$target3" || as "$user" test -w "$target3/socket" ||
        as "$user" test -w "$target3/.kalillac-dr-target.json"; then exit 1; fi
done
printf '%s\n' ACTIVATED_SECOND_RECOVERY_TARGET_CUSTODY_PASS
v1_credential kalillac_v1_operator "$third_deployment" | protected "$fixture/operator/target3-operator.json"
v1_credential kalillac_v1_service "$third_deployment" | protected "$fixture/operator/target3-service.json"
printf 'postgresql+psycopg://fixture_admin:%s@/%s?host=%s/socket&port=%s' \
    "$target3_admin_password" "$database3" "$target3" "$target3_port" | protected "$fixture/operator/target3-admin.url"
cat >"$private/v13.env" <<ENV
KALILLAC_V1_TRANSITION_ADMIN_URL_FILE=$fixture/operator/target3-admin.url
KALILLAC_V1_OPERATOR_CREDENTIALS_FILE=$fixture/operator/target3-operator.json
KALILLAC_V1_OPERATOR_RECORD_FILE=$fixture/records/target3.jsonl
ENV
target3_identity=$(target3_sql -c "SELECT system_identifier || ':' || (SELECT oid FROM pg_database WHERE datname=current_database()) FROM pg_control_system()")
fixture_step second-authority-files python3 -I -B "$probe" authorization "$fixture" "$point3" "$target3_identity" \
    "$target3_id" "$database3" "$target3_port" "$third_deployment" target3 3
fixture_step sign-second-registration ssh-keygen -q -Y sign -n kalillac-registration-rebind -f "$private/operator" "$fixture/authorization3"
fixture_step sign-second-reconciliation ssh-keygen -q -Y sign -n kalillac-restore-reconciliation -f "$private/operator" "$fixture/reconciliation3.json"
fixture_step define-second-runtime python3 -I -B "$probe" runtime "$fixture" "$appdir" "$venv" "$release" \
    "$third_deployment" "$database3" "$target3_port" "$app_port" "$tls_port" "$app" "$rec" "$db" "$edge" "$service3" 3
fixture_step install-second-application-unit install -m 0644 "$private/app3.service" "/run/systemd/system/$service3"
fixture_step systemd-load-second-unit systemctl daemon-reload
# The packaged credential guard (lib.sh, unchanged) against D3's configuration, run as the production tools run it: a
# fresh process, so none of this fixture's traps, shell options or variables reach it, and errexit is not suspended by
# fixture_step's ||. Hosted run 48841414915: inherited through set -E, the fixture's ERR trap (which prints to stdout)
# fired on the guard's grep over a missing UNIT_DIRS entry inside a command substitution, and its words were listed
# as loaders. The loaders' stdout and stderr are kept apart and only their classification is published.
packaged_credentials() {   # packaged_credentials <unit-dirs|loaders|preflight>
    /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C KALILLAC_DEPLOY_ENV="$fixture/disposable3.env" \
        /bin/bash -c '
            source "$1/lib.sh"
            case $2 in
                unit-dirs) printf "%s\n" $UNIT_DIRS ;;
                loaders) load_all_conf; runtime_credential_loaders ;;
                preflight) load_all_conf; runtime_credentials_ok; printf "%s\n" RUNTIME_CREDENTIALS_PREFLIGHT_PASS ;;
                *) exit 64 ;;
            esac' packaged-credentials "$package" "$1"
}
credential_residue() {   # the packaged guard's own UNIT_DIRS: no D2 or decoy entry or fixture symlink; only D3 names a credential
    local dirs
    dirs=$(packaged_credentials unit-dirs) || return 1
    [[ -n $dirs ]] || return 1
    # shellcheck disable=SC2086  # one directory per word, as the guard itself expands UNIT_DIRS
    /usr/bin/python3 -I -B "$probe" residue "$id" "$service3" "$service" "$retired_decoy" "$edge_service" \
        "$private/app-password,$private/registration-password" $dirs
}
credential_loaders() {   # credential_loaders <expected classes, comma-separated>: stdout, stderr and status apart
    local rc=0
    packaged_credentials loaders >"$private/$stage.stdout" 2>"$private/$stage.stderr" || rc=$?
    /usr/bin/python3 -I -B "$probe" loaders "$private/$stage.stdout" "$private/$stage.stderr" "$rc" "$1" \
        "$service3" "$service" "$retired_decoy" "$edge_service"
}
credential_step() {   # credential_step <step> <command...>: the step, then its sanitized verdict line, pass or fail
    local step=$1 rc=0
    shift
    fixture_step "$step" "$@" || rc=$?
    grep -E '^ACTIVATED_CREDENTIAL_(UNIT_RESIDUE|LOADERS) ' "$private/$step.log" || true
    return "$rc"
}
credential_step second-credential-residue credential_residue
credential_step second-credential-loaders credential_loaders d3
fixture_step second-credential-preflight packaged_credentials preflight
[[ $(<"$private/second-credential-preflight.log") == RUNTIME_CREDENTIALS_PREFLIGHT_PASS ]]
# Negative control: an additional unit loading the same credentials, installed and never started, is listed and refused.
install -m 0644 "$private/app.service" "/run/systemd/system/$retired_decoy"
fixture_step credential-decoy-load systemctl daemon-reload
if systemctl is-active --quiet "$retired_decoy"; then exit 1; fi
credential_step credential-decoy-loaders credential_loaders d3,decoy
if packaged_credentials preflight >"$private/credential-decoy-refused.log" 2>&1; then exit 1; fi
grep -Fq "ERROR: $retired_decoy loads the runtime credential $private/app-password but is neither $service3 nor a writer unit" \
    "$private/credential-decoy-refused.log"
rm -f -- "/run/systemd/system/$retired_decoy"
fixture_step credential-decoy-unload systemctl daemon-reload
credential_step second-credential-residue-final credential_residue
credential_step second-credential-loaders-final credential_loaders d3
fixture_step second-credential-preflight-final packaged_credentials preflight
[[ $(<"$private/second-credential-preflight-final.log") == RUNTIME_CREDENTIALS_PREFLIGHT_PASS ]]
printf '%s\n' ACTIVATED_SECOND_RECOVERY_CREDENTIAL_PREFLIGHT_PASS
fixture_step second-recovery-handoff bash "$script/activated-second-recovery.sh" "$fixture" "$release" "$tooling"
printf '%s\n' ACTIVATED_RESTORE_QUALIFICATION_PASS
