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
    h, v, bands = primitives(page)
    heads = [i for i, row in enumerate(rows) if table_header(line(row))]
    amounts = lambda row: [w for w in row if money(w) is not None and re.search(r"[.,]", w.text)]
    require(heads or not any(amounts(r) for r in rows), f"Identify the table columns on page {page.number+1}.")
    for i, stop in zip(heads, heads[1:] + [len(rows)]):
        header = rows[i]
        body = []
        for row in rows[i+1:stop]:
            if re.match(r"^(?:Page\s+\d+|For Chartered Accountants|For the management)\b", line(row), re.I):
                break
            body.append(row)
        require(body, "Print detail below the PDF table header.")
        # If the next table has a title above its captions, exclude that title.
        if stop < len(rows) and len(body) > 1 and not amounts(body[-1]) and len(body[-1]) == 1:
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
                grand = bool(GRAND.search(line(row)))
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
