"""Build the uploadable, redacted copy of one job's evidence (stdlib only).

Only these names are ever copied from the raw directory (regular files, no links, nothing in subdirectories):
  <suite>.xml, <suite>-rerun.xml   pytest JUnit (initial run, diagnostic rerun)
  <suite>.log, <suite>-rerun.log   pytest console output
  job.json                         the run record written by run_suite.py
  summary.md, summary.json         the summary job's accounting
plus commit.txt, written here from --commit. Never PostgreSQL server logs, cluster records, data directories or
environment dumps: the workflow does not create them in the raw directory, and any other name is refused.

Redactions (applied to log/JSON/Markdown text, and to every text and attribute value of parsed JUnit, which is then
re-serialized by ElementTree so the XML stays well-formed):
  * credentials in URLs           scheme://user:secret@   -> scheme://user:***@
  * SQL role passwords            PASSWORD '...'          -> PASSWORD '***'
  * password settings             password=..., PGPASSWORD=..., "password": "..." -> ***
  * Stripe-style keys             sk_live_/sk_test_/rk_live_/rk_test_/whsec_<token> -> <stripe-key>
  * bearer tokens                 Bearer <token>          -> Bearer <redacted>
  * hex tokens of 32+ characters  -> <hex> (except the exact commit SHA under verification)
  * SQLAlchemy parameters         [parameters: ...]       -> [parameters: <redacted>]
  * string literals in [SQL: ...] blocks                  -> '<redacted>'
  * email addresses               -> <email>
  * literal values of --secret-env variables (e.g. the per-run disposable passwords) -> <secret>
The copies are then read back from disk and re-scanned with the same detectors; any residue, an unparsable XML
file or a bad commit SHA fails the run (exit 1) and the workflow does not upload.

Usage: python ci/commercial/sanitize.py --raw DIR --out DIR --commit SHA [--secret-env NAME ...]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from shard import SUITES  # noqa: E402

# Exact names only: a generic pattern would also admit e.g. a PostgreSQL "server.log".
ALLOWED = frozenset([f"{s}{r}.{ext}" for s in SUITES for r in ("", "-rerun") for ext in ("xml", "log")]
                    + ["job.json", "summary.md", "summary.json"])
SHA = re.compile(r"^[0-9a-f]{40}$")
MARKERS = {"***", "<redacted>", "<email>", "<hex>", "<stripe-key>", "<secret>"}


def _is_marker(value: str) -> bool:
    return value.strip("'\"") in MARKERS


class Rule:
    """A detector with a replacement. A match whose replacement equals the match is already redacted."""

    def __init__(self, name, pattern, replace, raw_safe=True, flags=0):
        self.name, self.regex, self._replace, self.raw_safe = name, re.compile(pattern, flags), replace, raw_safe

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


def _keep_marker(group, build):
    return lambda m, ctx: m.group(0) if _is_marker(m.group(group)) else build(m)


def _password_value(m):
    value = m.group("val")
    quote = value[0] if value[:1] in "'\"" else ""
    return f"{m.group('key')}{m.group('q')}{m.group('sep')}{quote}***{quote}"


def _hex(m, ctx):
    return m.group(0) if m.group(0).lower() == ctx.get("commit") else "<hex>"


RULES = [
    Rule("url-credentials", r"(?P<pre>\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s:/@'\"<>]*:)(?P<val>[^\s@'\"<>]+)@",
         _keep_marker("val", lambda m: m.group("pre") + "***@")),
    Rule("sql-password", r"(?P<pre>\bPASSWORD\s+)(?P<val>'(?:[^']|'')*')",
         _keep_marker("val", lambda m: m.group("pre") + "'***'"), raw_safe=False, flags=re.I),
    Rule("password-setting",
         r"(?P<key>[A-Za-z0-9_]*(?:password|passwd))(?P<q>['\"]?)(?P<sep>\s*(?:=|:(?!:))\s*)"
         r"(?P<val>\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\s,;&)}\]'\"]+)",
         _keep_marker("val", _password_value), raw_safe=False, flags=re.I),
    Rule("stripe-key", r"(?<![A-Za-z0-9])(?:(?:sk|rk)_(?:live|test)_|whsec_)[A-Za-z0-9]+",
         lambda m, ctx: "<stripe-key>"),
    Rule("bearer", r"\b(?P<pre>Bearer\s+)[A-Za-z0-9._~+/=-]+", lambda m, ctx: m.group("pre") + "<redacted>",
         flags=re.I),
    Rule("hex-token", r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])", _hex),
    Rule("sql-parameters", r"\[parameters: (?P<val>[^\n]*)",
         lambda m, ctx: m.group(0) if m.group("val") == "<redacted>]" else "[parameters: <redacted>]",
         raw_safe=False),
    Rule("email", r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}",
         lambda m, ctx: "<email>"),
]

SQL_START = "[SQL: "
SQL_ENDS = ("\n[parameters:", "\n(Background on this error", "\n\n")
SQL_LITERAL = re.compile(r"'(?:[^']|'')*'")


def _sql_blocks(text: str):
    """(start, end) of every SQLAlchemy [SQL: ...] block: up to its parameters, background note or a blank line."""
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


def redact_text(text: str, ctx: dict, stats: dict | None = None, raw_only: bool = False) -> str:
    """Apply every rule (and the literal secrets in ctx["secrets"]) to one string."""
    stats = stats if stats is not None else {}
    for secret in ctx.get("secrets", ()):
        n = text.count(secret)
        if n:
            text = text.replace(secret, "<secret>")
            stats["literal-secret"] = stats.get("literal-secret", 0) + n
    for rule in RULES:
        if raw_only and not rule.raw_safe:
            continue
        text, n = rule.apply(text, ctx)
        if n:
            stats[rule.name] = stats.get(rule.name, 0) + n
    if not raw_only:
        text, n = _sql_literals(text, fix=True)
        if n:
            stats["sql-literal"] = stats.get("sql-literal", 0) + n
    return text


def residue(text: str, ctx: dict, raw_only: bool = False) -> list[str]:
    """Names of detectors that still find something in `text` (empty when clean)."""
    found = [rule.name for rule in RULES if (rule.raw_safe or not raw_only) and rule.residue(text, ctx)]
    found += ["literal-secret"] if any(s in text for s in ctx.get("secrets", ())) else []
    if not raw_only and _sql_literals(text, fix=False)[1]:
        found.append("sql-literal")
    return found


def _xml_values(root: ET.Element):
    for el in root.iter():
        yield from (v for v in (el.text, el.tail) if v)
        yield from el.attrib.values()


def redact_xml(src: Path, dst: Path, ctx: dict, stats: dict) -> None:
    tree = ET.parse(src)
    for el in tree.getroot().iter():
        if el.text:
            el.text = redact_text(el.text, ctx, stats)
        if el.tail:
            el.tail = redact_text(el.tail, ctx, stats)
        for key, value in list(el.attrib.items()):
            el.set(key, redact_text(value, ctx, stats))
    tree.write(dst, encoding="utf-8", xml_declaration=True)


def check_file(path: Path, ctx: dict) -> list[str]:
    """Re-read a sanitized copy from disk: parse it if XML/JSON and report every detector that still matches."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".xml":
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError as exc:
            return [f"xml-not-well-formed ({exc.code})"]
        problems = residue(text, ctx, raw_only=True)
        for value in _xml_values(root):
            problems += residue(value, ctx)
        return sorted(set(problems))
    if path.suffix == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError:
            return ["json-not-well-formed"]
    return residue(text, ctx)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--secret-env", action="append", default=[])
    args = parser.parse_args(argv)
    if not SHA.fullmatch(args.commit):
        print("::error::sanitize: --commit must be a full lowercase 40-character SHA")
        return 1
    secrets = sorted({os.environ[n] for n in args.secret_env if len(os.environ.get(n, "")) >= 8}, key=len,
                     reverse=True)
    ctx = {"commit": args.commit, "secrets": secrets}
    if args.out.exists():
        shutil.rmtree(args.out)
    args.out.mkdir(parents=True)
    stats: dict[str, int] = {}
    copied, refused = [], []
    for src in sorted(args.raw.iterdir()) if args.raw.is_dir() else []:
        if src.is_symlink() or not src.is_file() or src.name not in ALLOWED:
            refused.append(src.name)
            continue
        dst = args.out / src.name
        try:
            if src.suffix == ".xml":
                redact_xml(src, dst, ctx, stats)
            else:
                dst.write_text(redact_text(src.read_text(encoding="utf-8", errors="replace"), ctx, stats),
                               encoding="utf-8", newline="\n")
        except ET.ParseError:
            print(f"::error::sanitize: {src.name} is not well-formed XML; not published")
            dst.unlink(missing_ok=True)
            refused.append(src.name)
            continue
        copied.append(src.name)
    (args.out / "commit.txt").write_text(args.commit + "\n", encoding="utf-8", newline="\n")
    failures = 0
    for name in copied:
        problems = check_file(args.out / name, ctx)
        if problems:
            failures += 1
            print(f"::error::sanitize: residue in {name}: {', '.join(problems)}")
    if (args.out / "commit.txt").read_text(encoding="utf-8") != args.commit + "\n":
        failures += 1
    print(f"sanitized {len(copied)} file(s): {', '.join(copied) or 'none'}")
    print(f"not published: {len(refused)} other entr{'y' if len(refused) == 1 else 'ies'}")
    print("redactions: " + (", ".join(f"{k}={v}" for k, v in sorted(stats.items())) or "none"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
