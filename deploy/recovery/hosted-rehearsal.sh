#!/usr/bin/env bash
# Hosted only. All databases, files and keys here are synthetic and isolated.
set -euo pipefail
umask 077

[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted && $EUID -ne 0 ]]
[[ $(git rev-parse HEAD) == "$GITHUB_SHA" ]]
bin=/usr/lib/postgresql/16/bin
work=$(mktemp -d "${RUNNER_TEMP}/kalillac-dr.XXXXXXXX")
src="$work/source"
dst="$work/target"
vault="$work/vault"
collection="$work/collection"
snapshot="$work/read-only"
evidence="$RUNNER_TEMP/kalillac-dr-evidence"
source_port=55481
target_port=55482
point=26120300000000000000000000000001
target_id=26120300000000000000000000000002
target_db="kalillac_dr_${target_id:0:16}"
source_db=kalillac_synthetic
owner=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
file_id=xxxxxxxxxxxxxxxxxxxxxx
mounted=no

stop() {
  if [[ $mounted == yes ]]; then
    sudo umount -- "$snapshot"
  fi
  for root in "$src" "$dst"; do
    if [[ -f "$root/pg/postmaster.pid" ]]; then
      "$bin/pg_ctl" -D "$root/pg" -m immediate -w stop >/dev/null
    fi
  done
}
trap stop EXIT

mkdir -p "$src/socket" "$dst/socket" "$vault" "$collection" "$snapshot" "$evidence" "$src/files/$owner"
OS_USER=$(id -un)
for root in "$src" "$dst"; do
  "$bin/initdb" -D "$root/pg" -U "$OS_USER" --auth-local=peer --auth-host=scram-sha-256 --no-locale --encoding=UTF8 >/dev/null
done
"$bin/pg_ctl" -D "$src/pg" -l "$src/postgres.log" -o "-c listen_addresses='' -k $src/socket -p $source_port" -w start >/dev/null
"$bin/pg_ctl" -D "$dst/pg" -l "$work/target-postgres.log" -o "-c listen_addresses='' -k $dst/socket -p $target_port" -w start >/dev/null

pgsrc=("$bin/psql" -X -v ON_ERROR_STOP=1 -h "$src/socket" -p "$source_port" -U "$OS_USER")
pgdst=("$bin/psql" -X -v ON_ERROR_STOP=1 -h "$dst/socket" -p "$target_port" -U "$OS_USER")
source_system=$("${pgsrc[@]}" -At -d postgres -c "SELECT system_identifier FROM pg_control_system()")
target_system=$("${pgdst[@]}" -At -d postgres -c "SELECT system_identifier FROM pg_control_system()")
[[ $source_system != "$target_system" ]]
"${pgsrc[@]}" -d postgres -c "CREATE DATABASE $source_db" >/dev/null
"${pgdst[@]}" -d postgres -c "CREATE DATABASE $target_db" >/dev/null
"${pgdst[@]}" -d postgres -c 'CREATE ROLE kalillac_dr_read NOLOGIN' >/dev/null
revision=$(python -B - "$PWD" <<'PY'
import ast
from pathlib import Path
import sys
revisions, parents = set(), set()
for file in (Path(sys.argv[1]) / "candidate/migrations/versions").glob("*.py"):
    for node in ast.parse(file.read_text()).body:
        if isinstance(node, ast.Assign):
            for key in node.targets:
                if isinstance(key, ast.Name) and key.id == "revision":
                    revisions.add(ast.literal_eval(node.value))
                if isinstance(key, ast.Name) and key.id == "down_revision":
                    value = ast.literal_eval(node.value)
                    parents.update(value if isinstance(value, tuple) else [value])
head, = revisions - parents
print(head)
PY
)
"${pgsrc[@]}" -d "$source_db" -v "revision=$revision" <<'SQL' >/dev/null
CREATE SCHEMA kalillac;
CREATE TABLE kalillac.alembic_version(version_num text PRIMARY KEY);
INSERT INTO kalillac.alembic_version VALUES (:'revision');
CREATE TABLE kalillac.users(id integer PRIMARY KEY, label text);
INSERT INTO kalillac.users VALUES (1, 'synthetic-recovery-row');
CREATE ROLE kalillac_dr_read NOLOGIN;
GRANT USAGE ON SCHEMA kalillac TO kalillac_dr_read;
GRANT SELECT ON kalillac.users TO kalillac_dr_read;
SQL
printf '%s' 'synthetic-recovery-file' > "$src/files/$owner/$file_id.bin"
python -B - "$src/files/$owner/$file_id.json" "$file_id" <<'PY'
import json
from pathlib import Path
import sys
p = Path(sys.argv[1])
p.write_text(json.dumps({"file_id": sys.argv[2], "size": p.with_suffix(".bin").stat().st_size}))
PY
sudo mount --bind "$src/files" "$snapshot"
mounted=yes
sudo mount -o remount,bind,ro "$snapshot"

age-keygen -o "$vault/decrypt" 2>/dev/null
age-keygen -y "$vault/decrypt" > "$vault/recipients"
ssh-keygen -q -t ed25519 -N '' -f "$vault/signing"
printf 'kalillac-backup %s\n' "$(cut -d' ' -f1,2 "$vault/signing.pub")" > "$vault/allowed_signers"
openssl rand -out "$vault/session-key" 32
python -B - "$vault" "$src" "$snapshot" "$PWD" "$revision" "$source_system" "$source_port" "$OS_USER" <<'PY'
import json
import os
from pathlib import Path
import sys
vault, src, files, checkout = map(Path, sys.argv[1:5])
revision, system, port, user = sys.argv[5:]
info = files.stat()
source = {"deployment": "hosted-synthetic", "source_sha": os.environ["GITHUB_SHA"], "revision": revision,
          "pg": str(src / "pg"), "socket": str(src / "socket"), "user": user, "database": "kalillac_synthetic",
          "port": int(port), "system_id": system, "files": str(files), "application": str(checkout), "activation": None,
          "files_inode": info.st_ino, "files_device": info.st_dev, "maintenance_id": "3" * 32,
          "configuration": ["KALILLAC_DEPLOYMENT_ID", "KALILLAC_DB_NAME", "KALILLAC_FILES_ROOT"],
          "required_keys": ["session/v1"], "features": {"governed_spaces": False, "encrypted_content": False}}
(vault / "source.json").write_text(json.dumps(source))
(vault / "custody.json").write_text(json.dumps([{"purpose": "session", "version": "v1", "path": str(vault / "session-key")}]))
PY

dr=(python -B deploy/recovery/recovery.py)
authorize() {
  "${dr[@]}" "$@" | python -B -c 'import json,sys; r=json.load(sys.stdin); assert r["status"]=="dry_run"; print(r["authorization"])'
}
create=(create --source "$vault/source.json" --destination "$collection" --point "$point"
        --recipients "$vault/recipients" --signing-key "$vault/signing" --allowed-signers "$vault/allowed_signers"
        --custody "$vault/custody.json")
"${dr[@]}" "${create[@]}" --apply --authorize "$(authorize "${create[@]}")" > "$evidence/backup.json"
inspect=(inspect --collection "$collection" --point "$point" --allowed-signers "$vault/allowed_signers")
"${dr[@]}" "${inspect[@]}" --identity "$vault/decrypt" --custody "$vault/custody.json" > "$evidence/verify.json"
if "${dr[@]}" "${inspect[@]}" --identity "$vault/decrypt" > "$work/missing-key.json"; then
  exit 1
fi
grep -q '"reason": "required_key_missing_or_wrong"' "$work/missing-key.json"

enroll=(register-target --target "$dst" --target-id "$target_id" --port "$target_port"
        --system-id "$target_system" --user "$OS_USER")
"${dr[@]}" "${enroll[@]}" --apply --authorize "$(authorize "${enroll[@]}")" > "$evidence/target.json"
restore=(restore --target "$dst" --target-id "$target_id" --collection "$collection" --point "$point"
         --allowed-signers "$vault/allowed_signers" --identity "$vault/decrypt" --custody "$vault/custody.json"
         --application "$PWD")
"${dr[@]}" "${restore[@]}" --apply --authorize "$(authorize "${restore[@]}")" > "$evidence/restore.json"
[[ $("${pgdst[@]}" -At -d "$target_db" -c 'SELECT label FROM kalillac.users WHERE id = 1') == synthetic-recovery-row ]]
[[ $("${pgdst[@]}" -At -d "$target_db" -c "SELECT has_table_privilege('kalillac_dr_read','kalillac.users','SELECT')") == t ]]
# The receipt records exactly the restored database (cluster and oid), as restorecheck.py qualifies it.
live_identity=$("${pgdst[@]}" -At -d "$target_db" -c "SELECT (SELECT system_identifier FROM pg_catalog.pg_control_system())::text || ':' || d.oid::text FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()")
[[ $(python -B -c 'import json, sys; print(json.load(open(sys.argv[1]))["identity"])' "$dst/restore/restored.json") == "$live_identity" ]]
cmp "$src/files/$owner/$file_id.bin" "$dst/restore/files/$owner/$file_id.bin"
cmp "$src/files/$owner/$file_id.json" "$dst/restore/files/$owner/$file_id.json"
"${dr[@]}" "${inspect[@]}" > "$evidence/preservation.json"
if "${dr[@]}" "${restore[@]}" > "$work/target-reuse.json"; then
  exit 1
fi
grep -q '"reason": "target_layout_not_fresh"' "$work/target-reuse.json"
printf '%s\n' "$GITHUB_SHA" > "$evidence/commit.txt"