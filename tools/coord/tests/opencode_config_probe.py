"""Probe OpenCode 2.5.1 config loading, config-only agents, reload and disabled agents.

Runs an isolated serve process with a temporary profile. No user configuration,
database or running service is touched. The report is printed and written by the
caller from the observed facts.
"""

import argparse
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PLUGIN = r"""
import type { Plugin } from "@opencode/plugin";
import { writeFile } from "node:fs/promises";

const marker = process.env.COORD_PROBE_MARKER || "";
const plugin: Parameters<typeof Plugin.define>[0] = {
  id: "coord.config.probe",
  async setup(ctx) {
    const lifetime = new AbortController();
    if (!marker) return;
    void (async () => {
      for await (const event of ctx.event.subscribe({ types: ["session.created"], signal: lifetime.signal })) {
        if (event.type !== "session.created") continue;
        try {
          await ctx.agent.reload();
          await writeFile(marker, "reloaded\n");
        } catch (error) {
          await writeFile(marker, "error: " + String(error) + "\n");
        }
      }
    })();
    return () => lifetime.abort();
  },
};
export default plugin;
"""

CONFIG_JSONC = """{
  // JSONC comments must be accepted.
  "agents": {
    /* mode and system live only in opencode.jsonc */
    "probe-jsonc": {
      "system": "from-jsonc",
      "description": "jsonc agent",
      "mode": "primary",
      "hidden": false,
    },
  },
}
"""

CONFIG_JSON = json.dumps(
    {
        "agents": {
            "probe-json": {
                "system": "from-json",
                "description": "json agent",
                "mode": "primary",
                "hidden": False,
            },
            "probe-jsonc": {
                "system": "from-json-wins",
                "description": "json override",
                "mode": "subagent",
                "hidden": False,
            },
        }
    }
)


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self, executable, root, project, extra_env=None):
        self.executable = executable
        self.root = root
        self.project = project
        self.port = port()
        self.marker = root / "reload.marker"
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("OPENCODE_", "COORD_"))
        }
        cfg = root / "config" / "opencode"
        self.env.update(
            {
                "USERPROFILE": str(root),
                "HOME": str(root),
                "XDG_CONFIG_HOME": str(cfg.parent),
                "OPENCODE_CONFIG_DIR": str(cfg),
                "XDG_DATA_HOME": str(root / "data"),
                "XDG_STATE_HOME": str(root / "state"),
                "XDG_CACHE_HOME": str(root / "cache"),
                "OPENCODE_DB": str(root / "open.sqlite"),
                "OPENCODE_PASSWORD": "isolated-config-probe",
                "COORD_PROBE_MARKER": str(self.marker),
            }
        )
        if extra_env:
            self.env.update(extra_env)
        self.process = None

    def start(self):
        self.process = subprocess.Popen(
            [
                self.executable,
                "serve",
                "--hostname",
                "127.0.0.1",
                "--port",
                str(self.port),
            ],
            cwd=self.project,
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def stop(self):
        if self.process is None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        self.process = None

    def api(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        auth = "Basic " + base64.b64encode(b"opencode:isolated-config-probe").decode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/{path}",
            data=data,
            headers={"Authorization": auth, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = response.read()
            return json.loads(payload) if payload else {}

    def wait(self, check, description, timeout=45):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                value = check()
                if value:
                    return value
            except Exception as error:  # noqa: BLE001
                last = error
            time.sleep(0.25)
        raise AssertionError(f"Timeout waiting for {description}: {last!r}")

    def ready(self):
        return self.api("config")

    def trigger_reload(self):
        if self.marker.exists():
            self.marker.unlink()
        self.api("session", {"title": "reload-trigger"})
        self.wait(lambda: self.marker.exists(), "ctx.agent.reload marker")
        content = self.marker.read_text(encoding="utf-8", errors="replace").strip()
        if content != "reloaded":
            raise AssertionError(f"ctx.agent.reload failed: {content}")
        time.sleep(0.5)

    def agents(self):
        response = self.api("agent")
        return response.get("data") or []

    def agent_ids(self):
        return [item.get("id") for item in self.agents()]

    def find_agent(self, agent_id):
        return next(
            (item for item in self.agents() if item.get("id") == agent_id), None
        )


def check_switch(server, session_id, agent):
    path = f"session/{session_id}/agent"
    before = server.api(f"session/{session_id}").get("data", {})
    try:
        server.api(path, {"agent": agent})
        server.wait(
            lambda: (
                server.api(f"session/{session_id}").get("data", {}).get("agent")
                == agent
            ),
            f"switchAgent({agent})",
            timeout=15,
        )
        return {
            "ok": True,
            "session_agent": server.api(f"session/{session_id}")["data"]["agent"],
        }
    except urllib.error.HTTPError as error:
        body = error.read().decode(errors="replace")
        return {
            "ok": False,
            "status": error.code,
            "body": body[:500],
            "before": before.get("agent"),
        }
    except Exception as error:  # noqa: BLE001
        return {"ok": False, "error": str(error), "before": before.get("agent")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--output")
    args = parser.parse_args()
    temp = tempfile.TemporaryDirectory(prefix="opencode-config-probe-")
    root = Path(temp.name)
    cfg = root / "config" / "opencode"
    cfg.mkdir(parents=True)
    (cfg / "plugins").mkdir()
    (cfg / "plugins" / "probe.ts").write_text(PLUGIN, encoding="utf-8")
    jsonc_path = cfg / "opencode.jsonc"
    json_path = cfg / "opencode.json"
    jsonc_path.write_text(CONFIG_JSONC, encoding="utf-8")
    json_path.write_text(CONFIG_JSON, encoding="utf-8")
    project = root / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", project], check=True)
    server = Server(args.opencode, root, project)
    report = {
        "version": subprocess.run(
            [args.opencode, "--version"], capture_output=True, text=True, check=True
        ).stdout.strip()
    }
    try:
        server.start()
        server.wait(server.ready, "OpenCode serve")
        report["config_sources"] = [
            {"type": item.get("type"), "path": Path(item.get("path", "")).name}
            for item in server.api("config")
        ]
        report["agents_before_reload"] = server.agent_ids()
        report["jsonc_document_loaded"] = any(
            item.get("type") == "document"
            and Path(item.get("path", "")).name == "opencode.jsonc"
            and "probe-jsonc" in (item.get("info", {}).get("agents") or {})
            for item in server.api("config")
        )
        report["json_document_loaded"] = any(
            item.get("type") == "document"
            and Path(item.get("path", "")).name == "opencode.json"
            and "probe-json" in (item.get("info", {}).get("agents") or {})
            for item in server.api("config")
        )

        # 1. Config-only agents before agent.reload() and session creation behavior.
        session = server.api(
            "session", {"title": "config-only", "agent": "probe-jsonc"}
        ).get("data", {})
        session_id = session.get("id")
        report["session_create_config_only"] = {
            "agent": session.get("agent"),
            "ok": bool(session_id),
        }
        report["switch_before_reload"] = (
            check_switch(server, session_id, "probe-json") if session_id else None
        )

        server.trigger_reload()
        report["agents_after_reload"] = server.agent_ids()
        report["agent_jsonc"] = server.find_agent("probe-jsonc")
        report["agent_json"] = server.find_agent("probe-json")
        report["direct_get_jsonc"] = None
        try:
            report["direct_get_jsonc"] = server.api("agent/probe-jsonc")
        except urllib.error.HTTPError as error:
            report["direct_get_jsonc"] = {"status": error.code}

        def direct(agent_id):
            try:
                response = server.api("agent/" + agent_id)
                data = response.get("data", {})
                return {
                    "status": 200,
                    "mode": data.get("mode"),
                    "system": data.get("system"),
                }
            except urllib.error.HTTPError as error:
                return {"status": error.code}

        report["direct_get_jsonc"] = direct("probe-jsonc")
        report["direct_get_json"] = direct("probe-json")

        # 2. JSONC patch with comments preserving existing comments.
        patched = CONFIG_JSONC.replace(
            '"probe-jsonc": {',
            '// patched with a comment\n    "probe-added": {\n'
            '      "system": "added-after-start",\n      "mode": "primary",\n'
            '      "hidden": false\n    },\n    "probe-jsonc": {',
        )
        assert patched != CONFIG_JSONC
        jsonc_path.write_text(patched, encoding="utf-8")
        server.trigger_reload()
        report["agents_after_patch"] = server.agent_ids()
        report["agent_added"] = server.find_agent("probe-added")
        report["switch_added"] = (
            check_switch(server, session_id, "probe-added") if session_id else None
        )

        # 3. disabled and missing agents.
        patched = patched.replace(
            '"probe-jsonc": {',
            '"probe-disabled": {\n'
            '      "system": "disabled",\n      "mode": "primary",\n'
            '      "hidden": false,\n      "disabled": true\n    },\n    "probe-jsonc": {',
        )
        jsonc_path.write_text(patched, encoding="utf-8")
        server.trigger_reload()
        report["agents_after_disable"] = server.agent_ids()
        report["agent_disabled"] = server.find_agent("probe-disabled")
        report["switch_disabled"] = (
            check_switch(server, session_id, "probe-disabled") if session_id else None
        )
        report["switch_missing"] = (
            check_switch(server, session_id, "probe-missing") if session_id else None
        )
        report["direct_get_disabled"] = direct("probe-disabled")
        report["direct_get_missing"] = direct("probe-missing")
        report["session_after_switches"] = (
            server.api(f"session/{session_id}").get("data", {}).get("agent")
            if session_id
            else None
        )

        # 4. Decision inputs for P1.
        jsonc = report.get("agent_jsonc") or {}
        listed = "probe-jsonc" in report.get("agents_after_reload", [])
        session_ok = bool(report.get("session_create_config_only", {}).get("ok"))
        selectable = (
            listed
            and jsonc.get("mode") == "primary"
            and bool(jsonc.get("system"))
            and session_ok
        )
        if jsonc.get("system") == "from-jsonc" and jsonc.get("mode") == "primary":
            priority = "opencode.jsonc"
        elif (report.get("agent_jsonc") or {}).get("system") == "from-json-wins":
            priority = "opencode.json"
        else:
            priority = "unknown"
        report["conclusion"] = {
            "priority": priority,
            "priority_evidence": {
                "jsonc_system": jsonc.get("system"),
                "jsonc_mode": jsonc.get("mode"),
                "agents_after_reload_contains_jsonc": "probe-jsonc"
                in report.get("agents_after_reload", []),
                "agents_after_reload_contains_json": "probe-json"
                in report.get("agents_after_reload", []),
            },
            "jsonc_comments_loaded": report["jsonc_document_loaded"],
            "agents_listed_before_reload": "probe-jsonc"
            in report.get("agents_before_reload", []),
            "config_only_selectable": selectable,
            "config_only_listed": listed,
            "config_only_system": jsonc.get("system"),
            "config_only_mode": jsonc.get("mode"),
            "reload_applies_without_restart": "probe-added"
            in report.get("agents_after_patch", [])
            and bool(report.get("switch_added", {}).get("ok")),
            "disabled_listed": report.get("agent_disabled") is not None,
            "disabled_direct_get": report.get("direct_get_disabled"),
            "disabled_switch": report.get("switch_disabled"),
            "missing_listed": "probe-missing" in report.get("agents_after_disable", []),
            "missing_direct_get": report.get("direct_get_missing"),
            "missing_switch": report.get("switch_missing"),
            "fallback_needed": not selectable,
            "fallback": None if selectable else "generate agents/coord-<slug>.md",
        }
        if args.output:
            Path(args.output).write_text(
                json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        compact = {
            key: report[key]
            for key in (
                "version",
                "config_sources",
                "agents_before_reload",
                "jsonc_document_loaded",
                "json_document_loaded",
                "session_create_config_only",
                "switch_before_reload",
                "agents_after_reload",
                "direct_get_jsonc",
                "direct_get_json",
                "agents_after_patch",
                "switch_added",
                "agents_after_disable",
                "direct_get_disabled",
                "direct_get_missing",
                "switch_disabled",
                "switch_missing",
                "session_after_switches",
                "conclusion",
            )
        }
        print(json.dumps(compact, indent=2, ensure_ascii=False))
        (root / "probe-result.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    finally:
        server.stop()
        # Keep result visible when requested.
        result = root / "probe-result.json"
        if result.exists() and os.environ.get("KEEP_PROBE_ROOT") != "1":
            pass
        if os.environ.get("KEEP_PROBE_ROOT") == "1":
            print("probe root:", root, file=sys.stderr)
        else:
            temp.cleanup()


if __name__ == "__main__":
    main()
