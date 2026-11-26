"""Phase 4C.2 handoff: the homepage's handoff origin (site/src/customer-session.ts), as a module.

The tag is single-use (the review of c79ba18 found it reused), and since the submission-lifecycle correction a Send
waits for its origin instead of reading "unknown" while the account answer or the tag is pending (the review of
453f87e: HANDOFF-UX-01). The tag is spent only once a handoff writes it.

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


def test_the_handoff_origin_is_prepared_once_spent_on_write_and_fails_closed(tmp_path):
    node = shutil.which("node")
    esbuild = SITE / "node_modules" / "esbuild"
    if node is None or not esbuild.is_dir():
        pytest.skip("node and the site's installed dependencies are required")
    script = tmp_path / "origin-probe.cjs"
    script.write_text(PROBE, encoding="utf-8")
    run = subprocess.run([node, str(script), str(esbuild), str(MODULE)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    found = json.loads(run.stdout.strip().splitlines()[-1])
    assert found["waitedForTheAnswer"] and found["noAddress"], found       # Never "unknown" while answers are pending.
    assert found["unspentIsCurrent"] and found["unspentReoffered"], found  # A failed write keeps it for a retry.
    assert found["spentNotCurrent"] and found["nextIsFresh"], found        # Written once: never handed over twice.
    assert found["changed"] == "changed" and found["signedOut"] == "anonymous", found
    assert found["unresolved"] == "unconfirmed", found
    assert found["rejected"] == "preparation" and found["thrown"] == "preparation", found
    assert found["stuck"] == "timeout", found
    source = MODULE.read_text(encoding="utf-8")
    assert "sessionStorage" not in source and "localStorage" not in source and "indexedDB" not in source
