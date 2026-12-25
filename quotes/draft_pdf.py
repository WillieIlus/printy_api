from io import BytesIO

from quotes.draft_files import (
    build_dashboard_quote_file_payload,
    build_calculator_draft_file_payload,
    build_calculator_draft_group_payload,
)
from quotes.models import QuoteRequest

PDF_UNAVAILABLE_CODE = "pdf_unavailable"
PDF_UNAVAILABLE_DETAIL = (
    "Quote PDF download is not available yet because PDF export is postponed for the MVP."
)


def pdf_unavailable_payload() -> dict[str, str]:
    return {"code": PDF_UNAVAILABLE_CODE, "detail": PDF_UNAVAILABLE_DETAIL}


def _escape_pdf_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _render_simple_pdf(lines: list[str]) -> bytes:
    """Fallback PDF renderer when reportlab is unavailable."""
    sanitized = [line if line else " " for line in lines]
    content_lines = ["BT", "/F1 12 Tf", "50 780 Td", "14 TL"]
    for index, line in enumerate(sanitized):
        if index == 0:
            content_lines.append(f"({_escape_pdf_text(line)}) Tj")
        else:
            content_lines.append("T*")
            content_lines.append(f"({_escape_pdf_text(line)}) Tj")
    content_lines.append("ET")
    content = "\n".join(content_lines).encode("latin-1", errors="replace")

    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj",
        f"5 0 obj << /Length {len(content)} >> stream\n".encode("latin-1") + content + b"\nendstream endobj",
    ]

    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(pdf))
        pdf.extend(obj)
        pdf.extend(b"\n")
    xref_pos = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
    pdf.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode("latin-1"))
    pdf.extend(
        (
            f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF"
        ).encode("latin-1")
    )
    return bytes(pdf)


def _styles():
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="PrintyHeading", parent=styles["Heading1"], fontSize=18, leading=22, textColor=colors.HexColor("#101828"), spaceAfter=8))
    styles.add(ParagraphStyle(name="PrintySection", parent=styles["Heading2"], fontSize=13, leading=16, textColor=colors.HexColor("#E13515"), spaceAfter=6))
    styles.add(ParagraphStyle(name="PrintyBody", parent=styles["BodyText"], fontSize=9.5, leading=13, textColor=colors.HexColor("#334155")))
    styles.add(ParagraphStyle(name="PrintyMeta", parent=styles["BodyText"], fontSize=8.5, leading=11, textColor=colors.HexColor("#64748B")))
    return styles


def _draft_group_story(group: dict, styles) -> list:
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, Spacer, Table, TableStyle

    story = [
        Paragraph(group["shop_name"], styles["PrintySection"]),
        Paragraph(f"Status: {group['status'].title()}", styles["PrintyMeta"]),
        Paragraph(f"Subtotal: {group['shop_currency']} {group['subtotal']}", styles["PrintyBody"]),
        Spacer(1, 3 * mm),
    ]

    table_data = [["Item", "Qty", "Mode", "Total"]]
    for item in group["items"]:
        title = item["product_name"] or item["title"] or "Draft item"
        table_data.append([
            title,
            str(item["quantity"]),
            item.get("pricing_mode") or "-",
            item.get("line_total") or "Pending",
        ])

    table = Table(table_data, colWidths=[90 * mm, 18 * mm, 28 * mm, 30 * mm], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F8FAFC")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#CBD5E1")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(table)
    latest_sent_quote = group.get("latest_sent_quote")
    if latest_sent_quote:
        turnaround = latest_sent_quote.get("turnaround_hours")
        note = latest_sent_quote.get("note")
        story.append(Spacer(1, 3 * mm))
        story.append(
            Paragraph(
                f"Latest sent quote: {group['shop_currency']} {latest_sent_quote.get('total') or group['subtotal']}",
                styles["PrintyBody"],
            )
        )
        if turnaround:
            story.append(Paragraph(f"Turnaround: {turnaround} working hour(s)", styles["PrintyMeta"]))
        if latest_sent_quote.get("human_ready_text"):
            story.append(Paragraph(latest_sent_quote["human_ready_text"], styles["PrintyMeta"]))
        if note:
            story.append(Paragraph(f"Note: {note}", styles["PrintyMeta"]))
    story.append(Spacer(1, 6 * mm))
    return story


def render_calculator_draft_pdf(draft: QuoteRequest) -> bytes:
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ImportError:
        group = build_calculator_draft_group_payload(draft)
        lines = [
            "Printy Quote Draft",
            f"Shop: {group['shop_name']}",
            f"Currency: {group['shop_currency']}",
            "",
        ]
        for item in group["items"]:
            title = item["product_name"] or item["title"] or "Draft item"
            lines.append(f"{title} x {item['quantity']} = {item.get('line_total') or 'Pending'}")
        lines.append("")
        lines.append(f"Subtotal: {group['shop_currency']} {group['subtotal']}")
        return _render_simple_pdf(lines)

    buffer = BytesIO()
    styles = _styles()
    group = build_calculator_draft_group_payload(draft)

    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=15 * mm)
    story = [
        Paragraph("Printy Quote Draft", styles["PrintyHeading"]),
        Paragraph(f"Shop: {group['shop_name']}", styles["PrintyMeta"]),
        Paragraph(f"Currency: {group['shop_currency']}", styles["PrintyMeta"]),
        Spacer(1, 6 * mm),
    ]
    story.extend(_draft_group_story(group, styles))
    doc.build(story)
    return buffer.getvalue()


def render_calculator_draft_file_pdf(draft_file) -> bytes:
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ImportError:
        payload = build_calculator_draft_file_payload(draft_file)
        lines = [payload["company_name"], f"Quote file with {payload['shop_count']} shop section(s)", ""]
        for group in payload["shop_groups"]:
            lines.append(group["shop_name"])
            lines.append(f"Subtotal: {group['shop_currency']} {group['subtotal']}")
            for item in group["items"]:
                title = item["product_name"] or item["title"] or "Draft item"
                lines.append(f"- {title} x {item['quantity']} = {item.get('line_total') or 'Pending'}")
            lines.append("")
        return _render_simple_pdf(lines)

    buffer = BytesIO()
    styles = _styles()
    payload = build_calculator_draft_file_payload(draft_file)

    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=15 * mm)
    story = [
        Paragraph(payload["company_name"], styles["PrintyHeading"]),
        Paragraph(f"Quote file with {payload['shop_count']} shop section(s)", styles["PrintyMeta"]),
        Spacer(1, 6 * mm),
    ]

    for group in payload["shop_groups"]:
        story.extend(_draft_group_story(group, styles))

    doc.build(story)
    return buffer.getvalue()


def render_dashboard_quote_file_pdf(draft_file) -> bytes:
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ImportError:
        payload = build_dashboard_quote_file_payload(draft_file)
        lines = [payload["customer_name"], f"Quote file with {payload['shop_count']} shop section(s)"]
        if payload.get("contact_email"):
            lines.append(f"Email: {payload['contact_email']}")
        if payload.get("contact_phone"):
            lines.append(f"Phone: {payload['contact_phone']}")
        lines.append("")
        for group in payload["shop_groups"]:
            lines.append(group["shop_name"])
            lines.append(f"Status: {group['status']}")
            lines.append(f"Subtotal: {group['shop_currency']} {group['subtotal']}")
            for item in group["items"]:
                title = item["product_name"] or item["title"] or "Item"
                lines.append(f"- {title} x {item['quantity']} = {item.get('line_total') or 'Pending'}")
            latest_sent_quote = group.get("latest_sent_quote") or {}
            if latest_sent_quote.get("total"):
                lines.append(f"Latest sent quote total: {group['shop_currency']} {latest_sent_quote['total']}")
            lines.append("")
        return _render_simple_pdf(lines)

    buffer = BytesIO()
    styles = _styles()
    payload = build_dashboard_quote_file_payload(draft_file)

    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=15 * mm)
    story = [
        Paragraph(payload["customer_name"], styles["PrintyHeading"]),
        Paragraph(f"Quote file with {payload['shop_count']} shop section(s)", styles["PrintyMeta"]),
    ]

    if payload.get("contact_email"):
        story.append(Paragraph(f"Email: {payload['contact_email']}", styles["PrintyMeta"]))
    if payload.get("contact_phone"):
        story.append(Paragraph(f"Phone: {payload['contact_phone']}", styles["PrintyMeta"]))
    story.append(Spacer(1, 6 * mm))

    for group in payload["shop_groups"]:
        story.extend(_draft_group_story(group, styles))

    doc.build(story)
    return buffer.getvalue()


def _quotation_data(quote) -> dict:
    """Buyer-safe quotation facts: specification, total, validity, dates.

    This is a quotation only — never dressed up as a tax or eTIMS invoice.
    """
    from django.utils import timezone

    request_obj = getattr(quote, "quote_request", None)
    snapshot = getattr(quote, "response_snapshot", None) or {}
    if not isinstance(snapshot, dict):
        snapshot = {}
    currency = str(snapshot.get("currency") or "KES")

    def fmt_date(value):
        if not value:
            return ""
        try:
            return timezone.localtime(value).strftime("%d %B %Y")
        except Exception:
            return str(value)

    issued_at = getattr(quote, "sent_at", None) or getattr(quote, "created_at", None)
    expires_at = getattr(quote, "expires_at", None)

    # Expected ready date: stored estimate, else the frozen speed ready_by,
    # else working hours from the turnaround target.
    ready_by = getattr(quote, "estimated_ready_at", None)
    if ready_by is None:
        speed = snapshot.get("speed") if isinstance(snapshot.get("speed"), dict) else {}
        ready_raw = speed.get("ready_by") if speed else None
        if not ready_raw:
            for option in snapshot.get("speed_options") or []:
                if isinstance(option, dict) and option.get("ready_by"):
                    ready_raw = option["ready_by"]
                    break
        if ready_raw:
            from django.utils.dateparse import parse_datetime

            ready_by = parse_datetime(str(ready_raw))
    if ready_by is None and getattr(quote, "turnaround_hours", None) and issued_at:
        from jobs.timing import add_working_hours

        ready_by = add_working_hours(issued_at, quote.turnaround_hours)

    spec_lines: list[str] = []
    total_quantity = 0
    items = []
    if request_obj is not None:
        try:
            items = list(request_obj.items.all())
        except Exception:
            items = []
    for item in items:
        title = (getattr(item, "title", "") or "").strip()
        product = ""
        if getattr(item, "item_type", "") == "PRODUCT" and getattr(item, "product_id", None):
            product = getattr(getattr(item, "product", None), "name", "") or ""
        label = title or product or "Print job"
        qty = getattr(item, "quantity", None) or 0
        try:
            total_quantity += int(qty)
        except (TypeError, ValueError):
            pass
        spec = (getattr(item, "spec_text", "") or "").strip()
        sides = str(getattr(item, "sides", "") or "").strip()
        colour = str(getattr(item, "color_mode", "") or "").strip()
        bits = [spec] if spec else []
        lowered = spec.lower()
        if sides and sides.lower() not in lowered and "side" not in lowered and "duplex" not in lowered and "single" not in lowered:
            bits.append(sides.title())
        if colour and colour.lower() not in lowered and "color" not in lowered and "colour" not in lowered and "mono" not in lowered:
            bits.append(colour.title())
        line = f"{label}"
        if qty:
            line += f" x {qty}"
        if bits:
            line += " — " + ", ".join(bits)
        spec_lines.append(line)
    if not spec_lines and request_obj is not None:
        snap = getattr(request_obj, "request_snapshot", None) or {}
        if isinstance(snap, dict):
            width, height = snap.get("width_mm"), snap.get("height_mm")
            if width and height:
                spec_lines.append(f"Print job — {width} x {height} mm")
            total_quantity = int(snap.get("quantity") or 0) if str(snap.get("quantity") or "").isdigit() else total_quantity

    total = getattr(quote, "total", None)
    return {
        "currency": currency,
        "issued": fmt_date(issued_at),
        "valid_until": fmt_date(expires_at),
        "ready_by": fmt_date(ready_by),
        "quote_reference": getattr(quote, "quote_reference", "") or "",
        "request_reference": getattr(request_obj, "request_reference", "") or "",
        "customer_name": (getattr(request_obj, "customer_name", "") or "").strip(),
        "manager_name": "",
        "spec_lines": spec_lines,
        "total": str(total) if total is not None else "",
        "total_quantity": total_quantity,
        "note": (getattr(quote, "note", "") or "").strip(),
    }


def render_quotation_pdf(quote) -> bytes:
    """One-tap quotation PDF: specification, total, validity and date."""
    data = _quotation_data(quote)
    manager = getattr(getattr(quote, "quote_request", None), "assigned_manager", None)
    if manager is not None:
        data["manager_name"] = (getattr(manager, "name", "") or "").strip()

    footer = (
        "This is a quotation, not a tax invoice. Payment is made through Printy; "
        "your M-Pesa receipt is your payment record."
    )
    lines = ["Printy Quotation"]
    if data["issued"]:
        lines.append(f"Date: {data['issued']}")
    if data["quote_reference"]:
        lines.append(f"Quote reference: {data['quote_reference']}")
    if data["request_reference"]:
        lines.append(f"Request reference: {data['request_reference']}")
    if data["customer_name"]:
        lines.append(f"Customer: {data['customer_name']}")
    if data["manager_name"]:
        lines.append(f"Print manager: {data['manager_name']}")
    lines.append("")
    lines.append("Specification:")
    lines.extend(data["spec_lines"] or ["Print job"])
    lines.append("")
    if data["ready_by"]:
        lines.append(f"Expected ready by: {data['ready_by']}")
    if data["valid_until"]:
        lines.append(f"Valid until: {data['valid_until']}")
    else:
        lines.append("Validity: no expiry date set on this quotation — confirm with your manager before paying.")
    if data["total"]:
        lines.append(f"Total: {data['currency']} {data['total']}")
    if data["total_quantity"] and data["total"]:
        try:
            from decimal import Decimal

            per_piece = (Decimal(data["total"]) / Decimal(data["total_quantity"])).quantize(Decimal("0.01"))
            lines.append(f"({data['currency']} {per_piece} each)")
        except Exception:
            pass
    if data["note"]:
        lines.append("")
        lines.append(f"Note: {data['note']}")
    lines.append("")
    lines.append(footer)

    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError:
        return _render_simple_pdf(lines)

    from xml.sax.saxutils import escape as _xml_escape

    def p(text, style):
        return Paragraph(_xml_escape(str(text)).replace("\n", "<br/>"), styles[style])

    buffer = BytesIO()
    styles = _styles()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=15 * mm)
    story = [Paragraph("Printy Quotation", styles["PrintyHeading"])]
    meta_rows = []
    if data["issued"]:
        meta_rows.append(["Date", data["issued"]])
    if data["quote_reference"]:
        meta_rows.append(["Quote reference", data["quote_reference"]])
    if data["request_reference"]:
        meta_rows.append(["Request reference", data["request_reference"]])
    if data["customer_name"]:
        meta_rows.append(["Customer", data["customer_name"]])
    if data["manager_name"]:
        meta_rows.append(["Print manager", data["manager_name"]])
    if data["ready_by"]:
        meta_rows.append(["Expected ready by", data["ready_by"]])
    if data["valid_until"]:
        meta_rows.append(["Valid until", data["valid_until"]])
    else:
        meta_rows.append(["Validity", "No expiry date set on this quotation — confirm with your manager before paying."])
    if meta_rows:
        meta_table = Table([[p(k, "PrintyMeta"), p(v, "PrintyBody")] for k, v in meta_rows], colWidths=[38 * mm, 132 * mm])
        meta_table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
        story.append(meta_table)
    story.append(Spacer(1, 5 * mm))
    story.append(Paragraph("Specification", styles["PrintySection"]))
    for line in data["spec_lines"] or ["Print job"]:
        story.append(p(f"• {line}", "PrintyBody"))
    story.append(Spacer(1, 5 * mm))
    if data["total"]:
        total_line = f"Total: {data['currency']} {data['total']}"
        story.append(Paragraph(_xml_escape(total_line), styles["PrintySection"]))
    if data["total_quantity"] and data["total"]:
        try:
            from decimal import Decimal

            per_piece = (Decimal(data["total"]) / Decimal(data["total_quantity"])).quantize(Decimal("0.01"))
            story.append(p(f"({data['currency']} {per_piece} each)", "PrintyMeta"))
        except Exception:
            pass
    if data["note"]:
        story.append(Spacer(1, 4 * mm))
        story.append(p(f"Note: {data['note']}", "PrintyBody"))
    story.append(Spacer(1, 8 * mm))
    story.append(p(footer, "PrintyMeta"))
    doc.build(story)
    return buffer.getvalue()


__all__ = [
    "pdf_unavailable_payload",
    "render_calculator_draft_pdf",
    "render_calculator_draft_file_pdf",
    "render_dashboard_quote_file_pdf",
    "render_quotation_pdf",
]
