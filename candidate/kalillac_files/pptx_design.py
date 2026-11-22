"""PowerPoint decks in the Kalillac design system: native, editable, and measured to fit.

write_pptx(deck) builds a 16:9 deck with python-pptx. Every element is a native
PowerPoint object (text boxes, shapes, tables, charts), so the deck is fully
editable. The layouts carry the design: dark title, section and closing slides
with the brand artwork; light content slides with a running label, a fitted
title, an accent rule and a numbered footer.

Text never overflows. Each piece of text is wrapped and measured with the font
metrics of Carlito, which is metric-compatible with Calibri (the face the deck
uses, present wherever Office or Google Slides is), and set at the largest size
from its range that fits its box. Boxes are placed from those measurements, so
what follows a two-line title moves down rather than overlapping it. Text that
would not fit even at its smallest size is refused (slide_text_too_long); the
deck limits in deck.py are set so that real content does not get there.

Charts are native PowerPoint charts with their data embedded (editable in
PowerPoint), styled in the deck palette. Speaker notes are carried through.
"""
from dataclasses import dataclass
from functools import lru_cache
import io
import re
import unicodedata

from .package import application_record, drop_relationships, fixed_dates, own_record
from .spec import SpecError

WIDTH, HEIGHT = 13.333, 7.5
MARGIN = 0.75
CONTENT = WIDTH - 2 * MARGIN
BODY_TOP, BODY_BOTTOM = 2.2, 6.7
NAVY, BLUE, BLUE_DEEP, BLUE_SOFT, INK, BODY, MUTED = "0B1737", "0069FF", "0053CF", "EAF3FF", "0E1526", "1D2538", \
    "5C677E"
HAIR, RULE, PAPER, COVER_TEXT, LIGHT_BLUE = "E2E9F4", "CDD8EA", "F6F8FC", "C3D1EE", "6EA8FF"
SERIES = ("0069FF", "0B1737", "12A15C", "F59F00", "7C5CFF", "E8590C")
ARROW = "6B7893"      # Diagram arrows: 4.5:1 on white, 4:1 on the soft blue of a loop's panel.
PANEL_RULE = "39466B"  # Rules on navy.
NODE_PAD_X, NODE_PAD_Y = 0.16, 0.1  # A diagram box's inner margins, in inches.
MARKER = 0.6          # The numbered circles of an opening's route and a closing's actions, in inches.
ROUTE_PANEL = "13234F"  # The opening's route stands on a panel a step lighter than the navy beside it.
DETAIL_GAP = 3.0      # Points between a box's label and its detail.
U_TURN_WIDTH = 1270   # EMU (0.1 pt): the depth-wise extent of a loop's return connector (see return_connector).
TRENDS = {"up": ("▲ ", "0B7A44"), "down": ("▼ ", "A1221A"), "flat": ("– ", MUTED)}
FONT = "Calibri"
LINE = 1.22  # Calibri's line height as a multiple of its size.
RTL = frozenset({"ar", "he", "fa", "ur", "yi", "ps", "sd", "ug"})
EAST_ASIAN = {"ja": "Yu Gothic", "ko": "Malgun Gothic", "zh-hant": "Microsoft JhengHei", "zh-tw": "Microsoft JhengHei",
              "zh-hk": "Microsoft JhengHei", "zh": "Microsoft YaHei"}


# --- measurement --------------------------------------------------------------------------


@lru_cache(maxsize=2)
def _advances(bold):
    """Each character's advance width in ems, from the font's own tables. PowerPoint does not kern
    text boxes by default, so neither does the measurement."""
    from fontTools.ttLib import TTFont
    from .typeset import FONTS
    font = TTFont(FONTS / "metrics" / ("Carlito-Bold.ttf" if bold else "Carlito-Regular.ttf"), lazy=True)
    em, metrics = font["head"].unitsPerEm, font["hmtx"].metrics
    return {code: metrics[glyph][0] / em for code, glyph in font.getBestCmap().items()}


# Ems, for a character Calibri lacks: PowerPoint sets it in another face (Arial for Arabic and Hebrew, whose
# letters average 0.50-0.55 em there), so this errs wide: such text gets a roomier box, never an overflow.
_FALLBACK = 0.6


def _wide(char):
    return unicodedata.east_asian_width(char) in ("W", "F")


def width(text, size, bold=False):
    """Width in inches of text set in Calibri at size points."""
    advances = _advances(bold)
    ems = sum(1.0 if _wide(char) else advances.get(ord(char), _FALLBACK) for char in text)  # Full width: one em.
    return ems * size / 72


_TOKEN = re.compile(r"\s+|[⺀-鿿가-힯豈-﫿＀-￯]|[^\s⺀-鿿가-힯"
                    r"豈-﫿＀-￯]+")


TEXT_SLACK = 0.01  # Inches a text box keeps in hand, so a line that only just fits by measurement still fits.
CELL_SLACK = 0.05  # A table cell needs up to 0.03 in more than its text and margins (measured in PowerPoint).


def wrap(text, box_width, size, bold=False):
    """Lines as PowerPoint would break them: at spaces, or anywhere in Chinese, Japanese and Korean."""
    box_width -= TEXT_SLACK
    lines, current = [], ""
    for token in _TOKEN.findall(text):
        candidate = current + token
        if width(candidate.rstrip(), size, bold) <= box_width:
            current = candidate
            continue
        if current.strip():
            lines.append(current.rstrip())
        current = token.lstrip()
        while current and width(current, size, bold) > box_width:  # One word longer than the line.
            cut = len(current)
            while cut > 1 and width(current[:cut], size, bold) > box_width:
                cut -= 1
            lines.append(current[:cut])
            current = current[cut:]
    if current.strip() or not lines:
        lines.append(current.rstrip())
    return lines


def balanced(text, box_width, size, bold=False):
    """The narrowest width that sets text in as few lines as box_width does, so a heading's lines are
    of even length instead of a full line followed by a stray word."""
    lines = len(wrap(text, box_width, size, bold))
    if lines < 2:
        return box_width
    low, high = box_width * 0.5, box_width
    while high - low > 0.02:
        middle = (low + high) / 2
        low, high = (low, middle) if len(wrap(text, middle, size, bold)) <= lines else (middle, high)
    return high


@dataclass
class Fit:
    size: float
    lines: int

    def height(self, spacing=1.0):
        return self.lines * self.size * LINE * spacing / 72


def fit(text, box_width, box_height, largest, smallest, bold=False, spacing=1.0, max_lines=None):
    """The largest size in [smallest, largest], in half points, at which text fits the box."""
    size = largest
    while True:
        lines = len(wrap(text, box_width, size, bold))
        if lines * size * LINE * spacing / 72 <= box_height and (max_lines is None or lines <= max_lines):
            return Fit(size, lines)
        if size <= smallest:
            raise SpecError("slide_text_too_long")
        size = max(smallest, size - 0.5)


def fit_all(texts, box_width, box_height, largest, smallest, bold=False, spacing=1.0, gap=0.0):
    """One size for a group of paragraphs (a bulleted list) so they read as a set."""
    size = largest
    while True:
        lines = [len(wrap(text, box_width, size, bold)) for text in texts]
        total = sum(lines) * size * LINE * spacing / 72 + gap * size / 72 * (len(texts) - 1)
        if total <= box_height:
            return size, lines
        if size <= smallest:
            raise SpecError("slide_text_too_long")
        size = max(smallest, size - 0.5)


def inches_of(emu):
    return emu / 914400


# --- chart data ---------------------------------------------------------------------------


def _chart_data():
    """python-pptx's chart data, embedding a workbook whose date is fixed (the ZIP epoch, which XlsxWriter
    already uses for its entries) instead of the time of writing, so the deck is byte-for-byte deterministic."""
    from contextlib import contextmanager
    from datetime import datetime
    from pptx.chart.data import CategoryChartData
    from pptx.chart.xlsx import CategoryWorkbookWriter
    from xlsxwriter import Workbook

    class Writer(CategoryWorkbookWriter):
        @contextmanager
        def _open_worksheet(self, xlsx_file):
            workbook = Workbook(xlsx_file, {"in_memory": True})
            workbook.set_properties({"created": datetime(1980, 1, 1), "author": "Kalillac AI"})
            yield workbook, workbook.add_worksheet()
            workbook.close()

    class Data(CategoryChartData):
        @property
        def _workbook_writer(self):
            return Writer(self)

    return Data()


# --- the writer ---------------------------------------------------------------------------


class _Writer:
    def __init__(self, deck):
        from pptx import Presentation
        from pptx.util import Inches
        self.deck = deck
        self.prs = Presentation()
        self.prs.slide_width, self.prs.slide_height = Inches(WIDTH), Inches(HEIGHT)
        self.blank = self.prs.slide_layouts[6]
        primary = deck.language.split("-")[0].lower()
        self.rtl = primary in RTL
        lowered = deck.language.lower()
        self.east = next((font for prefix, font in EAST_ASIAN.items()
                          if lowered == prefix or lowered.startswith(prefix + "-")), "Microsoft YaHei")
        self.section = None
        self.sections = 0
        self.number = 0
        self.boxes = []  # (slide number, name, left, top, right, bottom) of every placed element, for checks.

    # --- primitives -----------------------------------------------------------------------

    def _color(self, value):
        from pptx.dml.color import RGBColor
        return RGBColor.from_string(value)

    def x(self, left, box_width):
        """A box's left edge, mirrored for right-to-left decks, so the layouts read from the right."""
        return WIDTH - left - box_width if self.rtl else left

    def note_box(self, name, left, top, box_width, box_height):
        self.boxes.append((self.number, name, left, top, left + box_width, top + box_height))

    def text(self, slide, text, left, top, box_width, box_height, size, color=BODY, bold=False, align="left",
             anchor="top", name="text", spacing=1.0, italic=False, balance=False):
        from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
        from pptx.util import Inches
        if balance:  # Narrow the box to even out the lines, keeping the edge the text is aligned to.
            narrower = balanced(text, box_width, size, bold)
            if self.rtl and align == "left":
                left += box_width - narrower
            box_width = narrower
        box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(box_width), Inches(box_height))
        box.name = name
        frame = box.text_frame
        frame.word_wrap = True
        frame.auto_size = MSO_AUTO_SIZE.NONE
        frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
        frame.vertical_anchor = {"top": MSO_ANCHOR.TOP, "middle": MSO_ANCHOR.MIDDLE,
                                 "bottom": MSO_ANCHOR.BOTTOM}[anchor]
        paragraph = frame.paragraphs[0]
        if self.rtl and align == "left":
            align = "right"
        paragraph.alignment = {"left": PP_ALIGN.LEFT, "right": PP_ALIGN.RIGHT, "center": PP_ALIGN.CENTER}[align]
        paragraph.line_spacing = spacing
        if self.rtl:
            paragraph._p.get_or_add_pPr().set("rtl", "1")
        run = paragraph.add_run()
        run.text = text
        self.font(run.font, size, color, bold, italic)
        self.note_box(name, left, top, box_width, box_height)
        return box

    def font(self, font, size, color, bold=False, italic=False):
        from pptx.oxml.ns import qn
        from pptx.util import Pt
        font.name = FONT
        font.size = Pt(size)
        font.bold = bold
        font.italic = italic
        font.color.rgb = self._color(color)
        r_pr = font._element
        for tag, face in (("a:ea", self.east), ("a:cs", "Arial")):
            existing = r_pr.find(qn(tag))
            if existing is None:
                from lxml import etree
                existing = etree.SubElement(r_pr, qn(tag))
            existing.set("typeface", face)

    def shape(self, slide, kind, left, top, box_width, box_height, fill, line=None, name="shape"):
        from pptx.enum.shapes import MSO_SHAPE
        from pptx.util import Inches, Pt
        shape = slide.shapes.add_shape({"rect": MSO_SHAPE.RECTANGLE, "round": MSO_SHAPE.ROUNDED_RECTANGLE,
                                        "oval": MSO_SHAPE.OVAL}[kind],
                                       Inches(left), Inches(top), Inches(box_width), Inches(box_height))
        shape.name = name
        shape.shadow.inherit = False
        if fill is None:
            shape.fill.background()
        else:
            shape.fill.solid()
            shape.fill.fore_color.rgb = self._color(fill)
        if line is None:
            shape.line.fill.background()
        else:
            shape.line.color.rgb = self._color(line[1])
            shape.line.width = Pt(line[0])
        if kind == "round":
            shape.adjustments[0] = min(0.5, 0.09 / max(0.1, min(box_width, box_height)))
        shape.text_frame.text = ""
        self.note_box(name, left, top, box_width, box_height)
        return shape

    def new_slide(self, notes=None):
        self.number += 1
        slide = self.prs.slides.add_slide(self.blank)
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
        return slide

    def background(self, slide, color):
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = self._color(color)

    def artwork(self, slide):
        from pptx.util import Inches
        from .typeset import cover_art_png
        picture = slide.shapes.add_picture(io.BytesIO(cover_art_png("wide", self.rtl, ppi=150)), 0, 0,
                                           Inches(WIDTH), Inches(HEIGHT))
        picture.name = "Background artwork"

    # --- frame of a content slide ---------------------------------------------------------

    def frame(self, slide, title):
        """Running label, fitted title, accent rule and footer. Returns the top of the body area."""
        label = (self.section or self.deck.title).upper()
        label = label if width(label, 11) <= CONTENT else self.clip(label, CONTENT, 11)
        self.text(slide, label, MARGIN, 0.42, CONTENT, 0.25, 11, MUTED, name="Running label")
        title_fit = fit(title, CONTENT, 1.2, 32, 22, bold=True, spacing=0.92, max_lines=2)
        title_height = title_fit.height(0.92)
        self.text(slide, title, MARGIN, 0.78, CONTENT, title_height + 0.05, title_fit.size, NAVY, bold=True,
                  name="Title", balance=True, spacing=0.92)
        rule_top = 0.78 + title_height + 0.16
        self.shape(slide, "rect", MARGIN if not self.rtl else WIDTH - MARGIN - 0.6, rule_top, 0.6, 0.06, BLUE,
                   name="Accent rule")
        self.footer(slide)
        return max(BODY_TOP, rule_top + 0.4)

    def footer(self, slide, dark=False):
        color = COVER_TEXT if dark else MUTED
        if not dark:
            self.shape(slide, "rect", MARGIN, 6.92, CONTENT, 0.01, HAIR, name="Footer rule")
        title = self.clip(self.deck.title, CONTENT - 1.5, 10)
        self.text(slide, title, self.x(MARGIN, CONTENT - 1.0), 7.0, CONTENT - 1.0, 0.22, 10, color,
                  name="Footer title")
        self.text(slide, str(self.number), self.x(WIDTH - MARGIN - 0.8, 0.8), 7.0, 0.8, 0.22, 10, color,
                  align="left" if self.rtl else "right", name="Slide number")

    @staticmethod
    def clip(text, box_width, size, bold=False):
        """Text shortened with an ellipsis to fit one line."""
        box_width -= TEXT_SLACK
        if width(text, size, bold) <= box_width:
            return text
        while text and width(text + "…", size, bold) > box_width:
            text = text[:-1]
        return text.rstrip() + "…"

    # --- layouts --------------------------------------------------------------------------

    def title_slide(self, slide_spec, closing=False):
        if closing and slide_spec.points:
            return self.closing_actions_slide(slide_spec)
        slide = self.new_slide(slide_spec.notes)
        self.background(slide, NAVY)
        if slide_spec.points:
            self.route(slide, slide_spec.points)  # In place of the artwork: what the talk will cover.
        else:
            self.artwork(slide)
        column = 6.3  # The reading side of the slide; the artwork (or the route) owns the other.
        left = MARGIN if not self.rtl else WIDTH - MARGIN - column
        top = 2.35 if not closing else 2.7
        if self.deck.organization and not closing:
            self.text(slide, self.clip(self.deck.organization.upper(), column, 12, bold=True), left, 0.85, column,
                      0.3, 12, "D5DEF2", bold=True, name="Organization")
        self.shape(slide, "rect", left if not self.rtl else left + column - 0.6, top - 0.32, 0.6, 0.07, LIGHT_BLUE,
                   name="Accent rule")
        title_fit = fit(slide_spec.title, column, 2.3, 46 if not closing else 40, 26, bold=True, spacing=0.9,
                        max_lines=4)
        self.text(slide, slide_spec.title, left, top, column, title_fit.height(0.9) + 0.05, title_fit.size,
                  "FFFFFF", bold=True, name="Title", balance=True, spacing=0.9)
        cursor = top + title_fit.height(0.9) + 0.3
        if slide_spec.subtitle:
            sub_fit = fit(slide_spec.subtitle, column, 1.4, 22, 15, max_lines=4)
            self.text(slide, slide_spec.subtitle, left, cursor, column, sub_fit.height() + 0.05, sub_fit.size,
                      COVER_TEXT, name="Subtitle", balance=True)
        meta = " · ".join(v for v in (self.deck.author, self.deck.date) if v)
        if meta and not closing:
            self.shape(slide, "rect", left, 6.45, column, 0.01, "39466B", name="Meta rule")
            self.text(slide, self.clip(meta, column, 13), left, 6.6, column, 0.3, 13, COVER_TEXT, name="Byline")

    # --- an opening's route and a closing's actions (opt-in, with "points") ---------------------------
    # Both draw the same marks, numbered circles joined by a line, so a deck that uses them opens and ends in
    # one vocabulary: outlined on the opening (the parts still to come), filled on the closing (steps to take).

    def marker(self, slide, number, left, top, filled, name):
        from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
        circle = self.shape(slide, "oval", left, top, MARKER, MARKER, BLUE if filled else ROUTE_PANEL,
                            line=None if filled else (1.75, LIGHT_BLUE), name=name)
        frame = circle.text_frame
        frame.word_wrap = False
        frame.auto_size = MSO_AUTO_SIZE.NONE
        frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
        frame.vertical_anchor = MSO_ANCHOR.MIDDLE
        paragraph = frame.paragraphs[0]
        paragraph.alignment = PP_ALIGN.CENTER
        run = paragraph.add_run()
        run.text = str(number)
        self.font(run.font, 16, "FFFFFF" if filled else LIGHT_BLUE, bold=True)
        return circle

    def join(self, slide, start, end, vertical, name):
        """A plain line glued between two markers. An ellipse's connection sites are 0 top, 2 left, 4 bottom
        and 6 right; python-pptx places only a rectangle's four, so the ends are placed here."""
        from pptx.enum.shapes import MSO_CONNECTOR
        from pptx.util import Pt

        def site(shape, index):
            x, y, w, h = shape.left, shape.top, shape.width, shape.height
            return {0: (x + w // 2, y), 2: (x, y + h // 2), 4: (x + w // 2, y + h), 6: (x + w, y + h // 2)}[index]
        sites = (4, 0) if vertical else (2, 6) if self.rtl else (6, 2)
        (begin_x, begin_y), (end_x, end_y) = site(start, sites[0]), site(end, sites[1])
        connector = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, begin_x, begin_y, end_x, end_y)
        connector._connect_begin_to(start, sites[0])
        connector._connect_end_to(end, sites[1])
        connector.name = name
        connector.line.color.rgb = self._color(LIGHT_BLUE)
        connector.line.width = Pt(1.5)
        self.note_box(name, inches_of(connector.left), inches_of(connector.top), inches_of(connector.width),
                      inches_of(connector.height))
        return connector

    @staticmethod
    def marked_size(points, box_width, largest, smallest, max_lines, bold):
        """One size for every point beside or under a marker, the largest at which each keeps to max_lines."""
        size = largest
        while True:
            lines = [len(wrap(point, box_width, size, bold)) for point in points]
            if max(lines) <= max_lines:
                return size, lines
            if size <= smallest:
                raise SpecError("slide_text_too_long")
            size = max(smallest, size - 0.5)

    def route(self, slide, points):
        """The parts of the talk in order, on the side the artwork otherwise takes: a numbered circle for each
        part, joined top to bottom, with the part's name beside it."""
        panel_left = 7.55
        self.shape(slide, "rect", self.x(panel_left, WIDTH - panel_left), 0, WIDTH - panel_left, HEIGHT, ROUTE_PANEL,
                   name="Route panel")
        left = panel_left + 0.6
        text_left = left + MARKER + 0.3
        inner = WIDTH - MARGIN - text_left
        size, lines = self.marked_size(points, inner, 22.0, 16.0, 2, False)
        tallest = max(max(MARKER, count * size * LINE / 72) for count in lines)
        pitch = min(1.55, (4.9 - tallest) / (len(points) - 1))
        first = HEIGHT / 2 - (len(points) - 1) * pitch / 2
        markers = []
        for index, (point, count) in enumerate(zip(points, lines)):
            center = first + index * pitch
            markers.append(self.marker(slide, index + 1, self.x(left, MARKER), center - MARKER / 2, False,
                                       "Route marker"))
            height = count * size * LINE / 72 + 0.04
            self.text(slide, point, self.x(text_left, inner), center - height / 2, inner, height, size, "FFFFFF",
                      anchor="middle", name="Route point", balance=True)
        for earlier, later in zip(markers, markers[1:]):
            self.join(slide, earlier, later, True, "Route line")

    def closing_actions_slide(self, slide_spec):
        """The closing line, large, on the light side; under it, on a navy band, the actions the talk ends on,
        numbered and joined in reading order."""
        slide = self.new_slide(slide_spec.notes)
        points = slide_spec.points
        gap = 0.5
        column = (CONTENT - gap * (len(points) - 1)) / len(points)
        size, lines = self.marked_size(points, column, 24.0, 15.0, 3, True)
        text_height = max(lines) * size * LINE / 72
        band = 0.55 + MARKER + 0.3 + text_height + 0.6
        band_top = HEIGHT - band
        self.shape(slide, "rect", 0, band_top, WIDTH, band, NAVY, name="Action band")
        markers = []
        for index, (point, count) in enumerate(zip(points, lines)):
            left = MARGIN + index * (column + gap)
            markers.append(self.marker(slide, index + 1, self.x(left, MARKER), band_top + 0.55, True,
                                       "Action marker"))
            self.text(slide, point, self.x(left, column), band_top + 0.55 + MARKER + 0.3, column,
                      count * size * LINE / 72 + 0.04, size, "FFFFFF", bold=True, name="Action", balance=True)
        for earlier, later in zip(markers, markers[1:]):
            self.join(slide, earlier, later, False, "Action line")
        reading = 10.8
        area_top, area_bottom = 0.9, band_top - 0.5
        sub_fit = fit(slide_spec.subtitle, reading, 0.8, 22, 15, max_lines=2) if slide_spec.subtitle else None
        below = sub_fit.height() + 0.3 if sub_fit else 0.0
        title_fit = fit(slide_spec.title, reading, area_bottom - area_top - below, 44, 28, bold=True, spacing=0.9,
                        max_lines=3)
        block = title_fit.height(0.9) + below
        top = area_top + (area_bottom - area_top - block) / 2
        self.shape(slide, "rect", self.x(MARGIN, 0.6), top - 0.32, 0.6, 0.07, BLUE, name="Accent rule")
        self.text(slide, slide_spec.title, self.x(MARGIN, reading), top, reading, title_fit.height(0.9) + 0.05,
                  title_fit.size, NAVY, bold=True, name="Title", balance=True, spacing=0.9)
        if sub_fit:
            self.text(slide, slide_spec.subtitle, self.x(MARGIN, reading), top + title_fit.height(0.9) + 0.3,
                      reading, sub_fit.height() + 0.05, sub_fit.size, MUTED, name="Subtitle", balance=True)

    def section_slide(self, slide_spec):
        self.sections += 1
        self.section = slide_spec.title
        slide = self.new_slide(slide_spec.notes)
        self.background(slide, NAVY)
        self.text(slide, f"{self.sections:02d}", self.x(MARGIN, 2.0), 2.0, 2.0, 0.6, 30, LIGHT_BLUE, bold=True,
                  name="Number")
        title_fit = fit(slide_spec.title, 10.0, 2.0, 44, 28, bold=True, spacing=0.92, max_lines=3)
        self.text(slide, slide_spec.title, self.x(MARGIN, 10.0), 2.85, 10.0, title_fit.height(0.92) + 0.05,
                  title_fit.size, "FFFFFF", bold=True, name="Title", balance=True, spacing=0.92)
        if slide_spec.subtitle:
            sub_fit = fit(slide_spec.subtitle, 10.0, 1.2, 20, 15, max_lines=3)
            self.text(slide, slide_spec.subtitle, self.x(MARGIN, 10.0), 2.85 + title_fit.height(0.92) + 0.3, 10.0,
                      sub_fit.height() + 0.05, sub_fit.size, COVER_TEXT, name="Subtitle", balance=True)
        self.footer(slide, dark=True)

    def bullets(self, slide, points, left, top, box_width, box_height, largest, smallest, name="Point"):
        indent = 0.36
        size, lines = fit_all(points, box_width - indent, box_height, largest, smallest, gap=0.9)
        cursor = top
        for point, count in zip(points, lines):
            line_height = size * LINE / 72
            dot = size * 0.32 / 72
            dot_left = left if not self.rtl else left + box_width - dot
            self.shape(slide, "oval", dot_left, cursor + line_height / 2 - dot / 2, dot, dot, BLUE,
                       name=name + " marker")
            text_left = left + indent if not self.rtl else left
            self.text(slide, point, text_left, cursor, box_width - indent, count * line_height + 0.04, size, BODY,
                      name=name)
            cursor += count * line_height + 0.9 * size / 72
        return cursor

    def points_slide(self, slide_spec):
        slide = self.new_slide(slide_spec.notes)
        top = self.frame(slide, slide_spec.title)
        column = CONTENT if any(width(p, 22) > 5.0 for p in slide_spec.points) else 8.6
        if slide_spec.lead:
            # The lead gives way first: the largest lead size that still leaves the list room to fit.
            largest = 22
            while True:
                lead_fit = fit(slide_spec.lead, CONTENT, 1.1, largest, 16, max_lines=3)
                body = top + lead_fit.height() + 0.35
                try:
                    fit_all(slide_spec.points, column - 0.36, BODY_BOTTOM - body, 24, 13, gap=0.9)
                    break
                except SpecError:
                    if lead_fit.size <= 16:
                        raise
                    largest = lead_fit.size - 0.5
            self.text(slide, slide_spec.lead, MARGIN, top, CONTENT, lead_fit.height() + 0.05, lead_fit.size, MUTED,
                      name="Lead", balance=True)
            top = body
        self.bullets(slide, slide_spec.points, self.x(MARGIN, column), top, column, BODY_BOTTOM - top, 24, 13)

    def columns_slide(self, slide_spec):
        slide = self.new_slide(slide_spec.notes)
        top = self.frame(slide, slide_spec.title)
        gap = 0.4
        card = (CONTENT - gap) / 2
        height = BODY_BOTTOM - top
        inner = card - 0.7
        sizes = []
        for column in (slide_spec.left, slide_spec.right):
            size, _ = fit_all(column.points, inner - 0.36, height - 1.35, 20, 13, gap=0.9)
            sizes.append(size)
        size = min(sizes)
        for index, column in enumerate((slide_spec.left, slide_spec.right)):
            left = self.x(MARGIN + index * (card + gap), card)
            self.shape(slide, "round", left, top, card, height, PAPER if index else BLUE_SOFT, name="Card")
            self.shape(slide, "rect", left + 0.35 if not self.rtl else left + card - 0.8, top + 0.35, 0.45, 0.05,
                       BLUE if index == 0 else NAVY, name="Card rule")
            heading_fit = fit(column.heading, inner, 0.5, 22, 15, bold=True, max_lines=1)
            self.text(slide, column.heading, left + 0.35, top + 0.5, inner, 0.45, heading_fit.size, NAVY, bold=True,
                      name="Card heading")
            self.bullets(slide, column.points, left + 0.35, top + 1.15, inner, height - 1.35, size, size)

    def metrics_slide(self, slide_spec):
        slide = self.new_slide(slide_spec.notes)
        top = self.frame(slide, slide_spec.title)
        count = len(slide_spec.metrics)
        gap = 0.3
        card = (CONTENT - gap * (count - 1)) / count
        inner = card - 0.6
        value_size = min(fit(m.value, inner, 1.0, 54 if count <= 3 else 46, 26, bold=True, max_lines=1).size
                         for m in slide_spec.metrics)
        label_size = min(fit(m.label.upper(), inner, 0.48, 14, 10, max_lines=2).size for m in slide_spec.metrics)
        detail_size = min([fit(m.detail, inner - 0.25, 0.6, 15, 11, max_lines=2).size
                           for m in slide_spec.metrics if m.detail] or [15])
        height = 2.5
        card_top = top + 0.3 if slide_spec.note else top + (BODY_BOTTOM - top - height) / 2 - 0.2
        for index, metric in enumerate(slide_spec.metrics):
            left = self.x(MARGIN + index * (card + gap), card)
            self.shape(slide, "round", left, card_top, card, height, "FFFFFF", line=(1.0, HAIR), name="Metric card")
            self.shape(slide, "rect", left, card_top + height - 0.07, card, 0.07, BLUE, name="Metric rule")
            self.text(slide, metric.label.upper(), left + 0.3, card_top + 0.3, inner, 0.48, label_size, MUTED,
                      name="Metric label")
            self.text(slide, metric.value, left + 0.3, card_top + 0.8, inner, value_size * LINE / 72 + 0.05,
                      value_size, NAVY, bold=True, name="Metric value")
            if metric.detail:
                mark, color = TRENDS.get(metric.trend, ("", MUTED))
                self.text(slide, mark + metric.detail, left + 0.3, card_top + 0.85 + value_size * LINE / 72, inner,
                          0.6, detail_size, color, name="Metric detail")
        if slide_spec.note:
            note_fit = fit(slide_spec.note, CONTENT, BODY_BOTTOM - card_top - height - 0.4, 18, 13, max_lines=3)
            self.text(slide, slide_spec.note, MARGIN, card_top + height + 0.4, CONTENT, note_fit.height() + 0.05,
                      note_fit.size, MUTED, name="Note")

    def chart_slide(self, slide_spec):
        slide = self.new_slide(slide_spec.notes)
        top = self.frame(slide, slide_spec.title)
        chart_width = CONTENT if not slide_spec.takeaway else 7.85
        self.native_chart(slide, slide_spec.chart, self.x(MARGIN, chart_width), top - 0.1, chart_width,
                          BODY_BOTTOM - top + 0.1)
        if slide_spec.takeaway:
            left = MARGIN + chart_width + 0.45
            panel = WIDTH - MARGIN - left
            self.shape(slide, "rect", self.x(left, 0.06), top + 0.2, 0.06, BODY_BOTTOM - top - 0.4, BLUE,
                       name="Takeaway rule")
            self.text(slide, "KEY TAKEAWAY", self.x(left + 0.35, panel - 0.35), top + 0.25, panel - 0.35, 0.3, 12,
                      BLUE_DEEP, bold=True, name="Takeaway label")
            take_fit = fit(slide_spec.takeaway, panel - 0.35, BODY_BOTTOM - top - 1.1, 26, 16, spacing=1.0)
            self.text(slide, slide_spec.takeaway, self.x(left + 0.35, panel - 0.35), top + 0.7, panel - 0.35,
                      take_fit.height() + 0.05, take_fit.size, NAVY, name="Takeaway", balance=True)

    def native_chart(self, slide, chart_spec, left, top, box_width, box_height):
        from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION, XL_MARKER_STYLE
        from pptx.util import Inches, Pt
        from . import charts as chart_math
        kinds = {"column": XL_CHART_TYPE.COLUMN_CLUSTERED, "bar": XL_CHART_TYPE.BAR_CLUSTERED,
                 "stacked": XL_CHART_TYPE.COLUMN_STACKED, "line": XL_CHART_TYPE.LINE_MARKERS,
                 "area": XL_CHART_TYPE.AREA, "donut": XL_CHART_TYPE.DOUGHNUT}
        data = _chart_data()
        data.categories = list(chart_spec.categories)
        known = [v for s in chart_spec.series for v in s.values if v is not None]
        if chart_spec.kind == "stacked":
            totals = [sum(s.values[i] or 0.0 for s in chart_spec.series) for i in range(len(chart_spec.categories))]
            low, high, step = chart_math.nice_scale(min(0.0, min(totals)), max(totals))
        else:  # The document charts' scale: zero for bars and areas, fitted to the band for a line.
            low, high, step = chart_math.nice_scale(min(known), max(known), zero=chart_spec.kind != "line")
        decimals = 0 if all(float(v).is_integer() for v in known) and step >= 1 else (1 if step >= 0.1 else 2)
        def literal(affix):  # Quoted text in a number format; a quote mark itself must be escaped instead.
            if not affix:
                return ""
            return "".join("\\" + char for char in affix) if '"' in affix else f'"{affix}"'

        def styled(places):
            body = "#,##0" + ("." + "0" * places if places else "")
            return literal(chart_spec.prefix) + body + literal(chart_spec.suffix)

        number_format = styled(decimals)                       # Values, as precise as the data.
        axis_format = styled(0 if step >= 1 else (1 if step >= 0.1 else 2))  # Ticks, as precise as the step.
        for series in chart_spec.series:
            data.add_series(series.name, list(series.values), number_format)
        frame = slide.shapes.add_chart(kinds[chart_spec.kind], Inches(left), Inches(top), Inches(box_width),
                                       Inches(box_height), data)
        frame.name = "Chart"
        self.note_box("Chart", left, top, box_width, box_height)
        chart = frame.chart
        chart.has_title = False  # The slide title names the chart; PowerPoint would repeat the series name.
        chart.font.name = FONT
        chart.font.size = Pt(13)
        chart.font.color.rgb = self._color(MUTED)
        multi = len(chart_spec.series) > 1 or chart_spec.kind == "donut"
        chart.has_legend = multi
        if multi:
            chart.legend.position = XL_LEGEND_POSITION.RIGHT if chart_spec.kind == "donut" else \
                XL_LEGEND_POSITION.BOTTOM
            chart.legend.include_in_layout = False
            chart.legend.font.size = Pt(13)
        plot = chart.plots[0]
        if chart_spec.kind == "donut":
            series = plot.series[0]
            for index, point in enumerate(series.points):
                point.format.fill.solid()
                point.format.fill.fore_color.rgb = self._color(SERIES[index % len(SERIES)])
                point.format.line.color.rgb = self._color("FFFFFF")
            plot.has_data_labels = True
            labels = plot.data_labels
            labels.show_percentage, labels.show_value, labels.number_format_is_linked = True, False, False
            labels.number_format = "0%"
            labels.font.size, labels.font.color.rgb, labels.font.bold = Pt(13), self._color("FFFFFF"), True
            hole = plot._element.find("{http://schemas.openxmlformats.org/drawingml/2006/chart}holeSize")
            if hole is not None:
                hole.set("val", "58")
            return
        if chart_spec.kind in ("column", "bar", "stacked"):
            plot.gap_width = 70 if len(chart_spec.series) > 1 else 55
            if chart_spec.kind != "stacked":
                plot.overlap = -8 if len(chart_spec.series) > 1 else 0
        for index, series in enumerate(plot.series):
            color = self._color(SERIES[index % len(SERIES)])
            if chart_spec.kind in ("line",):
                series.format.line.color.rgb = color
                series.format.line.width = Pt(2.75)
                series.smooth = False
                series.marker.style = XL_MARKER_STYLE.CIRCLE
                series.marker.size = 7
                series.marker.format.fill.solid()
                series.marker.format.fill.fore_color.rgb = self._color("FFFFFF")
                series.marker.format.line.color.rgb = color
                series.marker.format.line.width = Pt(2)
            else:
                series.format.fill.solid()
                series.format.fill.fore_color.rgb = color
                series.format.line.fill.background()
                if chart_spec.kind == "area" and len(chart_spec.series) > 1:
                    from pptx.oxml.ns import qn
                    solid = series.format.fill._xPr.find(qn("a:solidFill"))
                    if solid is not None and len(solid):
                        alpha = solid[0].makeelement(qn("a:alpha"), {"val": "75000"})
                        solid[0].append(alpha)
        if len(chart_spec.series) == 1 and len(chart_spec.categories) <= 12 and chart_spec.kind != "area":
            plot.has_data_labels = True
            labels = plot.data_labels
            labels.number_format, labels.number_format_is_linked = number_format, False
            labels.font.size, labels.font.color.rgb, labels.font.bold = Pt(13), self._color(INK), True
            labels.position = XL_LABEL_POSITION.OUTSIDE_END if chart_spec.kind in ("column", "bar") \
                else XL_LABEL_POSITION.ABOVE
        value_axis, category_axis = chart.value_axis, chart.category_axis
        value_axis.has_major_gridlines = True
        value_axis.major_gridlines.format.line.color.rgb = self._color(HAIR)
        value_axis.major_gridlines.format.line.width = Pt(0.75)
        value_axis.format.line.fill.background()
        value_axis.tick_labels.number_format, value_axis.tick_labels.number_format_is_linked = axis_format, False
        value_axis.minimum_scale, value_axis.maximum_scale, value_axis.major_unit = low, high, step
        value_axis.tick_labels.font.size = Pt(12)
        if len(chart_spec.series) == 1 and len(chart_spec.categories) <= 12 and chart_spec.kind in ("column", "bar"):
            value_axis.visible = False  # The bars carry their own labels; the axis would repeat them.
            value_axis.has_major_gridlines = False
        category_axis.format.line.color.rgb = self._color(RULE)
        category_axis.tick_labels.font.size = Pt(12)
        category_axis.has_major_gridlines = False
        from pptx.enum.chart import XL_TICK_LABEL_POSITION, XL_TICK_MARK
        category_axis.major_tick_mark = XL_TICK_MARK.NONE
        category_axis.tick_label_position = XL_TICK_LABEL_POSITION.LOW
        if chart_spec.kind == "bar":
            category_axis.reverse_order = True
        value_axis.major_tick_mark = XL_TICK_MARK.NONE

    def table_slide(self, slide_spec):
        from pptx.util import Inches
        slide = self.new_slide(slide_spec.notes)
        top = self.frame(slide, slide_spec.title)
        columns = len(slide_spec.header)
        rows = [slide_spec.header] + list(slide_spec.rows)
        size = 18.0
        while True:
            padding = size / 75  # 0.24 in at 18 pt: the cell's air shrinks with its type.
            numeric = [align == "right" for align in slide_spec.align]
            strong = [r == 0 or (slide_spec.total_row and r == len(rows) - 1) for r in range(len(rows))]
            natural = []
            for i in range(columns):
                if numeric[i]:  # Numbers on one line; the header only needs its longest word.
                    widest = max([width(row[i], size, strong[r]) for r, row in enumerate(rows) if r] +
                                 [width(word, size, True) for word in rows[0][i].split()])
                else:
                    widest = max(width(row[i], size, strong[r]) for r, row in enumerate(rows))
                natural.append(widest + 2 * padding + CELL_SLACK + TEXT_SLACK)
            fixed = sum(w for w, n in zip(natural, numeric) if n)
            text_columns = [i for i in range(columns) if not numeric[i]]
            room = CONTENT - fixed
            if text_columns:
                share = sum(natural[i] for i in text_columns)
                widths = [natural[i] if numeric[i] else max(1.2, room * natural[i] / share) for i in range(columns)]
            else:
                widths = [CONTENT * w / sum(natural) for w in natural]
            scale = CONTENT / sum(widths)
            widths = [w * scale for w in widths]
            inner = [w - 2 * padding - CELL_SLACK for w in widths]
            heights = [max(len(wrap(row[i], inner[i], size, strong[r])) for i in range(columns))
                       * size * LINE / 72 + 0.24 for r, row in enumerate(rows)]
            fits = sum(heights) <= BODY_BOTTOM - top and all(
                width(row[i], size, strong[r]) <= inner[i] - TEXT_SLACK or not numeric[i] or r == 0
                for r, row in enumerate(rows) for i in range(columns))
            if fits:
                break
            if size <= 11:
                raise SpecError("slide_text_too_long")
            size -= 0.5
        shape = slide.shapes.add_table(len(rows), columns, Inches(MARGIN), Inches(top), Inches(CONTENT),
                                       Inches(sum(heights)))
        shape.name = "Table"
        self.note_box("Table", MARGIN, top, CONTENT, sum(heights))
        table = shape.table
        table.first_row = True
        table.horz_banding = False
        if self.rtl:
            table._tbl.tblPr.set("rtl", "1")  # The first column on the right.
        for i, column_width in enumerate(widths):
            table.columns[i].width = Inches(column_width)
        last = len(rows) - 1
        from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
        for r, row in enumerate(rows):
            table.rows[r].height = Inches(heights[r])
            for i, value in enumerate(row):
                cell = table.cell(r, i)
                header, total = r == 0, slide_spec.total_row and r == last
                cell.fill.solid()
                cell.fill.fore_color.rgb = self._color(NAVY if header else (PAPER if total else "FFFFFF"))
                cell.margin_left = cell.margin_right = Inches(padding)
                cell.margin_top = cell.margin_bottom = Inches(0.08)
                cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                paragraph = cell.text_frame.paragraphs[0]
                # Numbers align to the cell's far edge, text to its reading edge; both mirror for right to left.
                paragraph.alignment = PP_ALIGN.RIGHT if numeric[i] != self.rtl else PP_ALIGN.LEFT
                if self.rtl:
                    paragraph._p.get_or_add_pPr().set("rtl", "1")
                run = paragraph.add_run()
                run.text = value
                self.font(run.font, size * (0.9 if header else 1.0), "FFFFFF" if header else (INK if total or i == 0
                                                                                               else BODY),
                          bold=header or total)
                self.cell_border(cell, bottom=(1.5, NAVY) if (header or total or (slide_spec.total_row and
                                                                                   r == last - 1))
                                 else (0.75, HAIR))

    def cell_border(self, cell, bottom):
        from pptx.oxml.ns import qn
        tc_pr = cell._tc.get_or_add_tcPr()
        for side in ("a:lnL", "a:lnR", "a:lnT", "a:lnB"):
            existing = tc_pr.find(qn(side))
            if existing is not None:
                tc_pr.remove(existing)
        for side in ("a:lnL", "a:lnR", "a:lnT"):
            line = tc_pr.makeelement(qn(side), {"w": "0"})
            line.append(line.makeelement(qn("a:noFill"), {}))
            tc_pr.insert(0, line) if side == "a:lnL" else tc_pr.append(line)
        line = tc_pr.makeelement(qn("a:lnB"), {"w": str(int(bottom[0] * 12700))})
        solid = line.makeelement(qn("a:solidFill"), {})
        solid.append(solid.makeelement(qn("a:srgbClr"), {"val": bottom[1]}))
        line.append(solid)
        tc_pr.append(line)
        # Schema order: lnL, lnR, lnT, lnB, then fill.
        children = list(tc_pr)
        order = {qn("a:lnL"): 0, qn("a:lnR"): 1, qn("a:lnT"): 2, qn("a:lnB"): 3}
        for child in children:
            tc_pr.remove(child)
        for child in sorted(children, key=lambda c: order.get(c.tag, 10)):
            tc_pr.append(child)

    def quote_slide(self, slide_spec):
        slide = self.new_slide(slide_spec.notes)
        self.background(slide, PAPER)
        top = 2.35
        self.text(slide, "“", self.x(MARGIN - 0.05, 1.5), 0.9, 1.5, top - 0.9, 140, BLUE, bold=True,
                  name="Quote mark")
        quote_fit = fit(slide_spec.quote, 10.6, 3.2, 38, 24, spacing=1.0)
        column = self.x(MARGIN + 0.15, 10.6)
        self.text(slide, slide_spec.quote, column, top, 10.6, quote_fit.height() + 0.05, quote_fit.size, NAVY,
                  name="Quote", balance=True)
        if slide_spec.attribution:
            attribution = "— " + slide_spec.attribution
            by_fit = fit(attribution, 10.6, 0.65, 18, 14, max_lines=2)
            self.text(slide, attribution, column, top + quote_fit.height() + 0.4, 10.6, by_fit.height() + 0.05,
                      by_fit.size, MUTED, name="Attribution")
        self.footer(slide)

    def timeline_slide(self, slide_spec):
        slide = self.new_slide(slide_spec.notes)
        top = self.frame(slide, slide_spec.title)
        count = len(slide_spec.steps)
        slot = CONTENT / count
        circle = 0.62
        line_y = top + 0.75
        self.shape(slide, "rect", MARGIN + slot / 2, line_y - 0.015, slot * (count - 1), 0.03, RULE, name="Line")
        inner = slot - 0.3
        title_size = min(fit(s.title, inner, 0.85, 20, 13, bold=True, max_lines=2).size for s in slide_spec.steps)
        text_size = min([fit(s.text, inner, BODY_BOTTOM - line_y - 1.6, 16, 11).size
                         for s in slide_spec.steps if s.text] or [16])
        for index, step in enumerate(slide_spec.steps):
            center = MARGIN + slot * (index + 0.5)
            center = WIDTH - center if self.rtl else center
            self.shape(slide, "oval", center - circle / 2, line_y - circle / 2, circle, circle, BLUE, name="Step")
            self.text(slide, str(index + 1), center - circle / 2, line_y - circle / 2, circle, circle, 18, "FFFFFF",
                      bold=True, align="center", anchor="middle", name="Step number")
            title_lines = len(wrap(step.title, inner, title_size, True))
            self.text(slide, step.title, center - inner / 2, line_y + 0.6, inner,
                      title_lines * title_size * LINE / 72 + 0.05, title_size, NAVY, bold=True, align="center",
                      name="Step title")
            if step.text:
                lines = len(wrap(step.text, inner, text_size))
                self.text(slide, step.text, center - inner / 2, line_y + 0.75 + title_lines * title_size * LINE / 72,
                          inner, lines * text_size * LINE / 72 + 0.05, text_size, BODY, align="center",
                          name="Step text")

    def statement_slide(self, slide_spec):
        if slide_spec.support:
            return self.grounded_statement_slide(slide_spec)
        slide = self.new_slide(slide_spec.notes)
        column = 10.4
        text_fit = fit(slide_spec.text, column, 3.6, 48, 30, bold=True, spacing=0.95)
        height = text_fit.height(0.95)
        top = (HEIGHT - height) / 2 - 0.2
        left = self.x(MARGIN, column)
        if slide_spec.eyebrow:
            self.text(slide, self.clip(slide_spec.eyebrow.upper(), column, 15, bold=True), left, top - 0.65, column,
                      0.35, 15, BLUE_DEEP, bold=True, name="Eyebrow")
        self.shape(slide, "rect", self.x(MARGIN, 0.6), top - 0.22, 0.6, 0.07, BLUE, name="Accent rule")
        self.text(slide, slide_spec.text, left, top, column, height + 0.05, text_fit.size, NAVY, bold=True,
                  name="Statement", balance=True, spacing=0.95)
        self.footer(slide)

    # --- diagrams ---------------------------------------------------------------------------
    # A diagram is drawn from native shapes: each box carries its own text (so a box and its words move
    # together when the customer edits the slide), and every arrow is a connector glued to the boxes it
    # joins, so it follows them when they are moved.

    @staticmethod
    def node_height(node, inner, size, detail):
        """Inches a diagram box needs for its label and detail at these sizes, margins included."""
        needed = len(wrap(node.label, inner, size, True)) * size * LINE / 72
        if node.detail:
            needed += DETAIL_GAP / 72 + len(wrap(node.detail, inner, detail)) * detail * LINE / 72
        return needed + 2 * NODE_PAD_Y

    def node_sizes(self, nodes, box_width, box_height, largest=20.0, smallest=13.0):
        """One label size for every box of a diagram (and a detail size three quarters of it), the largest
        at which each box's text fits; and the height the fullest box then needs."""
        inner = box_width - 2 * NODE_PAD_X
        size = largest
        while True:
            detail = max(11.0, round(size * 0.75 * 2) / 2)
            needed = max(self.node_height(node, inner, size, detail) for node in nodes)
            if needed <= box_height:
                return size, detail, needed
            if size <= smallest:
                raise SpecError("slide_text_too_long")
            size = max(smallest, size - 0.5)

    def node(self, slide, node, left, top, box_width, box_height, size, detail, fill=BLUE_SOFT, name="Box"):
        from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
        from pptx.util import Inches, Pt
        dark = node.emphasis or fill == NAVY
        shape = self.shape(slide, "round", left, top, box_width, box_height, NAVY if node.emphasis else fill,
                           name=name)
        frame = shape.text_frame
        frame.word_wrap = True
        frame.auto_size = MSO_AUTO_SIZE.NONE
        frame.margin_left = frame.margin_right = Inches(NODE_PAD_X)
        frame.margin_top = frame.margin_bottom = Inches(NODE_PAD_Y)
        frame.vertical_anchor = MSO_ANCHOR.MIDDLE
        parts = [(node.label, size, True, "FFFFFF" if dark else NAVY)]
        if node.detail:
            parts.append((node.detail, detail, False, COVER_TEXT if dark else BODY))
        for index, (text, text_size, bold, color) in enumerate(parts):
            paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            paragraph.alignment = PP_ALIGN.CENTER
            if index:
                paragraph.space_before = Pt(DETAIL_GAP)
            if self.rtl:
                paragraph._p.get_or_add_pPr().set("rtl", "1")
            run = paragraph.add_run()
            run.text = text
            self.font(run.font, text_size, color, bold)
        return shape

    def arrowhead(self, line):
        from pptx.oxml.ns import qn
        ln = line._get_or_add_ln()
        ln.append(ln.makeelement(qn("a:tailEnd"), {"type": "triangle", "w": "med", "len": "med"}))

    def arrow(self, slide, start, end, name="Arrow"):
        """A straight connector glued from start's trailing side to end's leading side (the sides mirror for
        right to left). The layouts place the two boxes level, so the arrow is horizontal."""
        from pptx.enum.shapes import MSO_CONNECTOR
        from pptx.util import Pt
        connector = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, 0, 0, 0, 0)
        leaving, entering = (1, 3) if self.rtl else (3, 1)  # Connection sites: 1 left, 3 right.
        connector.begin_connect(start, leaving)
        connector.end_connect(end, entering)
        connector.name = name
        connector.line.color.rgb = self._color(ARROW)
        connector.line.width = Pt(2)
        self.arrowhead(connector.line)
        self.note_box(name, inches_of(connector.left), inches_of(connector.top), inches_of(connector.width),
                      inches_of(connector.height))
        return connector

    def return_connector(self, slide, start, end, depth, name="Return path"):
        """A connector glued from start's bottom (connection site 2 of a rounded rectangle) to end's bottom,
        routed down by depth, across, and back up into end, with the arrowhead at end: a loop's way back.

        Both ends are on one level, so the route is a U-turn, which DrawingML draws as an elbow connector
        (bentConnector3) turned a quarter clockwise. Its preset path runs (l,t) -> (x1,t) -> (x1,b) -> (r,b)
        with x1 = w * adj1 / 100000 and adj1 unclamped (ECMA-376 presetShapeDefinitions); turned, its width
        runs downwards and its height across. The width is kept to 0.1 pt, so each end lies within 0.05 pt of
        its connection point, and adj1 carries the path down to the floor. A vertical flip makes it run to the
        right, for a right-to-left deck. Both ends are glued (stCxn, endCxn), which is what lets PowerPoint
        keep them on the steps when one is moved; that has not yet been seen in PowerPoint itself."""
        from pptx.enum.shapes import MSO_CONNECTOR
        from pptx.oxml.ns import qn
        from pptx.util import Inches, Pt
        level = start.top + start.height                     # The steps share one top and one height.
        begin_x, end_x = start.left + start.width // 2, end.left + end.width // 2
        span = abs(begin_x - end_x)
        connector = slide.shapes.add_connector(MSO_CONNECTOR.ELBOW, begin_x, level, end_x, level)
        connector._connect_begin_to(start, 2)
        connector._connect_end_to(end, 2)
        xfrm = connector._element.spPr.find(qn("a:xfrm"))
        for flip in ("flipH", "flipV"):
            xfrm.attrib.pop(flip, None)
        xfrm.set("rot", "5400000")                           # A quarter turn clockwise.
        if end_x > begin_x:
            xfrm.set("flipV", "1")                           # Across to the right instead of the left.
        connector.left = (begin_x + end_x) // 2 - U_TURN_WIDTH // 2      # Turned about its centre, which is
        connector.top = level - span // 2                                # midway between the two ends.
        connector.width, connector.height = U_TURN_WIDTH, span
        geometry = connector._element.spPr.find(qn("a:prstGeom"))
        guides = geometry.find(qn("a:avLst"))
        if guides is None:
            guides = geometry.makeelement(qn("a:avLst"), {})
            geometry.append(guides)
        guides.append(guides.makeelement(qn("a:gd"), {
            "name": "adj1", "fmla": f"val {round((Inches(depth) + U_TURN_WIDTH / 2) * 100000 / U_TURN_WIDTH)}"}))
        connector.name = name
        connector.line.color.rgb = self._color(BLUE_DEEP)    # The way back, in the accent: what the loop is about.
        connector.line.width = Pt(2.25)
        self.arrowhead(connector.line)
        return connector

    def caption(self, slide, text, bottom):
        """A diagram's one-sentence reading, under it, marked by a short accent bar. Returns its top."""
        cap_fit = fit(text, CONTENT - 0.3, 1.0, 20, 14, max_lines=2)
        height = cap_fit.height() + 0.05
        top = bottom - height
        self.shape(slide, "rect", self.x(MARGIN, 0.06), top + 0.03, 0.06, height - 0.06, BLUE, name="Caption rule")
        self.text(slide, text, self.x(MARGIN + 0.3, CONTENT - 0.3), top, CONTENT - 0.3, height, cap_fit.size, NAVY,
                  name="Caption", balance=True)
        return top

    def diagram_slide(self, slide_spec):
        slide = self.new_slide(slide_spec.notes)
        top = self.frame(slide, slide_spec.title)
        bottom = BODY_BOTTOM
        if slide_spec.caption:
            bottom = self.caption(slide, slide_spec.caption, BODY_BOTTOM) - 0.3
        if slide_spec.flow:
            self.flow(slide, slide_spec.flow, top, bottom)
        else:
            self.cycle(slide, slide_spec.cycle, top, bottom)

    def flow(self, slide, rows, top, bottom):
        """One or two rows of boxes, each read in order with an arrow from every box to the next. Both rows
        share one box size and one grid, so a step lines up with the step of the other row it answers."""
        label_height = 0.36 if any(row.label for row in rows) else 0.0
        row_gap = 0.4
        columns = max(len(row.steps) for row in rows)
        box_width = min(3.0, (CONTENT - 0.8 * (columns - 1)) / columns)
        gap = (CONTENT - columns * box_width) / (columns - 1)
        room = (bottom - top - label_height * len(rows) - row_gap * (len(rows) - 1)) / len(rows)
        size, detail, needed = self.node_sizes([node for row in rows for node in row.steps], box_width,
                                               min(1.9, room), largest=22.0)
        box_height = min(room, max(needed + 0.3, 1.3))  # Air around the text, never past the row's room.
        used = len(rows) * (label_height + box_height) + row_gap * (len(rows) - 1)
        cursor = top + max(0.0, (bottom - top - used) / 2 - 0.1)
        for index, row in enumerate(rows):
            if index:
                self.shape(slide, "rect", MARGIN, cursor - row_gap / 2, CONTENT, 0.01, HAIR, name="Row rule")
            if row.label:
                self.text(slide, self.clip(row.label.upper(), CONTENT, 13, bold=True), self.x(MARGIN, CONTENT),
                          cursor, CONTENT, 0.28, 13, BLUE_DEEP, bold=True, name="Row label")
            cursor += label_height
            boxes = [self.node(slide, node, self.x(MARGIN + s * (box_width + gap), box_width), cursor, box_width,
                               box_height, size, detail) for s, node in enumerate(row.steps)]
            for earlier, later in zip(boxes, boxes[1:]):
                self.arrow(slide, earlier, later)
            cursor += box_height + row_gap

    def cycle(self, slide, cycle, top, bottom):
        """Steps that repeat, on a shaded panel with a return path under them, with what leads into the loop
        before it and what follows it after."""
        steps = list(cycle.steps)
        outside = [node for node in (cycle.before, cycle.after) if node is not None]
        pad, step_gap, outer_gap = 0.3, 0.6, 0.55
        count = len(steps) + len(outside)
        box_width = min(2.6, (CONTENT - (len(steps) - 1) * step_gap - 2 * pad - outer_gap * len(outside)) / count)
        path_depth, label_height = 0.5, 0.34
        tail = 0.08 + label_height + 0.2 if cycle.repeat else pad  # Under the path: its label, then the panel's edge.
        room = bottom - top - pad - path_depth - tail - 0.1
        size, detail, needed = self.node_sizes(steps + outside, box_width, min(2.0, room))
        box_height = min(room, max(needed + 0.24, 1.55))
        panel_width = len(steps) * box_width + (len(steps) - 1) * step_gap + 2 * pad
        panel_height = pad + box_height + path_depth + tail
        span = panel_width + (box_width + outer_gap) * len(outside)
        left = MARGIN + (CONTENT - span) / 2
        panel_top = top + max(0.0, (bottom - top - panel_height) / 2 - 0.1)
        box_top = panel_top + pad
        before = after = None
        if cycle.before is not None:
            before = self.node(slide, cycle.before, self.x(left, box_width), box_top, box_width, box_height, size,
                               detail)
            left += box_width + outer_gap
        self.shape(slide, "round", self.x(left, panel_width), panel_top, panel_width, panel_height,
                           BLUE_SOFT, name="Loop panel")
        boxes = [self.node(slide, node, self.x(left + pad + i * (box_width + step_gap), box_width), box_top,
                           box_width, box_height, size, detail, fill="FFFFFF", name="Step box")
                 for i, node in enumerate(steps)]
        if cycle.after is not None:
            after = self.node(slide, cycle.after, self.x(left + panel_width + outer_gap, box_width), box_top,
                              box_width, box_height, size, detail)
        if before is not None:
            self.arrow(slide, before, boxes[0], name="Into the loop")
        for earlier, later in zip(boxes, boxes[1:]):
            self.arrow(slide, earlier, later)
        if after is not None:
            self.arrow(slide, boxes[-1], after, name="Out of the loop")
        # The return path: down from the last step, back under the steps, up into the first, glued to both.
        floor = box_top + box_height + path_depth
        last_x = inches_of(boxes[-1].left + boxes[-1].width / 2)
        first_x = inches_of(boxes[0].left + boxes[0].width / 2)
        self.return_connector(slide, boxes[-1], boxes[0], path_depth)
        self.note_box("Return path", min(first_x, last_x), box_top + box_height, abs(last_x - first_x), path_depth)
        if cycle.repeat:  # Under the path, in its colour, so it names the way back without breaking it.
            label_width = min(abs(last_x - first_x), width(cycle.repeat, 14, True) + 0.3)
            label_fit = fit(cycle.repeat, label_width, label_height, 14, 11, bold=True, max_lines=1)
            self.text(slide, cycle.repeat, (first_x + last_x) / 2 - label_width / 2, floor + 0.08, label_width,
                      label_height, label_fit.size, BLUE_DEEP, bold=True, align="center", name="Repeat label")

    # --- editorial comparison ------------------------------------------------------------------

    def compare_slide(self, slide_spec):
        """Two positions set side by side, row by row: each row pairs what one side does with what the other
        does about the same thing, so the difference is read across, not hunted for in two lists."""
        slide = self.new_slide(slide_spec.notes)
        top = self.frame(slide, slide_spec.title)
        pairs = slide_spec.pairs
        aspects = pairs[0].aspect is not None
        aspect_width = 1.8 if aspects else 0.0
        gutter = 0.5
        column = (CONTENT - aspect_width - gutter) / 2
        lefts = (MARGIN + aspect_width, MARGIN + aspect_width + column + gutter)
        bottom = BODY_BOTTOM
        if slide_spec.conclusion:
            conclusion_fit = fit(slide_spec.conclusion, CONTENT - 0.8, 0.9, 20, 14, bold=True, max_lines=2)
            band = conclusion_fit.height() + 0.36
            self.shape(slide, "rect", MARGIN, BODY_BOTTOM - band, CONTENT, band, NAVY, name="Conclusion band")
            self.text(slide, slide_spec.conclusion, self.x(MARGIN + 0.4, CONTENT - 0.8), BODY_BOTTOM - band + 0.18,
                      CONTENT - 0.8, conclusion_fit.height() + 0.02, conclusion_fit.size, "FFFFFF", bold=True,
                      name="Conclusion")
            bottom = BODY_BOTTOM - band - 0.3
        heading_size = min(fit(text, column, 0.5, 26, 18, bold=True, max_lines=1).size
                           for text in slide_spec.headings)
        heading_height = max(len(wrap(text, column, heading_size, True)) for text in slide_spec.headings) \
            * heading_size * LINE / 72
        for side, (text, color) in enumerate(zip(slide_spec.headings, (BLUE_DEEP, NAVY))):
            self.text(slide, text, self.x(lefts[side], column), top, column, heading_height + 0.02, heading_size,
                      color, bold=True, anchor="bottom", name="Side heading")
            self.shape(slide, "rect", self.x(lefts[side], column), top + heading_height + 0.12, column, 0.05,
                       BLUE if side == 0 else NAVY, name="Side rule")
        rows_top = top + heading_height + 0.17
        room = bottom - rows_top
        size = 22.0
        while True:  # One size for every row, the largest at which all of them fit.
            lines = [max(len(wrap(pair.left, column, size)), len(wrap(pair.right, column, size))) for pair in pairs]
            content = sum(lines) * size * LINE / 72
            if content + len(pairs) * 0.12 <= room:
                break
            if size <= 14:
                raise SpecError("slide_text_too_long")
            size -= 0.5
        pad = min(0.32, (room - content) / (2 * len(pairs)))
        aspect_size = min(15.0, size * 0.7)
        cursor = rows_top
        for index, (pair, count) in enumerate(zip(pairs, lines)):
            if index:
                self.shape(slide, "rect", MARGIN, cursor, CONTENT, 0.01, HAIR, name="Row rule")
            text_top = cursor + pad
            height = count * size * LINE / 72 + 0.02
            if aspects:
                label = pair.aspect.upper()
                aspect_fit = fit(label, aspect_width - 0.3, height + 0.02, aspect_size, 10, bold=True, max_lines=2)
                self.text(slide, label, self.x(MARGIN, aspect_width - 0.3), text_top + (size - aspect_fit.size) / 144,
                          aspect_width - 0.3, aspect_fit.height() + 0.02, aspect_fit.size, MUTED, bold=True,
                          name="Aspect")
            for side, text in enumerate((pair.left, pair.right)):
                self.text(slide, text, self.x(lefts[side], column), text_top, column, height, size, INK,
                          name="Side point", balance=True)  # Even lines: no word left alone on the last.
            cursor = text_top + height - 0.02 + pad

    # --- a statement grounded in practice ------------------------------------------------------

    def grounded_statement_slide(self, slide_spec):
        """The statement on the reading side; on a full-height navy panel, the two or three things that make
        it concrete. The panel carries the slide number; the deck title stays on the light side."""
        slide = self.new_slide(slide_spec.notes)
        panel_width = 4.95
        panel_left = WIDTH - panel_width
        column = panel_left - 0.6 - MARGIN
        self.shape(slide, "rect", self.x(panel_left, panel_width), 0, panel_width, HEIGHT, NAVY, name="Panel")
        text_fit = fit(slide_spec.text, column, 3.4, 44, 28, bold=True, spacing=0.95)
        height = text_fit.height(0.95)
        top = (HEIGHT - height) / 2 - 0.15
        if slide_spec.eyebrow:
            self.text(slide, self.clip(slide_spec.eyebrow.upper(), column, 15, bold=True), self.x(MARGIN, column),
                      top - 0.65, column, 0.35, 15, BLUE_DEEP, bold=True, name="Eyebrow")
        self.shape(slide, "rect", self.x(MARGIN, 0.6), top - 0.22, 0.6, 0.07, BLUE, name="Accent rule")
        self.text(slide, slide_spec.text, self.x(MARGIN, column), top, column, height + 0.05, text_fit.size, NAVY,
                  bold=True, name="Statement", balance=True, spacing=0.95)
        inner_left, inner = panel_left + 0.55, panel_width - 0.55 - MARGIN
        items = slide_spec.support
        number_height, gap = 0.3, 0.32
        title_size = min(fit(item.title, inner, 0.8, 22, 15, bold=True, max_lines=2).size for item in items)
        text_size = 16.0
        while True:  # Titles and text each at one size, as large as the panel allows.
            heights = [number_height + len(wrap(item.title, inner, title_size, True)) * title_size * LINE / 72
                       + (0.08 + len(wrap(item.text, inner, text_size)) * text_size * LINE / 72 if item.text else 0)
                       for item in items]
            total = sum(heights) + 2 * gap * (len(items) - 1)
            if total <= 5.8:
                break
            if text_size <= 12 and title_size <= 15:
                raise SpecError("slide_text_too_long")
            text_size, title_size = max(12.0, text_size - 0.5), max(15.0, title_size - 0.5)
        cursor = (HEIGHT - total) / 2 - 0.1
        for index, item in enumerate(items):
            if index:
                self.shape(slide, "rect", self.x(inner_left, inner), cursor - gap, inner, 0.01, PANEL_RULE,
                           name="Panel rule")
            self.text(slide, f"{index + 1:02d}", self.x(inner_left, inner), cursor, inner, number_height - 0.04, 13,
                      LIGHT_BLUE, bold=True, name="Support number")
            title_lines = len(wrap(item.title, inner, title_size, True))
            self.text(slide, item.title, self.x(inner_left, inner), cursor + number_height, inner,
                      title_lines * title_size * LINE / 72 + 0.02, title_size, "FFFFFF", bold=True,
                      name="Support title")
            if item.text:
                lines = len(wrap(item.text, inner, text_size))
                self.text(slide, item.text, self.x(inner_left, inner),
                          cursor + number_height + title_lines * title_size * LINE / 72 + 0.08, inner,
                          lines * text_size * LINE / 72 + 0.02, text_size, COVER_TEXT, name="Support text")
            cursor += heights[index] + 2 * gap
        footer_width = column
        self.text(slide, self.clip(self.deck.title, footer_width, 10), self.x(MARGIN, footer_width), 7.0,
                  footer_width, 0.22, 10, MUTED, name="Footer title")
        self.text(slide, str(self.number), self.x(WIDTH - MARGIN - 0.8, 0.8), 7.0, 0.8, 0.22, 10, COVER_TEXT,
                  align="left" if self.rtl else "right", name="Slide number")

    def clean_package(self):
        """This deck's own record in place of python-pptx's starter template (see package.py)."""
        package = self.prs.part.package
        own_record(self.prs.core_properties, self.deck.author or "Kalillac AI")
        drop_relationships(package._rels, "thumbnail")
        drop_relationships(self.prs.part.rels, "printerSettings")
        application_record(package._rels, PresentationFormat="Widescreen", Slides=len(self.prs.slides),
                           Notes=sum(1 for slide in self.prs.slides if slide.has_notes_slide), HiddenSlides=0,
                           Company=self.deck.organization)

    def build(self):
        properties = self.prs.core_properties
        properties.title = self.deck.title
        properties.author = self.deck.author or "Kalillac AI"
        properties.language = self.deck.language
        handlers = {"points": self.points_slide, "two_columns": self.columns_slide, "metrics": self.metrics_slide,
                    "chart": self.chart_slide, "table": self.table_slide, "quote": self.quote_slide,
                    "timeline": self.timeline_slide, "statement": self.statement_slide,
                    "section": self.section_slide, "diagram": self.diagram_slide,
                    "compare": self.compare_slide}
        for slide_spec in self.deck.slides:
            if slide_spec.layout == "title":
                self.title_slide(slide_spec)
            elif slide_spec.layout == "closing":
                self.title_slide(slide_spec, closing=True)
            else:
                handlers[slide_spec.layout](slide_spec)
        self.clean_package()
        buffer = io.BytesIO()
        self.prs.save(buffer)
        return fixed_dates(buffer.getvalue())


def write_pptx(deck):
    return _Writer(deck).build()


def layout_boxes(deck):
    """Every placed element's box, in inches: (slide number, name, left, top, right, bottom)."""
    writer = _Writer(deck)
    writer.build()
    return writer.boxes
