"""Inspect visible PDF paths in page coordinates alongside Poppler's text boxes."""

import re

import pymupdf

from checks.statutory_layout import CAPTION, GRAND, line, money, require, table_header


def covers(intervals, start, end):
    for lo, hi in sorted(intervals):
        if hi < start:
            continue
        if lo > start + 0.6:
            break
        start = max(start, hi)
    return start >= end - 0.6


def primitives(page):
    horizontal, vertical, bands = [], [], []
    for path in page.get_drawings():
        fill = path["fill"]
        stroke = path["color"]
        filled = fill is not None and min(fill) < .99 and path["fill_opacity"] > 0
        stroked = stroke is not None and min(stroke) < .99 and path["stroke_opacity"] > 0
        for kind, *args in path["items"]:
            if kind == "re":
                r = args[0]
                if filled:
                    bands.append(r)
                    if r.height <= 1.5:
                        horizontal.append(((r.y0 + r.y1)/2, r.x0, r.x1))
                    if r.width <= 1.5:
                        vertical.append(((r.x0 + r.x1)/2, r.y0, r.y1))
                edges = [(r.tl, r.tr), (r.tr, r.br), (r.br, r.bl), (r.bl, r.tl)]
            elif kind == "l":
                edges = [args]
            else:
                continue
            if stroked:
                for a, b in edges:
                    if abs(a.x-b.x) < .2:
                        vertical.append((a.x, min(a.y,b.y), max(a.y,b.y)))
                    if abs(a.y-b.y) < .2:
                        horizontal.append((a.y, min(a.x,b.x), max(a.x,b.x)))
    return horizontal, vertical, bands


def verify_watermark(page, draft):
    for block in page.get_text("dict")["blocks"]:
        for row in block.get("lines", []):
            dx, dy = row["dir"]
            for span in row["spans"]:
                if not re.search(r"\bDRAFT\b", span["text"], re.I):
                    continue
                require(draft, f"Remove DRAFT from final page {page.number+1}.")
                if min(abs(dx), abs(dy)) < .15:
                    continue
                rgb = pymupdf.sRGB_to_rgb(span["color"])
                opacity = span.get("alpha", 255)/255
                light = 255 - opacity * (255 - sum(rgb)/3)
                if 165 <= light < 249:
                    return
    require(not draft, f"Add a subtle diagonal DRAFT watermark on page {page.number+1}.")


def verify_vector_page(page, rows, draft):
    verify_clean_labels("\n".join(line(r) for r in rows))
    verify_watermark(page, draft)
    verify_border_darkness(page)
    h, v, bands = primitives(page)
    for row in rows:
        if PART_HEADING.match(line(row)):
            require(bold_row(page, row), f"Page {page.number+1}: bold the major Roman-numeral heading {line(row)!r}.")
    heads = [i for i, row in enumerate(rows) if table_header(line(row))]
    amounts = lambda row: [w for w in row if money(w) is not None and re.search(r"[.,]", w.text)]
    require(heads or not any(amounts(r) for r in rows), f"Identify the table columns on page {page.number+1}.")
    for i, stop in zip(heads, heads[1:] + [len(rows)]):
        header = rows[i]
        body = []
        for row in rows[i+1:stop]:
            if re.match(r"^(?:Page\s+\d+|For Chartered Accountants|For the management|The accompanying Notes)\b", line(row), re.I):
                break
            body.append(row)
        require(body, "Print detail below the PDF table header.")
        # If the next table has a title above its captions, exclude that title.
        if stop < len(rows) and len(body) > 1 and NOTE_TITLE.match(line(body[-1])):
            body.pop()
        top = min(w.y for w in header)
        bottom = max(w.bottom for w in body[-1])
        where = f"page {page.number+1}, header {line(header)!r}"
        segments = {}
        for x, y0, y1 in v:
            segments.setdefault(round(x, 1), []).append((y0, y1))
        xs = sorted(x for x, intervals in segments.items() if covers(intervals, top, bottom))
        captions = list(CAPTION.finditer(line(header)))
        require(len(captions) >= 2, f"{where}: identify the column headings.")
        bounds = []
        for caption in captions:
            start = len(line(header)[:caption.start()].split())
            end = start + len(caption.group().split()) - 1
            bounds.append((header[start].x, header[end].right))
        left = max((x for x in xs if x <= bounds[0][0]+.5), default=None)
        right = min((x for x in xs if x >= bounds[-1][1]-.5), default=None)
        require(left is not None and right is not None, f"{where}: draw continuous outer vertical borders.")
        boundaries = [[left], [right]]
        for prev, cur in zip(bounds, bounds[1:]):
            choices = [x for x in xs if prev[1]-.5 <= x <= cur[0]+.5]
            require(choices, f"{where}: draw each column divider.")
            boundaries.append(choices)
        def rule(y):
            return covers([(a,b) for yy,a,b in h if abs(yy-y)<.6], left, right)
        for start, end in [(top-18, top+.5), (bottom-.5, bottom+18)]:
            require(any(start <= y <= end and rule(y) and all(
                any(covers(segments[x], min(y,top), max(y,bottom)) for x in choices)
                for choices in boundaries) for y,_,_ in h), f"{where}: close the table box.")
        require(covers([(r.x0,r.x1) for r in bands if r.y0 <= top+.5 and
                        r.y1 >= max(w.bottom for w in header)-.5], left, right),
                f"{where}: shade the full header band.")
        preceding = [r for r in rows[:i] if NOTE_TITLE.match(line(r))]
        title = preceding[-1] if preceding else None
        if title and not any(table_header(line(r)) for r in rows[rows.index(title)+1:i]):
            top_rules = [y for y, _, _ in h if title[-1].bottom < y <= top and rule(y)]
            bottom_rules = [y for y, _, _ in h if bottom <= y <= bottom+18 and rule(y)]
            total_rule = bool(body and any(max(w.bottom for w in body[-2]) <= y <= min(w.y for w in body[-1]) and rule(y) for y, _, _ in h)) if len(body) > 1 else False
            verify_note_box(page, title, header, body, min(top_rules, default=-1), min(bottom_rules, default=-1), total_rule)
        elif not re.search(r"notes to accounts|notes to (?:the )?financial statements", " ".join(line(r) for r in rows[:i]), re.I):
            verify_centered_note_column(header, body, left, right, xs, where)
        if re.search(r"notes|working note|pending ca review", " ".join(line(r) for r in rows[:i]), re.I):
            verify_note_table([w.text for w in header] + [line(r) for r in body], where)
        for previous, following in zip(body, body[1:]):
            verify_body_rule(line(previous), line(following), any(
                max(w.bottom for w in previous) <= y <= min(w.y for w in following)
                and covers([(a,b)], left, right) for y,a,b in h), where)
        for row in body:
            for w in row:
                rules = sorted({round(y,2) for y,a,b in h if w.bottom-1 <= y <= w.bottom+9
                                and a <= w.x+.5 and b >= w.right-.5})
                double = any(.6 <= b-a <= 4 for a,b in zip(rules,rules[1:]))
                disclosure = bool(re.search(r"notes|working note|pending ca review", " ".join(line(r) for r in rows[:i]), re.I))
                grand = not disclosure and bool(GRAND.search(line(row)) or re.search(r"\bnet\s+(?:profit|surplus|loss|deficit)\b", line(row), re.I))
                if grand and w in amounts(row):
                    require(any(max(z.bottom for z in body[body.index(row)-1]) <= y <= min(z.y for z in row) and covers([(a,b)], left, right) for y,a,b in h) if body.index(row) else False,
                            f"{where}: draw a top rule above the grand total.")
                require(not double or grand, f"{where}: reserve double rules for grand totals.")
                if grand and w in amounts(row):
                    require(double, f"{where}: double-underline each grand total amount.")


ROLLUP = re.compile(r"total|subtotal|net profit|gross profit|closing balance|add:|less:", re.I)

def verify_clean_labels(text):
    require(not re.search(r"(?:Equity|Assets|Liabilities|Statement of P&L)\s*/", text, re.I),
            "Remove internal path prefixes from CA labels.")
    require(not re.search(r"Current statement result\s*\n[^\n]*Net profit or loss", text, re.I),
            "Remove duplicate Current statement result wrapper above Net profit or loss.")

def verify_note_table(labels, context):
    titles = [v for v in labels if re.match(r"^(?:Working\s+)?Note\s+\d+\b", v, re.I)]
    require(len(titles) <= 1, f"{context}: split Notes into separately titled boxed tables.")
    require(not any(re.fullmatch(r"(?:Working\s+)?Note", v.strip(), re.I) for v in labels),
            f"{context}: remove the blank Note column from disclosure tables.")

def verify_body_rule(previous, following, has_rule, context):
    require(not has_rule or bool(ROLLUP.search(previous + " " + following)),
            f"{context}: remove interior horizontal body gridlines; keep rules at roll-ups and totals only.")

NOTE_TITLE = re.compile(r"^(?:working\s+)?note\s+(?:no\.?\s*)?\d+\b", re.I)
NOTE_TOTAL = re.compile(r"\b(?:total|closing balance)\b", re.I)
PART_HEADING = re.compile(r"^(?:I|II)\.\s+(?:EQUITY AND LIABILITIES|PARTNERS['’]? FUNDS AND LIABILITIES|ASSETS)\b", re.I)


def bold_row(page, row):
    """Check visible font attributes in the same position as a Poppler row."""
    spans = [span for block in page.get_text("dict")["blocks"]
             for textline in block.get("lines", []) for span in textline["spans"]
             if abs(span["bbox"][1] - row[0].y) < 4 and
             span["bbox"][2] > row[0].x and span["bbox"][0] < row[-1].right]
    return bool(spans) and all((s.get("flags", 0) & 16) or "bold" in s["font"].lower() for s in spans)


def verify_border_darkness(page):
    for path in page.get_drawings():
        color = path.get("color")
        if color is None or path.get("stroke_opacity", 1) <= 0:
            continue
        # Ignore small decorative marks; inspect actual table-sized line and rectangle paths.
        rect = path["rect"]
        if max(rect.width, rect.height) >= 40:
            effective = [1 - path.get("stroke_opacity", 1) * (1 - c) for c in color]
            require(sum(effective) / len(effective) <= .5,
                    f"Page {page.number+1}: use dark charcoal table borders, not pale gray.")


def verify_note_box(page, title, header, body, top_rule, bottom_rule, total_rule):
    where = f"page {page.number+1}, {line(title)!r}"
    require(title[-1].bottom < top_rule <= min(w.y for w in header),
            f"{where}: place the Note title above the table box.")
    if body and not NOTE_TOTAL.search(line(body[-1])) and getattr(page, "rect", None) and bottom_rule > page.rect.height * .8:
        label = re.sub(r"^(?:working\s+)?note\s+\d+\s*[:\-]\s*", "", line(title), flags=re.I)
        for number in range(page.number + 1, len(page.parent)):
            text = page.parent[number].get_text()
            require(re.search(r"\bParticulars\b", text, re.I), f"{where}: repeat the table header on continued pages.")
            total = re.search(r"\b(?:Total|Closing Balance)\s+" + re.escape(label), text, re.I)
            next_note = re.search(r"(?:Working\s+)?Note\s+\d+\s*:", text, re.I)
            if total and (not next_note or total.start() < next_note.start()):
                return
            if next_note:
                break
    require(body and NOTE_TOTAL.search(line(body[-1])),
            f"{where}: end the Note box with a Total or Closing Balance row.")
    last = body[-1]
    require(max(w.bottom for w in last) <= bottom_rule <= max(w.bottom for w in last) + 18,
            f"{where}: put the total at the bottom of the box.")
    require(total_rule, f"{where}: draw a top rule above the Note total or closing balance.")
    require(bold_row(page, last), f"{where}: make the Note total or closing balance bold.")


def verify_centered_note_column(header, body, left, right, dividers, where):
    for label in header:
        if label.text.lower().rstrip('.') != 'note':
            continue
        before = max((x for x in dividers if x < label.x), default=left)
        after = min((x for x in dividers if x > label.right), default=right)
        center = (before + after) / 2
        require(abs((label.x + label.right) / 2 - center) <= 3,
                f"{where}: center the Note column header.")
        for row in body:
            for word in row:
                if word.text.isdigit() and before < (word.x + word.right) / 2 < after:
                    require(abs((word.x + word.right) / 2 - center) <= 3,
                            f"{where}: center Note numbers in their column.")
