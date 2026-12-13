"""PDF report of a turning-movement study.

The same content as the printable report page (the intersection drawing and the tables of every
period), built on the server so that what a person downloads never depends on their browser's
print settings. Three kinds of study are covered: four-leg, three-leg and RIRO.

The drawing is vector graphics, laid out exactly like the one in static/js/turning-movement.js
(same road, lanes, curves, widths and colours), so it stays sharp at any zoom and in print.

Text uses the DejaVu Sans font that ships with the app (trafficlens/assets/fonts), so leg names
and titles in Arabic come out right on any computer. Arabic needs the arabic-reshaper and
python-bidi packages to join and order the letters; without them such text is still printed, only
unjoined.

Nothing here touches Flask or the database. Needs reportlab.
"""
import io
import os
import re
from xml.sax.saxutils import escape

from reportlab.graphics.shapes import Drawing, Group, Line, Path, Polygon, Rect, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import (BaseDocTemplate, Frame, KeepTogether, PageBreak, PageTemplate, Paragraph, Spacer,
                                Table, TableStyle)

from trafficlens.services import turning_movement as tm

FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts")
SANS, SANS_BOLD = "TMSans", "TMSans-Bold"

# The colours of the web page (static/css/tokens.css, light theme).
ASPHALT, LANE, OUT_COLOR, HINT = "#2A3340", "#E3A600", "#9EC9E8", "#CDD5DF"
KIND_COLOR = {"u_turn": "#7B8794", "left": "#8A4FB3", "through": "#0B7A75", "right": "#2F6FD0"}
INK, MUTED, LINE_COLOR, HEAD_BG = "#1F2A37", "#5B6776", "#D5DBE3", "#EEF2F6"

# Drawing geometry, the same numbers as in turning-movement.js (a 400 x 400 canvas, y pointing down).
C, ROAD, LANE_OFFSET, REACH, LABEL_AT = 200, 34, 17, 128, 172
U4 = ((1, 0), (0, -1), (-1, 0), (0, 1))      # four legs: right, top, left, bottom
U3 = ((1, 0), (-1, 0), (0, 1))               # three legs, a T: right, left, bottom (the side road)
STEP_KIND = ("u_turn", "right", "through", "left")

_registered = False


def _register_fonts():
    """TrueType fonts for Latin and Arabic; plain Helvetica (Latin only) if the files were removed."""
    global _registered, SANS, SANS_BOLD
    if _registered:
        return
    regular, bold = (os.path.join(FONT_DIR, name) for name in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"))
    if os.path.exists(regular) and os.path.exists(bold):
        pdfmetrics.registerFont(TTFont(SANS, regular))
        pdfmetrics.registerFont(TTFont(SANS_BOLD, bold))
        pdfmetrics.registerFontFamily(SANS, normal=SANS, bold=SANS_BOLD, italic=SANS, boldItalic=SANS_BOLD)
    else:
        SANS, SANS_BOLD = "Helvetica", "Helvetica-Bold"
    _registered = True


_RTL = re.compile("[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]")


def shape(text):
    """Text as it must be handed to the PDF: Arabic joined and put in visual order."""
    text = "" if text is None else str(text)
    if not _RTL.search(text):
        return text
    try:
        import arabic_reshaper
        try:
            from bidi import get_display
        except ImportError:
            from bidi.algorithm import get_display
    except ImportError:
        return text
    return get_display(arabic_reshaper.reshape(text))


def _count(value):
    return f"{int(round(value)):,}"


def _share(part, whole):
    return f"{part * 100 / whole:.1f}%" if whole else "\u2013"


def turn_kind(n_legs, f, t):
    """U-turn, left, through or right for a vehicle that comes in on leg f and leaves on leg t."""
    if f == t:
        return "u_turn"
    u = U3 if n_legs == 3 else U4
    a, e = (-u[f][0], -u[f][1]), u[t]
    if a[0] * e[0] + a[1] * e[1] > 0.5:
        return "through"
    return "right" if a[0] * e[1] - a[1] * e[0] > 0 else "left"


# ---------------------------------------------------------------- the drawing

def _arrow_head(group, tip, direction, size, color, opacity):
    length = (direction[0] ** 2 + direction[1] ** 2) ** 0.5 or 1.0
    d = (direction[0] / length, direction[1] / length)
    n = (-d[1], d[0])
    a = (tip[0] - d[0] * size + n[0] * size * 0.6, tip[1] - d[1] * size + n[1] * size * 0.6)
    b = (tip[0] - d[0] * size - n[0] * size * 0.6, tip[1] - d[1] * size - n[1] * size * 0.6)
    group.add(Polygon(points=[*tip, *a, *b], fillColor=colors.HexColor(color), fillOpacity=opacity, strokeColor=None))


def _fit_name(name, room):
    """The leg name, shaped, in the largest font (14 down to 8) that fits `room` units, cut short only if even 8 does not."""
    _register_fonts()
    size = 14.0
    text = name
    while True:
        shaped = shape(text)
        if pdfmetrics.stringWidth(shaped, SANS_BOLD, size) <= room:
            return shaped, size
        if size > 8:
            size -= 0.5
        elif len(text) > 2:
            text = text[:-2] + "\u2026" if not text.endswith("\u2026") else text[:-2] + "\u2026"
        else:
            return shaped, size


def intersection_drawing(legs, inflows, outflows, matrix, width):
    """The intersection with one band per movement (width ~ vehicles), as a reportlab Drawing."""
    _register_fonts()
    n = len(legs)
    u = U3 if n == 3 else U4
    right = [(v[1], -v[0]) for v in u]
    y0, height = (120, 290) if n == 3 else (0, 400)          # a T has nothing above the through road
    legend_h = 16
    scale = width / 400.0
    drawing = Drawing(width, height * scale + legend_h)
    group = Group(transform=(scale, 0, 0, scale, 0, legend_h))

    def at(x, y):                                           # drawing canvas (y down) to PDF (y up)
        return (x, height - (y - y0))

    def in_point(i, r):
        return at(C + r * u[i][0] + LANE_OFFSET * right[i][0], C + r * u[i][1] + LANE_OFFSET * right[i][1])

    def out_point(i, r):
        return at(C + r * u[i][0] - LANE_OFFSET * right[i][0], C + r * u[i][1] - LANE_OFFSET * right[i][1])

    asphalt = colors.HexColor(ASPHALT)
    hx, hy = at(0, C + ROAD)
    group.add(Rect(hx, hy, 400, 2 * ROAD, fillColor=asphalt, strokeColor=None))
    if n == 3:
        top, bottom = at(0, C)[1], at(0, 400)[1]
        group.add(Rect(C - ROAD, bottom, 2 * ROAD, top - bottom, fillColor=asphalt, strokeColor=None))
    else:
        group.add(Rect(C - ROAD, 0, 2 * ROAD, 400, fillColor=asphalt, strokeColor=None))
    for i in range(n):
        x1, y1 = at(C + u[i][0] * (REACH + 10), C + u[i][1] * (REACH + 10))
        x2, y2 = at(C + u[i][0] * (ROAD + 6), C + u[i][1] * (ROAD + 6))
        group.add(Line(x1, y1, x2, y2, strokeColor=colors.HexColor(LANE), strokeWidth=2, strokeDashArray=[8, 7],
                       strokeOpacity=0.85))

    flows = [(f, t, turn_kind(n, f, t), matrix[f][t]) for f in range(n) for t in range(n) if matrix[f][t] > 0]
    biggest = max([v for *_, v in flows] + [1])
    for f, t, kind, v in sorted(flows, key=lambda x: -x[3]):
        w = 2 + 15 * v / biggest
        start, end = in_point(f, REACH), out_point(t, REACH)
        if f == t:
            c1, c2 = in_point(f, 78), out_point(f, 78)
        else:
            c1, c2 = in_point(f, REACH * 0.45), out_point(t, REACH * 0.45)
        color = colors.HexColor(KIND_COLOR[kind])
        path = Path(strokeColor=color, strokeWidth=w, fillColor=None, strokeOpacity=0.78, strokeLineJoin=1)
        path.moveTo(*start)
        path.curveTo(*c1, *c2, *end)
        group.add(path)
        _arrow_head(group, end, (end[0] - c2[0], end[1] - c2[1]), max(7, w * 0.55), KIND_COLOR[kind], 0.78)

    for m in range(n):
        x, y = C + u[m][0] * LABEL_AT, C + u[m][1] * LABEL_AT
        name, size = _fit_name(str(legs[m]), 62 if u[m][0] == 0 else 54)
        for dy, text, font, size, fill in ((-6, name, SANS_BOLD, size, "#FFFFFF"),
                                           (9, f"in {_count(inflows[m])}", SANS, 11, HINT),
                                           (22, f"out {_count(outflows[m])}", SANS, 11, HINT)):
            px, py = at(x, y + dy)
            group.add(String(px, py, text, fontName=font, fontSize=size, fillColor=colors.HexColor(fill),
                             textAnchor="middle"))
    drawing.add(group)

    step = width / 4
    for k, kind in enumerate(tm.TURN_TYPES):                 # legend under the drawing
        x = 4 + k * step
        drawing.add(Rect(x, 3, 8, 8, fillColor=colors.HexColor(KIND_COLOR[kind]), strokeColor=None))
        drawing.add(String(x + 12, 3.5, tm.TURN_LABELS[kind], fontName=SANS, fontSize=8, fillColor=colors.HexColor(MUTED)))
    return drawing


# ---------------------------------------------------------------- tables

def _styles():
    base = dict(fontName=SANS, textColor=colors.HexColor(INK), leading=13, fontSize=9.5)
    return {
        "title": ParagraphStyle("tmTitle", **{**base, "fontName": SANS_BOLD, "fontSize": 20, "leading": 25}),
        "sub": ParagraphStyle("tmSub", **{**base, "textColor": colors.HexColor(MUTED), "fontSize": 10.5}),
        "meta": ParagraphStyle("tmMeta", **{**base, "textColor": colors.HexColor(MUTED), "fontSize": 9}),
        "h2": ParagraphStyle("tmH2", **{**base, "fontName": SANS_BOLD, "fontSize": 14, "leading": 18, "spaceBefore": 4, "spaceAfter": 6}),
        "h3": ParagraphStyle("tmH3", **{**base, "fontName": SANS_BOLD, "fontSize": 10.5, "spaceBefore": 10, "spaceAfter": 4}),
        "note": ParagraphStyle("tmNote", **{**base, "textColor": colors.HexColor(MUTED), "fontSize": 8.5, "leading": 11.5, "spaceBefore": 4}),
    }


def _table(rows, widths, header_colors=None, label_column=True):
    """A light table: shaded bold header, first column left, numbers right, hairlines between rows."""
    data = [[shape(c) if isinstance(c, str) else c for c in row] for row in rows]
    style = [
        ("FONTNAME", (0, 0), (-1, -1), SANS), ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor(INK)),
        ("FONTNAME", (0, 0), (-1, 0), SANS_BOLD), ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(HEAD_BG)),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor(MUTED)),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"), ("ALIGN", (0, 0), (0, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, colors.HexColor(LINE_COLOR)),
    ]
    if label_column:
        style.append(("FONTNAME", (0, 1), (0, -1), SANS_BOLD))
    else:
        style.append(("ALIGN", (0, 0), (0, -1), "RIGHT"))
    for col, color in (header_colors or {}).items():
        style.append(("TEXTCOLOR", (col, 0), (col, 0), colors.HexColor(color)))
    table = Table(data, colWidths=widths, repeatRows=1)
    table.setStyle(TableStyle(style))
    return table


def _with_total(rows):
    """Adds a bold total row under a table of counts (first column is the label)."""
    totals = ["Total"] + [_count(sum(int(str(r[c]).replace(",", "")) for r in rows[1:])) for c in range(1, len(rows[0]))]
    return rows + [totals]


def _total_style(table, last_row):
    table.setStyle(TableStyle([("FONTNAME", (0, last_row), (-1, last_row), SANS_BOLD),
                               ("LINEABOVE", (0, last_row), (-1, last_row), 0.8, colors.HexColor(INK))]))
    return table


def _period_story(study, period, styles, width):
    result, legs = period["result"], study["legs"]
    n, kind = len(legs), study.get("kind", "four_leg")
    matrix = result["rounded"]
    story = [Paragraph(escape(shape(period["label"])), styles["h2"])]

    entering = [["Leg", "Entering", "Leaving"]] + [[legs[i], _count(period["inflows"][i]), _count(period["outflows"][i])]
                                                   for i in range(n)]
    entering = _total_style(_table(_with_total(entering), [62, 58, 58]), n + 1)
    drawing_w = width * 0.52
    top = Table([[intersection_drawing(legs, period["inflows"], period["outflows"], matrix, drawing_w), entering]],
                colWidths=[drawing_w + 10, width - drawing_w - 10])
    top.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                             ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0)]))
    story.append(top)

    first = width * 0.22
    if kind == "three_leg":
        heads = [legs[j] for j in range(n)]
        rest = (width - first) / (n + 1)
        counts = [["From leg \u2193 / to leg \u2192", *heads, "Total"]] + [
            [legs[i], *[_count(matrix[i][j]) for j in range(n)], _count(sum(matrix[i]))] for i in range(n)]
        rates = [["From leg \u2193 / to leg \u2192", *heads]] + [
            [legs[i], *[_share(matrix[i][j], sum(matrix[i])) for j in range(n)]] for i in range(n)]
        story.append(KeepTogether([Paragraph("Turning movements, in vehicles (from leg to leg)", styles["h3"]),
                                   _table(counts, [first] + [rest] * (n + 1))]))
        story.append(KeepTogether([Paragraph("Turning rates, as a share of each leg\u2019s entering vehicles", styles["h3"]),
                                   _table(rates, [first] + [(width - first) / n] * n)]))
    else:
        moves = result["movements"]
        kinds, labels = tm.TURN_TYPES, [tm.TURN_LABELS[k] for k in tm.TURN_TYPES]
        colors_by_col = {c + 1: KIND_COLOR[k] for c, k in enumerate(kinds)}
        rest = (width - first) / 5
        counts = [["From leg", *labels, "Total"]] + [
            [legs[i], *[_count(moves[i][k]) for k in kinds], _count(sum(moves[i][k] for k in kinds))] for i in range(n)]
        rates = [["From leg", *labels]] + [
            [legs[i], *[_share(moves[i][k], sum(moves[i][kk] for kk in kinds)) for k in kinds]] for i in range(n)]
        story.append(KeepTogether([Paragraph("Turning movements, in vehicles", styles["h3"]),
                                   _table(counts, [first] + [rest] * 5, colors_by_col)]))
        story.append(KeepTogether([Paragraph("Turning rates, as a share of each leg\u2019s entering vehicles", styles["h3"]),
                                   _table(rates, [first] + [(width - first) / 4] * 4, colors_by_col)]))
        if kind == "riro" and result.get("cell_std"):
            totals = [[f"U-turn {i + 1}" for i in range(4)], [_count(v) for v in result["u_turns"]]]
            totals_block = [Paragraph("U-turn totals used", styles["h3"]),
                            _table(totals, [width / 4] * 4, label_column=False)]
            spread = [["From leg \u2193 / to leg \u2192", *legs]] + [
                [legs[i], *[f"{result['cell_std'][i][j]:.1f}" for j in range(4)]] for i in range(4)]
            samples = result.get("samples_used")
            about = (f"The turning movements are the average of {samples} of them; " if samples
                     else "The turning movements are an average of them; ")
            story.append(KeepTogether(totals_block + [
                Paragraph("How firmly the counts pin each movement (standard deviation, in vehicles)", styles["h3"]),
                _table(spread, [first] + [(width - first) / 4] * 4),
                Paragraph("Many counts fit the totals and ratings. " + about +
                          "a large number here means the data leave that movement loosely determined.", styles["note"])]))
    if result.get("balanced_by_scaling"):
        story.append(Paragraph("Entering and leaving totals differed, so the leaving counts were scaled to match "
                               "before estimating.", styles["note"]))
    return story


class _NumberedCanvas(canvas.Canvas):
    """Draws 'Page x of y' and the study reference at the bottom of every page."""
    footer_text = ""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved = []

    def showPage(self):
        self._saved.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._saved)
        for state in self._saved:
            self.__dict__.update(state)
            self.setFont(SANS, 8)
            self.setFillColor(colors.HexColor(MUTED))
            self.drawString(18 * mm, 10 * mm, self.footer_text)
            self.drawRightString(A4[0] - 18 * mm, 10 * mm, f"Page {self._pageNumber} of {total}")
            super().showPage()
        super().save()


def build_pdf(study, report_date, is_admin=False):
    """The report as PDF bytes. `study` is what this person may see (a client's copy has no hidden results)."""
    _register_fonts()
    styles = _styles()
    kind_label = {"four_leg": "four-leg intersection", "three_leg": "three-leg intersection",
                  "riro": "RIRO intersection"}.get(study.get("kind", "four_leg"), "intersection")
    buffer = io.BytesIO()
    margin = 18 * mm
    doc = BaseDocTemplate(buffer, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=16 * mm,
                          bottomMargin=18 * mm, title=f"Turning movements, TM-{study['id']} {study['title']}",
                          author="TrafficLens", subject="Turning-movement study")
    width = A4[0] - 2 * margin
    doc.addPageTemplates([PageTemplate(id="page", frames=[Frame(margin, 18 * mm, width, A4[1] - 34 * mm, id="body",
                                                               leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)])])

    meta = [f"Study TM-{study['id']}"]
    if study.get("study_date"):
        meta.append(f"Count date {study['study_date']}")
    if is_admin and study.get("owner_name"):
        meta.append("Client " + shape(study["owner_name"]))
    meta.append(f"Report date {report_date}")
    legs_line = ", ".join(f"leg {i + 1} is {shape(name)}" for i, name in enumerate(study["legs"]))
    story = [Paragraph(escape(shape(study["title"])), styles["title"]),
             Paragraph(f"Turning-movement study, {kind_label}", styles["sub"]), Spacer(1, 6),
             Paragraph(escape("   \u00b7   ".join(meta)), styles["meta"]), Spacer(1, 4),
             Paragraph(escape(f"Legs run counter-clockwise: {legs_line}. Rates are the share of the vehicles entering "
                               "each leg."), styles["meta"]), Spacer(1, 8)]
    first = True
    for period in study["periods"]:
        if not period.get("result"):
            continue
        if not first:
            story.append(PageBreak())
        first = False
        story.extend(_period_story(study, period, styles, width))
    if first:
        story.append(Paragraph("There are no results to show yet.", styles["sub"]))

    footer = shape(f"TrafficLens  \u00b7  TM-{study['id']}  \u00b7  {study['title']}")
    canvas_class = type("StudyCanvas", (_NumberedCanvas,), {"footer_text": footer if len(footer) < 90 else footer[:89] + "\u2026"})
    doc.build(story, canvasmaker=canvas_class)
    return buffer.getvalue()
