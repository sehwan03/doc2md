"""PDF converter that keeps text as text and turns non-text regions into images.

Text comes from pdfminer's layout analysis (as in MarkItDown), or from
MarkItDown's word-based table/form extraction when a page looks like a form.
Regions that are not text are found and rendered with pdfium:

  * raster images (photos, screenshots)
  * vector drawings (charts, diagrams, schematics) - clusters of curves/lines/rects
    that are not ordinary table borders
  * scanned pages (a page-sized image and almost no text) - the whole page

Each region is emitted as a data-URI image at its reading position; md_images
then saves, trims, resizes and de-duplicates it. Registered ahead of the
built-in PdfConverter, so on any failure MarkItDown falls back to plain text.
"""

from __future__ import annotations

import base64
import io
import re
from collections import deque
from typing import Any, BinaryIO, List

from markitdown import DocumentConverter, DocumentConverterResult, StreamInfo

RENDER_SCALE = 2.5        # 180 dpi; md_images caps the long edge afterwards
GRID = 4.0                # pt per cell for clustering vector objects
GAP = 8.0                 # objects closer than this belong to the same figure
PAD = 6.0                 # margin added around a figure when cropping
MIN_W, MIN_H = 40.0, 30.0 # smallest vector figure worth an image (pt)
MIN_IMG = 24.0            # smallest raster image worth keeping (pt)
LABEL_REACH = 12.0        # text this close to a drawing is treated as its label


def _box(o) -> tuple:
    return (float(o["x0"]), float(o["top"]), float(o["x1"]), float(o["bottom"]))


def _inside(b, outer, tol=2.0) -> bool:
    return b[0] >= outer[0] - tol and b[1] >= outer[1] - tol and b[2] <= outer[2] + tol and b[3] <= outer[3] + tol


def _is_rounded_box(o) -> bool:
    """A closed path made mostly of horizontal/vertical runs: a rounded card,
    button or text box (web pages, UI captures), not a drawing."""
    pts = o.get("pts") or []
    if len(pts) < 8 or o["x1"] - o["x0"] < 15 or o["bottom"] - o["top"] < 15:
        return False
    if abs(pts[0][0] - pts[-1][0]) > 1 or abs(pts[0][1] - pts[-1][1]) > 1:
        return False
    segs = list(zip(pts, pts[1:]))
    axis = sum(1 for a, b in segs if abs(a[0] - b[0]) < 0.5 or abs(a[1] - b[1]) < 0.5)
    return axis >= 0.5 * len(segs)


def _is_complex(o) -> bool:
    """Curves and diagonal lines indicate drawings rather than table borders."""
    if o.get("object_type") == "curve":
        return not _is_rounded_box(o)
    if o.get("object_type") == "line":
        return abs(o["x1"] - o["x0"]) > 1 and abs(o["bottom"] - o["top"]) > 1
    return False


def _sig(kind: str, box: tuple) -> tuple:
    """Position/shape signature used to spot objects repeated on every page."""
    return (kind,) + tuple(int(round(v / 2.0)) for v in box)


def _find_tables(page) -> list:
    """Ruled tables on the page (pdfplumber), minus drawing frames."""
    try:
        tables = page.find_tables()
    except Exception:  # noqa: BLE001
        return []
    page_area = float(page.width) * float(page.height)
    complex_boxes = None
    kept = []
    for t in tables:
        b = t.bbox
        # A drawing frame (schematic border, slide outline) can be detected as one
        # page-sized "table"; if it holds many curves/diagonals it is a drawing.
        if (b[2] - b[0]) * (b[3] - b[1]) > 0.5 * page_area:
            if complex_boxes is None:
                complex_boxes = [_box(o) for o in list(page.curves) + list(page.lines) if _is_complex(o)]
            if sum(1 for cb in complex_boxes if _inside(cb, b)) >= 10:
                continue
        kept.append(t)
    return kept


_HANGUL = re.compile(r"[가-힣]")
_BULLET = re.compile(r"^([-•·∙▪■□○●◦▶➢※*]|\d+[.)]|[a-zA-Z][.)])\s")


def _clean_cell(text) -> str:
    """Cell text on one line: lines wrapped by a narrow column are re-joined."""
    if text is None:
        return ""  # covered by a merged cell
    lines = [" ".join(line.split()) for line in str(text).splitlines()]
    out = ""
    for line in (ln for ln in lines if ln):
        if not out:
            out = line
        elif _BULLET.match(line):
            out += "<br>" + line  # a real list inside the cell
        elif (_HANGUL.match(out[-1]) and _HANGUL.match(line[0])) or out[-1] in "-/":
            out += line  # Korean wraps mid-word; "2026-" + "06-16"
        else:
            out += " " + line
    return out.replace("|", "\\|")


def _table_markdown(table, page_area: float = 0.0) -> str:
    """Markdown table for a pdfplumber table, or "" when it is not really a table."""
    try:
        # A looser y tolerance keeps sub/superscripts (V_DS, T_C) on their line.
        rows = table.extract(y_tolerance=4)
    except Exception:  # noqa: BLE001
        return ""
    rows = [[_clean_cell(c) for c in row] for row in rows if row]
    rows = [r for r in rows if any(r)]
    if not rows:
        return ""
    n = max(len(r) for r in rows)
    cols = [[r[c] if c < len(r) else "" for r in rows] for c in range(n)]
    cols = [col for col in cols if any(col)]
    # Ruling lines that do not line up between rows split one column into two
    # that are never filled in the same row; fold such neighbours together.
    merged_cols: List[list] = []
    for col in cols:
        prev = merged_cols[-1] if merged_cols else None
        if prev is not None and not any(a and b for a, b in zip(prev, col)):
            merged_cols[-1] = [a or b for a, b in zip(prev, col)]
        else:
            merged_cols.append(col)
    rows = [list(r) for r in zip(*merged_cols)] if merged_cols else []
    # A single box around text (note, callout) or a one-column list reads better as text.
    if len(rows) < 2 or len(merged_cols) < 2:
        return ""
    # A page-sized frame with a few scattered labels (drawing border, cover
    # layout) is a layout grid, not a data table.
    if page_area and (table.bbox[2] - table.bbox[0]) * (table.bbox[3] - table.bbox[1]) > 0.5 * page_area:
        filled = sum(1 for r in rows for c in r if c)
        lengths = [len(c) for r in rows for c in r]
        if filled < 0.3 * len(rows) * len(merged_cols) or max(lengths) > 0.6 * sum(lengths):
            return ""
    lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(merged_cols)]
    lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(lines)


def _phrases(chars) -> List[tuple]:
    """[(cx, cy, n_chars)] for runs of tightly spaced characters on one line.

    Sentences and UI captions form long runs; drawing labels (R10, VCC33,
    "Host") stay short. Used to tell text layouts from real figures.
    """
    out = []
    cur = None  # [x0, top, x1, bottom, n, size]
    for c in sorted(chars, key=lambda c: (round(c["top"] / 2), c["x0"])):
        size = float(c.get("size") or 8)
        if cur and abs(c["top"] - cur[1]) < 2 and c["x0"] - cur[2] < 0.6 * size:
            cur[2] = max(cur[2], c["x1"])
            cur[3] = max(cur[3], c["bottom"])
            cur[4] += 0 if c["text"].isspace() else 1
        else:
            if cur:
                out.append(((cur[0] + cur[2]) / 2, (cur[1] + cur[3]) / 2, cur[4]))
            cur = [c["x0"], c["top"], c["x1"], c["bottom"], 0 if c["text"].isspace() else 1]
    if cur:
        out.append(((cur[0] + cur[2]) / 2, (cur[1] + cur[3]) / 2, cur[4]))
    return out


def _texty(f: dict, b) -> bool:
    """True when most text inside ``b`` sits in sentence-length runs."""
    runs = [n for x, y, n in f.get("phrases", ()) if b[0] <= x <= b[2] and b[1] <= y <= b[3]]
    total = sum(runs)
    return total > 0 and sum(n for n in runs if n >= 12) >= 0.35 * total


def _page_features(page, tables) -> dict:
    """Everything region detection needs, so each page is parsed only once."""
    W, H = float(page.width), float(page.height)
    images = []
    for i in page.images:
        b = _box(i)
        images.append((b, _sig("img", b)))
    graphics = []
    for o in list(page.curves) + list(page.rects) + list(page.lines):
        b = _box(o)
        graphics.append((b, _is_complex(o), _sig(o.get("object_type", "obj"), b)))
    chars = [((c["x0"] + c["x1"]) / 2, (c["top"] + c["bottom"]) / 2) for c in page.chars]
    return {
        "phrases": _phrases(page.chars),
        "W": W, "H": H, "ox": float(page.bbox[0]), "oy": float(page.bbox[1]),
        "rotation": int(getattr(page, "rotation", 0) or 0) % 360,
        "images": images, "graphics": graphics, "tables": [t.bbox for t in tables], "chars": chars,
    }


def _common_sigs(features: List[dict], ratio: float = 0.6) -> set:
    """Signatures present on most pages: watermarks, page frames, header logos."""
    n = len(features)
    if n < 3:
        return set()
    counts: dict = {}
    for f in features:
        sigs = {s for _, s in f["images"]} | {s for _, _, s in f["graphics"]}
        for s in sigs:
            counts[s] = counts.get(s, 0) + 1
    need = max(2, int(n * ratio + 0.999))
    return {s for s, c in counts.items() if c >= need}


def _find_regions(f: dict, common: set = frozenset()) -> List[tuple]:
    """Return [(x0, top, x1, bottom, alt)] of non-text regions for one page."""
    W, H, ox, oy = f["W"], f["H"], f["ox"], f["oy"]
    page_area = W * H
    chars = f["chars"]

    # Scanned page: one image covering most of the page and (almost) no text.
    # Checked before the repeat filter: every page of a scan repeats the same box.
    for b, _ in f["images"]:
        if (b[2] - b[0]) * (b[3] - b[1]) > 0.6 * page_area and len(chars) < 20:
            return [(ox, oy, ox + W, oy + H, "스캔 페이지")]

    tables = f["tables"]
    # (box, kind) with kind in {"img", "complex", "simple"}
    cands = []
    for b, s in f["images"]:
        if s not in common and b[2] - b[0] >= MIN_IMG and b[3] - b[1] >= MIN_IMG:
            cands.append((b, "img"))
    for b, cx, s in f["graphics"]:
        if s in common:
            continue  # watermark / template graphics repeated on every page
        if (b[2] - b[0]) * (b[3] - b[1]) > 0.85 * page_area:
            continue  # page frame / background
        if any(_inside(b, t) for t in tables):
            continue  # table borders are already text
        cands.append((b, "complex" if cx else "simple"))
    if not cands:
        return []

    # Cluster candidates on a coarse occupancy grid (linear in object count).
    gw, gh = int(W / GRID) + 2, int(H / GRID) + 2
    grid = [[0] * gw for _ in range(gh)]

    def cell(x, y):
        return (min(max(int((y - oy) / GRID), 0), gh - 1), min(max(int((x - ox) / GRID), 0), gw - 1))

    for b, _ in cands:
        r0, c0 = cell(b[0] - GAP / 2, b[1] - GAP / 2)
        r1, c1 = cell(b[2] + GAP / 2, b[3] + GAP / 2)
        for r in range(r0, r1 + 1):
            row = grid[r]
            for c in range(c0, c1 + 1):
                row[c] = -1
    label = 0
    for r in range(gh):
        for c in range(gw):
            if grid[r][c] == -1:
                label += 1
                grid[r][c] = label
                q = deque([(r, c)])
                while q:
                    y, x = q.popleft()
                    for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                        if 0 <= ny < gh and 0 <= nx < gw and grid[ny][nx] == -1:
                            grid[ny][nx] = label
                            q.append((ny, nx))

    comps: dict = {}
    for b, kind in cands:
        r, c = cell((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
        lab = grid[r][c]
        st = comps.setdefault(lab, {"box": list(b), "img": 0, "complex": 0, "simple": 0})
        bx = st["box"]
        bx[0], bx[1], bx[2], bx[3] = min(bx[0], b[0]), min(bx[1], b[1]), max(bx[2], b[2]), max(bx[3], b[3])
        st[kind] += 1

    regions = []
    for st in comps.values():
        b = st["box"]
        w, h = b[2] - b[0], b[3] - b[1]
        n_vec = st["complex"] + st["simple"]
        if st["img"]:
            keep, alt = True, ""
        else:
            if w < MIN_W or h < MIN_H:
                continue
            chars_in = sum(1 for x, y in chars if b[0] <= x <= b[2] and b[1] <= y <= b[3])
            if st["complex"] >= 3:
                keep = True
            elif n_vec >= 12 and chars_in <= 20:
                keep = True  # box-and-line drawing without much text
            else:
                keep = False  # borders, underlines, form/table grids
            # Big box grids full of text are tables/forms, not figures.
            if keep and st["complex"] < 10 and w * h > 0.5 * page_area and chars_in > 40:
                keep = False
            # A page-sized cluster of boxes and icons around sentences is a
            # text layout (printed web page, UI capture), already in the text.
            if keep and w * h > 0.4 * page_area and chars_in >= 150 and _texty(f, b):
                keep = False
            alt = "도표"
        if keep:
            regions.append([max(b[0] - PAD, ox), max(b[1] - PAD, oy),
                            min(b[2] + PAD, ox + W), min(b[3] + PAD, oy + H), alt])

    # Padding can make neighbours overlap; merge them.
    merged = True
    while merged:
        merged = False
        for i in range(len(regions)):
            for j in range(i + 1, len(regions)):
                a, c = regions[i], regions[j]
                if a[0] <= c[2] and c[0] <= a[2] and a[1] <= c[3] and c[1] <= a[3]:
                    regions[i] = [min(a[0], c[0]), min(a[1], c[1]), max(a[2], c[2]), max(a[3], c[3]),
                                  a[4] if a[4] == c[4] else "도표"]
                    del regions[j]
                    merged = True
                    break
            if merged:
                break

    # Pull in labels hugging a figure (titles, axis names) so they are not cut.
    for r in regions:
        if r[4] == "":
            continue  # photos/screenshots: keep the image's own edges
        for _ in range(2):
            for x, y in chars:
                if r[0] - LABEL_REACH <= x <= r[2] + LABEL_REACH and r[1] - LABEL_REACH <= y <= r[3] + LABEL_REACH:
                    r[0], r[1] = max(min(r[0], x - 6), ox), max(min(r[1], y - 8), oy)
                    r[2], r[3] = min(max(r[2], x + 6), ox + W), min(max(r[3], y + 8), oy + H)

    # Many separate figures filling the page (schematic sheets, poster layouts)
    # read better as one picture than as a handful of fragments.
    area = sum((r[2] - r[0]) * (r[3] - r[1]) for r in regions)
    if len(regions) >= 5 and area > 0.35 * page_area:
        regions = [[min(r[0] for r in regions), min(r[1] for r in regions),
                    max(r[2] for r in regions), max(r[3] for r in regions), "도표"]]
    return [tuple(r) for r in sorted(regions, key=lambda r: (r[1], r[0]))]


def _render_regions(pdf_doc, index: int, f: dict, regions) -> List[str]:
    """Render regions of page ``index`` and return markdown image snippets."""
    pg = pdf_doc[index]
    try:
        bitmap = pg.render(scale=RENDER_SCALE)
        full = bitmap.to_pil()
    finally:
        pg.close()
    ox, oy = f["ox"], f["oy"]
    rotated = f["rotation"] != 0
    out = []
    for x0, top, x1, bottom, alt in regions:
        if rotated:
            crop = full  # coordinates do not map simply onto a rotated render
        else:
            box = (int((x0 - ox) * RENDER_SCALE), int((top - oy) * RENDER_SCALE),
                   int((x1 - ox) * RENDER_SCALE), int((bottom - oy) * RENDER_SCALE))
            crop = full.crop(box)
        buf = io.BytesIO()
        crop.convert("RGB").save(buf, "PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        out.append(f"![{alt}](data:image/png;base64,{b64})")
    return out


def _layout_blocks(page, skip=()) -> List[tuple]:
    """[(top, lines)] for each top-level layout object, in pdfminer reading order.

    ``lines`` is [(x0, top, x1, bottom, text)] in page coordinates (top-down).
    Text lines whose centre falls inside a ``skip`` box (tables already emitted
    as markdown) are left out.
    """
    from pdfminer.layout import LTContainer, LTText, LTTextBox

    layout = page.layout
    page_top = float(layout.y1)
    blocks = []

    def geom(item) -> tuple:
        return (float(item.x0), page_top - float(item.y1), float(item.x1), page_top - float(item.y0))

    def skipped(g) -> bool:
        x, y = (g[0] + g[2]) / 2, (g[1] + g[3]) / 2
        return any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in skip)

    def collect(item, lines, loose):
        if isinstance(item, LTTextBox):
            for ln in item:
                g = geom(ln)
                text = ln.get_text().strip("\n")
                if text.strip() and not skipped(g):
                    lines.append(g + (text,))
        elif isinstance(item, LTContainer):
            for ch in item:
                collect(ch, lines, loose)
        elif isinstance(item, LTText):
            loose.append(item.get_text())

    for obj in layout:
        lines: List[tuple] = []
        loose: List[str] = []
        collect(obj, lines, loose)
        text = "".join(loose)
        if text.strip():
            g = geom(obj) if hasattr(obj, "x0") else (0.0, 0.0, 0.0, 0.0)
            if not skipped(g):
                lines.append(g + (text,))
        if lines:
            blocks.append((page_top - float(obj.y1), lines))
    return blocks


_CAPTION = re.compile(r"^\s*[<\[(]?\s*(그림|표|사진|도표|Figure|Fig\.?|Table|Chart)\s*[\d.\-]", re.I)
_PAGE_REF = re.compile(r"^\s*([_.·…]+\s*)?\d{1,4}\s*$")


def _compose_blocks(blocks, drop=()) -> List[tuple]:
    """[(top, text)]: drop lines inside figure boxes, re-join wrapped paragraphs.

    Text that is part of a drawing (labels inside a block diagram) is already in
    the figure image. Lines a PDF writer split into separate boxes are merged
    back when one continues the other (same column, next line, previous line
    running to the right edge), so paragraphs stay paragraphs.
    """
    items = []  # [x0, top, x1, bottom, last_x1, line_h, text, last_top]
    for top, lines in blocks:
        kept = [ln for ln in lines
                if _CAPTION.match(ln[4]) or not any(
                    b[0] <= (ln[0] + ln[2]) / 2 <= b[2] and b[1] <= (ln[1] + ln[3]) / 2 <= b[3] for b in drop)]
        if not kept:
            continue
        x0 = min(l[0] for l in kept); x1 = max(l[2] for l in kept)
        t = min(l[1] for l in kept); bt = max(l[3] for l in kept)
        last = kept[-1]
        items.append([x0, t, x1, bt, last[2], max(last[3] - last[1], 1.0),
                      "\n".join(l[4] for l in kept), last[1]])
    out: List[list] = []
    for it in items:
        if out:
            pv = out[-1]
            lh = pv[5]
            gap = it[1] - pv[3]
            if _PAGE_REF.match(it[6]) and abs(it[1] - pv[7]) < lh and it[0] > pv[0]:
                pv[6] = pv[6].rstrip() + " " + it[6].strip()  # TOC "Title … 12"
                continue
            right = max(pv[2], it[2])
            # Same column; a first-line indent may put the previous box to the right.
            if (-0.3 * lh <= gap <= 1.0 * lh and -3 * lh <= it[0] - pv[0] <= 1.5 * lh
                    and pv[4] >= right - 3 * lh and not _CAPTION.match(it[6])
                    and not _PAGE_REF.match(it[6])):
                pv[6] = pv[6] + "\n" + it[6]
                pv[0] = min(pv[0], it[0])
                pv[2], pv[3], pv[4], pv[5], pv[7] = right, it[3], it[4], it[5], it[7]
                continue
        out.append(it)
    return [(it[1], it[6]) for it in out]


class PdfImageConverter(DocumentConverter):
    """PDF -> Markdown with page markers and non-text regions as images."""

    def accepts(self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any) -> bool:
        return (stream_info.extension or "").lower() == ".pdf"

    def convert(self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any) -> DocumentConverterResult:
        import pdfplumber
        import pypdfium2 as pdfium
        from markitdown.converters._pdf_converter import (
            _extract_form_content_from_words,
            _merge_partial_numbering_lines,
        )

        data = file_stream.read()
        want_images = bool(kwargs.get("keep_data_uris"))
        pdf_doc = pdfium.PdfDocument(data) if want_images else None
        # (kind, page index, content) with kind in {"mark", "text", "img", "form"}
        chunks: List[tuple] = []
        try:
            # Pass 1: parse every page once - text plus the features needed to
            # find figures. Rendering waits until repeated objects are known.
            pages: List[tuple] = []  # (features, form, blocks, tables)
            with pdfplumber.open(io.BytesIO(data), laparams={}) as pdf:
                for page in pdf.pages:
                    tables = _find_tables(page)
                    feats = None
                    if want_images:
                        try:
                            feats = _page_features(page, tables)
                        except Exception:  # noqa: BLE001 - never lose the text
                            feats = None
                    # Ruled tables -> markdown tables; their text is not repeated.
                    md_tables = []  # (top, markdown, bbox)
                    for t in tables:
                        md = _table_markdown(t, float(page.width) * float(page.height))
                        if md:
                            md_tables.append((float(t.bbox[1]), md, t.bbox))
                    form = None
                    if not md_tables:
                        # Borderless tables/forms: MarkItDown's word-alignment heuristic.
                        form = _extract_form_content_from_words(page)
                    blocks = _layout_blocks(page, [b for _, _, b in md_tables]) if form is None else []
                    pages.append((feats, form, blocks, [(top, md) for top, md, _ in md_tables]))
                    page.close()
            n_pages = len(pages)

            # Pass 2: drop watermarks/template graphics, render figures, assemble.
            common = _common_sigs([p[0] for p in pages if p[0] is not None]) if want_images else set()
            for idx, (feats, form, blocks, md_tables) in enumerate(pages):
                chunks.append(("mark", idx, f"<!-- Page number: {idx + 1} -->"))
                regions = []
                if feats is not None:
                    try:
                        regions = _find_regions(feats, common)
                    except Exception:  # noqa: BLE001
                        regions = []
                images = _render_regions(pdf_doc, idx, feats, regions) if regions else []
                if form is not None:
                    if form.strip():
                        chunks.append(("form", idx, form.strip()))
                    chunks.extend(("img", idx, im) for im in images)
                    continue
                # Place images and tables before the first text block below their top edge.
                pending = sorted([(r[1], "img", im) for r, im in zip(regions, images)]
                                 + [(top, "table", md) for top, md in md_tables], key=lambda p: p[0])
                # Labels inside drawings are in the image already. Page-sized
                # drawings (schematics) keep their text: the image is too
                # dense to read every part number.
                page_area = feats["W"] * feats["H"] if feats else 0
                drop = [r for r in regions
                        if r[4] == "도표" and (r[2] - r[0]) * (r[3] - r[1]) < 0.5 * page_area]
                for top, text in _compose_blocks(blocks, drop):
                    while pending and pending[0][0] <= top:
                        _, kind, content = pending.pop(0)
                        chunks.append((kind, idx, content))
                    chunks.append(("text", idx, _merge_partial_numbering_lines(text).strip()))
                chunks.extend((kind, idx, content) for _, kind, content in pending)
        finally:
            if pdf_doc is not None:
                pdf_doc.close()

        chunks = [(kind, idx, _tidy(text) if kind in ("text", "form") else text) for kind, idx, text in chunks]
        chunks = _drop_running_text(chunks, n_pages)
        if not any(kind != "mark" and text.strip() for kind, _, text in chunks):
            raise ValueError("PDF에서 내용을 찾지 못했습니다.")
        markdown = "\n\n".join(text for _, _, text in chunks if text and text.strip())
        return DocumentConverterResult(markdown=markdown)


_LEADER = re.compile(r"\s*(?:_{4,}|\.{4,}|·{4,}|…{2,})\s*")


def _tidy(text: str) -> str:
    """Drop layout whitespace that costs tokens but carries no meaning.

    Justified text and column alignment leave runs of spaces; leading spaces
    would even turn a line into a markdown code block. Table-of-contents
    leaders (``Outline ______ 5``) become a single ``…``.
    """
    out = []
    for line in text.splitlines():
        line = _LEADER.sub(" … ", line)
        if line.lstrip().startswith("|"):
            line = re.sub(r" {2,}", " ", line.strip())
            line = re.sub(r"-{4,}", "---", line)
        else:
            line = " ".join(line.split())
        out.append(line)
    return "\n".join(out).strip()


def _running_key(text: str) -> str:
    """Normalise a short block so headers/footers with page numbers compare equal."""
    return re.sub(r"\d+", "#", " ".join(text.split()))


def _drop_running_text(chunks: List[tuple], n_pages: int) -> List[tuple]:
    """Remove short text blocks repeated on most pages (running headers/footers)."""
    if n_pages < 3:
        return chunks
    pages_by_key: dict = {}
    for kind, idx, text in chunks:
        if kind == "text" and len(text) <= 80:
            pages_by_key.setdefault(_running_key(text), set()).add(idx)
    need = max(3, int(n_pages * 0.5 + 0.999))
    running = {k for k, pages in pages_by_key.items() if len(pages) >= need}
    if not running:
        return chunks
    return [c for c in chunks if not (c[0] == "text" and len(c[2]) <= 80 and _running_key(c[2]) in running)]
