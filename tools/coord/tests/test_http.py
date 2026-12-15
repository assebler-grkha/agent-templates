import http.client
import json
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import coordd
import worktrees


class CoordHttpTest(unittest.TestCase):
    def setUp(self):
        state = coordd.DaemonState()
        state.bootstrap_code = "test-bootstrap"
        state.token = "test-agent"
        self.enterContext(patch.object(coordd, "STATE", state))
        self.log = self.enterContext(patch.object(coordd, "log"))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), coordd.Handler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.connection = http.client.HTTPConnection(
            *self.server.server_address, timeout=3
        )
        self.addCleanup(self.connection.close)

    def request(self, method, path, body=None, headers=None):
        self.connection.request(method, path, body=body, headers=headers or {})
        response = self.connection.getresponse()
        return response.status, response.headers, response.read()

    def test_event_stream_requires_a_panel_session(self):
        status, _, _ = self.request("GET", "/api/events?workspace=test")
        self.assertEqual(status, 401)
        status, _, _ = self.request("GET", "/api/activity")
        self.assertEqual(status, 401)
        status, headers, body = self.request("GET", "/?code=test-bootstrap")
        self.assertEqual((status, body), (302, b""))
        self.assertEqual(headers["Location"], "/")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("test-bootstrap", str(self.log.call_args_list))
        cookie = headers.get_all("Set-Cookie")[0].split(";", 1)[0]
        status, _, body = self.request("GET", "/api/events", headers={"Cookie": cookie})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "workspace required"})

    def test_agent_endpoint_rejects_non_object_json(self):
        status, _, body = self.request(
            "POST",
            "/heartbeat",
            body="[]",
            headers={"Authorization": "Bearer test-agent"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "a JSON object is required"})

    def test_stop_preserves_unverified_runtime(self):
        with (
            patch.object(coordd, "read_runtime", return_value={"pid": 1}),
            patch.object(coordd, "compatible_runtime", return_value=None),
            patch.object(coordd.os, "kill") as kill,
            patch.object(coordd.subprocess, "run") as run,
        ):
            with self.assertRaises(RuntimeError):
                coordd.stop_daemon()
            kill.assert_not_called()
            run.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_windows_commands_hide_console(self):
        completed = coordd.subprocess.CompletedProcess([], 0, "", "")
        with (
            patch.object(coordd.subprocess, "run", return_value=completed) as run,
        ):
            worktrees.git("repo", "status")
            self.assertEqual(
                run.call_args.kwargs["creationflags"],
                coordd.subprocess.CREATE_NO_WINDOW,
            )
            with (
                patch.object(coordd, "read_runtime", side_effect=[{"pid": 1}, None]),
                patch.object(coordd, "compatible_runtime", return_value={"pid": 1}),
            ):
                self.assertTrue(coordd.stop_daemon())
            self.assertEqual(
                run.call_args.kwargs["creationflags"],
                coordd.subprocess.CREATE_NO_WINDOW,
            )
