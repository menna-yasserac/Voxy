"""Offline tests for Voxy's Firefox control (fake Marionette server, no real Firefox).

Run:  python3 -m unittest tests_voxy_firefox -v
These prove the protocol handling and the decision logic.  They cannot prove
YouTube's current HTML or a real Firefox - use `python3 voxy_firefox.py --selftest`.
"""

import json
import os
import socket
import threading
import unittest
from unittest import mock
from urllib.parse import quote_plus

import tests_voxy_upgrade as base           # installs hardware stubs, puts project on sys.path
import command_understanding as cu
import execution
import voxy_actions
import voxy_firefox as vf
from security import SecurityManager

KNOWN_SCRIPTS = {vf.JS_VISIBILITY, vf.JS_SCROLL, vf.JS_EXTRACT}


class FakeFirefox:
    """A tiny Marionette server: tabs, history, scrolling and page items."""

    VH = 800

    def __init__(self, start=True):
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.tabs = {"1": self._tab(visible=True)}
        self.current = "1"
        self.pages = {}
        self.log = []
        self.scripts = []
        self.errors = {}
        self.conns = []
        self.running = False
        if start:
            self.start()

    @staticmethod
    def _tab(visible=False, url="about:blank"):
        return {"hist": [url], "idx": 0, "scroll": 0, "visible": visible}

    # -- lifecycle ----------------------------------------------------------
    def start(self):
        self.server.listen(5)
        self.running = True
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self):
        self.running = False
        self.drop()
        try:
            self.server.close()
        except OSError:
            pass

    def drop(self):
        for conn in list(self.conns):
            for step in (lambda c: c.shutdown(socket.SHUT_RDWR), lambda c: c.close()):
                try:
                    step(conn)
                except OSError:
                    pass
        self.conns.clear()

    def _accept(self):
        while self.running:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    # -- wire format ----------------------------------------------------------
    @staticmethod
    def _send(conn, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        conn.sendall(str(len(data)).encode() + b":" + data)

    @staticmethod
    def _recv(conn):
        header = b""
        while True:
            byte = conn.recv(1)
            if not byte:
                return None
            if byte == b":":
                break
            header += byte
        need, data = int(header), b""
        while len(data) < need:
            chunk = conn.recv(need - len(data))
            if not chunk:
                return None
            data += chunk
        return json.loads(data.decode("utf-8"))

    def _serve(self, conn):
        try:
            self._send(conn, {"applicationType": "gecko", "marionetteProtocol": 3})
            while True:
                message = self._recv(conn)
                if message is None:
                    return
                _, msg_id, name, params = message
                self.log.append((name, params))
                if name in self.errors:
                    self._send(conn, [1, msg_id, {"error": "unknown error", "message": self.errors[name]}, None])
                    continue
                self._send(conn, [1, msg_id, None, self.handle(name, params)])
        except OSError:
            return

    # -- behaviour --------------------------------------------------------------
    @property
    def tab(self):
        return self.tabs[self.current]

    @property
    def url(self):
        return self.tab["hist"][self.tab["idx"]]

    def page(self, url):
        return self.pages.get(url, {"title": url, "max": 4000})

    def handle(self, name, params):
        tab = self.tab
        if name == "WebDriver:NewSession":
            return {"sessionId": "s1", "capabilities": {}}
        if name == "WebDriver:GetWindowHandles":
            return {"value": list(self.tabs)}
        if name == "WebDriver:SwitchToWindow":
            self.current = params["handle"]
            return {}
        if name == "WebDriver:NewWindow":
            handle = str(len(self.tabs) + 1)
            self.tabs[handle] = self._tab()
            return {"handle": handle, "type": "tab"}
        if name == "WebDriver:Navigate":
            tab["hist"] = tab["hist"][: tab["idx"] + 1] + [params["url"]]
            tab["idx"] += 1
            tab["scroll"] = 0
            return {}
        if name == "WebDriver:Back":
            tab["idx"] = max(0, tab["idx"] - 1)
            return {}
        if name == "WebDriver:Forward":
            tab["idx"] = min(len(tab["hist"]) - 1, tab["idx"] + 1)
            return {}
        if name == "WebDriver:Refresh":
            return {}
        if name == "WebDriver:GetCurrentURL":
            return {"value": self.url}
        if name == "WebDriver:GetTitle":
            return {"value": self.page(self.url).get("title", "")}
        if name == "WebDriver:ExecuteScript":
            script, args = params["script"], params["args"]
            self.scripts.append(script)
            if script == vf.JS_VISIBILITY:
                return {"value": "visible" if tab["visible"] else "hidden"}
            if script == vf.JS_SCROLL:
                direction, factor = args
                before, maximum = tab["scroll"], self.page(self.url).get("max", 4000)
                if direction == "top":
                    after = 0
                elif direction == "bottom":
                    after = maximum
                elif direction == "up":
                    after = max(0, before - self.VH * factor)
                else:
                    after = min(maximum, before + self.VH * factor)
                tab["scroll"] = after
                return {"value": [before, after, maximum]}
            if script == vf.JS_EXTRACT:
                kind, limit = args
                return {"value": self.page(self.url).get(kind, [])[:limit]}
            raise AssertionError("unexpected script")
        raise AssertionError(f"unexpected command {name}")

    def commands(self):
        return [name for name, _ in self.log]


def channel_items():
    return [{"title": "Amr Sherif | عمرو شريف", "url": "https://www.youtube.com/@amrsherif"},
            {"title": "Amr Sherif Food", "url": "https://www.youtube.com/@amrsherif2"},
            {"title": "عمرو شريف فود بلوجر", "url": "https://www.youtube.com/@amrfood"}]


def video_items():
    return [{"title": "تحدي أكل ٥٠٠٠ سعر حراري", "url": "https://www.youtube.com/watch?v=aaa111"},
            {"title": "Street food tour in Cairo", "url": "https://www.youtube.com/watch?v=bbb222"},
            {"title": "تحدي أكل البيتزا", "url": "https://www.youtube.com/watch?v=ccc333"}]


class Base(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"VOXY_FIREFOX_CONTROL": "1"})   # restored after each test
        env.start()
        self.addCleanup(env.stop)
        self.fake = FakeFirefox()
        self.ctl = vf.FirefoxController(port=self.fake.port, running_check=lambda: False)
        self.addCleanup(self.fake.stop)
        self.addCleanup(self.ctl._drop)


class ConnectionTests(Base):
    def test_connect_navigate_unicode_same_tab(self):
        self.assertEqual(self.ctl.ensure()[0], "ready")
        url = "https://www.youtube.com/results?search_query=" + quote_plus("عمرو شريف")
        state, message = self.ctl.navigate(url)
        self.assertEqual(state, "ok", message)
        self.assertEqual(self.fake.url, url)
        self.assertNotIn("WebDriver:NewWindow", self.fake.commands())

    def test_kill_switch(self):
        with mock.patch.dict(os.environ, {"VOXY_FIREFOX_CONTROL": "0"}):
            self.assertEqual(self.ctl.ensure()[0], "disabled")
            self.assertIsNone(voxy_actions.browser_handler(object(), "scroll", {}, None))
            self.assertIsNone(voxy_actions._marionette_navigate("https://a.b"))

    def test_firefox_open_without_control_asks_for_restart(self):
        ctl = vf.FirefoxController(port=1, running_check=lambda: True)     # nothing listens on port 1
        state, message = ctl.ensure(launch=True)
        self.assertEqual(state, "needs_restart")
        self.assertIn("Close Firefox", message)

    def test_launches_firefox_with_control_when_not_running(self):
        fake = FakeFirefox(start=False)
        self.addCleanup(fake.stop)
        launched = []
        ctl = vf.FirefoxController(port=fake.port, running_check=lambda: False,
                                   launcher=lambda url: (launched.append(url), fake.start(), True)[2])
        self.addCleanup(ctl._drop)
        state, message = ctl.ensure(launch=True, url="https://www.youtube.com")
        self.assertEqual(state, "launched", message)
        self.assertEqual(launched, ["https://www.youtube.com"])

    def test_no_launch_when_not_allowed(self):
        ctl = vf.FirefoxController(port=1, running_check=lambda: False)
        self.assertEqual(ctl.ensure(launch=False)[0], "unavailable")

    def test_reconnects_after_connection_drop(self):
        self.ctl.ensure()
        self.fake.drop()
        ok, message = self.ctl.scroll("down", 4)
        self.assertTrue(ok, message)

    def test_firefox_errors_are_reported_not_hidden(self):
        self.ctl.ensure()
        self.fake.errors["WebDriver:Navigate"] = "boom"
        state, message = self.ctl.navigate("https://example.org")
        self.assertEqual(state, "error")
        self.assertIn("boom", message)

    def test_follows_the_tab_the_user_is_looking_at(self):
        self.fake.tabs["1"]["visible"] = False
        self.fake.tabs["2"] = self.fake._tab(visible=True, url="https://example.org/two")
        self.assertEqual(self.ctl.navigate("https://www.youtube.com")[0], "ok")
        self.assertEqual(self.fake.tabs["2"]["hist"][-1], "https://www.youtube.com")
        self.assertEqual(self.fake.tabs["1"]["hist"], ["about:blank"])
        switches = [p for n, p in self.fake.log if n == "WebDriver:SwitchToWindow"]
        self.assertTrue(switches and all(p["focus"] is False for p in switches))


class ScrollHistoryTests(Base):
    def test_sizes_little_default_more_and_edges(self):
        self.ctl.ensure()
        moved = []
        for amount in (2, 4, 10):
            self.fake.tab["scroll"] = 0
            ok, _ = self.ctl.scroll("down", amount)
            self.assertTrue(ok)
            moved.append(self.fake.tab["scroll"])
        self.assertLess(moved[0], moved[1])
        self.assertLess(moved[1], moved[2])
        self.assertEqual(moved[0], 288)                         # 0.36 screen
        ok, message = self.ctl.scroll("bottom")
        self.assertTrue(ok)
        self.assertEqual(self.fake.tab["scroll"], 4000)
        ok, message = self.ctl.scroll("down", 4)               # nothing left to scroll
        self.assertFalse(ok)
        self.assertIn("already at the bottom", message)
        ok, _ = self.ctl.scroll("top")
        self.assertTrue(ok)
        ok, message = self.ctl.scroll("up", 4)
        self.assertFalse(ok)
        self.assertIn("top", message)
        self.assertTrue(self.ctl.scroll("فوق", 2)[0] is False)  # Arabic 'up' accepted (already at top)

    def test_back_forward_and_no_history(self):
        self.ctl.ensure()
        self.ctl.navigate("https://a.example/")
        self.ctl.navigate("https://b.example/")
        ok, message = self.ctl.history("back")
        self.assertTrue(ok, message)
        self.assertEqual(self.fake.url, "https://a.example/")
        ok, _ = self.ctl.history("forward")
        self.assertTrue(ok)
        self.assertEqual(self.fake.url, "https://b.example/")
        ok, message = self.ctl.history("forward")
        self.assertFalse(ok)
        self.assertIn("no later page", message)


class YouTubeFlowTests(Base):
    def setUp(self):
        super().setUp()
        query_url = "https://www.youtube.com/results?search_query=" + quote_plus("عمرو شريف") + vf.CHANNEL_FILTER
        self.fake.pages[query_url] = {"title": "search", "channel": channel_items(), "max": 3000}
        self.fake.pages["https://www.youtube.com/@amrsherif/videos"] = {
            "title": "videos", "video": video_items(), "max": 9000}
        self.fake.pages["https://www.youtube.com/@amrsherif"] = {"title": "channel", "max": 5000}

    def test_full_spoken_workflow_in_one_tab(self):
        self.assertEqual(self.ctl.navigate("https://www.youtube.com")[0], "ok")
        ok, message = self.ctl.search_channel("عمرو شريف")
        self.assertTrue(ok, message)
        self.assertIn("1) Amr Sherif", message)
        self.assertIn("EgIQAg", self.fake.url)

        result = self.ctl.select(selection=1)                      # "open the first channel"
        self.assertTrue(result[0] is True, result)
        self.assertEqual(self.fake.url, "https://www.youtube.com/@amrsherif")

        ok, message = self.ctl.open_channel_tab("videos")          # "open its videos"
        self.assertTrue(ok, message)
        self.assertEqual(self.fake.url, "https://www.youtube.com/@amrsherif/videos")
        self.assertIn("3 videos", message)

        ok, _ = self.ctl.scroll("down", 4)                         # "scroll down"
        self.assertTrue(ok)

        result = self.ctl.select(query="تحدي اكل البيتزا")         # "open the video named ..."
        self.assertTrue(result[0] is True, result)
        self.assertEqual(self.fake.url, "https://www.youtube.com/watch?v=ccc333")
        self.assertNotIn("WebDriver:NewWindow", self.fake.commands())   # never a new tab

    def test_second_channel_and_last(self):
        self.ctl.search_channel("عمرو شريف")
        result = self.ctl.select(selection="التاني")
        self.assertTrue(result[0] is True)
        self.assertEqual(self.fake.url, "https://www.youtube.com/@amrsherif2")
        self.ctl.navigate("https://www.youtube.com/results?search_query=" + quote_plus("عمرو شريف") + vf.CHANNEL_FILTER)
        result = self.ctl.select(selection=-1)
        self.assertEqual(self.fake.url, "https://www.youtube.com/@amrfood")

    def test_new_tab_only_when_asked(self):
        self.ctl.search_channel("عمرو شريف")
        self.assertTrue(self.ctl.select(selection=1, new_tab=True)[0] is True)
        self.assertIn("WebDriver:NewWindow", self.fake.commands())
        self.assertEqual(self.fake.current, "2")

    def test_position_out_of_range_and_ambiguous_title(self):
        self.ctl.search_channel("عمرو شريف")
        ok, message = self.ctl.select(selection=9)
        self.assertFalse(ok)
        self.assertIn("only see 3", message)
        status, message = self.ctl.select(query="amr sherif")      # two channels match equally
        self.assertEqual(status, "clarification")
        self.assertIn("#1", message)
        self.assertIn("#2", message)

    def test_no_match_can_fall_back(self):
        self.ctl.navigate("https://www.youtube.com/@amrsherif/videos")
        self.assertIsNone(self.ctl.select(query="Python tutorial", fallback_on_miss=True))
        ok, message = self.ctl.select(query="Python tutorial")
        self.assertFalse(ok)
        self.assertIn("could not find", message)

    def test_empty_page_returns_none_for_fallback(self):
        self.ctl.navigate("https://example.org")
        self.assertIsNone(self.ctl.select(selection=1))

    def test_channel_tab_needs_a_channel(self):
        self.ctl.navigate("https://example.org")
        ok, message = self.ctl.open_channel_tab("videos")
        self.assertFalse(ok)
        self.assertIn("Open a channel first", message)

    def test_unreadable_results_are_not_reported_as_success(self):
        with mock.patch.object(vf.FirefoxController, "_wait_items", return_value=[]):
            ok, message = self.ctl.search_channel("something")
        self.assertFalse(ok)
        self.assertIn("could not read", message)

    def test_page_text_never_becomes_code(self):
        hostile = '");alert(1);//'
        self.fake.pages["https://www.youtube.com/@amrsherif/videos"]["video"] = [
            {"title": hostile + " video", "url": "https://www.youtube.com/watch?v=zzz"}]
        self.ctl.navigate("https://www.youtube.com/@amrsherif/videos")
        self.ctl.select(query=hostile)
        self.ctl.search_channel(hostile)
        self.assertTrue(self.fake.scripts)
        self.assertTrue(set(self.fake.scripts) <= KNOWN_SCRIPTS)    # only our fixed scripts ever ran


class HelperTests(unittest.TestCase):
    def test_parse_selection(self):
        for value, expected in ((1, 1), ("2", 2), ("أول", 1), ("الأول", 1), ("التاني", 2), ("ثالث", 3),
                                ("last", -1), ("الأخير", -1), ("third", 3), (None, None), ("blah", None),
                                (0, None), ("٣", 3)):
            self.assertEqual(vf.parse_selection(value), expected, value)

    def test_title_matching_arabic_and_english(self):
        items = video_items()
        self.assertEqual(vf.match_title(items, "تحدي اكل ٥٠٠٠"), ("match", 0))
        self.assertEqual(vf.match_title(items, "Street food"), ("match", 1))
        self.assertEqual(vf.match_title(items, "الكشري")[0], "none")
        self.assertEqual(vf.match_title(items, "الأكل")[0], "ambiguous")   # "ال" is ignored, 2 titles contain أكل
        self.assertEqual(vf.match_title(items, "تحدي اكل")[0], "ambiguous")
        self.assertEqual(vf.match_title(items, "")[0], "none")

    def test_default_kind(self):
        self.assertEqual(vf.default_kind("https://www.youtube.com/results?search_query=x&sp=EgIQAg%3D%3D"), "channel")
        self.assertEqual(vf.default_kind("https://www.youtube.com/results?search_query=x"), "video")
        self.assertEqual(vf.default_kind("https://www.google.com/search?q=x"), "link")


class ExecutorIntegrationTests(Base):
    def setUp(self):
        super().setUp()
        self.ctl.ensure()
        vf._controller = self.ctl
        self.addCleanup(lambda: setattr(vf, "_controller", None))
        with mock.patch.object(execution.LinuxExecutor, "clear_auto_save", lambda self: None):
            self.ex = execution.LinuxExecutor()
        self.ex.atspi = None
        self.ex.screen = None

    def test_scroll_goes_to_firefox_not_pyautogui(self):
        with mock.patch.object(execution, "PYAUTOGUI_AVAILABLE", False):
            out = self.ex.execute_actions({"intent": "scroll", "action": "down", "amount": 2})
        self.assertTrue(out["success"], out)
        self.assertEqual(out["results"][0]["message"], "Scrolled down.")

    def test_go_back_uses_history_not_alt_left(self):
        self.ctl.navigate("https://a.example/")
        self.ctl.navigate("https://b.example/")
        with mock.patch.object(self.ex, "browser_key", side_effect=AssertionError("keyboard used")):
            out = self.ex.execute_actions({"intent": "go_back"})
        self.assertTrue(out["success"], out)
        self.assertEqual(self.fake.url, "https://a.example/")

    def test_web_page_search_channel_and_select(self):
        url = "https://www.youtube.com/results?search_query=" + quote_plus("amr") + vf.CHANNEL_FILTER
        self.fake.pages[url] = {"title": "s", "channel": channel_items(), "max": 3000}
        out = self.ex.execute_actions({"intent": "web_page", "action": "search_channel", "query": "amr"})
        self.assertTrue(out["success"], out)
        out = self.ex.execute_actions({"intent": "select_search_result", "selection": 1, "target": "channel"})
        self.assertTrue(out["success"], out)
        self.assertEqual(self.fake.url, "https://www.youtube.com/@amrsherif")

    def test_clarification_is_passed_through(self):
        self.ctl.navigate("https://www.youtube.com/@amrsherif/videos")
        self.fake.pages["https://www.youtube.com/@amrsherif/videos"] = {"title": "v", "video": video_items()}
        out = self.ex.execute_actions({"intent": "play_video", "query": "تحدي اكل"})
        self.assertTrue(out.get("needs_clarification") or out["results"][0].get("needs_clarification"), out)

    def test_pending_file_selection_is_never_hijacked(self):
        self.ex.last_search_candidates = [{"path": "/tmp/x"}]
        self.assertIsNone(voxy_actions.browser_handler(
            self.ex, "select_search_result", {"selection": 1}, lambda: (True, "files")))

    def test_play_video_without_match_runs_original(self):
        self.fake.pages["https://example.org/"] = {"title": "x"}
        self.ctl.navigate("https://example.org/")
        original = mock.Mock(return_value=(True, "original search"))
        handler = voxy_actions.browser_handler(self.ex, "play_video", {"query": "python"}, original)
        self.assertEqual(handler(), (True, "original search"))
        original.assert_called_once()

    def test_without_a_controlled_firefox_everything_is_original(self):
        self.ctl._drop()
        self.fake.stop()
        original = lambda: (True, "original")
        for intent in ("scroll", "go_back", "go_forward", "play_video", "select_search_result"):
            self.assertIsNone(voxy_actions.browser_handler(
                self.ex, intent, {"selection": 1, "query": "x"}, original), intent)

    def test_open_website_uses_marionette_first(self):
        with mock.patch.object(execution.subprocess, "Popen") as popen, \
                mock.patch.object(self.ex, "_resolve_website", return_value=("https://www.youtube.com", "test")), \
                mock.patch.object(self.ex, "_find_installed_desktop_app", return_value=None), \
                mock.patch.object(execution, "which", lambda n: "/usr/bin/firefox"):
            ok, message = self.ex.open_website("youtube")
        self.assertTrue(ok, message)
        self.assertEqual(self.fake.url, "https://www.youtube.com")
        popen.assert_not_called()


class SecurityAndNluTests(unittest.TestCase):
    def test_security(self):
        sec = SecurityManager()
        self.assertTrue(sec.validate_actions({"actions": [
            {"intent": "web_page", "action": "search_channel", "query": "عمرو شريف"}]})[0])
        self.assertTrue(sec.validate_actions({"actions": [
            {"intent": "select_search_result", "selection": 1, "target": "channel"}]})[0])
        # web_page fields are never executed: an odd "tab" name is just an unknown lookup key.
        ctl = vf.FirefoxController(port=1, running_check=lambda: False)
        ok, message = ctl.open_channel_tab("sudo rm -rf /")
        self.assertFalse(ok)
        self.assertIn("do not know", message)

    def fp(self, text, last=None):
        engine = base._engine(cu, last)
        return engine._try_fast_path(text)

    def test_open_nth_channel_video_result(self):
        cases = {
            "افتح أول قناة ظاهرة": (1, "channel"), "افتح اول قناه": (1, "channel"),
            "افتح القناة التانية": (2, "channel"), "افتح القناة الثالثة": (3, "channel"),
            "افتح أول قناة ظاهرة": (1, "channel"), "افتح الفيديو الثالث": (3, "video"),
            "افتح أول فيديو": (1, "video"), "open the first channel": (1, "channel"),
            "Open the first video.": (1, "video"), "play the second video": (2, "video"),
            "افتح آخر فيديو": (-1, "video"), "open the first result": (1, None),
        }
        for phrase, (n, kind) in cases.items():
            res = self.fp(phrase)
            self.assertIsNotNone(res, phrase)
            self.assertEqual((res["intent"], res["selection"], res["target"]),
                             ("select_search_result", n, kind), phrase)

    def test_search_channel_phrases(self):
        for phrase, name in (("ابحث عن قناة عمرو شريف", "عمرو شريف"), ("افتح قناة عبد المعبوط", "عبد المعبوط"),
                             ("search for channel Amr Sherif", "amr sherif"), ("open channel Python", "python")):
            res = self.fp(phrase)
            self.assertEqual((res["intent"], res["action"], res["query"]), ("web_page", "search_channel", name), phrase)

    def test_channel_tabs_need_web_context_unless_explicit(self):
        self.assertIsNone(self.fp("افتح الفيديوهات"))                      # could mean the Videos folder
        res = self.fp("افتح الفيديوهات", last="select_search_result")
        self.assertEqual((res["intent"], res["action"], res["target"]), ("web_page", "tab", "videos"))
        self.assertEqual(self.fp("افتح فيديوهات القناة")["target"], "videos")
        self.assertEqual(self.fp("open the channel's videos")["target"], "videos")
        self.assertEqual(self.fp("open shorts", last="web_page")["target"], "shorts")

    def test_unrelated_phrases_untouched(self):
        for phrase in ("افتح فيديو كورس", "افتح يوتيوب", "open the calculator", "افتح الملف الأول",
                       "ابحث عن بايثون", "open channel"):
            res = self.fp(phrase)
            self.assertTrue(res is None or res.get("intent") not in ("web_page", "select_search_result"), phrase)


if __name__ == "__main__":
    unittest.main(verbosity=2)
