"""Presentations: the deck specification, and the designed PPTX read back from the file.

Every check reads what PowerPoint would read: the slides, shapes, tables and charts in the
generated package, measured again with the Calibri-compatible metrics. Nothing touches the
application or the network. Rendering through Microsoft PowerPoint is a development check
(docs/FILE_GENERATION.md), not part of this suite.
"""
from __future__ import annotations

import copy
import io
import itertools
import re
import time
import zipfile

import pytest

pptx = pytest.importorskip("pptx")
pytest.importorskip("typst")

from pptx.util import Emu  # noqa: E402

from kalillac_files import generate  # noqa: E402
from kalillac_files import pptx_design as design  # noqa: E402
from kalillac_files.deck import MAX_SLIDES, validate_deck  # noqa: E402
from kalillac_files.spec import SpecError  # noqa: E402
from kalillac_files.editing import _text_height  # noqa: E402
from quality_benchmark import EXECUTIVE_DECK, UNDERSTANDING_AI_DECK  # noqa: E402

PROSE = ("Operating margins improved across every region as procurement savings offset higher freight costs, "
         "while the wholesale channel continued to expand faster than retail and subscriptions combined. ") * 20
FOOTER = ("Footer title", "Slide number", "Footer rule")


def words(limit):
    """Ordinary English, as long as possible within limit characters, ending on a whole word."""
    text = PROSE[:limit]
    if PROSE[limit] != " ":
        text = text[:text.rfind(" ")]
    return text.strip().rstrip(",.")


def deck_of(*slides, **options):
    return {"title": options.pop("title", "Quarterly review"), "slides": list(slides), **options}


def presentation(raw):
    return pptx.Presentation(io.BytesIO(generate(copy.deepcopy(raw), "pptx").data))


def inches(value):
    return Emu(value).inches


def refused(raw):
    with pytest.raises(SpecError) as error:
        generate(copy.deepcopy(raw), "pptx")
    return error.value.code


@pytest.fixture(scope="module")
def benchmark():
    data = generate(copy.deepcopy(EXECUTIVE_DECK), "pptx").data
    return data, pptx.Presentation(io.BytesIO(data))


# --- the specification ---------------------------------------------------------------------


def test_the_benchmark_deck_validates_with_every_layout():
    deck = validate_deck(copy.deepcopy(EXECUTIVE_DECK))
    assert len(deck.slides) == 14
    assert {slide.layout for slide in deck.slides} == {"title", "statement", "section", "metrics", "chart", "points",
                                                       "two_columns", "table", "timeline", "quote", "closing"}


@pytest.mark.parametrize("slide, code", [
    ({"layout": "hero", "title": "T"}, "invalid_slide"),
    ({"title": "T"}, "invalid_slide"),
    ({"layout": "points", "title": "T", "points": []}, "invalid_slide"),
    ({"layout": "points", "title": "T", "points": ["a"] * 7}, "invalid_slide"),
    ({"layout": "points", "title": "T", "points": ["a"], "colour": "red"}, "invalid_structure"),
    ({"layout": "points", "title": "T", "points": ["a" * 161]}, "invalid_slide"),
    ({"layout": "points", "title": "T", "points": ["two\nlines"]}, "invalid_slide"),
    ({"layout": "points", "title": "x" * 111, "points": ["a"]}, "invalid_slide"),
    ({"layout": "title", "title": "x" * 101}, "invalid_slide"),
    ({"layout": "metrics", "title": "T", "metrics": [{"label": "A", "value": "1"}]}, "invalid_slide"),
    ({"layout": "metrics", "title": "T", "metrics": [{"label": "A", "value": "1"}] * 5}, "invalid_slide"),
    ({"layout": "metrics", "title": "T", "metrics": [{"label": "A", "value": "1", "trend": "sideways"}] * 2},
     "invalid_slide"),
    ({"layout": "metrics", "title": "T", "metrics": [{"label": "A", "value": "123456789012345"}] * 2},
     "invalid_slide"),
    ({"layout": "table", "title": "T", "header": ["Only"], "rows": [["1"]]}, "invalid_slide"),
    ({"layout": "table", "title": "T", "header": ["A", "B"], "rows": [["1"]]}, "invalid_slide"),
    ({"layout": "table", "title": "T", "header": ["A", "B"], "rows": [["1", "2"]] * 9}, "invalid_slide"),
    ({"layout": "table", "title": "T", "header": ["A", "B"], "rows": [["1", "2"]], "total_row": "yes"},
     "invalid_slide"),
    ({"layout": "timeline", "title": "T", "steps": [{"title": "a"}] * 2}, "invalid_slide"),
    ({"layout": "timeline", "title": "T", "steps": [{"title": "a"}] * 7}, "invalid_slide"),
    ({"layout": "chart", "title": "T", "chart": "column"}, "invalid_chart"),
    ({"layout": "chart", "title": "T", "chart": {"kind": "radar", "categories": ["a"],
                                                 "series": [{"name": "s", "values": [1]}]}}, "invalid_chart"),
    ({"layout": "two_columns", "title": "T", "left": {"heading": "L", "points": ["a"]}}, "invalid_structure"),
    ({"layout": "statement", "text": "x" * 161}, "invalid_slide"),
    ({"layout": "quote", "quote": "Q", "notes": 3}, "invalid_slide"),
    # Diagrams: exactly one of flow and cycle, rows of 2-4 boxes, loops of 3-5 steps and six boxes at most.
    ({"layout": "diagram", "title": "T"}, "invalid_slide"),
    ({"layout": "diagram", "title": "T", "flow": [{"steps": [{"label": "a"}] * 2}],
      "cycle": {"steps": [{"label": "a"}] * 3}}, "invalid_slide"),
    ({"layout": "diagram", "title": "T", "flow": []}, "invalid_slide"),
    ({"layout": "diagram", "title": "T", "flow": [{"steps": [{"label": "a"}] * 2}] * 3}, "invalid_slide"),
    ({"layout": "diagram", "title": "T", "flow": [{"steps": [{"label": "a"}]}]}, "invalid_slide"),
    ({"layout": "diagram", "title": "T", "flow": [{"steps": [{"label": "a"}] * 5}]}, "invalid_slide"),
    ({"layout": "diagram", "title": "T", "flow": [{"steps": [{"label": "a" * 29}] * 2}]}, "invalid_slide"),
    ({"layout": "diagram", "title": "T", "flow": [{"steps": [{"label": "a", "detail": "d" * 45}] * 2}]},
     "invalid_slide"),
    ({"layout": "diagram", "title": "T", "flow": [{"steps": [{"label": "a", "emphasis": "yes"}] * 2}]},
     "invalid_slide"),
    ({"layout": "diagram", "title": "T", "flow": [{"steps": [{"label": "a", "icon": "x"}] * 2}]},
     "invalid_structure"),
    ({"layout": "diagram", "title": "T", "flow": [{"steps": [[{"label": "a"}], {"label": "b"}]}]},
     "invalid_slide"),                                             # A box, never a stack of boxes.
    ({"layout": "diagram", "title": "T", "flow": [{"steps": [{"label": "a"}] * 2, "label": "x" * 41}]},
     "invalid_slide"),
    ({"layout": "diagram", "title": "T", "cycle": {"steps": [{"label": "a"}] * 2}}, "invalid_slide"),
    ({"layout": "diagram", "title": "T", "cycle": {"steps": [{"label": "a"}] * 6}}, "invalid_slide"),
    ({"layout": "diagram", "title": "T", "cycle": {"steps": [{"label": "a"}] * 5, "before": {"label": "b"},
                                                   "after": {"label": "c"}}}, "invalid_slide"),
    ({"layout": "diagram", "title": "T", "cycle": {"steps": [{"label": "a"}] * 3, "repeat": "r" * 41}},
     "invalid_slide"),
    ({"layout": "diagram", "title": "T", "cycle": {"steps": [{"label": "a"}] * 3}, "caption": "c" * 161},
     "invalid_slide"),
    # Comparisons: two named sides, 2-4 rows, every row with its aspect or none.
    ({"layout": "compare", "title": "T", "left": "A", "right": "B", "rows": [{"left": "a", "right": "b"}]},
     "invalid_slide"),
    ({"layout": "compare", "title": "T", "left": "A", "right": "B", "rows": [{"left": "a", "right": "b"}] * 5},
     "invalid_slide"),
    ({"layout": "compare", "title": "T", "left": "A", "right": "B",
      "rows": [{"left": "a", "right": "b", "aspect": "c"}, {"left": "a", "right": "b"}]}, "invalid_slide"),
    ({"layout": "compare", "title": "T", "left": "A" * 33, "right": "B", "rows": [{"left": "a", "right": "b"}] * 2},
     "invalid_slide"),
    ({"layout": "compare", "title": "T", "left": "A", "right": "B", "rows": [{"left": "a" * 81, "right": "b"}] * 2},
     "invalid_slide"),
    ({"layout": "compare", "title": "T", "left": "A", "right": "B", "rows": [{"left": "a"}] * 2},
     "invalid_structure"),
    # A statement's support: two or three short items.
    ({"layout": "statement", "text": "S", "support": [{"title": "a"}]}, "invalid_slide"),
    ({"layout": "statement", "text": "S", "support": [{"title": "a"}] * 4}, "invalid_slide"),
    ({"layout": "statement", "text": "S", "support": [{"title": "a" * 31}] * 2}, "invalid_slide"),
    ({"layout": "statement", "text": "S", "support": [{"title": "a", "text": "t" * 101}] * 2}, "invalid_slide"),
    # An opening's route and a closing's actions: two to four short single lines; a section takes none.
    ({"layout": "title", "title": "T", "points": ["a"]}, "invalid_slide"),
    ({"layout": "title", "title": "T", "points": ["a"] * 5}, "invalid_slide"),
    ({"layout": "title", "title": "T", "points": "a, b"}, "invalid_slide"),
    ({"layout": "closing", "title": "T", "points": ["a" * 49, "b"]}, "invalid_slide"),
    ({"layout": "closing", "title": "T", "points": ["a", "two\nlines"]}, "invalid_slide"),
    ({"layout": "closing", "title": "T", "points": ["a", 2]}, "invalid_slide"),
    ({"layout": "section", "title": "T", "points": ["a", "b"]}, "invalid_structure"),
])
def test_malformed_slides_are_refused_with_a_stable_code(slide, code):
    assert refused(deck_of(slide)) == code


def test_deck_level_refusals():
    assert refused({"title": "T", "slides": []}) == "invalid_slides"
    assert refused({"title": "T", "slides": [{"layout": "statement", "text": "x"}] * (MAX_SLIDES + 1)}) \
        == "invalid_slides"
    assert refused({"title": "", "slides": [{"layout": "statement", "text": "x"}]}) == "invalid_title"
    assert refused(deck_of({"layout": "statement", "text": "x"}, language="english please")) == "invalid_options"
    assert refused({"title": "T", "blocks": []}) == "invalid_structure"


def test_generation_never_changes_the_callers_specification_and_is_deterministic():
    given = copy.deepcopy(EXECUTIVE_DECK)
    first = generate(given, "pptx")
    assert given == EXECUTIVE_DECK
    time.sleep(1.1)                                        # Across a second: nothing records the time of writing.
    assert generate(copy.deepcopy(EXECUTIVE_DECK), "pptx").data == first.data
    assert {item.date_time for item in zipfile.ZipFile(io.BytesIO(first.data)).infolist()} == {(1980, 1, 1, 0, 0, 0)}
    assert first.filename == "northwind-2027-from-one-roastery-to-two.pptx"
    assert first.media_type == "application/vnd.openxmlformats-officedocument.presentationml.presentation"


# --- the package ---------------------------------------------------------------------------


def test_the_deck_is_widescreen_with_one_slide_per_specified_slide(benchmark):
    _, deck = benchmark
    assert (round(inches(deck.slide_width), 3), round(inches(deck.slide_height), 3)) == (13.333, 7.5)
    assert len(deck.slides) == len(EXECUTIVE_DECK["slides"])


def test_the_package_carries_only_this_decks_metadata(benchmark):
    data, deck = benchmark
    package = zipfile.ZipFile(io.BytesIO(data))
    names = package.namelist()
    assert not [name for name in names if "thumbnail" in name or "printerSettings" in name or name.endswith(".bin")]
    assert not [name for name in names if re.search(r"vba|activeX|\.(exe|dll|js)$", name, re.I)]
    for name in names:
        if name.endswith(".rels"):
            assert 'TargetMode="External"' not in package.read(name).decode("utf-8"), name
    core = deck.core_properties
    assert (core.title, core.author, core.language) == (EXECUTIVE_DECK["title"], EXECUTIVE_DECK["author"], "en")
    assert core.comments == "" and core.last_modified_by == EXECUTIVE_DECK["author"]
    assert core.created is None and core.modified is None          # No template dates; the bytes stay deterministic.
    app = package.read("docProps/app.xml").decode("utf-8")
    assert "<Slides>14</Slides>" in app and "Widescreen" in app and "Macintosh" not in app
    everything = b"".join(package.read(name) for name in names if name.endswith(".xml"))
    assert b"python-pptx" not in everything and b"Steve Canny" not in everything


def test_speaker_notes_are_carried_through(benchmark):
    _, deck = benchmark
    assert deck.slides[0].notes_slide.notes_text_frame.text == EXECUTIVE_DECK["slides"][0]["notes"]
    assert not any(slide.has_notes_slide for slide in list(deck.slides)[1:])


def test_every_run_names_calibri_and_its_east_asian_and_complex_script_faces(benchmark):
    data, _ = benchmark
    package = zipfile.ZipFile(io.BytesIO(data))
    slides = [name for name in package.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)]
    for name in slides:
        xml = package.read(name).decode("utf-8")
        assert set(re.findall(r'<a:latin typeface="([^"]+)"', xml)) <= {"Calibri"}, name
        assert set(re.findall(r'<a:ea typeface="([^"]+)"', xml)) <= {"Microsoft YaHei"}, name
        assert set(re.findall(r'<a:cs typeface="([^"]+)"', xml)) <= {"Arial"}, name


# --- the charts ----------------------------------------------------------------------------


def charts(deck):
    return [shape.chart for slide in deck.slides for shape in slide.shapes if shape.has_chart]


def test_charts_are_native_editable_and_carry_their_data(benchmark):
    data, deck = benchmark
    found = charts(deck)
    assert [chart.chart_type for chart in found] == [
        pptx.enum.chart.XL_CHART_TYPE.COLUMN_CLUSTERED, pptx.enum.chart.XL_CHART_TYPE.DOUGHNUT,
        pptx.enum.chart.XL_CHART_TYPE.LINE_MARKERS]
    revenue = found[0]
    assert [series.name for series in revenue.plots[0].series] == ["2025", "2026"]
    assert list(revenue.plots[0].series[1].values) == [4.05, 4.41, 4.69, 5.25]
    assert list(revenue.plots[0].categories) == ["Q1", "Q2", "Q3", "Q4"]
    package = zipfile.ZipFile(io.BytesIO(data))
    embedded = [name for name in package.namelist() if name.startswith("ppt/embeddings/")]
    assert len(embedded) == 3 and all(name.endswith(".xlsx") for name in embedded)  # Edit Data opens these.


def test_no_chart_repeats_its_series_name_as_a_title(benchmark):
    _, deck = benchmark
    for chart in charts(deck):
        assert not chart.has_title
        assert chart._chartSpace.chart.find(
            "{http://schemas.openxmlformats.org/drawingml/2006/chart}autoTitleDeleted").get("val") == "1"


def test_axis_ticks_are_as_precise_as_their_step_and_labels_as_their_data(benchmark):
    _, deck = benchmark
    revenue, share, capacity = charts(deck)
    assert revenue.value_axis.tick_labels.number_format == '"$"#,##0"M"'           # $6M, not $6.0M.
    assert revenue.plots[0].series[0]._element.xpath(".//c:formatCode")[0].text == '"$"#,##0.0"M"'   # $4.1M.
    assert capacity.value_axis.tick_labels.number_format == '#,##0"%"'
    assert capacity.plots[0].data_labels.number_format == '#,##0"%"'
    assert share.plots[0].data_labels.show_percentage and share.plots[0].data_labels.number_format == "0%"


def test_a_quote_mark_in_an_affix_is_escaped_rather_than_breaking_the_format():
    deck = presentation(deck_of({"layout": "chart", "title": "Height", "chart": {
        "kind": "line", "categories": ["A", "B"], "suffix": '"', "series": [{"name": "Inches", "values": [10, 12]},
                                                                             {"name": "Other", "values": [9, 11]}]}}))
    assert charts(deck)[0].value_axis.tick_labels.number_format == '#,##0\\"'


def test_a_single_series_column_chart_labels_its_bars_instead_of_an_axis():
    deck = presentation(deck_of({"layout": "chart", "title": "Orders by region", "chart": {
        "kind": "column", "categories": ["North", "South", "West"],
        "series": [{"name": "Orders", "values": [40, 55, 31]}]}}))
    chart = charts(deck)[0]
    assert chart.plots[0].has_data_labels and not chart.value_axis.visible and not chart.has_legend


# --- the geometry: read back from the file and measured again -------------------------------


def text_shapes(slide):
    return [shape for shape in slide.shapes if shape.has_text_frame and shape.text_frame.text.strip()]


def box(shape):
    left, top = inches(shape.left), inches(shape.top)
    return left, top, left + inches(shape.width), top + inches(shape.height)


def drawn(connector):
    """A connector's path as drawn, in EMU: its preset's points (a straight line, or an elbow's four with
    x1 = w * adj1 / 100000), flipped and turned about the centre of its box as its transform says."""
    import math
    sp_pr = connector._element.find(qn("p:spPr"))
    xfrm = sp_pr.find(qn("a:xfrm"))
    off, ext = xfrm.find(qn("a:off")), xfrm.find(qn("a:ext"))
    x, y, w, h = int(off.get("x")), int(off.get("y")), int(ext.get("cx")), int(ext.get("cy"))
    geometry = sp_pr.find(qn("a:prstGeom"))
    if geometry.get("prst") == "bentConnector3":
        guide = [g for g in geometry.iter(qn("a:gd")) if g.get("name") == "adj1"]
        x1 = w * (int(guide[0].get("fmla").split()[1]) if guide else 50000) / 100000
        points = [(0, 0), (x1, 0), (x1, h), (w, h)]
    else:
        assert geometry.get("prst") in ("line", "straightConnector1")    # One straight segment.
        points = [(0, 0), (w, h)]
    if xfrm.get("flipH") == "1":
        points = [(w - px, py) for px, py in points]
    if xfrm.get("flipV") == "1":
        points = [(px, h - py) for px, py in points]
    angle = math.radians(int(xfrm.get("rot", "0")) / 60000)     # Clockwise, about the centre of the box.
    cos, sin = round(math.cos(angle), 12), round(math.sin(angle), 12)
    return [(x + w / 2 + (px - w / 2) * cos - (py - h / 2) * sin, y + h / 2 + (px - w / 2) * sin + (py - h / 2) * cos)
            for px, py in points]


def extent(shape):
    """Where a shape is drawn, in inches: a connector's path (a turned elbow reaches outside its own box)."""
    if shape._element.tag != qn("p:cxnSp"):
        return box(shape)
    xs, ys = zip(*drawn(shape))
    return inches(min(xs)), inches(min(ys)), inches(max(xs)), inches(max(ys))


def check_geometry(deck):
    """Everything on the slide; text measured to fit its box; no two text boxes overlap; content above the footer."""
    for number, slide in enumerate(deck.slides, start=1):
        for shape in slide.shapes:
            left, top, right, bottom = extent(shape)
            assert left >= -0.001 and top >= -0.001 and right <= design.WIDTH + 0.001 and \
                bottom <= design.HEIGHT + 0.001, (number, shape.name)
        texts = text_shapes(slide)
        for shape in texts:
            if shape.name == "Quote mark":   # A decorative glyph, larger than its box by design.
                continue
            frame = shape.text_frame
            if len(frame.paragraphs) > 1:     # A diagram box: label and detail inside the shape's margins.
                needed, _inner, insets, _autofit = _text_height(frame._txBody, inches(shape.width))
                assert needed <= inches(shape.height) - insets + 0.001, (number, shape.name, frame.text)
                continue
            paragraph = frame.paragraphs[0]
            run = paragraph.runs[0]
            size = run.font.size.pt
            spacing = paragraph.line_spacing or 1.0
            lines = len(design.wrap(frame.text, inches(shape.width) + 0.001, size, bool(run.font.bold)))
            needed = lines * size * design.LINE * spacing / 72
            assert needed <= inches(shape.height) + 0.001, (number, shape.name, frame.text, size, lines)
        for first, second in itertools.combinations(texts, 2):
            a, b = box(first), box(second)
            overlap = min(a[2], b[2]) - max(a[0], b[0]) > 0.001 and min(a[3], b[3]) - max(a[1], b[1]) > 0.001
            assert not overlap, (number, first.name, second.name)
        if any(shape.name == "Footer rule" for shape in slide.shapes):
            for shape in slide.shapes:
                if shape.name not in FOOTER:
                    assert extent(shape)[3] <= 6.92 + 0.001, (number, shape.name)
        for shape in slide.shapes:
            if shape.has_table:
                check_table(number, shape)


def check_table(number, shape):
    table = shape.table
    widths = [inches(column.width) for column in table.columns]
    assert abs(sum(widths) - design.CONTENT) < 0.01
    far = pptx.enum.text.PP_ALIGN.LEFT if table._tbl.tblPr.get("rtl") == "1" else pptx.enum.text.PP_ALIGN.RIGHT
    for r, row in enumerate(table.rows):
        for i, cell in enumerate(row.cells):
            paragraph = cell.text_frame.paragraphs[0]
            if r and paragraph.alignment == far and cell.text:
                run = paragraph.runs[0]
                # PowerPoint needs up to 0.03 in more than text and margins in a cell (CELL_SLACK keeps 0.05).
                room = widths[i] - inches(cell.margin_left) - inches(cell.margin_right) - 0.03
                assert design.width(cell.text, run.font.size.pt, bool(run.font.bold)) <= room, \
                    (number, r, i, cell.text)  # Numbers never wrap.


def test_the_benchmark_deck_fits_everywhere(benchmark):
    check_geometry(benchmark[1])


def test_layout_boxes_report_every_placed_element_inside_the_slide():
    boxes = design.layout_boxes(validate_deck(copy.deepcopy(EXECUTIVE_DECK)))
    assert {number for number, *_ in boxes} == set(range(1, 15))
    for number, name, left, top, right, bottom in boxes:
        assert 0 <= left < right <= design.WIDTH and 0 <= top < bottom <= design.HEIGHT, (number, name)


def at_the_limits():
    yield {"layout": "title", "title": words(100), "subtitle": words(160)}
    yield {"layout": "section", "title": words(100), "subtitle": words(160)}
    yield {"layout": "points", "title": words(110), "lead": words(180), "points": [words(160)] * 6}
    yield {"layout": "points", "title": words(110), "points": [words(160)] * 6}
    yield {"layout": "points", "title": "Short", "points": ["One", "Two"]}
    yield {"layout": "two_columns", "title": words(110), "left": {"heading": words(48), "points": [words(110)] * 5},
           "right": {"heading": words(48), "points": [words(110)] * 5}}
    for count in (2, 3, 4):
        yield {"layout": "metrics", "title": words(110), "note": words(240),
               "metrics": [{"label": words(40), "value": "$1,234,567.89", "detail": words(60), "trend": "up"}] * count}
    yield {"layout": "chart", "title": words(110), "takeaway": words(220),
           "chart": {"kind": "column", "categories": [f"Category {i}" for i in range(24)],
                     "series": [{"name": words(40), "values": list(range(24))}]}}
    yield {"layout": "table", "title": words(110), "header": [words(32)] * 6,
           "rows": [[words(60)] + ["$1,234,567.89"] * 5] * 7 + [["Total"] + ["$9,876,543.21"] * 5], "total_row": True}
    yield {"layout": "table", "title": words(110), "header": [words(32)] * 3, "rows": [[words(60)] * 3] * 8}
    yield {"layout": "quote", "quote": words(280), "attribution": words(100)}
    for count in (3, 6):
        yield {"layout": "timeline", "title": words(110), "steps": [{"title": words(30), "text": words(120)}] * count}
    yield {"layout": "statement", "text": words(160), "eyebrow": words(60)}
    yield {"layout": "closing", "title": words(100), "subtitle": words(160)}
    for count in (2, 4):  # The opt-in route of an opening and actions of a closing.
        yield {"layout": "title", "title": words(100), "subtitle": words(160), "points": [words(48)] * count}
        yield {"layout": "closing", "title": words(100), "subtitle": words(160), "points": [words(48)] * count}
    yield {"layout": "closing", "title": words(100), "points": [words(48)] * 3}
    node = {"label": words(28), "detail": words(44)}
    for rows, steps in ((1, 4), (2, 4), (2, 2)):
        yield {"layout": "diagram", "title": words(110), "caption": words(160),
               "flow": [{"label": words(40), "steps": [node] * steps}] * rows}
    yield {"layout": "diagram", "title": words(110), "flow": [{"steps": [node] * 4}] * 2}
    for steps, extra in ((5, ("before",)), (4, ("before", "after")), (3, ())):
        yield {"layout": "diagram", "title": words(110), "caption": words(160),
               "cycle": {"steps": [node] * steps, "repeat": words(40), **{key: node for key in extra}}}
    pair = {"aspect": words(24), "left": words(80), "right": words(80)}
    yield {"layout": "compare", "title": words(110), "left": words(32), "right": words(32), "rows": [pair] * 4,
           "conclusion": words(160)}
    yield {"layout": "compare", "title": words(110), "left": words(32), "right": words(32),
           "rows": [{"left": words(80), "right": words(80)}] * 4}
    yield {"layout": "statement", "text": words(160), "eyebrow": words(60),
           "support": [{"title": words(30), "text": words(100)}] * 3}
    yield {"layout": "statement", "text": words(160), "support": [{"title": words(30)}] * 2}


@pytest.mark.parametrize("slide", list(at_the_limits()), ids=lambda slide: slide["layout"])
def test_every_layout_fits_with_every_field_at_its_limit(slide):
    raw = deck_of(slide, title=words(130), organization=words(100), author=words(100), date=words(60))
    check_geometry(presentation(raw))


def test_only_a_table_dense_in_every_cell_is_refused_and_it_says_why():
    dense = {"layout": "table", "title": "Dense", "header": [words(32)] * 6, "rows": [[words(60)] * 6] * 8}
    assert refused(deck_of(dense)) == "slide_text_too_long"


def test_a_two_line_title_moves_the_body_down_rather_than_overlapping_it():
    short = presentation(deck_of({"layout": "points", "title": "Short", "points": ["One"]}))
    long = presentation(deck_of({"layout": "points", "title": words(110), "points": ["One"]}))

    def point_top(deck):
        return next(box(shape)[1] for shape in deck.slides[0].shapes if shape.name == "Point")
    assert point_top(long) > point_top(short)
    check_geometry(long)


# --- languages -----------------------------------------------------------------------------


ARABIC_DECK = deck_of(
    {"layout": "title", "title": "خطة النمو للعام المقبل", "subtitle": "مضاعفة الطاقة الإنتاجية"},
    {"layout": "points", "title": "ثلاثة أسباب", "points": ["نمو المبيعات", "هوامش أفضل"]},
    {"layout": "metrics", "title": "أقوى عام", "metrics": [{"label": "الإيرادات", "value": "$18.4M"},
                                                         {"label": "الهامش", "value": "41.6%"}]},
    {"layout": "two_columns", "title": "خياران", "left": {"heading": "البناء", "points": ["طاقة أكبر"]},
     "right": {"heading": "الاستعانة", "points": ["دون رأس مال"]}},
    {"layout": "table", "title": "المقارنة", "header": ["المقياس", "البناء"], "rows": [["رأس المال", "$4.2M"]]},
    {"layout": "timeline", "title": "الخطوات", "steps": [{"title": "الموقع"}, {"title": "المعدات"},
                                                       {"title": "التشغيل"}]},
    {"layout": "chart", "title": "الإيرادات", "takeaway": "نمو في كل ربع",
     "chart": {"kind": "column", "categories": ["Q1", "Q2"], "series": [{"name": "2026", "values": [4, 5]}]}},
    {"layout": "statement", "text": "نطلب الموافقة على الخطة", "eyebrow": "القرار"},
    title="خطة النمو", language="ar")


def test_a_right_to_left_deck_reads_from_the_right():
    deck = presentation(ARABIC_DECK)
    slides = list(deck.slides)

    def named(slide, name):
        return [box(shape) for shape in slide.shapes if shape.name == name]
    assert named(slides[0], "Title")[0][2] == pytest.approx(design.WIDTH - design.MARGIN)  # Title column: right.
    first, second = named(slides[2], "Metric card")
    assert first[0] > second[0]                                        # The first metric is the rightmost.
    first, second = named(slides[3], "Card")
    assert first[0] > second[0]
    steps = named(slides[5], "Step")
    assert steps[0][0] > steps[1][0] > steps[2][0]                    # The timeline runs right to left.
    assert named(slides[6], "Chart")[0][0] > named(slides[6], "Takeaway")[0][0]
    number, title = named(slides[1], "Slide number")[0], named(slides[1], "Footer title")[0]
    assert number[0] < title[0]                                        # The page number at the far side.
    table = next(shape for shape in slides[4].shapes if shape.has_table).table
    assert table._tbl.tblPr.get("rtl") == "1"
    assert table.cell(1, 1).text_frame.paragraphs[0].alignment == pptx.enum.text.PP_ALIGN.LEFT  # Numbers: far edge.
    for slide in slides:
        for shape in text_shapes(slide):
            assert shape.text_frame.paragraphs[0]._p.pPr.get("rtl") == "1", shape.name
    check_geometry(deck)


def test_east_asian_text_uses_the_languages_face_and_wraps_between_characters():
    point = "売上高は前年比で二十三パーセント増加し、すべての地域で過去最高を記録しました。" * 2
    raw = deck_of({"layout": "points", "title": "来年の成長計画", "points": [point]}, title="成長計画", language="ja")
    data = generate(copy.deepcopy(raw), "pptx").data
    xml = zipfile.ZipFile(io.BytesIO(data)).read("ppt/slides/slide1.xml").decode("utf-8")
    assert set(re.findall(r'<a:ea typeface="([^"]+)"', xml)) == {"Yu Gothic"}
    assert len(design.wrap("売上高は前年比で" * 10, 3.0, 20)) > 1                 # No spaces needed to break.
    check_geometry(pptx.Presentation(io.BytesIO(data)))


# --- measurement ---------------------------------------------------------------------------


def test_measurement_follows_the_metric_compatible_fonts_advance_widths():
    from fontTools.ttLib import TTFont
    from kalillac_files.typeset import FONTS
    for bold, name in ((False, "Carlito-Regular.ttf"), (True, "Carlito-Bold.ttf")):
        font = TTFont(FONTS / "metrics" / name)
        em, cmap, advances = font["head"].unitsPerEm, font.getBestCmap(), font["hmtx"].metrics
        for text in ("M", "i i", "Revenue $4.2M", "Wholesale now funds the rest"):
            expected = sum(advances[cmap[ord(char)]][0] for char in text) / em   # At 72 pt, one em is one inch.
            assert design.width(text, 72, bold) == pytest.approx(expected, abs=0.004), (name, text)
    assert design.width("Total", 20, bold=True) > design.width("Total", 20)
    assert design.width("漢字", 36) == pytest.approx(1.0)                          # Full-width: one em each.


def test_wrapping_breaks_at_spaces_and_splits_only_a_word_longer_than_the_line():
    assert design.wrap("alpha beta gamma", 100, 12) == ["alpha beta gamma"]
    lines = design.wrap("alpha beta gamma", design.width("alpha beta", 12) + 0.01, 12)
    assert lines == ["alpha beta", "gamma"]
    long = design.wrap("x" * 200, 1.0, 12)
    assert len(long) > 1 and all(design.width(line, 12) <= 1.0 for line in long)
    assert "".join(long) == "x" * 200


def test_balancing_evens_out_a_headings_lines_without_adding_one():
    text = "The case for doubling capacity, and how we will do it"
    full = design.wrap(text, 6.3, 22)
    narrower = design.balanced(text, 6.3, 22)
    even = design.wrap(text, narrower, 22)
    assert len(full) == len(even) == 2 and narrower < 6.3
    assert len(full[-1]) < 6 and len(even[-1]) > 15          # "it" alone before; an even second line after.
    assert design.balanced("One line", 6.3, 22) == 6.3


def test_fitting_takes_the_largest_size_that_fits_and_refuses_what_never_will():
    assert design.fit("Short", 5.0, 1.0, 32, 20).size == 32
    smaller = design.fit(words(200), 6.0, 1.2, 32, 12)
    assert 12 <= smaller.size < 32 and smaller.height() <= 1.2
    with pytest.raises(SpecError) as error:
        design.fit(words(1000), 2.0, 0.5, 20, 12)
    assert error.value.code == "slide_text_too_long"
    assert design._Writer.clip(words(200), 3.0, 12).endswith("…")
    assert design.width(design._Writer.clip(words(200), 3.0, 12), 12) <= 3.0


# --- visual layouts (2026-11-21): diagrams, editorial comparison, a statement grounded in practice ---------

from pptx.oxml.ns import qn  # noqa: E402

CXN = qn("p:cxnSp")


def connectors(slide):
    """(begin shape id, begin site, end shape id, end site, has arrowhead, connector) of every connector."""
    found = []
    for shape in slide.shapes:
        if shape._element.tag != CXN:
            continue
        locks = shape._element.find(qn("p:nvCxnSpPr")).find(qn("p:cNvCxnSpPr"))
        start, end = locks.find(qn("a:stCxn")), locks.find(qn("a:endCxn"))
        line = shape._element.find(qn("p:spPr")).find(qn("a:ln"))
        found.append((int(start.get("id")), int(start.get("idx")), int(end.get("id")), int(end.get("idx")),
                      line.find(qn("a:tailEnd")) is not None, shape))
    return found


def named(slide, name):
    return [shape for shape in slide.shapes if shape.name == name]


def label_of(shape):
    return shape.text_frame.paragraphs[0].text


def fill_of(shape):
    return str(shape.fill.fore_color.rgb) if shape.fill.type == 1 else None


def _luminance(colour):
    channels = [int(colour[index:index + 2], 16) / 255 for index in (0, 2, 4)]
    red, green, blue = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast(one, other):
    light, dark = sorted((_luminance(one), _luminance(other)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


FLOW = {"layout": "diagram", "title": "Traditional software follows written rules; machine learning learns a model",
        "flow": [{"label": "Traditional software", "steps": [
                     {"label": "Rules + input data", "detail": "Written rules, and the case at hand"},
                     {"label": "Program", "detail": "Applies the rules as written", "emphasis": True},
                     {"label": "Output"}]},
                 {"label": "Supervised machine learning: training", "steps": [
                     {"label": "Examples + expected outputs"}, {"label": "Training algorithm", "emphasis": True},
                     {"label": "Trained model", "detail": "Used later to predict new cases"}]}],
        "caption": "Training produces a model.", "notes": "Spam filters."}
CYCLE = {"layout": "diagram", "title": "Training is a loop",
         "cycle": {"before": {"label": "Collect examples"},
                   "steps": [{"label": "Make a prediction"}, {"label": "Measure the error"},
                             {"label": "Adjust the model"}],
                   "repeat": "Repeat with more training examples",
                   "after": {"label": "Test on new data", "emphasis": True}}}


def test_the_explainer_benchmark_sets_every_new_composition_with_all_its_text_and_notes():
    deck = presentation(UNDERSTANDING_AI_DECK)
    assert len(deck.slides) == 6
    check_geometry(deck)
    layouts = [(slide["layout"], "flow" in slide, "cycle" in slide, bool(slide.get("support")))
               for slide in UNDERSTANDING_AI_DECK["slides"]]
    assert layouts == [("title", False, False, False), ("diagram", True, False, False),
                       ("diagram", False, True, False), ("compare", False, False, False),
                       ("statement", False, False, True), ("closing", False, False, False)]
    for spec, slide in zip(UNDERSTANDING_AI_DECK["slides"], deck.slides):
        assert slide.notes_slide.notes_text_frame.text == spec["notes"]
        shown = "\n".join(shape.text_frame.text for shape in slide.shapes if shape.has_text_frame)

        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for key, item in value.items():
                    if key not in ("layout", "notes"):
                        yield from strings(item)
            elif isinstance(value, list):
                for item in value:
                    yield from strings(item)
        for text in strings(spec):
            assert text in shown or text.upper() in shown, (spec["layout"], text)   # Nothing dropped or cut.
    # The machine-learning row ends in what training produces, a model, never in "rules".
    assert [label_of(shape) for shape in named(deck.slides[1], "Box")][3:] == \
        ["Examples + expected outputs", "Training algorithm", "Trained model"]
    assert named(deck.slides[0], "Route point") and named(deck.slides[5], "Action")   # The opt-in ends.


def test_a_flow_is_boxes_in_reading_order_joined_by_arrows_glued_to_them():
    slide = presentation(deck_of(FLOW)).slides[0]
    boxes = named(slide, "Box")
    assert [label_of(box) for box in boxes] == ["Rules + input data", "Program", "Output",
                                                "Examples + expected outputs", "Training algorithm", "Trained model"]
    for shape in boxes:                                 # Text inside the shape: box and words move together.
        assert shape.shape_type == pptx.enum.shapes.MSO_SHAPE_TYPE.AUTO_SHAPE
        paragraphs = shape.text_frame.paragraphs
        assert paragraphs[0].runs[0].font.bold and all(not run.font.bold for p in paragraphs[1:] for run in p.runs)
    emphasis = {label_of(shape): fill_of(shape) for shape in boxes}
    assert emphasis["Program"] == emphasis["Training algorithm"] == design.NAVY != emphasis["Output"]
    found = connectors(slide)
    ids = [box.shape_id for box in boxes]
    assert [(begin, end) for begin, _, end, _, _, _ in found] == [(ids[0], ids[1]), (ids[1], ids[2]),
                                                                  (ids[3], ids[4]), (ids[4], ids[5])]
    for begin, begin_site, end, end_site, arrowhead, connector in found:
        assert (begin_site, end_site) == (3, 1) and arrowhead        # Right side to left side, pointing on.
        start = next(shape for shape in boxes if shape.shape_id == begin)
        finish = next(shape for shape in boxes if shape.shape_id == end)
        assert connector.height == 0                                  # Level: the boxes share a row.
        assert abs(inches(connector.left) - box(start)[2]) < 0.001 and abs(box(connector)[2] - box(finish)[0]) < 0.001
    # The two rows share one grid: each box sits above the box of the other row that answers it.
    assert [round(box(b)[0], 3) for b in boxes[:3]] == [round(box(b)[0], 3) for b in boxes[3:]]
    assert len({round(box(b)[1], 3) for b in boxes[:3]}) == 1 and box(boxes[3])[1] > box(boxes[0])[3]
    caption = named(slide, "Caption")[0]
    assert box(caption)[1] > max(box(b)[3] for b in boxes) + 0.3   # The reading follows the diagram.
    check_geometry(presentation(deck_of(FLOW)))


def test_a_cycle_loops_back_from_its_last_step_to_its_first_inside_its_panel():
    slide = presentation(deck_of(CYCLE)).slides[0]
    outside, steps = named(slide, "Box"), named(slide, "Step box")
    panel = named(slide, "Loop panel")[0]
    assert [label_of(b) for b in outside] == ["Collect examples", "Test on new data"]
    assert [label_of(b) for b in steps] == ["Make a prediction", "Measure the error", "Adjust the model"]
    p = box(panel)
    for step in steps:                                   # The steps that repeat are grouped on the panel,
        b = box(step)
        assert p[0] < b[0] and b[2] < p[2] and p[1] < b[1] and b[3] < p[3]
    assert box(outside[0])[2] < p[0] and p[2] < box(outside[1])[0]   # what leads in and follows is outside it.
    order = [outside[0]] + steps + [outside[1]]
    found = connectors(slide)
    # Every arrow in reading order, then the way back: glued from the last step to the first.
    assert [(begin, end) for begin, _, end, _, _, _ in found] == \
        [(a.shape_id, b.shape_id) for a, b in zip(order, order[1:])] + [(steps[-1].shape_id, steps[0].shape_id)]
    *_, (_, begin_site, _, end_site, arrowhead, path) = found
    assert path.name == "Return path" and (begin_site, end_site) == (2, 2) and arrowhead  # Bottom to bottom.
    assert path._element.find(qn("p:spPr")).find(qn("a:prstGeom")).get("prst") == "bentConnector3"
    assert named(slide, "Return path") == [path]                         # One connector: no freeform beside it.
    check_return_path(path, steps, rtl=False)
    left, top, right, bottom = extent(path)
    assert bottom < p[3]
    assert str(path.line.color.rgb) == design.BLUE_DEEP                 # The way back stands out from the steps.
    label = named(slide, "Repeat label")[0]
    assert label.text_frame.text == "Repeat with more training examples"
    assert left < box(label)[0] and box(label)[2] < right
    # Under the path and unfilled: it names the way back without covering any of it.
    assert box(label)[1] >= bottom + 0.05 and box(label)[3] < p[3] and fill_of(label) is None
    assert str(label.text_frame.paragraphs[0].runs[0].font.color.rgb) == design.BLUE_DEEP
    plain = presentation(deck_of({**CYCLE, "cycle": {k: v for k, v in CYCLE["cycle"].items() if k != "repeat"}}))
    assert not named(plain.slides[0], "Repeat label")
    assert box(named(plain.slides[0], "Loop panel")[0])[3] - extent(named(plain.slides[0], "Return path")[0])[3] < \
        p[3] - bottom                                                     # Without a label, no room kept for one.


def check_return_path(path, steps, rtl):
    """The way back is drawn exactly between the two connection points it is glued to: it leaves the last step's
    bottom centre, goes down 0.5 in, runs back under the steps and rises into the first step's bottom centre."""
    first, last = steps[0], steps[-1]
    start, down, across, end = drawn(path)

    def bottom_centre(shape):                     # A rounded rectangle's connection site 2.
        return shape.left + shape.width / 2, shape.top + shape.height

    for point, shape in ((start, last), (end, first)):
        site = bottom_centre(shape)
        assert abs(point[0] - site[0]) <= 1 and abs(point[1] - site[1]) <= design.U_TURN_WIDTH / 2 + 1, \
            (point, site)                         # On the point, within 0.05 pt.
    assert abs(down[0] - start[0]) <= 1 and abs(across[0] - end[0]) <= 1       # Straight down, straight up,
    assert abs(down[1] - across[1]) <= 1                                       # level along the floor,
    assert abs(inches(down[1]) - (inches(last.top + last.height) + 0.5)) < 0.001
    assert (across[0] > down[0]) if rtl else (across[0] < down[0])            # towards the first step.


def test_diagrams_read_from_the_right_in_a_right_to_left_deck():
    flow = {"layout": "diagram", "title": "كيف يتعلم النظام",
            "flow": [{"label": "البرمجيات التقليدية", "steps": [{"label": "القواعد والبيانات"},
                                                               {"label": "البرنامج"}, {"label": "الإجابات"}]}]}
    cycle = {"layout": "diagram", "title": "التدريب حلقة",
             "cycle": {"steps": [{"label": "تخمين"}, {"label": "قياس الخطأ"}, {"label": "تعديل"}],
                       "after": {"label": "اختبار"}}}
    deck = presentation(deck_of(flow, cycle, title="الذكاء الاصطناعي", language="ar"))
    check_geometry(deck)
    boxes = named(deck.slides[0], "Box")
    assert [box(b)[0] for b in boxes] == sorted((box(b)[0] for b in boxes), reverse=True)   # First on the right.
    assert all(paragraph._p.pPr.get("rtl") == "1" for b in boxes for paragraph in b.text_frame.paragraphs)
    assert {(s, e) for _, s, _, e, _, _ in connectors(deck.slides[0])} == {(1, 3)}          # Left side to right.
    steps = named(deck.slides[1], "Step box")
    assert box(steps[0])[0] > box(steps[-1])[0] and box(named(deck.slides[1], "Box")[0])[2] < box(steps[-1])[0]
    path = named(deck.slides[1], "Return path")[0]
    *_, (begin, begin_site, end, end_site, _, last) = connectors(deck.slides[1])
    assert last.shape_id == path.shape_id and (begin_site, end_site) == (2, 2)
    assert (begin, end) == (steps[-1].shape_id, steps[0].shape_id)
    check_return_path(path, steps, rtl=True)                                  # Back up into the first step.


def test_a_comparison_sets_each_rows_two_sides_level_with_each_other():
    compare = {"layout": "compare", "title": "AI is strong at patterns and weak at judgment",
               "left": "Where it helps", "right": "Where it needs care",
               "rows": [{"aspect": "Writing", "left": "Drafting, summarising and rewording text",
                         "right": "It can state false things with confidence"},
                        {"aspect": "Data", "left": "Finding patterns in large amounts of data",
                         "right": "It can repeat bias present in its examples"}],
               "conclusion": "It cannot take responsibility for a decision."}
    slide = presentation(deck_of(compare)).slides[0]
    points, aspects = named(slide, "Side point"), named(slide, "Aspect")
    assert [p.text_frame.text for p in points] == ["Drafting, summarising and rewording text",
                                                   "It can state false things with confidence",
                                                   "Finding patterns in large amounts of data",
                                                   "It can repeat bias present in its examples"]
    for row in range(2):
        left, right = points[2 * row], points[2 * row + 1]
        assert box(left)[1] == box(right)[1] and box(left)[2] < box(right)[0]     # Read across, level.
        assert box(aspects[row])[2] < box(left)[0] and abs(box(aspects[row])[1] - box(left)[1]) < 0.06
    headings = named(slide, "Side heading")
    assert [h.text_frame.text for h in headings] == ["Where it helps", "Where it needs care"]
    assert abs(box(headings[0])[0] - box(points[0])[0]) < 0.001 and abs(box(headings[1])[0] - box(points[1])[0]) < 0.001
    assert not any(shape.name == "Card" for shape in slide.shapes)          # Not two identical cards.
    band, conclusion = named(slide, "Conclusion band")[0], named(slide, "Conclusion")[0]
    assert fill_of(band) == design.NAVY and str(conclusion.text_frame.paragraphs[0].runs[0].font.color.rgb) == "FFFFFF"
    assert box(band)[1] > box(points[-1])[3]
    plain = presentation(deck_of({**compare, "rows": [{"left": r["left"], "right": r["right"]}
                                                      for r in compare["rows"]]})).slides[0]
    assert not named(plain, "Aspect") and box(named(plain, "Side point")[0])[0] == design.MARGIN   # Full width.


def test_a_statement_with_support_sets_its_grounds_on_a_navy_panel_beside_it():
    statement = UNDERSTANDING_AI_DECK["slides"][4]
    for language, rtl in (("en", False), ("ar", True)):
        slide = presentation(deck_of(statement, language=language)).slides[0]
        panel = box(named(slide, "Panel")[0])
        assert panel[1] == 0 and panel[3] == design.HEIGHT                   # Full height, off the reading side.
        assert (panel[0] == 0) if rtl else (abs(panel[2] - design.WIDTH) < 0.001)
        text = box(named(slide, "Statement")[0])
        assert (text[0] > panel[2]) if rtl else (text[2] < panel[0])
        inside = named(slide, "Support title") + named(slide, "Support text") + named(slide, "Slide number")
        assert len(named(slide, "Support title")) == 3
        for shape in inside:
            b = box(shape)
            assert panel[0] <= b[0] and b[2] <= panel[2], shape.name
        check_geometry(presentation(deck_of(statement, language=language)))
    plain = presentation(deck_of({"layout": "statement", "text": statement["text"]})).slides[0]
    assert not named(plain, "Panel")                                          # Without support: as before.


def test_text_on_the_new_layouts_keeps_its_contrast_against_what_it_stands_on():
    deck = presentation(UNDERSTANDING_AI_DECK)
    checked = 0
    for number, slide in enumerate(deck.slides, start=1):   # Opt-in ends included: no artwork under them.
        background = str(slide.background.fill.fore_color.rgb) if slide.background.fill.type == 1 else "FFFFFF"
        filled = [shape for shape in slide.shapes if shape._element.tag != CXN and shape.shape_type == 1
                  and fill_of(shape)]
        for shape in slide.shapes:
            if not shape.has_text_frame or not shape.text_frame.text.strip():
                continue
            b = box(shape)
            under = fill_of(shape) or next((fill_of(other) for other in reversed(filled) if other is not shape
                                            and box(other)[0] <= b[0] and box(other)[1] <= b[1]
                                            and b[2] <= box(other)[2] and b[3] <= box(other)[3]), background)
            for paragraph in shape.text_frame.paragraphs:
                for run in paragraph.runs:
                    size, colour = run.font.size.pt, str(run.font.color.rgb)
                    large = size >= 18 or (size >= 14 and run.font.bold)
                    assert contrast(colour, under) >= (3.0 if large else 4.5), (shape.name, run.text, colour, under)
                    checked += 1
        # Lines are graphics: 3:1 against what they cross (white and the loop panel; the opening's route panel;
        # the closing's navy band).
        surfaces = {1: (design.ROUTE_PANEL,), 6: (design.NAVY,)}.get(number, ("FFFFFF", design.BLUE_SOFT))
        for *_, connector in connectors(slide):
            colour = str(connector.line.color.rgb)
            assert all(contrast(colour, surface) >= 3 for surface in surfaces), (number, connector.name)
        for path in named(slide, "Return path"):
            assert contrast(str(path.line.color.rgb), design.BLUE_SOFT) >= 3
    assert checked > 60


def test_diagram_text_stays_editable_and_an_edit_that_would_overflow_a_box_is_refused():
    from kalillac_files.editing import edit, outline
    data = generate(copy.deepcopy(UNDERSTANDING_AI_DECK), "pptx").data
    result = edit(data, "ai.pptx", [{"op": "replace_text", "find": "Fits the model to the examples",
                                     "replace": "Fits the model to the data", "expect": 1}])
    slide = pptx.Presentation(io.BytesIO(result.data)).slides[1]
    assert "Fits the model to the data" in [shape.text_frame.paragraphs[1].text for shape in named(slide, "Box")]
    before = [(b, e) for b, _, e, _, _, _ in connectors(pptx.Presentation(io.BytesIO(data)).slides[1])]
    assert [(b, e) for b, _, e, _, _, _ in connectors(slide)] == before       # The arrows stay glued.
    found = outline(data, "ai.pptx")
    unit = next(unit for unit in found.units if unit.kind == "shape" and unit.text.startswith("Program"))
    with pytest.raises(SpecError) as error:
        edit(data, "ai.pptx", [{"op": "set_text", "at": unit.address, "text": words(400)}])
    assert error.value.code == "slide_text_too_long"


OPENING = {"layout": "title", "title": "Understanding Artificial Intelligence", "subtitle": "Plain language",
           "points": ["How machine learning differs from rules", "How a model is trained",
                      "Where it helps and where it needs care", "How to use it well"]}
CLOSING = {"layout": "closing", "title": "Start small, check the results, keep people in charge",
           "subtitle": "Understanding Artificial Intelligence",
           "points": ["Try one low-risk task this week", "Judge the result against what you know",
                      "Keep a person responsible for each decision"]}


def centre(shape):
    left, top, right, bottom = box(shape)
    return (left + right) / 2, (top + bottom) / 2


def ends_of(connector):
    return (connector.begin_x, connector.begin_y), (connector.end_x, connector.end_y)


def test_an_opening_with_points_draws_the_talks_route_where_the_artwork_would_be():
    for language, rtl in (("en", False), ("ar", True)):
        deck = presentation(deck_of(OPENING, language=language))
        check_geometry(deck)
        slide = deck.slides[0]
        assert not named(slide, "Background artwork")
        assert not [shape for shape in slide.shapes if shape.shape_type == pptx.enum.shapes.MSO_SHAPE_TYPE.PICTURE]
        panel, title = box(named(slide, "Route panel")[0]), box(named(slide, "Title")[0])
        assert panel[1] == 0 and panel[3] == design.HEIGHT                    # Full height, beside the title.
        assert (title[0] > panel[2]) if rtl else (title[2] < panel[0])
        markers, points = named(slide, "Route marker"), named(slide, "Route point")
        assert [label_of(marker) for marker in markers] == ["1", "2", "3", "4"]
        assert [point.text_frame.text for point in points] == OPENING["points"]
        assert all(marker.auto_shape_type == pptx.enum.shapes.MSO_SHAPE.OVAL for marker in markers)
        assert [box(m)[1] for m in markers] == sorted(box(m)[1] for m in markers)   # Read top to bottom,
        for marker, point in zip(markers, points):                                  # each name level with its
            assert abs(centre(marker)[1] - centre(point)[1]) < 0.01                  # number, on its far side.
            assert (box(point)[2] < box(marker)[0]) if rtl else (box(point)[0] > box(marker)[2])
            assert panel[0] <= box(marker)[0] and box(point)[2] <= panel[2]
        found = connectors(slide)
        ids = [marker.shape_id for marker in markers]
        # Glued bottom (an ellipse's site 4) to top (site 0), and drawn exactly between those two points.
        assert [(b, bs, e, es) for b, bs, e, es, _, _ in found] == [(ids[i], 4, ids[i + 1], 0) for i in range(3)]
        for (_, _, _, _, head, connector), upper, lower in zip(found, markers, markers[1:]):
            assert not head
            assert ends_of(connector) == ((upper.left + upper.width // 2, upper.top + upper.height),
                                          (lower.left + lower.width // 2, lower.top))


def test_a_closing_with_points_sets_its_line_above_the_actions_it_ends_on():
    for language, rtl in (("en", False), ("ar", True)):
        deck = presentation(deck_of(CLOSING, language=language))
        check_geometry(deck)
        slide = deck.slides[0]
        assert not named(slide, "Background artwork")
        band = box(named(slide, "Action band")[0])
        assert band[0] == 0 and abs(band[2] - design.WIDTH) < 0.001 and abs(band[3] - design.HEIGHT) < 0.001
        title = named(slide, "Title")[0]
        assert box(title)[3] < band[1] and str(title.text_frame.paragraphs[0].runs[0].font.color.rgb) == design.NAVY
        assert box(named(slide, "Subtitle")[0])[3] < band[1]
        markers, actions = named(slide, "Action marker"), named(slide, "Action")
        assert [label_of(marker) for marker in markers] == ["1", "2", "3"]
        assert [action.text_frame.text for action in actions] == CLOSING["points"]
        assert all(fill_of(marker) == design.BLUE for marker in markers)            # Filled: steps to take.
        lefts = [box(marker)[0] for marker in markers]
        assert lefts == sorted(lefts, reverse=rtl)                                  # In reading order.
        for marker, action in zip(markers, actions):                                # Each under its number,
            assert band[1] < box(marker)[1] and box(marker)[3] < box(action)[1]     # on the band, aligned to
            edge = 2 if rtl else 0                                                  # the reading edge.
            assert abs(box(marker)[edge] - box(action)[edge]) < 0.001
        found = connectors(slide)
        ids = [marker.shape_id for marker in markers]
        sites = (2, 6) if rtl else (6, 2)                       # An ellipse's sites: 2 left, 6 right.
        assert [(b, bs, e, es) for b, bs, e, es, _, _ in found] == \
            [(ids[i], sites[0], ids[i + 1], sites[1]) for i in range(2)]
        for (_, _, _, _, head, connector), earlier, later in zip(found, markers, markers[1:]):
            middle = earlier.top + earlier.height // 2
            leaving = earlier.left if rtl else earlier.left + earlier.width
            entering = later.left + later.width if rtl else later.left
            assert not head and ends_of(connector) == ((leaving, middle), (entering, middle))


def test_title_and_closing_slides_without_points_keep_their_artwork_and_composition():
    deck = presentation(deck_of({"layout": "title", "title": OPENING["title"], "subtitle": "Plain language"},
                                {"layout": "closing", "title": CLOSING["title"]}))
    for slide in deck.slides:
        assert named(slide, "Background artwork") and not connectors(slide)
        assert not named(slide, "Route panel") and not named(slide, "Action band")


EXECUTIVE_DECK_DIGEST = "c7790812d4676ef4eeb852a69353e51244c25f4f6f682d6d1345029ce2fb3340"


def test_the_earlier_layouts_and_decks_are_drawn_exactly_as_before():
    """The new compositions are additions: a deck that uses none of them is the same file, byte for byte, as
    the engine wrote it before (the digest is of the reviewed engine's output for the board deck)."""
    import hashlib
    data = generate(copy.deepcopy(EXECUTIVE_DECK), "pptx").data
    assert hashlib.sha256(data).hexdigest() == EXECUTIVE_DECK_DIGEST
