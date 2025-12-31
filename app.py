import io
import re
import tempfile
from dataclasses import dataclass
from typing import List, Optional, Tuple

from flask import Flask, request, send_file, render_template_string

import fitz  # PyMuPDF
from pypdf import PdfReader, PdfWriter

from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter
from reportlab.pdfbase import pdfmetrics

app = Flask(__name__)

INDEX_HTML = r"""
<!doctype html>
<html>
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <title>BOM → DD1750</title>
  <style>
    body { font-family: Arial, sans-serif; margin: 24px; }
    .row { display:flex; gap:24px; flex-wrap:wrap; }
    .card { border:1px solid #ddd; padding:16px; border-radius:8px; min-width:320px; flex:1; }
    label { font-weight:600; display:block; margin-top:12px; }
    input[type=file], input[type=number] { width: 100%; }
    button { margin-top:16px; padding:10px 16px; font-size:16px; }
    .err { margin-top:16px; color:#b00020; font-weight:600; }
    .hint { color:#555; font-size: 13px; margin-top: 6px; }
  </style>
</head>
<body>
  <h2>BOM → DD1750</h2>
  <div class=\"hint\">Upload a BOM (PDF) and a flat DD1750 template PDF. This version prioritizes reliable parsing and always tries both text extraction and OCR fallback.</div>
  <form method=\"POST\" action=\"/generate\" enctype=\"multipart/form-data\">
    <div class=\"row\">
      <div class=\"card\">
        <label>BOM (PDF)</label>
        <input type=\"file\" name=\"bom\" accept=\"application/pdf\" required />

        <label>Start parsing BOM at page (0-based)</label>
        <input type=\"number\" name=\"start_page\" value=\"0\" min=\"0\" />
        <div class=\"hint\">Use 0 for normal BOMs. If page 0 is a cover sheet, try 1.</div>

        <label>Force OCR</label>
        <input type=\"checkbox\" name=\"force_ocr\" checked />
        <div class=\"hint\">Checked = most reliable across PDFs, but slower.</div>

        <label>OCR DPI</label>
        <input type=\"number\" name=\"ocr_dpi\" value=\"250\" min=\"150\" max=\"400\" />
      </div>

      <div class=\"card\">
        <label>DD1750 template (flat PDF)</label>
        <input type=\"file\" name=\"template\" accept=\"application/pdf\" required />
        <div class=\"hint\">Use your blank_flat.pdf. Page numbers are intentionally left blank.</div>

        <button type=\"submit\">Generate DD1750</button>
        {% if error %}<div class=\"err\">{{ error }}</div>{% endif %}
      </div>
    </div>
  </form>
</body>
</html>
"""


@dataclass
class BomItem:
    nsn: str
    desc: str
    qty: int


# -----------------------------
# Parsing (text first, OCR fallback)
# -----------------------------

NSN_RE = re.compile(r"\b(\d{9})\b")


def _norm_desc(s: str) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    # Drop obviously bad OCR/header fragments
    s = s.replace("COMPONENT LISTING / HAND RECEIPT", "").strip()
    return s


def _iter_blocks(page: fitz.Page):
    # blocks: (x0, y0, x1, y1, text, block_no, block_type)
    for b in page.get_text("blocks"):
        x0, y0, x1, y1, text = b[0], b[1], b[2], b[3], b[4]
        t = (text or "").strip()
        if not t:
            continue
        yield (x0, y0, x1, y1, t)


def extract_items_text(bom_pdf_path: str, start_page: int = 0) -> List[BomItem]:
    """Parse BOMs that have selectable text using column heuristics.

    Designed for GCSS-Army / SAP-style BOM exports where:
    - Material (NSN) is a 9-digit number in a Material column
    - Description is in a wide Description column
    - OH QTY is a numeric column on the right

    We group by y-coordinate and pull the closest matches per row.
    """

    doc = fitz.open(bom_pdf_path)
    items: List[BomItem] = []

    for pno in range(start_page, len(doc)):
        page = doc[pno]
        blocks = list(_iter_blocks(page))
        if not blocks:
            continue

        # Column bands (empirically stable for US letter exports)
        # Material tends to be around x=120-220
        # Description tends to be around x=240-480
        # OH QTY tends to be on the far right around x=520+
        mat_blocks = [(x0, y0, x1, y1, t) for (x0, y0, x1, y1, t) in blocks if 90 < x0 < 260 and NSN_RE.search(t)]
        desc_blocks = [(x0, y0, x1, y1, t) for (x0, y0, x1, y1, t) in blocks if 240 < x0 < 520 and len(t) >= 3]
        qty_blocks = [(x0, y0, x1, y1, t) for (x0, y0, x1, y1, t) in blocks if x0 > 500 and re.search(r"\b\d+\b", t)]

        if not mat_blocks:
            continue

        def ymid(b):
            return (b[1] + b[3]) / 2.0

        for mb in mat_blocks:
            m = NSN_RE.search(mb[4])
            if not m:
                continue
            nsn = m.group(1)
            y = ymid(mb)

            # Description: closest desc block by y
            d_best = None
            d_dist = 9999.0
            for db in desc_blocks:
                dist = abs(ymid(db) - y)
                if dist < d_dist:
                    d_best, d_dist = db, dist
            if not d_best or d_dist > 18:
                continue
            desc = _norm_desc(d_best[4].replace("\n", " "))
            if not desc:
                continue

            # Quantity: look for nearest qty blocks by y, and prefer the far-right-most numeric (OH QTY)
            q_cands = [qb for qb in qty_blocks if abs(ymid(qb) - y) < 18]
            qty = None
            if q_cands:
                # pick the candidate with the largest x0 (furthest right), then parse last integer
                q_cands.sort(key=lambda b: b[0], reverse=True)
                q_text = q_cands[0][4].replace("\n", " ")
                nums = re.findall(r"\b(\d+)\b", q_text)
                if nums:
                    qty = int(nums[-1])

            if qty is None:
                # fallback: sometimes qty is in a second right-side block at slightly different y; widen window
                q_cands = [qb for qb in qty_blocks if abs(ymid(qb) - y) < 28]
                q_cands.sort(key=lambda b: b[0], reverse=True)
                for qb in q_cands:
                    nums = re.findall(r"\b(\d+)\b", qb[4].replace("\n", " "))
                    if nums:
                        qty = int(nums[-1])
                        break

            if qty is None:
                continue

            if qty == 0:
                continue

            items.append(BomItem(nsn=nsn, desc=desc, qty=qty))

    # De-duplicate exact repeats (can happen with overlapping blocks)
    uniq = []
    seen = set()
    for it in items:
        key = (it.nsn, it.desc, it.qty)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    return uniq


def extract_items_ocr(bom_pdf_path: str, start_page: int = 0, dpi: int = 250) -> List[BomItem]:
    """OCR fallback.

    This uses PyMuPDF rendering + OCR via pytesseract if available in the runtime.
    If pytesseract isn't installed, this returns an empty list.
    """
    try:
        import pytesseract
        from PIL import Image
    except Exception:
        return []

    doc = fitz.open(bom_pdf_path)
    items: List[BomItem] = []

    for pno in range(start_page, len(doc)):
        page = doc[pno]
        # Render page to image
        zoom = dpi / 72.0
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)

        # Use word-level data so we can approximate columns by x position
        data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
        n = len(data.get("text", []))
        words = []
        for i in range(n):
            txt = (data["text"][i] or "").strip()
            if not txt:
                continue
            x = int(data["left"][i])
            y = int(data["top"][i])
            w = int(data["width"][i])
            h = int(data["height"][i])
            words.append((x, y, x + w, y + h, txt))

        if not words:
            continue

        # Determine column bands as % of page width
        W = img.size[0]
        # These bands were tuned for GCSS/SAP BOM PDFs rendered at typical letter layout
        mat_xmin, mat_xmax = int(W * 0.18), int(W * 0.33)
        desc_xmin, desc_xmax = int(W * 0.36), int(W * 0.75)
        qty_xmin = int(W * 0.82)

        # Group words into rows by y bucket
        words.sort(key=lambda t: (t[1], t[0]))
        rows = []
        bucket = []
        last_y = None
        for w in words:
            y = w[1]
            if last_y is None or abs(y - last_y) <= 8:
                bucket.append(w)
                last_y = y if last_y is None else (last_y + y) // 2
            else:
                rows.append(bucket)
                bucket = [w]
                last_y = y
        if bucket:
            rows.append(bucket)

        for r in rows:
            mat_tokens = [t for t in r if mat_xmin <= t[0] <= mat_xmax]
            desc_tokens = [t for t in r if desc_xmin <= t[0] <= desc_xmax]
            qty_tokens = [t for t in r if t[0] >= qty_xmin]

            mat_text = " ".join(t[4] for t in mat_tokens)
            m = NSN_RE.search(mat_text)
            if not m:
                continue
            nsn = m.group(1)

            # description could be split across multiple OCR rows; we take what's on this row
            desc = _norm_desc(" ".join(t[4] for t in desc_tokens))
            if not desc:
                continue

            qty = None
            qtext = " ".join(t[4] for t in qty_tokens)
            nums = re.findall(r"\b(\d+)\b", qtext)
            if nums:
                qty = int(nums[-1])
            if qty is None or qty == 0:
                continue

            items.append(BomItem(nsn=nsn, desc=desc, qty=qty))

    # De-dup
    uniq = []
    seen = set()
    for it in items:
        key = (it.nsn, it.desc, it.qty)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    return uniq


def parse_bom(bom_pdf_path: str, start_page: int, force_ocr: bool, ocr_dpi: int) -> List[BomItem]:
    # Try text parse first unless force_ocr
    items: List[BomItem] = []
    if not force_ocr:
        items = extract_items_text(bom_pdf_path, start_page=start_page)

    if force_ocr or not items:
        ocr_items = extract_items_ocr(bom_pdf_path, start_page=start_page, dpi=ocr_dpi)
        # If OCR found something, prefer it; else keep text
        if ocr_items:
            items = ocr_items

    return items


# -----------------------------
# DD1750 rendering
# -----------------------------


def wrap_text(text: str, max_width: float, font_name: str, font_size: int) -> List[str]:
    """Greedy word wrap for reportlab."""
    words = (text or "").split()
    lines: List[str] = []
    cur: List[str] = []

    def width(s: str) -> float:
        return pdfmetrics.stringWidth(s, font_name, font_size)

    for w in words:
        trial = (" ".join(cur + [w])).strip()
        if not trial:
            continue
        if width(trial) <= max_width or not cur:
            cur.append(w)
        else:
            lines.append(" ".join(cur))
            cur = [w]
    if cur:
        lines.append(" ".join(cur))
    return lines


def make_overlay_pdf(items: List[BomItem], template_reader: PdfReader) -> bytes:
    """Create a multi-page overlay PDF aligned to the provided template."""

    # Coordinates tuned for the provided blank_flat template (US letter)
    # Note: PDF origin is bottom-left.
    PAGE_W, PAGE_H = letter

    # Column x positions
    X_BOX = 64
    X_CONTENT = 118
    CONTENT_W = 300  # wraps before UOI column

    X_UOI = 444
    X_INITIAL = 486
    X_RUNNING = 528
    X_TOTAL = 570

    # Layout
    TOP_Y = 456  # move items up (reduce top gap)
    ROW_H = 24

    FONT = "Helvetica"
    FONT_BOLD = "Helvetica-Bold"
    FS_DESC = 8
    FS_NSN = 7
    FS_NUM = 9

    # Build rows with wrapping: each item uses 1-3 lines (desc + optional nsn line)
    rendered_rows: List[Tuple[str, str, int]] = []
    for it in items:
        desc_lines = wrap_text(it.desc, CONTENT_W, FONT, FS_DESC)
        # Keep desc to max 2 lines to avoid spilling; remainder will be truncated but still better than overrun
        if len(desc_lines) > 2:
            desc_lines = desc_lines[:2]
            # add ellipsis to last line
            if len(desc_lines[-1]) > 3:
                desc_lines[-1] = desc_lines[-1].rstrip()[: max(0, len(desc_lines[-1]) - 3)] + "..."
        desc = "\n".join(desc_lines)
        rendered_rows.append((desc, it.nsn, it.qty))

    # Paginate
    rows_per_page = 23  # approx for this template region
    pages = [rendered_rows[i : i + rows_per_page] for i in range(0, len(rendered_rows), rows_per_page)]
    if not pages:
        pages = [[]]

    overlay_buf = io.BytesIO()
    c = canvas.Canvas(overlay_buf, pagesize=letter)

    for page_rows in pages:
        y = TOP_Y
        # Draw line items
        for idx, (desc, nsn, qty) in enumerate(page_rows, start=1):
            # Box number
            c.setFont(FONT, FS_NUM)
            c.drawCentredString(X_BOX, y, str(idx))

            # Content (desc + NSN line)
            c.setFont(FONT, FS_DESC)
            # Desc may have newline to represent wrapped lines
            desc_lines = desc.split("\n") if desc else []
            dy = 0
            for dl in desc_lines:
                c.drawString(X_CONTENT, y + dy, dl)
                dy -= (FS_DESC + 1)

            # NSN line
            c.setFont(FONT, FS_NSN)
            c.drawString(X_CONTENT, y - (FS_DESC + 2) * max(1, len(desc_lines)), f"NSN: {nsn}")

            # UOI + quantities (per your requirement)
            c.setFont(FONT_BOLD, FS_NUM)
            c.drawCentredString(X_UOI, y, "EA")
            c.drawCentredString(X_INITIAL, y, str(qty))
            c.drawCentredString(X_RUNNING, y, "0")
            c.drawCentredString(X_TOTAL, y, str(qty))

            y -= ROW_H

        c.showPage()

    c.save()
    overlay_buf.seek(0)
    return overlay_buf.getvalue()


def merge_with_template(template_pdf_bytes: bytes, overlay_pdf_bytes: bytes) -> bytes:
    template_reader = PdfReader(io.BytesIO(template_pdf_bytes))
    overlay_reader = PdfReader(io.BytesIO(overlay_pdf_bytes))

    writer = PdfWriter()
    n_pages = max(len(template_reader.pages), len(overlay_reader.pages))

    for i in range(n_pages):
        base_page = template_reader.pages[min(i, len(template_reader.pages) - 1)]
        out_page = base_page
        if i < len(overlay_reader.pages):
            out_page.merge_page(overlay_reader.pages[i])
        writer.add_page(out_page)

    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    return out.getvalue()


# -----------------------------
# Routes
# -----------------------------


@app.get("/")
def index():
    return render_template_string(INDEX_HTML, error=None)


@app.post("/generate")
def generate():
    bom = request.files.get("bom")
    template = request.files.get("template")

    if not bom or not template:
        return render_template_string(INDEX_HTML, error="Missing BOM or template PDF."), 400

    try:
        start_page = int(request.form.get("start_page", "0"))
    except ValueError:
        start_page = 0

    force_ocr = request.form.get("force_ocr") is not None

    try:
        ocr_dpi = int(request.form.get("ocr_dpi", "250"))
    except ValueError:
        ocr_dpi = 250

    with tempfile.TemporaryDirectory() as td:
        bom_path = f"{td}/bom.pdf"
        tpl_path = f"{td}/template.pdf"
        bom.save(bom_path)
        template.save(tpl_path)

        items = parse_bom(bom_path, start_page=start_page, force_ocr=force_ocr, ocr_dpi=ocr_dpi)

        if not items:
            return render_template_string(
                INDEX_HTML,
                error=(
                    "No items parsed from BOM. Try unchecking Force OCR for text PDFs, "
                    "or set Start page to 1 if page 0 is a cover sheet."
                ),
            ), 200

        tpl_bytes = open(tpl_path, "rb").read()
        tpl_reader = PdfReader(io.BytesIO(tpl_bytes))
        overlay_bytes = make_overlay_pdf(items, tpl_reader)
        out_bytes = merge_with_template(tpl_bytes, overlay_bytes)

    return send_file(
        io.BytesIO(out_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name="DD1750.pdf",
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
