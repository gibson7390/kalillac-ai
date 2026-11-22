"""Colour by meaning for risk ratings (Critical, High, Medium, Low), the same in PDF and Word.

A chart or table column is read as a severity scale only when both of these hold, so ordinary
categorical data keeps the ordinary palette:

  * every one of its values is a severity word (Critical, High, Medium or Moderate, Low), and
  * it says it is about risk: the chart's title or caption, or the table's caption or the column's
    own header, names risk, severity, threat or vulnerability; a table column's header must also
    be a rating ("Rating", "Risk", "Severity", "Level", "Priority", "Criticality").

The words are English; a document in another language keeps the ordinary palette. Colour is never
the only signal: the severity word is always printed beside or inside the colour.
"""
import re

# level: (mark, soft fill, deep text). Mark: a chart segment or bar, at least 3:1 against the white page
# (WCAG's contrast for graphics). Soft and deep: a table cell's fill and its text, at least 5.9:1 on that
# fill (WCAG AA asks 4.5:1). Medium and Low use the warning and success callouts' own fills.
COLORS = {
    "critical": ("#b42318", "#fbdcd8", "#a1221a"),
    "high": ("#e8590c", "#ffecd9", "#9a3a0a"),
    "medium": ("#c28200", "#fff5df", "#7a4d00"),
    "low": ("#12a15c", "#e7f7ee", "#0b6b3c"),
}
_WORDS = {"critical": "critical", "high": "high", "medium": "medium", "moderate": "medium", "low": "low"}
_CONTEXT = re.compile(r"\b(risks?|severity|severities|threats?|vulnerabilit(?:y|ies))\b", re.IGNORECASE)
_RATING_HEADER = re.compile(r"\b(rating|risk|severity|level|priority|criticality)\b", re.IGNORECASE)


def level(text):
    """The severity a cell or category names ("critical", "high", "medium", "low"), or None."""
    if not isinstance(text, str):
        return None
    return _WORDS.get(text.strip().lower())


def _about_risk(*texts):
    return any(text and _CONTEXT.search(text) for text in texts)


def chart_levels(chart):
    """Each category's severity when a one-series chart shows a severity scale, else None."""
    if len(chart.series) != 1 or len(chart.categories) < 2 or not _about_risk(chart.title, chart.caption):
        return None
    levels = [level(name) for name in chart.categories]
    if None in levels or len(set(levels)) != len(levels):
        return None
    return levels


def table_columns(table):
    """{column index: [each body row's severity]} for the columns of a table that are risk ratings.

    A total row is not rated. A column qualifies only when every rated cell names a severity."""
    rows = table.rows[:-1] if table.total_row else table.rows
    if not rows:
        return {}
    found = {}
    for index, name in enumerate(table.header):
        if not _RATING_HEADER.search(name or "") or not _about_risk(name, table.caption):
            continue
        levels = [level(row[index]) for row in rows]
        if None not in levels:
            found[index] = levels + ([None] if table.total_row else [])
    return found
