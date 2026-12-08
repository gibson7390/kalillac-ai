#!/usr/bin/env bash
# The schema digest across a real PostgreSQL 16 dump and restore (lib.sh schema_digest_sql, check_canonical_sql,
# check_rewrite_sql).
#
# The M1 staging rehearsal (2026-12-08) found that a restored copy of the 0015 schema never digested like its source:
# PostgreSQL prints a CHECK `col IN (...)` on a character varying column differently after pg_dump and restore, so
# the restoration receipt could not match the live database before the migration window, nor the migrated one after
# it. Hosted only (launch-schema-rehearsal.yml): it needs /usr/lib/postgresql/16/bin, starts one throwaway cluster on
# a private socket (no TCP) and removes it. It proves:
#   1. the 18 definitions recorded on staging: check_rewrite_sql, run by PostgreSQL, maps each restored one exactly
#      to the one created and leaves each created one unchanged;
#   2. a schema with those constraint forms digests the same before and after a dump and restore, and after a
#      second one, although PostgreSQL prints its CHECK definitions differently after the restore;
#   3. a meaningfully changed constraint digests differently, created or restored;
#   4. forms outside the canonicalization stay fail-closed: NOT IN, a definition holding a marker character, and a
#      definition with a literal that is not plain (a quote, a comma, the pattern's own text inside a literal)
#      digest differently after a restore; and a definition crafted so that the pattern would run across a
#      literal's boundary is never rewritten (it would otherwise digest like a different constraint).
#   5. the stored coercion decides, not the printed SQL: with a user-defined function-backed cast of character
#      varying[] to text[] (PostgreSQL allows no array cast WITHOUT FUNCTION) the constraint prints like the
#      ordinary one, and two different functions like each other. Such a schema has NO digest: the query fails,
#      naming the constraint, and lib.sh schema_digest fails, also once the cast is dropped. Its restored copy
#      stores the ordinary cast and digests like the ordinary schema.
# Every digest and every printed definition is assigned before it is compared, so a failing psql stops the test
# (set -e) instead of making a `!=` comparison pass on empty text.
set -Eeuo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../.." && pwd)
bin=/usr/lib/postgresql/16/bin
port=55497
user=$(id -un)
work=$(mktemp -d "${RUNNER_TEMP:-/tmp}/kalillac-digest.XXXXXXXX")
cleanup() {
    [[ -f $work/pg/postmaster.pid ]] && "$bin/pg_ctl" -D "$work/pg" -m immediate -w stop >/dev/null
    rm -rf -- "$work"
}
trap cleanup EXIT
fail() { echo "FAILED: $*"; exit 1; }
mkdir -p "$work/socket"
"$bin/initdb" -D "$work/pg" -U "$user" --auth-local=peer --auth-host=scram-sha-256 --no-locale --encoding=UTF8 >/dev/null
"$bin/pg_ctl" -D "$work/pg" -l "$work/pg.log" -o "-c listen_addresses='' -k $work/socket -p $port" -w start >/dev/null
pg() { "$bin/psql" -X -q -v ON_ERROR_STOP=1 -h "$work/socket" -p "$port" -U "$user" "$@"; }
digest_sql=$(cd "$root" && bash -c 'source deploy/release/lib.sh; DB_SCHEMA=kalillac; schema_digest_sql')
canon_sql=$(cd "$root" && bash -c 'source deploy/release/lib.sh; check_rewrite_sql v')
canon() { pg -At -d postgres -v v="$1" <<<"SELECT $canon_sql FROM (SELECT :'v'::text AS v) s;"; }
digest() {   # assign it (d=$(digest db)): a failing psql or anything but a digest then stops the test
    local d
    d=$(pg -At -d "$1" -c "$digest_sql")
    [[ $d =~ ^[0-9a-f]{64}$ ]] || { echo "FAILED: no schema digest for $1" >&2; return 1; }
    printf '%s\n' "$d"
}
checks() {   # every CHECK definition of the schema, as printed
    pg -At -d "$1" -c "SELECT string_agg(conname || ' ' || pg_catalog.pg_get_constraintdef(oid), E'\n' ORDER BY conname)
                       FROM pg_catalog.pg_constraint WHERE contype = 'c'
                        AND connamespace = (SELECT oid FROM pg_catalog.pg_namespace WHERE nspname = 'kalillac')"
}
roundtrip() {   # roundtrip <from> <to>: a new database <to>, restored from a custom-format dump of <from>
    pg -d postgres -c "CREATE DATABASE $2" >/dev/null
    "$bin/pg_dump" -Fc -h "$work/socket" -p "$port" -U "$user" -d "$1" \
        | "$bin/pg_restore" --exit-on-error --single-transaction -h "$work/socket" -p "$port" -U "$user" -d "$2"
}
# create <database> <CHECK of kalillac.plans.tier> [SQL to run first]: the demonstrated forms around one variable
# constraint
create() {
    pg -d postgres -c "CREATE DATABASE $1" >/dev/null
    [[ -z ${3:-} ]] || pg -d "$1" -c "$3" >/dev/null
    pg -d "$1" <<SQL >/dev/null
CREATE SCHEMA kalillac;
CREATE TABLE kalillac.plans (tier varchar(16) NOT NULL, CONSTRAINT ck_plans_tier CHECK ($2));
CREATE TABLE kalillac.slots (state varchar(16) NOT NULL, completed_date date,
    CONSTRAINT ck_slots_state CHECK (state IN ('pending', 'ready', 'uncertain', 'completed', 'released')),
    CONSTRAINT ck_slots_completion CHECK ((state IN ('pending', 'released') AND completed_date IS NULL)
                                          OR (state IN ('ready', 'uncertain', 'completed') AND completed_date IS NOT NULL)));
CREATE TABLE kalillac.labels (label text NOT NULL, CONSTRAINT ck_labels_label CHECK (label IN ('a', 'b')));
CREATE TABLE kalillac.single (kind varchar NOT NULL, CONSTRAINT ck_single_kind CHECK (kind IN ('only')));
SQL
}

# ---------------------------------------------------------------- 1. the definitions recorded on staging
created=() restored=()
while IFS= read -r line; do
    case $line in
        "created: "*) created+=("${line#created: }") ;;
        "restored: "*) restored+=("${line#restored: }") ;;
    esac
done <"$here/fixtures/check-constraints-restored.txt"
((${#created[@]} == 18 && ${#restored[@]} == 18)) || fail "the fixture does not hold 18 pairs"
for i in "${!created[@]}"; do
    [[ ${restored[$i]} != "${created[$i]}" ]] || fail "fixture pair $i is not a changed definition"
    c=$(canon "${restored[$i]}")
    [[ $c == "${created[$i]}" ]] || fail "recorded pair $i: the restored definition is not mapped to the created one"
    c=$(canon "${created[$i]}")
    [[ $c == "${created[$i]}" ]] || fail "recorded pair $i: the created definition was changed"
done
# Never rewritten, each printed as a restore would print it: the pattern across a literal's boundary (rewritten, the
# first would print exactly like the different constraint `(code)::text = ('ANY ((ARRAY[' || '::character
# varying])::text[])')`), an empty literal, a quoted identifier, and a literal that is not plain.
n=0
for def in "((code)::text = ('ANY (ARRAY[('::text || '::character varying)::text])'::text))" \
           "((code)::text = ANY (ARRAY[(''::character varying)::text, ('a'::character varying)::text]))" \
           "((\"Tier\")::text = ANY (ARRAY[('free'::character varying)::text, ('paid'::character varying)::text]))" \
           "((code)::text = ANY (ARRAY[('a, b'::character varying)::text, ('c'::character varying)::text]))" \
           "((code)::text = ANY (ARRAY[('it''s'::character varying)::text, ('c'::character varying)::text]))"; do
    n=$((n + 1))
    c=$(canon "$def")
    [[ $c == "$def" ]] || fail "a definition outside the plain-literal form was rewritten: $def -> $c"
done
echo "1. the 18 recorded staging definitions: every restored one canonicalized to its created one; created ones unchanged; $n definitions outside the plain-literal form (a pattern across a literal's boundary included) unchanged"

# ---------------------------------------------------------------- 2. equivalent schemas, through dump and restore
create src "tier IN ('free', 'paid')"
roundtrip src restored
roundtrip restored restored_again
printed_src=$(checks src); printed_restored=$(checks restored); printed_again=$(checks restored_again)
[[ -n $printed_src && $printed_src != "$printed_restored" ]] || fail "PostgreSQL printed the restored CHECK definitions unchanged: this test no longer shows the restore form"
[[ $printed_restored == "$printed_again" ]] || fail "a second restore printed the definitions differently again"
source_digest=$(digest src); restored_digest=$(digest restored); again_digest=$(digest restored_again)
[[ $restored_digest == "$source_digest" && $again_digest == "$source_digest" ]] \
    || fail "the restored schema does not digest like its source"
echo "2. source, restored and restored again: one digest $source_digest, although the restored CHECK definitions print differently"

# ---------------------------------------------------------------- 3. meaningful changes are not concealed
n=0
for variant in "tier IN ('free', 'pro')" "tier IN ('free', 'paid', 'team')" "tier IN ('free')" \
               "tier IN ('paid', 'free')" "tier IN ('free', 'paid') AND tier <> 'paid'" "(tier)::text IN ('free', 'Paid')"; do
    n=$((n + 1))
    create "changed$n" "$variant"
    roundtrip "changed$n" "changed${n}_restored"
    d=$(digest "changed$n"); dr=$(digest "changed${n}_restored")
    [[ $d != "$source_digest" ]] || fail "changed constraint ($variant) digests like the source"
    [[ $dr == "$d" ]] || fail "changed constraint ($variant): its restore digests differently from it"
done
create dropped "tier IN ('free', 'paid')"
pg -d dropped -c "ALTER TABLE kalillac.labels DROP CONSTRAINT ck_labels_label" >/dev/null
d=$(digest dropped)
[[ $d != "$source_digest" ]] || fail "a dropped constraint was not noticed"
echo "3. $n changed constraints (values, an added or removed value, order, an added condition, case) and a dropped one: each digests differently from the source, created and restored"

# ---------------------------------------------------------------- 4. forms outside the canonicalization stay fail-closed
create notin "tier NOT IN ('free', 'paid')"
roundtrip notin notin_restored
p1=$(checks notin); p2=$(checks notin_restored); d1=$(digest notin); d2=$(digest notin_restored)
[[ $p1 != "$p2" && $d1 != "$d2" ]] || fail "NOT IN is no longer printed differently after a restore: review check_canonical_sql"
create marked "tier IN ('free', 'paid') AND tier <> E'\\x01'"
roundtrip marked marked_restored
d1=$(digest marked); d2=$(digest marked_restored)
[[ $d1 != "$d2" ]] || fail "a definition holding a marker character was canonicalized"
create quoted "tier IN ('free', 'paid')"
pg -d quoted -c "CREATE TABLE kalillac.quoted (code varchar(32) NOT NULL,
    CONSTRAINT ck_quoted_code CHECK (code IN ('it''s', 'a, b', '(''x''::character varying)::text', 'ANY (ARRAY[')))" >/dev/null
roundtrip quoted quoted_restored
p1=$(checks quoted); p2=$(checks quoted_restored); d1=$(digest quoted); d2=$(digest quoted_restored)
[[ $p1 != "$p2" && $d1 != "$d2" ]] || fail "a CHECK with literals that are not plain was canonicalized"
echo "4. NOT IN, a definition holding a marker character, and literals that are not plain: restored copies digest differently (fail-closed, not canonicalized)"
# ---------------------------------------------------------------- 5. the stored coercion decides, not the printed SQL
# PostgreSQL resolves character varying[] -> text[] through pg_cast first. With such a cast the constraint prints
# exactly like the ordinary one but compares with the function's result, and a restore stores the ordinary
# per-element cast instead. Two different functions print alike too. None of them may have a digest at all.
cast_with() {   # cast_with <SQL expression over x>: a function-backed cast applying it to every element
    printf '%s' "CREATE FUNCTION public.varchar_array_cast(character varying[]) RETURNS text[] LANGUAGE sql IMMUTABLE
    AS 'SELECT array_agg($1 ORDER BY n) FROM unnest(\$1) WITH ORDINALITY AS u(x, n)';
CREATE CAST (character varying[] AS text[]) WITH FUNCTION public.varchar_array_cast(character varying[]) AS IMPLICIT"
}
refused() {   # refused <database>: the digest query fails, naming the constraint, and prints no digest
    local out
    if out=$(pg -At -d "$1" -c "$digest_sql" 2>&1); then fail "$1 has a schema digest ($out): an unsupported coercion was fingerprinted"; fi
    [[ $out == *'invalid input syntax for type integer: "schema digest refused: CHECK plans.ck_plans_tier: character varying[] literals are not stored under the ordinary cast to text[]"'* ]] \
        || fail "$1: the digest failed for another reason: $out"
    [[ ! $out =~ [0-9a-f]{64} ]] || fail "$1: a digest was printed with the refusal"
    # lib.sh's own schema_digest (psql_ro pointed at this cluster): it fails and prints nothing.
    if out=$(cd "$root" && SOCKET=$work/socket PORT=$port DIGEST_USER=$user PSQL=$bin/psql TARGET=$1 bash -c 'source deploy/release/lib.sh
            psql_ro() { "$PSQL" -X -A -t -q -v ON_ERROR_STOP=1 -h "$SOCKET" -p "$PORT" -U "$DIGEST_USER" -d "$TARGET" -c "SET default_transaction_read_only = on" -c "$1" 2>/dev/null; }
            DB_SCHEMA=kalillac; schema_digest'); then fail "$1: lib.sh schema_digest succeeded ($out)"; fi
    [[ -z $out ]] || fail "$1: lib.sh schema_digest failed but printed '$out'"
}
create castupper "tier IN ('free', 'paid')" "$(cast_with 'upper(x)')"
create castreverse "tier IN ('free', 'paid')" "$(cast_with 'reverse(x)')"
p1=$(checks castupper); p2=$(checks castreverse)
[[ $p1 == "$printed_src" && $p2 == "$printed_src" ]] || fail "a function-backed constraint no longer prints like the ordinary one: this test no longer shows the collision"
for d in castupper castreverse; do
    stored=$(pg -At -d "$d" -c "SELECT conbin::text FROM pg_catalog.pg_constraint WHERE conname = 'ck_plans_tier'")
    [[ $stored == *"{FUNCEXPR "* && $stored != *"{ARRAYCOERCEEXPR "* ]] || fail "$d: the function-backed cast is not stored as a function call"
done
# Three different constraints behind one printed definition: the ordinary one accepts 'free', the others only what
# their own function returns.
pg -d src -c "INSERT INTO kalillac.plans VALUES ('free')" >/dev/null
for d in castupper castreverse; do
    if pg -d "$d" -c "INSERT INTO kalillac.plans VALUES ('free')" >/dev/null 2>&1; then fail "$d accepted 'free'"; fi
done
pg -d castupper -c "INSERT INTO kalillac.plans VALUES ('FREE')" >/dev/null
pg -d castreverse -c "INSERT INTO kalillac.plans VALUES ('eerf')" >/dev/null
if pg -d castupper -c "INSERT INTO kalillac.plans VALUES ('eerf')" >/dev/null 2>&1; then fail "the two function-backed constraints are not distinct"; fi
pg -d castupper -c "DELETE FROM kalillac.plans" >/dev/null
pg -d castreverse -c "DELETE FROM kalillac.plans" >/dev/null
refused castupper
refused castreverse
# lib.sh's schema_digest still answers for the ordinary schema, with the same digest.
d1=$(cd "$root" && SOCKET=$work/socket PORT=$port DIGEST_USER=$user PSQL=$bin/psql bash -c 'source deploy/release/lib.sh
    psql_ro() { "$PSQL" -X -A -t -q -v ON_ERROR_STOP=1 -h "$SOCKET" -p "$PORT" -U "$DIGEST_USER" -d restored -c "SET default_transaction_read_only = on" -c "$1" 2>/dev/null; }
    DB_SCHEMA=kalillac; schema_digest')
[[ $d1 == "$source_digest" ]] || fail "lib.sh schema_digest of the ordinary restored schema is not the source digest"
# The restore stored the ordinary cast in the function's place: that copy is the ordinary schema, and digests so.
roundtrip castupper castupper_restored
p2=$(checks castupper_restored)
[[ $p2 == "$printed_restored" ]] || fail "the restored function-backed constraint does not print like an ordinary restored one"
pg -d castupper_restored -c "INSERT INTO kalillac.plans VALUES ('free')" >/dev/null
d2=$(digest castupper_restored)
[[ $d2 == "$source_digest" ]] || fail "the restored copy stores the ordinary cast but does not digest like the ordinary schema"
# The evidence is the stored expression, not the catalog: the cast dropped, the constraint still calls the function.
pg -d castupper -c "DROP CAST (character varying[] AS text[])" >/dev/null
refused castupper
echo "5. two different function-backed casts of character varying[] to text[]: printed like the ordinary constraint and like each other, stored and behaving differently, and neither has a digest (the query and lib.sh schema_digest fail, naming the constraint), also once the cast is dropped; the restored copy, which stores the ordinary cast, digests like the ordinary schema"
echo "SCHEMA_DIGEST_ROUNDTRIP_OK"
