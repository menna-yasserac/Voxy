"""Offline tests for the Voxy upgrade (no mic, display, Firefox or API key needed).

Run:  python3 -m unittest tests_voxy_upgrade -v
Optional regression comparison: set VOXY_ORIGINAL_DIR to an untouched copy.
"""

import importlib.util
import os
import sys
import types
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ORIGINAL = Path(os.environ.get("VOXY_ORIGINAL_DIR", "")) if os.environ.get("VOXY_ORIGINAL_DIR") else None


def _install_stubs():
    """Stub hardware / network modules that cannot exist on a build machine."""
    for name in ("sounddevice", "soundfile", "groq", "pyautogui"):
        if name in sys.modules:
            continue
        try:
            __import__(name)
        except Exception:
            mod = types.ModuleType(name)
            if name == "groq":
                mod.Groq = type("Groq", (), {"__init__": lambda self, *a, **k: None})
            if name == "sounddevice":
                mod._terminate = lambda: None
                mod._initialize = lambda: None
            sys.modules[name] = mod


_install_stubs()
sys.path.insert(0, str(HERE))

import command_understanding as cu          # noqa: E402
import execution                            # noqa: E402
import voxy_actions                         # noqa: E402
import voxy_firefox                         # noqa: E402

# Safety net: no test in this file may ever start or attach to a real Firefox.
voxy_firefox.FirefoxController._launch_firefox = lambda self, url=None: False
import voxy_calc                            # noqa: E402
from security import SecurityManager        # noqa: E402


# ----------------------------------------------------------------------
# 1. spoken maths (Arabic / Egyptian / English / mixed)
# ----------------------------------------------------------------------
class SpokenMathTests(unittest.TestCase):
    def expr(self, text):
        plan = voxy_calc.parse_spoken_math(text)
        return None if plan is None else plan["expr"]

    def test_english(self):
        self.assertEqual(self.expr("Multiply 2000 by 5"), "2000*5")
        self.assertEqual(self.expr("divide 100 by 4"), "100/4")
        self.assertEqual(self.expr("subtract 5 from 20"), "20-5")
        self.assertEqual(self.expr("add 100 to 50"), "100+50")
        self.assertEqual(self.expr("what is 12 plus 30"), "12+30")
        self.assertEqual(self.expr("2.5 times 4"), "2.5*4")

    def test_arabic_and_egyptian_with_arabic_digits(self):
        self.assertEqual(self.expr("اضرب ٢٠٠٠ في ٥"), "2000*5")
        self.assertEqual(self.expr("اقسم ١٠٠ على ٤"), "100/4")
        self.assertEqual(self.expr("اطرح ٥ من ٢٠"), "20-5")
        self.assertEqual(self.expr("احسب ٧ زائد ٣"), "7+3")
        self.assertEqual(self.expr("١٠ ناقص ٤"), "10-4")
        self.assertEqual(self.expr("اضرب ٢٫٥ في ٤"), "2.5*4")

    def test_mixed(self):
        self.assertEqual(self.expr("اضرب 2000 في 5 please"), "2000*5")   # trailing filler tolerated
        self.assertEqual(self.expr("calculate ٢ plus ٣"), "2+3")
        self.assertEqual(self.expr("multiply ٢٠٠٠ by ٥"), "2000*5")      # English verb, Arabic digits
        self.assertEqual(self.expr("ممكن تحسبلي 7 زائد 3"), None)         # unknown verb: left to the LLM

    def test_symbols_parentheses_multistep(self):
        self.assertEqual(self.expr("(2+3)*4"), "(2+3)*4")
        self.assertEqual(self.expr("2 + 3 * 4"), "2+3*4")
        self.assertEqual(voxy_calc.evaluate("(2+3)*4"), Decimal(20))
        self.assertEqual(voxy_calc.evaluate("2+3*4"), Decimal(14))

    def test_followups_use_previous(self):
        for phrase, expect in (("add 100", "ans+100"), ("زود عليهم ١٠٠", "ans+100"),
                               ("subtract 5", "ans-5"), ("اضرب في ٣", "ans*3"),
                               ("divide it by 2", "ans/2")):
            plan = voxy_calc.parse_spoken_math(phrase)
            self.assertIsNotNone(plan, phrase)
            self.assertTrue(plan["uses_previous"], phrase)
            self.assertEqual(plan["expr"], expect, phrase)
        self.assertEqual(voxy_calc.evaluate("ans+100", previous="10000"), Decimal(10100))

    def test_not_maths(self):
        for phrase in ("open calculator", "افتح الآلة الحاسبة", "write hello", "scroll down",
                       "open youtube", "اكتب صباح الخير", ""):
            self.assertIsNone(voxy_calc.parse_spoken_math(phrase), phrase)

    def test_clear_words(self):
        self.assertTrue(voxy_calc.is_clear_command("Clear."))
        self.assertTrue(voxy_calc.is_clear_command("امسح"))
        self.assertFalse(voxy_calc.is_clear_command("clear the cache"))

    def test_decimal_precision_and_errors(self):
        self.assertEqual(voxy_calc.format_number(voxy_calc.evaluate("0.1+0.2")), "0.3")
        self.assertEqual(voxy_calc.format_number(voxy_calc.evaluate("10/4")), "2.5")
        self.assertEqual(voxy_calc.format_number(voxy_calc.evaluate("2000*5")), "10000")
        with self.assertRaises(ZeroDivisionError):
            voxy_calc.evaluate("5/0")
        with self.assertRaises(ValueError):
            voxy_calc.evaluate("ans+1", previous=None)

    def test_evaluator_rejects_code(self):
        for bad in ("__import__('os').system('id')", "2**99999999", "open('x')", "1;2"):
            with self.assertRaises((ValueError, SyntaxError)):
                voxy_calc.evaluate(bad)


# ----------------------------------------------------------------------
# 2. understanding fast path (+ regression against the original)
# ----------------------------------------------------------------------
def _engine(module, last_intent=None):
    engine = module.CommandUnderstanding(api_key="x") \
        if "api_key" in module.CommandUnderstanding.__init__.__code__.co_varnames \
        else module.CommandUnderstanding()
    if last_intent:
        engine.conversation_context["last_intent"] = last_intent
    return engine


class FastPathTests(unittest.TestCase):
    def fp(self, text, last_intent=None):
        return _engine(cu, last_intent)._try_fast_path(text)

    def test_scroll_sizes_and_edges(self):
        cases = {
            "scroll down a little": ("down", 2), "انزل شوية": ("down", 2),
            "انزل مسافة صغيرة": ("down", 2), "انزل لتحت شوية": ("down", 2),
            "scroll up a bit": ("up", 2), "اطلع شوية": ("up", 2),
            "scroll down more": ("down", 10), "انزل أكتر": ("down", 10), "انزل اكتر": ("down", 10),
            "scroll to the top": ("top", None), "روح لأول الصفحة": ("top", None),
            "scroll to the bottom": ("bottom", None), "روح لآخر الصفحة": ("bottom", None),
        }
        for phrase, (direction, amount) in cases.items():
            res = self.fp(phrase)
            self.assertIsNotNone(res, phrase)
            self.assertEqual((res["intent"], res["action"], res["amount"]),
                             ("scroll", direction, amount), phrase)

    def test_small_and_large_scroll_differ(self):
        self.assertLess(self.fp("scroll down a little")["amount"], self.fp("scroll down")["amount"])
        self.assertGreater(self.fp("scroll down more")["amount"], self.fp("scroll down")["amount"])

    def test_math_fast_path_and_context_gating(self):
        res = self.fp("Multiply 2000 by 5")
        self.assertEqual((res["intent"], res["text"]), ("calculate", "Multiply 2000 by 5"))
        self.assertEqual(self.fp("اضرب ٢٠٠٠ في ٥")["intent"], "calculate")
        # bare follow-ups only count right after a calculation
        self.assertIsNone(self.fp("add 100"))
        self.assertEqual(self.fp("add 100", last_intent="calculate")["intent"], "calculate")
        self.assertEqual(self.fp("زود عليهم ١٠٠", last_intent="calculate")["intent"], "calculate")
        self.assertIsNone(self.fp("clear"))
        self.assertEqual(self.fp("clear", last_intent="calculate")["action"], "clear")

    def test_non_math_still_goes_to_llm(self):
        for phrase in ("open calculator", "افتح الآلة الحاسبة", "open youtube", "افتح يوتيوب",
                       "search for python tutorials", "اكتب صباح الخير"):
            self.assertIsNone(self.fp(phrase), phrase)

    @unittest.skipUnless(ORIGINAL and (ORIGINAL / "command_understanding.py").exists(),
                         "set VOXY_ORIGINAL_DIR to compare against the original")
    def test_regression_old_fast_paths_unchanged(self):
        spec = importlib.util.spec_from_file_location("cu_original", ORIGINAL / "command_understanding.py")
        old = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(old)
        old_engine, new_engine = _engine(old), _engine(cu)
        phrases = ["scroll down", "انزل تحت", "انزل لتحت", "scroll up", "اطلع فوق", "اطلع لفوق",
                   "go back", "ارجع", "رجوع", "mute", "unmute", "اكتم الصوت", "increase volume",
                   "وطي الصوت", "click here", "دوس هنا", "open youtube", "hello", "افتح فايرفوكس"]
        for phrase in phrases:
            self.assertEqual(old_engine._try_fast_path(phrase), new_engine._try_fast_path(phrase), phrase)

    def test_calculate_survives_normalisation(self):
        action = _engine(cu)._normalize_action({"intent": "calculate", "text": "2+3"})
        self.assertEqual(action["intent"], "calculate")


# ----------------------------------------------------------------------
# 3. security
# ----------------------------------------------------------------------
class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.sec = SecurityManager()

    def test_calculate_and_new_scroll_modes_allowed(self):
        for action in ({"intent": "calculate", "text": "2000*5"},
                       {"intent": "calculate", "action": "clear"},
                       {"intent": "scroll", "action": "top"},
                       {"intent": "scroll", "action": "bottom"}):
            self.assertTrue(self.sec.validate_actions({"actions": [action]})[0], action)

    def test_still_blocked(self):
        for action in ({"intent": "run_shell", "target": "ls"}, {"intent": "shutdown"},
                       {"intent": "type_text", "text": "sudo rm -rf /"},
                       {"intent": "calculate", "text": "x" * 6000}):
            self.assertFalse(self.sec.validate_actions({"actions": [action]})[0], action)


# ----------------------------------------------------------------------
# 4. executor level, with a fake desktop
# ----------------------------------------------------------------------
class FakeDesktop:
    """Minimal fake of wmctrl/xprop/pyautogui driving LinuxExecutor helpers."""

    def __init__(self, windows, active=None):
        self.windows = windows            # list of dict(window_id,wm_class,title)
        self.active = active
        self.keys = []
        self.typed = []
        self.after_nav_title = None       # set to simulate a page load
        self.pg = types.SimpleNamespace(
            FAILSAFE=False,
            press=lambda k: self.keys.append(("press", k)),
            hotkey=lambda *k: self._hotkey(k),
            write=lambda t, interval=0: self.typed.append(t),
            scroll=lambda n: self.keys.append(("scroll", n)),
        )

    def _hotkey(self, keys):
        self.keys.append(("hotkey",) + tuple(keys))

    def run_command(self, cmd, timeout=15):
        if cmd[0] == "xprop":
            out = f"_NET_ACTIVE_WINDOW(WINDOW): window id # {self.active or '0x0'}\n"
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        if cmd[:2] == ["wmctrl", "-ia"]:
            self.active = cmd[2]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    def get_live_open_state(self):
        if self.after_nav_title and ("press", "enter") in self.keys:
            for w in self.windows:
                if "firefox" in w["wm_class"]:
                    w["title"] = self.after_nav_title
        return [dict(w, pid="1", comm="", args="") for w in self.windows]


def _patched(fake):
    return mock.patch.multiple(
        voxy_actions,
        _pyautogui=lambda: fake.pg,
        time=SimpleNamespace(sleep=lambda s: None, time=__import__("time").time),
    ), mock.patch("shutil.which", lambda name: "/usr/bin/" + name)


class ActionTests(unittest.TestCase):
    def setUp(self):
        # These tests cover the X11 fallback only; keep the Marionette path out of them.
        patcher = mock.patch.object(voxy_actions, "_marionette_navigate", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_with(self, fake, fn, *args, **kwargs):
        patch_a, patch_b = _patched(fake)
        with patch_a, patch_b:
            return fn(fake, *args, **kwargs)

    def test_calculator_reuses_window_types_and_follows_up(self):
        calc = {"window_id": "0x100", "wm_class": "gnome-calculator.gnome-calculator", "title": "Calculator"}
        fake = FakeDesktop([calc], active="0x1")
        fake.open_application = lambda name: self.fail("must reuse the running calculator")
        ok, msg = self.run_with(fake, voxy_actions.calculate, "اضرب ٢٠٠٠ في ٥")
        self.assertTrue(ok, msg)
        self.assertEqual(msg, "2000*5 = 10000")
        self.assertEqual(fake.typed, ["2000*5"])
        self.assertIn(("press", "enter"), fake.keys)
        self.assertEqual(fake.active, "0x100")

        ok, msg = self.run_with(fake, voxy_actions.calculate, "زود عليهم ١٠٠")
        self.assertTrue(ok, msg)
        self.assertEqual(fake.typed[-1], "10000+100")
        self.assertEqual(msg, "10000+100 = 10100")

        fake.keys.clear()
        ok, msg = self.run_with(fake, voxy_actions.calculate, "", action="clear")
        self.assertTrue(ok)
        self.assertEqual(fake._voxy_calc_state["last_result"], None)
        self.assertIn(("press", "escape"), fake.keys)

    def test_calculator_followup_without_previous_asks(self):
        calc = {"window_id": "0x100", "wm_class": "gnome-calculator", "title": "Calculator"}
        fake = FakeDesktop([calc], active="0x100")
        ok, msg = self.run_with(fake, voxy_actions.calculate, "add 100")
        self.assertEqual(ok, "clarification")
        self.assertEqual(fake.typed, [])

    def test_calculator_reports_failure_when_focus_cannot_be_verified(self):
        calc = {"window_id": "0x100", "wm_class": "gnome-calculator", "title": "Calculator"}
        fake = FakeDesktop([calc], active="0x1")
        fake.run_command = lambda cmd, timeout=15: (
            SimpleNamespace(returncode=0, stdout="_NET_ACTIVE_WINDOW(WINDOW): window id # 0x1", stderr="")
            if cmd[0] == "xprop" else SimpleNamespace(returncode=0, stdout="", stderr=""))
        ok, msg = self.run_with(fake, voxy_actions.calculate, "multiply 2 by 3")
        self.assertFalse(ok)
        self.assertEqual(fake.typed, [])
        self.assertIn("front", msg)

    def test_division_by_zero_is_reported(self):
        calc = {"window_id": "0x100", "wm_class": "gnome-calculator", "title": "Calculator"}
        fake = FakeDesktop([calc], active="0x100")
        ok, msg = self.run_with(fake, voxy_actions.calculate, "divide 5 by 0")
        self.assertFalse(ok)
        self.assertIn("zero", msg)

    def test_firefox_reuses_active_tab_and_verifies_title(self):
        ff = {"window_id": "0x200", "wm_class": "navigator.firefox", "title": "Mozilla Firefox"}
        fake = FakeDesktop([ff], active="0x200")
        fake.after_nav_title = "YouTube — Mozilla Firefox"
        result = self.run_with(fake, voxy_actions.navigate_active_firefox_tab, "https://www.youtube.com")
        self.assertTrue(result[0])
        self.assertIn("current Firefox tab", result[1])
        self.assertIn("YouTube", result[1])
        self.assertIn(("hotkey", "ctrl", "l"), fake.keys)
        self.assertNotIn(("hotkey", "ctrl", "t"), fake.keys)       # never opens a new tab
        self.assertEqual(fake.typed, ["https://www.youtube.com"])

    def test_firefox_is_honest_when_load_not_confirmed(self):
        ff = {"window_id": "0x200", "wm_class": "navigator.firefox", "title": "Mozilla Firefox"}
        fake = FakeDesktop([ff], active="0x200")
        patch_a, patch_b = _patched(fake)
        with patch_a, patch_b, mock.patch.object(voxy_actions.time, "time", side_effect=[0, 0, 100, 100]):
            result = voxy_actions.navigate_active_firefox_tab(fake, "https://example.org", timeout=1)
        self.assertIn("could not confirm", result[1])

    def test_firefox_not_running_returns_none_for_fallback(self):
        fake = FakeDesktop([{"window_id": "0x1", "wm_class": "gedit", "title": "x"}])
        self.assertIsNone(self.run_with(fake, voxy_actions.navigate_active_firefox_tab, "https://a.b"))


class ExecutorIntegrationTests(unittest.TestCase):
    def setUp(self):
        with mock.patch.object(execution.LinuxExecutor, "clear_auto_save", lambda self: None):
            self.ex = execution.LinuxExecutor()
        self.ex.atspi = None
        self.ex.screen = None

    def test_calculate_intent_is_routed_through_security_and_executor(self):
        with mock.patch.object(execution.voxy_actions, "calculate", return_value=(True, "2*3 = 6")) as calc:
            out = self.ex.execute_actions({"intent": "calculate", "text": "multiply 2 by 3"})
        self.assertTrue(out["success"], out)
        calc.assert_called_once()
        self.assertEqual(calc.call_args[0][1], "multiply 2 by 3")

    def test_scroll_top_bottom_and_original_down(self):
        fake = FakeDesktop([])
        with mock.patch.object(execution, "pyautogui", fake.pg), \
                mock.patch.object(execution, "PYAUTOGUI_AVAILABLE", True):
            self.assertEqual(self.ex.scroll("top"), (True, "Scrolled to the top."))
            self.assertEqual(self.ex.scroll("bottom"), (True, "Scrolled to the bottom."))
            self.ex.scroll("down", 2)
            self.ex.scroll("down", 10)
        self.assertIn(("press", "home"), fake.keys)
        self.assertIn(("press", "end"), fake.keys)
        scrolls = [k[1] for k in fake.keys if k[0] == "scroll"]
        self.assertEqual(scrolls, [-6, -30])          # little < more; sign = down (original behaviour)

    def test_open_website_reuses_tab_when_possible(self):
        with mock.patch.object(execution.voxy_actions, "navigate_active_firefox_tab",
                               return_value=(True, "Opened in the current Firefox tab")) as nav, \
                mock.patch.object(execution.subprocess, "Popen") as popen, \
                mock.patch.object(self.ex, "_resolve_website", return_value=("https://www.youtube.com", "test")), \
                mock.patch.object(self.ex, "_find_installed_desktop_app", return_value=None), \
                mock.patch.object(execution, "which", lambda n: "/usr/bin/firefox"):
            ok, msg = self.ex.open_website("youtube")
        self.assertTrue(ok)
        nav.assert_called_once()
        popen.assert_not_called()                      # no new Firefox process / tab

    def test_open_website_falls_back_to_original_launch(self):
        with mock.patch.object(execution.voxy_actions, "navigate_active_firefox_tab", return_value=None), \
                mock.patch.object(execution.subprocess, "Popen") as popen, \
                mock.patch.object(self.ex, "_resolve_website", return_value=("https://www.youtube.com", "test")), \
                mock.patch.object(self.ex, "_find_installed_desktop_app", return_value=None), \
                mock.patch.object(self.ex, "get_live_open_state", return_value=[]), \
                mock.patch.object(self.ex, "_wait_until_new_window_or_app_opens", return_value=True), \
                mock.patch.object(self.ex, "_focus_browser_window", return_value=True), \
                mock.patch.object(execution, "which", lambda n: "/usr/bin/firefox"):
            ok, _ = self.ex.open_website("youtube")
        self.assertTrue(ok)
        popen.assert_called_once()
        self.assertEqual(popen.call_args[0][0], ["/usr/bin/firefox", "https://www.youtube.com"])

    @unittest.skipUnless(ORIGINAL and (ORIGINAL / "execution.py").exists(),
                         "set VOXY_ORIGINAL_DIR to compare against the original")
    def test_regression_original_scroll_down_up_unchanged(self):
        spec = importlib.util.spec_from_file_location("execution_original", ORIGINAL / "execution.py")
        old = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(old)
        with mock.patch.object(old.LinuxExecutor, "clear_auto_save", lambda self: None):
            old_ex = old.LinuxExecutor()
        results = []
        for module, ex in ((old, old_ex), (execution, self.ex)):
            fake = FakeDesktop([])
            with mock.patch.object(module, "pyautogui", fake.pg), mock.patch.object(module, "PYAUTOGUI_AVAILABLE", True):
                msgs = [ex.scroll("down", 4), ex.scroll("up", 4), ex.scroll("فوق", 2), ex.scroll(None)]
            results.append((msgs, fake.keys))
        self.assertEqual(results[0], results[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
