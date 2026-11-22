"""Expandable records: a workbook sheet customers add rows to, written as a native Excel table.

What is proved here, without Excel: the grammar and its refusals; that structured references are the only
way any formula reads a records sheet; that the file holds a valid Excel table whose calculated columns,
validation and conditional formatting cover exactly its rows; that every value is computed by the formula
engine through the exact A1 translation of each reference; and that a row added the way Excel adds one
(the table's range grows and its calculated columns are filled into the new row) is taken in by every
dependent figure when the workbook is recalculated, where a fixed range is not. What Excel itself does when
a row is typed under a table is Excel's: it is not exercised here.
"""
from __future__ import annotations

import copy
import io
import re
import zipfile
from datetime import date

import pytest

openpyxl = pytest.importorskip("openpyxl")
pytest.importorskip("xlsxwriter")

from kalillac_files import editing, generate, records, spec, xlsx_design  # noqa: E402
from kalillac_files.formulas import is_safe_formula  # noqa: E402
from kalillac_files.spec import SpecError  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")  # openpyxl cannot read x14 extensions.

M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def deals_workbook(rows=None):
    """A small pipeline: a records sheet of deals with two calculated columns, a fixed summary that reads it
    through structured references, and a dashboard."""
    rows = rows or [["D-1", "Ana", "Won", 100, "2027-07-14", None, None],
                    ["D-2", "Ben", "Open", 200, "2027-08-02", None, None],
                    ["D-3", "Ana", "Open", 300, "2027-08-20", None, None]]
    return {"title": "Deals", "sheets": [
        {"name": "Dashboard", "kind": "dashboard", "title": "Deals",
         "metrics": [{"label": "Won", "formula": '=SUMIF(Deals[Stage],"Won",Deals[Value])', "format": "currency"},
                     {"label": "Deals", "formula": "=ROWS(Deals[Deal])", "format": "integer"}],
         "charts": [{"kind": "column", "sheet": "Owners", "category": "Owner", "series": ["Value"]}]},
        {"name": "Deals", "records": True,
         "columns": [{"header": "Deal", "format": "text"}, {"header": "Owner", "format": "text", "role": "input"},
                     {"header": "Stage", "format": "text", "role": "input"},
                     {"header": "Value", "format": "currency", "role": "input"},
                     {"header": "Close", "format": "date", "role": "input"},
                     {"header": "Weighted", "format": "currency",
                      "formula": '=[@Value]*IF([@Stage]="Won",1,Settings!$B$2)'},
                     {"header": "Close month", "format": "date", "formula": "=DATE(YEAR([@Close]),MONTH([@Close]),1)"}],
         "rows": rows,
         "validation": [{"column": "Stage", "list": ["Open", "Won", "Lost"]}, {"column": "Value", "min": 0}],
         "conditional": [{"column": "Value", "rule": "data_bar"}]},
        {"name": "Owners", "total_row": True,
         "columns": [{"header": "Owner", "format": "text"}, {"header": "Value", "format": "currency"},
                     {"header": "Weighted", "format": "currency"}],
         "rows": [["Ana", {"formula": "=SUMIF(Deals[Owner],A2,Deals[Value])"},
                   {"formula": "=SUMIF(Deals[Owner],A2,Deals[Weighted])"}],
                  ["Ben", {"formula": "=SUMIF(Deals[Owner],A3,Deals[Value])"},
                   {"formula": "=SUMIF(Deals[Owner],A3,Deals[Weighted])"}],
                  ["Total", {"formula": "=SUM(B2:B3)"}, {"formula": "=SUM(C2:C3)"}]]},
        {"name": "Settings", "columns": [{"header": "Setting", "format": "text"},
                                         {"header": "Value", "format": "percent", "role": "input"}],
         "rows": [["Open deal probability", 0.5]]}]}


def refused(raw):
    try:
        spec.validate_workbook(copy.deepcopy(raw))
    except SpecError as error:
        return error.code
    return None


def changed(edit):
    raw = deals_workbook()
    edit(raw)
    return raw


def sheet_of(raw, name):
    return next(sheet for sheet in raw["sheets"] if sheet["name"] == name)


# --- the grammar ------------------------------------------------------------------------------------------------


def test_a_records_sheet_is_validated_with_its_calculated_columns():
    workbook = spec.validate_workbook(deals_workbook())
    deals = workbook.sheets[1]
    assert deals.records and [c.formula for c in deals.columns][5:] == [
        '=[@Value]*IF([@Stage]="Won",1,Settings!$B$2)', "=DATE(YEAR([@Close]),MONTH([@Close]),1)"]
    assert not workbook.sheets[2].records and refused(deals_workbook()) is None


@pytest.mark.parametrize("edit", [
    lambda w: sheet_of(w, "Deals").update(records="yes"),                       # A flag, strictly.
    lambda w: sheet_of(w, "Deals").update(total_row=True),                      # Totals live in a summary.
    lambda w: sheet_of(w, "Deals").update(rows=[]),                             # An Excel table holds a row.
    lambda w: sheet_of(w, "Deals").update(charts=[{"kind": "column", "category": "Deal", "series": ["Value"]}]),
    lambda w: w["sheets"][0]["charts"].append({"kind": "column", "sheet": "Deals", "category": "Deal",
                                               "series": ["Value"]}),     # A chart's ranges are fixed.
    lambda w: sheet_of(w, "Deals")["rows"][0].__setitem__(5, 7),             # A calculated column's cells are empty.
    lambda w: sheet_of(w, "Deals")["rows"][0].__setitem__(3, {"formula": "=1+1"}),   # Data only in the rows.
    lambda w: sheet_of(w, "Deals")["columns"][5].update(role="input"),
    lambda w: sheet_of(w, "Deals")["columns"][0].update(header="owner"),        # Unique, ignoring case.
    lambda w: sheet_of(w, "Deals")["columns"][1].update(header="Owner ($)"),    # Plain names only.
    lambda w: sheet_of(w, "Settings")["columns"][1].update(formula="=1"),        # Column formulas: records only.
], ids=["flag", "total_row", "no_rows", "own_chart", "dashboard_chart", "calculated_cell", "row_formula",
        "input_formula_column", "duplicate_header", "header_character", "formula_off_records"])
def test_the_rules_of_a_records_sheet_are_enforced(edit):
    assert refused(changed(edit)) == "invalid_records"


@pytest.mark.parametrize("name", ["Q1", "AB12", "R", "R1C1", "SUM", "Log", "TRUE", "Deal_Book_2027_Q3_Very_Long_Name_X"])
def test_a_records_sheet_name_must_be_a_valid_table_name(name):
    raw = deals_workbook()
    sheet_of(raw, "Deals")["name"] = name
    assert refused(raw) in ("invalid_records", "invalid_sheet_name")


@pytest.mark.parametrize("formula", [
    "=SUM(Deals!D2:D4)",                     # A fixed range on a records sheet: the defect itself.
    "=Deals!D2",
    "=SUM('Deals'!$D$2:$D$4)",
    "=SUM(Nope[Value])",                     # No such table.
    "=SUM(Deals[Nope])",                     # No such column.
    "=[@Value]",                             # This row: only in the table's own column formula.
    "=SUM(Deals[@Value])",
])
def test_a_formula_reads_a_records_sheet_only_through_its_columns(formula):
    raw = deals_workbook()
    sheet_of(raw, "Owners")["rows"][0][1] = {"formula": formula}
    assert refused(raw) == "invalid_records_reference"
    raw = deals_workbook()
    raw["sheets"][0]["metrics"][0]["formula"] = formula
    assert refused(raw) == "invalid_records_reference"


@pytest.mark.parametrize("formula", ["=D2*2", "=Deals!D2*2", "=[@Nope]*2", "=Owners[Value]"])
def test_a_calculated_column_reads_its_own_row_by_name(formula):
    raw = deals_workbook()
    sheet_of(raw, "Deals")["columns"][5]["formula"] = formula
    assert refused(raw) == "invalid_records_reference"


@pytest.mark.parametrize("text, safe", [
    ("=SUM(Deals[Value])", True), ("=SUM(Deals[[Value]])", True), ("=[@Value]*2", True),
    ("=[@[Close month]]", True), ("=Deals[[#This Row],[Value]]", True), ("=SUM(Deals[[#Data],[Value]])", True),
    ("=SUM(Deals[#All])", False), ("=SUM(Deals[[#Headers],[Value]])", False), ("=SUM(Deals[[Value]:[Close]])", False),
    ("=[book.xlsx]Sheet1!A1", False), ("=SUM([1]Sheet1!A1:A3)", False), ('=SUM(Deals["x"])', False),
    ("=INDIRECT(Deals[Value])", False),
])
def test_only_the_listed_structured_forms_pass_the_formula_check(text, safe):
    assert is_safe_formula(text) is safe


# --- translation ----------------------------------------------------------------------------------------------


def test_a_structured_reference_means_exactly_the_rows_the_table_holds():
    tables = records.tables_of(spec.validate_workbook(deals_workbook()))
    assert records.to_a1('=SUMIF(Deals[Stage],"Won",Deals[Value])', tables, "Owners") == \
        "=SUMIF('Deals'!$C$2:$C$4,\"Won\",'Deals'!$D$2:$D$4)"
    assert records.to_a1("=[@Value]*2", tables, "Deals", 3) == "=D3*2"
    assert records.to_a1("=SUM(Deals[Value])", tables, "Deals", 3) == "=SUM($D$2:$D$4)"   # Own sheet: unqualified.
    assert records.to_a1('="Deals[Value]"&1', tables, "Owners") == '="Deals[Value]"&1'     # Text stays text.
    assert records.to_file("=[@[Close month]]+[@Value]", tables, "Deals", 2) == \
        "=Deals[[#This Row],[Close month]]+Deals[[#This Row],[Value]]"
    assert records.to_file("=SUM(deals[value])", tables, "Owners") == "=SUM(Deals[Value])"   # Names as written.
    with pytest.raises(records.RecordsError):
        records.to_a1("=[@Value]", tables, "Deals", 9)                        # Outside the table's rows.


# --- the file -------------------------------------------------------------------------------------------------


def parts(data):
    archive = zipfile.ZipFile(io.BytesIO(data))
    return archive, {name: archive.read(name).decode("utf-8") for name in archive.namelist()
                     if name.endswith(".xml")}


def test_the_records_sheet_is_an_unstyled_excel_table_with_its_calculated_columns():
    data = generate(deals_workbook(), "xlsx").data
    _archive, xml = parts(data)
    (table,) = [text for name, text in xml.items() if name.startswith("xl/tables/")]
    assert 'name="Deals" displayName="Deals" ref="A1:G4"' in table and '<autoFilter ref="A1:G4"/>' in table
    assert re.findall(r'tableColumn id="\d+" name="([^"]+)"', table) == ["Deal", "Owner", "Stage", "Value", "Close",
                                                                        "Weighted", "Close month"]
    assert re.findall(r"<calculatedColumnFormula>([^<]+)", table) == [
        'Deals[[#This Row],[Value]]*IF(Deals[[#This Row],[Stage]]="Won",1,Settings!$B$2)',
        "DATE(YEAR(Deals[[#This Row],[Close]]),MONTH(Deals[[#This Row],[Close]]),1)"]
    assert "<tableStyleInfo " in table and 'name="' not in table.split("<tableStyleInfo")[1]   # No table style.
    book = openpyxl.load_workbook(io.BytesIO(data))
    deals = book["Deals"]
    for r in (2, 3, 4):                                       # Every row holds the column's formula, as stored.
        assert deals[f"F{r}"].value == '=Deals[[#This Row],[Value]]*IF(Deals[[#This Row],[Stage]]="Won",1,Settings!$B$2)'
    assert deals.auto_filter.ref is None                      # The table's filter, not a second one.
    assert [str(v.sqref) for v in deals.data_validations.dataValidation] == ["C2:C4", "D2:D4"]   # Exactly its rows.
    assert book["Owners"]["B2"].value == "=SUMIF(Deals[Owner],A2,Deals[Value])"
    header = deals["A1"]
    assert header.font.bold and header.fill.fgColor.rgb.endswith("0B1737")          # The workbook's own header.


def test_a_formula_reading_a_table_on_another_sheet_keeps_the_cross_sheet_colour():
    """Formulas that read another sheet are green by the workbook's convention, structured references too."""
    book = openpyxl.load_workbook(io.BytesIO(generate(deals_workbook(), "xlsx").data))
    assert book["Owners"]["B2"].font.color.rgb.endswith(xlsx_design.LINK_FONT[1:])    # Reads Deals.
    assert book["Owners"]["B4"].font.color.rgb.endswith(xlsx_design.INK[1:])         # Its own rows.
    assert book["Deals"]["G2"].font.color.rgb.endswith(xlsx_design.INK[1:])          # Its own row.
    assert book["Deals"]["F2"].font.color.rgb.endswith(xlsx_design.LINK_FONT[1:])    # Reads Settings.


def test_every_value_is_computed_through_the_exact_translation():
    data = generate(deals_workbook(), "xlsx").data
    values = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    assert [values["Deals"][f"F{r}"].value for r in (2, 3, 4)] == [100, 100, 150]
    assert values["Deals"]["G3"].value.date() == date(2027, 8, 1)
    assert (values["Owners"]["B2"].value, values["Owners"]["C2"].value, values["Owners"]["C4"].value) == (400, 250, 350)
    assert (values["Dashboard"]["B6"].value, values["Dashboard"]["E6"].value) == (100, 3)


def test_validation_on_a_fixed_sheet_stops_at_its_last_row():
    raw = deals_workbook()
    sheet_of(raw, "Settings")["validation"] = [{"column": "Value", "min": 0, "max": 1}]
    book = openpyxl.load_workbook(io.BytesIO(generate(raw, "xlsx").data))
    assert [str(v.sqref) for v in book["Settings"].data_validations.dataValidation] == ["B2"]


# --- a row added the way Excel adds one --------------------------------------------------------------------------


def add_row(data, sheet_name, values):
    """Type a row directly under the sheet's table as Excel records it (the table's range grows by a row and
    its calculated columns are filled in), then recalculate with Kalillac's edit engine. Without a table, the
    cells are typed and nothing else happens."""
    book = editing._Book(data)
    _name, part = book.sheet(sheet_name)
    rels = book.relations(part)
    tables = [book.root(rels[element.get(RID)]) for element in book.root(part).iter(M + "tablePart")]
    last = max(row for row, _column in book.index(part))
    changed_cells = []
    if tables:
        first, end = tables[0].get("ref").split(":")
        letters = re.match(r"[A-Z]+", end).group(0)
        tables[0].set("ref", f"{first}:{letters}{last + 1}")
        tables[0].find(M + "autoFilter").set("ref", f"{first}:{letters}{last + 1}")
        book.dirty.add(rels[book.root(part).find(f".//{M}tablePart").get(RID)])
        for index, column in enumerate(tables[0].iter(M + "tableColumn"), start=1):
            if column.find(M + "calculatedColumnFormula") is not None:
                cell = book.cell(part, last + 1, index)
                node = cell.makeelement(M + "f", {})
                node.text = column.findtext(M + "calculatedColumnFormula")
                cell.append(node)
                changed_cells.append((sheet_name.lower(), last + 1, index))
    for index, value in enumerate(values, start=1):
        if value is not None:
            book.write_value(book.cell(part, last + 1, index), value)
    book.dirty.add(part)
    return book.save(changed_cells)


def test_a_row_added_under_the_table_is_taken_in_by_every_dependent_figure():
    data = generate(deals_workbook(), "xlsx").data
    serial = (date(2027, 9, 9) - date(1899, 12, 30)).days
    after = openpyxl.load_workbook(io.BytesIO(add_row(data, "Deals", ["D-4", "Ben", "Won", 1000, serial])),
                                   data_only=True)
    month = (date(2027, 9, 1) - date(1899, 12, 30)).days          # The new row carries no date style here.
    assert after["Deals"]["F5"].value == 1000 and after["Deals"]["G5"].value == month
    assert (after["Owners"]["B3"].value, after["Owners"]["C3"].value, after["Owners"]["B4"].value) == (1200, 1100, 1600)
    assert (after["Dashboard"]["B6"].value, after["Dashboard"]["E6"].value) == (1100, 4)


def test_the_same_row_typed_under_a_fixed_range_is_left_out():
    """The defect the records sheet corrects: a fixed range ends where the rows ended."""
    raw = deals_workbook()
    deals = sheet_of(raw, "Deals")
    deals["records"] = False
    for column in deals["columns"]:
        column.pop("formula", None)
    deals["rows"] = [row[:5] + [{"formula": f"=D{r}*IF(C{r}=\"Won\",1,Settings!$B$2)"}, None]
                     for r, row in enumerate(deals["rows"], start=2)]
    for r, row in enumerate(sheet_of(raw, "Owners")["rows"][:2], start=2):
        row[1] = {"formula": f"=SUMIF(Deals!$B$2:$B$4,A{r},Deals!$D$2:$D$4)"}
        row[2] = {"formula": f"=SUMIF(Deals!$B$2:$B$4,A{r},Deals!$F$2:$F$4)"}
    raw["sheets"][0]["metrics"] = [{"label": "Won", "formula": '=SUMIF(Deals!$C$2:$C$4,"Won",Deals!$D$2:$D$4)',
                                    "format": "currency"}]
    data = generate(raw, "xlsx").data
    after = openpyxl.load_workbook(io.BytesIO(add_row(data, "Deals", ["D-4", "Ben", "Won", 1000])), data_only=True)
    assert (after["Owners"]["B3"].value, after["Dashboard"]["B6"].value) == (200, 100)


# --- Kalillac's own edits -------------------------------------------------------------------------------------


def test_an_edit_in_a_records_table_recalculates_through_its_references():
    data = generate(deals_workbook(), "xlsx").data
    result = editing.edit(data, "deals.xlsx", [{"op": "set_cell", "at": "Deals!C3", "value": "Won"}])
    values = openpyxl.load_workbook(io.BytesIO(result.data), data_only=True)
    assert (values["Deals"]["F3"].value, values["Dashboard"]["B6"].value, values["Owners"]["C3"].value) == (200, 300, 200)


def test_an_edited_formula_is_stored_in_excels_form_and_must_name_a_real_column():
    data = generate(deals_workbook(), "xlsx").data
    result = editing.edit(data, "deals.xlsx", [{"op": "set_cell", "at": "Settings!C2",
                                                "formula": "=SUM(Deals[Value])"}])
    book = openpyxl.load_workbook(io.BytesIO(result.data))
    assert book["Settings"]["C2"].value == "=SUM(Deals[Value])"
    assert openpyxl.load_workbook(io.BytesIO(result.data), data_only=True)["Settings"]["C2"].value == 600
    with pytest.raises(SpecError) as error:
        editing.edit(data, "deals.xlsx", [{"op": "set_cell", "at": "Settings!C2", "formula": "=SUM(Deals[Nope])"}])
    assert error.value.code == "formula_reference_error"


# --- CSV and JSON ---------------------------------------------------------------------------------------------


def test_csv_and_json_carry_the_calculated_column():
    raw = {"title": "Ledger", "sheets": [{"name": "Ledger", "records": True,
                                       "columns": [{"header": "Amount", "format": "number"},
                                                   {"header": "Doubled", "format": "number", "formula": "=[@Amount]*2"},
                                                   {"header": "Share", "format": "percent",
                                                    "formula": "=[@Amount]/SUM(Ledger[Amount])"}],
                                       "rows": [[1, None, None], [3, None, None]]}]}
    text = generate(copy.deepcopy(raw), "csv").data.decode("utf-8-sig").splitlines()
    assert text == ["Amount,Doubled,Share", "1,=A2*2,=A2/SUM($A$2:$A$3)", "3,=A3*2,=A3/SUM($A$2:$A$3)"]
    import json
    rows = json.loads(generate(copy.deepcopy(raw), "json").data)["sheets"][0]["rows"]
    assert rows[0] == {"Amount": 1, "Doubled": {"formula": "=[@Amount]*2"},
                       "Share": {"formula": "=[@Amount]/SUM(Ledger[Amount])"}}


# --- the instructions -----------------------------------------------------------------------------------------


def test_the_instructions_describe_records_sheets_as_the_validator_accepts_them():
    from kalillac_files.assistant import FILE_INSTRUCTIONS, HINTS
    for stated in ('"records":true', '"formula" (its cells null)', "[@Column]", "Name[Column]",
                   "no total_row or chart on it"):
        assert stated in FILE_INSTRUCTIONS, stated
    assert "invalid_records" in HINTS and "invalid_records_reference" in HINTS
    assert refused(deals_workbook()) is None


def test_a_large_records_table_is_evaluated_and_written():
    rows = [[f"D-{i}", "Ana" if i % 2 else "Ben", "Won" if i % 3 == 0 else "Open", 10, "2027-07-01", None, None]
            for i in range(2000)]
    values = openpyxl.load_workbook(io.BytesIO(generate(deals_workbook(rows), "xlsx").data), data_only=True)
    assert values["Dashboard"]["E6"].value == 2000 and values["Dashboard"]["B6"].value == 10 * 667


# --- the corrections after the engineering review (2026-11-22) -------------------------------------------------
# A records header renamed by an edit, a chart cache that held 0 for an empty cell, and a row added in Excel
# that took no number format (its date showed as 46569).


@pytest.mark.parametrize("operation", [
    {"op": "set_cell", "at": "Deals!D1", "value": "Amount"},                 # Value: read by formulas.
    {"op": "replace_text", "find": "Value", "replace": "Amount", "in": "Deals!A1:G1"},
    {"op": "set_cell", "at": "Deals!E1", "value": "Closing"},                # Close: read by a calculated column.
    {"op": "set_cell", "at": "Deals!G1", "value": "owner"},                  # Owner already, ignoring case.
    {"op": "replace_text", "find": "Close month", "replace": "STAGE", "in": "Deals!G1"},
], ids=["set_cell_referenced", "replace_text_referenced", "calculated_reference", "set_cell_duplicate",
        "replace_text_duplicate"])
def test_a_header_edit_that_would_break_a_reference_or_a_name_is_refused(operation):
    data = generate(deals_workbook(), "xlsx").data
    original = bytes(data)
    with pytest.raises(SpecError) as error:
        editing.edit(data, "deals.xlsx", [operation])
    assert error.value.code == "edit_not_allowed" and data == original
    # Refused whole, before any output: a valid operation before it is not applied either.
    with pytest.raises(SpecError):
        editing.edit(data, "deals.xlsx", [{"op": "set_cell", "at": "Deals!D2", "value": 999}, operation])


def test_header_edits_that_keep_every_reference_and_ordinary_edits_are_applied():
    data = generate(deals_workbook(), "xlsx").data
    result = editing.edit(data, "deals.xlsx", [
        {"op": "set_cell", "at": "Deals!G1", "value": "Month of close"},     # Read by no formula.
        {"op": "set_cell", "at": "Deals!D1", "value": "VALUE"},              # Case only: references still hold.
        {"op": "set_cell", "at": "Deals!D3", "value": 500},                  # An ordinary record.
        {"op": "set_cell", "at": "Settings!B2", "value": 0.6}])              # Another sheet.
    archive = zipfile.ZipFile(io.BytesIO(result.data))
    (table,) = [archive.read(n).decode() for n in archive.namelist() if n.startswith("xl/tables/")]
    assert 'name="Month of close"' in table and 'name="VALUE"' in table
    book = openpyxl.load_workbook(io.BytesIO(result.data))
    values = openpyxl.load_workbook(io.BytesIO(result.data), data_only=True)
    assert book["Owners"]["B3"].value == "=SUMIF(Deals[Owner],A3,Deals[Value])"            # Formulas intact,
    assert (values["Owners"]["B3"].value, values["Deals"]["F3"].value, values["Dashboard"]["B6"].value) == \
        (500, 300, 100)                                                                     # values recomputed.


def chart_cache(data, number):
    xml = zipfile.ZipFile(io.BytesIO(data)).read(f"xl/charts/chart{number}.xml").decode()
    series = []
    for ser in re.findall(r"<c:ser>.*?</c:ser>", xml, re.S):
        values = re.search(r"<c:val>.*?</c:val>", ser, re.S).group(0)
        series.append((re.search(r"<c:f>([^<]+)</c:f>", values).group(1),
                       int(re.search(r'<c:ptCount val="(\d+)"', values).group(1)),
                       {int(i): v for i, v in re.findall(r'<c:pt idx="(\d+)"><c:v>([^<]*)</c:v>', values)}))
    return series


def test_a_chart_cache_keeps_recorded_zeros_and_leaves_unrecorded_periods_out():
    raw = {"title": "Spend", "sheets": [
        {"name": "Dashboard", "kind": "dashboard", "title": "Spend",
         "charts": [{"kind": "line", "sheet": "Monthly", "category": "Month", "series": ["Planned", "Actual"]}]},
        {"name": "Monthly", "columns": [{"header": "Month", "format": "date"},
                                        {"header": "Planned", "format": "currency", "role": "input"},
                                        {"header": "Actual", "format": "currency"}],
         "rows": [["2027-03-01", 100, {"formula": "=40+60"}], ["2027-04-01", 100, 0],     # A recorded zero.
                  ["2027-05-01", 100, {"formula": "=B4*0"}],                              # A computed zero.
                  ["2027-06-01", 100, None], ["2027-07-01", 100, None]]}]}                # Not yet reported.
    data = generate(raw, "xlsx").data
    planned, actual = chart_cache(data, 1)
    assert planned == ("Monthly!$B$2:$B$6", 5, {0: "100", 1: "100", 2: "100", 3: "100", 4: "100"})
    assert actual[0] == "Monthly!$C$2:$C$6" and actual[1] == 5                   # The same range, five periods,
    assert actual[2] == {0: "100.0", 1: "0", 2: "0.0"}                           # and points only where recorded.


def test_the_forecast_charts_still_cache_every_point_they_did():
    from quality_benchmark import FORECAST_WORKBOOK
    data = generate(copy.deepcopy(FORECAST_WORKBOOK), "xlsx").data
    archive = zipfile.ZipFile(io.BytesIO(data))
    for name in (n for n in archive.namelist() if n.startswith("xl/charts/chart")):
        number = int(re.search(r"chart(\d+)", name).group(1))
        for _f, count, points in chart_cache(data, number):
            assert count and sorted(points) == list(range(count)), name          # No point lost anywhere.
    assert not any("externalLink" in n for n in archive.namelist())


def test_each_table_column_carries_its_cells_format_for_rows_excel_adds():
    data = generate(deals_workbook(), "xlsx").data
    archive = zipfile.ZipFile(io.BytesIO(data))
    (table_name,) = [n for n in archive.namelist() if n.startswith("xl/tables/")]
    table = archive.read(table_name).decode()
    styles = archive.read("xl/styles.xml").decode()
    dxfs = re.findall(r"<dxf>(.*?)</dxf>", re.search(r"<dxfs[^>]*>(.*?)</dxfs>", styles, re.S).group(1), re.S)
    columns = dict(re.findall(r'<tableColumn id="\d+" name="([^"]+)" dataDxfId="(\d+)"', table))
    assert list(columns) == ["Deal", "Owner", "Stage", "Value", "Close", "Weighted", "Close month"]

    def dxf(column):
        return dxfs[int(columns[column])]
    for column in ("Close", "Close month"):                                    # A date, never a serial number.
        assert 'formatCode="d mmm yyyy"' in dxf(column), column
    assert "FFF7DB" in dxf("Value") and "0047B3" in dxf("Value")             # Input fill, typed-number blue.
    assert "FFF7DB" in dxf("Owner")                                            # A text input keeps the fill.
    assert "0B7A44" in dxf("Weighted") and "FFF7DB" not in dxf("Weighted")   # Reads Settings: green.
