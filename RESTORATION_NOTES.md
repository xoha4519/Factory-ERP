# Desktop restoration — December 8, 2026

## Offline styling

FastAPI serves `/` from `resource_path('templates/index.html')` and `/static` from `resource_path('static')`. The template loads one local Tailwind JS compiler and one **precompiled CSS fallback**, before its existing custom slate/emerald, light/dark and print CSS. No CDN is required. PyInstaller entrypoint, search path and templates/static data paths are anchored to `SPECPATH`, rather than the invocation directory.

The existing mount and compiler were present when inspected; an unstyled failure was not reproducible from this checkout. Styling previously depended entirely on runtime compilation. The new CSS fallback was verified with the compiler deliberately blocked.

Regenerate CSS after introducing utility classes:

```text
python tools/build_offline_css.py --browser /path/to/chrome
```

This uses the vendored compiler, not npm or a network service. Chrome is a developer-only build helper; it is not a new ERP runtime dependency.

## Daily backups

Startup snapshots the existing database **before migrations**, or snapshots a fresh database after initialization. SQLite's online backup API includes committed WAL data; copying just the `.db` file does not. Snapshots are integrity-checked and atomically published under `backups/biosis_backup_YYYYMMDD.db`, beside the persistent database. Repeated starts on the same day keep that day's existing snapshot. Retention keeps 15 dated backup files; unrelated files are not pruned. Keep this application folder writable and copy backups off the machine periodically.

## Deletion integrity

- Invoice/estimate void is a `BEGIN IMMEDIATE` transaction. A linked Goods Return must be deleted first. FEFO lot allocations are restored exactly; legacy non-batch stock is restored where applicable. Only the source invoice's billing debit and at-billing receipt are removed. Later standalone payments remain; other old invoice references are detached, not erased. Children/allocations are hard-deleted, `INVOICE_VOID` is audited, and the recalculated party balance is returned.
- Return deletion refuses an allocated/consumed return lot and refuses to drive legacy stock below zero. All stock, credit and child changes roll back on failure.
- Standalone ledger entries remain deletable; invoice/return-owned rows require deleting their source document.
- Timeline includes non-posting estimates and exposes invoice, estimate, return, challan and manual deletion actions. The drilldown also offers confirmed Delete/Void actions. Deletion refreshes ledger, billing balance/totals, product state, Dashboard and recent returns, and invalidates stale previews.

Existing SQLite names remain `customer_ledger` and `goods_returns.ref_sr_no`. No replacement `ledger_entries` table, database reset, or destructive migration was introduced. All 62 prior routes remain.

## Verification

```text
python -m py_compile *.py Biosis_ERP.spec
python tools/check_frontend.py
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests -v
```

Seven isolated regression tests cover online/WAL backup, retention/idempotence, served assets, FEFO restoration, standalone-payment preservation, linked-return rejection, sold-return rejection, estimate/challan/manual deletion, and rollback after an injected audit failure.

Additional real Chromium checks exercised application boot, light/dark computed styles, offline CSS with Tailwind JS blocked, invoice/estimate row buttons, invoice-modal Void, and a real invoice deletion with UI balance refresh. No JavaScript runtime exceptions were observed. Testing used only temporary SQLite databases.

The Windows native PyWebView window and Windows `.exe` build were not run in this Linux environment. Rebuild with `build_app.bat` on Windows to distribute the repair.
