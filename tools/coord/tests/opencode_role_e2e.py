"""Exercise role recovery with real OpenCode, a temporary profile and a loopback provider."""

import argparse
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MODEL = {"providerID": "role-test", "id": "local"}
REPORT = "Role test completed"


class Provider(BaseHTTPRequestHandler):
    # AGENT:MOCK OpenAI-compatible responses exercise the actual plugin tool loop.
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = data["messages"]
        user = next(
            (str(m["content"]) for m in reversed(messages) if m["role"] == "user"), ""
        )
        route = re.search(r"ROUTE-[a-z-]+", user)
        if route:
            self.server.seen[route.group()] = data["model"]
        decision = None
        if REPORT in user:
            self.server.received.set()
        elif "RUN-REPORT" in user:
            task_id = self.server.task_id
            previous = messages[-1]
            if previous["role"] != "tool":
                decision = ("coord_list", {})
            elif (
                task_id in str(previous["content"]) and not self.server.listed.is_set()
            ):
                self.server.listed.set()
                decision = (
                    "coord_report",
                    {"id": task_id, "revision": 1, "kind": "result", "text": REPORT},
                )
        elif "ROLE-CHECK" in user:
            self.server.started.set()
        delta = {"role": "assistant"}
        if decision:
            name, args = decision
            delta["tool_calls"] = [
                {
                    "index": 0,
                    "id": "call_" + name,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ]
        else:
            delta["content"] = "Acknowledged"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for change, reason in (
            (delta, None),
            ({}, "tool_calls" if decision else "stop"),
        ):
            chunk = {
                "id": "chatcmpl-role",
                "object": "chat.completion.chunk",
                "model": data["model"],
                "created": int(time.time()),
                "choices": [{"index": 0, "delta": change, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(url, authorization, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": authorization,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        payload = response.read()
        return json.loads(payload) if payload else {}


def wait_for(check, description, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.25)
    raise AssertionError(f"Timeout waiting for {description}")


def exercise(provider, project, runtime, opencode_port):
    auth = "Basic " + base64.b64encode(b"opencode:isolated-role-test").decode()

    def api(path, body=None):
        response = request(f"http://127.0.0.1:{opencode_port}/api/{path}", auth, body)
        return response.get("data")

    def ready():
        try:
            return any(
                p.get("id") == "coord.workflow" and p["state"]["status"] == "active"
                for p in api("plugin")
            )
        except urllib.error.URLError:
            return False

    wait_for(ready, "plugin startup")
    owner = api(
        "session", {"title": "Owner", "agent": "coord-coordinator", "model": MODEL}
    )

    def coord(operation, **fields):
        return request(
            f"http://127.0.0.1:{runtime['port']}/opencode/{operation}",
            "Bearer " + runtime["token"],
            {
                "origin": str(project),
                "agent": "coord-coordinator",
                "session": owner["id"],
                **fields,
            },
        )

    task = coord(
        "create",
        key="test",
        role="coord-builder",
        title="ROLE-CHECK",
        description="Read the fixture",
        acceptance="Respond",
        directory=str(project),
        worktree=True,
    )
    provider.task_id = task["id"]

    def current():
        row = next(t for t in coord("list")["tasks"] if t["id"] == task["id"])
        if row["status"] == "failed":
            raise AssertionError(row["error"])
        return row

    wait_for(
        lambda: current()["initial_sent"] and provider.started.is_set(),
        "first worker prompt",
    )
    worker = current()["session_id"]
    path = "session/" + worker
    check_switches(api, path, ready)
    api(
        path + "/synthetic",
        {
            "text": "RUN-REPORT",
            "description": "Check delivery",
            "resume": True,
            "delivery": "queue",
        },
    )
    wait_for(provider.listed.is_set, "coord_list success")
    wait_for(lambda: current()["status"] == "reported", "coord_report")
    wait_for(provider.received.is_set, "coordinator delivery")
    result = current()
    assert (
        result["report"] == REPORT
        and result["revision"] == 1
        and result["session_id"] == worker
    )
    coord("decide", id=task["id"], action="accept", revision=1)
    api(path + "/agent", {"agent": "build"})
    time.sleep(3)
    assert api(path)["agent"] == "build"
    print(
        "PASS coord_list, coord_report, coordinator delivery and release after acceptance"
    )
    check_models(api, coord, provider, project)


def check_models(api, coord, provider, project):
    """Check selected sessions as well as requests reaching the local provider."""
    task_model = {"provider_id": "role-test", "id": "explicit", "variant": "low"}
    free = api(
        "session",
        {
            "title": "Global free default",
            "agent": "coord-coordinator",
            "model": {"providerID": "role-test", "id": "global-free"},
        },
    )
    cases = [
        ("role", "coord-researcher", {}, "specialist", "high"),
        ("task", "coord-researcher", {"model": task_model}, "explicit", "low"),
        ("parent", "coord-reviewer", {}, "local", "default"),
        ("coordinator", "coord-reviewer", {"session": free["id"]}, "owner", "high"),
        (
            "bad-model",
            "coord-researcher",
            {"model": {**task_model, "id": "missing"}},
            None,
            None,
        ),
        (
            "bad-variant",
            "coord-researcher",
            {"model": {**task_model, "variant": "missing"}},
            None,
            None,
        ),
    ]
    for name, role, fields, expected, variant in cases:
        tag = "ROUTE-" + name
        actor = {"session": fields["session"]} if "session" in fields else {}
        task = coord(
            "create",
            key=tag,
            role=role,
            title=tag,
            description="Check routing",
            acceptance="Respond",
            directory=str(project),
            **fields,
        )

        def completed():
            current = next(
                t for t in coord("list", **actor)["tasks"] if t["id"] == task["id"]
            )
            if current["status"] == "failed" or tag in provider.seen:
                return current

        current = wait_for(completed, tag)
        if expected is None:
            assert current["status"] == "failed" and not current["session_id"], (
                current.get("error")
            )
            assert "missing" in current["error"] and tag not in provider.seen, tag
        else:
            assert current["session_id"], current.get("error")
            model = api("session/" + current["session_id"])["model"]
            assert (model["providerID"], model["id"], model.get("variant")) == (
                "role-test",
                expected,
                variant,
            ), model
            assert provider.seen[tag] == expected, provider.seen
        print("PASS", tag, expected or "no launch", variant or "", flush=True)


def check_switches(api, path, ready):
    def idle():
        session = api(path)
        timing = session["time"]
        return session if timing.get("idle", 0) >= timing["busy"] else None

    initial = wait_for(idle, "idle worker")
    assert initial["agent"] == "coord-builder" and not initial.get("parentID")
    ordinary = api(
        "session", {"title": "Ordinary", "agent": "coord-researcher", "model": MODEL}
    )
    ordinary_path = "session/" + ordinary["id"]
    api(ordinary_path + "/agent", {"agent": "build"})
    child = api(
        "session", {"parentID": initial["id"], "agent": "build", "model": MODEL}
    )
    assert child["parentID"] == initial["id"]
    for wrong in ("build", "coord-reviewer"):
        if wrong == "coord-reviewer":
            api("location/reload", {})
            wait_for(ready, "plugin reload")
        start = time.monotonic()
        api(path + "/agent", {"agent": wrong})
        wait_for(
            lambda: api(path)["agent"] == "coord-builder", "restoring " + wrong, 30
        )
        restored = api(path)
        assert restored["model"] == initial["model"]
        assert restored["time"]["busy"] == initial["time"]["busy"]
        assert restored["location"] == initial["location"]
        assert api(ordinary_path)["agent"] == "build"
        assert api("session/" + child["id"])["agent"] == "build"
        print(
            f"PASS {wrong} -> coord-builder in {time.monotonic() - start:.2f}s, same idle session",
            flush=True,
        )
    print("PASS reload, unrelated session and child session unchanged", flush=True)


def prepare(root, provider):
    cfg = root / "config/opencode"
    shutil.copytree(ROOT / "plugins/opencode/agents", cfg / "agents")
    (cfg / "plugins").mkdir()
    shutil.copyfile(ROOT / "plugins/opencode/coord.ts", cfg / "plugins/coord.ts")
    config = {
        "model": "role-test/global-free",
        "agents": {
            "coord-coordinator": {"model": "role-test/owner#high"},
            "coord-researcher": {"model": "role-test/specialist#high"},
        },
        "policies": [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "role-test", "effect": "allow"},
        ],
        "providers": {
            "role-test": {
                "package": "@opencode/ai/providers/openai-compatible",
                "name": "Local test",
                "settings": {
                    "baseURL": f"http://127.0.0.1:{provider.server_port}/v1",
                    "apiKey": "test-only",
                },
                "models": {
                    name: {
                        "name": name,
                        "tool_call": True,
                        "variants": [
                            {"id": strength, "settings": {"reasoningEffort": strength}}
                            for strength in ("low", "high")
                        ],
                    }
                    for name in (
                        "local",
                        "global-free",
                        "owner",
                        "specialist",
                        "explicit",
                    )
                },
            }
        },
    }
    (cfg / "opencode.jsonc").write_text(json.dumps(config), encoding="utf-8")
    project = root / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", project], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            project,
            "-c",
            "user.name=Coord test",
            "-c",
            "user.email=coord@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "fixture",
        ],
        check=True,
    )
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("OPENCODE_", "COORD_"))
    }
    env.update(
        {
            "USERPROFILE": str(root),
            "HOME": str(root),
            "XDG_CONFIG_HOME": str(cfg.parent),
            "OPENCODE_CONFIG_DIR": str(cfg),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "OPENCODE_DB": str(root / "open.sqlite"),
            "OPENCODE_PASSWORD": "isolated-role-test",
            "COORD_RUNTIME_DIR": str(root / "coord"),
            "COORD_DB": str(root / "coord.sqlite"),
            "COORD_PORT": str(port()),
            "COORD_NO_PANEL": "1",
        }
    )
    return project, env


def run(opencode, root, provider):
    project, env = prepare(root, provider)
    daemon = [sys.executable, "-B", ROOT / "tools/coord/cli.py"]
    subprocess.run(
        [*daemon, "start"],
        cwd=project,
        env=env,
        check=True,
        capture_output=True,
        timeout=70,
    )
    try:
        runtime = json.loads((root / "coord/runtime.json").read_text())
        oc_port = port()
        process = subprocess.Popen(
            [opencode, "serve", "--hostname", "127.0.0.1", "--port", str(oc_port)],
            cwd=project,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            exercise(provider, project, runtime, oc_port)
        finally:
            process.terminate()
            process.wait(timeout=15)
    finally:
        subprocess.run(
            [*daemon, "stop"],
            cwd=project,
            env=env,
            check=True,
            capture_output=True,
            timeout=25,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", default="opencode")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(
        prefix="coord-role-", ignore_cleanup_errors=True
    ) as temp:
        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
            server.started = threading.Event()
            server.seen = {}
            server.listed = threading.Event()
            server.received = threading.Event()
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                run(args.opencode, Path(temp), server)
            finally:
                server.shutdown()
