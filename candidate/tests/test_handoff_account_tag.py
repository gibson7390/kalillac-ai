"""Phase 4C.2 handoff: the homepage's handoff origin (site/src/customer-session.ts), as a module.

The tag is single-use (the review of c79ba18 found it reused), and since the submission-lifecycle correction a Send
waits for its origin instead of reading "unknown" while the account answer or the tag is pending (the review of
453f87e: HANDOFF-UX-01). The tag is spent only once a handoff writes it. Since the account recheck correction (the
review of c3432df: HANDOFF-ORIGIN-01, HANDOFF-TIMEOUT-01) a Send is bound once to one account context -- the session
shown, its own recheck's account answer, or the first answer to a question asked while it waited -- and its deadline
counts from the press, covering the recheck.

The real TypeScript module is transpiled with the site's own esbuild and run in an isolated Node context with Node's
WebCrypto (or a deliberately failing one); its two imports are stubbed. Synthetic address only."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

SITE = Path(__file__).resolve().parents[2] / "site"
MODULE = SITE / "src" / "customer-session.ts"
PROBE = r"""
const fs = require('fs');
const vm = require('vm');
const {webcrypto, createHash} = require('crypto');
const esbuild = require(process.argv[2]);
const code = esbuild.transformSync(fs.readFileSync(process.argv[3], 'utf8'), {loader: 'ts', format: 'cjs'}).code;
function load(crypto) {
  const context = {module: {exports: {}}, exports: {}, TextEncoder, Promise,
    window: {crypto, setTimeout, clearTimeout},
    require(name) {
      if (name === 'react') return {useSyncExternalStore() {}};
      if (name === '@/auth-signal') return {onAuthChange() {}};
      throw new Error('unexpected import ' + name);
    }};
  vm.runInNewContext(code, context);
  return context.module.exports;
}
const email = 'synthetic.member@example.test';
const hashes = (tag) => { const [salt, digest] = tag.split('.');
  return /^[0-9a-f]{32}$/.test(salt) && digest === createHash('sha256').update(salt + ':' + email).digest('hex'); };
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
(async () => {
  const out = {};
  const api = load(webcrypto);
  // A Send before any answer waits for it, and takes the first answer.
  const early = api.prepareHandoffOrigin(2000);
  api.reportSession(0, 'signed-in', email);
  const first = await early;
  out.waitedForTheAnswer = first.kind === 'tag' && hashes(first.value);
  out.noAddress = !JSON.stringify(first).includes(email);
  // Not yet written: still current, and the same tag is offered again (a failed write can be retried).
  out.unspentIsCurrent = api.handoffOriginCurrent(first);
  out.unspentReoffered = (await api.prepareHandoffOrigin(2000)).value === first.value;
  // Written: spent at once; the next Send gets a new salt.
  api.spendHandoffOrigin(first);
  out.spentNotCurrent = !api.handoffOriginCurrent(first);
  const second = await api.prepareHandoffOrigin(2000);
  out.nextIsFresh = second.kind === 'tag' && hashes(second.value) && second.value.split('.')[0] !== first.value.split('.')[0];
  // An account change while waiting fails as 'changed', never another account's origin.
  api.spendHandoffOrigin(second);
  const waiting = api.prepareHandoffOrigin(2000);
  api.forgetSession();
  out.changed = (await waiting).reason;
  // No one signed in: the no-account origin, with no tag.
  api.reportSession(api.currentSession().generation, 'signed-out');
  out.signedOut = (await api.prepareHandoffOrigin(2000)).value;
  // A server that could not answer.
  api.reportSession(api.currentSession().generation, 'unresolved');
  out.unresolved = (await api.prepareHandoffOrigin(2000)).reason;
  // A rejected digest, a synchronous exception, and a digest that never settles.
  const rejecting = load({getRandomValues: (a) => webcrypto.getRandomValues(a),
                          subtle: {digest: () => Promise.reject(new Error('synthetic'))}});
  rejecting.reportSession(0, 'signed-in', email);
  out.rejected = (await rejecting.prepareHandoffOrigin(2000)).reason;
  const throwing = load({getRandomValues: () => { throw new Error('synthetic'); }, subtle: webcrypto.subtle});
  throwing.reportSession(0, 'signed-in', email);
  out.thrown = (await throwing.prepareHandoffOrigin(2000)).reason;
  const stuck = load({getRandomValues: (a) => webcrypto.getRandomValues(a), subtle: {digest: () => new Promise(() => {})}});
  stuck.reportSession(0, 'signed-in', email);
  out.stuck = (await stuck.prepareHandoffOrigin(200)).reason;
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
"""

INTENT = PROBE.split("(async () => {")[0] + r"""
const other = 'synthetic.other@example.test';
const unresolved = () => { const api = load(webcrypto); api.reportSession(0, 'unresolved'); return api; };
const answering = (api, who, delay = 0) => () => {
  const answer = () => {
    const applied = api.reportSession(api.currentSession().generation, who ? 'signed-in' : 'unresolved', who);
    return applied ? {kind: 'answered', generation: api.currentSession().generation} : {kind: 'superseded'};
  };
  return delay ? wait(delay).then(answer) : Promise.resolve(answer());
};
(async () => {
  const out = {};
  // The recheck's account answer binds the Send: the tag of the account it named, and of no other.
  let api = unresolved();
  const named = await api.prepareHandoffOrigin(2000, answering(api, email));
  out.recheckBinds = named.kind === 'tag' && hashes(named.value) && api.handoffOriginCurrent(named);
  // A recheck overtaken by another check or a change of session.
  api = unresolved();
  out.superseded = (await api.prepareHandoffOrigin(2000, () => Promise.resolve({kind: 'superseded'}))).reason;
  // The session forgotten while the recheck is out (a restore, another window): cancelled at once, and the answer
  // that comes afterwards (whichever account) is never taken.
  api = unresolved();
  const held = api.prepareHandoffOrigin(2000, answering(api, email, 50));
  api.forgetSession();
  api.reportSession(api.currentSession().generation, 'signed-in', other);
  out.forgottenDuringRecheck = (await held).reason;
  // The recheck answered, then the session changed before the tag was ready: the same account included.
  api = load({getRandomValues: (a) => webcrypto.getRandomValues(a),
              subtle: {digest: (...args) => wait(50).then(() => webcrypto.subtle.digest(...args))}});
  api.reportSession(0, 'unresolved');
  const answered = api.prepareHandoffOrigin(2000, answering(api, email));
  await wait(5);
  api.forgetSession();
  api.reportSession(api.currentSession().generation, 'signed-in', email);
  out.sameAccountRevalidated = (await answered).reason;
  // A recheck that still cannot say, or that throws.
  api = unresolved();
  out.stillUnresolved = (await api.prepareHandoffOrigin(2000, answering(api, null))).reason;
  api = unresolved();
  out.recheckThrew = (await api.prepareHandoffOrigin(2000, () => { throw new Error('synthetic'); })).reason;
  // No answer yet at Send: the session forgotten again before any answer cancels it, rather than binding to the
  // next answer (another account's here).
  api = load(webcrypto);
  const early = api.prepareHandoffOrigin(2000);
  api.forgetSession();
  api.reportSession(api.currentSession().generation, 'signed-in', other);
  out.unknownForgotten = (await early).reason;
  // One deadline from the call, covering a recheck that never answers, and one that answers too late.
  api = unresolved();
  let began = Date.now();
  out.recheckNeverSettles = (await api.prepareHandoffOrigin(200, () => new Promise(() => {}))).reason;
  out.deadlineMs = Date.now() - began;
  api = unresolved();
  out.lateAnswer = (await api.prepareHandoffOrigin(200, answering(api, email, 400))).reason;
  await wait(450);
  out.lateAnswerApplied = api.currentSession().presence;   // The page learns the session; the Send stays expired.
  // A prepared origin stops being current at its deadline.
  api = load(webcrypto);
  api.reportSession(0, 'signed-in', email);
  const brief = await api.prepareHandoffOrigin(150);
  out.currentBefore = api.handoffOriginCurrent(brief);
  await wait(200);
  out.currentAfter = api.handoffOriginCurrent(brief);
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def run_probe(tmp_path, source):
    node = shutil.which("node")
    esbuild = SITE / "node_modules" / "esbuild"
    if node is None or not esbuild.is_dir():
        pytest.skip("node and the site's installed dependencies are required")
    script = tmp_path / "origin-probe.cjs"
    script.write_text(source, encoding="utf-8")
    run = subprocess.run([node, str(script), str(esbuild), str(MODULE)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_a_send_is_bound_once_to_its_account_context_and_to_one_deadline(tmp_path):
    found = run_probe(tmp_path, INTENT)
    assert found["recheckBinds"], found
    assert found["superseded"] == "changed" and found["forgottenDuringRecheck"] == "changed", found
    assert found["sameAccountRevalidated"] == "changed", found                 # A new context, though the same account.
    assert found["stillUnresolved"] == "unconfirmed" and found["recheckThrew"] == "unconfirmed", found
    assert found["unknownForgotten"] == "changed", found                       # Never bound to a later answer.
    assert found["recheckNeverSettles"] == "timeout" and found["deadlineMs"] < 1000, found
    assert found["lateAnswer"] == "timeout" and found["lateAnswerApplied"] == "signed-in", found
    assert found["currentBefore"] and not found["currentAfter"], found


def test_the_handoff_origin_is_prepared_once_spent_on_write_and_fails_closed(tmp_path):
    found = run_probe(tmp_path, PROBE)
    assert found["waitedForTheAnswer"] and found["noAddress"], found       # Never "unknown" while answers are pending.
    assert found["unspentIsCurrent"] and found["unspentReoffered"], found  # A failed write keeps it for a retry.
    assert found["spentNotCurrent"] and found["nextIsFresh"], found        # Written once: never handed over twice.
    assert found["changed"] == "changed" and found["signedOut"] == "anonymous", found
    assert found["unresolved"] == "unconfirmed", found
    assert found["rejected"] == "preparation" and found["thrown"] == "preparation", found
    assert found["stuck"] == "timeout", found
    source = MODULE.read_text(encoding="utf-8")
    assert "sessionStorage" not in source and "localStorage" not in source and "indexedDB" not in source
