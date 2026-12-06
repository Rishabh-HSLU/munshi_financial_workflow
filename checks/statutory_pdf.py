"""Inspect actual PDF text geometry and Poppler-rendered ink at 144 dpi."""

import re
import subprocess
from xml.etree import ElementTree as ET

import pymupdf

from checks.statutory_vectors import verify_vector_page, verify_clean_labels
from PIL import Image, ImageDraw

from checks.statutory_layout import (
    Item,
    line,
    money,
    numbers,
    require,
    verify_balance,
    verify_movement,
    verify_tshape,
    verify_statutory_text,
    verify_npo,
    table_header,
)


def extract(path, *options):
    return subprocess.check_output(["pdftotext", *options, str(path), "-"])


def page_rows(page):
    lines = []
    for node in page.findall(".//{*}line"):
        words = [
            Item(w.text or "", *(float(w.get(a)) for a in ("xMin", "yMin", "xMax", "yMax")))
            for w in node.findall("{*}word")
        ]
        if words:
            lines.append(words)
    rows = []
    for words in sorted(lines, key=lambda group: group[0].y):
        if not rows or abs(rows[-1][0].y - words[0].y) > 2:
            rows.append([])
        rows[-1].extend(words)
    return [sorted(row, key=lambda w: w.x) for row in rows]


def double_rule(image, item):
    left, right = int(item.x * 2), int(item.right * 2)
    strips = []
    for y in range(int(item.bottom * 2) - 2, min(image.height, int(item.bottom * 2) + 20)):
        pixels = list(image.crop((left, y, right, y + 1)).getdata())
        strips.append(sum(v < 160 for v in pixels) >= 0.85 * max(1, len(pixels)))
    return re.search("1+0+1+", "".join("1" if hit else "0" for hit in strips))


STATEMENT_TITLE = re.compile(r"(?:balance sheet|(?:statement of )?(?:profit\s*(?:and|&)\s*loss|p\s*&\s*l)|income\s*(?:and|&)\s*expenditure)", re.I)


def verify_page_polish(rows, width, height, page_number, page_count):
    footer = [line(row) for row in rows if row[0].y >= height * .85]
    require(any(re.fullmatch(rf"Page\s+{page_number}\s+of\s+{page_count}", text, re.I) for text in footer),
            f"Page {page_number}: print Page {page_number} of {page_count} in the footer.")
    header = [row for row in rows if row[0].y < height * .25]
    titles = [row for row in header if STATEMENT_TITLE.search(line(row))]
    require(not (len(titles) > 1 and any(re.fullmatch(r"(?:statement of )?(?:balance sheet|profit\s*(?:and|&)\s*loss|p\s*&\s*l|income\s*(?:and|&)\s*expenditure)(?: account)?", line(row), re.I) for row in titles)),
            f"Page {page_number}: remove the duplicate bare statement title from the header.")
    for row in titles:
        require(abs((row[0].x + row[-1].right) / 2 - width / 2) <= width * .05,
                f"Page {page_number}: center the statutory statement title.")
    if titles:
        entity = next((row for row in header if row[0].y < titles[0][0].y and not STATEMENT_TITLE.search(line(row))), None)
        require(entity is not None and abs((entity[0].x + entity[-1].right) / 2 - width / 2) <= width * .05,
                f"Page {page_number}: center the entity name above the statutory title.")
        units = [row for row in header if re.search(r"\b(?:INR|rupees|amount in|₹)\b", line(row), re.I)]
        require(units and units[0][-1].right >= width * .75 and units[0][0].y < next((r[0].y for r in rows if table_header(line(r))), height),
                f"Page {page_number}: right-align the unit caption above the table.")
    text = " ".join(line(row) for row in rows)
    if any(re.search(r"(?:profit\s*(?:and|&)\s*loss|p\s*&\s*l|income\s*(?:and|&)\s*expenditure)", line(row), re.I) and not re.search(r"appropriation", line(row), re.I) for row in titles):
        require(re.search(r"accompanying notes.*integral part", text, re.I),
                f"Page {page_number}: include the accompanying Notes integral-part line on the P&L / I&E page.")
        require(re.search(r"chartered accountants?|membership no|\bCA\b", text, re.I) and re.search(r"director|designated partner|proprietor|trustee|committee|management|on behalf of.*partners", text, re.I),
                f"Page {page_number}: include both CA and management signature blocks on the P&L / I&E page.")
        require(any(re.search(r"\bnet\s+(?:profit|loss|surplus|deficit)\b", line(row), re.I) for row in rows),
                f"Page {page_number}: show the final net profit or surplus total on the P&L / I&E page.")


def verify_pdf(path, case, horizontal, draft):
    pages = ET.fromstring(extract(path, "-nodiag", "-bbox-layout")).findall(".//{*}page")
    with pymupdf.open(path) as document:
        for vector_page, text_page in zip(document, pages, strict=True):
            verify_vector_page(vector_page, page_rows(text_page), draft)
    verify_clean_labels(extract(path, "-layout").decode())
    raw = extract(path, "-raw").decode().split("\f")
    flat = extract(path, "-nodiag", "-layout").decode().split("\f")
    all_rows, indexed = [], []
    for index, page in enumerate(pages):
        rows = page_rows(page)
        width, height = float(page.get("width")), float(page.get("height"))
        verify_page_polish(rows, width, height, index + 1, len(pages))
        require(
            any(money(w) is not None and ("." in w.text or "," in w.text) for row in rows for w in row)
            or any(re.search(r"signature|accountants|management", line(r), re.I) for r in rows),
            f"Remove blank or header-only overflow page {index + 1}.",
        )
        active = []
        for row in rows:
            for w in row:
                require(
                    0 <= w.x < w.right <= width and 0 <= w.y < w.bottom <= height,
                    f"Wrap text within the page at {w.text!r} on page {index + 1}.",
                )
            for w in sorted(row, key=lambda item: item.y):
                active = [v for v in active if v.bottom > w.y - 2]
                for v in active:
                    dx = min(v.right, w.right) - max(v.x, w.x)
                    dy = min(v.bottom, w.bottom) - max(v.y, w.y)
                    require(
                        dx <= 1 or dy <= 0.42 * min(v.bottom - v.y, w.bottom - w.y),
                        f"Separate overlapping words {v.text!r} and {w.text!r} on page {index + 1}.",
                    )
                active.append(w)
        body = [
            line(r) for r in rows if not re.fullmatch(r"(?:page\s+)?\d+(?:\s*(?:/|of)\s*\d+)?", line(r), re.I)
        ]
        require(
            body
            and not re.match(
                r"^(?:(?:working )?note\s*\d+\b|(?:notes to accounts|balance sheet|trading account)$)",
                body[-1],
                re.I,
            ),
            f"Keep the last heading with its following detail on page {index + 1}.",
        )
        # A slanted stamp disappears with Poppler's -nodiag filtering.
        stamps = lambda s: len(re.findall(r"\bDRAFT\b", s, re.I))
        require(
            (stamps(raw[index]) > stamps(flat[index])) if draft else not stamps(raw[index]),
            f"Set a diagonal DRAFT watermark only on draft page {index + 1}.",
        )
        if index and "branch" in flat[index].lower() and "branch" in flat[index - 1].lower():
            require(any(re.search(r"particulars|description", line(row), re.I) and re.search(r"amount|rupees|rs\.?|2026", line(row), re.I) for row in rows[:12]),
                    f"Repeat the Notes table header on continuation page {index + 1}.")
        indexed.append(rows)
        all_rows.extend(rows)
    totals = verify_balance(all_rows, case, horizontal)
    txt = "\n".join(flat)
    verify_statutory_text(txt, case)
    require(
        re.search(r"\b\d{1,2}(?:,\d{2})+,\d{3}\.\d{2}", txt) and re.search(r"\([\d,]+\.\d{2}\)", txt),
        "Print Indian-grouped amounts and parenthesized negatives.",
    )
    require(
        re.search(r"chartered accountants?|membership no", txt, re.I)
        and re.search(
            r"director|designated partner|proprietor|trustee|committee|for (?:the )?management|on behalf of.*partners",
            txt,
            re.I,
        ),
        "Provide distinct CA and management signature blocks.",
    )
    refs = re.compile(r"\b((?:working\s+)?note)\s*(?:no\.?\s*)?[.:#-]?\s*(\d+)\b", re.I)
    notes_at = next(
        (
            i
            for i, r in enumerate(all_rows)
            if re.search(r"notes to accounts|notes to (?:the )?financial statements", line(r), re.I)
        ),
        None,
    )
    require(notes_at is not None, "Identify the Notes to Accounts section.")

    def references(rows):
        return {(kind.lower(), num) for r in rows for kind, num in refs.findall(line(r))}

    face, notes = references(all_rows[:notes_at]), references(all_rows[notes_at:])
    # Also resolve bare numbers printed under a Note / Working Note column.
    columns = []
    for row in all_rows[:notes_at]:
        if re.fullmatch(r"Page\s+\d+\s+of\s+\d+", line(row), re.I):
            columns = []
            continue
        labels = [w for w in row if w.text.lower().rstrip(".") == "note"]
        if labels and not any(money(w) is not None for w in row):
            columns = [
                (w.x, w.right, "working note" if i and row[i - 1].text.lower() == "working" else "note")
                for i, w in enumerate(row)
                if w in labels
            ]
        for w in row:
            if w.text.isdigit():
                face.update(
                    (kind, w.text) for x, right, kind in columns if x - 5 <= (w.x + w.right) / 2 <= right + 8
                )
    require(
        face and face <= notes,
        "Cross-reference statement Note / Working Note numbers to matching numbered notes.",
    )
    # Poppler's flow blocks retain a wrapped label independently of adjacent amount columns.
    blocks = [
        " ".join(w.text or "" for w in block.findall(".//{*}word"))
        for page in pages
        for block in page.findall(".//{*}block")
    ]
    require(
        all(any(name in block for block in blocks) for name in case.names),
        "Retain every complete wrapped branch ledger name in the notes.",
    )
    require(
        sum("branch" in p for p in flat) >= 2,
        "Paginate the stress ledger detail across multiple Notes pages.",
    )
    if case.entity == "npo":
        verify_npo(all_rows, case)
    if horizontal and case.entity != "npo":
        verify_tshape(all_rows, case)
    if case.entity == "llp":
        verify_llp_text(txt)
        verify_movement(all_rows, case)

    prefix = path.with_suffix("")
    subprocess.run(["pdftoppm", "-r", "144", "-gray", "-png", str(path), str(prefix)], check=True)
    images = sorted(prefix.parent.glob(prefix.name + "-*.png"))
    require(len(images) == len(pages), "Render every PDF page for the raster checks.")
    for index, (rows, png) in enumerate(zip(indexed, images, strict=True)):
        with Image.open(png) as original:
            image = original.convert("L")
        pnl_page = any(re.search(r"(?:profit\s*(?:and|&)\s*loss|p\s*&\s*l|income\s*(?:and|&)\s*expenditure)", line(r), re.I) and r[0].y < float(pages[index].get("height")) * .25 for r in rows)
        for row in rows:
            if any(row is r for r in totals) or pnl_page and re.search(r"\bnet\s+(?:profit|loss|surplus|deficit)\b", line(row), re.I):
                for item in row:
                    if money(item) is not None and ("." in item.text or "," in item.text):
                        require(
                            double_rule(image, item),
                            f"Draw two distinct rules below {line(row)!r} on page {index + 1}.",
                        )
        for row in rows:
            if not any(row is r for r in totals) and not (pnl_page and re.search(r"\bnet\s+(?:profit|loss|surplus|deficit)\b", line(row), re.I)):
                for item in row:
                    if money(item) is not None and ("." in item.text or "," in item.text):
                        require(not double_rule(image, item), f"Reserve double rules for statement grand totals on page {index + 1}.")
        if draft:
            # Exclude printed foreground words. Pale diagonal glyphs leave ink across the centre.
            draw = ImageDraw.Draw(image)
            for row in rows:
                for w in row:
                    draw.rectangle(tuple(v * 2 for v in (w.x, w.y, w.right, w.bottom)), fill=255)
            centre = image.crop(
                (image.width // 5, image.height // 5, image.width * 4 // 5, image.height * 4 // 5)
            )
            hist = centre.histogram()
            require(
                sum(hist[165:248]) > centre.width and sum(hist[:150]) < 2 * sum(hist[165:248]),
                f"Use a subtle pale diagonal watermark behind the body on page {index + 1}.",
            )


def verify_llp_text(text):
    for pattern in (
        r"partners['’]?\s+funds",
        r"contribution",
        r"current account",
        r"partners?['’]?\s+remuneration",
        r"partner[s'’]*\s+movement",
    ):
        require(re.search(pattern, text, re.I), f"Include the LLP disclosure matching {pattern!r}.")
