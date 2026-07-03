"""
app.py
======
FastAPI backend for the Pharmaceutical Factory ERP & Inventory application.

Modules covered
---------------
1. Master Data .......... Parties, Products (+ low-stock alerts, stock-in)
2. Procurement .......... Received / Used / Left across three stock buckets
3. Billing & Inventory .. Invoices / Estimates with auto price fetch, auto
                          Net Amount, auto Serial # + Date, and automatic
                          Finished-Goods deduction
4. Accounts Receivable .. Customer ledger (Debit/Credit), Receive Payment,
                          and the "carry previous balance forward" toggle

Run from source
---------------
    pip install -r requirements.txt
    python app.py
    # Interactive API docs (great for testing before a UI exists):
    #   http://127.0.0.1:8000/docs

Key accounting rule implemented below
-------------------------------------
When an INVOICE is saved we post a ledger DEBIT equal to the invoice SUBTOTAL
(the value of goods sold on this document) -- NOT the final_net_balance. The
previous balance already lives in the ledger from earlier entries, so posting
the subtotal avoids double-counting. ``final_net_balance`` is a presentation
figure shown on the printed bill.

ESTIMATES are treated as non-binding quotations: they do NOT deduct stock and do
NOT post to the ledger. (Change the ``document_type == 'Invoice'`` guards in
create_invoice / void_invoice if your workflow reserves stock on estimates.)
"""

from typing import List, Optional
from typing import Literal

import os
import sys
import time
import threading

import uvicorn
from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from contextlib import asynccontextmanager

import exports
from database import get_connection, init_db, resource_path, close_database

# Local server binding for the desktop container -- loopback only, 100% offline.
HOST = "127.0.0.1"
PORT = 8000

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Ensure the database + schema exist before serving any request."""
    path = init_db()
    print(f"[startup] Database ready at: {path}")
    yield


app = FastAPI(
    title="Biosis Laboratories — Factory ERP & Inventory",
    description="Offline SQLite backend for master data, procurement, billing and A/R.",
    version="2.0.0",
    lifespan=lifespan,
)

# Permissive CORS so a locally served UI (or the /docs page) can call the API.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Serve vendored, offline static assets (local Tailwind build, etc.). Resolved
# via resource_path so it works from source AND from the PyInstaller bundle
# (build with: --add-data "static;static").
_static_dir = resource_path("static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")


# ===========================================================================
# Pydantic request models (automatic validation + editable in /docs)
# ===========================================================================
class PartyIn(BaseModel):
    party_code: str = Field(..., min_length=1, description="Unique party code")
    party_name: str = Field(..., min_length=1)
    address: Optional[str] = None
    city: Optional[str] = None
    party_type: Literal["Supplier", "Recipient"]


class PartyUpdate(BaseModel):
    party_name: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    party_type: Optional[Literal["Supplier", "Recipient"]] = None


class ProductIn(BaseModel):
    product_name: str = Field(..., min_length=1)
    fixed_net_trade_price: float = Field(0, ge=0)
    packing_unit: Optional[str] = None
    min_stock_alert_level: float = Field(0, ge=0)
    current_stock: float = Field(0, ge=0, description="Opening finished-goods stock")


class ProductUpdate(BaseModel):
    product_name: Optional[str] = None
    fixed_net_trade_price: Optional[float] = Field(None, ge=0)
    packing_unit: Optional[str] = None
    min_stock_alert_level: Optional[float] = Field(None, ge=0)


class StockMovement(BaseModel):
    quantity: float = Field(..., gt=0)
    note: Optional[str] = None


class ProcurementIn(BaseModel):
    material_name: str = Field(..., min_length=1)
    category: Literal["Raw Material", "Packaging Material", "Containers/Primary Packaging"]
    supplier_code: Optional[str] = None
    unit: Optional[str] = None
    received: float = Field(0, ge=0)
    used: float = Field(0, ge=0)


class ProcurementUpdate(BaseModel):
    material_name: Optional[str] = None
    category: Optional[Literal["Raw Material", "Packaging Material", "Containers/Primary Packaging"]] = None
    supplier_code: Optional[str] = None
    unit: Optional[str] = None
    received: Optional[float] = Field(None, ge=0)
    used: Optional[float] = Field(None, ge=0)


class InvoiceItemIn(BaseModel):
    product_id: int
    quantity: float = Field(..., gt=0)
    batch_number: Optional[str] = None
    expiry_date: Optional[str] = None  # ISO string, e.g. "2027-12-31"


class InvoiceCreate(BaseModel):
    party_code: str
    document_type: Literal["Invoice", "Estimate"] = "Invoice"
    invoice_date: Optional[str] = None            # defaults to today if omitted
    apply_previous_balance: bool = False          # "Previous Balance" toggle
    allow_negative_stock: bool = False            # safeguard: block overselling by default
    items: List[InvoiceItemIn]


class PaymentCreate(BaseModel):
    party_code: str
    amount: float = Field(..., gt=0)
    payment_mode: Literal["Cash", "Bank", "Cheque"]
    description: Optional[str] = None
    date: Optional[str] = None


# ===========================================================================
# Small helpers
# ===========================================================================
def _rows(cur) -> List[dict]:
    return [dict(r) for r in cur.fetchall()]


def _get_balance(cur, party_code: str) -> float:
    """Outstanding balance for a party = total debits - total credits."""
    row = cur.execute(
        "SELECT COALESCE(SUM(debit) - SUM(credit), 0) AS bal "
        "FROM customer_ledger WHERE party_code = ?",
        (party_code,),
    ).fetchone()
    return round(row["bal"] or 0.0, 2)


def _require_party(cur, party_code: str) -> None:
    if cur.execute("SELECT 1 FROM parties WHERE party_code = ?", (party_code,)).fetchone() is None:
        raise HTTPException(status_code=404, detail=f"Party '{party_code}' not found.")


# ===========================================================================
# 1) MASTER DATA -- PARTIES
# ===========================================================================
@app.post("/parties", status_code=201, tags=["Parties"])
def create_party(party: PartyIn):
    with get_connection() as conn:  # sqlite3 connection is a context manager: commits/rolls back
        try:
            conn.execute(
                "INSERT INTO parties (party_code, party_name, address, city, party_type) "
                "VALUES (?, ?, ?, ?, ?)",
                (party.party_code, party.party_name, party.address, party.city, party.party_type),
            )
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Could not create party: {e}")
    return {"detail": "Party created.", "party_code": party.party_code}


@app.get("/parties", tags=["Parties"])
def list_parties(party_type: Optional[Literal["Supplier", "Recipient"]] = None):
    with get_connection() as conn:
        if party_type:
            cur = conn.execute("SELECT * FROM parties WHERE party_type = ? ORDER BY party_name", (party_type,))
        else:
            cur = conn.execute("SELECT * FROM parties ORDER BY party_name")
        return _rows(cur)


@app.get("/parties/{party_code}", tags=["Parties"])
def get_party(party_code: str):
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM parties WHERE party_code = ?", (party_code,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Party not found.")
    return dict(row)


@app.put("/parties/{party_code}", tags=["Parties"])
def update_party(party_code: str, party: PartyUpdate):
    fields = party.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(status_code=400, detail="No fields to update.")
    assignments = ", ".join(f"{k} = ?" for k in fields)
    with get_connection() as conn:
        cur = conn.execute(
            f"UPDATE parties SET {assignments} WHERE party_code = ?",
            (*fields.values(), party_code),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Party not found.")
    return {"detail": "Party updated."}


@app.delete("/parties/{party_code}", tags=["Parties"])
def delete_party(party_code: str):
    with get_connection() as conn:
        try:
            cur = conn.execute("DELETE FROM parties WHERE party_code = ?", (party_code,))
        except Exception:
            raise HTTPException(status_code=400, detail="Party is referenced by invoices/ledger and cannot be deleted.")
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Party not found.")
    return {"detail": "Party deleted."}


# ===========================================================================
# 1) MASTER DATA -- PRODUCTS
# ===========================================================================
@app.post("/products", status_code=201, tags=["Products"])
def create_product(product: ProductIn):
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO products (product_name, fixed_net_trade_price, packing_unit, "
            "min_stock_alert_level, current_stock) VALUES (?, ?, ?, ?, ?)",
            (product.product_name, product.fixed_net_trade_price, product.packing_unit,
             product.min_stock_alert_level, product.current_stock),
        )
        product_id = cur.lastrowid
    return {"detail": "Product created.", "product_id": product_id}


@app.get("/products", tags=["Products"])
def list_products():
    with get_connection() as conn:
        return _rows(conn.execute("SELECT * FROM products ORDER BY product_name"))


@app.get("/products/low-stock", tags=["Products"])
def low_stock_alerts():
    """Products at or below their Min Stock Alert Level."""
    with get_connection() as conn:
        return _rows(conn.execute(
            "SELECT *, (min_stock_alert_level - current_stock) AS shortfall "
            "FROM products WHERE current_stock <= min_stock_alert_level "
            "ORDER BY shortfall DESC"
        ))


@app.get("/products/{product_id}", tags=["Products"])
def get_product(product_id: int):
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM products WHERE product_id = ?", (product_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    return dict(row)


@app.put("/products/{product_id}", tags=["Products"])
def update_product(product_id: int, product: ProductUpdate):
    fields = product.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(status_code=400, detail="No fields to update.")
    assignments = ", ".join(f"{k} = ?" for k in fields)
    with get_connection() as conn:
        cur = conn.execute(
            f"UPDATE products SET {assignments} WHERE product_id = ?",
            (*fields.values(), product_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Product not found.")
    return {"detail": "Product updated."}


@app.post("/products/{product_id}/stock-in", tags=["Products"])
def stock_in(product_id: int, movement: StockMovement):
    """
    Add finished goods to inventory (e.g. after a production run).

    The spec only describes stock going DOWN at billing time; this endpoint lets
    stock go UP so the finished-goods figure reflects reality.
    """
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE products SET current_stock = current_stock + ? WHERE product_id = ?",
            (movement.quantity, product_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Product not found.")
        new_stock = conn.execute(
            "SELECT current_stock FROM products WHERE product_id = ?", (product_id,)
        ).fetchone()["current_stock"]
    return {"detail": "Stock added.", "product_id": product_id, "current_stock": new_stock}


@app.delete("/products/{product_id}", tags=["Products"])
def delete_product(product_id: int):
    with get_connection() as conn:
        try:
            cur = conn.execute("DELETE FROM products WHERE product_id = ?", (product_id,))
        except Exception:
            raise HTTPException(status_code=400, detail="Product is referenced by invoices and cannot be deleted.")
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Product not found.")
    return {"detail": "Product deleted."}


# ===========================================================================
# 2) PROCUREMENT -- Received / Used / Left
# ===========================================================================
@app.post("/procurement", status_code=201, tags=["Procurement"])
def create_procurement_item(item: ProcurementIn):
    if item.supplier_code:
        with get_connection() as conn:
            _require_party(conn, item.supplier_code)
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO procurement_inventory (material_name, category, supplier_code, unit, received, used) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (item.material_name, item.category, item.supplier_code, item.unit, item.received, item.used),
        )
        item_id = cur.lastrowid
        row = conn.execute("SELECT * FROM procurement_inventory WHERE item_id = ?", (item_id,)).fetchone()
    return dict(row)  # includes auto-calculated quantity_left


@app.get("/procurement", tags=["Procurement"])
def list_procurement(
    category: Optional[Literal["Raw Material", "Packaging Material", "Containers/Primary Packaging"]] = None
):
    with get_connection() as conn:
        if category:
            cur = conn.execute(
                "SELECT * FROM procurement_inventory WHERE category = ? ORDER BY material_name", (category,)
            )
        else:
            cur = conn.execute("SELECT * FROM procurement_inventory ORDER BY category, material_name")
        return _rows(cur)


@app.get("/procurement/{item_id}", tags=["Procurement"])
def get_procurement_item(item_id: int):
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM procurement_inventory WHERE item_id = ?", (item_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Procurement item not found.")
    return dict(row)


@app.put("/procurement/{item_id}", tags=["Procurement"])
def update_procurement_item(item_id: int, item: ProcurementUpdate):
    fields = item.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(status_code=400, detail="No fields to update.")
    assignments = ", ".join(f"{k} = ?" for k in fields)
    # keep updated_at fresh
    with get_connection() as conn:
        cur = conn.execute(
            f"UPDATE procurement_inventory SET {assignments}, updated_at = datetime('now','localtime') "
            f"WHERE item_id = ?",
            (*fields.values(), item_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Procurement item not found.")
        row = conn.execute("SELECT * FROM procurement_inventory WHERE item_id = ?", (item_id,)).fetchone()
    return dict(row)  # quantity_left recomputed automatically


@app.post("/procurement/{item_id}/receive", tags=["Procurement"])
def receive_material(item_id: int, movement: StockMovement):
    """Add to 'Received' (a new delivery arrived). Left auto-updates."""
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE procurement_inventory SET received = received + ?, "
            "updated_at = datetime('now','localtime') WHERE item_id = ?",
            (movement.quantity, item_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Procurement item not found.")
        row = conn.execute("SELECT * FROM procurement_inventory WHERE item_id = ?", (item_id,)).fetchone()
    return dict(row)


@app.post("/procurement/{item_id}/use", tags=["Procurement"])
def use_material(item_id: int, movement: StockMovement):
    """Add to 'Used' (material consumed in production). Left auto-updates."""
    with get_connection() as conn:
        row = conn.execute("SELECT received, used FROM procurement_inventory WHERE item_id = ?", (item_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Procurement item not found.")
        if (row["used"] + movement.quantity) > row["received"]:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot use {movement.quantity}: only {row['received'] - row['used']} left.",
            )
        conn.execute(
            "UPDATE procurement_inventory SET used = used + ?, "
            "updated_at = datetime('now','localtime') WHERE item_id = ?",
            (movement.quantity, item_id),
        )
        row = conn.execute("SELECT * FROM procurement_inventory WHERE item_id = ?", (item_id,)).fetchone()
    return dict(row)


@app.delete("/procurement/{item_id}", tags=["Procurement"])
def delete_procurement_item(item_id: int):
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM procurement_inventory WHERE item_id = ?", (item_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Procurement item not found.")
    return {"detail": "Procurement item deleted."}


# ===========================================================================
# 3) BILLING & INVENTORY  +  4) ACCOUNTS RECEIVABLE
# ===========================================================================
def _load_invoice(cur, sr_no: int) -> dict:
    inv = cur.execute("SELECT * FROM invoices WHERE sr_no = ?", (sr_no,)).fetchone()
    if inv is None:
        raise HTTPException(status_code=404, detail="Invoice not found.")
    items = cur.execute(
        "SELECT * FROM invoice_items WHERE sr_no = ? ORDER BY item_id", (sr_no,)
    ).fetchall()
    result = dict(inv)
    result["items"] = [dict(r) for r in items]
    result["party_balance"] = _get_balance(cur, inv["party_code"])
    return result


@app.post("/invoices", status_code=201, tags=["Billing"])
def create_invoice(payload: InvoiceCreate):
    """
    Create an Invoice (or Estimate) as a SINGLE ATOMIC TRANSACTION.

    Steps:
      1. Validate the party.
      2. Snapshot the previous balance IF the toggle is on (before posting).
      3. Insert the header (auto Sr. # + auto Date).
      4. For each line: auto-fetch the product's fixed price -> rate,
         Net Amount = quantity * rate, insert the line, and (for Invoices)
         deduct Finished-Goods stock -- blocked if it would go negative unless
         allow_negative_stock is true.
      5. Write final totals: final_net_balance = subtotal (+ previous_balance).
      6. For Invoices, post a ledger DEBIT for the subtotal.

    If anything fails, the whole transaction is rolled back.
    """
    if not payload.items:
        raise HTTPException(status_code=400, detail="An invoice needs at least one line item.")

    posts_to_accounts = payload.document_type == "Invoice"
    conn = get_connection()
    try:
        cur = conn.cursor()

        # 1) party must exist
        _require_party(cur, payload.party_code)

        # 2) previous balance snapshot (only if the toggle is on)
        previous_balance = _get_balance(cur, payload.party_code) if payload.apply_previous_balance else 0.0

        # 3) header (Sr. # via AUTOINCREMENT, date defaults to today when omitted)
        cur.execute(
            "INSERT INTO invoices (invoice_date, document_type, party_code, subtotal, "
            "apply_previous_balance, previous_balance, final_net_balance) "
            "VALUES (COALESCE(?, date('now','localtime')), ?, ?, 0, ?, ?, 0)",
            (payload.invoice_date, payload.document_type, payload.party_code,
             1 if payload.apply_previous_balance else 0, previous_balance),
        )
        sr_no = cur.lastrowid

        # 4) line items
        subtotal = 0.0
        for line in payload.items:
            product = cur.execute(
                "SELECT product_name, fixed_net_trade_price, current_stock "
                "FROM products WHERE product_id = ?",
                (line.product_id,),
            ).fetchone()
            if product is None:
                raise HTTPException(status_code=404, detail=f"Product id {line.product_id} not found.")

            rate = product["fixed_net_trade_price"]          # auto-fetched standard price
            net_amount = round(line.quantity * rate, 2)      # Net Amount = Quantity * Rate
            subtotal += net_amount

            if posts_to_accounts and not payload.allow_negative_stock \
                    and product["current_stock"] < line.quantity:
                raise HTTPException(
                    status_code=400,
                    detail=(f"Insufficient stock for '{product['product_name']}': "
                            f"have {product['current_stock']}, need {line.quantity}."),
                )

            cur.execute(
                "INSERT INTO invoice_items (sr_no, product_id, quantity, rate, batch_number, expiry_date, net_amount) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sr_no, line.product_id, line.quantity, rate, line.batch_number, line.expiry_date, net_amount),
            )

            # Deduct Finished-Goods inventory (Invoices only; Estimates are quotes).
            if posts_to_accounts:
                cur.execute(
                    "UPDATE products SET current_stock = current_stock - ? WHERE product_id = ?",
                    (line.quantity, line.product_id),
                )

        # 5) finalise totals
        subtotal = round(subtotal, 2)
        final_net_balance = round(subtotal + previous_balance, 2)
        cur.execute(
            "UPDATE invoices SET subtotal = ?, final_net_balance = ? WHERE sr_no = ?",
            (subtotal, final_net_balance, sr_no),
        )

        # 6) post the A/R DEBIT (subtotal only -- previous balance already in ledger)
        if posts_to_accounts:
            cur.execute(
                "INSERT INTO customer_ledger (party_code, description, debit, credit, ref_sr_no) "
                "VALUES (?, ?, ?, 0, ?)",
                (payload.party_code, f"{payload.document_type} #{sr_no}", subtotal, sr_no),
            )

        conn.commit()
        return _load_invoice(cur, sr_no)

    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to create invoice: {e}")
    finally:
        conn.close()


@app.get("/invoices", tags=["Billing"])
def list_invoices(party_code: Optional[str] = None):
    with get_connection() as conn:
        if party_code:
            cur = conn.execute("SELECT * FROM invoices WHERE party_code = ? ORDER BY sr_no DESC", (party_code,))
        else:
            cur = conn.execute("SELECT * FROM invoices ORDER BY sr_no DESC")
        return _rows(cur)


@app.get("/invoices/{sr_no}", tags=["Billing"])
def get_invoice(sr_no: int):
    with get_connection() as conn:
        return _load_invoice(conn, sr_no)


@app.delete("/invoices/{sr_no}", tags=["Billing"])
def void_invoice(sr_no: int):
    """
    Void an invoice and REVERSE its side effects: restore Finished-Goods stock
    and remove the ledger debit (Invoices only). Line items are removed via
    ON DELETE CASCADE.
    """
    conn = get_connection()
    try:
        cur = conn.cursor()
        inv = cur.execute("SELECT * FROM invoices WHERE sr_no = ?", (sr_no,)).fetchone()
        if inv is None:
            raise HTTPException(status_code=404, detail="Invoice not found.")

        if inv["document_type"] == "Invoice":
            for it in cur.execute(
                "SELECT product_id, quantity FROM invoice_items WHERE sr_no = ?", (sr_no,)
            ).fetchall():
                cur.execute(
                    "UPDATE products SET current_stock = current_stock + ? WHERE product_id = ?",
                    (it["quantity"], it["product_id"]),
                )
            cur.execute("DELETE FROM customer_ledger WHERE ref_sr_no = ?", (sr_no,))

        cur.execute("DELETE FROM invoices WHERE sr_no = ?", (sr_no,))  # cascades to invoice_items
        conn.commit()
        return {"detail": f"Invoice #{sr_no} voided; stock and ledger reversed."}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to void invoice: {e}")
    finally:
        conn.close()


# ---- Accounts Receivable ---------------------------------------------------
@app.post("/payments", status_code=201, tags=["Accounts Receivable"])
def receive_payment(payload: PaymentCreate):
    """Log a manual payment (Cash / Bank / Cheque) as a ledger CREDIT."""
    with get_connection() as conn:
        _require_party(conn, payload.party_code)
        conn.execute(
            "INSERT INTO customer_ledger (party_code, entry_date, description, debit, credit, payment_mode) "
            "VALUES (?, COALESCE(?, datetime('now','localtime')), ?, 0, ?, ?)",
            (payload.party_code, payload.date,
             payload.description or f"Payment received ({payload.payment_mode})",
             payload.amount, payload.payment_mode),
        )
        balance = _get_balance(conn, payload.party_code)
    return {"detail": "Payment recorded.", "party_code": payload.party_code, "balance": balance}


@app.get("/ledger/{party_code}", tags=["Accounts Receivable"])
def get_ledger(party_code: str):
    """
    Full customer statement with a per-row running balance and closing balance.
    """
    with get_connection() as conn:
        _require_party(conn, party_code)
        rows = conn.execute(
            "SELECT * FROM customer_ledger WHERE party_code = ? ORDER BY entry_id", (party_code,)
        ).fetchall()

    running = 0.0
    entries = []
    for r in rows:
        running += (r["debit"] or 0) - (r["credit"] or 0)
        entry = dict(r)
        entry["running_balance"] = round(running, 2)
        entries.append(entry)

    return {
        "party_code": party_code,
        "entries": entries,
        "closing_balance": round(running, 2),
    }


@app.get("/ledger/{party_code}/balance", tags=["Accounts Receivable"])
def get_balance(party_code: str):
    with get_connection() as conn:
        _require_party(conn, party_code)
        return {"party_code": party_code, "balance": _get_balance(conn, party_code)}


@app.get("/", include_in_schema=False)
def serve_ui():
    """Serve the single-page dashboard UI (templates/index.html)."""
    index_path = resource_path(os.path.join("templates", "index.html"))
    if os.path.exists(index_path):
        return FileResponse(index_path)
    # Fallback for an API-only deployment where the template isn't bundled.
    return {"app": app.title, "version": app.version, "docs": "/docs"}


@app.get("/api/info", tags=["Meta"])
def api_info():
    """Lightweight metadata endpoint (the UI pings this to check connectivity)."""
    return {"app": app.title, "version": app.version, "docs": "/docs"}


# ===========================================================================
# EXPORTS -- offline PDF (fpdf2) and Excel (openpyxl)
# ---------------------------------------------------------------------------
# All generation is server-side and fully offline. The desktop app fetches the
# bytes and hands them to the pywebview Save As dialog; a plain browser falls
# back to a normal download.
# ===========================================================================
class InvoiceExportItem(BaseModel):
    product_id: Optional[int] = None
    product_name: Optional[str] = None
    quantity: float
    rate: float
    batch_number: Optional[str] = None
    expiry_date: Optional[str] = None


class InvoiceExport(BaseModel):
    sr_no: Optional[int] = None
    invoice_date: Optional[str] = None
    document_type: str = "Invoice"
    party_code: str
    party_name: Optional[str] = None
    city: Optional[str] = None
    items: List[InvoiceExportItem]
    apply_previous_balance: bool = False
    previous_balance: float = 0.0
    final_net_balance: Optional[float] = None
    logistics: Optional[dict] = None


_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _party_name(party_code: str) -> str:
    with get_connection() as conn:
        row = conn.execute("SELECT party_name FROM parties WHERE party_code = ?", (party_code,)).fetchone()
    return row["party_name"] if row else party_code


def _attach(filename: str) -> dict:
    return {"Content-Disposition": f'attachment; filename="{filename}"'}


@app.post("/export/invoice/pdf", tags=["Export"])
def export_invoice_pdf(doc: InvoiceExport):
    """Render the active Invoice/Challan to a clean A4 PDF."""
    pdf_bytes = exports.invoice_pdf(doc.model_dump())
    name = f"{doc.document_type}_{doc.sr_no or 'draft'}.pdf"
    return Response(content=pdf_bytes, media_type="application/pdf", headers=_attach(name))


@app.get("/export/ledger/{party_code}/pdf", tags=["Export"])
def export_ledger_pdf(party_code: str):
    data = get_ledger(party_code)  # reuse the ledger builder (raises 404 if unknown)
    pdf_bytes = exports.ledger_pdf(party_code, _party_name(party_code), data["entries"], data["closing_balance"])
    return Response(content=pdf_bytes, media_type="application/pdf", headers=_attach(f"Ledger_{party_code}.pdf"))


@app.get("/export/ledger/{party_code}/excel", tags=["Export"])
def export_ledger_excel(party_code: str):
    data = get_ledger(party_code)
    xlsx = exports.ledger_xlsx(party_code, _party_name(party_code), data["entries"], data["closing_balance"])
    return Response(content=xlsx, media_type=_XLSX_MIME, headers=_attach(f"Ledger_{party_code}.xlsx"))


@app.get("/export/procurement/excel", tags=["Export"])
def export_procurement_excel(category: Optional[str] = None):
    items = list_procurement(category)  # reuse the procurement query
    xlsx = exports.procurement_xlsx(items)
    return Response(content=xlsx, media_type=_XLSX_MIME, headers=_attach("Procurement.xlsx"))


# ===========================================================================
# PRODUCTION PLANNING & BILL OF MATERIALS
# ---------------------------------------------------------------------------
# Per-unit recipes (product_compositions) drive a material-explosion engine:
# a production queue (product + target qty) is expanded into total raw-material
# requirements and costs. All computation is server-side for integrity.
# ===========================================================================
class CompositionComponent(BaseModel):
    material_id: int
    required_quantity_per_unit: float = Field(..., ge=0)
    unit_cost: float = Field(0, ge=0)


class CompositionSave(BaseModel):
    components: List[CompositionComponent]


class ProductionQueueItem(BaseModel):
    product_id: int
    quantity: float = Field(..., gt=0)


class ProductionPlanRequest(BaseModel):
    queue: List[ProductionQueueItem]


def _require_product(cur, product_id: int) -> str:
    row = cur.execute("SELECT product_name FROM products WHERE product_id = ?", (product_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Product id {product_id} not found.")
    return row["product_name"]


@app.get("/products/{product_id}/composition", tags=["Production"])
def get_composition(product_id: int):
    """The saved per-unit recipe for a product (materials joined for display)."""
    with get_connection() as conn:
        name = _require_product(conn, product_id)
        rows = conn.execute(
            """SELECT c.composition_id, c.material_id, c.required_quantity_per_unit, c.unit_cost,
                      m.material_name, m.category, m.unit
                 FROM product_compositions c
                 JOIN procurement_inventory m ON m.item_id = c.material_id
                WHERE c.parent_product_id = ?
                ORDER BY c.composition_id""",
            (product_id,),
        ).fetchall()
    return {"parent_product_id": product_id, "product_name": name, "components": [dict(r) for r in rows]}


@app.put("/products/{product_id}/composition", tags=["Production"])
def save_composition(product_id: int, payload: CompositionSave):
    """Replace the entire per-unit recipe for a product, atomically."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        _require_product(cur, product_id)
        # data safety: every referenced material must exist in procurement inventory
        for comp in payload.components:
            if cur.execute("SELECT 1 FROM procurement_inventory WHERE item_id = ?", (comp.material_id,)).fetchone() is None:
                raise HTTPException(status_code=404, detail=f"Material id {comp.material_id} not found in procurement inventory.")
        cur.execute("DELETE FROM product_compositions WHERE parent_product_id = ?", (product_id,))
        for comp in payload.components:
            cur.execute(
                "INSERT INTO product_compositions (parent_product_id, material_id, required_quantity_per_unit, unit_cost) "
                "VALUES (?, ?, ?, ?)",
                (product_id, comp.material_id, comp.required_quantity_per_unit, comp.unit_cost),
            )
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to save composition: {e}")
    finally:
        conn.close()
    return {"detail": "Composition saved.", "product_id": product_id, "components": len(payload.components)}


def _compute_production_plan(queue: List[ProductionQueueItem]) -> dict:
    """Explode a production queue against saved recipes into material totals + cost."""
    if not queue:
        raise HTTPException(status_code=400, detail="The production queue is empty.")
    lines = []
    combined = {}
    grand_total = 0.0
    with get_connection() as conn:
        for entry in queue:
            name = _require_product(conn, entry.product_id)
            comps = conn.execute(
                """SELECT c.material_id, c.required_quantity_per_unit, c.unit_cost,
                          m.material_name, m.category, m.unit
                     FROM product_compositions c
                     JOIN procurement_inventory m ON m.item_id = c.material_id
                    WHERE c.parent_product_id = ?
                    ORDER BY c.composition_id""",
                (entry.product_id,),
            ).fetchall()
            materials = []
            product_cost = 0.0
            for c in comps:
                total_req = round(entry.quantity * c["required_quantity_per_unit"], 4)
                subtotal = round(total_req * c["unit_cost"], 2)
                product_cost += subtotal
                materials.append({
                    "material_id": c["material_id"], "material_name": c["material_name"],
                    "category": c["category"], "unit": c["unit"],
                    "required_quantity_per_unit": c["required_quantity_per_unit"],
                    "total_required": total_req, "unit_cost": c["unit_cost"], "subtotal": subtotal,
                })
                agg = combined.setdefault(c["material_id"], {
                    "material_name": c["material_name"], "category": c["category"],
                    "unit": c["unit"], "total_required": 0.0, "subtotal": 0.0,
                })
                agg["total_required"] = round(agg["total_required"] + total_req, 4)
                agg["subtotal"] = round(agg["subtotal"] + subtotal, 2)
            product_cost = round(product_cost, 2)
            grand_total += product_cost
            lines.append({
                "product_id": entry.product_id, "product_name": name,
                "target_quantity": entry.quantity, "materials": materials,
                "product_material_cost": product_cost, "has_recipe": len(comps) > 0,
            })
    return {
        "lines": lines,
        "combined_materials": sorted(combined.values(), key=lambda x: x["material_name"]),
        "grand_total_cost": round(grand_total, 2),
    }


@app.post("/production/plan", tags=["Production"])
def production_plan(req: ProductionPlanRequest):
    return _compute_production_plan(req.queue)


@app.post("/export/production/pdf", tags=["Production"])
def export_production_pdf(req: ProductionPlanRequest):
    plan = _compute_production_plan(req.queue)
    pdf_bytes = exports.production_pdf(plan)
    return Response(content=pdf_bytes, media_type="application/pdf", headers=_attach("Production_Manifest.pdf"))


@app.post("/export/production/excel", tags=["Production"])
def export_production_excel(req: ProductionPlanRequest):
    plan = _compute_production_plan(req.queue)
    xlsx = exports.production_xlsx(plan)
    return Response(content=xlsx, media_type=_XLSX_MIME, headers=_attach("Production_Manifest.xlsx"))


# ===========================================================================
# DESKTOP CONTAINER  (Layer 1 -- pywebview)
# ---------------------------------------------------------------------------
# Run the uvicorn server silently in a daemon thread and present it inside a
# NATIVE, chrome-less desktop window. pywebview renders the app in the OS-native
# webview (Edge WebView2 on Windows 10), so there is NO address bar, NO tab
# strip and NO browser navigation -- the app opens as a clean standalone canvas.
# ===========================================================================

# One-shot guard so the shutdown sequence runs exactly once, however it's fired.
_shutdown_once = threading.Event()


def _build_server() -> uvicorn.Server:
    """A uvicorn server bound to loopback, logging quietly (silent boot)."""
    config = uvicorn.Config(
        app,
        host=HOST,
        port=PORT,
        log_level="warning",
        access_log=False,
    )
    return uvicorn.Server(config)


def _wait_until_ready(server: uvicorn.Server, timeout: float = 20.0) -> bool:
    """Block until the server has finished startup (or the timeout elapses)."""
    deadline = time.time() + timeout
    while not server.started:
        if time.time() > deadline:
            return False
        time.sleep(0.05)
    return True


def _shutdown(server: uvicorn.Server, server_thread: threading.Thread) -> None:
    """
    Graceful lifecycle exit -- runs exactly once:
      1. Ask uvicorn to stop serving (clean ASGI shutdown of the background thread).
      2. Wait for that thread to unwind; force it as a fallback if it lingers.
      3. Checkpoint + close SQLite so the .db file can never be left corrupted.
    """
    if _shutdown_once.is_set():
        return
    _shutdown_once.set()

    server.should_exit = True                 # request a graceful stop
    server_thread.join(timeout=8)
    if server_thread.is_alive():              # fallback: force the event loop down
        server.force_exit = True
        server_thread.join(timeout=3)

    close_database()                          # flush WAL -> corruption-safe database


def launch_desktop() -> None:
    """Boot the server in the background, then open the native application window."""
    import base64
    import webview  # lazy import: desktop-only, keeps `app` importable without a GUI

    class _SaveApi:
        """
        Bridge exposed to the page (via js_api). Export buttons fetch the file
        bytes from the local server, then call this to pop the NATIVE Save As
        dialog and write the file wherever dad chooses -- fully offline.
        """
        def save_file(self, filename, b64data):
            try:
                win = webview.windows[0]
                result = win.create_file_dialog(webview.SAVE_DIALOG, save_filename=filename)
                if not result:
                    return None  # user cancelled the dialog
                path = result[0] if isinstance(result, (list, tuple)) else result
                with open(path, "wb") as fh:
                    fh.write(base64.b64decode(b64data))
                return path
            except Exception as exc:  # never crash the UI because a save failed
                return {"error": str(exc)}

    server = _build_server()
    server_thread = threading.Thread(target=server.run, name="uvicorn-server", daemon=True)
    server_thread.start()

    # Don't show a blank window before the server can answer.
    if not _wait_until_ready(server):
        _shutdown(server, server_thread)
        raise RuntimeError(f"Local server failed to start on http://{HOST}:{PORT}")

    # A single native window. pywebview shows only the OS window frame
    # (title bar + minimise/maximise/close) -- no browser chrome whatsoever.
    window = webview.create_window(
        title="Biosis Laboratories",
        url=f"http://{HOST}:{PORT}",
        width=1280,
        height=800,
        min_size=(1024, 700),
        resizable=True,
        js_api=_SaveApi(),
    )

    # Catch the native 'X': the moment the window closes, tear everything down.
    window.events.closed += lambda: _shutdown(server, server_thread)

    try:
        # Blocks on the MAIN thread (required by pywebview) until the window closes.
        webview.start()
    finally:
        # Safety net; idempotent, so it's harmless alongside the 'closed' handler.
        _shutdown(server, server_thread)


# ===========================================================================
# Entry point
# ---------------------------------------------------------------------------
#   Default  ->  launch the native desktop application (pywebview).
#   Headless ->  `python app.py --server`  (or set ERP_HEADLESS=1) runs the API
#                only -- handy for development and the Swagger docs at /docs.
#
# PyInstaller note: we pass the `app` object (never the "app:app" import string)
# and never enable reload, so the frozen .exe does not try to re-import itself.
# ===========================================================================
if __name__ == "__main__":
    if "--server" in sys.argv or os.environ.get("ERP_HEADLESS"):
        init_db()
        uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
    else:
        launch_desktop()
