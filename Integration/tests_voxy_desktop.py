"""Comprehensive offline + OCR + desktop-backend tests for Voxy desktop control.

Run: python3 -m unittest tests_voxy_desktop -v
"""

import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def _install_stubs():
    for name in (
        "numpy", "sounddevice", "soundfile", "groq",
        "pyautogui", "dotenv", "openwakeword", "openwakeword.model"
    ):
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
            elif name == "openwakeword.model":
                mod.Model = type("Model", (), {})
            sys.modules[name] = mod


_install_stubs()
sys.path.insert(0, str(HERE))

import command_understanding as cu  # noqa: E402
import execution                    # noqa: E402
import screen_control               # noqa: E402
import voxy_actions                 # noqa: E402
import voxy_firefox                 # noqa: E402
from security import SecurityManager  # noqa: E402


class ScreenControlBackendTests(unittest.TestCase):
    def test_wayland_ydotool_commands(self):
        calls = []

        def fake_run_ydotool(args, input_text=None, timeout=10):
            calls.append((args, input_text))
            return True, "ok"

        with mock.patch.object(screen_control, "session_type", return_value="wayland"), \
             mock.patch.object(screen_control, "_run_ydotool", side_effect=fake_run_ydotool), \
             mock.patch.object(screen_control.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}"):
            ok, _ = screen_control.move_mouse(320, 240)
            self.assertTrue(ok)
            ok, _ = screen_control.move_mouse_relative(50, -25)
            self.assertTrue(ok)
            ok, _ = screen_control.click_xy(100, 200, button="left", double=True)
            self.assertTrue(ok)
            ok, _ = screen_control.click_here(button="right", double=False)
            self.assertTrue(ok)
            ok, _ = screen_control.scroll_screen("down", 3)
            self.assertTrue(ok)
            ok, _ = screen_control.scroll_screen("top")
            self.assertTrue(ok)
            ok, _ = screen_control.hotkey("ctrl", "t")
            self.assertTrue(ok)
            ok, _ = screen_control.type_text_desktop("python tutorials")
            self.assertTrue(ok)

        self.assertIn((["mousemove", "--absolute", "-x", "320", "-y", "240"], None), calls)
        self.assertIn((["mousemove", "-x", "50", "-y", "-25"], None), calls)
        self.assertIn((["click", "-r", "2", "0xC0"], None), calls)
        self.assertIn((["click", "0xC1"], None), calls)
        self.assertIn((["mousemove", "--wheel", "-x", "0", "-y", "-3"], None), calls)
        self.assertIn((["key", "102:1", "102:0"], None), calls)
        self.assertIn((["key", "29:1", "20:1", "20:0", "29:0"], None), calls)
        self.assertIn((["type", "-f", "-"], "python tutorials"), calls)

    def test_tesseract_cli_ocr_finds_rendered_text(self):
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (600, 200), "white")
        draw = ImageDraw.Draw(img)
        draw.text((40, 40), "Comments", fill="black")
        draw.text((40, 120), "Subscribe", fill="black")

        ctrl = screen_control.ScreenController(langs="eng")
        matches, _ = ctrl.find_text("Comments", image=img)
        self.assertTrue(matches, "Expected Tesseract CLI OCR to find 'Comments' in generated image")


class SecurityDesktopTests(unittest.TestCase):
    def setUp(self):
        self.sec = SecurityManager()

    def test_allows_new_desktop_intents(self):
        for payload in (
            {"intent": "mouse_move", "action": "right", "amount": 100},
            {"intent": "browser_tab", "action": "new"},
            {"intent": "browser_tab", "action": "switch", "target": "2"},
            {"intent": "press_key", "key": "ctrl+c"},
            {"intent": "scroll", "action": "bottom", "amount": None},
        ):
            ok, msg = self.sec.validate_actions(payload)
            self.assertTrue(ok, f"Expected valid for {payload}, got: {msg}")

    def test_blocks_dangerous_shortcuts(self):
        for bad in ("ctrl+alt+del", "ctrl+alt+f2", "super+l"):
            ok, _ = self.sec.validate_actions({"intent": "press_key", "key": bad})
            self.assertFalse(ok, f"Expected {bad} to be blocked")


class BilingualWorkflowUnderstandingTests(unittest.TestCase):
    def setUp(self):
        self.cu = cu.CommandUnderstanding(api_key="test-key")

    def test_english_youtube_workflow_context_and_fast_paths(self):
        # Simulate YouTube already opened in context
        self.cu.conversation_context["last_intent"] = "open_website"
        self.cu.conversation_context["last_website"] = "youtube"

        r_search = self.cu.understand("search for Python tutorials")
        self.assertEqual(r_search["intent"], "search_video")
        self.assertEqual(r_search["query"], "python tutorials")

        r_first = self.cu.understand("click the first video")
        self.assertEqual(r_first["intent"], "select_search_result")
        self.assertEqual(r_first["selection"], 1)

        r_scroll_lit = self.cu.understand("scroll down a little")
        self.assertEqual(r_scroll_lit["intent"], "scroll")
        self.assertEqual(r_scroll_lit["action"], "down")
        self.assertEqual(r_scroll_lit["amount"], 2)

        r_comments = self.cu.understand("click the comments section")
        self.assertEqual(r_comments["intent"], "click_element")
        self.assertEqual(r_comments["target"], "comments")

        r_bottom = self.cu.understand("scroll to the bottom")
        self.assertEqual(r_bottom["intent"], "scroll")
        self.assertEqual(r_bottom["action"], "bottom")

        r_back = self.cu.understand("go back")
        self.assertEqual(r_back["intent"], "go_back")

        r_new_tab = self.cu.understand("open a new tab")
        self.assertEqual(r_new_tab["intent"], "browser_tab")
        self.assertEqual(r_new_tab["action"], "new")

        r_switch = self.cu.understand("switch between tabs")
        self.assertEqual(r_switch["intent"], "browser_tab")
        self.assertEqual(r_switch["action"], "next")

    def test_arabic_workflow_fast_paths(self):
        self.cu.conversation_context["last_intent"] = "open_website"
        self.cu.conversation_context["last_website"] = "youtube"

        r_search = self.cu.understand("ابحث عن دروس بايثون")
        self.assertEqual(r_search["intent"], "search_video")
        self.assertIn("بايثون", r_search["query"])

        r_first = self.cu.understand("افتح أول فيديو")
        self.assertEqual(r_first["intent"], "select_search_result")
        self.assertEqual(r_first["selection"], 1)

        r_scroll = self.cu.understand("انزل شوية")
        self.assertEqual(r_scroll["intent"], "scroll")
        self.assertEqual(r_scroll["amount"], 2)

        r_comments = self.cu.understand("افتح التعليقات")
        self.assertEqual(r_comments["intent"], "click_element")
        self.assertEqual(r_comments["target"], "comments")

        r_bottom = self.cu.understand("انزل لآخر الصفحة")
        self.assertEqual(r_bottom["intent"], "scroll")
        self.assertEqual(r_bottom["action"], "bottom")

        r_back = self.cu.understand("ارجع")
        self.assertEqual(r_back["intent"], "go_back")

        r_new_tab = self.cu.understand("افتح تاب جديد")
        self.assertEqual(r_new_tab["intent"], "browser_tab")
        self.assertEqual(r_new_tab["action"], "new")

        r_next_tab = self.cu.understand("التاب اللي بعده")
        self.assertEqual(r_next_tab["intent"], "browser_tab")
        self.assertEqual(r_next_tab["action"], "next")

        r_tab2 = self.cu.understand("روح للتاب التاني")
        self.assertEqual(r_tab2["intent"], "browser_tab")
        self.assertEqual(r_tab2["action"], "switch")
        self.assertEqual(r_tab2["target"], "2")

    def test_mouse_click_and_shortcuts_arabic_english(self):
        self.assertEqual(self.cu.understand("double click")["action"], "double")
        self.assertEqual(self.cu.understand("دبل كليك")["action"], "double")
        self.assertEqual(self.cu.understand("right click")["action"], "right")
        self.assertEqual(self.cu.understand("كليك يمين")["action"], "right")
        self.assertEqual(self.cu.understand("move mouse right 150")["intent"], "mouse_move")
        self.assertEqual(self.cu.understand("حرك الماوس يمين 200")["intent"], "mouse_move")
        self.assertEqual(self.cu.understand("copy")["key"], "ctrl+c")
        self.assertEqual(self.cu.understand("انسخ")["key"], "ctrl+c")
        self.assertEqual(self.cu.understand("paste")["key"], "ctrl+v")
        self.assertEqual(self.cu.understand("press enter")["key"], "enter")


class ExecutorDesktopTests(unittest.TestCase):
    def setUp(self):
        self.exec = execution.LinuxExecutor()

    def test_firefox_launch_includes_marionette(self):
        launched = []

        class DummyProc:
            def poll(self):
                return 0

        def fake_popen(cmd, **kwargs):
            launched.append(cmd)
            return DummyProc()

        with mock.patch.object(self.exec, "_find_installed_desktop_app", return_value=["/usr/bin/firefox"]), \
             mock.patch.object(self.exec, "get_live_open_state", return_value=[]), \
             mock.patch.object(self.exec, "_wait_until_new_window_or_app_opens", return_value=True), \
             mock.patch.object(execution.subprocess, "Popen", side_effect=fake_popen):
            ok, _ = self.exec.open_application("firefox")
            self.assertTrue(ok)
            self.assertIn("--marionette", launched[0])

    def test_browser_tab_and_press_key_fallback(self):
        sent = []
        with mock.patch.object(voxy_actions, "_firefox_module", return_value=None), \
             mock.patch.object(execution, "sc_hotkey", side_effect=lambda *k: (sent.append(k) or (True, "ok"))):
            res_new = self.exec.execute_one({"intent": "browser_tab", "action": "new"})
            self.assertTrue(res_new["success"])
            res_next = self.exec.execute_one({"intent": "browser_tab", "action": "next"})
            self.assertTrue(res_next["success"])
            res_copy = self.exec.execute_one({"intent": "press_key", "key": "انسخ"})
            self.assertTrue(res_copy["success"])

        self.assertEqual(sent, [("ctrl", "t"), ("ctrl", "tab"), ("ctrl", "c")])


if __name__ == "__main__":
    unittest.main()
