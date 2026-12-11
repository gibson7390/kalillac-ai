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
fixture=$(mktemp -d /run/kalillac-activated-handoff.XXXXXXXX)
venv=""
private=$fixture/private
probe=$fixture/runtime-check.py
src=$fixture/source target=$fixture/target
vault=$fixture/vault snapshot=$fixture/snapshot
short=${release:0:8}
id=$(openssl rand -hex 5)
point=$(openssl rand -hex 16)
target_id=$(openssl rand -hex 16)
database=kalillac_dr_${target_id:0:16}
deployment=hosted-activated-handoff
source_port=55381 target_port=55382 app_port=55383 tls_port=55384
app=khapp_$id rec=khrec_$id db=khdb_$id edge=khedge_$id
service=kalillac-deploytest-$id.service
edge_service=${service%.service}-nginx.service
egress=kh_fixture_$id
appdir=$fixture/releases/kalillac-release-$short
recovery_etc=/etc/kalillac/recovery
stage=admission
source_owner=$rec target_owner=$rec
mounted=no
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
    systemctl stop "$edge_service" "$service" 2>/dev/null
    for unit in "$service" "$edge_service"; do
        rm -f -- "/run/systemd/system/$unit"
    done
    systemctl daemon-reload
    if [[ -f $src/pg/postmaster.pid ]]; then
        runuser -u "$source_owner" -- "$pg/pg_ctl" -D "$src/pg" -m immediate -w -t 15 stop >/dev/null
    fi
    if [[ -f $target/pg/postmaster.pid ]]; then
        runuser -u "$target_owner" -- "$pg/pg_ctl" -D "$target/pg" -m immediate -w -t 15 stop >/dev/null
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
    if [[ $mounted != yes ]] || umount -- "$snapshot"; then
        [[ $fixture =~ ^/run/kalillac-activated-handoff\.[A-Za-z0-9]+$ ]] && rm -rf -- "$fixture"
    fi
    if [[ $venv =~ ^/var/lib/kalillac-activated-runtime\.[A-Za-z0-9]+$ ]]; then rm -rf -- "$venv"; fi
    for user in "${users[@]}"; do userdel "$user" 2>/dev/null; done
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 143' TERM HUP INT
trap 'printf "ACTIVATED_FIXTURE_ERROR stage=%s line=%s\n" "$stage" "$LINENO"' ERR
mark() { stage=$1; printf 'ACTIVATED_FIXTURE_STAGE %s\n' "$stage"; }
as() { local user=$1; shift; runuser -u "$user" -- env -i PATH=/usr/bin:/bin HOME="$fixture" LC_ALL=C "$@"; }
fixture_step() {
    mark "$1"
    shift
    local rc log=$private/$stage.log diagnostic_mode=summary
    if "$@" >"$log" 2>&1; then
        printf 'ACTIVATED_FIXTURE_SUBSTEP_PASS stage=%s\n' "$stage"
        return
    else
        rc=$?
    fi
    printf 'ACTIVATED_FIXTURE_SUBSTEP_FAILED stage=%s exit=%d\n' "$stage" "$rc"
    case $stage in identity-*|runtime-protected-ancestry) diagnostic_mode=probe ;; esac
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
cp -a -- "$package" "$fixture/package"
package=$fixture/package
chown -hR root:root "$package"
chmod -R a+rX,go-w "$package"
bundle=$package/kalillac-source-$short.bundle
ref=$(git bundle list-heads "$bundle" | awk -v sha="$release" '$1 == sha && $2 ~ /^refs\/heads\// {print $2; exit}')
[[ -n $ref ]]
git clone --quiet --branch "${ref#refs/heads/}" "$bundle" "$appdir"
git -C "$appdir" -c advice.detachedHead=false checkout --quiet --detach "$release"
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
nft -f - <<NFT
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
fixture_step identity-recovery-provision-entrypoint as "$rec" "$venv/bin/python3" -I -B "$package/provision_roles.py" --help
printf '%s\n' ACTIVATED_FIXTURE_ISOLATED_RUNTIME_PASS
mark postgres-16
as "$rec" "$pg/initdb" -D "$src/pg" -U "$rec" --auth-local=peer --auth-host=scram-sha-256 --no-locale --encoding=UTF8 >/dev/null
as "$rec" "$pg/initdb" -D "$target/pg" -U "$rec" --auth-local=peer --auth-host=scram-sha-256 --no-locale --encoding=UTF8 >/dev/null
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
        -o "-c listen_addresses=$4 -k $2/socket -p $3" -w -t 20 start >/dev/null 2>&1
}
pg_start "$rec" "$src" "$source_port" 127.0.0.1
pg_start "$rec" "$target" "$target_port" "''"
migrate_password=$(openssl rand -hex 24)
app_password=$(openssl rand -hex 24)
reg_password=$(openssl rand -hex 24)
source_admin_password=$(openssl rand -hex 24)
target_admin_password=$(openssl rand -hex 24)
printf '%s' "$app_password" >"$private/app-password"
printf '%s' "$reg_password" >"$private/registration-password"
query "$rec" "$rec" "$src/socket" "$source_port" postgres <<SQL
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
source_sql <<'SQL'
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
source_sql <<'SQL'
INSERT INTO kalillac.users (id, email, password_hash, created_at, updated_at, is_active, email_verified_at)
VALUES ('00000000-0000-4000-8000-0000000000a1', 'fixture@rehearsal.invalid', 'synthetic-never-used', now(), now(), false, now());
SQL
v1_credential() {
    printf '{"format_version":1,"role":"%s","database_instance_id":"%s","deployment_id":"%s","password":"%s"}\n' \
        "$1" "$instance" "$deployment" "$(v1_password)"
}
v1_credential kalillac_v1_service | protected "$fixture/operator/source-service.json"
v1_credential kalillac_v1_operator | protected "$fixture/operator/source-operator.json"
printf 'postgresql+psycopg://fixture_admin:%s@127.0.0.1:%s/kalillac' "$source_admin_password" "$source_port" \
    | protected "$fixture/operator/source-admin.url"
mark activate-c2r
(
    cd "$appdir/candidate"
    as "$app" env "${roles_env[@]}" KALILLAC_DEPLOYMENT_ID="$deployment" \
        KALILLAC_V1_TRANSITION_ADMIN_URL_FILE="$fixture/operator/source-admin.url" \
        KALILLAC_V1_SERVICE_CREDENTIALS_FILE="$fixture/operator/source-service.json" \
        KALILLAC_V1_OPERATOR_CREDENTIALS_FILE="$fixture/operator/source-operator.json" \
        KALILLAC_V1_OPERATOR_RECORD_FILE="$fixture/records/source.jsonl" \
        KALILLAC_DATABASE_URL="postgresql+psycopg://kalillac_app:$app_password@127.0.0.1:$source_port/kalillac" \
        "$venv/bin/python3" -B tools/v1_security_transition.py activate --release-sha "$release" --apply
) >"$private/activate.log" 2>&1
PGHOST="$src/socket" PGPORT="$source_port" "$venv/bin/python3" -I -B "$package/registration_activation.py" apply \
    --deployment-id "$deployment" --release-sha "$release" --stopped-release "$release" \
    --lease-id "$(cat /proc/sys/kernel/random/uuid)" --database kalillac --schema kalillac --owner-role kalillac_owner \
    --app-role kalillac_app --registration-role kalillac_registration --db-os-user "$rec" --db-host 127.0.0.1 \
    --db-port "$source_port" --service-user "$app" --service-group "$app" --protected-dir "$fixture/protected" \
    --login-credential "$private/registration-password" --run-dir "$private/activation" --release-cwd "$appdir/candidate" \
    --venv-python "$venv/bin/python3" --expect-latch active >>"$private/activate.log" 2>&1
[[ $(source_sql -c 'SELECT state FROM kalillac.account_registration_activation') == active_zero_legacy ]]
source_sql -c "ALTER ROLE kalillac_migrate NOLOGIN; ALTER ROLE kalillac_app NOLOGIN; ALTER ROLE kalillac_registration NOLOGIN"
as "$rec" "$pg/pg_ctl" -D "$src/pg" -m fast -w -t 20 stop >/dev/null
pg_start "$rec" "$src" "$source_port" "''"

mark signed-encrypted-recovery
dr_checkout=$vault/release
as "$rec" git clone --quiet --branch "${ref#refs/heads/}" "$bundle" "$dr_checkout"
as "$rec" git -C "$dr_checkout" -c advice.detachedHead=false checkout --quiet --detach "$release"
sample=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/xxxxxxxxxxxxxxxxxxxxxx
install -d -o "$rec" -g "$rec" -m 0700 "$src/files/${sample%/*}"
printf 'synthetic recovery file\n' >"$src/files/$sample.bin"
printf '{"file_id":"xxxxxxxxxxxxxxxxxxxxxx","size":%s}\n' "$(stat -c %s "$src/files/$sample.bin")" >"$src/files/$sample.json"
chown "$rec:$rec" "$src/files/$sample."{bin,json}
mount --bind "$src/files" "$snapshot"
mounted=yes
mount -o remount,bind,ro "$snapshot"
as "$rec" age-keygen -o "$vault/decrypt" 2>"$private/age.log"
as "$rec" age-keygen -y "$vault/decrypt" >"$vault/recipients"
as "$rec" ssh-keygen -q -t ed25519 -N '' -f "$vault/signing"
printf 'kalillac-backup %s\n' "$(cut -d' ' -f1,2 "$vault/signing.pub")" >"$vault/allowed_signers"
install -o "$rec" -g "$rec" -m 0600 "$fixture/protected/registration-keyring.json" "$vault/registration-key"
system_id=$(source_sql -c 'SELECT system_identifier FROM pg_control_system()')
python3 -I -B "$script/activated-restore-fixture.py" source "$vault" "$src" "$snapshot" "$dr_checkout" \
    "$release" "$revision" "$deployment" "$point" "$source_port" "$rec" "$system_id" "$instance"
chown "$rec:$rec" "$vault/"{recipients,allowed_signers,source.json,custody.json}
dr() {
    as "$rec" "$venv/bin/python3" -B "$appdir/deploy/recovery/recovery.py" "$@"
}
authorized() {
    local token
    token=$(dr "$@" | python3 -I -c 'import json,sys; r=json.load(sys.stdin); assert r["status"]=="dry_run"; print(r["authorization"])')
    dr "$@" --authorize "$token" --apply
}
create=(create --source "$vault/source.json" --destination "$fixture/collection" --point "$point" --recipients "$vault/recipients"
    --signing-key "$vault/signing" --allowed-signers "$vault/allowed_signers" --custody "$vault/custody.json")
authorized "${create[@]}" >"$private/create.json"
dr inspect --collection "$fixture/collection" --point "$point" --allowed-signers "$vault/allowed_signers" \
    --identity "$vault/decrypt" --custody "$vault/custody.json" >"$private/inspect.json"
query "$rec" "$rec" "$target/socket" "$target_port" postgres -c "CREATE ROLE $db SUPERUSER LOGIN" -c "CREATE DATABASE $database"
as "$rec" "$pg/pg_dumpall" -h "$src/socket" -p "$source_port" -U "$rec" --roles-only \
    | sed -E "/^(CREATE|ALTER) ROLE $rec( |;)/d" >"$private/roles.sql"
target_sql <"$private/roles.sql"
target_sql -c "ALTER ROLE fixture_admin PASSWORD '$target_admin_password';
    ALTER ROLE kalillac_v1_service NOLOGIN; ALTER ROLE kalillac_v1_operator NOLOGIN;
    REVOKE CONNECT ON DATABASE $database FROM PUBLIC;
    GRANT CONNECT ON DATABASE $database TO kalillac_app, kalillac_registration, kalillac_migrate,
        kalillac_v1_service, kalillac_v1_operator"
target_system=$(target_sql -c 'SELECT system_identifier FROM pg_control_system()')
authorized register-target --target "$target" --target-id "$target_id" --port "$target_port" --system-id "$target_system" \
    --user "$rec" >"$private/register.json"
authorized restore --target "$target" --target-id "$target_id" --collection "$fixture/collection" --point "$point" \
    --allowed-signers "$vault/allowed_signers" --identity "$vault/decrypt" --custody "$vault/custody.json" \
    --application "$dr_checkout" >"$private/restore.json"
[[ $(target_sql -c 'SELECT version_num FROM kalillac.alembic_version') == "$revision" ]]
cmp "$src/files/$sample.bin" "$target/restore/files/$sample.bin"
cp -a "$target/restore/files/." "$fixture/served-files/"
chown -R "$app:$app" "$fixture/served-files"
printf '%s\n' ACTIVATED_FIXTURE_SIGNED_ENCRYPTED_RESTORE_PASS

mark establish-independent-custody
as "$rec" "$pg/pg_ctl" -D "$target/pg" -m fast -w -t 20 stop >/dev/null
chown root:root "$target"
chmod 0755 "$target"
chown -R root:root "$target/restore"
chown -R "$db:$db" "$target/pg" "$target/socket"
target_owner=$db
pg_start "$db" "$target" "$target_port" "''"
target_sql -c "ALTER ROLE $rec NOSUPERUSER NOLOGIN"
take_custody() {
    [[ $(python3 -I -B "$package/registration_rebind.py" custody --recovery-target "$target" \
        --database "$database" --db-os-user "$db") == "REGISTRATION_TARGET_CUSTODY $target_id" ]]
    [[ $(stat -c '%u:%g:%a' "$target") == 0:0:711 &&
       $(stat -c '%u:%g:%a' "$target/socket") == 0:0:711 &&
       $(stat -c '%u:%g:%a' "$target/.kalillac-dr-target.json") == 0:0:444 ]]
}
take_custody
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
v1_credential kalillac_v1_operator | protected "$fixture/operator/target-operator.json"
v1_credential kalillac_v1_service | protected "$fixture/operator/target-service.json"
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
ssh-keygen -q -t ed25519 -N '' -f "$private/operator"
operator_key=$(cut -d' ' -f1,2 "$private/operator.pub")
printf 'kalillac-recovery-operator %s\n' "$operator_key" >"$recovery_etc/operator_signers"
installed_signers=yes
install -m 0644 "$vault/allowed_signers" "$recovery_etc/allowed_signers"
chmod 0644 "$recovery_etc/operator_signers"
target_identity=$(target_sql -c "SELECT system_identifier || ':' || (SELECT oid FROM pg_database WHERE datname=current_database()) FROM pg_control_system()")
target_sql -c 'SELECT row_to_json(r) FROM kalillac.account_registration_activation r' >"$private/row.json"
python3 -I -B "$script/activated-restore-fixture.py" authorization "$fixture" "$point" "$target_identity" "$target_id" \
    "$database" "$target_port" "$deployment"
ssh-keygen -q -Y sign -n kalillac-registration-rebind -f "$private/operator" "$fixture/authorization"
ssh-keygen -q -Y sign -n kalillac-restore-reconciliation -f "$private/operator" "$fixture/reconciliation.json"
ssh-keygen -q -Y sign -n kalillac-restore-reconciliation -f "$private/operator" "$fixture/reconciliation-obligation.json"

mark systemd-and-loopback-tls
python3 -I -B "$script/activated-restore-fixture.py" runtime "$fixture" "$appdir" "$venv" "$release" \
    "$deployment" "$database" "$target_port" "$app_port" "$tls_port" "$app" "$rec" "$db" "$edge" "$service"
chgrp "$app" "$appdir/launch-production.py"
chmod 0640 "$appdir/launch-production.py"
openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 1 -subj /CN=127.0.0.1 \
    -addext subjectAltName=IP:127.0.0.1 -keyout "$private/edge.key" -out "$fixture/edge-ca.pem" >"$private/tls.log" 2>&1
printf '<!doctype html><script src="app.js?v=qualification"></script>\n' >"$fixture/www/app/index.html"
chmod 0644 "$fixture/www/app/index.html"
install -m 0644 "$private/app.service" "/run/systemd/system/$service"
install -m 0644 "$private/edge.service" "/run/systemd/system/$edge_service"
systemctl daemon-reload
systemctl start "$edge_service"
[[ $(curl -sS --max-time 5 --cacert "$fixture/edge-ca.pem" -o /dev/null -w '%{http_code}' \
    "https://127.0.0.1:$tls_port/api/health") == 502 ]]
mark activated-handoff
! nft list table inet kalillac_traffic_fence >/dev/null 2>&1
touch "$private/fence-table"
bash "$script/activated-restore-handoff.sh" "$fixture" "$release" "$tooling"

mark physical-cluster-substitution
(
    set -- "$short"
    export KALILLAC_DEPLOY_ENV="$fixture/disposable.env"
    # shellcheck source=/dev/null
    source "$package/lib.sh"
    load_all_conf
    traffic_fence_on >/dev/null
)
systemctl stop "$service"
as "$db" "$pg/pg_ctl" -D "$target/pg" -m fast -w -t 20 stop >/dev/null
rm -f -- "$target/socket/.s.PGSQL.$target_port" "$target/socket/.s.PGSQL.$target_port.lock"
chown "$db:$db" "$target/socket"
chmod 0700 "$target/socket"
mv "$target/pg" "$private/original-pg"
cp -a "$private/original-pg" "$target/substitute"
mv "$target/substitute" "$target/pg"
pg_start "$db" "$target" "$target_port" "''"
take_custody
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
systemctl start "$service" || true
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
[[ $(curl -sS --max-time 5 --cacert "$fixture/edge-ca.pem" -o /dev/null -w '%{http_code}' \
    "https://127.0.0.1:$tls_port/api/health") =~ ^5[0-9][0-9]$ ]]
printf '%s\n' ACTIVATED_HANDOFF_COLD_CLONE_REFUSED ACTIVATED_RESTORE_QUALIFICATION_PASS
