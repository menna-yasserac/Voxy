"""Sales report calculation, CSV/XLSX dataset analysis, and HTML dashboard generation.

All dataset reads are strictly read-only. Generated HTML dashboards include a
visible Close Report button and never modify or delete source datasets or the
sales SQLite database.
"""

from __future__ import annotations

import calendar
import csv
import html
import os
import re
import shutil
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


def default_report_dir() -> Path:
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
    out = base / "voxy" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    return out


def default_accessible_report_dir() -> Path:
    out = Path.home() / "Downloads" / "VOXY_Reports"
    out.mkdir(parents=True, exist_ok=True)
    return out


def copy_report_to_accessible_dir(
    report_path: Path,
    accessible_dir: Optional[Path] = None,
) -> Path:
    """Copy a generated HTML report to a user-accessible directory."""
    src = Path(report_path)
    dest_dir = Path(accessible_dir) if accessible_dir else default_accessible_report_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if src.resolve() != dest.resolve():
        shutil.copy2(src, dest)
    return dest


# ---------------------------------------------------------------------------
# Read-only CSV / XLSX readers
# ---------------------------------------------------------------------------

def _read_csv_rows(path: Path) -> Tuple[List[str], List[Dict[str, str]]]:
    for encoding in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
        try:
            with path.open("r", encoding=encoding, newline="") as fh:
                sample = fh.read(4096)
                fh.seek(0)
                try:
                    dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
                except csv.Error:
                    dialect = csv.excel
                reader = csv.DictReader(fh, dialect=dialect)
                headers = [str(h).strip() for h in (reader.fieldnames or []) if h is not None]
                rows = []
                for row in reader:
                    clean_row = {
                        str(k).strip(): ("" if v is None else str(v).strip())
                        for k, v in row.items()
                        if k is not None
                    }
                    if any(clean_row.values()):
                        rows.append(clean_row)
                return headers, rows
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Could not decode CSV file: {path.name}")


def _col_letters_to_index(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _read_xlsx_stdlib(path: Path) -> Tuple[List[str], List[Dict[str, str]]]:
    """Minimal read-only XLSX parser using stdlib zipfile + ElementTree."""
    with zipfile.ZipFile(path, "r") as zf:
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    parts = [
                        t.text or ""
                        for t in si.iter()
                        if t.tag.endswith("}t") or t.tag == "t"
                    ]
                    shared_strings.append("".join(parts))

        sheet_names = sorted(
            name for name in zf.namelist()
            if re.match(r"^xl/worksheets/sheet\d+\.xml$", name)
        )
        if not sheet_names:
            raise ValueError("No worksheets found in Excel file.")

        ws_root = ET.fromstring(zf.read(sheet_names[0]))
        grid: List[List[str]] = []
        for row_el in ws_root.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            row_cells: Dict[int, str] = {}
            max_col = -1
            for cell in row_el:
                if not (cell.tag.endswith("}c") or cell.tag == "c"):
                    continue
                ref = cell.attrib.get("r", "")
                col_idx = _col_letters_to_index(ref) if ref else (max_col + 1)
                max_col = max(max_col, col_idx)
                ctype = cell.attrib.get("t", "")
                val = ""
                if ctype == "inlineStr":
                    val = "".join(
                        t.text or ""
                        for t in cell.iter()
                        if t.tag.endswith("}t") or t.tag == "t"
                    )
                else:
                    v_el = next(
                        (ch for ch in cell if ch.tag.endswith("}v") or ch.tag == "v"),
                        None,
                    )
                    if v_el is not None and v_el.text is not None:
                        raw_v = v_el.text
                        if ctype == "s":
                            try:
                                val = shared_strings[int(raw_v)]
                            except (ValueError, IndexError):
                                val = raw_v
                        else:
                            val = raw_v
                row_cells[col_idx] = val.strip()

            if row_cells and any(row_cells.values()):
                row_list = [row_cells.get(i, "") for i in range(max_col + 1)]
                grid.append(row_list)

        if not grid:
            return [], []

        headers = [h.strip() for h in grid[0]]
        rows: List[Dict[str, str]] = []
        for raw_row in grid[1:]:
            row_dict = {}
            for i, h in enumerate(headers):
                if h:
                    row_dict[h] = raw_row[i] if i < len(raw_row) else ""
            if any(row_dict.values()):
                rows.append(row_dict)
        return [h for h in headers if h], rows


def read_sales_dataset(file_path: Path) -> Tuple[List[str], List[Dict[str, str]]]:
    """Read a CSV or XLSX dataset without modifying it."""
    suffix = file_path.suffix.lower()
    if suffix == ".csv":
        return _read_csv_rows(file_path)
    if suffix == ".xlsx":
        try:
            import openpyxl  # type: ignore

            wb = openpyxl.load_workbook(str(file_path), read_only=True, data_only=True)
            ws = wb.active
            all_rows = list(ws.iter_rows(values_only=True))
            wb.close()
            if not all_rows:
                return [], []
            headers = [str(h).strip() if h is not None else "" for h in all_rows[0]]
            rows = []
            for r in all_rows[1:]:
                row_dict = {
                    headers[i]: ("" if r[i] is None else str(r[i]).strip())
                    for i in range(len(headers))
                    if headers[i]
                }
                if any(row_dict.values()):
                    rows.append(row_dict)
            return [h for h in headers if h], rows
        except (ImportError, AttributeError):
            return _read_xlsx_stdlib(file_path)
    raise ValueError(f"Unsupported file format: {suffix}. Only .csv and .xlsx are supported.")


# ---------------------------------------------------------------------------
# Column detection & numeric helpers
# ---------------------------------------------------------------------------

_COLUMN_SYNONYMS: Dict[str, Tuple[str, ...]] = {
    "product": (
        "product_name", "product", "item_name", "item", "sku", "goods",
        "description", "المنتج", "اسم المنتج", "الصنف", "السلعة",
    ),
    "quantity": (
        "quantity", "qty", "units", "count", "amount_sold", "الكمية", "العدد",
    ),
    "unit_price": (
        "unit_price", "price", "rate", "cost_per_unit", "السعر", "سعر الوحدة",
    ),
    "total": (
        "total_amount", "line_total", "total", "revenue", "sales", "amount",
        "subtotal", "الاجمالي", "الإجمالي", "المجموع", "المبلغ",
    ),
    "date": (
        "transaction_date", "order_date", "sale_date", "date", "created_at",
        "timestamp", "day", "التاريخ", "تاريخ",
    ),
    "customer": (
        "customer_name", "customer", "client", "buyer", "customer_id",
        "العميل", "اسم العميل", "الزبون",
    ),
    "transaction_id": (
        "transaction_id", "order_id", "invoice_id", "receipt_id", "invoice",
        "رقم الفاتورة", "رقم العملية",
    ),
}


def _norm_col(name: str) -> str:
    return re.sub(r"[\s\-_]+", "_", name.strip().casefold()).strip("_")


def detect_sales_columns(headers: List[str]) -> Dict[str, Optional[str]]:
    """Map semantic sales fields to actual column names in the dataset."""
    mapping: Dict[str, Optional[str]] = {k: None for k in _COLUMN_SYNONYMS}
    norm_to_orig = {_norm_col(h): h for h in headers}

    # Exact normalized match first
    for role, synonyms in _COLUMN_SYNONYMS.items():
        for syn in synonyms:
            ns = _norm_col(syn)
            if ns in norm_to_orig:
                mapping[role] = norm_to_orig[ns]
                break

    # Substring fallback for unmapped roles
    used = {v for v in mapping.values() if v is not None}
    for role, synonyms in _COLUMN_SYNONYMS.items():
        if mapping[role] is not None:
            continue
        for h in headers:
            if h in used:
                continue
            nh = _norm_col(h)
            if any(_norm_col(syn) in nh for syn in synonyms):
                mapping[role] = h
                used.add(h)
                break

    return mapping


def _parse_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    # Strip common currency symbols/words and thousand commas
    s = re.sub(r"(?i)\b(egp|usd|eur|sar|جنيه|ج\.م)\b", "", s)
    s = s.replace(",", "").replace("$", "").replace("€", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _extract_date_key(value: str) -> Optional[str]:
    s = str(value or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    for fmt in ("%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s[:10], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# Metrics Computation
# ---------------------------------------------------------------------------

def compute_daily_metrics(
    transactions: List[Dict[str, Any]],
    currency: str = "EGP",
    report_date: Optional[str] = None,
    session_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute summary statistics and breakdowns from SQLite transactions."""
    total_revenue = 0.0
    total_items_sold = 0.0
    product_stats: Dict[str, Dict[str, float]] = defaultdict(lambda: {"qty": 0.0, "revenue": 0.0})
    customer_stats: Dict[str, Dict[str, float]] = defaultdict(lambda: {"tx_count": 0.0, "revenue": 0.0})
    distinct_customers = set()

    for tx in transactions:
        tx_total = float(tx.get("total_amount", 0.0))
        total_revenue += tx_total
        cust_name = str(tx.get("customer_name") or "Walk-in Customer").strip() or "Walk-in Customer"
        cust_key = str(tx.get("customer_id") or cust_name)
        distinct_customers.add(cust_key)
        customer_stats[cust_name]["tx_count"] += 1
        customer_stats[cust_name]["revenue"] += tx_total

        for item in tx.get("items", []):
            pname = str(item.get("product_name", "Unknown"))
            qty = float(item.get("quantity", 0.0))
            line_total = float(item.get("line_total", 0.0))
            total_items_sold += qty
            product_stats[pname]["qty"] += qty
            product_stats[pname]["revenue"] += line_total

    num_transactions = len(transactions)
    avg_tx = round(total_revenue / num_transactions, 2) if num_transactions else 0.0

    breakdown = sorted(
        [
            {
                "product_name": name,
                "quantity": round(vals["qty"], 2),
                "revenue": round(vals["revenue"], 2),
            }
            for name, vals in product_stats.items()
        ],
        key=lambda x: (-x["revenue"], -x["quantity"], x["product_name"]),
    )

    customer_breakdown = sorted(
        [
            {
                "customer_name": name,
                "transactions": int(vals["tx_count"]),
                "revenue": round(vals["revenue"], 2),
            }
            for name, vals in customer_stats.items()
        ],
        key=lambda x: (-x["revenue"], -x["transactions"], x["customer_name"]),
    )

    best_selling = sorted(
        breakdown,
        key=lambda x: (-x["quantity"], -x["revenue"], x["product_name"]),
    )[:5]

    resolved_date = report_date or datetime.now().strftime("%Y-%m-%d")

    return {
        "mode": "daily",
        "currency": currency,
        "report_date": resolved_date,
        "session_info": session_info or {},
        "total_revenue": round(total_revenue, 2),
        "total_customers": len(distinct_customers),
        "num_transactions": num_transactions,
        "total_items_sold": round(total_items_sold, 2),
        "avg_transaction_value": avg_tx,
        "best_selling": best_selling,
        "product_breakdown": breakdown,
        "customer_breakdown": customer_breakdown,
        "transactions": transactions,
        "trends": [],
    }


def analyze_sales_file(file_path: Path) -> Dict[str, Any]:
    """Analyze a CSV or XLSX sales file read-only and return structured metrics."""
    headers, rows = read_sales_dataset(file_path)
    if not headers or not rows:
        return {
            "success": False,
            "needs_clarification": True,
            "message": f"The file '{file_path.name}' appears to be empty or has no data rows.",
        }

    cols = detect_sales_columns(headers)
    has_total = cols["total"] is not None
    has_qty_price = cols["quantity"] is not None and cols["unit_price"] is not None

    if not has_total and not has_qty_price:
        return {
            "success": False,
            "needs_clarification": True,
            "detected_columns": headers,
            "column_mapping": cols,
            "message": (
                f"I could not identify revenue or price/quantity columns in '{file_path.name}'. "
                f"Detected columns: {', '.join(headers)}. Please clarify which columns represent "
                "product, quantity, price, or total."
            ),
        }

    total_revenue = 0.0
    total_qty = 0.0
    valid_rows = 0
    tx_ids = set()
    product_stats: Dict[str, Dict[str, float]] = defaultdict(lambda: {"qty": 0.0, "revenue": 0.0})
    date_totals: Dict[str, float] = defaultdict(float)

    for idx, row in enumerate(rows, start=1):
        qty = _parse_float(row.get(cols["quantity"])) if cols["quantity"] else None
        price = _parse_float(row.get(cols["unit_price"])) if cols["unit_price"] else None
        row_total = _parse_float(row.get(cols["total"])) if cols["total"] else None

        if row_total is None and qty is not None and price is not None:
            row_total = round(qty * price, 2)

        if row_total is None:
            continue

        valid_rows += 1
        total_revenue += row_total
        if qty is not None:
            total_qty += qty

        if cols["transaction_id"] and row.get(cols["transaction_id"]):
            tx_ids.add(row[cols["transaction_id"]])
        else:
            tx_ids.add(str(idx))

        if cols["product"]:
            pname = row.get(cols["product"]) or "Unknown"
            product_stats[pname]["revenue"] += row_total
            if qty is not None:
                product_stats[pname]["qty"] += qty
            else:
                product_stats[pname]["qty"] += 1.0

        if cols["date"]:
            dkey = _extract_date_key(row.get(cols["date"], ""))
            if dkey:
                date_totals[dkey] += row_total

    if valid_rows == 0:
        return {
            "success": False,
            "needs_clarification": True,
            "detected_columns": headers,
            "message": (
                f"No numeric sales values could be parsed from '{file_path.name}'. "
                f"Detected columns: {', '.join(headers)}."
            ),
        }

    num_tx = len(tx_ids)
    avg_tx = round(total_revenue / num_tx, 2) if num_tx else 0.0

    breakdown = sorted(
        [
            {
                "product_name": name,
                "quantity": round(vals["qty"], 2),
                "revenue": round(vals["revenue"], 2),
            }
            for name, vals in product_stats.items()
        ],
        key=lambda x: (-x["revenue"], -x["quantity"], x["product_name"]),
    )

    best_selling = (
        sorted(
            breakdown,
            key=lambda x: (-x["quantity"], -x["revenue"], x["product_name"]),
        )[:5]
        if cols["product"]
        else []
    )

    trends = [
        {"date": d, "revenue": round(rev, 2)}
        for d, rev in sorted(date_totals.items())
    ]

    return {
        "success": True,
        "mode": "file",
        "file_name": file_path.name,
        "file_path": str(file_path),
        "currency": "",
        "detected_columns": headers,
        "column_mapping": cols,
        "total_revenue": round(total_revenue, 2),
        "num_transactions": num_tx,
        "total_items_sold": round(total_qty, 2) if cols["quantity"] else None,
        "avg_transaction_value": avg_tx,
        "best_selling": best_selling,
        "product_breakdown": breakdown if cols["product"] else [],
        "trends": trends,
        "transactions": [],
    }


# ---------------------------------------------------------------------------
# HTML Dashboard Generation
# ---------------------------------------------------------------------------

def _fmt_num(val: Optional[float], suffix: str = "") -> str:
    if val is None:
        return "N/A"
    if float(val).is_integer():
        txt = f"{int(val):,}"
    else:
        txt = f"{val:,.2f}"
    return f"{txt} {suffix}".strip()


def _svg_bar_chart(
    items: List[Dict[str, Any]],
    label_key: str,
    value_key: str,
    title: str,
    currency: str = "",
    empty_message: str = "Insufficient data to display this chart.",
) -> str:
    if not items:
        return (
            f'<section class="card"><h2>{html.escape(title)}</h2>'
            f'<div class="empty-state">{html.escape(empty_message)}</div></section>'
        )
    top = items[:10]
    max_val = max((float(it[value_key]) for it in top), default=1.0) or 1.0
    rows_html = []
    for it in top:
        label = html.escape(str(it[label_key]))
        val = float(it[value_key])
        pct = max(2, int(round((val / max_val) * 100)))
        val_str = _fmt_num(val, currency)
        rows_html.append(
            f'<div class="bar-row">'
            f'<span class="bar-label" title="{label}">{label}</span>'
            f'<div class="bar-track"><div class="bar-fill" style="width:{pct}%"></div></div>'
            f'<span class="bar-val">{html.escape(val_str)}</span>'
            f"</div>"
        )
    return f'<section class="card"><h2>{html.escape(title)}</h2>{"".join(rows_html)}</section>'


def _svg_donut_chart(
    items: List[Dict[str, Any]],
    label_key: str,
    value_key: str,
    title: str,
    currency: str = "",
    empty_message: str = "No product sales data available yet.",
) -> str:
    positive = [x for x in items if float(x.get(value_key, 0.0)) > 0]
    if not positive:
        return (
            f'<section class="card"><h2>{html.escape(title)}</h2>'
            f'<div class="empty-state">{html.escape(empty_message)}</div></section>'
        )
    palette = [
        "#38bdf8", "#818cf8", "#34d399", "#fbbf24",
        "#f472b6", "#fb7185", "#a78bfa", "#2dd4bf",
    ]
    total = sum(float(x.get(value_key, 0.0)) for x in positive) or 1.0
    radius = 54
    circumference = 2 * 3.141592653589793 * radius
    offset = 0.0
    circles = []
    legend_rows = []
    for idx, item in enumerate(positive[:8]):
        val = float(item.get(value_key, 0.0))
        frac = val / total
        seg = frac * circumference
        color = palette[idx % len(palette)]
        circles.append(
            f'<circle cx="70" cy="70" r="{radius}" fill="transparent" '
            f'stroke="{color}" stroke-width="20" '
            f'stroke-dasharray="{seg:.2f} {circumference:.2f}" '
            f'stroke-dashoffset="{-offset:.2f}" />'
        )
        offset += seg
        label = html.escape(str(item.get(label_key, "")))
        legend_rows.append(
            f'<div class="legend-item">'
            f'<span class="legend-dot" style="background:{color}"></span>'
            f'<span class="legend-label">{label}</span>'
            f'<span class="legend-val">{frac * 100:.1f}% ({html.escape(_fmt_num(val, currency))})</span>'
            f'</div>'
        )

    svg = (
        f'<svg viewBox="0 0 140 140" class="donut-svg" role="img" aria-label="{html.escape(title)}">'
        f'<g transform="rotate(-90 70 70)">{"".join(circles)}</g>'
        f'<text x="70" y="74" text-anchor="middle" class="donut-center">{len(positive)} items</text>'
        f'</svg>'
    )
    return (
        f'<section class="card"><h2>{html.escape(title)}</h2>'
        f'<div class="donut-wrap">{svg}<div class="donut-legend">{"".join(legend_rows)}</div></div>'
        f'</section>'
    )


def render_dashboard_html(metrics: Dict[str, Any], title: Optional[str] = None) -> str:
    """Render a clean, self-contained HTML dashboard with a Close Report button."""
    currency = metrics.get("currency", "")
    is_daily = metrics.get("mode") == "daily"
    page_title = title or (
        "Daily Sales Report"
        if is_daily
        else f"VOXY Sales Analysis — {metrics.get('file_name', 'Dataset')}"
    )
    report_date = metrics.get("report_date") or datetime.now().strftime("%Y-%m-%d")
    session_info = metrics.get("session_info") or {}
    session_badge = ""
    if session_info:
        sid = session_info.get("session_id")
        started = session_info.get("started_at")
        parts = []
        if sid is not None:
            parts.append(f"Session #{sid}")
        if started:
            parts.append(f"Started {started}")
        if parts:
            session_badge = f'<span class="badge">{" • ".join(html.escape(str(p)) for p in parts)}</span>'

    total_customers = metrics.get("total_customers")
    if total_customers is None and metrics.get("transactions"):
        total_customers = len({
            str(tx.get("customer_id") or tx.get("customer_name") or "Walk-in")
            for tx in metrics.get("transactions", [])
        })

    kpis = [
        ("Total Revenue", _fmt_num(metrics.get("total_revenue"), currency)),
        ("Total Customers", _fmt_num(total_customers) if total_customers is not None else "N/A"),
        ("Total Transactions", _fmt_num(metrics.get("num_transactions"))),
        (
            "Total Items Sold",
            _fmt_num(metrics.get("total_items_sold"))
            if metrics.get("total_items_sold") is not None
            else "N/A",
        ),
        ("Average Transaction Value", _fmt_num(metrics.get("avg_transaction_value"), currency)),
    ]
    kpi_html = "".join(
        f'<div class="kpi"><div class="kpi-label">{html.escape(lbl)}</div>'
        f'<div class="kpi-val">{html.escape(val)}</div></div>'
        for lbl, val in kpis
    )

    best_html = ""
    if metrics.get("best_selling"):
        rows = "".join(
            f"<tr><td>{html.escape(str(p['product_name']))}</td>"
            f"<td>{_fmt_num(p['quantity'])}</td>"
            f"<td>{_fmt_num(p['revenue'], currency)}</td></tr>"
            for p in metrics["best_selling"]
        )
        best_html = (
            '<section class="card"><h2>Best-Selling Products</h2>'
            "<table><thead><tr><th>Product</th><th>Qty Sold</th><th>Revenue</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></section>"
        )

    breakdown_chart = _svg_bar_chart(
        metrics.get("product_breakdown", []),
        "product_name",
        "revenue",
        "Revenue by Product",
        currency=currency,
        empty_message="No product revenue data recorded yet.",
    )

    distribution_chart = _svg_donut_chart(
        metrics.get("product_breakdown", []),
        "product_name",
        "revenue",
        "Product Sales Distribution",
        currency=currency,
        empty_message="No product distribution data available yet.",
    )

    customer_chart = _svg_bar_chart(
        metrics.get("customer_breakdown", []),
        "customer_name",
        "revenue",
        "Sales by Customer",
        currency=currency,
        empty_message="Insufficient customer data to display this chart.",
    )

    trends_chart = ""
    if metrics.get("trends"):
        trends_chart = _svg_bar_chart(
            metrics.get("trends", []),
            "date",
            "revenue",
            "Sales Trends Over Time",
            currency=currency,
        )

    tx_html = ""
    if metrics.get("transactions"):
        tx_rows = []
        for tx in metrics["transactions"]:
            items = tx.get("items", [])
            products_col = ", ".join(str(it.get("product_name", "")) for it in items) or "-"
            qty_col = ", ".join(
                f"{_fmt_num(it.get('quantity'))} {it.get('unit', '')}".strip()
                for it in items
            ) or "-"
            price_col = ", ".join(
                _fmt_num(it.get("unit_price"), currency)
                for it in items
            ) or "-"
            tx_rows.append(
                f"<tr>"
                f"<td>{html.escape(str(tx.get('customer_name', '')))}</td>"
                f"<td>{html.escape(products_col)}</td>"
                f"<td>{html.escape(qty_col)}</td>"
                f"<td>{html.escape(price_col)}</td>"
                f"<td>{_fmt_num(tx.get('total_amount'), currency)}</td>"
                f"</tr>"
            )
        tx_html = (
            '<section class="card"><h2>Sales Details</h2>'
            '<div class="table-wrap">'
            "<table><thead><tr><th>Customer Name</th><th>Products</th><th>Quantities</th>"
            "<th>Unit Prices</th><th>Transaction Total</th></tr></thead>"
            f"<tbody>{''.join(tx_rows)}</tbody></table></div></section>"
        )
    else:
        tx_html = (
            '<section class="card"><h2>Sales Details</h2>'
            '<div class="empty-state">No transactions recorded for this period.</div></section>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html.escape(page_title)}</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --text: #f8fafc; --muted: #94a3b8;
    --accent: #38bdf8; --border: #334155; --danger: #ef4444;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 24px; font-family: system-ui, -apple-system, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.5;
  }}
  .container {{ max-width: 1040px; margin: 0 auto; }}
  header {{
    display: flex; justify-content: space-between; align-items: center;
    gap: 16px; margin-bottom: 24px; flex-wrap: wrap;
  }}
  h1 {{ margin: 0; font-size: 1.6rem; }}
  .subtitle {{ color: var(--muted); font-size: 0.9rem; margin-top: 4px; }}
  .close-btn {{
    background: var(--danger); color: #fff; border: none; border-radius: 8px;
    padding: 10px 18px; font-size: 0.95rem; font-weight: 600; cursor: pointer;
  }}
  .close-btn:hover {{ opacity: 0.9; }}
  .kpis {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 14px; margin-bottom: 20px;
  }}
  .kpi, .card {{
    background: var(--card); border: 1px solid var(--border);
    border-radius: 12px; padding: 16px; margin-bottom: 18px;
  }}
  .kpi {{ margin-bottom: 0; }}
  .kpi-label {{ color: var(--muted); font-size: 0.85rem; }}
  .kpi-val {{ font-size: 1.5rem; font-weight: 700; margin-top: 6px; color: var(--accent); }}
  h2 {{ margin: 0 0 12px 0; font-size: 1.1rem; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.92rem; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }}
  th {{ color: var(--muted); font-weight: 600; }}
  .bar-row {{
    display: grid; grid-template-columns: 160px 1fr 90px; align-items: center;
    gap: 10px; margin-bottom: 8px; font-size: 0.9rem;
  }}
  .bar-label {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .bar-track {{ background: #0f172a; border-radius: 6px; height: 14px; overflow: hidden; }}
  .bar-fill {{ background: var(--accent); height: 100%; border-radius: 6px; }}
  .bar-val {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .empty-state {{
    color: var(--muted); font-size: 0.92rem; padding: 14px 0; text-align: center;
  }}
  .charts-grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
    gap: 18px; margin-bottom: 18px;
  }}
  .charts-grid .card {{ margin-bottom: 0; }}
  .donut-wrap {{
    display: flex; align-items: center; gap: 18px; flex-wrap: wrap;
  }}
  .donut-svg {{ width: 150px; height: 150px; flex-shrink: 0; }}
  .donut-center {{ fill: var(--text); font-size: 13px; font-weight: 600; }}
  .donut-legend {{ flex: 1; min-width: 180px; display: flex; flex-direction: column; gap: 6px; }}
  .legend-item {{ display: flex; align-items: center; gap: 8px; font-size: 0.85rem; }}
  .legend-dot {{ width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0; }}
  .legend-label {{ flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .legend-val {{ color: var(--muted); font-variant-numeric: tabular-nums; }}
  .badge {{
    display: inline-block; background: rgba(56, 189, 248, 0.14); color: var(--accent);
    border: 1px solid rgba(56, 189, 248, 0.35); border-radius: 999px;
    padding: 2px 10px; font-size: 0.8rem; margin-left: 8px;
  }}
  .table-wrap {{ overflow-x: auto; }}
  .closed-banner {{
    display: none; background: var(--card); border: 1px solid var(--border);
    border-radius: 12px; padding: 32px; text-align: center; margin-top: 40px;
  }}
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>{html.escape(page_title)}</h1>
      <div class="subtitle">Report Date: {html.escape(str(report_date))} • Generated {html.escape(datetime.now().strftime("%Y-%m-%d %H:%M"))}{session_badge}</div>
    </div>
    <button id="close-report-btn" class="close-btn" onclick="closeReport()">Close Report</button>
  </header>

  <main id="report-content">
    <div class="kpis">{kpi_html}</div>
    <div class="charts-grid">
      {breakdown_chart}
      {distribution_chart}
    </div>
    {customer_chart}
    {trends_chart}
    {best_html}
    {tx_html}
  </main>

  <div id="closed-banner" class="closed-banner">
    <h2>Report Closed</h2>
    <p class="subtitle">Your sales data and original files remain safely preserved.</p>
  </div>
</div>
<script>
function closeReport() {{
  window.close();
  document.getElementById('report-content').style.display = 'none';
  document.getElementById('close-report-btn').style.display = 'none';
  document.getElementById('closed-banner').style.display = 'block';
}}
</script>
</body>
</html>
"""


def write_dashboard_html(
    metrics: Dict[str, Any],
    output_dir: Optional[Path] = None,
    filename: Optional[str] = None,
) -> Path:
    """Write the HTML dashboard to disk and return its Path."""
    out_dir = Path(output_dir) if output_dir else default_report_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    if not filename:
        slug = metrics.get("filename_slug")
        if slug:
            filename = f"Sales_Report_{slug}.html"
        else:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            prefix = "daily_sales" if metrics.get("mode") == "daily" else "file_analysis"
            filename = f"{prefix}_{stamp}.html"
    out_path = out_dir / filename
    out_path.write_text(render_dashboard_html(metrics), encoding="utf-8")
    return out_path


# ---------------------------------------------------------------------------
# Period parsing, historical reporting & comparison analytics
# ---------------------------------------------------------------------------

_AR_DIGITS_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

_MONTH_NAMES: Dict[str, int] = {
    "january": 1, "jan": 1, "يناير": 1,
    "february": 2, "feb": 2, "فبراير": 2,
    "march": 3, "mar": 3, "مارس": 3,
    "april": 4, "apr": 4, "أبريل": 4, "ابريل": 4,
    "may": 5, "مايو": 5,
    "june": 6, "jun": 6, "يونيو": 6, "يونيه": 6,
    "july": 7, "jul": 7, "يوليو": 7, "يوليه": 7,
    "august": 8, "aug": 8, "أغسطس": 8, "اغسطس": 8,
    "september": 9, "sep": 9, "sept": 9, "سبتمبر": 9,
    "october": 10, "oct": 10, "أكتوبر": 10, "اكتوبر": 10,
    "november": 11, "nov": 11, "نوفمبر": 11,
    "december": 12, "dec": 12, "ديسمبر": 12,
}

_EN_MONTH_FULL = [
    "", "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]

_AR_MONTH_FULL = [
    "", "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
    "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر",
]


def _norm_report_text(text: str) -> str:
    return (text or "").translate(_AR_DIGITS_MAP).strip().lower()


def _month_bounds(year: int, month: int) -> Tuple[date, date]:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _resolve_month_year(
    month: int,
    explicit_year: Optional[int],
    today: date,
    available_years_fn: Optional[Callable[[int], List[int]]] = None,
) -> Tuple[Optional[int], Optional[List[int]]]:
    if explicit_year is not None:
        return explicit_year, None
    if available_years_fn is not None:
        years = sorted(set(available_years_fn(month)))
        if len(years) > 1:
            return None, years
        if len(years) == 1:
            return years[0], None
    return today.year, None


def parse_report_period(
    text: str,
    today: Optional[date] = None,
    available_years_fn: Optional[Callable[[int], List[int]]] = None,
) -> Dict[str, Any]:
    """Parse an Arabic or English reporting period expression."""
    ref = today or date.today()
    norm = _norm_report_text(text)

    # 1. Custom date range: ISO (YYYY-MM-DD to YYYY-MM-DD)
    m_iso = re.search(
        r"(?:from|من)\s*(\d{4}-\d{2}-\d{2})\s*(?:to|until|حتى|إلى|الى|لـ|ل)\s*(\d{4}-\d{2}-\d{2})",
        norm,
    )
    if m_iso:
        d1 = date.fromisoformat(m_iso.group(1))
        d2 = date.fromisoformat(m_iso.group(2))
        if d1 > d2:
            d1, d2 = d2, d1
        return {
            "start_date": d1.isoformat(),
            "end_date": d2.isoformat(),
            "label_en": f"{d1.isoformat()} to {d2.isoformat()}",
            "label_ar": f"من {d1.isoformat()} إلى {d2.isoformat()}",
            "filename_slug": f"{d1.isoformat()}_to_{d2.isoformat()}",
            "period_type": "custom_range",
        }

    # 2. Custom date range with month names: e.g. "from December 1 to December 8" / "من يوم 1 ديسمبر ليوم 8 ديسمبر"
    month_alt = "|".join(sorted(_MONTH_NAMES.keys(), key=len, reverse=True))
    date_token = rf"(?:يوم\s+)?(?:(\d{{1,2}})\s+({month_alt})(?:\s+(\d{{4}}))?|({month_alt})\s+(\d{{1,2}})(?:\s+(\d{{4}}))?)"
    m_custom = re.search(
        rf"(?:from|من)\s+{date_token}\s+(?:to|until|حتى|إلى|الى|ليوم|لـ|ل)\s+{date_token}",
        norm,
    )
    if m_custom:
        g = m_custom.groups()
        # First date: g[0..5], Second date: g[6..11]
        def _extract_d(offset: int, fallback_year: Optional[int]) -> Tuple[Optional[date], Optional[List[int]]]:
            if g[offset] is not None:
                day_num = int(g[offset])
                m_num = _MONTH_NAMES[g[offset + 1]]
                yr = int(g[offset + 2]) if g[offset + 2] else fallback_year
            else:
                m_num = _MONTH_NAMES[g[offset + 3]]
                day_num = int(g[offset + 4])
                yr = int(g[offset + 5]) if g[offset + 5] else fallback_year
            resolved_yr, ambig = _resolve_month_year(m_num, yr, ref, available_years_fn)
            if ambig:
                return None, ambig
            return date(resolved_yr, m_num, day_num), None

        d1, amb1 = _extract_d(0, None)
        if amb1:
            return {"needs_clarification": True, "candidate_years": amb1}
        d2, amb2 = _extract_d(6, d1.year if d1 else None)
        if amb2:
            return {"needs_clarification": True, "candidate_years": amb2}
        if d1 and d2:
            if d1 > d2:
                d1, d2 = d2, d1
            return {
                "start_date": d1.isoformat(),
                "end_date": d2.isoformat(),
                "label_en": f"{d1.isoformat()} to {d2.isoformat()}",
                "label_ar": f"من {d1.isoformat()} إلى {d2.isoformat()}",
                "filename_slug": f"{d1.isoformat()}_to_{d2.isoformat()}",
                "period_type": "custom_range",
            }

    # 3. Last 15 days
    if re.search(r"(?:last|past)\s+15\s+days|اخر\s*15\s*يوم|آخر\s*15\s*يوم", norm):
        start = ref - timedelta(days=14)
        return {
            "start_date": start.isoformat(),
            "end_date": ref.isoformat(),
            "label_en": "Last 15 Days",
            "label_ar": "آخر 15 يوم",
            "filename_slug": "Last_15_Days",
            "period_type": "last_15_days",
        }

    # 4. Last 30 days
    if re.search(r"(?:last|past)\s+30\s+days|اخر\s*30\s*يوم|آخر\s*30\s*يوم|اخر\s+شهر|آخر\s+شهر", norm):
        start = ref - timedelta(days=29)
        return {
            "start_date": start.isoformat(),
            "end_date": ref.isoformat(),
            "label_en": "Last 30 Days",
            "label_ar": "آخر 30 يوم",
            "filename_slug": "Last_30_Days",
            "period_type": "last_30_days",
        }

    # 5. Last 7 days / Last week
    if re.search(
        r"(?:last|past)\s+(?:week|7\s+days)|اخر\s+اسبوع|آخر\s+أسبوع|اخر\s*7\s*ايام|آخر\s*7\s*أيام|الاسبوع\s+(?:اللي\s+فات|الماضي)|الأسبوع\s+(?:اللي\s+فات|الماضي)",
        norm,
    ):
        start = ref - timedelta(days=6)
        return {
            "start_date": start.isoformat(),
            "end_date": ref.isoformat(),
            "label_en": "Last 7 Days",
            "label_ar": "آخر 7 أيام",
            "filename_slug": "Last_7_Days",
            "period_type": "last_7_days",
        }

    # 6. This month
    if re.search(r"this\s+month|current\s+month|الشهر\s+الحالي|الشهر\s+ده|هذا\s+الشهر", norm):
        start = date(ref.year, ref.month, 1)
        return {
            "start_date": start.isoformat(),
            "end_date": ref.isoformat(),
            "label_en": "This Month",
            "label_ar": "الشهر الحالي",
            "filename_slug": f"{_EN_MONTH_FULL[ref.month]}_{ref.year}",
            "period_type": "this_month",
        }

    # 7. Previous calendar month
    if re.search(r"(?:last|previous)\s+month|الشهر\s+(?:اللي\s+فات|الماضي|السابق)", norm):
        first_this = date(ref.year, ref.month, 1)
        last_prev = first_this - timedelta(days=1)
        first_prev = date(last_prev.year, last_prev.month, 1)
        return {
            "start_date": first_prev.isoformat(),
            "end_date": last_prev.isoformat(),
            "label_en": f"{_EN_MONTH_FULL[last_prev.month]} {last_prev.year}",
            "label_ar": f"شهر {_AR_MONTH_FULL[last_prev.month]} {last_prev.year}",
            "filename_slug": f"{_EN_MONTH_FULL[last_prev.month]}_{last_prev.year}",
            "period_type": "previous_month",
        }

    # 8. Named calendar month (e.g. "December 2026", "شهر ديسمبر")
    m_month = re.search(rf"(?:شهر\s+)?({month_alt})(?:\s+(\d{{4}}))?", norm)
    if m_month:
        m_num = _MONTH_NAMES[m_month.group(1)]
        explicit_yr = int(m_month.group(2)) if m_month.group(2) else None
        yr, ambig = _resolve_month_year(m_num, explicit_yr, ref, available_years_fn)
        if ambig:
            return {
                "needs_clarification": True,
                "ambiguous_month": m_num,
                "candidate_years": ambig,
                "label_en": _EN_MONTH_FULL[m_num],
                "label_ar": _AR_MONTH_FULL[m_num],
            }
        d1, d2 = _month_bounds(yr, m_num)
        return {
            "start_date": d1.isoformat(),
            "end_date": d2.isoformat(),
            "label_en": f"{_EN_MONTH_FULL[m_num]} {yr}",
            "label_ar": f"شهر {_AR_MONTH_FULL[m_num]} {yr}",
            "filename_slug": f"{_EN_MONTH_FULL[m_num]}_{yr}",
            "period_type": "named_month",
        }

    # 9. Complete / all-time report
    if re.search(
        r"complete\s+sales\s+report|full\s+sales\s+report|all\s+sales|بالكامل|تقرير\s+شامل|كل\s+المبيعات",
        norm,
    ):
        return {
            "start_date": None,
            "end_date": None,
            "label_en": "Complete Sales Report",
            "label_ar": "تقرير المبيعات بالكامل",
            "filename_slug": "Complete",
            "period_type": "all_time",
        }

    # Default fallback: Last 7 days if unspecified
    start = ref - timedelta(days=6)
    return {
        "start_date": start.isoformat(),
        "end_date": ref.isoformat(),
        "label_en": "Last 7 Days",
        "label_ar": "آخر 7 أيام",
        "filename_slug": "Last_7_Days",
        "period_type": "last_7_days",
    }


def parse_comparison_periods(
    text: str,
    today: Optional[date] = None,
    available_years_fn: Optional[Callable[[int], List[int]]] = None,
) -> Dict[str, Any]:
    """Parse two periods to compare from an Arabic or English comparison request."""
    ref = today or date.today()
    norm = _norm_report_text(text)

    # 1. Compare this month vs last month
    if re.search(r"(?:this\s+month|الشهر\s+الحالي|الشهر\s+ده).*(?:last\s+month|previous\s+month|الشهر\s+(?:اللي\s+فات|الماضي|السابق))", norm):
        p_a = parse_report_period("last month", today=ref)
        p_b = parse_report_period("this month", today=ref)
        return {"period_a": p_a, "period_b": p_b}

    # 2. Compare last week vs previous week
    if re.search(r"(?:last\s+week|اخر\s+اسبوع|آخر\s+أسبوع).*(?:previous\s+week|الاسبوع\s+اللي\s+قبله|الأسبوع\s+اللي\s+قبله|الاسبوع\s+السابق)", norm):
        end_b = ref
        start_b = ref - timedelta(days=6)
        end_a = start_b - timedelta(days=1)
        start_a = end_a - timedelta(days=6)
        return {
            "period_a": {
                "start_date": start_a.isoformat(),
                "end_date": end_a.isoformat(),
                "label_en": f"Previous Week ({start_a.isoformat()} to {end_a.isoformat()})",
                "label_ar": f"الأسبوع السابق ({start_a.isoformat()} إلى {end_a.isoformat()})",
                "filename_slug": "Previous_Week",
            },
            "period_b": {
                "start_date": start_b.isoformat(),
                "end_date": end_b.isoformat(),
                "label_en": "Last 7 Days",
                "label_ar": "آخر 7 أيام",
                "filename_slug": "Last_7_Days",
            },
        }

    # 3. Compare two named months
    month_alt = "|".join(sorted(_MONTH_NAMES.keys(), key=len, reverse=True))
    matches = re.findall(rf"(?:شهر\s+)?({month_alt})(?:\s+(\d{{4}}))?", norm)
    if len(matches) >= 2:
        periods = []
        for m_name, yr_str in matches[:2]:
            m_num = _MONTH_NAMES[m_name]
            explicit_yr = int(yr_str) if yr_str else None
            yr, ambig = _resolve_month_year(m_num, explicit_yr, ref, available_years_fn)
            if ambig:
                return {
                    "needs_clarification": True,
                    "ambiguous_month": m_num,
                    "candidate_years": ambig,
                    "label_en": _EN_MONTH_FULL[m_num],
                    "label_ar": _AR_MONTH_FULL[m_num],
                }
            d1, d2 = _month_bounds(yr, m_num)
            periods.append({
                "start_date": d1.isoformat(),
                "end_date": d2.isoformat(),
                "label_en": f"{_EN_MONTH_FULL[m_num]} {yr}",
                "label_ar": f"شهر {_AR_MONTH_FULL[m_num]} {yr}",
                "filename_slug": f"{_EN_MONTH_FULL[m_num]}_{yr}",
            })
        return {"period_a": periods[0], "period_b": periods[1]}

    return {"needs_clarification": True, "candidate_years": []}


def compute_period_metrics(
    transactions: List[Dict[str, Any]],
    period_info: Dict[str, Any],
    currency: str = "EGP",
) -> Dict[str, Any]:
    """Compute deduplicated metrics for a historical period."""
    seen_ids = set()
    clean_txs: List[Dict[str, Any]] = []
    for tx in transactions:
        status = str(tx.get("status") or "").strip().lower()
        if status and status not in ("completed", "complete", "done", "paid"):
            continue
        tx_id = tx.get("transaction_id")
        if tx_id is not None:
            if tx_id in seen_ids:
                continue
            seen_ids.add(tx_id)
        clean_txs.append(tx)

    metrics = compute_daily_metrics(
        clean_txs,
        report_date=period_info.get("label_en") or "Sales Report",
        currency=currency,
    )
    metrics["period_info"] = period_info
    metrics["filename_slug"] = period_info.get("filename_slug")
    metrics["num_unique_products"] = len(metrics.get("product_breakdown") or [])
    breakdown = metrics.get("product_breakdown") or []
    metrics["least_selling_product"] = (
        breakdown[-1].get("product_name") or breakdown[-1].get("product") or "N/A"
        if breakdown
        else "N/A"
    )
    return metrics


def compute_comparison_metrics(
    metrics_a: Dict[str, Any],
    metrics_b: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute comparison metrics between two periods A and B."""
    rev_a = float(metrics_a.get("total_revenue") or 0.0)
    rev_b = float(metrics_b.get("total_revenue") or 0.0)
    rev_diff = round(rev_b - rev_a, 2)
    pct_change: Optional[float] = None
    if rev_a > 0:
        pct_change = round(((rev_b - rev_a) / rev_a) * 100.0, 2)

    return {
        "mode": "comparison",
        "period_a": metrics_a.get("period_info", {}),
        "period_b": metrics_b.get("period_info", {}),
        "metrics_a": metrics_a,
        "metrics_b": metrics_b,
        "revenue_diff": rev_diff,
        "revenue_pct_change": pct_change,
        "currency": metrics_a.get("currency") or metrics_b.get("currency") or "EGP",
    }


def render_comparison_html(comparison: Dict[str, Any], title: Optional[str] = None) -> str:
    """Render a self-contained HTML comparison report."""
    pa = comparison.get("period_a", {})
    pb = comparison.get("period_b", {})
    ma = comparison.get("metrics_a", {})
    mb = comparison.get("metrics_b", {})
    currency = comparison.get("currency", "EGP")
    label_a = pa.get("label_en") or "Period A"
    label_b = pb.get("label_en") or "Period B"
    page_title = title or f"Sales Comparison: {label_a} vs {label_b}"

    rev_diff = comparison.get("revenue_diff", 0.0)
    pct = comparison.get("revenue_pct_change")
    pct_str = f"{pct:+.2f}%" if pct is not None else "N/A (baseline is 0)"
    diff_str = f"{rev_diff:+,.2f} {currency}".strip()

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(page_title)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; }}
  .container {{ max-width: 1000px; margin: 0 auto; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 20px; margin-bottom: 20px; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 12px; }}
  th, td {{ text-align: left; padding: 10px 12px; border-bottom: 1px solid #334155; }}
  th {{ color: #94a3b8; font-weight: 600; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 14px; margin-bottom: 20px; }}
  .kpi {{ background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 16px; }}
  .kpi-label {{ color: #94a3b8; font-size: 13px; }}
  .kpi-val {{ font-size: 22px; font-weight: 700; margin-top: 6px; color: #38bdf8; }}
</style>
</head>
<body>
<div class="container">
  <h1>{html.escape(page_title)}</h1>
  <div class="kpi-grid">
    <div class="kpi"><div class="kpi-label">{html.escape(label_a)} Revenue</div><div class="kpi-val">{_fmt_num(ma.get("total_revenue"), currency)}</div></div>
    <div class="kpi"><div class="kpi-label">{html.escape(label_b)} Revenue</div><div class="kpi-val">{_fmt_num(mb.get("total_revenue"), currency)}</div></div>
    <div class="kpi"><div class="kpi-label">Revenue Difference</div><div class="kpi-val">{html.escape(diff_str)}</div></div>
    <div class="kpi"><div class="kpi-label">Percentage Change</div><div class="kpi-val">{html.escape(pct_str)}</div></div>
  </div>
  <div class="card">
    <h2>Period Comparison</h2>
    <table>
      <thead><tr><th>Metric</th><th>{html.escape(label_a)}</th><th>{html.escape(label_b)}</th></tr></thead>
      <tbody>
        <tr><td>Total Revenue</td><td>{_fmt_num(ma.get("total_revenue"), currency)}</td><td>{_fmt_num(mb.get("total_revenue"), currency)}</td></tr>
        <tr><td>Completed Transactions</td><td>{_fmt_num(ma.get("num_transactions"))}</td><td>{_fmt_num(mb.get("num_transactions"))}</td></tr>
        <tr><td>Total Products Sold</td><td>{_fmt_num(ma.get("total_items_sold"))}</td><td>{_fmt_num(mb.get("total_items_sold"))}</td></tr>
        <tr><td>Average Transaction Value</td><td>{_fmt_num(ma.get("avg_transaction_value"), currency)}</td><td>{_fmt_num(mb.get("avg_transaction_value"), currency)}</td></tr>
        <tr><td>Best-Selling Product</td><td>{html.escape(str(ma.get("best_selling_product") or "N/A"))}</td><td>{html.escape(str(mb.get("best_selling_product") or "N/A"))}</td></tr>
      </tbody>
    </table>
  </div>
</div>
</body>
</html>"""


def write_comparison_html(
    comparison: Dict[str, Any],
    output_dir: Optional[Path] = None,
    filename: Optional[str] = None,
) -> Path:
    """Write the HTML comparison report to disk and return its Path."""
    out_dir = Path(output_dir) if output_dir else default_report_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    if not filename:
        slug_a = comparison.get("period_a", {}).get("filename_slug") or "Period_A"
        slug_b = comparison.get("period_b", {}).get("filename_slug") or "Period_B"
        filename = f"Sales_Comparison_{slug_a}_vs_{slug_b}.html"
    out_path = out_dir / filename
    out_path.write_text(render_comparison_html(comparison), encoding="utf-8")
    return out_path
