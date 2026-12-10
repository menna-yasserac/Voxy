"""Focused tests for VOXY Business & Sales Mode."""

import hashlib
import shutil
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path


def _install_stubs():
    for name in ("numpy", "sounddevice", "soundfile", "groq", "pyautogui", "dotenv"):
        if name in sys.modules:
            continue
        try:
            __import__(name)
        except Exception:
            mod = types.ModuleType(name)
            if name == "groq":
                mod.Groq = type("Groq", (), {"__init__": lambda self, *a, **k: None})
            elif name == "dotenv":
                mod.load_dotenv = lambda *a, **k: None
            elif name == "sounddevice":
                mod._terminate = lambda: None
            sys.modules[name] = mod


_install_stubs()

from business_mode import BusinessModeManager
from command_understanding import CommandUnderstanding
from execution import LinuxExecutor
from sales_database import SalesDatabase
from sales_report import analyze_sales_file, compute_daily_metrics, render_dashboard_html
from security import SecurityManager


def _create_minimal_xlsx(path: Path, headers, rows):
    """Create a valid minimal .xlsx file using stdlib zipfile for testing."""
    def col_letter(idx):
        return chr(ord("A") + idx)

    all_rows = [headers] + rows
    sheet_rows = []
    for r_idx, row in enumerate(all_rows, start=1):
        cells = []
        for c_idx, val in enumerate(row):
            ref = f"{col_letter(c_idx)}{r_idx}"
            if isinstance(val, (int, float)):
                cells.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                escaped = (
                    str(val)
                    .replace("&", "&amp;")
                    .replace("<", "&lt;")
                    .replace(">", "&gt;")
                )
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escaped}</t></is></c>')
        sheet_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows)}</sheetData>'
        "</worksheet>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sales" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)


class TestBusinessSalesMode(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="voxy_biz_test_"))
        self.db_path = self.tmp_dir / "sales.db"
        self.downloads_dir = self.tmp_dir / "Downloads"
        self.desktop_dir = self.tmp_dir / "Desktop"
        self.reports_dir = self.tmp_dir / "reports"
        self.accessible_reports_dir = self.tmp_dir / "Downloads" / "VOXY_Reports"
        self.downloads_dir.mkdir()
        self.desktop_dir.mkdir()
        self.reports_dir.mkdir()
        self.accessible_reports_dir.mkdir(parents=True)

        self.db = SalesDatabase(self.db_path)
        self.biz = BusinessModeManager(
            db=self.db,
            allowed_search_dirs=[self.downloads_dir, self.desktop_dir],
            report_dir=self.reports_dir,
            accessible_report_dir=self.accessible_reports_dir,
        )

        # Offline CommandUnderstanding instance (fast-path does not call Groq)
        self.cu = CommandUnderstanding(api_key="test-key")
        self.executor = LinuxExecutor(
            understanding_engine=self.cu,
            security_manager=SecurityManager(home=self.tmp_dir),
        )
        self.executor.business_mode = self.biz
        self.executor.open_report_in_browser = False

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    # 1. Activating and ending a sales session
    def test_activate_and_end_sales_session_en_and_ar(self):
        cmd1 = self.cu.understand("Voxy, activate sales mode.")
        self.assertEqual(cmd1["intent"], "sales_start_session")
        res1 = self.executor.execute_actions(cmd1)
        self.assertTrue(res1["success"])
        self.assertTrue(self.biz.active)
        self.assertTrue(self.cu.conversation_context["sales_mode_active"])

        cmd2 = self.cu.understand("فوكسى انهي الجلسة وطلع التقرير اليومي.")
        self.assertEqual(cmd2["intent"], "sales_end_session")
        res2 = self.executor.execute_actions(cmd2)
        self.assertTrue(res2["success"])
        self.assertFalse(self.biz.active)
        self.assertFalse(self.cu.conversation_context["sales_mode_active"])
        self.assertTrue(Path(res2["report_path"]).exists())

    # 2 & 3. Extracting customer/product info & calculating totals (EN + AR)
    def test_record_english_and_arabic_purchases_and_totals(self):
        self.executor.execute_actions(self.cu.understand("Voxy, start sales session."))

        # English example from specification
        en_text = "Customer 1. One feta cheese box for 200 EGP, two egg cartons, each for 130 EGP."
        cmd_en = self.cu.understand(en_text)
        self.assertEqual(cmd_en["intent"], "sales_record_purchase")
        res_en = self.executor.execute_actions(cmd_en)
        self.assertTrue(res_en["success"])
        tx1 = res_en["results"][0]["transaction"]
        self.assertEqual(tx1["customer_name"], "Customer 1")
        self.assertEqual(tx1["total_amount"], 460.0)
        self.assertEqual(len(tx1["items"]), 2)
        self.assertIn("Customer 1 saved. Total: 460 EGP", res_en["spoken_feedback"])

        # Switch to Customer 2
        res_c2 = self.executor.execute_actions(self.cu.understand("Customer 2."))
        self.assertTrue(res_c2["success"])
        self.assertEqual(self.biz.current_customer_name, "Customer 2")

        # Arabic example from specification
        ar_text = "العميل الأول، علبة جبنة فيتا واحدة بسعر 200 جنيه، وعلبتين بيض، الواحدة بسعر 130 جنيه."
        res_ar = self.executor.execute_actions(self.cu.understand(ar_text))
        self.assertTrue(res_ar["success"])
        tx_ar = res_ar["results"][0]["transaction"]
        self.assertEqual(tx_ar["total_amount"], 460.0)
        self.assertEqual(tx_ar["items"][0]["quantity"], 1.0)
        self.assertEqual(tx_ar["items"][1]["quantity"], 2.0)

    # 4. Saving and retrieving transactions from SQLite + preserving previous sessions
    def test_sqlite_persistence_preserves_previous_sessions(self):
        s1 = self.db.start_session()
        self.db.record_transaction(
            customer_name="Customer 1",
            items=[{"product_name": "Milk", "quantity": 2, "unit": "bottle", "unit_price": 30}],
            session_id=s1,
            customer_number=1,
        )
        self.db.end_session(s1)

        s2 = self.db.start_session()
        tx2 = self.db.record_transaction(
            customer_name="Customer 2",
            items=[{"product_name": "Bread", "quantity": 3, "unit": "pack", "unit_price": 15}],
            session_id=s2,
            customer_number=2,
        )
        self.db.end_session(s2)

        all_tx = self.db.get_all_transactions()
        self.assertEqual(len(all_tx), 2)
        fetched = self.db.get_transaction(tx2["transaction_id"])
        self.assertEqual(fetched["total_amount"], 45.0)
        self.assertEqual(fetched["items"][0]["product_name"], "Bread")

    # 5. Handling missing or ambiguous prices (never guess)
    def test_missing_price_asks_clarification_then_completes(self):
        self.executor.execute_actions(self.cu.understand("Voxy, activate sales mode."))

        res_missing = self.executor.execute_actions(
            self.cu.understand("Customer 1. a quarter kilogram of olives")
        )
        self.assertFalse(res_missing["success"])
        self.assertTrue(res_missing.get("needs_clarification"))
        self.assertIn("price", res_missing["message"].lower())
        self.assertEqual(len(self.db.get_all_transactions()), 0)

        # User provides the price in the next turn
        res_follow = self.executor.execute_actions(self.cu.understand("80 EGP"))
        self.assertTrue(res_follow["success"])
        tx = res_follow["results"][0]["transaction"]
        self.assertEqual(tx["items"][0]["quantity"], 0.25)
        self.assertEqual(tx["items"][0]["unit_price"], 80.0)
        self.assertEqual(tx["total_amount"], 20.0)

    # 6. Generating daily sales reports
    def test_daily_sales_report_metrics_and_html(self):
        self.biz.start_sales_session()
        self.biz.record_purchase("Customer 1. 2 milk bottles for 30 EGP, 1 cheese box for 100 EGP")
        self.biz.record_purchase("Customer 2. 1 milk bottle for 30 EGP")
        end_res = self.biz.end_sales_session()

        self.assertTrue(end_res["success"])
        m = end_res["metrics"]
        self.assertEqual(m["total_revenue"], 190.0)
        self.assertEqual(m["num_transactions"], 2)
        self.assertEqual(m["total_items_sold"], 4.0)
        self.assertEqual(m["avg_transaction_value"], 95.0)
        self.assertEqual(m["best_selling"][0]["product_name"], "milk")

        html_text = Path(end_res["report_path"]).read_text(encoding="utf-8")
        self.assertIn("Close Report", html_text)
        self.assertIn("190", html_text)
        self.assertIn("Customer 1", html_text)

    # 7. Finding CSV and Excel files in Downloads and Desktop (+ disambiguation)
    def test_find_csv_and_xlsx_in_downloads_and_desktop_only(self):
        csv_file = self.downloads_dir / "sales_jan.csv"
        csv_file.write_text("product,quantity,unit_price,date\nTea,2,50,2026-01-01\n", encoding="utf-8")

        xlsx_file = self.desktop_dir / "sales_feb.xlsx"
        _create_minimal_xlsx(
            xlsx_file,
            ["Product", "Quantity", "Unit Price", "Date"],
            [["Coffee", 3, 40, "2026-02-01"]],
        )

        # Outside allowed folders (must NOT be discovered)
        outside = self.tmp_dir / "sales_secret.csv"
        outside.write_text("product,total\nSecret,9999\n", encoding="utf-8")

        matches = self.biz.find_sales_files("sales")
        names = {p.name for p in matches}
        self.assertEqual(names, {"sales_jan.csv", "sales_feb.xlsx"})

        # Multiple matches -> asks user to choose
        cmd = self.cu.understand("Voxy, analyze my sales file.")
        self.assertEqual(cmd["intent"], "sales_analyze_file")
        res = self.executor.execute_actions(cmd)
        self.assertFalse(res["success"])
        self.assertTrue(res.get("needs_clarification"))
        self.assertTrue(self.cu.conversation_context["sales_pending_file_selection"])

        # User selects #2 (xlsx)
        res_pick = self.executor.execute_actions(self.cu.understand("2"))
        self.assertTrue(res_pick["success"])
        self.assertEqual(res_pick["results"][0]["metrics"]["total_revenue"], 120.0)

    # 8. Handling missing or unsupported dataset columns
    def test_missing_or_unsupported_columns_asks_clarification(self):
        bad_csv = self.downloads_dir / "weird.csv"
        bad_csv.write_text("color,notes\nblue,hello\n", encoding="utf-8")

        res = self.biz.analyze_existing_file("weird")
        self.assertFalse(res["success"])
        self.assertTrue(res.get("needs_clarification"))
        self.assertIn("color", res["message"])

    # 9. Generating a report without modifying the original dataset
    def test_file_analysis_does_not_modify_original_dataset(self):
        csv_file = self.downloads_dir / "daily_shop.csv"
        csv_file.write_text(
            "product_name,quantity,unit_price,transaction_date\n"
            "Sugar,4,25,2026-12-01\n"
            "Rice,2,35,2026-12-02\n",
            encoding="utf-8",
        )
        before_hash = hashlib.sha256(csv_file.read_bytes()).hexdigest()

        res = self.biz.analyze_existing_file("daily_shop")
        self.assertTrue(res["success"])
        after_hash = hashlib.sha256(csv_file.read_bytes()).hexdigest()
        self.assertEqual(before_hash, after_hash)
        self.assertEqual(res["metrics"]["total_revenue"], 170.0)
        self.assertEqual(len(res["metrics"]["trends"]), 2)

    # 10. Closing the report without deleting stored data
    def test_close_report_preserves_dataset_and_database(self):
        csv_file = self.downloads_dir / "shop.csv"
        csv_file.write_text("product,total\nJuice,60\n", encoding="utf-8")

        self.biz.start_sales_session()
        self.biz.record_purchase("Customer 1. 1 Bread for 10 EGP")
        self.biz.end_sales_session()

        res_file = self.biz.analyze_existing_file("shop")
        self.assertTrue(res_file["success"])
        self.assertIsNotNone(self.biz.active_report_path)

        close_cmd = self.cu.understand("Voxy, close report.")
        self.assertEqual(close_cmd["intent"], "sales_close_report")
        close_res = self.executor.execute_actions(close_cmd)
        self.assertTrue(close_res["success"])
        self.assertIsNone(self.biz.active_report_path)
        self.assertTrue(csv_file.exists())
        self.assertEqual(len(self.db.get_all_transactions()), 1)


    def test_dashboard_kpis_charts_table_and_reopen_close(self):
        self.executor.execute_one({"intent": "sales_start_session", "detected_language": "en"})
        self.executor.execute_one({
            "intent": "sales_record_purchase",
            "text": "Customer 1. Two milk cartons for 50 EGP each.",
            "detected_language": "en",
        })
        self.executor.execute_one({
            "intent": "sales_record_purchase",
            "text": "Customer 2. One cheese box for 200 EGP.",
            "detected_language": "en",
        })
        self.executor.execute_one({
            "intent": "sales_record_purchase",
            "text": "Customer 3. Three bread loaves for 20 EGP each.",
            "detected_language": "en",
        })

        end_res = self.executor.execute_one({"intent": "sales_end_session", "detected_language": "en"})
        self.assertTrue(end_res["success"])
        report_path = Path(end_res["report_path"])
        self.assertTrue(report_path.exists())

        html_text = report_path.read_text(encoding="utf-8")
        self.assertIn("Daily Sales Report", html_text)
        self.assertIn("Total Customers", html_text)
        self.assertIn("Total Revenue", html_text)
        self.assertIn("Revenue by Product", html_text)
        self.assertIn("Product Sales Distribution", html_text)
        self.assertIn("Sales by Customer", html_text)
        self.assertIn("Sales Details", html_text)
        self.assertIn("Close Report", html_text)
        self.assertIn("360 EGP", html_text)

        close_res = self.executor.execute_one({"intent": "sales_close_report", "detected_language": "en"})
        self.assertTrue(close_res["success"])
        self.assertTrue(report_path.exists())

        reopen_res = self.executor.execute_one({"intent": "sales_open_report", "detected_language": "en"})
        self.assertTrue(reopen_res["success"])
        self.assertEqual(Path(reopen_res["report_path"]), report_path)

    def test_flexible_arabic_english_and_context_commands(self):
        cases = [
            ("خلصنا مبيعات النهارده", "sales_end_session"),
            ("اقفل الجلسة واعملي التقرير", "sales_end_session"),
            ("End the session and show my report", "sales_end_session"),
            ("اقفل التقرير", "sales_close_report"),
            ("شيل التقرير من الشاشة", "sales_close_report"),
            ("Close the dashboard", "sales_close_report"),
            ("افتح التقرير تاني", "sales_open_report"),
            ("وريني الداشبورد", "sales_open_report"),
            ("Open the report again", "sales_open_report"),
            ("كمل تسجيل المبيعات", "sales_continue_session"),
            ("Record another sale", "sales_continue_session"),
            ("كام بعنا النهارده؟", "sales_query"),
            ("What are today's sales?", "sales_query"),
        ]
        for phrase, expected_intent in cases:
            parsed = self.cu.understand(phrase)
            self.assertIsNotNone(parsed, f"Failed to match: {phrase}")
            self.assertEqual(parsed["intent"], expected_intent, f"Phrase: {phrase}")

        ambig_ar = self.cu.understand("اقفل")
        self.assertIsNotNone(ambig_ar)
        self.assertTrue(ambig_ar["needs_clarification"])
        self.assertNotEqual(ambig_ar["intent"], "close_application")

    def test_12_session_ending_priority_while_active(self):
        """Session-ending commands must NEVER be misclassified as ADD_SALE when active."""
        self.cu.set_sales_mode_active(True)
        end_phrases = [
            "Voxy, end the session and generate my daily report.",
            "Finish today's sales.",
            "That's all for today.",
            "Stop recording and show me the report.",
            "We are done. Generate the report.",
            "End sales mode.",
            "Show me today's dashboard.",
            "اقفل الجلسة واعملي التقرير.",
            "خلصنا مبيعات النهارده.",
            "يلا نطلع تقرير اليوم.",
            "وقف تسجيل المبيعات ووريني التقرير.",
            "انتهينا، اعملي الداشبورد.",
            "كفاية كده، احسب مبيعات النهارده.",
        ]
        for phrase in end_phrases:
            parsed = self.cu.understand(phrase)
            self.assertIsNotNone(parsed, f"Failed to parse: {phrase}")
            self.assertEqual(parsed["intent"], "sales_end_session", f"Phrase: {phrase}")

        # App shutdown must not be swallowed as a purchase
        shutdown_parsed = self.cu._try_fast_path("اقفل البرنامج")
        self.assertTrue(shutdown_parsed is None or shutdown_parsed.get("intent") != "sales_record_purchase")

    def test_13_arabic_and_english_number_normalization(self):
        """Test Arabic-Indic, Western, mixed, and spoken Arabic/English numbers."""
        from business_mode import normalize_numbers, parse_purchase_clause, extract_customer

        self.assertEqual(normalize_numbers("٣ قطع بسعر ٥٠ جنيه"), "3 قطع بسعر 50 جنيه")
        self.assertEqual(normalize_numbers("three items for fifty pounds"), "3 items for 50 pounds")
        self.assertEqual(normalize_numbers("اتنين كيلو بسعر مية جنيه"), "2 كيلو بسعر 100 جنيه")
        self.assertEqual(normalize_numbers("خمسة وعشرين"), "25")
        self.assertEqual(normalize_numbers("twenty-five"), "25")
        self.assertEqual(normalize_numbers("one hundred"), "100")
        self.assertEqual(normalize_numbers("one thousand"), "1000")

        c1 = parse_purchase_clause("اشتريت ٣ قطع بسعر ٥٠ جنيه")
        self.assertEqual(c1["quantity"], 3.0)
        self.assertEqual(c1["unit_price"], 50.0)

        c2 = parse_purchase_clause("اشتريت اتنين كيلو بسعر مية جنيه")
        self.assertEqual(c2["quantity"], 2.0)
        self.assertEqual(c2["unit"], "كيلو")
        self.assertEqual(c2["unit_price"], 100.0)

        # Scenario C: Arabic transaction
        cust_ar, _, rest_ar = extract_customer("العميل أحمد اشترى ٣ كراسات، سعر الواحدة ١٥ جنيه.")
        self.assertIn("أحمد", cust_ar)
        p_ar = parse_purchase_clause(rest_ar)
        self.assertEqual(p_ar["quantity"], 3.0)
        self.assertEqual(p_ar["unit_price"], 15.0)

        # Scenario D: English transaction
        cust_en, _, rest_en = extract_customer("Ahmed bought three notebooks for fifteen pounds each.")
        self.assertEqual(cust_en, "Ahmed")
        p_en = parse_purchase_clause(rest_en)
        self.assertEqual(p_en["quantity"], 3.0)
        self.assertEqual(p_en["unit_price"], 15.0)

        # Sold to Sarah
        cust_s, _, rest_s = extract_customer("I sold five items to Sarah.")
        self.assertEqual(cust_s, "Sarah")
        p_s = parse_purchase_clause(rest_s)
        self.assertEqual(p_s["quantity"], 5.0)

    def test_14_accessible_report_copy_and_browser_open(self):
        """Verify report is copied to accessible dir, opened without security rejection, and reopened."""
        from unittest.mock import MagicMock, patch

        hidden_dir = self.tmp_dir / ".local" / "share" / "voxy" / "reports"
        accessible_dir = self.tmp_dir / "VOXY_Reports"
        # Ensure missing directories are created automatically
        self.assertFalse(hidden_dir.exists())
        self.assertFalse(accessible_dir.exists())

        self.biz.report_dir = hidden_dir
        self.biz.accessible_report_dir = accessible_dir

        self.executor.execute_one({"intent": "sales_start_session", "detected_language": "en"})
        self.executor.execute_one({
            "intent": "sales_record_purchase",
            "text": "Customer 1. Two teas for 20 EGP.",
            "detected_language": "en",
        })

        self.executor.open_report_in_browser = True
        try:
            with patch("execution.which", return_value="/usr/bin/xdg-open"), \
                 patch("execution.subprocess.Popen") as mock_popen, \
                 patch.object(self.executor, "get_live_open_state", return_value=[]):
                mock_proc = MagicMock()
                mock_proc.poll.return_value = None
                mock_popen.return_value = mock_proc

                end_res = self.executor.execute_one({"intent": "sales_end_session", "detected_language": "en"})
                self.assertTrue(end_res["success"])
                self.assertTrue(end_res.get("browser_opened"), f"Expected browser_opened=True, got: {end_res}")

                orig_path = Path(end_res["report_path"])
                acc_path = Path(end_res["accessible_report_path"])
                self.assertTrue(orig_path.exists())
                self.assertTrue(acc_path.exists())
                self.assertEqual(acc_path.parent, accessible_dir)
                self.assertIn("Close Report", acc_path.read_text(encoding="utf-8"))

                # Browser must have been called with the accessible path, not the hidden path
                opened_arg = mock_popen.call_args[0][0][1]
                self.assertEqual(Path(opened_arg), acc_path.resolve())

                # Close report preserves data and previous reports
                close_res = self.executor.execute_one({"intent": "sales_close_report", "detected_language": "en"})
                self.assertTrue(close_res["success"])
                self.assertTrue(orig_path.exists())
                self.assertTrue(acc_path.exists())

                # Reopen report via voice intent
                reopen_res = self.executor.execute_one({"intent": "sales_open_report", "detected_language": "en"})
                self.assertTrue(reopen_res["success"])
                self.assertTrue(reopen_res.get("browser_opened"))
                self.assertEqual(Path(reopen_res["accessible_report_path"]), acc_path)

            # Verify browser-launch failure gives clear feedback
            with patch("execution.which", return_value=None):
                fail_res = self.executor.execute_one({"intent": "sales_open_report", "detected_language": "en"})
                self.assertTrue(fail_res["success"])
                self.assertFalse(fail_res.get("browser_opened"))
                self.assertIn("xdg-open", fail_res.get("browser_open_error", ""))
                self.assertIn("Could not open report in browser", fail_res.get("message", ""))
        finally:
            self.executor.open_report_in_browser = False


class TestProductCatalogAndExcelExport(unittest.TestCase):
    def setUp(self):
        import os
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_sales.db"
        self.biz_dir = Path(self.tmpdir.name) / "VOXY_Business"
        os.environ["VOXY_BUSINESS_DIR"] = str(self.biz_dir)
        self.db = SalesDatabase(db_path=self.db_path)
        self.bm = BusinessModeManager(db=self.db)

    def tearDown(self):
        import os
        os.environ.pop("VOXY_BUSINESS_DIR", None)
        self.tmpdir.cleanup()

    def test_demo_catalog_seeded_with_36_items(self):
        products = self.db.list_products()
        self.assertEqual(len(products), 36)
        self.assertTrue(all(p["is_demo_price"] for p in products))

    def test_arabic_and_english_aliases(self):
        self.assertEqual(self.db.lookup_product("طماطم")["english_name"], "Tomato")
        self.assertEqual(self.db.lookup_product("بتنجان")["english_name"], "Eggplant")
        self.assertEqual(self.db.lookup_product("Tomato")["current_price"], 20.0)
        self.assertEqual(self.db.lookup_product("Mint")["unit"], "bundle")

    def test_multi_product_utterance_and_auto_price(self):
        self.bm.start_sales_session(lang="ar")
        res = self.bm.record_purchase("العميل اشترى 3 كيلو طماطم و4 كيلو بتنجان")
        self.assertTrue(res["success"])
        tx = res["transaction"]
        # 3 * 20 + 4 * 25 = 160
        self.assertEqual(tx["total_amount"], 160.0)
        self.assertTrue(tx["customer_id"].startswith("CUST-"))

        res2 = self.bm.record_purchase("سجل 2 كيلو موز")
        self.assertTrue(res2["success"])
        self.assertEqual(res2["transaction"]["total_amount"], 80.0)

    def test_unknown_product_saves_persistently(self):
        self.bm.start_sales_session(lang="en")
        res = self.bm.record_purchase("2 kg dragonfruit")
        self.assertFalse(res["success"])
        self.assertTrue(res.get("needs_clarification"))

        res2 = self.bm.record_purchase("100 EGP")
        self.assertTrue(res2["success"])
        self.assertEqual(res2["transaction"]["total_amount"], 200.0)
        # Future transaction uses saved price automatically
        res3 = self.bm.record_purchase("1 kg dragonfruit")
        self.assertTrue(res3["success"])
        self.assertEqual(res3["transaction"]["total_amount"], 100.0)

    def test_price_change_preserves_historical_transactions(self):
        self.bm.start_sales_session(lang="en")
        res1 = self.bm.record_purchase("2 kg Tomato")
        self.assertEqual(res1["transaction"]["total_amount"], 40.0)
        self.db.add_or_update_product("Tomato", unit_price=30.0, unit="kg")
        res2 = self.bm.record_purchase("2 kg Tomato")
        self.assertEqual(res2["transaction"]["total_amount"], 60.0)
        old_tx = self.db.get_transaction(res1["transaction"]["transaction_id"])
        self.assertEqual(old_tx["total_amount"], 40.0)

    def test_named_customer_recording(self):
        self.bm.start_sales_session(lang="ar")
        res = self.bm.record_purchase("العميل أحمد اشترى 2 كيلو موز")
        self.assertTrue(res["success"])
        self.assertEqual(res["transaction"]["customer_name"], "أحمد")

    def test_excel_export_worksheets_and_no_duplicates(self):
        from unittest.mock import MagicMock, patch
        import sys
        import sales_excel

        self.bm.start_sales_session(lang="en")
        self.bm.record_purchase("1 kg Tomato")

        created_sheets = []

        class FakeWS:
            def __init__(self, title="Sheet"):
                self.title = title
                self.rows = []
            def append(self, row):
                self.rows.append(row)

        class FakeWB:
            def __init__(self):
                self.active = FakeWS("Transactions")
                self.sheets = [self.active]
                created_sheets.append(self.active)
            def create_sheet(self, title):
                ws = FakeWS(title)
                self.sheets.append(ws)
                created_sheets.append(ws)
                return ws
            def save(self, path):
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_bytes(b"PK\x03\x04fake")

        fake_openpyxl = MagicMock()
        fake_openpyxl.Workbook.side_effect = FakeWB
        with patch.dict(sys.modules, {"openpyxl": fake_openpyxl}):
            res = sales_excel.export_all_sales_files(self.db, base_dir=self.tmpdir.name)
        self.assertTrue(res["success"])
        titles = {ws.title for ws in created_sheets}
        self.assertTrue({"Transactions", "Sales Details", "Customers", "Product Catalog"}.issubset(titles))

    def test_voice_file_and_folder_commands(self):
        from command_understanding import CommandUnderstanding
        engine = CommandUnderstanding(api_key="test-key")
        for phrase, expected_target in [
            ("افتح فولدر البيزنس", "business_folder"),
            ("افتح فولدر المبيعات", "sales_folder"),
            ("افتح بيانات المبيعات", "sales_xlsx"),
            ("اعرض شيت المبيعات", "sales_xlsx"),
            ("افتح ملف مبيعات النهارده", "today_sales"),
            ("افتح آخر ملف مبيعات", "latest_sales"),
            ("افتح كتالوج المنتجات", "catalog_xlsx"),
            ("افتح التقارير", "reports_folder"),
            ("Open business folder", "business_folder"),
            ("Open sales folder", "sales_folder"),
            ("Open sales spreadsheet", "sales_xlsx"),
            ("Open today's sales file", "today_sales"),
            ("Open the latest sales file", "latest_sales"),
            ("Open product catalog", "catalog_xlsx"),
        ]:
            parsed = engine.understand(phrase)
            self.assertEqual(parsed["intent"], "sales_open_resource", f"Failed on: {phrase}")
            self.assertEqual(parsed["target"], expected_target)

    def test_open_existing_folder_and_missing_file(self):
        from unittest.mock import patch
        import sales_excel
        sales_excel.ensure_business_dirs(self.biz_dir)
        with patch("subprocess.Popen") as mock_popen:
            res = self.bm.open_resource("business_folder", lang="en")
            self.assertTrue(res["success"])
            mock_popen.assert_called_once()
        res_missing = self.bm.open_resource("specific_file", file_name="nonexistent.xlsx", lang="en")
        self.assertFalse(res_missing["success"])

    def test_reports_with_one_and_five_customers(self):
        for count in (1, 5):
            bm = BusinessModeManager(
                db=SalesDatabase(db_path=Path(self.tmpdir.name) / f"db_{count}.db"),
                report_dir=Path(self.tmpdir.name) / f"reports_{count}",
                accessible_report_dir=Path(self.tmpdir.name) / f"acc_{count}",
            )
            bm.start_sales_session(lang="en")
            for i in range(1, count + 1):
                bm.record_purchase(f"Customer {i}. 1 kg Tomato")
            end_res = bm.end_sales_session(lang="en")
            self.assertTrue(end_res["success"])
            self.assertEqual(end_res["metrics"]["total_customers"], count)


class TestPhase1TransactionRecording(unittest.TestCase):
    """Phase 1: Transaction-based customer recording and session reporting."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "phase1.db"
        self.db = SalesDatabase(db_path=self.db_path)
        self.db.seed_demo_catalog()
        self.bm = BusinessModeManager(
            db=self.db,
            report_dir=Path(self.tmpdir.name) / "reports",
            accessible_report_dir=Path(self.tmpdir.name) / "acc",
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_consecutive_purchases_get_sequential_ids_and_separate_transactions(self):
        self.bm.start_sales_session(lang="en")

        r1 = self.bm.record_purchase(
            "The customer bought 1 kg Tomato, 2 kg Potato."
        )
        self.assertTrue(r1["success"])
        tx1 = r1["transaction"]
        self.assertEqual(tx1["customer_name"], "Customer 1")
        self.assertEqual(tx1["customer_id"], "CUST-0001")
        self.assertEqual(len(tx1["items"]), 2)

        # Second purchase by the same physical person must still create a new transaction & ID
        r2 = self.bm.record_purchase(
            "The customer bought 4 kg Apple and 2 kg Cucumber."
        )
        self.assertTrue(r2["success"])
        tx2 = r2["transaction"]
        self.assertEqual(tx2["customer_name"], "Customer 2")
        self.assertEqual(tx2["customer_id"], "CUST-0002")
        self.assertNotEqual(tx1["transaction_id"], tx2["transaction_id"])
        self.assertEqual(len(tx2["items"]), 2)

        end_res = self.bm.end_sales_session(lang="en")
        self.assertTrue(end_res["success"])
        self.assertEqual(end_res["metrics"]["total_customers"], 2)
        self.assertEqual(end_res["metrics"]["num_transactions"], 2)

    def test_missing_price_clarification_does_not_consume_extra_ids(self):
        self.bm.start_sales_session(lang="en")

        r1 = self.bm.record_purchase("The customer bought 2 kg dragonfruit")
        self.assertFalse(r1["success"])
        self.assertTrue(r1.get("needs_clarification"))

        r2 = self.bm.record_purchase("50 EGP")
        self.assertTrue(r2["success"])
        tx1 = r2["transaction"]
        self.assertEqual(tx1["customer_name"], "Customer 1")
        self.assertEqual(tx1["customer_id"], "CUST-0001")
        self.assertEqual(tx1["total_amount"], 100.0)

        # Next purchase should be Customer 2, not Customer 3
        r3 = self.bm.record_purchase("The customer bought 1 kg tomatoes")
        self.assertTrue(r3["success"])
        self.assertEqual(r3["transaction"]["customer_name"], "Customer 2")
        self.assertEqual(r3["transaction"]["customer_id"], "CUST-0002")

        end_res = self.bm.end_sales_session(lang="en")
        self.assertEqual(end_res["metrics"]["total_customers"], 2)
        self.assertEqual(end_res["metrics"]["num_transactions"], 2)

    def test_arabic_consecutive_purchases_and_session_isolation(self):
        # Session 1
        self.bm.start_sales_session(lang="ar")
        r1 = self.bm.record_purchase("العميل اشترى 2 كيلو طماطم")
        self.assertTrue(r1["success"])
        self.assertEqual(r1["transaction"]["customer_id"], "CUST-0001")
        end1 = self.bm.end_sales_session(lang="ar")
        self.assertEqual(end1["metrics"]["total_customers"], 1)

        # Session 2: should only report Session 2 transactions, while Session 1 remains in DB
        self.bm.start_sales_session(lang="ar")
        r2 = self.bm.record_purchase("العميل اشترى 1 كيلو موز")
        self.assertTrue(r2["success"])
        self.assertEqual(r2["transaction"]["customer_id"], "CUST-0002")
        end2 = self.bm.end_sales_session(lang="ar")
        self.assertEqual(end2["metrics"]["total_customers"], 1)
        self.assertEqual(end2["metrics"]["num_transactions"], 1)
        self.assertEqual(len(self.db.get_all_transactions()), 2)


class TestSequentialCustomerIDs(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="voxy_seq_id_test_"))
        self.db_path = self.tmp_dir / "sales.db"
        self.db = SalesDatabase(self.db_path)
        self.bm = BusinessModeManager(
            db=self.db,
            report_dir=self.tmp_dir / "reports",
            accessible_report_dir=self.tmp_dir / "Downloads" / "VOXY_Reports",
        )

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_1_ids_continue_sequentially_across_sessions(self):
        self.bm.start_sales_session(lang="en")
        r1 = self.bm.record_purchase("Customer bought 1 tea at 10")
        r2 = self.bm.record_purchase("Customer bought 1 coffee at 20")
        self.bm.end_sales_session(lang="en")

        self.bm.start_sales_session(lang="en")
        r3 = self.bm.record_purchase("Customer bought 2 tea at 10")
        r4 = self.bm.record_purchase("Customer bought 1 coffee at 20")
        self.bm.end_sales_session(lang="en")

        self.bm.start_sales_session(lang="en")
        r5 = self.bm.record_purchase("Customer bought 1 tea at 10")
        self.bm.end_sales_session(lang="en")

        self.assertEqual(r1["transaction"]["customer_id"], "CUST-0001")
        self.assertEqual(r2["transaction"]["customer_id"], "CUST-0002")
        self.assertEqual(r3["transaction"]["customer_id"], "CUST-0003")
        self.assertEqual(r4["transaction"]["customer_id"], "CUST-0004")
        self.assertEqual(r5["transaction"]["customer_id"], "CUST-0005")

    def test_2_direct_db_calls_ignore_repeated_customer_number(self):
        tx1 = self.db.record_transaction(
            customer_name="Alice",
            items=[{"product_name": "tea", "quantity": 1, "unit_price": 10.0}],
            customer_number=1,
        )
        tx2 = self.db.record_transaction(
            customer_name="Bob",
            items=[{"product_name": "tea", "quantity": 1, "unit_price": 10.0}],
            customer_number=1,
        )
        tx3 = self.db.record_transaction(
            customer_name="Charlie",
            items=[{"product_name": "tea", "quantity": 1, "unit_price": 10.0}],
            customer_number=1,
            customer_id="CUST-0001",
        )
        self.assertEqual(tx1["customer_id"], "CUST-0001")
        self.assertEqual(tx2["customer_id"], "CUST-0002")
        self.assertEqual(tx3["customer_id"], "CUST-0003")
        self.assertEqual(tx1["customer_number"], 1)
        self.assertEqual(tx2["customer_number"], 2)
        self.assertEqual(tx3["customer_number"], 3)

    def test_3_ids_remain_sequential_after_reopening_db(self):
        tx1 = self.db.record_transaction(
            customer_name="First",
            items=[{"product_name": "tea", "quantity": 1, "unit_price": 10.0}],
        )
        self.assertEqual(tx1["customer_id"], "CUST-0001")

        reopened_db = SalesDatabase(self.db_path)
        tx2 = reopened_db.record_transaction(
            customer_name="Second",
            items=[{"product_name": "coffee", "quantity": 1, "unit_price": 20.0}],
        )
        self.assertEqual(tx2["customer_id"], "CUST-0002")

    def test_4_legacy_hex_ids_do_not_break_sequence(self):
        with self.db._connect() as conn:
            conn.execute(
                """
                INSERT INTO sales_transactions (
                    session_id, customer_id, customer_name, customer_number,
                    transaction_date, total_amount, currency
                ) VALUES (NULL, 'CUST-ABC123', 'Legacy', NULL, '2026-01-01T00:00:00', 10.0, 'EGP')
                """
            )
        tx = self.db.record_transaction(
            customer_name="Modern",
            items=[{"product_name": "tea", "quantity": 1, "unit_price": 10.0}],
        )
        self.assertEqual(tx["customer_id"], "CUST-0001")

    def test_5_every_successful_purchase_gets_one_new_id(self):
        self.bm.start_sales_session(lang="en")
        ids = []
        for _ in range(3):
            res = self.bm.record_purchase("1 tea at 10")
            self.assertTrue(res["success"])
            ids.append(res["transaction"]["customer_id"])
        self.assertEqual(ids, ["CUST-0001", "CUST-0002", "CUST-0003"])

    def test_6_missing_price_clarification_does_not_consume_id(self):
        self.bm.start_sales_session(lang="en")
        r1 = self.bm.record_purchase("1 unknownitem")
        self.assertTrue(r1.get("needs_clarification"))
        self.assertEqual(len(self.db.get_all_transactions()), 0)

        r2 = self.bm.record_purchase("15")
        self.assertTrue(r2["success"])
        self.assertEqual(r2["transaction"]["customer_id"], "CUST-0001")

        r3 = self.bm.record_purchase("1 tea at 10")
        self.assertTrue(r3["success"])
        self.assertEqual(r3["transaction"]["customer_id"], "CUST-0002")

    def test_7_session_reports_count_only_ended_session(self):
        self.bm.start_sales_session(lang="en")
        self.bm.record_purchase("1 tea at 10")
        self.bm.record_purchase("1 coffee at 20")
        end1 = self.bm.end_sales_session(lang="en")
        self.assertEqual(end1["metrics"]["num_transactions"], 2)

        self.bm.start_sales_session(lang="en")
        self.bm.record_purchase("1 tea at 10")
        end2 = self.bm.end_sales_session(lang="en")
        self.assertEqual(end2["metrics"]["num_transactions"], 1)

    def test_8_excel_export_isolated_temp_dir(self):
        import sales_excel
        self.db.record_transaction(
            customer_name="Tester",
            items=[{"product_name": "tea", "quantity": 1, "unit_price": 10.0}],
        )
        res = sales_excel.export_all_sales_files(self.db, base_dir=self.tmp_dir)
        self.assertTrue(res["success"])

    def test_9_get_customers_summary_sequential_ids(self):
        self.db.record_transaction(
            customer_name="Alice",
            items=[{"product_name": "tea", "quantity": 1, "unit_price": 10.0}],
        )
        self.db.record_transaction(
            customer_name="Bob",
            items=[{"product_name": "coffee", "quantity": 2, "unit_price": 15.0}],
        )
        summary = self.db.get_customers_summary()
        self.assertEqual(len(summary), 2)
        self.assertEqual(summary[0]["customer_id"], "CUST-0001")
        self.assertEqual(summary[0]["customer_name"], "Alice")
        self.assertEqual(summary[0]["total_transactions"], 1)
        self.assertEqual(summary[0]["total_purchases"], 10.0)
        self.assertEqual(summary[1]["customer_id"], "CUST-0002")
        self.assertEqual(summary[1]["customer_name"], "Bob")
        self.assertEqual(summary[1]["total_transactions"], 1)
        self.assertEqual(summary[1]["total_purchases"], 30.0)


class TestSalesReportingAnalytics(unittest.TestCase):
    """Tests for independent Sales Reporting & Analytics mode."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "sales.db"
        self.report_dir = Path(self.tmp.name) / "reports"
        self.acc_dir = Path(self.tmp.name) / "accessible"
        self.biz_dir = Path(self.tmp.name) / "biz"
        self.db = SalesDatabase(self.db_path)
        self.mgr = BusinessModeManager(
            db=self.db,
            report_dir=self.report_dir,
            accessible_report_dir=self.acc_dir,
        )
        # Seed multi-session historical data
        s1 = self.db.start_session("2026-12-01T09:00:00")
        self.db.record_transaction(
            customer_name="C1",
            items=[{"product_name": "Apple", "quantity": 2, "unit_price": 40.0}],
            session_id=s1,
            transaction_date="2026-12-01T10:00:00",
        )
        self.db.end_session(s1, "2026-12-01T18:00:00")

        s2 = self.db.start_session("2026-12-03T09:00:00")
        self.db.record_transaction(
            customer_name="C2",
            items=[{"product_name": "Banana", "quantity": 3, "unit_price": 20.0}],
            session_id=s2,
            transaction_date="2026-12-03T11:00:00",
        )
        self.db.end_session(s2, "2026-12-03T18:00:00")

        s3 = self.db.start_session("2026-11-15T09:00:00")
        self.db.record_transaction(
            customer_name="C3",
            items=[{"product_name": "Orange", "quantity": 5, "unit_price": 10.0}],
            session_id=s3,
            transaction_date="2026-11-15T12:00:00",
        )
        self.db.end_session(s3, "2026-11-15T18:00:00")

    def tearDown(self):
        self.tmp.cleanup()

    def test_1_last_7_days_report_without_sales_mode(self):
        from datetime import date
        self.assertFalse(self.mgr.active)
        res = self.mgr.generate_sales_report("Generate a sales report for the last week", lang="en", today=date(2026, 12, 8))
        self.assertTrue(res["success"])
        self.assertFalse(self.mgr.active)
        self.assertEqual(res["metrics"]["num_transactions"], 1)
        self.assertEqual(res["metrics"]["total_revenue"], 60.0)
        self.assertTrue(Path(res["report_path"]).exists())

    def test_2_last_15_days_report(self):
        from datetime import date
        res = self.mgr.generate_sales_report("عايزة تقرير آخر 15 يوم", lang="ar", today=date(2026, 12, 8))
        self.assertTrue(res["success"])
        self.assertEqual(res["metrics"]["num_transactions"], 2)
        self.assertEqual(res["metrics"]["total_revenue"], 140.0)

    def test_3_previous_calendar_month_report(self):
        from datetime import date
        res = self.mgr.generate_sales_report("الشهر اللي فات", lang="ar", today=date(2026, 12, 8))
        self.assertTrue(res["success"])
        self.assertEqual(res["metrics"]["num_transactions"], 1)
        self.assertEqual(res["metrics"]["total_revenue"], 50.0)

    def test_4_named_month_and_year_report(self):
        from datetime import date
        res = self.mgr.generate_sales_report("Generate a report for December 2026", lang="en", today=date(2026, 12, 8))
        self.assertTrue(res["success"])
        self.assertEqual(res["metrics"]["num_transactions"], 2)
        self.assertEqual(res["metrics"]["total_revenue"], 140.0)

    def test_5_comparison_between_two_months(self):
        from datetime import date
        res = self.mgr.generate_comparison_report("Compare November 2026 and December 2026", lang="en", today=date(2026, 12, 8))
        self.assertTrue(res["success"])
        comp = res["comparison"]
        self.assertEqual(comp["metrics_a"]["total_revenue"], 50.0)
        self.assertEqual(comp["metrics_b"]["total_revenue"], 140.0)
        self.assertEqual(comp["revenue_diff"], 90.0)
        self.assertEqual(comp["revenue_pct_change"], 180.0)
        self.assertTrue(Path(res["report_path"]).exists())

    def test_6_no_sales_in_period(self):
        from datetime import date
        res = self.mgr.generate_sales_report("Generate a report for January 2027", lang="en", today=date(2026, 12, 8))
        self.assertTrue(res["success"])
        self.assertTrue(res.get("empty"))
        self.assertIn("No completed sales", res["message"])

    def test_7_incomplete_or_cancelled_excluded_and_no_duplicates(self):
        from sales_report import compute_period_metrics
        txs = [
            {"transaction_id": 1, "transaction_date": "2026-12-01T10:00:00", "total_amount": 40.0, "status": "completed", "items": [{"product_name": "Apple", "quantity": 1, "unit_price": 40.0, "line_total": 40.0}]},
            {"transaction_id": 1, "transaction_date": "2026-12-01T10:00:00", "total_amount": 40.0, "status": "completed", "items": [{"product_name": "Apple", "quantity": 1, "unit_price": 40.0, "line_total": 40.0}]},
            {"transaction_id": 2, "transaction_date": "2026-12-01T11:00:00", "total_amount": 99.0, "status": "cancelled", "items": [{"product_name": "Banana", "quantity": 1, "unit_price": 99.0, "line_total": 99.0}]},
        ]
        m = compute_period_metrics(txs, {"label_en": "Test"})
        self.assertEqual(m["num_transactions"], 1)
        self.assertEqual(m["total_revenue"], 40.0)

    def test_8_historical_unit_prices_unchanged_after_catalog_update(self):
        from datetime import date
        self.db.add_or_update_product("Apple", 999.0, is_demo_price=0)
        res = self.mgr.generate_sales_report("Generate a report for December 2026", lang="en", today=date(2026, 12, 8))
        self.assertEqual(res["metrics"]["total_revenue"], 140.0)

    def test_9_arabic_and_english_command_understanding(self):
        engine = CommandUnderstanding(api_key="test-key")
        r_ar = engine.understand("اعملي تقرير مبيعات آخر أسبوع")
        self.assertEqual(r_ar["intent"], "sales_generate_report")
        r_en = engine.understand("Generate a sales report for the last week")
        self.assertEqual(r_en["intent"], "sales_generate_report")
        r_cmp = engine.understand("قارنلي مبيعات ديسمبر ويناير")
        self.assertEqual(r_cmp["intent"], "sales_compare_reports")

    def test_10_report_generation_does_not_modify_db(self):
        from datetime import date
        before = self.db.get_all_transactions()
        self.mgr.generate_sales_report("Generate a complete sales report", lang="en", today=date(2026, 12, 8))
        after = self.db.get_all_transactions()
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
