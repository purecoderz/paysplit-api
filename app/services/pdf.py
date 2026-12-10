"""Zero-dependency pure-Python PDF 1.4 generator for receipts and statements.

Uses standard PDF Type1 Helvetica / Helvetica-Bold fonts and strictly ASCII text
with proper PDF string escaping (`\\`, `(`, `)`). Never emits non-ASCII glyphs
such as the Naira sign; currency values are formatted as ASCII (e.g. NGN 100,000.00).
"""

from __future__ import annotations

from dataclasses import dataclass

PAGE_WIDTH = 595  # A4 width in points
PAGE_HEIGHT = 842  # A4 height in points
MARGIN_X = 48
MARGIN_TOP = 50
MARGIN_BOTTOM = 50


def sanitize_pdf_text(text: str) -> str:
    """Convert to printable ASCII and escape PDF string delimiters."""
    cleaned = "".join(ch if 32 <= ord(ch) <= 126 else "?" for ch in str(text))
    return (
        cleaned.replace("\\", "\\\\")
        .replace("(", "\\(")
        .replace(")", "\\)")
    )


def format_minor_currency(amount_minor: int, currency: str) -> str:
    """Format integer minor units as ASCII currency string without floats."""
    sign = "-" if amount_minor < 0 else ""
    whole, minor = divmod(abs(amount_minor), 100)
    return f"{sign}{currency.upper()} {whole:,}.{minor:02d}"


@dataclass(frozen=True, slots=True)
class PdfLine:
    text: str
    font: str = "F1"  # F1 = Helvetica, F2 = Helvetica-Bold
    size: int = 10
    leading: int = 14


def build_simple_pdf(title: str, subtitle: str, lines: list[PdfLine]) -> bytes:
    """Build a multi-page PDF 1.4 document from structured lines."""
    pages: list[list[tuple[int, PdfLine]]] = []
    current_page: list[tuple[int, PdfLine]] = []

    def _start_page(include_header: bool) -> int:
        y = PAGE_HEIGHT - MARGIN_TOP
        if include_header:
            current_page.append((y, PdfLine(title, font="F2", size=16, leading=22)))
            y -= 22
            if subtitle:
                current_page.append((y, PdfLine(subtitle, font="F1", size=10, leading=16)))
                y -= 20
            current_page.append((y, PdfLine("-" * 88, font="F1", size=9, leading=14)))
            y -= 16
        return y

    y = _start_page(include_header=True)
    for line in lines:
        if y - line.leading < MARGIN_BOTTOM:
            pages.append(current_page)
            current_page = []
            y = _start_page(include_header=False)
        current_page.append((y, line))
        y -= line.leading

    if current_page or not pages:
        pages.append(current_page)

    # PDF objects:
    # 1: Catalog
    # 2: Pages
    # 3: Font F1 (Helvetica)
    # 4: Font F2 (Helvetica-Bold)
    # For each page i:
    #   page_obj_id = 5 + i*2
    #   content_obj_id = 6 + i*2
    objects: list[bytes] = []
    page_ids: list[int] = []
    for idx in range(len(pages)):
        page_ids.append(5 + idx * 2)

    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids).encode("ascii")
    objects.append(
        b"<< /Type /Pages /Kids ["
        + kids
        + b"] /Count "
        + str(len(page_ids)).encode("ascii")
        + b" >>"
    )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")

    for idx, page_lines in enumerate(pages):
        content_id = 6 + idx * 2
        stream_cmds: list[str] = ["BT"]
        for y_pos, line in page_lines:
            safe = sanitize_pdf_text(line.text)
            stream_cmds.append(f"/{line.font} {line.size} Tf")
            stream_cmds.append(f"1 0 0 1 {MARGIN_X} {y_pos} Tm")
            stream_cmds.append(f"({safe}) Tj")
        # Footer with page number
        footer = sanitize_pdf_text(f"PaySplit | Page {idx + 1} of {len(pages)}")
        stream_cmds.append("/F1 8 Tf")
        stream_cmds.append(f"1 0 0 1 {MARGIN_X} 26 Tm")
        stream_cmds.append(f"({footer}) Tj")
        stream_cmds.append("ET")

        stream_bytes = "\n".join(stream_cmds).encode("ascii")
        page_dict = (
            f"<< /Type /Page /Parent 2 0 R "
            f"/MediaBox [0 0 {PAGE_WIDTH} {PAGE_HEIGHT}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")
        content_obj = (
            f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream"
        )
        objects.append(page_dict)
        objects.append(content_obj)

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj_num, obj_body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{obj_num} 0 obj\n".encode("ascii"))
        out.extend(obj_body)
        out.extend(b"\nendobj\n")

    xref_offset = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    out.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)
