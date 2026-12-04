# Superseded commercial migration definitions (test fixtures)

Verbatim copies (byte for byte; the repository blobs are already LF) of two migration files as their
commits shipped them, before they were corrected under the same revision ids. Tests execute them to
rebuild the databases those definitions left behind; nothing else imports them. Never edit them:
`test_commercial_catalog_unit.py` compares each file's git blob id with the one recorded here.

| File | Revision | Source | Git blob |
| --- | --- | --- | --- |
| `original_0030_91fcfcc.py` | `0030_commercial_billing_closure` | `git show 91fcfcc:candidate/migrations/versions/0030_commercial_billing_closure.py` | `e00c59ba0a2b2709c7dbf673bd9765a21c718ba1` |
| `original_0032_eef5026.py` | `0032_commercial_support_admin` | `git show eef5026:candidate/migrations/versions/0032_commercial_support_admin.py` | `f3ee5ff9455388fb5c43e6ab8a33526726b5f1e5` |

The same blobs were current from 91fcfcc to eef5026 (0030) and at eef5026 (0032); 1d0e118 replaced both.
See docs/COMMERCIAL_MIGRATION_RECOVERY.md.
