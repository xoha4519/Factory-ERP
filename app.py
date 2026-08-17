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
import re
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
    is_supplier: bool = False      # dual-role: a party can be both
    is_recipient: bool = True


class PartyUpdate(BaseModel):
    party_name: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    is_supplier: Optional[bool] = None
    is_recipient: Optional[bool] = None


class ProductIn(BaseModel):
    product_name: str = Field(..., min_length=1)
    fixed_net_trade_price: float = Field(0, ge=0)
    packing_unit: Optional[str] = None
    min_stock_alert_level: float = Field(0, ge=0)
    current_stock: float = Field(0, ge=0, description="Opening finished-goods stock")
    # Pharma metadata + dynamic packaging
    drap_reg_no: Optional[str] = ""
    dosage_form: Optional[str] = ""
    units_per_strip: float = Field(0, ge=0)
    strips_per_box: float = Field(0, ge=0)
    pack_size: float = Field(0, ge=0)
    pack_metric: Optional[str] = ""


class ProductUpdate(BaseModel):
    product_name: Optional[str] = None
    fixed_net_trade_price: Optional[float] = Field(None, ge=0)
    packing_unit: Optional[str] = None
    min_stock_alert_level: Optional[float] = Field(None, ge=0)
    drap_reg_no: Optional[str] = None
    dosage_form: Optional[str] = None
    units_per_strip: Optional[float] = Field(None, ge=0)
    strips_per_box: Optional[float] = Field(None, ge=0)
    pack_size: Optional[float] = Field(None, ge=0)
    pack_metric: Optional[str] = None


class StockMovement(BaseModel):
    quantity: float = Field(..., gt=0)
    note: Optional[str] = None


class ProcurementIn(BaseModel):
    material_name: str = Field(..., min_length=1)
    category: str = Field("Raw Material", min_length=1)   # 3 default buckets + custom categories
    supplier_code: Optional[str] = None
    unit: Optional[str] = None
    received: float = Field(0, ge=0)
    used: float = Field(0, ge=0)
    entry_date: Optional[str] = None   # defaults to today; editable for backdating


class ProcurementUpdate(BaseModel):
    material_name: Optional[str] = None
    category: Optional[str] = None
    supplier_code: Optional[str] = None
    unit: Optional[str] = None
    received: Optional[float] = Field(None, ge=0)
    used: Optional[float] = Field(None, ge=0)


class InvoiceItemIn(BaseModel):
    product_id: int
    quantity: float = Field(..., gt=0)
    batch_number: Optional[str] = None
    expiry_date: Optional[str] = None  # ISO string, e.g. "2027-12-31"
    # Per-line selling price for THIS document. When provided it overrides the
    # product's catalogue fixed_net_trade_price (market prices move; the standard
    # price stays put). When omitted, the catalogue price is used as before.
    unit_price: Optional[float] = Field(None, ge=0)


class InvoiceCreate(BaseModel):
    party_code: str
    document_type: Literal["Invoice", "Estimate"] = "Invoice"
    invoice_date: Optional[str] = None            # defaults to today if omitted
    apply_previous_balance: bool = False          # "Previous Balance" toggle
    allow_negative_stock: bool = False            # safeguard: block overselling by default
    amount_received: float = Field(0, ge=0)       # payment collected now -> posts a ledger credit
    items: List[InvoiceItemIn]


class PaymentCreate(BaseModel):
    party_code: str
    amount: float = Field(..., gt=0)
    payment_mode: Literal["Cash", "Bank", "Cheque"]
    description: Optional[str] = None
    date: Optional[str] = None


class BalanceAdjust(BaseModel):
    amount: float = Field(..., gt=0)
    direction: Literal["debit", "credit"]   # debit = increases what they owe; credit = reduces it
    description: str = Field(..., min_length=1)
    # Receipt date of the money/goods -- defaults to today, backdatable so an
    # advance can be logged on the day it actually arrived (before any invoice).
    date: Optional[str] = None
    txn_type: Literal["Cash", "Bank Transfer", "Barter", "Advance"] = "Cash"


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


# --- Lot/batch + audit helpers (Layer 5) -----------------------------------
def _uses_batches(cur, product_id: int) -> bool:
    """True once a product has any lot -> lots become the authoritative stock."""
    return cur.execute("SELECT 1 FROM product_batches WHERE product_id = ? LIMIT 1", (product_id,)).fetchone() is not None


def _sellable_stock(cur, product_id: int) -> float:
    """Sum of remaining qty over Approved, non-expired lots (what can actually ship)."""
    row = cur.execute(
        "SELECT COALESCE(SUM(quantity_remaining), 0) AS s FROM product_batches "
        "WHERE product_id = ? AND qc_status = 'Approved' "
        "AND (expiry_date IS NULL OR expiry_date >= date('now', 'localtime'))",
        (product_id,),
    ).fetchone()
    return round(row["s"] or 0.0, 4)


def _sync_current_stock(cur, product_id: int) -> None:
    """Mirror products.current_stock = sellable lot stock (batch-tracked products only)."""
    if _uses_batches(cur, product_id):
        cur.execute("UPDATE products SET current_stock = ? WHERE product_id = ?",
                    (_sellable_stock(cur, product_id), product_id))


def _audit(cur, action: str, entity: str = None, entity_id: str = None, detail: str = None) -> None:
    """Append an audit-trail row (DRAP/GMP audit readiness)."""
    cur.execute("INSERT INTO audit_log (action, entity, entity_id, detail) VALUES (?, ?, ?, ?)",
                (action, entity, entity_id, detail))


# Live-computed effective stock: for batch-tracked products it is the sellable
# lot total; otherwise the legacy manual current_stock. Keeps the dashboard and
# low-stock alerts accurate even as lots expire over time (no write needed).
_EFFECTIVE_STOCK_SQL = """
    SELECT p.product_id, p.product_name, p.fixed_net_trade_price, p.packing_unit,
           p.min_stock_alert_level, p.created_at,
           p.drap_reg_no, p.dosage_form, p.units_per_strip, p.strips_per_box,
           p.pack_size, p.pack_metric,
           CASE WHEN b.has_batch = 1 THEN COALESCE(s.sellable, 0) ELSE p.current_stock END AS current_stock,
           CASE WHEN b.has_batch = 1 THEN 1 ELSE 0 END AS batch_tracked
      FROM products p
      LEFT JOIN (SELECT product_id, 1 AS has_batch FROM product_batches GROUP BY product_id) b
             ON b.product_id = p.product_id
      LEFT JOIN (SELECT product_id, SUM(quantity_remaining) AS sellable FROM product_batches
                  WHERE qc_status = 'Approved'
                    AND (expiry_date IS NULL OR expiry_date >= date('now', 'localtime'))
                  GROUP BY product_id) s
             ON s.product_id = p.product_id
"""


# ===========================================================================
# 1) MASTER DATA -- PARTIES
# ===========================================================================
@app.post("/parties", status_code=201, tags=["Parties"])
def create_party(party: PartyIn):
    if not (party.is_supplier or party.is_recipient):
        raise HTTPException(status_code=400, detail="A party must be a Supplier, a Recipient, or both.")
    party_type = "Recipient" if party.is_recipient else "Supplier"   # safe legacy/derived value
    with get_connection() as conn:  # sqlite3 connection is a context manager: commits/rolls back
        try:
            conn.execute(
                "INSERT INTO parties (party_code, party_name, address, city, party_type, is_supplier, is_recipient) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (party.party_code, party.party_name, party.address, party.city, party_type,
                 int(party.is_supplier), int(party.is_recipient)),
            )
            _audit(conn, "PARTY_CREATE", "party", party.party_code, f"Created party {party.party_name}")
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Could not create party: {e}")
    return {"detail": "Party created.", "party_code": party.party_code}


@app.get("/parties", tags=["Parties"])
def list_parties(role: Optional[str] = None):
    with get_connection() as conn:
        if role == "supplier":
            cur = conn.execute("SELECT * FROM parties WHERE is_supplier = 1 ORDER BY party_name")
        elif role == "recipient":
            cur = conn.execute("SELECT * FROM parties WHERE is_recipient = 1 ORDER BY party_name")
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
    with get_connection() as conn:
        row = conn.execute("SELECT is_supplier, is_recipient FROM parties WHERE party_code = ?", (party_code,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Party not found.")
        sets = {k: (int(bool(v)) if k in ("is_supplier", "is_recipient") else v) for k, v in fields.items()}
        is_sup = sets.get("is_supplier", row["is_supplier"])
        is_rec = sets.get("is_recipient", row["is_recipient"])
        if not (is_sup or is_rec):
            raise HTTPException(status_code=400, detail="A party must remain a Supplier, a Recipient, or both.")
        sets["party_type"] = "Recipient" if is_rec else "Supplier"   # keep legacy value valid
        assignments = ", ".join(f"{k} = ?" for k in sets)
        conn.execute(f"UPDATE parties SET {assignments} WHERE party_code = ?", (*sets.values(), party_code))
        _audit(conn, "PARTY_EDIT", "party", party_code, "Party details updated")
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
        _audit(conn, "PARTY_DELETE", "party", party_code, "Party deleted")
    return {"detail": "Party deleted."}


# ===========================================================================
# 1) MASTER DATA -- PRODUCTS
# ===========================================================================
@app.post("/products", status_code=201, tags=["Products"])
def create_product(product: ProductIn):
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO products (product_name, fixed_net_trade_price, packing_unit, "
            "min_stock_alert_level, current_stock, drap_reg_no, dosage_form, "
            "units_per_strip, strips_per_box, pack_size, pack_metric) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (product.product_name, product.fixed_net_trade_price, product.packing_unit,
             product.min_stock_alert_level, product.current_stock,
             (product.drap_reg_no or ""), (product.dosage_form or ""),
             product.units_per_strip, product.strips_per_box,
             product.pack_size, (product.pack_metric or "")),
        )
        product_id = cur.lastrowid
        _audit(conn, "PRODUCT_CREATE", "product", str(product_id), f"Created product {product.product_name}")
    return {"detail": "Product created.", "product_id": product_id}


@app.get("/products", tags=["Products"])
def list_products():
    with get_connection() as conn:
        return _rows(conn.execute(_EFFECTIVE_STOCK_SQL + " ORDER BY p.product_name"))


@app.get("/products/low-stock", tags=["Products"])
def low_stock_alerts():
    """Products at or below their Min Stock Alert Level (uses live effective stock)."""
    with get_connection() as conn:
        rows = conn.execute(
            _EFFECTIVE_STOCK_SQL +
            " WHERE (CASE WHEN b.has_batch = 1 THEN COALESCE(s.sellable, 0) ELSE p.current_stock END)"
            " <= p.min_stock_alert_level ORDER BY p.product_name"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["shortfall"] = round((d["min_stock_alert_level"] or 0) - (d["current_stock"] or 0), 4)
        out.append(d)
    return out


@app.get("/products/{product_id}", tags=["Products"])
def get_product(product_id: int):
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM products WHERE product_id = ?", (product_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Product not found.")
        d = dict(row)
        if _uses_batches(conn, product_id):
            d["current_stock"] = _sellable_stock(conn, product_id)
            d["batch_tracked"] = 1
        else:
            d["batch_tracked"] = 0
    return d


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
        _audit(conn, "PRODUCT_EDIT", "product", str(product_id), "Product updated")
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
        _audit(conn, "PRODUCT_DELETE", "product", str(product_id), "Product deleted")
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
            "INSERT INTO procurement_inventory (material_name, category, supplier_code, unit, received, used, entry_date) "
            "VALUES (?, ?, ?, ?, ?, ?, COALESCE(?, date('now','localtime')))",
            (item.material_name, item.category, item.supplier_code, item.unit, item.received, item.used, item.entry_date),
        )
        item_id = cur.lastrowid
        _audit(conn, "MATERIAL_CREATE", "material", str(item_id), f"Added material {item.material_name}")
        row = conn.execute("SELECT * FROM procurement_inventory WHERE item_id = ?", (item_id,)).fetchone()
    return dict(row)  # includes auto-calculated quantity_left


@app.get("/procurement", tags=["Procurement"])
def list_procurement(category: Optional[str] = None):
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
        _audit(conn, "MATERIAL_EDIT", "material", str(item_id), "Material updated")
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
        _audit(conn, "MATERIAL_DELETE", "material", str(item_id), "Material deleted")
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
      4. For each line: rate = the line's unit_price when supplied, else the
         product's catalogue fixed price. Net Amount = quantity * rate, insert
         the line, and (for Invoices)
         deduct Finished-Goods stock -- blocked if it would go negative unless
         allow_negative_stock is true.
      5. Write final totals: final_net_balance = subtotal (+ previous_balance).
      6. For Invoices, post a ledger DEBIT for the subtotal and, when a payment
         is collected at billing time, a matching CREDIT (real-time balance).

    If anything fails, the whole transaction is rolled back.
    """
    if not payload.items:
        raise HTTPException(status_code=400, detail="An invoice needs at least one line item.")

    posts_to_accounts = payload.document_type == "Invoice"
    conn = get_connection()
    try:
        cur = conn.cursor()
        _require_party(cur, payload.party_code)
        previous_balance = _get_balance(cur, payload.party_code) if payload.apply_previous_balance else 0.0

        cur.execute(
            "INSERT INTO invoices (invoice_date, document_type, party_code, subtotal, "
            "apply_previous_balance, previous_balance, final_net_balance, amount_received) "
            "VALUES (COALESCE(?, date('now','localtime')), ?, ?, 0, ?, ?, 0, ?)",
            (payload.invoice_date, payload.document_type, payload.party_code,
             1 if payload.apply_previous_balance else 0, previous_balance,
             round(float(payload.amount_received or 0), 2)),
        )
        sr_no = cur.lastrowid

        subtotal = 0.0
        price_overrides = 0
        for line in payload.items:
            product = cur.execute(
                "SELECT product_name, fixed_net_trade_price, current_stock FROM products WHERE product_id = ?",
                (line.product_id,),
            ).fetchone()
            if product is None:
                raise HTTPException(status_code=404, detail=f"Product id {line.product_id} not found.")

            # Rate = the typed per-line price when supplied, else the catalogue
            # standard price. This lets billing follow the market without editing
            # the product every time.
            if line.unit_price is not None:
                rate = round(float(line.unit_price), 2)
                if round(rate, 2) != round(float(product["fixed_net_trade_price"]), 2):
                    price_overrides += 1
            else:
                rate = product["fixed_net_trade_price"]
            net_amount = round(line.quantity * rate, 2)      # Net Amount = Quantity * Rate
            subtotal += net_amount

            batch_number = line.batch_number   # legacy/manual defaults
            expiry_date = line.expiry_date

            if posts_to_accounts:
                if _uses_batches(cur, line.product_id):
                    # ---- AUTOMATIC FEFO: oldest unexpired, Approved lots first ----
                    lots = cur.execute(
                        "SELECT batch_id, lot_number, expiry_date, quantity_remaining FROM product_batches "
                        "WHERE product_id = ? AND qc_status = 'Approved' "
                        "AND (expiry_date IS NULL OR expiry_date >= date('now','localtime')) "
                        "AND quantity_remaining > 0 "
                        "ORDER BY CASE WHEN expiry_date IS NULL THEN 1 ELSE 0 END, expiry_date, batch_id",
                        (line.product_id,),
                    ).fetchall()
                    available = round(sum(l["quantity_remaining"] for l in lots), 4)
                    if available < line.quantity and not payload.allow_negative_stock:
                        raise HTTPException(
                            status_code=400,
                            detail=(f"Insufficient sellable stock for '{product['product_name']}': "
                                    f"Approved & unexpired = {available}, need {line.quantity}. "
                                    f"Approve or manufacture a batch first."),
                        )
                    remaining = line.quantity
                    used = []
                    for lot in lots:
                        if remaining <= 0:
                            break
                        take = min(lot["quantity_remaining"], remaining)
                        cur.execute("UPDATE product_batches SET quantity_remaining = quantity_remaining - ? WHERE batch_id = ?",
                                    (take, lot["batch_id"]))
                        cur.execute("INSERT INTO batch_allocations (batch_id, sr_no, product_id, quantity) VALUES (?, ?, ?, ?)",
                                    (lot["batch_id"], sr_no, line.product_id, round(take, 4)))
                        used.append(lot)
                        remaining = round(remaining - take, 4)
                    if used:  # auto-fill the line's batch #/expiry from the lot(s) drawn
                        batch_number = ", ".join(dict.fromkeys(l["lot_number"] for l in used))
                        exps = [l["expiry_date"] for l in used if l["expiry_date"]]
                        expiry_date = min(exps) if exps else None
                    _sync_current_stock(cur, line.product_id)
                else:
                    # ---- legacy single-number stock (products without lots) ----
                    if product["current_stock"] < line.quantity and not payload.allow_negative_stock:
                        raise HTTPException(
                            status_code=400,
                            detail=(f"Insufficient stock for '{product['product_name']}': "
                                    f"have {product['current_stock']}, need {line.quantity}."),
                        )
                    cur.execute("UPDATE products SET current_stock = current_stock - ? WHERE product_id = ?",
                                (line.quantity, line.product_id))

            cur.execute(
                "INSERT INTO invoice_items (sr_no, product_id, quantity, rate, batch_number, expiry_date, net_amount) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sr_no, line.product_id, line.quantity, rate, batch_number, expiry_date, net_amount),
            )

        subtotal = round(subtotal, 2)
        final_net_balance = round(subtotal + previous_balance, 2)
        cur.execute("UPDATE invoices SET subtotal = ?, final_net_balance = ? WHERE sr_no = ?",
                    (subtotal, final_net_balance, sr_no))

        received = round(float(payload.amount_received or 0), 2)
        if posts_to_accounts:
            # DEBIT the goods billed, then CREDIT any payment collected now -> the
            # party balance updates in real time (net effect = subtotal - received).
            cur.execute(
                "INSERT INTO customer_ledger (party_code, description, debit, credit, ref_sr_no) VALUES (?, ?, ?, 0, ?)",
                (payload.party_code, f"{payload.document_type} #{sr_no}", subtotal, sr_no),
            )
            if received > 0:
                cur.execute(
                    "INSERT INTO customer_ledger (party_code, description, debit, credit, ref_sr_no) VALUES (?, ?, 0, ?, ?)",
                    (payload.party_code, f"Payment received on Invoice #{sr_no}", received, sr_no),
                )
        _audit(cur, "INVOICE_CREATE" if posts_to_accounts else "ESTIMATE_CREATE", "invoice", str(sr_no),
               f"{payload.document_type} #{sr_no} for {payload.party_code}; subtotal Rs. {subtotal}"
               + (f"; received Rs. {received}" if received else "")
               + (f"; {price_overrides} line(s) at a custom price" if price_overrides else ""))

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
            # 1) restore lot quantities from recorded FEFO allocations
            for al in cur.execute("SELECT batch_id, quantity FROM batch_allocations WHERE sr_no = ?", (sr_no,)).fetchall():
                cur.execute("UPDATE product_batches SET quantity_remaining = quantity_remaining + ? WHERE batch_id = ?",
                            (al["quantity"], al["batch_id"]))
            cur.execute("DELETE FROM batch_allocations WHERE sr_no = ?", (sr_no,))
            # 2) restore legacy stock for products without lots
            for it in cur.execute("SELECT product_id, quantity FROM invoice_items WHERE sr_no = ?", (sr_no,)).fetchall():
                if not _uses_batches(cur, it["product_id"]):
                    cur.execute("UPDATE products SET current_stock = current_stock + ? WHERE product_id = ?",
                                (it["quantity"], it["product_id"]))
            # 3) remove the A/R debit, then resync batch-tracked mirrors
            cur.execute("DELETE FROM customer_ledger WHERE ref_sr_no = ?", (sr_no,))
            for it in cur.execute("SELECT DISTINCT product_id FROM invoice_items WHERE sr_no = ?", (sr_no,)).fetchall():
                _sync_current_stock(cur, it["product_id"])

        cur.execute("DELETE FROM invoices WHERE sr_no = ?", (sr_no,))  # cascades invoice_items + allocations
        _audit(cur, "INVOICE_VOID", "invoice", str(sr_no), "Voided; stock and ledger reversed")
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
        _audit(conn, "PAYMENT", "party", payload.party_code, f"{payload.payment_mode} payment Rs. {payload.amount}")
        balance = _get_balance(conn, payload.party_code)
    return {"detail": "Payment recorded.", "party_code": payload.party_code, "balance": balance}


@app.post("/ledger/{party_code}/adjust", status_code=201, tags=["Accounts Receivable"])
def adjust_balance(party_code: str, adj: BalanceAdjust):
    """
    Manual balance override for non-cash barters / alternative settlements
    (e.g. trading raw materials or assets). Posts a debit or credit with a
    free-text description so the ledger stays fully explainable.
    """
    with get_connection() as conn:
        _require_party(conn, party_code)
        debit = adj.amount if adj.direction == "debit" else 0
        credit = adj.amount if adj.direction == "credit" else 0
        # Only 'Cash'/'Bank'/'Cheque' satisfy the legacy payment_mode CHECK, so map
        # what we can and let txn_type carry the full truth (Barter / Advance).
        mode = {"Cash": "Cash", "Bank Transfer": "Bank"}.get(adj.txn_type)
        conn.execute(
            "INSERT INTO customer_ledger (party_code, entry_date, description, debit, credit, payment_mode, txn_type) "
            "VALUES (?, COALESCE(?, datetime('now','localtime')), ?, ?, ?, ?, ?)",
            (party_code, adj.date, f"[Adjustment] {adj.description}", debit, credit, mode, adj.txn_type),
        )
        _audit(conn, "BALANCE_ADJUST", "party", party_code,
               f"{adj.txn_type} {adj.direction} Rs. {adj.amount} — {adj.description}"
               + (f" (dated {adj.date})" if adj.date else ""))
        balance = _get_balance(conn, party_code)
    return {"detail": "Balance adjusted.", "party_code": party_code, "balance": balance}


def _fmtnum(n) -> str:
    """Compact number for timeline summaries: 13 not 13.0, 2.5 stays 2.5."""
    try:
        f = float(n)
    except (TypeError, ValueError):
        return ""
    return str(int(f)) if f == int(f) else f"{f:g}"


def _build_ledger(cur, party_code: str):
    """
    Assemble the party's complete event timeline and compute running balances.

    Returns ``(entries, closing_balance)``. Shared by the ledger view AND by the
    PDF/Excel exports, so the three can never disagree.
    """
    rows = cur.execute(
        "SELECT * FROM customer_ledger WHERE party_code = ? ORDER BY entry_id", (party_code,)
    ).fetchall()

    inv_cache = {}

    def _invoice_meta(sr):
        """(itemized summary incl. batch numbers, invoice_date, doc type, product names)."""
        if sr not in inv_cache:
            items = cur.execute(
                "SELECT p.product_name, ii.quantity, ii.batch_number FROM invoice_items ii "
                "JOIN products p ON p.product_id = ii.product_id WHERE ii.sr_no = ? ORDER BY ii.item_id",
                (sr,)).fetchall()
            bits = []
            for it in items:
                s = f"{it['product_name']} x{_fmtnum(it['quantity'])}"
                if it["batch_number"]:
                    s += f" (Batch {it['batch_number']})"
                bits.append(s)
            drow = cur.execute("SELECT invoice_date, document_type FROM invoices WHERE sr_no = ?", (sr,)).fetchone()
            inv_cache[sr] = (
                "; ".join(bits),
                drow["invoice_date"] if drow else None,
                (drow["document_type"] if drow else "Invoice") or "Invoice",
                ", ".join(dict.fromkeys(it["product_name"] for it in items)),
            )
        return inv_cache[sr]

    returns_meta = {}
    for rr in cur.execute("SELECT * FROM goods_returns WHERE party_code = ?", (party_code,)).fetchall():
        ritems = cur.execute(
            "SELECT p.product_name, gi.quantity FROM goods_return_items gi "
            "JOIN products p ON p.product_id = gi.product_id WHERE gi.return_id = ? ORDER BY gi.id",
            (rr["return_id"],)).fetchall()
        returns_meta[rr["return_id"]] = {
            "date": rr["return_date"], "created_at": rr["created_at"], "reason": rr["reason"],
            "products": "; ".join(f"{x['product_name']} x{_fmtnum(x['quantity'])}" for x in ritems),
        }

    entries = []
    for r in rows:
        e = dict(r)
        desc = e.get("description") or ""
        posted = e.get("entry_date") or ""
        doc_type, doc_id, doc_ref, details = "Adjustment", e.get("entry_id"), None, desc
        date, created = posted[:10], e.get("created_at") or posted

        m_ret = re.match(r"^\[Goods Return #(\d+)\]", desc)
        m_adj = re.match(r"^\[Adjustment\]\s*(.*)$", desc, re.S)
        sr = e.get("ref_sr_no")

        if m_ret:
            rid = int(m_ret.group(1))
            meta = returns_meta.get(rid, {})
            doc_type, doc_id, doc_ref = "Goods Return", rid, f"GR #{rid}"
            date = meta.get("date") or date
            created = meta.get("created_at") or created
            details = " · ".join(x for x in [meta.get("reason"), meta.get("products")] if x) or desc
        elif sr and desc.startswith("Payment received on"):
            _s1, idate, _dt, _nm = _invoice_meta(sr)
            doc_type, doc_id, doc_ref = "Advance/Payment", sr, f"Invoice #{sr}"
            date = idate or date
            details = f"Payment received against Invoice #{sr}"
            mode = e.get("txn_type") or e.get("payment_mode")
            if mode:
                details += f" ({mode})"
        elif sr:
            summary, idate, dtype, _nm = _invoice_meta(sr)
            doc_type, doc_id = dtype, sr
            doc_ref = f"{dtype} #{sr}"
            date = idate or date
            details = summary or desc
        elif m_adj:
            memo = (m_adj.group(1) or "").strip() or "Manual adjustment"
            tt = e.get("txn_type")
            doc_type = "Advance/Payment" if tt == "Advance" else "Adjustment"
            doc_id = e.get("entry_id")
            doc_ref = f"Adj #{e.get('entry_id')}"
            details = f"{tt} · {memo}" if tt else memo
        elif e.get("payment_mode"):
            doc_type, doc_id = "Advance/Payment", e.get("entry_id")
            doc_ref = f"Pay #{e.get('entry_id')}"
            details = desc or f"Payment received ({e['payment_mode']})"
        else:
            doc_ref = f"Adj #{e.get('entry_id')}"

        e["date"] = date
        e["datetime"] = posted if len(posted) > 10 else date
        e["sort_created"] = created or ""
        e["doc_type"] = doc_type
        e["doc_id"] = doc_id
        e["doc_ref"] = doc_ref
        e["details"] = details
        # Only standalone manual rows are individually deletable; invoice/return
        # linked rows must be removed by deleting their source document.
        e["deletable"] = bool(m_adj or (e.get("payment_mode") and not sr))
        if sr:
            e["products"] = _invoice_meta(sr)[3]      # legacy key kept for exports
        entries.append(e)

    for ch in cur.execute("SELECT * FROM challans WHERE party_code = ? ORDER BY challan_id", (party_code,)).fetchall():
        items = cur.execute(
            "SELECT description, cartons, qty_per_carton, quantity FROM challan_items "
            "WHERE challan_id = ? ORDER BY id", (ch["challan_id"],)).fetchall()
        bits, tot_cartons = [], 0.0
        for it in items:
            s = it["description"]
            if it["cartons"] is not None and it["qty_per_carton"] is not None:
                s += f" ({_fmtnum(it['cartons'])} ctn x {_fmtnum(it['qty_per_carton'])} = {_fmtnum(it['quantity'])})"
            elif it["quantity"] is not None:
                s += f" x{_fmtnum(it['quantity'])}"
            bits.append(s)
            tot_cartons += float(it["cartons"] or 0)
        detail = "; ".join(bits) or (ch["consignee"] or "Delivery note")
        if tot_cartons:
            detail = f"{_fmtnum(tot_cartons)} cartons · " + detail
        if ch["bilty_no"]:
            detail += f" · Bilty {ch['bilty_no']}"
        entries.append({
            "entry_id": None, "party_code": party_code,
            "entry_date": ch["challan_date"], "date": ch["challan_date"],
            "datetime": ch["challan_date"], "sort_created": ch["created_at"] or "",
            "description": f"Delivery Challan #{ch['challan_id']}",
            "debit": 0, "credit": 0, "payment_mode": None, "ref_sr_no": None,
            "doc_type": "Delivery Challan", "doc_id": ch["challan_id"],
            "doc_ref": f"DC #{ch['challan_id']}",
            "details": detail, "non_financial": True, "deletable": True,
        })

    # STRICT chronological order: date ASC, then created_at / timestamp ASC.
    entries.sort(key=lambda x: ((x.get("date") or ""), (x.get("sort_created") or "")))
    running = 0.0
    for e in entries:
        running += (e.get("debit") or 0) - (e.get("credit") or 0)
        e["running_balance"] = round(running, 2)
    return entries, round(running, 2)


def _filter_ledger(entries, date_from=None, date_to=None, doc_type=None, q=None):
    """Date-range / document-type / free-text filters for display AND export."""
    out = entries
    if date_from:
        out = [e for e in out if (e.get("date") or "") >= date_from]
    if date_to:
        out = [e for e in out if (e.get("date") or "") <= date_to]
    if doc_type and doc_type.lower() not in ("all", ""):
        groups = {
            "invoices": ("invoice", "estimate"), "invoice": ("invoice", "estimate"),
            "challans": ("delivery challan",), "delivery challan": ("delivery challan",),
            "returns": ("goods return",), "goods return": ("goods return",),
            "payments": ("advance/payment",), "payment": ("advance/payment",),
            "adjustments": ("adjustment",), "adjustment": ("adjustment",),
        }
        allowed = groups.get(doc_type.lower(), (doc_type.lower(),))
        out = [e for e in out if (e.get("doc_type") or "").lower() in allowed]
    if q and q.strip():
        needle = q.strip().lower()
        keys = ("details", "doc_ref", "description", "products", "payment_mode", "txn_type")
        out = [e for e in out if any(needle in str(e.get(k) or "").lower() for k in keys)]
    return out


@app.get("/ledger/{party_code}", tags=["Accounts Receivable"])
def get_ledger(
    party_code: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    doc_type: Optional[str] = None,
    q: Optional[str] = None,
):
    """
    TRUE UNIFIED CUSTOMER LEDGER -- an event-driven timeline aggregating every
    record linked to this party from every table:

        1. Advances / Payments / Adjustments  (customer_ledger manual rows)
        2. Sales Invoices                     (itemized products + batch numbers)
        3. Delivery Challans                  (carton counts, items, bilty ref)
        4. Goods Returns                      (products, reason, credit amount)

    Sorted strictly by ``date ASC, created_at ASC``. The running balance is
    computed over the WHOLE timeline first, so filtering never distorts it;
    filters are applied afterwards for display/export only.
    """
    with get_connection() as conn:
        _require_party(conn, party_code)
        entries, closing = _build_ledger(conn, party_code)

    filtered = _filter_ledger(entries, date_from, date_to, doc_type, q)
    return {
        "party_code": party_code,
        "entries": filtered,
        "closing_balance": closing,
        "filtered_count": len(filtered),
        "total_count": len(entries),
    }


@app.delete("/ledger/entry/{entry_id}", tags=["Accounts Receivable"])
def delete_ledger_entry(entry_id: int):
    """
    HARD-DELETE a standalone manual ledger row (advance / payment / adjustment)
    and recalculate the party's balance.

    Invoice- and return-linked rows are refused: those must be removed by
    deleting their source document, otherwise the document would survive with
    its financial effect silently stripped out.
    """
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("BEGIN")
        row = cur.execute("SELECT * FROM customer_ledger WHERE entry_id = ?", (entry_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"Ledger entry #{entry_id} not found.")
        desc = row["description"] or ""
        if row["ref_sr_no"] is not None:
            raise HTTPException(status_code=400, detail=(
                f"Entry #{entry_id} belongs to Invoice #{row['ref_sr_no']}. "
                "Delete/void that invoice instead so stock and totals stay consistent."))
        if desc.startswith("[Goods Return #"):
            raise HTTPException(status_code=400, detail=(
                "This credit note belongs to a Goods Return. Delete the Goods Return instead "
                "so the returned stock is also reversed."))
        party = row["party_code"]
        cur.execute("DELETE FROM customer_ledger WHERE entry_id = ?", (entry_id,))
        _audit(cur, "LEDGER_ENTRY_DELETE", "party", party,
               f"Deleted ledger entry #{entry_id}: {desc} (debit {row['debit']}, credit {row['credit']})")
        conn.commit()
        balance = _get_balance(cur, party)
        return {"detail": f"Ledger entry #{entry_id} deleted.", "party_code": party, "balance": balance}
    except HTTPException:
        conn.rollback(); raise
    except Exception as e:
        conn.rollback(); raise HTTPException(status_code=500, detail=f"Failed to delete ledger entry: {e}")
    finally:
        conn.close()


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
    reg_no: Optional[str] = None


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
    amount_received: float = 0.0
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
def export_ledger_pdf(party_code: str, date_from: Optional[str] = None, date_to: Optional[str] = None,
                      doc_type: Optional[str] = None, q: Optional[str] = None):
    """Export the unified timeline, honouring the same filters as the on-screen view."""
    data = get_ledger(party_code, date_from, date_to, doc_type, q)
    pdf_bytes = exports.ledger_pdf(party_code, _party_name(party_code), data["entries"], data["closing_balance"])
    return Response(content=pdf_bytes, media_type="application/pdf", headers=_attach(f"Ledger_{party_code}.pdf"))


@app.get("/export/ledger/{party_code}/excel", tags=["Export"])
def export_ledger_excel(party_code: str, date_from: Optional[str] = None, date_to: Optional[str] = None,
                        doc_type: Optional[str] = None, q: Optional[str] = None):
    data = get_ledger(party_code, date_from, date_to, doc_type, q)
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
# LOT / BATCH INVENTORY, QUALITY CONTROL, EXPIRY & AUDIT  (Layer 5)
# ===========================================================================
QC_STATES = ("Quarantine", "Approved", "Rejected")


class ManufactureRequest(BaseModel):
    product_id: int
    quantity: float = Field(..., gt=0)
    lot_number: Optional[str] = None
    manufacture_date: Optional[str] = None
    expiry_date: Optional[str] = None
    consume_materials: bool = True
    allow_material_shortfall: bool = False


class BatchCreate(BaseModel):
    lot_number: Optional[str] = None
    manufacture_date: Optional[str] = None
    expiry_date: Optional[str] = None
    quantity: float = Field(..., gt=0)
    qc_status: Literal["Quarantine", "Approved", "Rejected"] = "Quarantine"


class QCUpdate(BaseModel):
    qc_status: Literal["Quarantine", "Approved", "Rejected"]


def _autolot(cur, batch_id: int) -> str:
    today = cur.execute("SELECT strftime('%Y%m%d','now','localtime') AS d").fetchone()["d"]
    return f"L{today}-{batch_id}"


def _batch_row(cur, batch_id: int) -> dict:
    b = cur.execute(
        "SELECT b.*, p.product_name FROM product_batches b JOIN products p ON p.product_id = b.product_id "
        "WHERE b.batch_id = ?", (batch_id,)
    ).fetchone()
    if b is None:
        raise HTTPException(status_code=404, detail="Batch not found.")
    return dict(b)


@app.post("/production/manufacture", status_code=201, tags=["Batches"])
def manufacture_batch(req: ManufactureRequest):
    """
    Execute a manufacturing batch: (optionally) consume raw materials via the
    BOM, then create a finished-goods lot. QUARANTINE GUARD: the new lot enters
    as 'Quarantine' and cannot be sold until an operator approves it.
    """
    conn = get_connection()
    try:
        cur = conn.cursor()
        pname = _require_product(cur, req.product_id)

        consumed = []
        if req.consume_materials:
            comps = cur.execute(
                "SELECT c.material_id, c.required_quantity_per_unit, m.material_name, m.received, m.used "
                "FROM product_compositions c JOIN procurement_inventory m ON m.item_id = c.material_id "
                "WHERE c.parent_product_id = ?", (req.product_id,)
            ).fetchall()
            needs, shortfalls = [], []
            for c in comps:
                need = round(req.quantity * c["required_quantity_per_unit"], 4)
                left = round((c["received"] or 0) - (c["used"] or 0), 4)
                needs.append((c["material_id"], need, c["material_name"]))
                if need > left:
                    shortfalls.append(f"{c['material_name']} (need {need}, left {left})")
            if shortfalls and not req.allow_material_shortfall:
                raise HTTPException(status_code=400, detail="Insufficient raw materials: " + "; ".join(shortfalls))
            for mid, need, mname in needs:
                cur.execute("UPDATE procurement_inventory SET used = used + ?, updated_at = datetime('now','localtime') WHERE item_id = ?",
                            (need, mid))
                consumed.append({"material_id": mid, "material_name": mname, "consumed": need})

        cur.execute(
            "INSERT INTO product_batches (product_id, lot_number, manufacture_date, expiry_date, "
            "quantity_produced, quantity_remaining, qc_status, source) "
            "VALUES (?, ?, COALESCE(?, date('now','localtime')), ?, ?, ?, 'Quarantine', 'Production')",
            (req.product_id, req.lot_number or "", req.manufacture_date, req.expiry_date, req.quantity, req.quantity),
        )
        batch_id = cur.lastrowid
        lot = req.lot_number or _autolot(cur, batch_id)
        if not req.lot_number:
            cur.execute("UPDATE product_batches SET lot_number = ? WHERE batch_id = ?", (lot, batch_id))

        _sync_current_stock(cur, req.product_id)  # Quarantine excluded -> stock unchanged (guard)
        _audit(cur, "BATCH_PRODUCE", "batch", str(batch_id),
               f"Produced {req.quantity} of {pname} as lot {lot} (Quarantine)")
        conn.commit()
        return {"batch_id": batch_id, "product_id": req.product_id, "product_name": pname,
                "lot_number": lot, "quantity": req.quantity, "qc_status": "Quarantine", "consumed": consumed}
    except HTTPException:
        conn.rollback(); raise
    except Exception as e:
        conn.rollback(); raise HTTPException(status_code=500, detail=f"Manufacture failed: {e}")
    finally:
        conn.close()


@app.post("/products/{product_id}/batches", status_code=201, tags=["Batches"])
def add_batch(product_id: int, req: BatchCreate):
    """Manually register a lot (e.g. opening/received stock). Defaults to Quarantine."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        pname = _require_product(cur, product_id)
        cur.execute(
            "INSERT INTO product_batches (product_id, lot_number, manufacture_date, expiry_date, "
            "quantity_produced, quantity_remaining, qc_status, source) "
            "VALUES (?, ?, COALESCE(?, date('now','localtime')), ?, ?, ?, ?, 'Opening')",
            (product_id, req.lot_number or "", req.manufacture_date, req.expiry_date, req.quantity, req.quantity, req.qc_status),
        )
        batch_id = cur.lastrowid
        lot = req.lot_number or _autolot(cur, batch_id)
        if not req.lot_number:
            cur.execute("UPDATE product_batches SET lot_number = ? WHERE batch_id = ?", (lot, batch_id))
        _sync_current_stock(cur, product_id)
        _audit(cur, "BATCH_ADD", "batch", str(batch_id), f"Added lot {lot} of {pname} qty {req.quantity} ({req.qc_status})")
        conn.commit()
        return _batch_row(cur, batch_id)
    except HTTPException:
        conn.rollback(); raise
    except Exception as e:
        conn.rollback(); raise HTTPException(status_code=500, detail=f"Failed to add batch: {e}")
    finally:
        conn.close()


@app.get("/products/{product_id}/batches", tags=["Batches"])
def list_product_batches(product_id: int):
    with get_connection() as conn:
        _require_product(conn, product_id)
        return _rows(conn.execute(
            "SELECT b.*, p.product_name FROM product_batches b JOIN products p ON p.product_id = b.product_id "
            "WHERE b.product_id = ? ORDER BY CASE WHEN expiry_date IS NULL THEN 1 ELSE 0 END, expiry_date, batch_id",
            (product_id,)))


@app.get("/batches", tags=["Batches"])
def list_batches(qc_status: Optional[str] = None, product_id: Optional[int] = None):
    q = ("SELECT b.*, p.product_name FROM product_batches b JOIN products p ON p.product_id = b.product_id")
    where, args = [], []
    if qc_status:
        where.append("b.qc_status = ?"); args.append(qc_status)
    if product_id:
        where.append("b.product_id = ?"); args.append(product_id)
    if where:
        q += " WHERE " + " AND ".join(where)
    q += " ORDER BY CASE WHEN b.expiry_date IS NULL THEN 1 ELSE 0 END, b.expiry_date, b.batch_id"
    with get_connection() as conn:
        return _rows(conn.execute(q, args))


@app.patch("/batches/{batch_id}/qc", tags=["Batches"])
def set_batch_qc(batch_id: int, req: QCUpdate):
    """Move a lot between Quarantine / Approved / Rejected. Only Approved lots ship."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        b = _batch_row(cur, batch_id)
        cur.execute("UPDATE product_batches SET qc_status = ? WHERE batch_id = ?", (req.qc_status, batch_id))
        _sync_current_stock(cur, b["product_id"])
        _audit(cur, "QC_CHANGE", "batch", str(batch_id),
               f"Lot {b['lot_number']} ({b['product_name']}): {b['qc_status']} -> {req.qc_status}")
        conn.commit()
        return _batch_row(cur, batch_id)
    except HTTPException:
        conn.rollback(); raise
    except Exception as e:
        conn.rollback(); raise HTTPException(status_code=500, detail=f"Failed to update QC status: {e}")
    finally:
        conn.close()


def _batch_trace(cur, batch_id: int) -> dict:
    d = _batch_row(cur, batch_id)
    d["allocations"] = [dict(r) for r in cur.execute(
        "SELECT a.sr_no, a.quantity, a.allocated_at, i.invoice_date, i.party_code, pt.party_name "
        "FROM batch_allocations a JOIN invoices i ON i.sr_no = a.sr_no "
        "LEFT JOIN parties pt ON pt.party_code = i.party_code "
        "WHERE a.batch_id = ? ORDER BY a.sr_no", (batch_id,))]
    d["quantity_dispatched"] = round(sum(a["quantity"] for a in d["allocations"]), 4)
    return d


@app.get("/batches/{batch_id}/trace", tags=["Batches"])
def batch_trace(batch_id: int):
    """Recall trace: this lot's details + every invoice/party that received it."""
    with get_connection() as conn:
        return _batch_trace(conn, batch_id)


def _expiry_report(cur, days: int):
    rows = cur.execute(
        "SELECT b.batch_id, b.lot_number, b.expiry_date, b.quantity_remaining, b.qc_status, p.product_name, "
        "CAST(julianday(b.expiry_date) - julianday(date('now','localtime')) AS INTEGER) AS days_to_expiry "
        "FROM product_batches b JOIN products p ON p.product_id = b.product_id "
        "WHERE b.expiry_date IS NOT NULL AND b.quantity_remaining > 0 AND b.qc_status != 'Rejected' "
        "AND b.expiry_date <= date('now','localtime', ?) "
        "ORDER BY b.expiry_date",
        (f"+{int(days)} day",),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["status"] = "Expired" if (d["days_to_expiry"] is not None and d["days_to_expiry"] < 0) else "Near-Expiry"
        out.append(d)
    return out


@app.get("/batches-expiry", tags=["Batches"])
def expiry_report(days: int = 90):
    """Near-expiry (within N days) and already-expired lots that still hold stock."""
    with get_connection() as conn:
        rows = _expiry_report(conn, days)
    return {"days": days, "count": len(rows), "rows": rows}


@app.get("/audit", tags=["Audit"])
def audit_log(limit: int = 200):
    with get_connection() as conn:
        return _rows(conn.execute("SELECT * FROM audit_log ORDER BY log_id DESC LIMIT ?", (int(limit),)))


# ---- Layer 5 exports (audit-ready records) --------------------------------
@app.get("/export/batches/{batch_id}/trace/pdf", tags=["Batches"])
def export_batch_trace_pdf(batch_id: int):
    with get_connection() as conn:
        data = _batch_trace(conn, batch_id)
    return Response(content=exports.batch_trace_pdf(data), media_type="application/pdf",
                    headers=_attach(f"BatchTrace_{data['lot_number']}.pdf"))


@app.get("/export/batches/{batch_id}/trace/excel", tags=["Batches"])
def export_batch_trace_excel(batch_id: int):
    with get_connection() as conn:
        data = _batch_trace(conn, batch_id)
    return Response(content=exports.batch_trace_xlsx(data), media_type=_XLSX_MIME,
                    headers=_attach(f"BatchTrace_{data['lot_number']}.xlsx"))


@app.get("/export/expiry/pdf", tags=["Batches"])
def export_expiry_pdf(days: int = 90):
    with get_connection() as conn:
        rows = _expiry_report(conn, days)
    return Response(content=exports.expiry_pdf(rows, days), media_type="application/pdf",
                    headers=_attach("Near_Expiry_Report.pdf"))


@app.get("/export/expiry/excel", tags=["Batches"])
def export_expiry_excel(days: int = 90):
    with get_connection() as conn:
        rows = _expiry_report(conn, days)
    return Response(content=exports.expiry_xlsx(rows, days), media_type=_XLSX_MIME,
                    headers=_attach("Near_Expiry_Report.xlsx"))


@app.get("/export/audit/pdf", tags=["Audit"])
def export_audit_pdf(limit: int = 500):
    with get_connection() as conn:
        rows = _rows(conn.execute("SELECT * FROM audit_log ORDER BY log_id DESC LIMIT ?", (int(limit),)))
    return Response(content=exports.audit_pdf(rows), media_type="application/pdf",
                    headers=_attach("Audit_Trail.pdf"))


@app.get("/export/audit/excel", tags=["Audit"])
def export_audit_excel(limit: int = 500):
    with get_connection() as conn:
        rows = _rows(conn.execute("SELECT * FROM audit_log ORDER BY log_id DESC LIMIT ?", (int(limit),)))
    return Response(content=exports.audit_xlsx(rows), media_type=_XLSX_MIME,
                    headers=_attach("Audit_Trail.xlsx"))


# ===========================================================================
# DELIVERY CHALLANS  (standalone shipping module)
# ===========================================================================
class ChallanItemIn(BaseModel):
    description: str = Field(..., min_length=1)   # hybrid: choose from lists OR type freely
    # Finished-goods packaging: Total Qty = cartons * qty_per_carton. ``quantity``
    # is the computed total; when cartons/qty_per_carton are omitted it can still
    # be supplied directly (backwards compatible with older callers).
    cartons: Optional[float] = Field(None, ge=0)
    qty_per_carton: Optional[float] = Field(None, ge=0)
    quantity: Optional[float] = None
    unit: Optional[str] = None
    remarks: Optional[str] = None

    def total_quantity(self) -> Optional[float]:
        if self.cartons is not None and self.qty_per_carton is not None:
            return round(self.cartons * self.qty_per_carton, 4)
        return self.quantity


class ChallanCreate(BaseModel):
    challan_date: Optional[str] = None   # defaults to today; editable for backdating
    party_code: Optional[str] = None
    consignee: Optional[str] = None
    address: Optional[str] = None
    bilty_no: Optional[str] = None
    packs: Optional[str] = None
    shipper: Optional[str] = None
    delivered_by: Optional[str] = None
    received_by: Optional[str] = None
    remarks: Optional[str] = None
    items: List[ChallanItemIn]


def _load_challan(cur, challan_id: int) -> dict:
    c = cur.execute("SELECT * FROM challans WHERE challan_id = ?", (challan_id,)).fetchone()
    if c is None:
        raise HTTPException(status_code=404, detail=f"Challan #{challan_id} not found.")
    d = dict(c)
    items = [dict(r) for r in cur.execute("SELECT * FROM challan_items WHERE challan_id = ? ORDER BY id", (challan_id,))]
    # Attach the DRAP Reg. No. when a free-text line matches a known product name.
    for it in items:
        it["reg_no"] = ""
        prow = cur.execute(
            "SELECT drap_reg_no FROM products WHERE product_name = ? AND drap_reg_no <> '' LIMIT 1",
            (it.get("description") or "",),
        ).fetchone()
        if prow:
            it["reg_no"] = prow["drap_reg_no"]
    d["items"] = items
    # Header-level packaging summary for the challan footer/print view.
    d["total_cartons"] = round(sum(float(i.get("cartons") or 0) for i in items), 2)
    d["total_quantity"] = round(sum(float(i.get("quantity") or 0) for i in items), 2)
    d["party_name"] = None
    if d.get("party_code"):
        row = cur.execute("SELECT party_name FROM parties WHERE party_code = ?", (d["party_code"],)).fetchone()
        if row:
            d["party_name"] = row["party_name"]
    return d


@app.post("/challans", status_code=201, tags=["Challan"])
def create_challan(payload: ChallanCreate):
    """Create a delivery challan: auto sequential Receipt # + live date, free-text lines."""
    if not payload.items:
        raise HTTPException(status_code=400, detail="A challan needs at least one line item.")
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO challans (challan_date, party_code, consignee, address, bilty_no, packs, shipper, "
            "delivered_by, received_by, remarks) "
            "VALUES (COALESCE(?, date('now','localtime')), ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (payload.challan_date, payload.party_code, payload.consignee, payload.address, payload.bilty_no,
             payload.packs, payload.shipper, payload.delivered_by, payload.received_by, payload.remarks),
        )
        cid = cur.lastrowid   # sequential auto Receipt Number
        for it in payload.items:
            cur.execute(
                "INSERT INTO challan_items (challan_id, description, cartons, qty_per_carton, quantity, unit, remarks) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cid, it.description, it.cartons, it.qty_per_carton, it.total_quantity(), it.unit, it.remarks),
            )
        _audit(cur, "CHALLAN_CREATE", "challan", str(cid), f"Delivery Challan #{cid} ({len(payload.items)} line(s))")
        conn.commit()
        return _load_challan(cur, cid)
    except HTTPException:
        conn.rollback(); raise
    except Exception as e:
        conn.rollback(); raise HTTPException(status_code=500, detail=f"Failed to create challan: {e}")
    finally:
        conn.close()


@app.get("/challans", tags=["Challan"])
def list_challans(limit: int = 50):
    with get_connection() as conn:
        return _rows(conn.execute("SELECT * FROM challans ORDER BY challan_id DESC LIMIT ?", (int(limit),)))


@app.get("/challans/{challan_id}", tags=["Challan"])
def get_challan(challan_id: int):
    with get_connection() as conn:
        return _load_challan(conn, challan_id)


@app.delete("/challans/{challan_id}", tags=["Challan"])
def delete_challan(challan_id: int):
    """
    HARD-DELETE a Delivery Challan and its line items (no orphan rows left).
    Challans are non-financial, so no ledger reversal is needed -- but we still
    return the party's recalculated balance so the UI can refresh consistently.
    """
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("BEGIN")
        ch = cur.execute("SELECT * FROM challans WHERE challan_id = ?", (challan_id,)).fetchone()
        if ch is None:
            raise HTTPException(status_code=404, detail=f"Challan #{challan_id} not found.")
        party = ch["party_code"]
        # Explicit child delete as well as the FK cascade -- belt and braces so no
        # orphaned challan_items can survive even if FKs are ever disabled.
        cur.execute("DELETE FROM challan_items WHERE challan_id = ?", (challan_id,))
        cur.execute("DELETE FROM challans WHERE challan_id = ?", (challan_id,))
        _audit(cur, "CHALLAN_DELETE", "challan", str(challan_id), f"Deleted Delivery Challan #{challan_id}")
        conn.commit()
        balance = _get_balance(cur, party) if party else 0.0
        return {"detail": f"Delivery Challan #{challan_id} deleted.", "party_code": party, "balance": balance}
    except HTTPException:
        conn.rollback(); raise
    except Exception as e:
        conn.rollback(); raise HTTPException(status_code=500, detail=f"Failed to delete challan: {e}")
    finally:
        conn.close()


@app.get("/export/challans/{challan_id}/pdf", tags=["Challan"])
def export_challan_pdf(challan_id: int):
    with get_connection() as conn:
        data = _load_challan(conn, challan_id)
    return Response(content=exports.challan_pdf(data), media_type="application/pdf",
                    headers=_attach(f"Challan_{challan_id}.pdf"))


# ===========================================================================
# GOODS RETURNS  (Sales & Purchase Returns -> adjusting Credit Note)
# ===========================================================================
class GoodsReturnItemIn(BaseModel):
    product_id: int
    quantity: float = Field(..., gt=0)
    rate: Optional[float] = Field(None, ge=0)   # credit rate; falls back to invoice/catalogue price


class GoodsReturnCreate(BaseModel):
    party_code: str
    ref_sr_no: Optional[int] = None
    reason: Literal["Damaged/Quarantine", "Expired", "Customer Return"] = "Customer Return"
    return_date: Optional[str] = None
    remarks: Optional[str] = None
    items: List[GoodsReturnItemIn]


def _load_return(cur, return_id: int) -> dict:
    r = cur.execute("SELECT * FROM goods_returns WHERE return_id = ?", (return_id,)).fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail=f"Goods Return #{return_id} not found.")
    d = dict(r)
    d["items"] = [dict(x) for x in cur.execute(
        "SELECT gi.*, p.product_name FROM goods_return_items gi "
        "JOIN products p ON p.product_id = gi.product_id "
        "WHERE gi.return_id = ? ORDER BY gi.id", (return_id,))]
    prow = cur.execute("SELECT party_name FROM parties WHERE party_code = ?", (d["party_code"],)).fetchone()
    d["party_name"] = prow["party_name"] if prow else None
    return d


@app.post("/returns", status_code=201, tags=["Returns"])
def create_return(payload: GoodsReturnCreate):
    """
    Record a Goods Return as a single atomic transaction:
      1. Validate the party (and optional source invoice).
      2. Per line: credit rate = explicit rate, else the source invoice line's
         rate, else the product's catalogue price. Net = quantity * rate.
      3. Restock by REASON:
           * Customer Return    -> back into SELLABLE stock (an Approved return
             lot for batch-tracked products, else +current_stock).
           * Damaged/Quarantine -> back into inventory but NON-sellable (a
             Quarantine return lot; non-batch products are not restocked).
           * Expired            -> written off (no stock change).
      4. Post an adjusting CREDIT to the party's ledger for the total (reduces
         what they owe). The ledger row is deliberately NOT linked to the source
         invoice's ref_sr_no so voiding that invoice can't erase the return.
    """
    if not payload.items:
        raise HTTPException(status_code=400, detail="A return needs at least one line item.")
    conn = get_connection()
    try:
        cur = conn.cursor()
        _require_party(cur, payload.party_code)
        if payload.ref_sr_no is not None:
            if cur.execute("SELECT 1 FROM invoices WHERE sr_no = ?", (payload.ref_sr_no,)).fetchone() is None:
                raise HTTPException(status_code=404, detail=f"Invoice #{payload.ref_sr_no} not found.")

        cur.execute(
            "INSERT INTO goods_returns (return_date, party_code, ref_sr_no, reason, total_credit, remarks) "
            "VALUES (COALESCE(?, date('now','localtime')), ?, ?, ?, 0, ?)",
            (payload.return_date, payload.party_code, payload.ref_sr_no, payload.reason, payload.remarks),
        )
        return_id = cur.lastrowid

        resalable = payload.reason == "Customer Return"
        total = 0.0
        for line in payload.items:
            product = cur.execute(
                "SELECT product_name, fixed_net_trade_price FROM products WHERE product_id = ?",
                (line.product_id,),
            ).fetchone()
            if product is None:
                raise HTTPException(status_code=404, detail=f"Product id {line.product_id} not found.")

            # rate precedence: explicit -> source invoice line -> catalogue price
            rate = None
            if line.rate is not None:
                rate = float(line.rate)
            elif payload.ref_sr_no is not None:
                inv_line = cur.execute(
                    "SELECT rate FROM invoice_items WHERE sr_no = ? AND product_id = ? ORDER BY item_id LIMIT 1",
                    (payload.ref_sr_no, line.product_id),
                ).fetchone()
                if inv_line is not None:
                    rate = float(inv_line["rate"])
            if rate is None:
                rate = float(product["fixed_net_trade_price"])
            net = round(line.quantity * rate, 2)
            total += net

            restocked = 0
            if _uses_batches(cur, line.product_id):
                if payload.reason != "Expired":
                    qc = "Approved" if resalable else "Quarantine"
                    cur.execute(
                        "INSERT INTO product_batches (product_id, lot_number, manufacture_date, expiry_date, "
                        "quantity_produced, quantity_remaining, qc_status, source) "
                        "VALUES (?, ?, NULL, NULL, ?, ?, ?, 'Return')",
                        (line.product_id, f"RET{return_id}-{line.product_id}", line.quantity, line.quantity, qc),
                    )
                    _sync_current_stock(cur, line.product_id)
                    restocked = 1 if resalable else 0
            else:
                if resalable:
                    cur.execute("UPDATE products SET current_stock = current_stock + ? WHERE product_id = ?",
                                (line.quantity, line.product_id))
                    restocked = 1

            cur.execute(
                "INSERT INTO goods_return_items (return_id, product_id, quantity, rate, net_amount, restocked) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (return_id, line.product_id, line.quantity, rate, net, restocked),
            )

        total = round(total, 2)
        cur.execute("UPDATE goods_returns SET total_credit = ? WHERE return_id = ?", (total, return_id))
        ref_txt = f" vs Invoice #{payload.ref_sr_no}" if payload.ref_sr_no else ""
        cur.execute(
            "INSERT INTO customer_ledger (party_code, description, debit, credit) VALUES (?, ?, 0, ?)",
            (payload.party_code, f"[Goods Return #{return_id}] {payload.reason}{ref_txt}", total),
        )
        _audit(cur, "GOODS_RETURN", "return", str(return_id),
               f"Return #{return_id} for {payload.party_code}; {payload.reason}; credit Rs. {total}")
        conn.commit()
        result = _load_return(cur, return_id)
        result["balance"] = _get_balance(cur, payload.party_code)
        return result
    except HTTPException:
        conn.rollback(); raise
    except Exception as e:
        conn.rollback(); raise HTTPException(status_code=500, detail=f"Failed to record return: {e}")
    finally:
        conn.close()


@app.delete("/returns/{return_id}", tags=["Returns"])
def delete_return(return_id: int):
    """
    HARD-DELETE a Goods Return and fully reverse its side effects:
      * remove the 'Return' lot(s) it created (batch-tracked products),
      * subtract the quantity it added back to legacy current_stock,
      * delete its adjusting CREDIT row from the ledger,
      * delete the return + its items (items cascade).
    Runs as one transaction, then recalculates the party balance.
    """
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("BEGIN")
        r = cur.execute("SELECT * FROM goods_returns WHERE return_id = ?", (return_id,)).fetchone()
        if r is None:
            raise HTTPException(status_code=404, detail=f"Goods Return #{return_id} not found.")
        party = r["party_code"]

        for it in cur.execute("SELECT * FROM goods_return_items WHERE return_id = ?", (return_id,)).fetchall():
            pid, qty = it["product_id"], it["quantity"]
            # Reverse the lot this return created (lot_number was RET{id}-{product_id})
            lot = f"RET{return_id}-{pid}"
            existing = cur.execute(
                "SELECT batch_id, quantity_remaining FROM product_batches WHERE product_id = ? AND lot_number = ?",
                (pid, lot)).fetchone()
            if existing is not None:
                cur.execute("DELETE FROM product_batches WHERE batch_id = ?", (existing["batch_id"],))
                _sync_current_stock(cur, pid)
            elif it["restocked"]:
                # legacy (non-batch) product: pull the restocked units back out
                cur.execute("UPDATE products SET current_stock = current_stock - ? WHERE product_id = ?", (qty, pid))

        # Remove the adjusting credit note this return posted.
        cur.execute("DELETE FROM customer_ledger WHERE party_code = ? AND description LIKE ?",
                    (party, f"[Goods Return #{return_id}]%"))
        cur.execute("DELETE FROM goods_return_items WHERE return_id = ?", (return_id,))
        cur.execute("DELETE FROM goods_returns WHERE return_id = ?", (return_id,))
        _audit(cur, "GOODS_RETURN_DELETE", "return", str(return_id),
               f"Deleted Goods Return #{return_id}; stock and credit note reversed")
        conn.commit()
        balance = _get_balance(cur, party)
        return {"detail": f"Goods Return #{return_id} deleted; stock and ledger reversed.",
                "party_code": party, "balance": balance}
    except HTTPException:
        conn.rollback(); raise
    except Exception as e:
        conn.rollback(); raise HTTPException(status_code=500, detail=f"Failed to delete return: {e}")
    finally:
        conn.close()


@app.get("/returns", tags=["Returns"])
def list_returns(limit: int = 50):
    with get_connection() as conn:
        return _rows(conn.execute("SELECT * FROM goods_returns ORDER BY return_id DESC LIMIT ?", (int(limit),)))


@app.get("/returns/{return_id}", tags=["Returns"])
def get_return(return_id: int):
    with get_connection() as conn:
        return _load_return(conn, return_id)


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
