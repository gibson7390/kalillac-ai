"""Redaction for every value that leaves a commercial-backend-verification job (stdlib only).

Nothing raw is ever uploaded: no JUnit XML, no pytest or tool output, no system-out/system-err, no PostgreSQL server
log, cluster record, data directory or environment dump. The only uploaded file per job is `evidence.json`, built by
evidence.py from validated fields; every free-text value in it (a parametrized test id's parameter part, a failure's
first line) goes through `safe_text`, and the finished document is scanned again with `scan_document` before it is
written. The console gets the same structured values.

Known formats, each replaced by a fixed marker:
  * private keys (PEM blocks)                 -----BEGIN ... PRIVATE KEY----- ...      -> <pem>
  * database connection strings               postgres://, postgresql(+driver)://       -> <dsn>
  * credentials in any other URL              scheme://user:secret@                     -> scheme://user:***@
  * JSON Web Tokens                           eyJ....eyJ....sig                         -> <jwt>
  * Stripe-style keys                         sk_/rk_/pk_ (live|test)_..., whsec_...    -> <stripe-key>
  * other well-known API token formats        sk-..., ghp_/gho_/ghs_/github_pat_..., xox?-..., AKIA...   -> <api-key>
  * bearer / basic authorization              Bearer <token>, Basic <token>             -> Bearer <redacted>
  * SQL role passwords                        PASSWORD '...'                            -> PASSWORD '***'
  * secret-named settings                     password=, PGPASSWORD=, "api_key": "...", token: ..., secret=... -> ***
  * SQLAlchemy parameters                     [parameters: ...]                         -> [parameters: <redacted>]
  * string literals in [SQL: ...] blocks                                                -> '<redacted>'
  * email addresses                                                                     -> <email>
  * hex strings of 32+ characters (except the commit SHA under verification)            -> <hex>
  * the literal values of named per-run secrets (--secret-env)                          -> <secret>

Unknown formats fail closed:
  * any opaque token of 20+ characters from the base64/url-safe alphabet that mixes letters and digits (or is 32+
    characters of mixed case) is replaced by <token>, whatever its prefix;
  * a value that still contains a secret-like assignment the rules above could not parse (`password is ...`,
    `secret: ...`, `-----BEGIN`, `Authorization:`) after redaction is withheld as a whole (`<withheld>`);
  * text is reduced to its first line, printable ASCII and a bounded length before anything else.
"""
from __future__ import annotations

import re

MARKERS = ("***", "<redacted>", "<email>", "<hex>", "<stripe-key>", "<secret>", "<dsn>", "<pem>", "<jwt>",
           "<api-key>", "<token>", "<withheld>")
WITHHELD = "<withheld>"
MAX_TEXT = 200
_MARKER_VALUES = {m for m in MARKERS} | {f"'{m}'" for m in MARKERS} | {f'"{m}"' for m in MARKERS}

SECRET_WORDS = r"(?:password|passwd|passphrase|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key|" \
               r"client[_-]?secret|credentials?|auth[_-]?token|session[_-]?key|signing[_-]?key)"


def _is_marker(value: str) -> bool:
    return value.strip() in _MARKER_VALUES or value.strip("'\" ") in MARKERS


class Rule:
    """A detector with a replacement. A match whose replacement equals the match is already redacted."""

    def __init__(self, name, pattern, replace, flags=0):
        self.name, self.regex, self._replace = name, re.compile(pattern, flags), replace

    def replacement(self, m: re.Match, ctx: dict) -> str:
        return self._replace(m, ctx)

    def apply(self, text: str, ctx: dict) -> tuple[str, int]:
        count = 0

        def sub(m):
            nonlocal count
            new = self.replacement(m, ctx)
            count += new != m.group(0)
            return new
        return self.regex.sub(sub, text), count

    def residue(self, text: str, ctx: dict) -> int:
        return sum(1 for m in self.regex.finditer(text) if self.replacement(m, ctx) != m.group(0))


def _fixed(marker):
    return lambda m, ctx: marker


def _keep_marker(group, build):
    return lambda m, ctx: m.group(0) if _is_marker(m.group(group)) else build(m)


def _setting_value(m):
    value = m.group("val")
    quote = value[0] if value[:1] in "'\"" else ""
    return f"{m.group('key')}{m.group('q')}{m.group('sep')}{quote}***{quote}"


def _hex(m, ctx):
    return m.group(0) if m.group(0).lower() in ctx.get("allowed_hex", ()) else "<hex>"


_IDENTIFIER_LIKE = re.compile(r"[a-z][a-z0-9]*(?:[_/.-][a-z0-9]+)*|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*")


def _opaque(m, ctx):
    token = m.group(0)
    if token in MARKERS or token.lower() in ctx.get("allowed_hex", ()):
        return token
    has_digit = any(c.isdigit() for c in token)
    has_alpha = any(c.isalpha() for c in token)
    mixed_case = any(c.isupper() for c in token) and any(c.islower() for c in token)
    # snake_case / path-like lowercase identifiers with short segments (test and module names) are not secrets.
    if _IDENTIFIER_LIKE.fullmatch(token) and all(len(s) <= 16 for s in re.split(r"[_/.-]", token)):
        return token
    if (has_digit and has_alpha) or (len(token) >= 32 and mixed_case) or len(token) >= 48:
        return "<token>"
    return token


RULES = [
    Rule("pem", r"-----BEGIN [A-Z0-9 ]*-----(?:.*?-----END [A-Z0-9 ]*-----|.*)", _fixed("<pem>"), flags=re.S),
    Rule("dsn", r"\b(?:postgres|postgresql|pgsql|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqps?)"
                r"(?:\+[A-Za-z0-9_]+)?://[^\s'\"<>]+", _fixed("<dsn>"), flags=re.I),
    Rule("url-credentials", r"(?P<pre>\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s:/@'\"<>]*:)(?P<val>[^\s@'\"<>]+)@",
         _keep_marker("val", lambda m: m.group("pre") + "***@")),
    Rule("jwt", r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*", _fixed("<jwt>")),
    Rule("stripe-key", r"(?<![A-Za-z0-9])(?:(?:sk|rk|pk)_(?:live|test)_|whsec_)[A-Za-z0-9_]*", _fixed("<stripe-key>")),
    Rule("api-key", r"(?<![A-Za-z0-9])(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
                    r"|xox[abposr]-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,})",
         _fixed("<api-key>")),
    Rule("authorization", r"\b(?P<pre>(?:Bearer|Basic)\s+)(?P<val>[A-Za-z0-9._~+/=:-]+)",
         _keep_marker("val", lambda m: m.group("pre") + "<redacted>"), flags=re.I),
    Rule("sql-password", r"(?P<pre>\bPASSWORD\s+)(?P<val>'(?:[^']|'')*')",
         _keep_marker("val", lambda m: m.group("pre") + "'***'"), flags=re.I),
    Rule("secret-setting",
         r"(?P<key>[A-Za-z0-9_]*" + SECRET_WORDS + r"[A-Za-z0-9_]*)(?P<q>['\"]?)(?P<sep>\s*(?:=|:(?!:))\s*)"
         r"(?P<val>\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\s,;&)}\]'\"]+)",
         _keep_marker("val", _setting_value), flags=re.I),
    Rule("sql-parameters", r"\[parameters: (?P<val>[^\n]*)",
         lambda m, ctx: m.group(0) if m.group("val") == "<redacted>]" else "[parameters: <redacted>]"),
    Rule("email", r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}",
         _fixed("<email>")),
    Rule("hex-token", r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])", _hex),
    Rule("opaque-token", r"(?<![A-Za-z0-9_+/=~-])[A-Za-z0-9_+/=~-]{20,}(?![A-Za-z0-9_+/=~-])", _opaque),
]

# Detect-only: a secret-like statement the rules could not parse. Its presence after redaction withholds the value.
SUSPECT = [
    ("unparsed-secret-statement", re.compile(r"\b" + SECRET_WORDS + r"\b['\"]?\s*(?:is|was|=|:|=>|->)\s*(?P<val>\S+)",
                                             re.I)),
    ("pem-marker", re.compile(r"-----BEGIN|PRIVATE KEY-----")),
    ("authorization-header", re.compile(r"\bauthorization\b\s*[:=]\s*(?P<val>\S+)", re.I)),
]

SQL_START = "[SQL: "
SQL_ENDS = ("\n[parameters:", "\n(Background on this error", "\n\n")
SQL_LITERAL = re.compile(r"'(?:[^']|'')*'")


def _sql_blocks(text: str):
    pos = 0
    while (start := text.find(SQL_START, pos)) != -1:
        ends = [i for i in (text.find(e, start) for e in SQL_ENDS) if i != -1]
        end = min(ends) if ends else len(text)
        yield start, end
        pos = end if end > start else start + 1


def _sql_literals(text: str, fix: bool) -> tuple[str, int]:
    out, last, count = [], 0, 0
    for start, end in _sql_blocks(text):
        block = text[start:end]
        found = [m for m in SQL_LITERAL.finditer(block) if m.group(0) != "'<redacted>'"]
        count += len(found)
        out.append(text[last:start])
        out.append(SQL_LITERAL.sub(lambda m: "'<redacted>'", block) if fix else block)
        last = end
    out.append(text[last:])
    return "".join(out), count


def context(commit: str = "", allowed_hex=(), secrets=()) -> dict:
    """The redaction context: hex values that are not secrets (the commit, workflow SHA) and literal secrets."""
    allowed = {h.lower() for h in (commit, *allowed_hex) if h}
    return {"allowed_hex": allowed, "secrets": sorted({s for s in secrets if s and len(s) >= 6}, key=len,
                                                      reverse=True)}


def redact_text(text: str, ctx: dict, stats: dict | None = None) -> str:
    """Apply every rule (and the literal secrets in ctx["secrets"]) to one string."""
    stats = stats if stats is not None else {}
    for secret in ctx.get("secrets", ()):
        n = text.count(secret)
        if n:
            text = text.replace(secret, "<secret>")
            stats["literal-secret"] = stats.get("literal-secret", 0) + n
    for rule in RULES:
        text, n = rule.apply(text, ctx)
        if n:
            stats[rule.name] = stats.get(rule.name, 0) + n
    text, n = _sql_literals(text, fix=True)
    if n:
        stats["sql-literal"] = stats.get("sql-literal", 0) + n
    return text


def residue(text: str, ctx: dict) -> list[str]:
    """Names of detectors that still find something in `text` (empty when clean)."""
    found = [rule.name for rule in RULES if rule.residue(text, ctx)]
    found += ["literal-secret"] if any(s in text for s in ctx.get("secrets", ())) else []
    if _sql_literals(text, fix=False)[1]:
        found.append("sql-literal")
    for name, regex in SUSPECT:
        for m in regex.finditer(text):
            value = m.groupdict().get("val")
            if value is None or not _is_marker(value.rstrip(".,;)")):
                found.append(name)
                break
    return found


def normalize(text: str, limit: int = MAX_TEXT) -> str:
    """First non-empty line, printable ASCII only (anything else becomes '?'), bounded length."""
    lines = [line.strip() for line in str(text).splitlines() if line.strip()]
    first = lines[0] if lines else ""
    first = "".join(c if " " <= c <= "~" else "?" for c in first)
    return first if len(first) <= limit else first[:limit] + "..."


def safe_text(text, ctx: dict, limit: int = MAX_TEXT, stats: dict | None = None) -> str:
    """The only way free text enters evidence: normalized, redacted, re-scanned; withheld when anything remains."""
    if text is None:
        return ""
    if not isinstance(text, str):
        return WITHHELD                                     # unknown input type: fail closed
    clean = redact_text(normalize(text, limit * 4), ctx, stats)
    clean = normalize(clean, limit)
    if residue(clean, ctx):
        if stats is not None:
            stats["withheld"] = stats.get("withheld", 0) + 1
        return WITHHELD
    return clean


HASH_KEYS = frozenset({"commit", "head", "workflow_sha", "workflow_blob", "workflow_blob_at_workflow_sha", "sha256",
                       "git_blob", "digest", "manifest_digest", "ci_digest", "skip_allowlist_sha256",
                       "rerun_allowlist_sha256"})
_HASH = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# A test id without its parameter part: a path under tests/ and Python identifiers, as the AST manifest lists them.
# Identifiers come from committed source code; the parameter part is stored and scanned separately.
TEST_BASE = re.compile(r"tests/[A-Za-z0-9_/]+\.py(?:::[A-Za-z_][A-Za-z0-9_]*)*")


def scan_document(doc, ctx: dict, path: str = "$") -> list[str]:
    """Every place in a JSON-ready document where a detector still matches. Values under HASH_KEYS must be bare
    lowercase SHA-1/SHA-256 hex (or empty); everything else is scanned like free text, keys included."""
    problems = []
    if isinstance(doc, dict):
        for key, value in doc.items():
            if not isinstance(key, str) or residue(key, ctx):
                problems.append(f"{path}: unsafe key")
                continue
            if key in HASH_KEYS and isinstance(value, str):
                if value and not _HASH.fullmatch(value):
                    problems.append(f"{path}.{key}: not a bare digest")
                continue
            problems += scan_document(value, ctx, f"{path}.{key}")
    elif isinstance(doc, list):
        for i, value in enumerate(doc):
            problems += scan_document(value, ctx, f"{path}[{i}]")
    elif isinstance(doc, str):
        if TEST_BASE.fullmatch(doc):
            return problems
        found = residue(doc, ctx)
        if found:
            problems.append(f"{path}: {', '.join(sorted(set(found)))}")
    elif not (doc is None or isinstance(doc, (bool, int, float))):
        problems.append(f"{path}: unsupported value type")      # unknown formats fail closed
    return problems
