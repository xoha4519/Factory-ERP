"""
exports.py
==========
Fully-offline document generation for Biosis Laboratories.

  * PDF   -> fpdf2   (pure-Python, no native deps -> bundles cleanly in PyInstaller)
  * Excel -> openpyxl (pure-Python .xlsx)

Both libraries run with zero network access, so exports work on a disconnected
factory PC. Layouts intentionally mirror the on-screen documents (A4, dark ink
on white, Authorized/Receiver signature baselines).
"""

from datetime import date
from io import BytesIO
from typing import List

from fpdf import FPDF
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment

BRAND = "Biosis Laboratories"

# A4 in millimetres, with 15 mm margins -> 180 mm usable width.
PAGE_W = 210
MARGIN = 15
USABLE = PAGE_W - 2 * MARGIN  # 180

INK = (15, 23, 42)       # slate-900
MUTED = (100, 116, 139)  # slate-500
RULE = (226, 232, 240)   # slate-200
HEADFILL = (241, 245, 249)  # slate-100


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _s(value) -> str:
    """Coerce to a latin-1-safe string (fpdf2 core fonts are latin-1)."""
    return str("" if value is None else value).encode("latin-1", "replace").decode("latin-1")


# Currency: Pakistani Rupee. Text prefix for PDFs, and an Excel number format
# so spreadsheet money cells render as "Rs. 1,234.00" while staying numeric.
CURRENCY_PREFIX = "Rs."
MONEY_FMT = '"Rs." #,##0.00'


def _money(n) -> str:
    try:
        return f"{CURRENCY_PREFIX} " + f"{float(n):,.2f}"
    except (TypeError, ValueError):
        return f"{CURRENCY_PREFIX} 0.00"


def _num(n) -> str:
    try:
        return f"{float(n):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _brand_header(pdf: FPDF, subtitle: str) -> None:
    pdf.set_font("Helvetica", "B", 18)
    pdf.set_text_color(*INK)
    pdf.cell(0, 8, _s(BRAND), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(*MUTED)
    pdf.cell(0, 5, _s(subtitle), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.set_draw_color(*RULE)
    pdf.line(MARGIN, pdf.get_y(), PAGE_W - MARGIN, pdf.get_y())
    pdf.ln(4)


def _signatures(pdf: FPDF, left: str = "Authorized Signature", right: str = "Receiver Signature") -> None:
    """Two signature baselines pinned near the page bottom (labels configurable)."""
    # Ensure enough room; otherwise start a fresh page so signatures never clip.
    if pdf.get_y() > (297 - MARGIN - 34):
        pdf.add_page()
    pdf.set_y(-32)
    y = pdf.get_y()
    half = USABLE / 2
    gap = 10
    left_x = MARGIN
    right_x = MARGIN + half + gap
    line_w = half - gap
    pdf.set_draw_color(*(51, 65, 85))
    pdf.line(left_x, y, left_x + line_w, y)
    pdf.line(right_x, y, right_x + line_w, y)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(*MUTED)
    pdf.set_xy(left_x, y + 1.5)
    pdf.cell(line_w, 5, _s(left), align="C")
    pdf.set_xy(right_x, y + 1.5)
    pdf.cell(line_w, 5, _s(right), align="C")


def _new_pdf() -> FPDF:
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.set_margins(MARGIN, MARGIN, MARGIN)
    pdf.add_page()
    return pdf


# ---------------------------------------------------------------------------
# INVOICE / CHALLAN  ->  PDF
# ---------------------------------------------------------------------------
def invoice_pdf(doc: dict) -> bytes:
    items = doc.get("items") or []
    subtotal = round(sum(float(i["quantity"]) * float(i["rate"]) for i in items), 2)
    apply_prev = bool(doc.get("apply_previous_balance"))
    prev = round(float(doc.get("previous_balance") or 0), 2) if apply_prev else 0.0
    final = round(subtotal + prev, 2)
    dtype = doc.get("document_type") or "Invoice"

    pdf = _new_pdf()
    _brand_header(pdf, f"{dtype}   .   Serial #{doc.get('sr_no', '-')}   .   {doc.get('invoice_date', '')}")

    # Party block
    pdf.set_text_color(*INK)
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 5, _s(doc.get("party_name") or doc.get("party_code", "")), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(*MUTED)
    line2 = "Code " + _s(doc.get("party_code", ""))
    if doc.get("city"):
        line2 += "   .   " + _s(doc["city"])
    pdf.cell(0, 5, line2, new_x="LMARGIN", new_y="NEXT")

    # Delivery logistics (captured for the challan)
    log = doc.get("logistics") or {}
    bits = []
    if log.get("bilty"):
        bits.append("Bilty " + _s(log["bilty"]))
    if log.get("packs"):
        bits.append(_s(log["packs"]) + " packs")
    if log.get("shipper"):
        bits.append("Shipper " + _s(log["shipper"]))
    if bits:
        pdf.set_text_color(*(71, 85, 105))
        pdf.cell(0, 5, _s("   .   ".join(bits)), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    # Items table
    widths = [96, 24, 30, 30]
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_fill_color(*HEADFILL)
    pdf.set_text_color(*(71, 85, 105))
    for w, txt, al in zip(widths, ["Item", "Qty", "Rate", "Net Amount"], ["L", "R", "R", "R"]):
        pdf.cell(w, 7, _s(txt), border=0, align=al, fill=True)
    pdf.ln(7)

    pdf.set_text_color(*INK)
    for it in items:
        net = float(it["quantity"]) * float(it["rate"])
        pdf.set_font("Helvetica", "", 9)
        pdf.cell(widths[0], 6, _s(it.get("product_name") or ("#" + str(it.get("product_id", "")))), border="B")
        pdf.cell(widths[1], 6, _num(it["quantity"]), border="B", align="R")
        pdf.cell(widths[2], 6, _num(it["rate"]), border="B", align="R")
        pdf.cell(widths[3], 6, _num(net), border="B", align="R")
        pdf.ln(6)
        sub = []
        if it.get("reg_no"):
            sub.append("Reg. No. " + _s(it["reg_no"]))
        if it.get("batch_number"):
            sub.append("Batch " + _s(it["batch_number"]))
        if it.get("expiry_date"):
            sub.append("Exp " + _s(it["expiry_date"]))
        if sub:
            pdf.set_font("Helvetica", "", 7)
            pdf.set_text_color(*(148, 163, 184))
            pdf.cell(widths[0], 4, _s("   .   ".join(sub)))
            pdf.ln(4)
            pdf.set_text_color(*INK)
    pdf.ln(3)

    # Totals
    def total_row(label, value, bold=False):
        pdf.set_font("Helvetica", "B" if bold else "", 10 if bold else 9)
        pdf.cell(USABLE - 60, 6, "", border=0)
        pdf.cell(30, 6, _s(label), align="R")
        pdf.cell(30, 6, _s(_money(value)), align="R")
        pdf.ln(6)

    total_row("Subtotal", subtotal)
    if apply_prev:
        total_row("Previous Balance", prev)
    total_row("Net Balance", final, bold=True)
    received = round(float(doc.get("amount_received") or 0), 2)
    if received:
        total_row("Amount Received", received)
        total_row("Balance Due", round(final - received, 2), bold=True)

    _signatures(pdf)
    return bytes(pdf.output())


# ---------------------------------------------------------------------------
# CUSTOMER LEDGER  ->  PDF
# ---------------------------------------------------------------------------
def ledger_pdf(party_code: str, party_name: str, entries: List[dict], closing: float) -> bytes:
    pdf = _new_pdf()
    _brand_header(pdf, "Customer Ledger Statement")

    pdf.set_font("Helvetica", "B", 11)
    pdf.set_text_color(*INK)
    pdf.cell(0, 5, _s(party_name or party_code), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(*MUTED)
    pdf.cell(0, 5, _s("Code " + str(party_code)), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    # Unified timeline: Date | Type | Ref | Details | Receivable | Payable | Balance
    widths = [20, 26, 22, 48, 22, 21, 21]
    headers = ["Date", "Type", "Ref #", "Item Details", "Receivable", "Payable", "Balance"]
    aligns = ["L", "L", "L", "L", "R", "R", "R"]
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_fill_color(*HEADFILL)
    pdf.set_text_color(*(71, 85, 105))
    for w, txt, al in zip(widths, headers, aligns):
        pdf.cell(w, 7, _s(txt), align=al, fill=True)
    pdf.ln(7)

    pdf.set_text_color(*INK)
    for en in entries:
        deb = en.get("debit") or 0
        cred = en.get("credit") or 0
        pdf.set_font("Helvetica", "", 8)
        pdf.cell(widths[0], 6, _s((en.get("date") or en.get("entry_date") or "")[:10]), border="B")
        pdf.cell(widths[1], 6, _s(en.get("doc_type") or "")[:16], border="B")
        pdf.cell(widths[2], 6, _s(en.get("doc_ref") or "")[:13], border="B")
        pdf.cell(widths[3], 6, _s(en.get("details") or en.get("description") or "")[:34], border="B")
        pdf.cell(widths[4], 6, _num(deb) if deb else "-", border="B", align="R")
        pdf.cell(widths[5], 6, _num(cred) if cred else "-", border="B", align="R")
        pdf.cell(widths[6], 6, _num(en.get("running_balance") or 0), border="B", align="R")
        pdf.ln(6)

    pdf.ln(2)
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(sum(widths[:4]), 7, _s("Closing Balance"), align="R")
    pdf.cell(widths[4], 7, _num(closing), align="R")
    pdf.ln(10)

    _signatures(pdf)
    return bytes(pdf.output())


# ---------------------------------------------------------------------------
# EXCEL exports
# ---------------------------------------------------------------------------
def _xlsx_bytes(wb: Workbook) -> bytes:
    bio = BytesIO()
    wb.save(bio)
    return bio.getvalue()


def _style_header(ws, row: int, headers: List[str]) -> None:
    for c, h in enumerate(headers, start=1):
        cell = ws.cell(row=row, column=c, value=h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="0D9488")  # emerald
        cell.alignment = Alignment(horizontal="center")


def ledger_xlsx(party_code: str, party_name: str, entries: List[dict], closing: float) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Ledger"
    ws["A1"] = BRAND
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = "Customer Ledger Statement"
    ws["A3"] = f"{party_name or party_code}  (Code {party_code})"

    hrow = 5
    _style_header(ws, hrow, ["Date", "Event / Type", "Ref #", "Item Details & Summary",
                             "Receivable", "Payable / Received", "Running Balance"])
    r = hrow + 1
    for en in entries:
        ws.cell(row=r, column=1, value=(en.get("date") or en.get("entry_date") or "")[:10])
        ws.cell(row=r, column=2, value=en.get("doc_type") or "")
        ws.cell(row=r, column=3, value=en.get("doc_ref") or "")
        ws.cell(row=r, column=4, value=en.get("details") or en.get("description") or "")
        ws.cell(row=r, column=5, value=float(en.get("debit") or 0))
        ws.cell(row=r, column=6, value=float(en.get("credit") or 0))
        ws.cell(row=r, column=7, value=float(en.get("running_balance") or 0))
        for col in (5, 6, 7):
            ws.cell(row=r, column=col).number_format = MONEY_FMT
        r += 1

    ws.cell(row=r + 1, column=4, value="Closing Balance").font = Font(bold=True)
    cb = ws.cell(row=r + 1, column=7, value=float(closing))
    cb.font = Font(bold=True)
    cb.number_format = MONEY_FMT

    for i, w in enumerate([13, 18, 14, 60, 15, 18, 17], start=1):
        ws.column_dimensions[chr(64 + i)].width = w
    ws.freeze_panes = "A6"
    return _xlsx_bytes(wb)


def procurement_xlsx(items: List[dict]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Procurement"
    ws["A1"] = BRAND
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = "Procurement Inventory  (Received / Used / Left)"

    hrow = 4
    _style_header(ws, hrow, ["Material", "Category", "Unit", "Received", "Used", "Left", "Updated"])
    r = hrow + 1
    for it in items:
        ws.cell(row=r, column=1, value=it.get("material_name"))
        ws.cell(row=r, column=2, value=it.get("category"))
        ws.cell(row=r, column=3, value=it.get("unit"))
        ws.cell(row=r, column=4, value=float(it.get("received") or 0))
        ws.cell(row=r, column=5, value=float(it.get("used") or 0))
        ws.cell(row=r, column=6, value=float(it.get("quantity_left") or 0))
        ws.cell(row=r, column=7, value=(it.get("updated_at") or "")[:19])
        for col in (4, 5, 6):
            ws.cell(row=r, column=col).number_format = "#,##0.00"
        r += 1

    for i, w in enumerate([34, 26, 10, 14, 14, 14, 20], start=1):
        ws.column_dimensions[chr(64 + i)].width = w
    ws.freeze_panes = "A5"
    return _xlsx_bytes(wb)


# ---------------------------------------------------------------------------
# PRODUCTION ORDER & RECIPE MANIFEST  ->  PDF
# ---------------------------------------------------------------------------
def production_pdf(plan: dict) -> bytes:
    pdf = _new_pdf()
    _brand_header(pdf, "Production Order & Recipe Manifest   .   " + date.today().isoformat())

    widths = [62, 26, 32, 28, 32]  # sum = 180
    heads = ["Raw Material", "Per Unit", "Total Req.", "Unit Cost", "Subtotal"]
    aligns = ["L", "R", "R", "R", "R"]

    for line in plan.get("lines", []):
        # Product sub-header: Name -> Target volume
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(*INK)
        pdf.set_fill_color(*HEADFILL)
        pdf.cell(0, 7, _s(f"{line['product_name']}   ->   Target: {_num(line['target_quantity'])} units"),
                 new_x="LMARGIN", new_y="NEXT", fill=True)

        if not line.get("has_recipe"):
            pdf.set_font("Helvetica", "I", 9)
            pdf.set_text_color(*MUTED)
            pdf.cell(0, 6, _s("No saved recipe for this product."), new_x="LMARGIN", new_y="NEXT")
            pdf.ln(3)
            continue

        # Column header
        pdf.set_font("Helvetica", "B", 8)
        pdf.set_text_color(*MUTED)
        pdf.set_fill_color(248, 250, 252)
        for w, t, al in zip(widths, heads, aligns):
            pdf.cell(w, 6, _s(t), align=al, fill=True)
        pdf.ln(6)

        # Material rows
        pdf.set_text_color(*INK)
        pdf.set_font("Helvetica", "", 9)
        for m in line["materials"]:
            pdf.cell(widths[0], 6, _s(m["material_name"])[:38], border="B")
            pdf.cell(widths[1], 6, _num(m["required_quantity_per_unit"]), border="B", align="R")
            pdf.cell(widths[2], 6, _num(m["total_required"]), border="B", align="R")
            pdf.cell(widths[3], 6, _num(m["unit_cost"]), border="B", align="R")
            pdf.cell(widths[4], 6, _num(m["subtotal"]), border="B", align="R")
            pdf.ln(6)

        # Per-product material cost
        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(sum(widths[:4]), 6, _s(f"Material cost -- {line['product_name']}"), align="R")
        pdf.cell(widths[4], 6, _num(line["product_material_cost"]), align="R")
        pdf.ln(10)

    # Master total
    pdf.set_draw_color(*RULE)
    pdf.line(MARGIN, pdf.get_y(), PAGE_W - MARGIN, pdf.get_y())
    pdf.ln(3)
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_text_color(*INK)
    pdf.cell(USABLE - 45, 9, _s("TOTAL ESTIMATED MATERIAL COST"), align="R")
    pdf.cell(45, 9, _s(_money(plan.get("grand_total_cost", 0))), align="R")
    pdf.ln(12)

    _signatures(pdf, "Prepared By", "Approved By")
    return bytes(pdf.output())


# ---------------------------------------------------------------------------
# PRODUCTION PLAN  ->  Excel  (flat audit sheet + combined-materials sheet)
# ---------------------------------------------------------------------------
def production_xlsx(plan: dict) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Production Plan"
    ws["A1"] = BRAND
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = "Production Order & Recipe Manifest"
    ws["A3"] = "Date: " + date.today().isoformat()

    hrow = 5
    _style_header(ws, hrow, ["Product", "Target Qty", "Material", "Category",
                             "Per-Unit", "Total Required", "Unit Cost", "Subtotal"])
    r = hrow + 1
    for line in plan.get("lines", []):
        if not line.get("has_recipe"):
            ws.cell(row=r, column=1, value=line["product_name"])
            ws.cell(row=r, column=2, value=line["target_quantity"])
            ws.cell(row=r, column=3, value="(no saved recipe)")
            r += 1
            continue
        for m in line["materials"]:
            ws.cell(row=r, column=1, value=line["product_name"])
            ws.cell(row=r, column=2, value=line["target_quantity"])
            ws.cell(row=r, column=3, value=m["material_name"])
            ws.cell(row=r, column=4, value=m["category"])
            ws.cell(row=r, column=5, value=m["required_quantity_per_unit"])
            ws.cell(row=r, column=6, value=m["total_required"])
            ws.cell(row=r, column=7, value=m["unit_cost"])
            ws.cell(row=r, column=8, value=m["subtotal"])
            for col in (5, 6):   # quantities
                ws.cell(row=r, column=col).number_format = "#,##0.00"
            for col in (7, 8):   # money (Unit Cost, Subtotal)
                ws.cell(row=r, column=col).number_format = MONEY_FMT
            r += 1

    r += 1
    ws.cell(row=r, column=7, value="GRAND TOTAL").font = Font(bold=True)
    gt = ws.cell(row=r, column=8, value=float(plan.get("grand_total_cost", 0)))
    gt.font = Font(bold=True)
    gt.number_format = MONEY_FMT

    for i, w in enumerate([26, 12, 30, 22, 12, 16, 12, 14], start=1):
        ws.column_dimensions[chr(64 + i)].width = w
    ws.freeze_panes = "A6"

    # Combined-across-queue material rollup on a second sheet.
    if plan.get("combined_materials"):
        ws2 = wb.create_sheet("Combined Materials")
        ws2["A1"] = BRAND
        ws2["A1"].font = Font(bold=True, size=14)
        ws2["A2"] = "Combined Material Requirements"
        _style_header(ws2, 4, ["Material", "Category", "Total Required", "Subtotal"])
        rr = 5
        for m in plan["combined_materials"]:
            ws2.cell(row=rr, column=1, value=m["material_name"])
            ws2.cell(row=rr, column=2, value=m["category"])
            ws2.cell(row=rr, column=3, value=m["total_required"])
            ws2.cell(row=rr, column=4, value=m["subtotal"])
            ws2.cell(row=rr, column=3).number_format = "#,##0.00"   # Total Required (qty)
            ws2.cell(row=rr, column=4).number_format = MONEY_FMT     # Subtotal (money)
            rr += 1
        for i, w in enumerate([30, 22, 16, 14], start=1):
            ws2.column_dimensions[chr(64 + i)].width = w
        ws2.freeze_panes = "A5"

    return _xlsx_bytes(wb)


# ---------------------------------------------------------------------------
# LAYER 5 audit-ready reports: batch trace, near-expiry, audit trail
# ---------------------------------------------------------------------------
def _kv(pdf: FPDF, label: str, value: str) -> None:
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(*MUTED)
    pdf.cell(38, 6, _s(label))
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(*INK)
    pdf.cell(52, 6, _s(value), new_x="LMARGIN", new_y="NEXT")


def batch_trace_pdf(data: dict) -> bytes:
    pdf = _new_pdf()
    _brand_header(pdf, "Batch Trace Sheet   .   " + date.today().isoformat())

    pdf.set_font("Helvetica", "B", 12)
    pdf.set_text_color(*INK)
    pdf.cell(0, 7, _s(f"{data.get('product_name','')}  -  Lot {data.get('lot_number','')}"),
             new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    _kv(pdf, "Manufacture date", str(data.get("manufacture_date") or "-"))
    _kv(pdf, "Expiry date", str(data.get("expiry_date") or "-"))
    _kv(pdf, "QC status", str(data.get("qc_status") or "-"))
    _kv(pdf, "Qty produced", _num(data.get("quantity_produced")))
    _kv(pdf, "Qty remaining", _num(data.get("quantity_remaining")))
    _kv(pdf, "Qty dispatched", _num(data.get("quantity_dispatched")))
    pdf.ln(3)

    pdf.set_font("Helvetica", "B", 10)
    pdf.set_text_color(*INK)
    pdf.cell(0, 6, _s("Dispatch / Recall Trace"), new_x="LMARGIN", new_y="NEXT")
    widths = [30, 24, 86, 40]
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_fill_color(*HEADFILL)
    pdf.set_text_color(*MUTED)
    for w, t, al in zip(widths, ["Date", "Invoice #", "Party", "Quantity"], ["L", "L", "L", "R"]):
        pdf.cell(w, 7, _s(t), align=al, fill=True)
    pdf.ln(7)
    pdf.set_text_color(*INK)
    pdf.set_font("Helvetica", "", 9)
    allocs = data.get("allocations") or []
    if not allocs:
        pdf.set_font("Helvetica", "I", 9)
        pdf.set_text_color(*MUTED)
        pdf.cell(0, 6, _s("Not yet dispatched (full quantity still in stock)."), new_x="LMARGIN", new_y="NEXT")
    for a in allocs:
        pdf.cell(widths[0], 6, _s((a.get("invoice_date") or "")[:10]), border="B")
        pdf.cell(widths[1], 6, _s("#" + str(a.get("sr_no"))), border="B")
        pdf.cell(widths[2], 6, _s((a.get("party_name") or a.get("party_code") or ""))[:52], border="B")
        pdf.cell(widths[3], 6, _num(a.get("quantity")), border="B", align="R")
        pdf.ln(6)

    _signatures(pdf, "QA Officer", "Store In-charge")
    return bytes(pdf.output())


def batch_trace_xlsx(data: dict) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Batch Trace"
    ws["A1"] = BRAND
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = "Batch Trace Sheet"
    info = [
        ("Product", data.get("product_name")), ("Lot number", data.get("lot_number")),
        ("Manufacture date", data.get("manufacture_date")), ("Expiry date", data.get("expiry_date")),
        ("QC status", data.get("qc_status")), ("Qty produced", data.get("quantity_produced")),
        ("Qty remaining", data.get("quantity_remaining")), ("Qty dispatched", data.get("quantity_dispatched")),
    ]
    r = 4
    for k, v in info:
        ws.cell(row=r, column=1, value=k).font = Font(bold=True)
        ws.cell(row=r, column=2, value=v)
        r += 1
    r += 1
    _style_header(ws, r, ["Date", "Invoice #", "Party", "Quantity"])
    r += 1
    for a in (data.get("allocations") or []):
        ws.cell(row=r, column=1, value=(a.get("invoice_date") or "")[:10])
        ws.cell(row=r, column=2, value=a.get("sr_no"))
        ws.cell(row=r, column=3, value=a.get("party_name") or a.get("party_code"))
        ws.cell(row=r, column=4, value=a.get("quantity"))
        ws.cell(row=r, column=4).number_format = "#,##0.00"
        r += 1
    for i, w in enumerate([16, 12, 40, 14], start=1):
        ws.column_dimensions[chr(64 + i)].width = w
    return _xlsx_bytes(wb)


def expiry_pdf(rows: List[dict], days: int) -> bytes:
    pdf = _new_pdf()
    _brand_header(pdf, f"Near-Expiry & Expired Stock  (window {days} days)   .   " + date.today().isoformat())
    widths = [46, 30, 24, 16, 22, 20, 22]
    heads = ["Product", "Lot", "Expiry", "Days", "Remaining", "QC", "Status"]
    aligns = ["L", "L", "L", "R", "R", "L", "L"]
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_fill_color(*HEADFILL)
    pdf.set_text_color(*MUTED)
    for w, t, al in zip(widths, heads, aligns):
        pdf.cell(w, 7, _s(t), align=al, fill=True)
    pdf.ln(7)
    pdf.set_text_color(*INK)
    pdf.set_font("Helvetica", "", 8)
    if not rows:
        pdf.set_font("Helvetica", "I", 9)
        pdf.set_text_color(*MUTED)
        pdf.cell(0, 6, _s("No lots near expiry within the selected window."), new_x="LMARGIN", new_y="NEXT")
    for r in rows:
        pdf.cell(widths[0], 6, _s(r.get("product_name", ""))[:28], border="B")
        pdf.cell(widths[1], 6, _s(r.get("lot_number", ""))[:18], border="B")
        pdf.cell(widths[2], 6, _s(r.get("expiry_date", "")), border="B")
        pdf.cell(widths[3], 6, _s(str(r.get("days_to_expiry", ""))), border="B", align="R")
        pdf.cell(widths[4], 6, _num(r.get("quantity_remaining")), border="B", align="R")
        pdf.cell(widths[5], 6, _s(r.get("qc_status", "")), border="B")
        pdf.cell(widths[6], 6, _s(r.get("status", "")), border="B")
        pdf.ln(6)
    pdf.ln(4)
    _signatures(pdf, "Checked By", "QA Officer")
    return bytes(pdf.output())


def expiry_xlsx(rows: List[dict], days: int) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Near-Expiry"
    ws["A1"] = BRAND
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = f"Near-Expiry & Expired Stock (window {days} days)"
    _style_header(ws, 4, ["Product", "Lot", "Expiry", "Days To Expiry", "Remaining", "QC", "Status"])
    r = 5
    for row in rows:
        ws.cell(row=r, column=1, value=row.get("product_name"))
        ws.cell(row=r, column=2, value=row.get("lot_number"))
        ws.cell(row=r, column=3, value=row.get("expiry_date"))
        ws.cell(row=r, column=4, value=row.get("days_to_expiry"))
        ws.cell(row=r, column=5, value=row.get("quantity_remaining"))
        ws.cell(row=r, column=5).number_format = "#,##0.00"
        ws.cell(row=r, column=6, value=row.get("qc_status"))
        ws.cell(row=r, column=7, value=row.get("status"))
        r += 1
    for i, w in enumerate([30, 20, 14, 14, 14, 14, 14], start=1):
        ws.column_dimensions[chr(64 + i)].width = w
    ws.freeze_panes = "A5"
    return _xlsx_bytes(wb)


def audit_pdf(rows: List[dict]) -> bytes:
    pdf = _new_pdf()
    _brand_header(pdf, "Audit Trail   .   " + date.today().isoformat())
    widths = [34, 34, 24, 88]
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_fill_color(*HEADFILL)
    pdf.set_text_color(*MUTED)
    for w, t in zip(widths, ["Timestamp", "Action", "Entity", "Detail"]):
        pdf.cell(w, 7, _s(t), fill=True)
    pdf.ln(7)
    pdf.set_text_color(*INK)
    pdf.set_font("Helvetica", "", 8)
    for r in rows:
        pdf.cell(widths[0], 6, _s(r.get("ts", "")), border="B")
        pdf.cell(widths[1], 6, _s(r.get("action", ""))[:22], border="B")
        pdf.cell(widths[2], 6, _s((r.get("entity") or ""))[:14], border="B")
        pdf.cell(widths[3], 6, _s((r.get("detail") or ""))[:60], border="B")
        pdf.ln(6)
    return bytes(pdf.output())


def audit_xlsx(rows: List[dict]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Audit Trail"
    ws["A1"] = BRAND
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = "Audit Trail (audit-ready record)"
    _style_header(ws, 4, ["Timestamp", "Action", "Entity", "Entity ID", "Detail"])
    r = 5
    for row in rows:
        ws.cell(row=r, column=1, value=row.get("ts"))
        ws.cell(row=r, column=2, value=row.get("action"))
        ws.cell(row=r, column=3, value=row.get("entity"))
        ws.cell(row=r, column=4, value=row.get("entity_id"))
        ws.cell(row=r, column=5, value=row.get("detail"))
        r += 1
    for i, w in enumerate([20, 20, 14, 12, 60], start=1):
        ws.column_dimensions[chr(64 + i)].width = w
    ws.freeze_panes = "A5"
    return _xlsx_bytes(wb)


# ---------------------------------------------------------------------------
# DELIVERY CHALLAN  ->  PDF
# ---------------------------------------------------------------------------
def challan_pdf(doc: dict) -> bytes:
    pdf = _new_pdf()
    _brand_header(pdf, f"Delivery Challan   .   Receipt #{doc.get('challan_id', '-')}   .   {doc.get('challan_date', '')}")

    pdf.set_font("Helvetica", "B", 11)
    pdf.set_text_color(*INK)
    pdf.cell(0, 5, _s(doc.get("party_name") or doc.get("consignee") or "-"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(*MUTED)
    if doc.get("party_code"):
        pdf.cell(0, 5, _s("Code " + str(doc["party_code"])), new_x="LMARGIN", new_y="NEXT")
    if doc.get("address"):
        pdf.cell(0, 5, _s(doc["address"]), new_x="LMARGIN", new_y="NEXT")
    bits = []
    if doc.get("bilty_no"):
        bits.append("Bilty " + _s(doc["bilty_no"]))
    if doc.get("packs"):
        bits.append(_s(doc["packs"]) + " packs")
    if doc.get("shipper"):
        bits.append("Shipper " + _s(doc["shipper"]))
    if bits:
        pdf.set_text_color(*(71, 85, 105))
        pdf.cell(0, 5, _s("   .   ".join(bits)), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    widths = [66, 22, 26, 28, 38]
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_fill_color(*HEADFILL)
    pdf.set_text_color(*(71, 85, 105))
    for w, t, al in zip(widths, ["Item / Description", "Cartons", "Qty/Carton", "Total Qty", "Remarks"],
                        ["L", "R", "R", "R", "L"]):
        pdf.cell(w, 7, _s(t), align=al, fill=True)
    pdf.ln(7)
    pdf.set_text_color(*INK)
    pdf.set_font("Helvetica", "", 9)
    for it in (doc.get("items") or []):
        pdf.cell(widths[0], 6, _s(it.get("description", ""))[:40], border="B")
        pdf.cell(widths[1], 6, (_num(it["cartons"]) if it.get("cartons") is not None else "-"), border="B", align="R")
        pdf.cell(widths[2], 6, (_num(it["qty_per_carton"]) if it.get("qty_per_carton") is not None else "-"), border="B", align="R")
        total = it.get("quantity")
        unit = _s(it.get("unit") or "")
        pdf.cell(widths[3], 6, ((_num(total) + (" " + unit if unit else "")) if total is not None else "-"), border="B", align="R")
        pdf.cell(widths[4], 6, _s(it.get("remarks") or "")[:22], border="B")
        pdf.ln(6)
        if it.get("reg_no"):
            pdf.set_font("Helvetica", "", 7)
            pdf.set_text_color(*(148, 163, 184))
            pdf.cell(widths[0], 4, _s("Reg. No. " + str(it["reg_no"])))
            pdf.ln(4)
            pdf.set_font("Helvetica", "", 9)
            pdf.set_text_color(*INK)
    # Header-level packaging summary (total cartons / total units shipped)
    tc, tq = doc.get("total_cartons"), doc.get("total_quantity")
    if tc or tq:
        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(widths[0], 6, "Totals", align="R")
        pdf.cell(widths[1], 6, _num(tc or 0), align="R")
        pdf.cell(widths[2], 6, "")
        pdf.cell(widths[3], 6, _num(tq or 0), align="R")
        pdf.cell(widths[4], 6, "")
        pdf.ln(6)
        pdf.set_font("Helvetica", "", 9)
    if doc.get("remarks"):
        pdf.ln(3)
        pdf.set_font("Helvetica", "", 8)
        pdf.set_text_color(*MUTED)
        pdf.multi_cell(0, 4, _s("Remarks: " + doc["remarks"]))

    left = "Delivered By" + (f" -- {_s(doc['delivered_by'])}" if doc.get("delivered_by") else "")
    right = "Received By" + (f" -- {_s(doc['received_by'])}" if doc.get("received_by") else "")
    _signatures(pdf, left, right)
    return bytes(pdf.output())
