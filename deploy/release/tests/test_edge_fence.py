"""The public path: authenticated through Access, never redirected, and the traffic fence shown on it.

lib.sh's REAL edge_get, edge_access_ready, verify_public, traffic_fence_count, traffic_fence_proven and
single_worker_argv_ok, extracted and run in bash. curl is a stand-in for the real path (CDN, Access, the local web
server, the service): in mode `fenced` the web server's connection to the service is refused, so the edge answers
502 and the fence rule's counter (the stand-in nft) counts it; the other modes are the ways a fence can look
effective without being so (`open`, `redirect`, `edge_down`, `edge_error`: a 5xx that the fence did not cause).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
LIB = (HERE / "lib.sh").read_text(encoding="utf-8")
SECRET = "SECRET" + "accessvalueNEVERPRINTED0123"
CLIENT = "0123abcd.access"

pytestmark = pytest.mark.skipif(BASH is None, reason="bash")


def _function(name):
    start = LIB.index(f"\n{name}() {{") + 1
    return LIB[start:LIB.index("\n}\n", start) + 3]


def _one_line(name):
    return re.search(rf"^{name}\(\) \{{.*\}}$", LIB, re.M).group(0) + "\n"


STUBS = r"""
set -Eeuo pipefail
T=$KD_T
command -v cygpath >/dev/null && T=$(cygpath -u "$T")
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
log() { echo "LOG $*"; }
date() { command date "$@"; }
stat() { echo "${KD_OWNER:-root 600}"; }
nft() {
    [[ ${KD_RULE:-1} == 1 ]] || return 1
    printf 'table inet kalillac_traffic_fence {\n\tchain output {\n'
    printf '\t\tmeta skuid 33 tcp dport 8001 counter packets %s bytes 0 reject with tcp reset\n' "$(cat "$T/counter")"
    printf '\t}\n}\n'
}
traffic_fence_holds() { [[ ${KD_RULE:-1} == 1 ]]; }
curl() {
    local all="$*"; printf '%s\n' "${all//$'\n'/<NL>}" >>"$T/curl-args"
    local url=${!#}
    if [[ $url == http://127.0.0.1:8001* ]]; then
        [[ ${KD_LOCAL:-up} == up ]] || return 7
        printf '%s' '{"status":"ok"}'; return 0
    fi
    case ${KD_EDGE:-fenced} in
        fenced) echo $(( $(cat "$T/counter") + 1 )) >"$T/counter"; printf '<html>502 Bad Gateway</html>\n502' ;;
        open) if [[ $url == *"/app/"* ]]; then printf '<script src="app.js?v=k1"></script>\n200'
              else printf '{"status":"ok"}\n200'; fi ;;
        redirect) printf '\n302' ;;
        edge_down) printf '\n000'; return 7 ;;
        edge_error) printf '<html>error</html>\n503' ;;
    esac
}
ENVIRONMENT_KIND=${KD_KIND:-staging} EDGE_USER=${KD_EDGE_USER-www-data} PUBLIC_BASE=${KD_PUBLIC-https://rehearsal.example.net}
LISTEN_PORT=8001 LOCAL_BASE=http://127.0.0.1:8001 HEALTH_PATH=/api/health HEALTH_BODY='{"status":"ok"}'
SERVICE=kalillac-rehearsal-app.service TRAFFIC_TABLE=kalillac_traffic_fence WEBROOT=$T/www
EDGE_ACCESS_CREDENTIAL=${KD_CREDENTIAL-$T/access}
echo 0 >"$T/counter"; : >"$T/curl-args"
"""


def _run(tmp_path, call, credential=None, **env):
    (tmp_path / "www" / "app").mkdir(parents=True, exist_ok=True)
    (tmp_path / "www" / "app" / "index.html").write_text('<script src="app.js?v=k1"></script>', encoding="utf-8")
    (tmp_path / "access").write_text(
        f"CF-Access-Client-Id: {CLIENT}\nCF-Access-Client-Secret: {SECRET}\n" if credential is None else credential,
        encoding="utf-8")
    script = (STUBS + _one_line("strict_environment") + _one_line("health_ok")
              + "".join(_function(name) for name in ("edge_get", "edge_access_ready", "verify_public",
                                                      "traffic_fence_count", "traffic_fence_proven"))
              + call + "\necho RESULT_OK\n")
    done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "KD_T": str(tmp_path), **{k: str(v) for k, v in env.items()}})
    args = (tmp_path / "curl-args").read_text(encoding="utf-8")
    out = done.stdout + done.stderr
    assert SECRET not in out and SECRET not in args          # the token is never on a command line or printed
    return done.returncode == 0 and "RESULT_OK" in done.stdout, out, args


def test_a_fence_is_proven_only_by_the_public_path_failing_on_its_rule_while_the_service_answers(tmp_path):
    ok, out, args = _run(tmp_path, "traffic_fence_proven running")
    assert ok, out
    assert "traffic fence proven: the public path answered HTTP 502, the fence refused 1 packet(s)" in out
    assert "answers locally" in out
    public = [line for line in args.splitlines() if "https://rehearsal.example.net" in line]
    assert len(public) == 1 and "--max-redirs 0" in public[0] and " -L" not in public[0]
    assert f"-H @{tmp_path}" in public[0].replace("\\", "/") or "-H @/" in public[0]


@pytest.mark.parametrize("env, reason", [
    ({"KD_EDGE": "open"}, "public path HTTP 200"),                 # the edge reaches the service: no fence
    ({"KD_EDGE": "redirect"}, "public path HTTP 302"),             # an Access login is not a fenced edge
    ({"KD_EDGE": "edge_down"}, "public path HTTP 000"),            # no answer proves nothing
    ({"KD_EDGE": "edge_error"}, "fence counter 0 -> 0"),           # a 5xx the fence did not cause
    ({"KD_RULE": "0"}, "no reject rule in place"),
    ({"KD_LOCAL": "down"}, "does not answer locally"),             # a stopped service is not evidence
], ids=["edge-reaches-the-service", "access-login-redirect", "edge-unreachable", "edge-error-not-the-fence",
        "no-rule", "service-not-answering-locally"])
def test_a_fence_is_not_proven_by_a_rule_a_stopped_service_or_a_failing_edge(tmp_path, env, reason):
    ok, out, _args = _run(tmp_path, "traffic_fence_proven running || exit 1", **env)
    assert not ok and reason in out, out


def test_the_halt_proves_the_rule_on_the_public_path_without_a_running_service(tmp_path):
    ok, out, _args = _run(tmp_path, "traffic_fence_proven", KD_LOCAL="down")
    assert ok and "the fence refused 1 packet(s) of www-data" in out, out
    ok, out, _args = _run(tmp_path, "traffic_fence_proven || exit 1", KD_LOCAL="down", KD_EDGE="edge_error")
    assert not ok


def test_strict_environments_never_skip_the_proof(tmp_path):
    ok, out, _args = _run(tmp_path, "traffic_fence_proven running || exit 1", KD_PUBLIC="")
    assert not ok and "impossible without EDGE_USER and PUBLIC_BASE" in out
    ok, out, _args = _run(tmp_path, "traffic_fence_proven running", KD_PUBLIC="", KD_KIND="disposable-test")
    assert ok and "SKIPPED" in out


def test_the_public_checks_pass_only_on_200_and_refuse_a_redirect(tmp_path):
    ok, out, args = _run(tmp_path, "verify_public", KD_EDGE="open")
    assert ok, out
    assert all("--max-redirs 0" in line for line in args.splitlines())
    ok, out, _args = _run(tmp_path, "verify_public", KD_EDGE="redirect")
    assert not ok and "public health answered HTTP 302 through the edge (a redirect is refused" in out


def test_production_sends_no_access_credential(tmp_path):
    ok, out, args = _run(tmp_path, "verify_public", KD_EDGE="open", KD_KIND="production", KD_CREDENTIAL="")
    assert ok, out
    assert "@" not in args and "CF-Access" not in args


@pytest.mark.parametrize("credential, owner, reason", [
    (None, "root 644", "must be owned by root with mode 600 or 400"),
    (None, "www-data 600", "must be owned by root with mode 600 or 400"),
    ("", "root 600", "is not a non-empty regular file"),
    (f"CF-Access-Client-Id: {CLIENT}\n", "root 600", "must hold exactly the lines"),
    (f"CF-Access-Client-Id: {CLIENT}\nCF-Access-Client-Secret: {SECRET}\nX-Extra: 1\n", "root 600", "exactly"),
    (f"CF-Access-Client-Id: {CLIENT}\nCF-Access-Client-Secret: {SECRET} injected\n", "root 600", "exactly"),
], ids=["readable-by-others", "not-root", "empty", "no-secret", "an-extra-header", "a-malformed-secret"])
def test_the_access_credential_file_is_refused_unless_root_only_and_exact(tmp_path, credential, owner, reason):
    ok, out, _args = _run(tmp_path, "edge_access_ready", credential=credential, KD_OWNER=owner)
    assert not ok and reason in out, out


def test_a_valid_access_credential_is_accepted_without_printing_it(tmp_path):
    ok, out, _args = _run(tmp_path, "edge_access_ready")
    assert ok, out


def test_the_scripts_prove_the_fence_before_lifting_it():
    for script, marker in (("window.sh", "traffic_fence_off || die"), ("reconfigure.sh", "PHASE=exposed"),
                           ("restore-handoff.sh", "PHASE=exposed")):
        text = (HERE / script).read_text(encoding="utf-8")
        proof = text.index('traffic_fence_proven running || die "the traffic fence was not shown to hold')
        assert proof < text.rindex(marker), script
    backup = (HERE / "backup-window.sh").read_text(encoding="utf-8")
    assert backup.index("traffic_fence_proven running") < backup.index("then traffic_fence_off ||")
    halt = (HERE / "restore-handoff.sh").read_text(encoding="utf-8")
    verify = halt[halt.index("halt_verify() {"):]
    assert verify.index("edge_fence_verified") < verify.index("traffic_fence_proven") < verify.index("service_stopped")


# ---------------------------------------------------------------- the recovery lifts (M1 finding, 2026-12-09)
# The aborted window (window.sh restore_previous: W2, W3, W4) and the failed commercial activation (reconfigure.sh
# on_exit: C1a) lift the fence too. The REAL recovery code and the REAL traffic_fence_proven run together; only the
# systemd, database and verification edges are recorders. The fence may be lifted only when the public path shows
# it (mode `fenced`); every way a fence can look effective without being so must keep the containment.
RECOVERY_STUBS = r"""
set +e +u
calls() { echo "$*" >>"$T/calls"; }
systemctl() { calls "systemctl $*"; [[ $1 == is-active ]] && return "${KD_ACTIVE:-0}"; return 0; }
traffic_fence_on() { calls FENCE_ON; TRAFFIC_FENCED=1; }
traffic_fence_off() { calls FENCE_OFF; TRAFFIC_FENCED=0; }
unfence_logins() { calls UNFENCE_LOGINS; }
fence_logins() { calls FENCE_LOGINS; }
writers_restart() { calls "WRITERS_RESTART $*"; }
start_writers() { calls START_WRITERS; }
verify_public() { calls VERIFY_PUBLIC; }
wait_healthy() { HEALTHY_PID=4242; }
config_hash() { echo cfg; }
ceiling_hash() { echo ceil; }
main_pid() { echo 4242; }
v1_latch() { echo "prepared rehearsal-x"; }
verify_effective_unit() { :; }; verify_running() { :; }; verify_flags() { :; }; verify_ceilings() { :; }
listener_owned_by() { :; }; env_check() { :; }; restore_profile_dropin() { calls RESTORE_DROPIN; }
verify_started() { calls VERIFY_STARTED; }; rollback_v1() { calls ROLLBACK_V1; }; policy_load() { :; }
DB_CHECK=none OLD_RELEASE=/opt/kalillac-release-old PREVIOUS_SHORT=old OLD_PID=4000 OLD_CONFIG_HASH=cfg
OLD_CEILING_HASH=ceil ROLLBACK_DIR=$T/rollback TRAFFIC_FENCED=0 DONE=0 FAILED_LINE="" TRANSITION=0 RESTARTED=1
WRITER_UNITS=kalillac-jobs.service PROFILE_NAME=C1 PROFILE_FILE=/etc/kalillac/C1.env NEW_RELEASE=/opt/r
: >"$T/calls"
"""
EDGES = [({}, True), ({"KD_EDGE": "open"}, False), ({"KD_EDGE": "redirect"}, False),
         ({"KD_EDGE": "edge_down"}, False), ({"KD_EDGE": "edge_error"}, False), ({"KD_RULE": "0"}, False),
         ({"KD_LOCAL": "down"}, False)]
EDGE_IDS = ["fence-proven", "edge-reaches-the-service", "access-login-redirect", "edge-unreachable",
            "edge-error-not-the-fence", "no-rule", "service-not-answering-locally"]


def _script_function(script, name):
    text = (HERE / script).read_text(encoding="utf-8")
    start = text.index(f"\n{name}() {{") + 1
    return text[start:text.index("\n}\n", start) + 3]


def _recovery(tmp_path, body, **env):
    (tmp_path / "access").write_text(f"CF-Access-Client-Id: {CLIENT}\nCF-Access-Client-Secret: {SECRET}\n",
                                     encoding="utf-8")
    script = (STUBS + _one_line("strict_environment") + _one_line("health_ok")
              + "".join(_function(name) for name in ("edge_get", "traffic_fence_count", "traffic_fence_proven"))
              + RECOVERY_STUBS + body)
    path = tmp_path / "recovery.sh"
    path.write_bytes(script.encode("utf-8"))
    done = subprocess.run([BASH, str(path)], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "KD_T": str(tmp_path), **{k: str(v) for k, v in env.items()}})
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    out = done.stdout + done.stderr
    assert SECRET not in out
    return done, out, calls


@pytest.mark.parametrize("env, lifts", EDGES, ids=EDGE_IDS)
def test_an_aborted_window_lifts_the_fence_only_once_it_is_proven(tmp_path, env, lifts):
    done, out, calls = _recovery(tmp_path, _script_function("window.sh", "restore_previous")
                                 + 'restore_previous; echo "RESTORE_RC=$?"\n', **env)
    if lifts:
        assert "RESTORE_RC=0" in done.stdout, out
        assert "traffic fence proven: the public path answered HTTP 502" in out
        assert calls.index("FENCE_ON") < calls.index("FENCE_OFF") < calls.index("WRITERS_RESTART previous")
        assert "systemctl stop kalillac-rehearsal-app.service" not in calls
    else:
        # Negative control: an unproven fence never exposes the previous release. It stays fenced, the service is
        # stopped, its logins fenced again, and no writer restarts.
        assert "RESTORE_RC=1" in done.stdout, out
        assert "FENCE_OFF" not in calls and not any(c.startswith("WRITERS_RESTART") for c in calls), calls
        assert calls.index("FENCE_ON") < calls.index("systemctl stop kalillac-rehearsal-app.service") \
            < calls.index("FENCE_LOGINS"), calls
        assert "is not verified: stopping it again and keeping the fences" in out


@pytest.mark.parametrize("phase", ["restarted", "dropin"])
@pytest.mark.parametrize("env, lifts", EDGES, ids=EDGE_IDS)
def test_a_failed_commercial_activation_lifts_the_fence_only_once_it_is_proven(tmp_path, env, lifts, phase):
    body = (_script_function("reconfigure.sh", "on_exit")
            + ("TRAFFIC_FENCED=1 OLD_PID=4242 " if phase == "dropin" else "")
            + f"PHASE={phase}; on_exit 1\n")
    done, out, calls = _recovery(tmp_path, body, **env)
    assert done.returncode == 1
    if lifts:
        assert "RECONFIGURE_ROLLED_BACK" in done.stdout, out
        assert "traffic fence proven: the public path answered HTTP 502" in out
        assert "FENCE_OFF" in calls
        if phase == "restarted":
            assert calls.index("RESTORE_DROPIN") < calls.index("VERIFY_STARTED") < calls.index("FENCE_OFF") \
                < calls.index("VERIFY_PUBLIC")
    else:
        # Negative control (C1a): the restored process gets no edge traffic, no public check and no writer.
        assert "RECONFIGURE_ROLLBACK_INCOMPLETE: MANUAL ACTION REQUIRED" in done.stdout, out
        assert "RECONFIGURE_ROLLED_BACK" not in done.stdout
        for forbidden in ("FENCE_OFF", "VERIFY_PUBLIC", "START_WRITERS"):
            assert forbidden not in calls, (forbidden, calls)
        if phase == "restarted" and env.get("KD_RULE") == "0":
            # No rule holds: the service is stopped rather than left reachable.
            assert "systemctl stop kalillac-rehearsal-app.service" in calls, calls


def test_every_lift_of_the_fence_follows_its_proof():
    # Every call site of traffic_fence_off, in every script that lifts the fence, is preceded by a proof made after
    # the fence was last set (comments ignored). Before the M1 finding, window.sh's restore_previous and
    # reconfigure.sh's rollbacks lifted it with no proof.
    for script in ("window.sh", "reconfigure.sh", "backup-window.sh", "restore-handoff.sh"):
        code = "\n".join(line for line in (HERE / script).read_text(encoding="utf-8").splitlines()
                         if not line.lstrip().startswith("#"))
        events = sorted((m.start(), m.group(1)) for m in re.finditer(
            r"\btraffic_fence_(on|off|proven)\b(?!\(\))", code))
        lifts = [i for i, (_pos, kind) in enumerate(events) if kind == "off"]
        assert lifts, script
        for i in lifts:
            before = [kind for _pos, kind in events[:i]]
            last_proof = max((j for j, kind in enumerate(before) if kind == "proven"), default=-1)
            last_on = max((j for j, kind in enumerate(before) if kind == "on"), default=-1)
            last_off = max((j for j, kind in enumerate(before) if kind == "off"), default=-1)
            assert last_proof > max(last_on, last_off), (script, i, events)


def _workers(argv):
    script = "die() { printf 'ERROR: %s\\n' \"$*\" >&2; exit 1; }\n" + _function("single_worker_argv_ok") \
        + f"single_worker_argv_ok {argv}\necho ONE_WORKER\n"
    done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60)
    return done.stdout.strip() == "ONE_WORKER", done.stderr


ARGV = "/v/bin/python3 /v/bin/uvicorn app_fastapi_candidate:api --host 127.0.0.1 --port 8001"


def test_the_approved_argv_runs_exactly_one_worker():
    assert _workers(ARGV + " --workers 1") == (True, "")


@pytest.mark.parametrize("extra", ["", "--workers 2", "--workers 1 --workers 1", "--workers=1", "-w 1",
                                   "--workers 1 --reload", "--workers 1 --reload-dir /x", "--workers"],
                         ids=["no-count", "two", "twice", "equals-form", "short-form", "reload", "reload-dir",
                              "missing-count"])
def test_any_other_worker_setting_is_refused(extra):
    ok, err = _workers(f"{ARGV} {extra}")
    assert not ok and "PROCESS_ARGV" in err, err


def test_load_all_conf_enforces_one_worker_and_the_launcher_cannot_add_more():
    body = _function("load_all_conf")
    assert 'single_worker_argv_ok "${argv[@]}"' in body
    assert "$name != WEB_CONCURRENCY" in body and "UVICORN_" in body
