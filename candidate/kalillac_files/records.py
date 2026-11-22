"""Expandable records: a sheet customers add rows to, written as a native Excel table.

A workbook sheet marked "records" (a pipeline, an invoice log, a register) is written as an Excel table
(a ListObject) named after the sheet, without a table style (it keeps the workbook's own formatting). Its
rows hold data only. A column may carry one formula, the table's calculated column: Excel writes it into
every row the table holds and copies it into each row a customer adds. Everything that reads the records,
on any sheet, does so through structured references:

    Name[Column]          the column's data rows, however many the table holds
    [@Column]             this row's value; only in the table's own calculated columns

Excel grows a table when a row is typed directly below it (or inserted inside it), so a structured
reference takes in every row the table holds when Excel calculates. A fixed range (Pipeline!$E$2:$E$31)
would not: it ends where the rows ended when the file was made. A1 references to a records sheet are
therefore refused, and so is a chart drawn from one (a chart's series are fixed ranges): a chart reads a
summary built with structured references instead.

Kalillac evaluates these formulas itself, for the cached values and the refusals, by translating each
structured reference to the exact A1 range or cell it means for the rows the file is written with. The
formula engine only ever sees A1 references, so its guarantees are unchanged. The file keeps the
structured references, in the form Excel stores: Name[Column], and Name[[#This Row],[Column]] for
[@Column] (the "@" form is what Excel shows, not what it stores).

The supported forms are deliberately few, and a column name may hold letters, digits, spaces and
underscores only, so no reference ever needs Excel's escape characters.
"""
import re

from .formula_engine import _REF
from .formulas import FUNCTIONS

# A table name: what Excel accepts, without anything that could read as a cell, a row or column, or a
# function. A records sheet's name is its table's name, so it is held to the same rule.
TABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,30}")
_LOOKS_LIKE_CELL = re.compile(r"[A-Za-z]{1,3}[0-9]{1,7}")
_LOOKS_LIKE_R1C1 = re.compile(r"[RrCc][0-9]*([RrCc][0-9]*)?")
# A column name in a records table: letters (of any script), digits, underscores and single inner spaces.
COLUMN_NAME = re.compile(r"\w+(?: \w+)*")

_NAME = r"[A-Za-z_][A-Za-z0-9_.]*"
_ITEM = r"[^\[\]#'@\"]+"
_FORMS = (
    (re.compile(rf"(?P<table>{_NAME})\[(?P<column>{_ITEM})\]"), "column"),
    (re.compile(rf"(?P<table>{_NAME})\[\[(?P<column>{_ITEM})\]\]"), "column"),
    (re.compile(rf"(?P<table>{_NAME})\[\[#Data\],\[(?P<column>{_ITEM})\]\]", re.IGNORECASE), "column"),
    (re.compile(rf"(?P<table>{_NAME})\[\[#This Row\],\[(?P<column>{_ITEM})\]\]", re.IGNORECASE), "row"),
    (re.compile(rf"(?P<table>{_NAME})?\[@(?P<column>{_ITEM})\]"), "row"),
    (re.compile(rf"(?P<table>{_NAME})?\[@\[(?P<column>{_ITEM})\]\]"), "row"),
)


class RecordsError(ValueError):
    """A structured reference that is not one of the supported forms, or names no table or column."""


def valid_table_name(name):
    return (TABLE_NAME.fullmatch(name) is not None and _LOOKS_LIKE_CELL.fullmatch(name) is None
            and _LOOKS_LIKE_R1C1.fullmatch(name) is None and name.upper() not in FUNCTIONS
            and name.upper() not in ("TRUE", "FALSE"))


def valid_column_name(name):
    return COLUMN_NAME.fullmatch(name) is not None


class Table:
    """A records table: its name, sheet, column names, data rows (1-based, inclusive) and first column."""

    def __init__(self, name, sheet, columns, first_row, last_row, first_column=1):
        self.name, self.sheet = name, sheet
        self.columns = list(columns)
        self.index = {column.lower(): position for position, column in enumerate(self.columns)}
        self.first_row, self.last_row, self.first_column = first_row, last_row, first_column

    def column(self, name):
        position = self.index.get(name.lower())
        if position is None:
            raise RecordsError("unknown_column")
        return position

    def letters(self, name):
        return _letters(self.first_column + self.column(name))


def _letters(number):
    text = ""
    while number:
        number, rest = divmod(number - 1, 26)
        text = chr(65 + rest) + text
    return text


def _structured(text):
    """(kind, table name or None, column) for a supported structured reference, else None."""
    for pattern, kind in _FORMS:
        found = pattern.fullmatch(text)
        if found:
            column = found.group("column")
            if column != column.strip():
                return None
            return kind, found.group("table"), column
    return None


def _tokens(formula):
    from openpyxl.formula.tokenizer import Tokenizer
    try:
        return Tokenizer(formula)
    except Exception:
        raise RecordsError("syntax") from None


def has_structured(formula):
    return "[" in formula


def references(formula):
    """Every structured reference of a formula, as (kind, table or None, column). Raises RecordsError for
    a bracketed operand of any other form."""
    found = []
    if not has_structured(formula):
        return found
    for item in _tokens(formula).items:
        if item.type == "OPERAND" and item.subtype == "RANGE" and "[" in item.value:
            parsed = _structured(item.value)
            if parsed is None:
                raise RecordsError("unsupported")
            found.append(parsed)
    return found


def _rewrite(formula, replace):
    if not has_structured(formula):
        return formula
    tokenizer = _tokens(formula)
    for item in tokenizer.items:
        if item.type == "OPERAND" and item.subtype == "RANGE" and "[" in item.value:
            parsed = _structured(item.value)
            if parsed is None:
                raise RecordsError("unsupported")
            item.value = replace(*parsed)
    return tokenizer.render()


def placeholders(formula):
    """The formula with each supported structured reference replaced by A1, for the syntax checks of
    formulas.is_safe_formula; unchanged when it holds none, or one of an unsupported form (which those
    checks then refuse)."""
    try:
        return _rewrite(formula, lambda kind, table, column: "A1")
    except RecordsError:
        return formula


def _find(tables, kind, table_name, column, own_sheet, row):
    if table_name is None:
        table = next((t for t in tables.values() if t.sheet.lower() == (own_sheet or "").lower()), None)
    else:
        table = tables.get(table_name.lower())
    if table is None:
        raise RecordsError("unknown_table")
    table.column(column)
    if kind == "row":
        # This row: only within the table's own rows, on its own sheet.
        if own_sheet is None or own_sheet.lower() != table.sheet.lower() or row is None \
                or not table.first_row <= row <= table.last_row:
            raise RecordsError("row_outside_table")
    return table


def to_a1(formula, tables, own_sheet, row=None):
    """The formula with every structured reference replaced by the A1 range or cell it means for the rows
    the tables hold now: what the formula engine evaluates. References to the formula's own sheet are
    written without a sheet name."""
    def replace(kind, table_name, column):
        table = _find(tables, kind, table_name, column, own_sheet, row)
        letters = table.letters(column)
        if kind == "row":
            return f"{letters}{row}"
        area = f"${letters}${table.first_row}:${letters}${table.last_row}"
        if own_sheet is not None and table.sheet.lower() == own_sheet.lower():
            return area
        return "'" + table.sheet.replace("'", "''") + "'!" + area
    return _rewrite(formula, replace)


def to_file(formula, tables, own_sheet, row=None):
    """The formula as the file stores it: each structured reference in Excel's stored form, with the
    table's and column's names exactly as written."""
    def replace(kind, table_name, column):
        table = _find(tables, kind, table_name, column, own_sheet, row)
        name = table.columns[table.column(column)]
        if kind == "row":
            return f"{table.name}[[#This Row],[{name}]]"
        return f"{table.name}[{name}]"
    return _rewrite(formula, replace)


def a1_sheets(formula, own_sheet):
    """The sheets the A1 references of a formula read (its own sheet for unqualified references)."""
    if not formula.startswith("="):
        return set()
    sheets = set()
    for item in _tokens(formula).items:
        if item.type == "OPERAND" and item.subtype == "RANGE" and "[" not in item.value:
            found = _REF.match(item.value)
            if found is None:
                continue
            name = found.group("sheet")
            if name is None:
                sheets.add(own_sheet.lower())
            else:
                sheets.add((name[1:-1].replace("''", "'") if name.startswith("'") else name).lower())
    return sheets


def tables_of(workbook):
    """The records tables of a validated workbook specification, by lower-case name."""
    tables = {}
    for sheet in workbook.sheets:
        if sheet.kind == "table" and sheet.records:
            tables[sheet.name.lower()] = Table(sheet.name, sheet.name, [c.header for c in sheet.columns], 2,
                                               len(sheet.rows) + 1)
    return tables
