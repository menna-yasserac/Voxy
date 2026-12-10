"""Excel export and ~/VOXY_Business/ directory management for VOXY Business Mode.

Uses SQLite (SalesDatabase) as the single source of truth and generates/updates:
- ~/VOXY_Business/Sales/Sales.xlsx
- ~/VOXY_Business/Sales/Sales_YYYY-MM-DD.xlsx
- ~/VOXY_Business/Product_Catalog/Product_Catalog.xlsx
- ~/VOXY_Business/Reports/Daily_Report_YYYY-MM-DD.html
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

from sales_database import SalesDatabase


def default_business_dir() -> Path:
    """Return ~/VOXY_Business (or VOXY_BUSINESS_DIR if set)."""
    override = os.environ.get("VOXY_BUSINESS_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / "VOXY_Business"


def ensure_business_dirs(base_dir: Optional[str | Path] = None) -> Dict[str, Path]:
    """Create and return the VOXY_Business directory structure."""
    root = Path(base_dir) if base_dir is not None else default_business_dir()
    sales_dir = root / "Sales"
    reports_dir = root / "Reports"
    catalog_dir = root / "Product_Catalog"
    for d in (root, sales_dir, reports_dir, catalog_dir):
        d.mkdir(parents=True, exist_ok=True)
    return {
        "root": root,
        "sales": sales_dir,
        "reports": reports_dir,
        "catalog": catalog_dir,
    }


def _split_date_time(iso_ts: str) -> tuple[str, str]:
    s = str(iso_ts or "")
    if "T" in s:
        d, t = s.split("T", 1)
        return d[:10], t[:8]
    if " " in s:
        d, t = s.split(" ", 1)
        return d[:10], t[:8]
    return s[:10], ""


def _col_letter(idx: int) -> str:
    """Convert 1-based column index to Excel column letter (e.g. 1 -> A, 27 -> AA)."""
    letters = []
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def _write_xlsx_stdlib(target_path: Path, sheets: List[Tuple[str, List[List[Any]]]]) -> None:
    """Write a multi-sheet .xlsx workbook using only the Python standard library."""
    import zipfile
    from xml.sax.saxutils import escape

    target_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as zf:
        sheet_overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            f"{sheet_overrides}"
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        wb_sheets = "".join(
            f'<sheet name="{escape(title[:31])}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (title, _) in enumerate(sheets, start=1)
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{wb_sheets}</sheets>"
            "</workbook>",
        )
        wb_rels = "".join(
            f'<Relationship Id="rId{i}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{wb_rels}"
            "</Relationships>",
        )
        for i, (_, rows) in enumerate(sheets, start=1):
            row_xml_parts = []
            for r_idx, row in enumerate(rows, start=1):
                cells_xml = []
                for c_idx, val in enumerate(row, start=1):
                    ref = f"{_col_letter(c_idx)}{r_idx}"
                    if val is None or val == "":
                        continue
                    if isinstance(val, bool):
                        cells_xml.append(f'<c r="{ref}" t="b"><v>{1 if val else 0}</v></c>')
                    elif isinstance(val, (int, float)):
                        cells_xml.append(f'<c r="{ref}"><v>{val}</v></c>')
                    else:
                        cells_xml.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>')
                row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')
            zf.writestr(
                f"xl/worksheets/sheet{i}.xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
                "</worksheet>",
            )


def _save_sheets(target_path: Path, sheets: List[Tuple[str, List[List[Any]]]]) -> None:
    """Save worksheets using openpyxl when available, falling back to stdlib XLSX."""
    try:
        import openpyxl
        wb = openpyxl.Workbook()
        first_title, first_rows = sheets[0]
        ws = wb.active
        ws.title = first_title
        for row in first_rows:
            ws.append(row)
        for title, rows in sheets[1:]:
            ws_extra = wb.create_sheet(title)
            for row in rows:
                ws_extra.append(row)
        wb.save(str(target_path))
    except (ImportError, AttributeError):
        _write_xlsx_stdlib(target_path, sheets)


def _write_sales_workbook(
    target_path: Path,
    transactions: List[Dict[str, Any]],
    customers: List[Dict[str, Any]],
    products: List[Dict[str, Any]],
) -> None:
    tx_rows: List[List[Any]] = [[
        "Transaction ID",
        "Session ID",
        "Date",
        "Time",
        "Customer ID",
        "Customer Name",
        "Total Amount",
        "Currency",
    ]]
    seen_tx_ids = set()
    for tx in transactions:
        tx_id = tx["transaction_id"]
        if tx_id in seen_tx_ids:
            continue
        seen_tx_ids.add(tx_id)
        d_str, t_str = _split_date_time(tx.get("transaction_date", ""))
        tx_rows.append([
            tx_id,
            tx.get("session_id"),
            d_str,
            t_str,
            tx.get("customer_id") or "",
            tx.get("customer_name") or "",
            float(tx.get("total_amount", 0.0)),
            tx.get("currency", "EGP"),
        ])

    # B. Sales Details
    detail_rows: List[List[Any]] = [[
        "Transaction ID",
        "Product ID",
        "Product Name",
        "Quantity",
        "Unit",
        "Unit Price at Transaction Time",
        "Line Total",
    ]]
    for tx in transactions:
        tx_id = tx["transaction_id"]
        for item in tx.get("items", []):
            detail_rows.append([
                tx_id,
                item.get("product_id") or "",
                item.get("product_name") or "",
                float(item.get("quantity", 0.0)),
                item.get("unit") or "unit",
                float(item.get("unit_price", 0.0)),
                float(item.get("line_total", 0.0)),
            ])

    # C. Customers
    cust_rows: List[List[Any]] = [[
        "Customer ID",
        "Customer Name",
        "Total Transactions",
        "Total Purchases",
        "First Purchase Date",
        "Last Purchase Date",
    ]]
    for c in customers:
        cust_rows.append([
            c.get("customer_id") or "",
            c.get("customer_name") or "",
            int(c.get("total_transactions", 0)),
            float(c.get("total_purchases", 0.0)),
            c.get("first_purchase_date") or "",
            c.get("last_purchase_date") or "",
        ])

    # D. Product Catalog
    cat_rows: List[List[Any]] = [[
        "Product ID",
        "Product Name",
        "Unit",
        "Current Price",
        "Last Updated",
    ]]
    for p in products:
        cat_rows.append([
            p.get("product_id") or "",
            p.get("english_name") or p.get("arabic_name") or "",
            p.get("unit") or "kg",
            float(p.get("current_price", 0.0)),
            p.get("updated_at") or "",
        ])

    _save_sheets(
        target_path,
        [
            ("Transactions", tx_rows),
            ("Sales Details", detail_rows),
            ("Customers", cust_rows),
            ("Product Catalog", cat_rows),
        ],
    )


def _write_catalog_workbook(target_path: Path, products: List[Dict[str, Any]]) -> None:
    cat_rows: List[List[Any]] = [[
        "Product ID",
        "Arabic Name",
        "English Name",
        "Aliases",
        "Unit",
        "Current Price",
        "Is Demo Price",
        "Created Date",
        "Last Updated",
    ]]
    for p in products:
        cat_rows.append([
            p.get("product_id") or "",
            p.get("arabic_name") or "",
            p.get("english_name") or "",
            ", ".join(p.get("aliases") or []),
            p.get("unit") or "kg",
            float(p.get("current_price", 0.0)),
            "Yes" if p.get("is_demo_price") else "No",
            p.get("created_at") or "",
            p.get("updated_at") or "",
        ])
    _save_sheets(target_path, [("Product Catalog", cat_rows)])


def export_all_sales_files(
    db: SalesDatabase,
    target_date: Optional[str] = None,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Export Sales.xlsx, Sales_YYYY-MM-DD.xlsx, and Product_Catalog.xlsx from SQLite.

    Never modifies SQLite. Returns {"success": True, "paths": {...}} or
    {"success": False, "error": "..."}.
    """
    try:
        dirs = ensure_business_dirs(base_dir)
        day_str = target_date or date.today().isoformat()

        all_tx = db.get_all_transactions()
        day_tx = db.get_transactions_for_date(target_date=day_str)
        customers = db.get_customers_summary()
        products = db.list_products()

        sales_xlsx = dirs["sales"] / "Sales.xlsx"
        daily_xlsx = dirs["sales"] / f"Sales_{day_str}.xlsx"
        catalog_xlsx = dirs["catalog"] / "Product_Catalog.xlsx"

        _write_sales_workbook(sales_xlsx, all_tx, customers, products)
        _write_sales_workbook(daily_xlsx, day_tx, customers, products)
        _write_catalog_workbook(catalog_xlsx, products)

        return {
            "success": True,
            "paths": {
                "root": str(dirs["root"]),
                "sales_xlsx": str(sales_xlsx),
                "daily_xlsx": str(daily_xlsx),
                "catalog_xlsx": str(catalog_xlsx),
                "reports_dir": str(dirs["reports"]),
            },
        }
    except Exception as exc:
        return {
            "success": False,
            "error": str(exc),
        }
