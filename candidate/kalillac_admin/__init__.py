"""Private owner administration API (docs/OWNER_ADMIN_API.md).

A separate application, run as its own process by tools/owner_admin_server.py and never mounted in the
public application (app_fastapi_candidate.py does not import this package).
"""
from .app import build_admin_app  # noqa: F401
from .config import AdminSettings, load_admin_settings  # noqa: F401
