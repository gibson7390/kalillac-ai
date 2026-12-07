"""Unit tests for deploy/release/envcheck.py (EnvironmentFile subset, policy) and bytecheck.py.

    python -m pytest deploy/release/tests/test_verifiers.py -v

The systemd composition itself is exercised against real systemd by disposable-systemd.sh.
"""
import argparse
import importlib._bootstrap_external as bootstrap
import importlib.util
import os
from pathlib import Path
import py_compile
import sys

import pytest

HERE = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location("kdt_" + name, HERE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


envcheck = load("envcheck")
bytecheck = load("bytecheck")


# ------------------------------------------------------------------ EnvironmentFile subset
def parse(tmp_path, text):
    path = tmp_path / "service.env"
    path.write_bytes(text.encode("utf-8"))
    return envcheck.parse_env_file(str(path))


def test_supported_syntax(tmp_path):
    assert parse(tmp_path, "# c\n; c\n\nA=1\n  B = two words  \nC=\"x y\"\nD='p#q'\nE=\nF=a#b\n") == {
        "A": "1", "B": "two words", "C": "x y", "D": "p#q", "E": "", "F": "a#b"}


@pytest.mark.parametrize("text", [
    "A=1\\\nB=2\n",          # continuation line
    "A=$HOME\n",             # expansion
    "A=`id`\n",              # command substitution
    "A=\"x\\\"y\"\n",        # escape in quotes
    "export A=1\n",          # export prefix
    "A=\"unterminated\n",    # unmatched quote
    "A=x #comment\n",        # inline comment after whitespace
    "A=1\r\n",               # CR
    "1A=1\n",                # invalid name
    "A\n",                   # no assignment
])
def test_unsupported_syntax_fails_closed(tmp_path, text):
    with pytest.raises(envcheck.Refuse):
        parse(tmp_path, text)


def test_refusal_never_contains_the_value(tmp_path):
    with pytest.raises(envcheck.Refuse) as refusal:
        parse(tmp_path, "SECRET=sk-live-abc$def\n")
    assert "sk-live" not in str(refusal.value)


# ------------------------------------------------------------------ next-start policy
ARGS = argparse.Namespace(flags_off="KALILLAC_BILLING_ENABLED KALILLAC_SPACES_ENABLED",
                          flags_on="KALILLAC_PROVIDER_CEILINGS_ENABLED",
                          flag_values="KALILLAC_ANONYMOUS_DAILY_LIMIT=10", model="gpt-6-luna")
GOOD = {"KALILLAC_PROVIDER_CEILINGS_ENABLED": "true", "KALILLAC_ANONYMOUS_DAILY_LIMIT": "10",
        **{"KALILLAC_%s_%s" % (p, k): "5" for p in envcheck.CEILING_PROVIDERS for k in envcheck.CEILING_KINDS}}


def test_policy_accepts_the_approved_state():
    envcheck.policy(dict(GOOD), ARGS)


@pytest.mark.parametrize("change, text", [
    ({"KALILLAC_BILLING_ENABLED": "yes"}, "KALILLAC_BILLING_ENABLED would be ON"),
    ({"KALILLAC_PROVIDER_CEILINGS_ENABLED": "false"}, "provider ceilings would be disabled"),
    ({"KALILLAC_BRAVE_TOTAL_ATTEMPTS": ""}, "KALILLAC_BRAVE_TOTAL_ATTEMPTS would not be an explicit integer"),
    ({"KALILLAC_ANONYMOUS_DAILY_LIMIT": "50"}, "KALILLAC_ANONYMOUS_DAILY_LIMIT would not be 10"),
    ({"OPENAI_MODEL": "other"}, "OPENAI_MODEL would not be gpt-6-luna"),
])
def test_policy_refuses(change, text):
    with pytest.raises(envcheck.Refuse) as refusal:
        envcheck.policy({**GOOD, **change}, ARGS)
    assert text in str(refusal.value)


def test_snapshot_holds_no_value():
    snap = envcheck.snapshot({"OPENAI_API_KEY": "sk-secret"})
    assert "sk-secret" not in repr(snap) and len(snap["OPENAI_API_KEY"]) == 64


# ------------------------------------------------------------------ bytecode
def release(tmp_path):
    root = tmp_path / "release"
    (root / "pkg").mkdir(parents=True)
    (root / ".git").mkdir()
    source = root / "pkg" / "mod.py"
    source.write_text("VALUE = 1\n\ndef f():\n    return VALUE + 1\n")
    return root, source


def test_genuine_bytecode_passes(tmp_path):
    root, source = release(tmp_path)
    py_compile.compile(str(source), doraise=True)
    py_compile.compile(str(source), doraise=True, optimize=1)
    assert bytecheck.check(str(root)) == "BYTECODE_OK 2"


def write_pyc(source, text, name=None):
    stat = os.stat(source)
    code = compile(text, str(source), "exec", dont_inherit=True)
    target = Path(importlib.util.cache_from_source(str(source)))
    if name:
        target = target.with_name(name)
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(bootstrap._code_to_timestamp_pyc(code, int(stat.st_mtime), stat.st_size))
    return target


def test_metadata_valid_altered_bytecode_fails(tmp_path):
    root, source = release(tmp_path)
    write_pyc(source, "VALUE = 2\n\ndef f():\n    return VALUE + 1\n")
    assert "code differs from its source" in bytecheck.check(str(root))


@pytest.mark.parametrize("name, text", [
    ("mod.cpython-299.pyc", "not bytecode of this interpreter"),
    ("mod.%s.opt-9.pyc" % sys.implementation.cache_tag, "unknown optimization tag"),
    ("gone.%s.pyc" % sys.implementation.cache_tag, "no regular source file"),
])
def test_unverifiable_bytecode_fails(tmp_path, name, text):
    root, source = release(tmp_path)
    write_pyc(source, source.read_text(), name=name)
    assert text in bytecheck.check(str(root))


def test_sourceless_bytecode_fails(tmp_path):
    root, source = release(tmp_path)
    write_pyc(source, source.read_text()).rename(root / "pkg" / "mod.pyc")
    assert "bytecode outside __pycache__" in bytecheck.check(str(root))


def test_git_directory_is_not_scanned(tmp_path):
    root, _ = release(tmp_path)
    (root / ".git" / "x.pyc").write_bytes(b"\0" * 32)
    assert bytecheck.check(str(root)) == "BYTECODE_OK 0"


# ------------------------------------------------------------------ launcher-supplied variables
# systemd's next-start configuration (no BRAVE_API_KEY) and a process whose launcher added one.
DECLARED = {"PATH": "/usr/bin", "OPENAI_API_KEY": "sk-declared", "KALILLAC_BILLING_ENABLED": "false",
            "KALILLAC_PROVIDER_CEILINGS_ENABLED": "true"}
RUNNING = {**DECLARED, "BRAVE_API_KEY": "brave-synthetic-secret", "INVOCATION_ID": "x", "JOURNAL_STREAM": "1:2"}


def refusal(env, running, launcher):
    with pytest.raises(envcheck.Refuse) as refused:
        envcheck.compare(env, running, set(launcher))
    message = str(refused.value)
    assert "secret" not in message and "sk-" not in message and "synthetic" not in message
    return message


def test_launcher_brave_key_passes_when_exactly_approved():
    assert envcheck.compare(DECLARED, RUNNING, {"BRAVE_API_KEY"}) == ["BRAVE_API_KEY"]


@pytest.mark.parametrize("approved", [set(), {"TAVILY_API_KEY"}, {"brave_api_key"}, {"BRAVE_API"}, {"BRAVE_API_KEY_2"}])
def test_launcher_brave_key_refused_unless_exactly_approved(approved):
    assert refusal(DECLARED, RUNNING, approved).endswith("without approval): BRAVE_API_KEY")


@pytest.mark.parametrize("change, text", [
    ({"TAVILY_API_KEY": "tvly-synthetic-secret"}, "without approval): TAVILY_API_KEY"),    # another credential
    ({"OPENAI_API_KEY": "sk-override"}, "pending change) for: OPENAI_API_KEY"),            # override of a declared one
    ({"KALILLAC_BILLING_ENABLED": "true"}, "pending change) for: KALILLAC_BILLING_ENABLED"),
    ({"PYTHONPATH": "/opt/kalillac-release-f126a245/candidate"}, "without approval): PYTHONPATH"),
])
def test_other_launcher_additions_and_overrides_still_refused(change, text):
    assert text in refusal(DECLARED, {**RUNNING, **change}, {"BRAVE_API_KEY"})


def test_launcher_removing_a_declared_variable_is_refused():
    running = {k: v for k, v in RUNNING.items() if k != "KALILLAC_PROVIDER_CEILINGS_ENABLED"}
    assert "pending change) for: KALILLAC_PROVIDER_CEILINGS_ENABLED" in refusal(DECLARED, running, {"BRAVE_API_KEY"})


def test_pending_systemd_change_still_detected_with_brave_approved():
    pending = {**DECLARED, "KALILLAC_BILLING_ENABLED": "true"}   # reloaded drop-in, not yet in the process
    assert "pending change) for: KALILLAC_BILLING_ENABLED" in refusal(pending, RUNNING, {"BRAVE_API_KEY"})


# ------------------------------------------------------------------ authorized configuration changes (reconfigure.sh)
def test_a_profile_may_change_exactly_its_names():
    env = {**DECLARED, "KALILLAC_BILLING_ENABLED": "true", "STRIPE_SECRET_KEY": "sk-synthetic"}
    changes = envcheck.allowed_changes("KALILLAC_BILLING_ENABLED STRIPE_SECRET_KEY")
    assert envcheck.compare(env, RUNNING, {"BRAVE_API_KEY"}, changes) == ["BRAVE_API_KEY"]
    # Without the authorization the same next start is a pending change, named without its value.
    message = refusal(env, RUNNING, {"BRAVE_API_KEY"})
    assert "KALILLAC_BILLING_ENABLED" in message and "STRIPE_SECRET_KEY" in message


def test_a_change_outside_the_profile_is_still_refused():
    env = {**DECLARED, "KALILLAC_BILLING_ENABLED": "true", "OPENAI_API_KEY": "sk-other"}
    with pytest.raises(envcheck.Refuse) as refused:
        envcheck.compare(env, RUNNING, {"BRAVE_API_KEY"}, envcheck.allowed_changes("KALILLAC_BILLING_ENABLED"))
    assert str(refused.value).endswith("(pending change) for: OPENAI_API_KEY")


@pytest.mark.parametrize("name", ["KALILLAC_PROVIDER_CEILINGS_ENABLED", "KALILLAC_OPENAI_TOTAL_ATTEMPTS",
                                  "KALILLAC_TAVILY_PERIOD_SECONDS", "KALILLAC_ANONYMOUS_ABUSE_ENABLED",
                                  "KALILLAC_ANONYMOUS_SESSION_LIMIT", "OPENAI_MODEL", "PATH", "PYTHONPATH",
                                  "LD_PRELOAD", "INVOCATION_ID", "bad-name"])
def test_a_profile_may_never_change_ceilings_model_or_interpreter_settings(name):
    with pytest.raises(envcheck.Refuse) as refused:
        envcheck.allowed_changes("KALILLAC_ACCOUNTS_ENABLED " + name)
    assert name in str(refused.value)


# ------------------------------------------------------------------ ExecStartPre: production strict, staging guards
GUARD_DIR = "/usr/local/lib/kalillac-staging/"
GUARDS = [["/usr/bin/python3", "-I", GUARD_DIR + "staging_deadline.py", "admit"],
          ["/usr/bin/python3", "-I", GUARD_DIR + "staging_isolation.py", "check"],
          ["/usr/bin/python3", "-I", GUARD_DIR + "provider_gate.py", "startcheck"]]
REHEARSAL, PRODUCTION = "kalillac-rehearsal-app.service", "kalillac-ai-fastapi-staging.service"


def _pre(argv, ignore=False, path=None):
    """One ExecStartPre entry as busctl --json reports it: (path, argv, ignore-failure, times..., pid, status)."""
    return [path or argv[0], list(argv), ignore, 0, 0, 0, 0, 0, 0, 0]


def fake_bus(pre, manager=()):
    def bus(*args):
        if args[0] == "call":
            return ["/org/freedesktop/systemd1/unit/x"]
        if args[3].endswith(".Manager"):
            return list(manager)
        return {"PassEnvironment": [], "UnsetEnvironment": [], "PAMName": "", "ExecStartPre": pre,
                "Environment": [], "EnvironmentFiles": []}[args[-1]]
    return bus


EX_TYPE = "a(sasasttttuii)"


def ex_of(pre):
    """ExecStartPreEx for the same entries: flags instead of the ignore-failure bool; "+" is "privileged"."""
    return [[e[0], e[1], ["privileged"] + (["ignore-failure"] if e[2] else []), 0, 0, 0, 0, 0, 0, 0] for e in pre]


def fake_bus_typed(ex, ex_type=EX_TYPE):
    def bus_typed(*args):
        if args[-1] != "ExecStartPreEx":
            raise AssertionError("only ExecStartPreEx is read typed")
        if ex is None:
            raise envcheck.Refuse("cannot read systemd state over D-Bus (busctl)")
        return {"type": ex_type, "data": ex}
    return bus_typed


def _compose(monkeypatch, pre, service, reviewed, ex="same", ex_type=EX_TYPE):
    monkeypatch.setattr(envcheck, "bus", fake_bus(pre))
    monkeypatch.setattr(envcheck, "bus_typed", fake_bus_typed(ex_of(pre) if ex == "same" else ex, ex_type),
                        raising=False)
    return envcheck.next_start_environment(service, envcheck.reviewed_set(reviewed, service))


@pytest.mark.parametrize("service", [PRODUCTION, REHEARSAL])
def test_without_the_staging_set_every_exec_start_pre_is_refused_as_before(monkeypatch, service):
    with pytest.raises(envcheck.Refuse, match="ExecStartPre"):
        _compose(monkeypatch, [_pre(g) for g in GUARDS], service, "")


def test_staging_admits_exactly_the_three_guard_commands(monkeypatch):
    assert [list(g) for g in envcheck.STAGING_GUARD_PRE] == GUARDS
    env, _ = _compose(monkeypatch, [_pre(g) for g in GUARDS], REHEARSAL, "staging-guards")
    assert env == {}


@pytest.mark.parametrize("pre", [
    [_pre(GUARDS[0] + ["--force"])],                                               # an extra argument
    [_pre(["/usr/bin/python3.12", *GUARDS[0][1:]])],                               # another interpreter
    [_pre([GUARDS[0][0], *GUARDS[0][2:]])],                                        # without -I
    [_pre(["/usr/bin/python3", "-I", GUARD_DIR + "envfix.py", "admit"])],          # another script
    [_pre(["/bin/sh", "-c", "cp /root/keys.env /etc/kalillac-rehearsal/staging.env"])],
    [_pre(GUARDS[1], ignore=True)],                                                # "-": its failure ignored
    [_pre(GUARDS[2], path="/tmp/python3")],                                        # argv[0] is not what runs
    [*(_pre(g) for g in GUARDS), _pre(["/usr/bin/true"])],                         # the guards plus another
], ids=["extra-argument", "other-interpreter", "no-isolated-mode", "other-script", "shell", "ignore-failure",
        "other-executable", "guards-plus-one"])
def test_staging_refuses_any_unrecognized_or_altered_command(monkeypatch, pre):
    with pytest.raises(envcheck.Refuse, match="ExecStartPre"):
        _compose(monkeypatch, pre, REHEARSAL, "staging-guards")


@pytest.mark.parametrize("service", [PRODUCTION, "kalillac-deploytest-a.service", "kalillac-rehearsal-.service",
                                     "kalillac-rehearsal-app.service.d"])
def test_the_staging_set_is_refused_outside_a_rehearsal_service(service):
    with pytest.raises(envcheck.Refuse, match="rehearsal"):
        envcheck.reviewed_set("staging-guards", service)


@pytest.mark.parametrize("name", ["all", "*", "staging", "staging-guards "])
def test_no_other_reviewed_set_exists(name):
    with pytest.raises(envcheck.Refuse):
        envcheck.reviewed_set(name, REHEARSAL)


def _cli(monkeypatch, capsys, service, *extra):
    monkeypatch.setattr(envcheck, "bus", fake_bus([_pre(g) for g in GUARDS], ["%s=%s" % kv for kv in GOOD.items()]))
    monkeypatch.setattr(envcheck, "bus_typed", fake_bus_typed(ex_of([_pre(g) for g in GUARDS])), raising=False)
    code = envcheck.main(["--service", service, "--flags-off", ARGS.flags_off, "--flags-on", ARGS.flags_on,
                          "--flag-values", ARGS.flag_values, "--model", ARGS.model, *extra])
    return code, capsys.readouterr().out.strip().splitlines()[-1]


def test_the_command_line_admits_the_guards_only_for_staging(monkeypatch, capsys):
    code, line = _cli(monkeypatch, capsys, REHEARSAL, "--reviewed-pre", "staging-guards")
    assert code == 0 and line.startswith("ENV_CHECK_OK")
    for service, extra in ((REHEARSAL, ()), (PRODUCTION, ()), (PRODUCTION, ("--reviewed-pre", "staging-guards"))):
        code, line = _cli(monkeypatch, capsys, service, *extra)
        assert code == 1 and line.startswith("ENV_CHECK_FAILED")


GOOD_PRE = [_pre(g) for g in GUARDS]


@pytest.mark.parametrize("pre", [
    GOOD_PRE[:2],                                                                  # a subset
    GOOD_PRE[1:],
    GOOD_PRE[:1],                                                                  # one guard only
    [GOOD_PRE[1], GOOD_PRE[0], GOOD_PRE[2]],                                       # reordered
    [*GOOD_PRE, GOOD_PRE[2]],                                                      # a duplicate
    [GOOD_PRE[0], GOOD_PRE[0], GOOD_PRE[2]],                                       # a duplicate replacing one
], ids=["first-two", "last-two", "one", "reordered", "duplicate-added", "duplicate-replacing"])
def test_staging_requires_the_complete_ordered_list_of_the_three_guards(monkeypatch, pre):
    with pytest.raises(envcheck.Refuse, match="ExecStartPre"):
        _compose(monkeypatch, pre, REHEARSAL, "staging-guards")


def _flags(*flags):
    return [[g[0], list(g), list(f), 0, 0, 0, 0, 0, 0, 0] for g, f in zip(GUARDS, flags)]


@pytest.mark.parametrize("ex,ex_type", [
    (_flags([], ["privileged"], ["privileged"]), EX_TYPE),                         # "+" missing on one
    (_flags(["privileged", "ignore-failure"], ["privileged"], ["privileged"]), EX_TYPE),   # "-+"
    (_flags(["privileged"], ["privileged", "no-setuid"], ["privileged"]), EX_TYPE),
    (_flags(["privileged"], ["privileged"], ["no-setuid"]), EX_TYPE),              # "!" instead of "+"
    (_flags(["privileged"], ["privileged"], ["privileged", "privileged"]), EX_TYPE),
    (_flags(["privileged"], ["privileged"], ["privileged"]), "a(sasbttttuii)"),    # the untyped form
    (None, EX_TYPE),                                                               # property not available
    ([[g[0], list(g), ["privileged"]] for g in GUARDS], EX_TYPE),                  # truncated entries
    ([[g[0], list(g), "privileged", 0, 0, 0, 0, 0, 0, 0] for g in GUARDS], EX_TYPE),   # flags not an array
    (_flags(["privileged"], ["privileged"]), EX_TYPE),                             # Ex lists fewer than ExecStartPre
], ids=["not-privileged", "ignore-failure", "extra-flag", "no-setuid", "repeated-flag", "untyped",
        "missing-property", "truncated", "flags-not-array", "ex-disagrees"])
def test_staging_verifies_the_privilege_flags_from_typed_exec_start_pre_ex(monkeypatch, ex, ex_type):
    with pytest.raises(envcheck.Refuse):
        _compose(monkeypatch, GOOD_PRE, REHEARSAL, "staging-guards", ex=ex, ex_type=ex_type)


def test_staging_accepts_the_exact_guards_with_exactly_the_privileged_flag(monkeypatch):
    env, _ = _compose(monkeypatch, GOOD_PRE, REHEARSAL, "staging-guards",
                      ex=_flags(["privileged"], ["privileged"], ["privileged"]))
    assert env == {}


def test_production_never_reads_exec_start_pre_ex_and_refuses_as_before(monkeypatch):
    monkeypatch.setattr(envcheck, "bus", fake_bus(GOOD_PRE))
    monkeypatch.setattr(envcheck, "bus_typed", fake_bus_typed(None), raising=False)
    with pytest.raises(envcheck.Refuse, match="unsupported: the unit has ExecStartPre="):
        envcheck.next_start_environment(PRODUCTION, envcheck.reviewed_set("", PRODUCTION))
