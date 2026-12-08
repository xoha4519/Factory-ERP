"""
database.py
===========
SQLite data layer for the Pharmaceutical Factory ERP & Inventory application.

Responsibilities
----------------
1. Resolve a PERSISTENT, portable path for the SQLite file that works both when
   running from source (development on Arch Linux) and when frozen into a single
   .exe with PyInstaller (deployment on Windows 10 Pro).
2. Provide a thin, safe connection helper (foreign keys ON, dict-like rows).
3. Create the full schema idempotently on startup.

Why standard-library sqlite3 (no ORM)?
--------------------------------------
Keeping the dependency footprint minimal makes the eventual PyInstaller bundle
smaller and far less error-prone, and it keeps every bit of SQL transparent and
auditable -- which matters for the auto-calculating and ledger-posting logic.

CRITICAL: PyInstaller-safe database location
--------------------------------------------
The database file must live NEXT TO the running program and survive restarts
and being copied to another machine. We therefore anchor it to the executable's
directory when frozen, and to this source file's directory otherwise. We must
NOT place it inside PyInstaller's temporary _MEIPASS extraction folder, which is
deleted when the app exits and would silently destroy all data.
"""

import os
import sys
import sqlite3
import tempfile
import time
from datetime import datetime
from contextlib import closing, contextmanager

# Database file name. Kept relative so the file stays inside the application
# folder wherever that folder is moved.
DB_FILENAME = "factory_erp.db"


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------
def get_application_dir() -> str:
    """
    Return the directory that should contain the persistent database file.

    * Frozen (PyInstaller one-file/one-folder .exe): the directory that contains
      the executable, so ``factory_erp.db`` sits beside the .exe and PERSISTS.
    * Running from source: the directory that contains this file.

    We intentionally do NOT use ``sys._MEIPASS`` (PyInstaller's temp unpack dir),
    because it is wiped on exit and cannot hold persistent data.
    """
    if getattr(sys, "frozen", False):
        # Running inside a PyInstaller-built executable.
        return os.path.dirname(sys.executable)
    # Running from the .py source.
    return os.path.dirname(os.path.abspath(__file__))


def get_db_path() -> str:
    """Absolute path to the SQLite file, anchored to the application directory."""
    return os.path.join(get_application_dir(), DB_FILENAME)


def create_daily_backup(today=None, keep=15):
    """SQLite online backup, once per local day, alongside the persistent DB.

    The online API includes committed WAL data. Publish only an integrity-checked
    snapshot atomically; never prune old backups until today's copy is available.
    """
    source_path = get_db_path()
    if not os.path.isfile(source_path):
        return None
    stamp = (today or datetime.now().date()).strftime("%Y%m%d")
    backup_dir = os.path.join(os.path.dirname(source_path), "backups")
    os.makedirs(backup_dir, exist_ok=True)
    target = os.path.join(backup_dir, f"biosis_backup_{stamp}.db")
    if not os.path.isfile(target):
        fd, staging = tempfile.mkstemp(prefix=".biosis-backup-", suffix=".db", dir=backup_dir)
        os.close(fd)
        try:
            # mode=ro avoids creating an empty database if source disappears.
            from pathlib import Path
            # SQLite's backup() retries BUSY even after its connection timeout.
            # Bound that wait so a locked DB cannot hang the desktop launcher.
            deadline = time.monotonic() + 3.0

            def stop_on_lock(status, remaining, total):
                if status in (5, 6) and time.monotonic() >= deadline:  # SQLITE_BUSY / SQLITE_LOCKED
                    raise sqlite3.OperationalError("database is locked; daily backup timed out")

            # A connection context manager commits/rolls back but does NOT close.
            # Release both handles before rename or cleanup (required on Windows).
            with closing(sqlite3.connect(Path(source_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as source:
                with closing(sqlite3.connect(staging, timeout=0.25)) as destination:
                    source.backup(destination, pages=128, progress=stop_on_lock, sleep=0.05)
                    if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("Daily backup failed integrity verification")
            os.replace(staging, target)
        finally:
            if os.path.exists(staging):
                os.remove(staging)
    # Strict filenames only: unrelated files in backups/ are never deleted.
    import re
    snapshots = sorted(name for name in os.listdir(backup_dir)
                       if re.fullmatch(r"biosis_backup_[0-9]{8}\.db", name))
    for name in snapshots[:-max(1, keep)]:
        os.remove(os.path.join(backup_dir, name))
    return target


def resource_path(relative_path: str) -> str:
    """
    Absolute path to a BUNDLED, read-only asset (e.g. templates/index.html).

    This is the OPPOSITE of the database path. Bundled assets are packaged INTO
    the PyInstaller build and unpacked to the temporary ``_MEIPASS`` folder at
    runtime, so for read-only resources we DO use ``_MEIPASS`` when frozen. The
    database, by contrast, must live beside the executable to persist.
    """
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, relative_path)


def close_database() -> None:
    """
    Flush the write-ahead log into the main database file on application exit.

    Our request handlers each open and close their own short-lived connection,
    so there is no long-lived handle to close. What DOES matter for corruption
    safety is the WAL: a ``TRUNCATE`` checkpoint merges any pending writes from
    ``factory_erp.db-wal`` back into ``factory_erp.db`` and empties the -wal/-shm
    side files, leaving a single, fully-consistent database file. This is the key
    safeguard if the PC is later powered off abruptly.

    Written to never raise -- cleanup on shutdown must not crash the app.
    """
    try:
        conn = sqlite3.connect(get_db_path())
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------
def get_connection() -> sqlite3.Connection:
    """
    Open a new SQLite connection with safe, sensible defaults.

    - ``row_factory = sqlite3.Row`` -> rows behave like dicts: ``row["column"]``.
    - ``PRAGMA foreign_keys = ON``   -> referential integrity is enforced
      (SQLite leaves this OFF by default and it must be set per-connection).
    - ``PRAGMA journal_mode = WAL``  -> more robust writes for a local app.
    """
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def db_cursor(commit: bool = False):
    """
    Context manager that yields a cursor.

    Commits on clean exit when ``commit=True``, always rolls back on exception,
    and always closes the connection. Handy for simple one-shot queries; the
    invoice workflow manages its own connection to keep everything in one
    atomic transaction.
    """
    conn = get_connection()
    try:
        cur = conn.cursor()
        yield cur
        if commit:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
# Each statement is idempotent (CREATE TABLE IF NOT EXISTS) so init_db() can run
# safely on every startup.
SCHEMA_STATEMENTS = [
    # -- MASTER DATA: PARTIES ------------------------------------------------
    # Companies / Suppliers / Recipients. Per the spec, Party Type is limited to
    # 'Supplier' or 'Recipient' (company customers are Recipients).
    """
    CREATE TABLE IF NOT EXISTS parties (
        party_code   TEXT PRIMARY KEY,                      -- Unique Party Code (user-assigned)
        party_name   TEXT NOT NULL,
        address      TEXT,
        city         TEXT,
        party_type   TEXT NOT NULL DEFAULT 'Recipient'      -- legacy/derived, kept for compatibility
                     CHECK (party_type IN ('Supplier', 'Recipient')),
        is_supplier  INTEGER NOT NULL DEFAULT 0,            -- dual-role: a party can be BOTH
        is_recipient INTEGER NOT NULL DEFAULT 1,
        created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
    );
    """,

    # -- MASTER DATA: PRODUCTS ----------------------------------------------
    # 40+ medicines and contract jobs. ``current_stock`` holds Finished Goods on
    # hand; invoicing deducts from it and the stock-in endpoint adds to it.
    """
    CREATE TABLE IF NOT EXISTS products (
        product_id             INTEGER PRIMARY KEY AUTOINCREMENT,
        product_name           TEXT NOT NULL,
        fixed_net_trade_price  REAL NOT NULL DEFAULT 0,      -- standard rate auto-fetched at billing
        packing_unit           TEXT,
        min_stock_alert_level  REAL NOT NULL DEFAULT 0,
        current_stock          REAL NOT NULL DEFAULT 0,      -- Finished Goods inventory on hand
        drap_reg_no            TEXT NOT NULL DEFAULT '',     -- DRAP registration number (e.g. 053882)
        dosage_form            TEXT NOT NULL DEFAULT '',     -- Tablet / Capsule / Syrup / Sachet / Injection / Ointment
        units_per_strip        REAL NOT NULL DEFAULT 0,      -- Tablet/Capsule: units per strip or blister
        strips_per_box         REAL NOT NULL DEFAULT 0,      -- Tablet/Capsule: strips per box
        pack_size              REAL NOT NULL DEFAULT 0,      -- Syrup bottle size / sachet weight / injection volume
        pack_metric            TEXT NOT NULL DEFAULT '',     -- ml / L / g / mg / Vial / Ampoule / PFS
        created_at             TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
    );
    """,

    # -- PROCUREMENT INVENTORY (Received / Used / Left) ----------------------
    # Raw materials & packaging tracked in three distinct buckets. ``quantity_left``
    # is a STORED generated column, so the database itself always guarantees
    # Left = Received - Used (no application code can get it wrong).
    """
    CREATE TABLE IF NOT EXISTS procurement_inventory (
        item_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        material_name  TEXT NOT NULL,
        category       TEXT NOT NULL DEFAULT 'Raw Material',  -- 3 default buckets + custom categories allowed
        supplier_code  TEXT,                                 -- optional link to a Supplier party
        unit           TEXT,
        received       REAL NOT NULL DEFAULT 0,
        used           REAL NOT NULL DEFAULT 0,
        quantity_left  REAL GENERATED ALWAYS AS (received - used) STORED,
        entry_date     TEXT NOT NULL DEFAULT (date('now', 'localtime')),  -- received/entry date (editable, backdatable)
        updated_at     TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
        FOREIGN KEY (supplier_code) REFERENCES parties(party_code)
    );
    """,

    # -- BILLING: INVOICES / ESTIMATES (header) ------------------------------
    # ``sr_no`` is the auto-incrementing Serial Number (Sr. #). ``invoice_date``
    # defaults to today. ``subtotal`` = sum of line net amounts (the value of goods
    # on THIS document). ``final_net_balance`` is the presentation total that
    # optionally carries the previous balance forward.
    """
    CREATE TABLE IF NOT EXISTS invoices (
        sr_no                   INTEGER PRIMARY KEY AUTOINCREMENT,
        invoice_date            TEXT NOT NULL DEFAULT (date('now', 'localtime')),
        document_type           TEXT NOT NULL DEFAULT 'Invoice'
                                CHECK (document_type IN ('Invoice', 'Estimate')),
        party_code              TEXT NOT NULL,
        subtotal                REAL NOT NULL DEFAULT 0,
        apply_previous_balance  INTEGER NOT NULL DEFAULT 0,  -- boolean 0/1
        previous_balance        REAL NOT NULL DEFAULT 0,     -- snapshot pulled when toggle is ON
        final_net_balance       REAL NOT NULL DEFAULT 0,     -- subtotal (+ previous_balance if applied)
        amount_received         REAL NOT NULL DEFAULT 0,     -- payment collected at billing time (posts a credit)
        created_at              TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
        FOREIGN KEY (party_code) REFERENCES parties(party_code)
    );
    """,

    # -- BILLING: INVOICE LINE ITEMS ----------------------------------------
    # ``rate`` is snapshotted from products.fixed_net_trade_price at sale time so
    # historical invoices stay correct even if the product price later changes.
    """
    CREATE TABLE IF NOT EXISTS invoice_items (
        item_id       INTEGER PRIMARY KEY AUTOINCREMENT,
        sr_no         INTEGER NOT NULL,
        product_id    INTEGER NOT NULL,
        quantity      REAL NOT NULL,
        rate          REAL NOT NULL,                         -- fetched from the product's fixed price
        batch_number  TEXT,
        expiry_date   TEXT,
        net_amount    REAL NOT NULL,                         -- quantity * rate
        FOREIGN KEY (sr_no) REFERENCES invoices(sr_no) ON DELETE CASCADE,
        FOREIGN KEY (product_id) REFERENCES products(product_id)
    );
    """,

    # -- ACCOUNTS RECEIVABLE: CUSTOMER LEDGER --------------------------------
    # One row per financial event. Debit = money the party owes us (goods billed);
    # Credit = money received. Running balance is computed as SUM(debit)-SUM(credit)
    # so it can never drift out of sync with the underlying entries.
    """
    CREATE TABLE IF NOT EXISTS customer_ledger (
        entry_id      INTEGER PRIMARY KEY AUTOINCREMENT,
        party_code    TEXT NOT NULL,
        entry_date    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
        description   TEXT,
        debit         REAL NOT NULL DEFAULT 0,
        credit        REAL NOT NULL DEFAULT 0,
        payment_mode  TEXT CHECK (payment_mode IN ('Cash', 'Bank', 'Cheque')),  -- NULL for debits
        -- Richer settlement type for manual entries (Cash / Bank Transfer / Barter /
        -- Advance). Deliberately has NO CHECK constraint: payment_mode's fixed list
        -- cannot represent Barter or Advance, and SQLite cannot alter a CHECK in place.
        txn_type      TEXT,
        ref_sr_no     INTEGER,                               -- source invoice, when applicable
        created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
        FOREIGN KEY (party_code) REFERENCES parties(party_code),
        FOREIGN KEY (ref_sr_no) REFERENCES invoices(sr_no)
    );
    """,

    # -- PRODUCTION / BILL OF MATERIALS -------------------------------------
    # Standard per-unit recipe: how much of each procurement material is consumed
    # to make ONE finished unit of a product. Drives the material-explosion engine.
    # Deleting a product removes its recipe (CASCADE); materials are protected by FK.
    """
    CREATE TABLE IF NOT EXISTS product_compositions (
        composition_id             INTEGER PRIMARY KEY AUTOINCREMENT,
        parent_product_id          INTEGER NOT NULL,
        material_id                INTEGER NOT NULL,
        required_quantity_per_unit REAL NOT NULL DEFAULT 0,
        unit_cost                  REAL NOT NULL DEFAULT 0,
        created_at                 TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
        FOREIGN KEY (parent_product_id) REFERENCES products(product_id) ON DELETE CASCADE,
        FOREIGN KEY (material_id)       REFERENCES procurement_inventory(item_id)
    );
    """,

    # -- PHARMA LOT / BATCH INVENTORY (Layer 5) -----------------------------
    # Finished-goods lots. This is the authoritative sellable stock for any
    # product that has batches. Each lot carries manufacture/expiry dates and a
    # QC status. New lots default to 'Quarantine' and are NOT sellable until an
    # operator approves them. FEFO selling consumes the oldest unexpired,
    # Approved lot first.
    """
    CREATE TABLE IF NOT EXISTS product_batches (
        batch_id           INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id         INTEGER NOT NULL,
        lot_number         TEXT NOT NULL,
        manufacture_date   TEXT,
        expiry_date        TEXT,
        quantity_produced  REAL NOT NULL DEFAULT 0,
        quantity_remaining REAL NOT NULL DEFAULT 0,
        qc_status          TEXT NOT NULL DEFAULT 'Quarantine'
                           CHECK (qc_status IN ('Quarantine', 'Approved', 'Rejected')),
        source             TEXT NOT NULL DEFAULT 'Production',  -- Production / Opening / Adjustment
        created_at         TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
        FOREIGN KEY (product_id) REFERENCES products(product_id) ON DELETE CASCADE
    );
    """,

    # Which lot(s) each invoice line drew from (FEFO) -> full lot traceability
    # and recall support; reversed when an invoice is voided.
    """
    CREATE TABLE IF NOT EXISTS batch_allocations (
        allocation_id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id      INTEGER NOT NULL,
        sr_no         INTEGER NOT NULL,
        product_id    INTEGER NOT NULL,
        quantity      REAL NOT NULL,
        allocated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
        FOREIGN KEY (batch_id) REFERENCES product_batches(batch_id),
        FOREIGN KEY (sr_no) REFERENCES invoices(sr_no) ON DELETE CASCADE
    );
    """,

    # Immutable audit trail: every consequential action is logged for DRAP/GMP
    # audit readiness (create/update/delete, produce, QC change, invoice, payment).
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        log_id    INTEGER PRIMARY KEY AUTOINCREMENT,
        ts        TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
        action    TEXT NOT NULL,
        entity    TEXT,
        entity_id TEXT,
        detail    TEXT
    );
    """,

    # -- DELIVERY CHALLANS (standalone shipping module) ---------------------
    # Independent of invoicing. challan_id is the sequential auto Receipt Number;
    # challan_date is stamped live. Consignee/party are optional free text.
    """
    CREATE TABLE IF NOT EXISTS challans (
        challan_id   INTEGER PRIMARY KEY AUTOINCREMENT,
        challan_date TEXT NOT NULL DEFAULT (date('now', 'localtime')),
        party_code   TEXT,
        consignee    TEXT,
        address      TEXT,
        bilty_no     TEXT,
        packs        TEXT,
        shipper      TEXT,
        delivered_by TEXT,                                   -- transporter / person handing over
        received_by  TEXT,                                   -- consignee representative
        remarks      TEXT,
        created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
    );
    """,

    # Line items are HYBRID writable+choosable: description is FREE TEXT with no
    # CHECK/foreign key, so arbitrary strings ("foil film rolls") persist cleanly.
    """
    CREATE TABLE IF NOT EXISTS challan_items (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        challan_id     INTEGER NOT NULL,
        description    TEXT NOT NULL,
        -- Finished-goods packaging logic: Total Qty = cartons * qty_per_carton.
        -- ``quantity`` stores that computed TOTAL, so every existing reader
        -- (print view, PDF, ledger timeline) keeps working unchanged.
        cartons        REAL,
        qty_per_carton REAL,
        quantity       REAL,
        unit           TEXT,
        remarks        TEXT,
        FOREIGN KEY (challan_id) REFERENCES challans(challan_id) ON DELETE CASCADE
    );
    """,

    # -- GOODS RETURNS (Sales & Purchase Returns) ---------------------------
    # A return posts an adjusting CREDIT note to the party's ledger (reducing what
    # they owe) and, depending on the reason, may restock the goods. 'Customer
    # Return' re-enters sellable stock; 'Damaged/Quarantine' is held non-sellable;
    # 'Expired' is written off. ref_sr_no optionally links the source invoice.
    """
    CREATE TABLE IF NOT EXISTS goods_returns (
        return_id    INTEGER PRIMARY KEY AUTOINCREMENT,
        return_date  TEXT NOT NULL DEFAULT (date('now', 'localtime')),
        party_code   TEXT NOT NULL,
        ref_sr_no    INTEGER,
        reason       TEXT NOT NULL DEFAULT 'Customer Return'
                     CHECK (reason IN ('Damaged/Quarantine', 'Expired', 'Customer Return')),
        total_credit REAL NOT NULL DEFAULT 0,
        remarks      TEXT,
        created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
        FOREIGN KEY (party_code) REFERENCES parties(party_code),
        FOREIGN KEY (ref_sr_no)  REFERENCES invoices(sr_no)
    );
    """,

    """
    CREATE TABLE IF NOT EXISTS goods_return_items (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        return_id   INTEGER NOT NULL,
        product_id  INTEGER NOT NULL,
        quantity    REAL NOT NULL,
        rate        REAL NOT NULL DEFAULT 0,
        net_amount  REAL NOT NULL DEFAULT 0,
        restocked   INTEGER NOT NULL DEFAULT 0,   -- 1 = added back to sellable stock
        FOREIGN KEY (return_id)  REFERENCES goods_returns(return_id) ON DELETE CASCADE,
        FOREIGN KEY (product_id) REFERENCES products(product_id)
    );
    """,

    # Helpful indexes for the common lookups (ledger by party, items by invoice).
    "CREATE INDEX IF NOT EXISTS idx_ledger_party ON customer_ledger(party_code);",
    "CREATE INDEX IF NOT EXISTS idx_items_sr_no ON invoice_items(sr_no);",
    "CREATE INDEX IF NOT EXISTS idx_invoices_party ON invoices(party_code);",
    "CREATE INDEX IF NOT EXISTS idx_comp_parent ON product_compositions(parent_product_id);",
    "CREATE INDEX IF NOT EXISTS idx_batch_product ON product_batches(product_id, qc_status, expiry_date);",
    "CREATE INDEX IF NOT EXISTS idx_alloc_batch ON batch_allocations(batch_id);",
    "CREATE INDEX IF NOT EXISTS idx_alloc_sr ON batch_allocations(sr_no);",
    "CREATE INDEX IF NOT EXISTS idx_challan_items ON challan_items(challan_id);",
    "CREATE INDEX IF NOT EXISTS idx_returns_party ON goods_returns(party_code);",
    "CREATE INDEX IF NOT EXISTS idx_return_items ON goods_return_items(return_id);",
]


def _migrate(conn) -> None:
    """Lightweight, idempotent migrations so older database files stay compatible."""
    cur = conn.cursor()
    cols = [r[1] for r in cur.execute("PRAGMA table_info(parties)").fetchall()]
    added = False
    if "is_supplier" not in cols:
        cur.execute("ALTER TABLE parties ADD COLUMN is_supplier INTEGER NOT NULL DEFAULT 0")
        added = True
    if "is_recipient" not in cols:
        cur.execute("ALTER TABLE parties ADD COLUMN is_recipient INTEGER NOT NULL DEFAULT 1")
        added = True
    if added:  # backfill dual-role flags from the legacy party_type, one time only
        cur.execute("UPDATE parties SET is_supplier = 1, is_recipient = 0 WHERE party_type = 'Supplier'")
        cur.execute("UPDATE parties SET is_supplier = 0, is_recipient = 1 WHERE party_type = 'Recipient'")

    # New pharma product columns (DRAP reg no, dosage form, dynamic packaging).
    # Added to existing databases without touching stored data.
    pcols = [r[1] for r in cur.execute("PRAGMA table_info(products)").fetchall()]
    product_additions = [
        ("drap_reg_no", "TEXT NOT NULL DEFAULT ''"),
        ("dosage_form", "TEXT NOT NULL DEFAULT ''"),
        ("units_per_strip", "REAL NOT NULL DEFAULT 0"),
        ("strips_per_box", "REAL NOT NULL DEFAULT 0"),
        ("pack_size", "REAL NOT NULL DEFAULT 0"),
        ("pack_metric", "TEXT NOT NULL DEFAULT ''"),
    ]
    for col, decl in product_additions:
        if col not in pcols:
            cur.execute(f"ALTER TABLE products ADD COLUMN {col} {decl}")

    # invoices.amount_received (payment collected at billing time)
    icols = [r[1] for r in cur.execute("PRAGMA table_info(invoices)").fetchall()]
    if "amount_received" not in icols:
        cur.execute("ALTER TABLE invoices ADD COLUMN amount_received REAL NOT NULL DEFAULT 0")

    # procurement_inventory.entry_date (editable/backdatable received date).
    # ALTER cannot use a non-constant default, so existing rows backfill to updated_at's date.
    qcols = [r[1] for r in cur.execute("PRAGMA table_info(procurement_inventory)").fetchall()]
    if "entry_date" not in qcols:
        cur.execute("ALTER TABLE procurement_inventory ADD COLUMN entry_date TEXT")
        cur.execute("UPDATE procurement_inventory SET entry_date = substr(COALESCE(updated_at, date('now','localtime')), 1, 10) WHERE entry_date IS NULL")

    # customer_ledger.txn_type -- richer settlement type for manual entries.
    # Added as a plain column (no CHECK) so 'Barter'/'Advance' are storable; the
    # legacy payment_mode CHECK list stays untouched.
    lcols = [r[1] for r in cur.execute("PRAGMA table_info(customer_ledger)").fetchall()]
    if "txn_type" not in lcols:
        cur.execute("ALTER TABLE customer_ledger ADD COLUMN txn_type TEXT")
        # Backfill from the legacy payment mode so old rows read consistently.
        cur.execute("UPDATE customer_ledger SET txn_type = payment_mode WHERE payment_mode IS NOT NULL AND txn_type IS NULL")

    # Delivery-challan packaging + transporter fields.
    chcols = [r[1] for r in cur.execute("PRAGMA table_info(challans)").fetchall()]
    for col in ("delivered_by", "received_by"):
        if col not in chcols:
            cur.execute(f"ALTER TABLE challans ADD COLUMN {col} TEXT")

    cicols = [r[1] for r in cur.execute("PRAGMA table_info(challan_items)").fetchall()]
    for col in ("cartons", "qty_per_carton"):
        if col not in cicols:
            cur.execute(f"ALTER TABLE challan_items ADD COLUMN {col} REAL")


def init_db() -> str:
    """
    Create the database file (if missing) and all tables/indexes, then run
    idempotent migrations. Safe to call on every startup. Returns the DB path.
    """
    conn = get_connection()
    try:
        cur = conn.cursor()
        for statement in SCHEMA_STATEMENTS:
            cur.execute(statement)
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()
    return get_db_path()


if __name__ == "__main__":
    # Allow `python database.py` to (re)initialise the schema during setup.
    path = init_db()
    print(f"Database initialised at: {path}")
