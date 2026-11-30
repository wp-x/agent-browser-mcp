import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock
from wsgiref.util import setup_testing_defaults

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_browser_mcp import simphtml
from agent_browser_mcp.tmwebdriver import (
    Session,
    TMWebDriver,
    is_allowed_websocket_origin,
    validate_loopback_host,
    validate_navigation_url,
)


EXT = ROOT / "src" / "agent_browser_mcp" / "chrome_extension"


class SelectiveSyncTests(unittest.TestCase):
    def test_http_app_rejects_browser_origin(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        driver.host, driver.port = "127.0.0.1", 18765
        driver.sessions, driver.results, driver.acks = {}, {}, {}
        with mock.patch("threading.Thread.start"):
            driver.start_http_server()

        environ = {}
        setup_testing_defaults(environ)
        environ.update(
            REQUEST_METHOD="POST",
            PATH_INFO="/link",
            CONTENT_TYPE="application/json",
            CONTENT_LENGTH="2",
            HTTP_ORIGIN="https://attacker.example",
            wsgi_input=io.BytesIO(b"{}"),
        )
        status = []
        body = b"".join(driver.app(environ, lambda s, h, exc_info=None: status.append(s)))
        self.assertTrue(status[0].startswith("403"), body)

    def test_http_health_reports_bridge_identity(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        driver.host, driver.port = "127.0.0.1", 18765
        driver.sessions, driver.results, driver.acks = {}, {}, {}
        driver.extension_client_ids = {}
        driver.is_remote = False
        with mock.patch("threading.Thread.start"):
            driver.start_http_server()

        environ = {}
        setup_testing_defaults(environ)
        environ.update(REQUEST_METHOD="GET", PATH_INFO="/health")
        status = []
        body = b"".join(driver.app(environ, lambda s, h, exc_info=None: status.append(s)))
        payload = json.loads(body)
        self.assertTrue(status[0].startswith("200"), body)
        self.assertEqual(payload["protocol"], "agent-browser-tmwd")
        self.assertEqual(payload["protocol_version"], 1)
        self.assertEqual(payload["ws_port"], 18765)
        self.assertEqual(payload["active_sessions"], 0)

    def test_remote_timeout_is_30_seconds_and_clear(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        driver.remote = "http://127.0.0.1:18766/link"
        import requests
        with mock.patch("agent_browser_mcp.tmwebdriver.requests.post", side_effect=requests.exceptions.Timeout) as post:
            with self.assertRaisesRegex(TimeoutError, "30s.*standalone TMWebDriver"):
                driver._remote_cmd({"cmd": "get_all_sessions"})
        self.assertEqual(post.call_args.kwargs["timeout"], 30)

    def test_remote_connection_error_is_standalone_specific(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        driver.remote = "http://127.0.0.1:18766/link"
        import requests
        with mock.patch("agent_browser_mcp.tmwebdriver.requests.post", side_effect=requests.exceptions.ConnectionError):
            with self.assertRaisesRegex(ConnectionError, "standalone TMWebDriver bridge"):
                driver._remote_cmd({})

    def test_remote_session_listing_repairs_stale_default(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        driver.is_remote = True
        driver.default_session_id = "stale:7"
        driver._remote_cmd = mock.Mock(return_value={
            "r": [{"id": "chrome-stable:7", "url": "https://example.test"}]
        })
        sessions = driver.get_all_sessions(timeout=2)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(driver.default_session_id, "chrome-stable:7")
        driver._remote_cmd.assert_called_once_with({"cmd": "get_all_sessions"}, timeout=2)

    def test_extension_reconnect_rebinds_and_preserves_default_session(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        driver.sessions, driver.default_session_id = {}, None
        driver.latest_session_id = None
        driver.extension_client_ids = {}
        old_socket, new_socket = object(), object()
        tabs = [{"id": 7, "url": "https://example.test", "title": "Example"}]

        driver._sync_extension_tabs(
            old_socket, tabs, client_id="chrome-stable-client", authoritative=True, generation=1
        )
        original_session_id = driver.default_session_id
        driver._sync_extension_tabs(
            new_socket, tabs, client_id="chrome-stable-client", authoritative=True, generation=2
        )
        driver._unregister_client(old_socket)

        self.assertEqual(original_session_id, "chrome-stable-client:7")
        self.assertEqual(driver.default_session_id, original_session_id)
        self.assertEqual(len(driver.sessions), 1)
        session = driver.sessions[original_session_id]
        self.assertIs(session.ws_client, new_socket)
        self.assertTrue(session.is_active())

    def test_multiple_extension_clients_keep_distinct_sessions(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        driver.sessions, driver.default_session_id = {}, None
        driver.latest_session_id = None
        driver.extension_client_ids = {}
        stable_socket, dev_socket = object(), object()
        stable_tabs = [{"id": 7, "url": "https://stable.example", "title": "Stable"}]
        dev_tabs = [{"id": 7, "url": "https://dev.example", "title": "Dev"}]

        driver._sync_extension_tabs(
            stable_socket, stable_tabs, client_id="chrome-stable", authoritative=True, generation=1
        )
        driver._sync_extension_tabs(
            dev_socket, dev_tabs, client_id="chrome-development", authoritative=True, generation=1
        )

        self.assertEqual(len(driver.sessions), 2)
        self.assertEqual({s.url for s in driver.sessions.values()}, {"https://stable.example", "https://dev.example"})
        self.assertTrue(all(s.info["tab_id"] == 7 for s in driver.sessions.values()))

        driver._sync_extension_tabs(stable_socket, [], client_id="chrome-stable")
        stable_session = next(s for s in driver.sessions.values() if s.url == "https://stable.example")
        dev_session = next(s for s in driver.sessions.values() if s.url == "https://dev.example")
        self.assertFalse(stable_session.is_active())
        self.assertTrue(dev_session.is_active())

    def test_replaced_socket_cannot_reclaim_stable_client_sessions(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        driver.sessions, driver.default_session_id = {}, None
        driver.latest_session_id = None
        driver.extension_client_ids = {}
        old_socket, new_socket = object(), object()
        tabs = [{"id": 7, "url": "https://example.test", "title": "Example"}]

        driver._sync_extension_tabs(
            old_socket, tabs, client_id="chrome-stable-client", authoritative=True, generation=1
        )
        driver._sync_extension_tabs(
            new_socket, tabs, client_id="chrome-stable-client", authoritative=True, generation=2
        )
        driver._sync_extension_tabs(
            old_socket, tabs, client_id="chrome-stable-client", authoritative=False, generation=1
        )
        driver._sync_extension_tabs(
            old_socket, tabs, client_id="chrome-stable-client", authoritative=True, generation=1
        )

        session = driver.sessions["chrome-stable-client:7"]
        self.assertIs(session.ws_client, new_socket)
        self.assertTrue(session.is_active())

    def test_extension_exec_uses_native_tab_id(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        socket = mock.Mock()
        session = Session("browser-a:7", {
            "url": "https://example.test", "type": "ext_ws", "tab_id": 7,
        }, socket)
        driver.sessions = {session.id: session}
        driver.default_session_id = session.id
        driver.results, driver.acks = {}, {}
        driver.is_remote = False

        def capture(payload):
            message = json.loads(payload)
            driver.results[message["id"]] = {"success": True, "data": "ok", "newTabs": []}

        socket.send_message.side_effect = capture
        self.assertEqual(driver.execute_js("document.title", timeout=0.1), {"data": "ok"})
        payload = json.loads(socket.send_message.call_args.args[0])
        self.assertEqual(payload["tabId"], 7)

    def test_websocket_origin_policy(self):
        self.assertTrue(is_allowed_websocket_origin("chrome-extension://install-dependent-id"))
        self.assertTrue(is_allowed_websocket_origin(None))
        self.assertFalse(is_allowed_websocket_origin("https://attacker.example"))
        self.assertFalse(is_allowed_websocket_origin("http://localhost:3000"))

    def test_loopback_bind_host_validation(self):
        for host in ("localhost", "127.0.0.1", "::1"):
            validate_loopback_host(host)
        for host in ("0.0.0.0", "192.168.1.2"):
            with self.assertRaisesRegex(ValueError, "loopback"):
                validate_loopback_host(host)

    def test_local_session_listing_repairs_disconnected_default(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        first = Session("first", {"url": "https://first.test", "type": "ws"}, object())
        second = Session("second", {"url": "https://second.test", "type": "ws"}, object())
        first.mark_disconnected()
        driver.sessions = {"first": first, "second": second}
        driver.default_session_id = "first"
        driver.is_remote = False
        sessions = driver.get_all_sessions()
        self.assertEqual([session["id"] for session in sessions], ["second"])
        self.assertEqual(driver.default_session_id, "second")

    def test_remote_detection_requires_bridge_handshake(self):
        response = mock.Mock()
        response.json.return_value = {
            "r": {
                "protocol": "agent-browser-tmwd",
                "protocol_version": 1,
                "pid": 42,
                "host": "127.0.0.1",
                "ws_port": 18765,
                "http_port": 18766,
            }
        }
        fake_probe = mock.Mock()
        with (
            mock.patch("agent_browser_mcp.tmwebdriver.socket.create_connection", return_value=fake_probe),
            mock.patch("agent_browser_mcp.tmwebdriver.requests.post", return_value=response) as post,
        ):
            driver = TMWebDriver("127.0.0.1", 18765)
        fake_probe.close.assert_called_once_with()
        self.assertEqual(post.call_args.kwargs["json"], {"cmd": "bridge_info"})
        self.assertTrue(driver.is_remote)
        self.assertEqual(driver.bridge_info["pid"], 42)
        self.assertEqual(driver.remote, "http://127.0.0.1:18766/link")

    def test_remote_only_client_waits_for_bridge_instead_of_claiming_ports(self):
        with (
            mock.patch.dict("os.environ", {"AGENT_BROWSER_TMWD_REMOTE_ONLY": "1"}),
            mock.patch(
                "agent_browser_mcp.tmwebdriver.socket.create_connection",
                side_effect=OSError("not ready"),
            ),
            mock.patch.object(TMWebDriver, "start_ws_server") as start_ws,
            mock.patch.object(TMWebDriver, "start_http_server") as start_http,
        ):
            with self.assertRaisesRegex(ConnectionError, "start `agent-browser-mcp bridge`"):
                TMWebDriver("127.0.0.1", 18765)
        start_ws.assert_not_called()
        start_http.assert_not_called()

    def test_remote_discovery_recovers_after_initial_tcp_refusal(self):
        response = mock.Mock()
        response.json.return_value = {
            "r": {"protocol": "agent-browser-tmwd", "protocol_version": 1, "pid": 42}
        }
        fake_probe = mock.Mock()
        with (
            mock.patch(
                "agent_browser_mcp.tmwebdriver.socket.create_connection",
                side_effect=[OSError("starting"), fake_probe],
            ) as connect,
            mock.patch("agent_browser_mcp.tmwebdriver.requests.post", return_value=response),
        ):
            driver = TMWebDriver("127.0.0.1", 18765)
        self.assertEqual(connect.call_count, 2)
        self.assertTrue(driver.is_remote)
        fake_probe.close.assert_called_once_with()

    def test_future_bridge_protocol_is_rejected_without_legacy_downgrade(self):
        response = mock.Mock()
        response.json.return_value = {
            "r": {"protocol": "agent-browser-tmwd", "protocol_version": 2}
        }
        fake_probe = mock.Mock()
        with (
            mock.patch("agent_browser_mcp.tmwebdriver.socket.create_connection", return_value=fake_probe),
            mock.patch("agent_browser_mcp.tmwebdriver.requests.post", return_value=response) as post,
        ):
            with self.assertRaisesRegex(RuntimeError, "protocol version 2"):
                TMWebDriver("127.0.0.1", 18765)
        self.assertEqual(post.call_count, 1)

    def test_incompatible_listener_is_not_treated_as_remote_bridge(self):
        import requests
        fake_probe = mock.Mock()
        with (
            mock.patch(
                "agent_browser_mcp.tmwebdriver.requests.post",
                side_effect=requests.exceptions.ConnectionError,
            ),
            mock.patch(
                "agent_browser_mcp.tmwebdriver.socket.create_connection",
                return_value=fake_probe,
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "incompatible service"):
                TMWebDriver("127.0.0.1", 18765)
        fake_probe.close.assert_called_once_with()

    def test_session_snapshot_retries_concurrent_dictionary_change(self):
        class MutatingSessions(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.mutated = False

            def values(self):
                values = dict.values(self)
                owner = self

                class SnapshotValues:
                    def __iter__(self):
                        for index, value in enumerate(values):
                            if index == 0 and not owner.mutated:
                                owner.mutated = True
                                owner["late"] = Session("late", {"url": "https://late.test", "type": "ws"})
                            yield value

                return SnapshotValues()

        driver = TMWebDriver.__new__(TMWebDriver)
        driver.sessions = MutatingSessions({
            "one": Session("one", {"url": "https://one.test", "type": "ws"})
        })
        snapshot = driver._session_snapshot()
        self.assertEqual({session.id for session in snapshot}, {"one", "late"})

    def test_navigation_url_validation_and_safe_serialization(self):
        self.assertEqual(validate_navigation_url("https://example.test/a?q=1"), "https://example.test/a?q=1")
        for value in (
            "javascript:alert(1)", "file:///tmp/a", "//example.test/a",
            "https://user:pass@example.test/", "https://example.test/\nalert(1)",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_navigation_url(value)
        driver = TMWebDriver.__new__(TMWebDriver)
        driver.execute_js = mock.Mock()
        url = 'https://example.test/\";alert(1);//'
        driver.jump(url)
        self.assertEqual(driver.execute_js.call_args.args[0], "window.location.href=" + json.dumps(url))

    def test_duplicate_disconnect_logs_once_and_keeps_first_timestamp(self):
        session = Session("7", {"url": "https://example.test", "type": "ws"})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            session.mark_disconnected()
            first = session.disconnect_at
            session.mark_disconnected()
        self.assertEqual(first, session.disconnect_at)
        self.assertEqual(err.getvalue().count("Tab disconnected"), 1)

    def test_new_tab_delegates_to_tabs_create_and_returns_tab_payload(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        driver.execute_js = mock.Mock(return_value={"data": {"id": 42, "url": "https://example.test", "title": "Example"}})
        result = driver.newtab("https://example.test")
        payload = json.loads(driver.execute_js.call_args.args[0])
        self.assertEqual(payload, {"cmd": "tabs", "method": "create", "url": "https://example.test"})
        self.assertEqual(result["data"]["id"], 42)

    def test_bridge_command_reuses_existing_owner(self):
        from agent_browser_mcp import cli

        driver = mock.Mock(is_remote=True)
        driver.get_bridge_info.return_value = {"protocol": "agent-browser-tmwd", "pid": 42}
        out = io.StringIO()
        with mock.patch.object(cli, "get_driver", return_value=driver), contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_bridge(), 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "already_running")

    def test_extension_reconnect_does_not_depend_on_http_probe(self):
        background = (EXT / "background.js").read_text()
        probe_start = background.index("if (alarm.name === 'tmwd-ws-probe')")
        probe_end = background.index("async function handleWsExec")
        probe_block = background[probe_start:probe_end]
        self.assertNotIn("isServerAlive", background)
        self.assertNotIn("fetch('http://127.0.0.1:18765'", background)
        self.assertIn("CONNECT_TIMEOUT_MS", probe_block)
        self.assertIn("resetSocket();", probe_block)
        self.assertIn("connectWS();", probe_block)
        self.assertIn("DISCONNECTED_AFTER_ATTEMPTS", background)
        self.assertIn("chrome.storage.local.get('tmwdClientId')", background)
        self.assertIn("clientId", background)
        self.assertIn("sendOnSocket(socket", background)
        self.assertIn("chrome.alarms.clear('tmwd-ws-keepalive')", background)
        self.assertIn("chrome.alarms.clear('tmwd-ws-probe')", background)

    def test_extension_static_invariants(self):
        manifest = json.loads((EXT / "manifest.json").read_text())
        background = (EXT / "background.js").read_text()
        content = (EXT / "content.js").read_text()
        disable_dialogs = (EXT / "disable_dialogs.js").read_text()
        all_sources = background + content + disable_dialogs
        self.assertEqual(manifest["content_scripts"][1]["js"], ["content.js"])
        self.assertIn("declarativeNetRequest", manifest["permissions"])
        self.assertIn("removeRuleIds: [9999]", background)
        self.assertNotIn("addRules", background)
        self.assertNotIn("Content-Security-Policy", content)
        self.assertIn('validateNavigationUrl(msg.url)', background)
        self.assertNotIn("chrome.management.setEnabled", background)
        self.assertNotIn("chrome.runtime.reload", background)
        self.assertIn("chrome.management.getAll", background)
        self.assertNotIn("contentSettings", manifest["permissions"])
        self.assertNotIn("navigator.webdriver", all_sources)
        self.assertIn("msg.method === 'create'", background)
        self.assertIn("tmwd_status", background)
        self.assertIn("id='ljq-ind'", content)
        self.assertNotIn("MutationObserver", content)
        self.assertFalse((EXT / "config.js").exists())

    def test_simphtml_flow_geometry_and_node_info_preserved(self):
        source = simphtml.js_optHTML
        self.assertIn("const flowChildren", source)
        self.assertIn("position !== 'fixed'", source)
        self.assertIn("position !== 'absolute'", source)
        self.assertIn("nodeInfo.set(clone, info);", source)
        self.assertIn("const ignoreIds = ['ljq-ind'];", source)

    def test_mcp_tools_never_pollute_stdout(self):
        from agent_browser_mcp import server

        fake_driver = mock.Mock()
        fake_driver.is_remote = True
        fake_driver.default_session_id = "chrome-client:7"
        fake_driver.get_all_sessions.return_value = [
            {"id": "chrome-client:7", "url": "https://example.test", "title": "Example", "tab_id": 7}
        ]
        fake_driver.get_session_dict.return_value = {"chrome-client:7": "https://example.test"}
        fake_driver.get_bridge_info.return_value = {"protocol": "agent-browser-tmwd", "protocol_version": 1}
        fake_driver.execute_js.return_value = {"data": "<div><ul>" + ("<li>" + "x" * 260 + "</li>") * 8 + "</ul></div>"}

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(server, "_driver", fake_driver),
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            server.get_setup_status()
            server.list_tabs()
            server.execute_js("1+1")
            server.execute_js("1+1", no_monitor=False)
            server.scan_page(cutlist=True, maxchars=400)
        self.assertEqual(stdout_buf.getvalue(), "")

    def test_execute_js_event_wakeup_has_no_polling_delay(self):
        import threading
        import time as _time

        driver = TMWebDriver.__new__(TMWebDriver)
        socket = mock.Mock()
        session = Session("browser-a:7", {"url": "https://example.test", "type": "ext_ws", "tab_id": 7}, socket)
        driver.sessions = {session.id: session}
        driver.default_session_id = session.id
        driver.results, driver.acks = {}, {}
        driver.is_remote = False

        def async_reply(payload):
            msg = json.loads(payload)
            def _finish():
                _time.sleep(0.01)
                driver.results[msg["id"]] = {"success": True, "data": 2, "newTabs": []}
                driver._notify_waiter(msg["id"])
            threading.Thread(target=_finish, daemon=True).start()

        socket.send_message.side_effect = async_reply
        t0 = _time.perf_counter()
        res = driver.execute_js("1+1", timeout=2.0, session_id=7)
        elapsed_ms = (_time.perf_counter() - t0) * 1000
        self.assertEqual(res, {"data": 2})
        self.assertLess(elapsed_ms, 80.0)

    def test_execute_js_default_fast_mode_and_script_normalization(self):
        import tempfile
        from agent_browser_mcp import server

        fake_driver = mock.Mock()
        fake_driver.default_session_id = "chrome-client:7"
        fake_driver.execute_js.return_value = {"data": {"ok": True, "payload": "x" * 400}}

        with tempfile.TemporaryDirectory() as tmpdir:
            out_file = Path(tmpdir) / "out.json"
            with mock.patch.object(server, "_driver", fake_driver):
                res = server.execute_js({"cmd": "cookies"}, save_to_file=str(out_file))
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["saved_to"], str(out_file.resolve()))
            self.assertTrue(out_file.exists())
            fake_driver.execute_js.assert_called_once_with('{"cmd": "cookies"}', session_id=None)

    def test_capture_page_screenshot_save_path_omits_huge_base64(self):
        import base64
        import tempfile
        from agent_browser_mcp import server

        raw = b"\x89PNG\r\n\x1a\nfake"
        b64 = base64.b64encode(raw).decode("ascii")
        fake_driver = mock.Mock()
        fake_driver.default_session_id = "chrome-client:7"
        fake_driver.execute_js.return_value = {"data": {"data": b64}}

        with tempfile.TemporaryDirectory() as tmpdir:
            shot = Path(tmpdir) / "shot.png"
            with mock.patch.object(server, "_driver", fake_driver):
                saved = server.capture_page_screenshot(save_path=str(shot))
                inline = server.capture_page_screenshot()
            self.assertNotIn("base64", saved)
            self.assertEqual(saved["size"], len(raw))
            self.assertEqual(shot.read_bytes(), raw)
            self.assertEqual(inline["base64"], b64)

    def test_open_new_tab_resolves_and_activates_session(self):
        from agent_browser_mcp import server

        fake_driver = mock.Mock()
        fake_driver.default_session_id = "chrome-client:1"
        fake_driver.newtab.return_value = {"data": {"id": 42, "url": "https://example.test", "title": ""}}
        fake_driver.get_all_sessions.return_value = [
            {"id": "chrome-client:1", "url": "https://old.test", "tab_id": 1},
            {"id": "chrome-client:42", "url": "https://example.test", "tab_id": 42},
        ]
        with mock.patch.object(server, "_driver", fake_driver):
            res = server.open_new_tab("https://example.test")
        self.assertEqual(res["session_id"], "chrome-client:42")
        self.assertEqual(fake_driver.default_session_id, "chrome-client:42")

    def test_explicit_missing_session_id_raises_instead_of_wrong_tab(self):
        driver = TMWebDriver.__new__(TMWebDriver)
        socket = mock.Mock()
        active = Session("browser-a:1", {"url": "https://safe.test", "type": "ext_ws", "tab_id": 1}, socket)
        driver.sessions = {active.id: active}
        driver.default_session_id = active.id
        driver.results, driver.acks, driver.waiters = {}, {}, {}
        driver.session_event = mock.Mock()
        driver.session_event.wait = lambda timeout=None: __import__("time").sleep(0.01)
        driver.is_remote = False

        with self.assertRaisesRegex(RuntimeError, "Session browser-a:999 not found"):
            driver.execute_js("window.deleteEverything()", timeout=0.2, session_id="browser-a:999")
        socket.send_message.assert_not_called()
        self.assertEqual(driver.default_session_id, "browser-a:1")


if __name__ == "__main__":
    unittest.main()
