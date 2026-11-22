"""The spreadsheet formulas a generated workbook may contain.

A formula is data the customer's spreadsheet program will evaluate, so only a
closed set is accepted:

  * it starts with "=" and is at most MAX_FORMULA characters;
  * outside string literals, only cell references, numbers, the listed
    operators and separators, and sheet references ('Sheet name'!A1) appear;
  * every function name is in FUNCTIONS: arithmetic, statistics, logic, text,
    date, lookup and finance functions that read cells of this workbook only;
  * it is well formed (formula_engine.check_syntax): no missing operand or
    parenthesis, no stray token, every reference a real cell (never row 0 or
    beyond the sheet) and every function called with an argument count it
    accepts. A well-formed formula whose result is an error (#DIV/0!) is valid.

Structured references to a records table are the one bracketed syntax accepted,
in the few forms records.py lists (Name[Column], [@Column] and the forms Excel
stores); the workbook check then requires the table and column to exist.

That excludes everything that reaches outside the workbook or runs something:
external workbook references ("[book.xlsx]"), DDE ("=cmd|..."), any other
structured or array syntax, and functions such as WEBSERVICE, HYPERLINK, RTD,
CALL, INDIRECT and FILTERXML.
"""
import re

MAX_FORMULA = 500

FUNCTIONS = frozenset({
    # arithmetic and statistics
    "SUM", "SUMIF", "SUMIFS", "SUMPRODUCT", "AVERAGE", "AVERAGEIF", "AVERAGEIFS", "MIN", "MAX", "COUNT", "COUNTA",
    "COUNTBLANK", "COUNTIF", "COUNTIFS", "MEDIAN", "MODE", "STDEV", "VAR", "ABS", "ROUND", "ROUNDUP", "ROUNDDOWN",
    "INT", "TRUNC", "MOD", "POWER", "SQRT", "EXP", "LN", "LOG", "LOG10", "PRODUCT", "QUOTIENT", "CEILING", "FLOOR",
    "LARGE", "SMALL", "RANK", "PERCENTILE",
    # logic
    "IF", "IFS", "IFERROR", "IFNA", "AND", "OR", "NOT", "XOR", "TRUE", "FALSE", "ISBLANK", "ISNUMBER", "ISTEXT",
    "ISERROR", "NA",
    # text
    "CONCATENATE", "CONCAT", "TEXT", "LEFT", "RIGHT", "MID", "LEN", "TRIM", "UPPER", "LOWER", "PROPER", "VALUE",
    "SUBSTITUTE", "FIND", "SEARCH", "REPT",
    # dates
    "DATE", "YEAR", "MONTH", "DAY", "TODAY", "NOW", "EDATE", "EOMONTH", "DATEDIF", "WEEKDAY", "DAYS", "NETWORKDAYS",
    # lookup within the workbook
    "VLOOKUP", "HLOOKUP", "XLOOKUP", "INDEX", "MATCH", "CHOOSE", "ROW", "COLUMN", "ROWS", "COLUMNS",
    # finance
    "PMT", "IPMT", "PPMT", "PV", "FV", "NPV", "IRR", "RATE", "NPER", "SLN",
})

_STRING = re.compile(r'"(?:[^"]|"")*"')
_SHEET = re.compile(r"'(?:[^'\[\]:*?/\\]|''){1,31}'!")
_ALLOWED = re.compile(r"[A-Za-z0-9_.$:,()+\-*/^&=<>% !]*")
_NAME_CALL = re.compile(r"([A-Za-z_][A-Za-z0-9_.]*)\(")  # Excel allows no space before the parenthesis.
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_REFERENCE = re.compile(r"\$?[A-Za-z]{1,3}\$?[0-9]{1,7}|\$?[A-Za-z]{1,3}|[A-Za-z_][A-Za-z0-9_]{0,30}!")


def is_safe_formula(text):
    """Whether text is a formula from the closed set described above."""
    if type(text) is not str or not 2 <= len(text) <= MAX_FORMULA or not text.startswith("="):
        return False
    if "[" in text:
        from .records import placeholders
        text = placeholders(text)   # Each supported structured reference reads as a cell for the checks below.
    body = text[1:]
    if body.count('"') % 2:
        return False
    body = _STRING.sub(" ", body)          # String literals may hold any text.
    body = _SHEET.sub(" ", body)           # Quoted sheet references.
    if '"' in body or "'" in body or _ALLOWED.fullmatch(body) is None:
        return False
    if body.count("(") != body.count(")"):
        return False
    calls = {name.upper() for name in _NAME_CALL.findall(body)}
    if not calls <= FUNCTIONS:
        return False
    # Every remaining word must be a function just checked, a cell or column
    # reference, an unquoted sheet name before "!", or TRUE / FALSE.
    remainder = _NAME_CALL.sub("(", body)
    for match in _NAME.finditer(remainder):
        word = match.group(0)
        if word.upper() in ("TRUE", "FALSE"):
            continue
        sheet = remainder[match.end():match.end() + 1] == "!"
        if sheet:
            if _REFERENCE.fullmatch(word + "!") is None:
                return False
            continue
        if _REFERENCE.fullmatch(word) is None:
            return False
        # A bare column ("A", "SUM") is only a reference as one end of a column range ("A:A").
        if word.isalpha():
            before = remainder[:match.start()].rstrip("$")[-1:]
            after = remainder[match.end():match.end() + 2]
            if before != ":" and after[:1] != ":" and re.match(r"\$[0-9]", after) is None:
                return False
    from .formula_engine import FormulaSyntaxError, check_syntax
    try:
        check_syntax(text)
    except FormulaSyntaxError:
        return False
    return True
