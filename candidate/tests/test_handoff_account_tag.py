"""Phase 4C.2 handoff failure corrections: the homepage's handoff account tag (site/src/customer-session.ts), as a
module. The independent review of c79ba18 found the tag reused within a session generation, so two handoffs could
carry the same tag. Each tag is now used for one Send only.

The real TypeScript module is transpiled with the site's own esbuild and run in an isolated Node context with Node's
WebCrypto; its two imports are stubbed. Synthetic address only; nothing is stored or sent anywhere."""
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
function load() {
  const context = {module: {exports: {}}, exports: {}, TextEncoder, window: {crypto: webcrypto},
    require(name) {
      if (name === 'react') return {useSyncExternalStore() {}};
      if (name === '@/auth-signal') return {onAuthChange() {}};
      throw new Error('unexpected import ' + name);
    }};
  vm.runInNewContext(code, context);
  return context.module.exports;
}
(async () => {
  const email = 'synthetic.member@example.test';
  const api = load();
  const before = api.handoffAccount();                       // No answer yet.
  api.reportSession(0, 'signed-in', email);
  await new Promise((resolve) => setTimeout(resolve, 50));
  const first = api.handoffAccount();                        // Ready, and used up by this read.
  const immediately = api.handoffAccount();                  // The next one is still being made.
  await new Promise((resolve) => setTimeout(resolve, 50));
  const second = api.handoffAccount();
  api.forgetSession();
  const afterInvalidation = api.handoffAccount();
  api.reportSession(api.currentSession().generation, 'signed-out');
  const signedOut = api.handoffAccount();
  const [salt, digest] = first.split('.');
  const [salt2, digest2] = second.split('.');
  console.log(JSON.stringify({
    before, immediately, afterInvalidation, signedOut,
    shape: /^[0-9a-f]{32}\.[0-9a-f]{64}$/.test(first) && /^[0-9a-f]{32}\.[0-9a-f]{64}$/.test(second),
    firstHashesTheAddress: digest === createHash('sha256').update(salt + ':' + email).digest('hex'),
    secondHashesTheAddress: digest2 === createHash('sha256').update(salt2 + ':' + email).digest('hex'),
    distinct: first !== second && salt !== salt2,
    containsAddress: (first + second).includes(email)
  }));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def test_each_handoff_tag_is_used_once_and_never_holds_the_address(tmp_path):
    node = shutil.which("node")
    esbuild = SITE / "node_modules" / "esbuild"
    if node is None or not esbuild.is_dir():
        pytest.skip("node and the site's installed dependencies are required")
    script = tmp_path / "tag-probe.cjs"
    script.write_text(PROBE, encoding="utf-8")
    run = subprocess.run([node, str(script), str(esbuild), str(MODULE)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    found = json.loads(run.stdout.strip().splitlines()[-1])
    assert found["before"] == "unknown"                        # Nothing claimed before the server answered.
    assert found["shape"] and found["firstHashesTheAddress"] and found["secondHashesTheAddress"], found
    assert found["distinct"], found                            # Two handoffs never carry the same tag.
    assert found["immediately"] == "unknown", found            # Used up: never handed out twice.
    assert found["afterInvalidation"] == "unknown" and found["signedOut"] == "anonymous", found
    assert found["containsAddress"] is False
    source = MODULE.read_text(encoding="utf-8")
    assert "sessionStorage" not in source and "localStorage" not in source and "indexedDB" not in source
