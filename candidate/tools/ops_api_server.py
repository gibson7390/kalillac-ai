"""Serve the private owner operational API (kalillac_ops.api) as its own small process.

    python tools/ops_api_server.py              (from candidate/, in the private deployment context)

Never part of the public application and never mounted in it. It opens no database connection: every
answer comes from the monitoring state directory. Settings:
  KALILLAC_OPS_STATE_DIR          required, absolute
  KALILLAC_OPS_API_TOKEN_SHA256   required; SHA-256 hex digest of the ops read token (NOT the admin token;
                                  the same digest as KALILLAC_ADMIN_TOKEN_SHA256 is refused)
  KALILLAC_OPS_API_PORT           default 8071; the address is always 127.0.0.1 (reach it over SSH)

Access log off; the token never appears in any output. Exit 2 when a setting is missing or invalid.
Mounting this API inside the owner administration server is deferred until that server is accepted
(docs/OPERATIONS_MONITORING.md, "Integration boundaries").
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EXIT_REFUSED = 2
HOST = "127.0.0.1"


def build(environ):
    from kalillac_ops import api
    state = (environ.get("KALILLAC_OPS_STATE_DIR", "") or "").strip()
    if not state or not os.path.isabs(state) or not os.path.isdir(state):
        raise ValueError("KALILLAC_OPS_STATE_DIR must name an existing absolute directory.")
    digest = (environ.get("KALILLAC_OPS_API_TOKEN_SHA256", "") or "").strip().lower()
    if digest and digest == (environ.get("KALILLAC_ADMIN_TOKEN_SHA256", "") or "").strip().lower():
        raise ValueError("KALILLAC_OPS_API_TOKEN_SHA256 must differ from the admin token digest.")
    try:
        authorized = api.token_authorizer(digest)
    except ValueError:
        raise ValueError("KALILLAC_OPS_API_TOKEN_SHA256 must be 64 hex characters.") from None
    port = (environ.get("KALILLAC_OPS_API_PORT", "") or "8071").strip()
    if not port.isdigit() or not 1024 <= int(port) <= 65535 or int(port) == 8060:
        raise ValueError("KALILLAC_OPS_API_PORT must be 1024..65535 (and not 8060).")
    return api.build_ops_app(api.OpsState(Path(state)), authorized), int(port)


def main(argv=None, environ=os.environ, serve=None) -> int:
    try:
        app, port = build(environ)
    except ValueError as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_REFUSED
    if serve is not None:
        serve(app, HOST, port)
        return 0
    import uvicorn
    uvicorn.run(app, host=HOST, port=port, access_log=False, log_level="warning", proxy_headers=False,
                server_header=False, date_header=False, lifespan="on")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
