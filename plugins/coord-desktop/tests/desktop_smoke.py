"""Run the packaged Coord GUI and RPC against an isolated OpenCode server."""

import argparse
import base64
import json
import subprocess
import sys
import tempfile
import urllib.error
from pathlib import Path
from types import SimpleNamespace

PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parents[1]
sys.path.insert(0, str(ROOT / "tools/coord/tests"))
from opencode_role_e2e import MODEL, port, prepare, request, wait_for  # noqa: E402


def verify(runtime, project, oc_port):
    auth = "Basic " + base64.b64encode(b"opencode:isolated-role-test").decode()

    def api(path, body=None):
        return request(f"http://127.0.0.1:{oc_port}/api/{path}", auth, body)

    def ready():
        try:
            plugins = api("plugin")["data"]
        except urllib.error.URLError:
            return False
        active = [p for p in plugins if p.get("id") == "coord.workflow"]
        if not active:
            return False
        assert len(active) == 1, "Duplicate Coord dispatcher"
        state = active[0]["state"]["status"]
        if state == "failed":
            raise AssertionError("Coord package failed to load")
        return state == "active"

    wait_for(ready, "packaged plugin", 60)
    bundle = api("plugin/gui?id=coord.workflow")
    assert "coord-desktop" in json.dumps(bundle)
    print("PASS one dispatcher, GUI export served", flush=True)

    def rpc(method, args):
        return api("rpc/coord.desktop/" + method, {"input": args})["output"]

    roles = rpc("roles", {})
    assert len(roles["roles"]) == 5
    print("PASS five role profiles", flush=True)
    session = api(
        "session", {"title": "Coord GUI", "agent": "coord-coordinator", "model": MODEL}
    )["data"]["id"]
    payload = {"sessionID": session, "view": "tasks"}
    assert rpc("snapshot", payload)["state"] == "unbound"

    def coord(operation, **fields):
        return request(
            f"http://127.0.0.1:{runtime['port']}/opencode/{operation}",
            "Bearer " + runtime["token"],
            dict(
                origin=str(project),
                session=session,
                agent="coord-coordinator",
                **fields,
            ),
        )

    coord("schedule", action="pause")
    task = coord(
        "create",
        key="test",
        role="coord-builder",
        title="Verify selected project",
        description="PRIVATE_MARKER",
        acceptance="Respond",
        directory=str(project),
    )
    for view in (
        "tasks",
        "team",
        "graph",
        "resources",
        "workspaces",
        "messages",
        "history",
        "decisions",
        "architecture",
        "experience",
    ):
        response = rpc("snapshot", {**payload, "view": view})
        assert response["state"] == "ok", view
        data = response["snapshot"]
        assert Path(data["project"]).samefile(project)
        assert data["counts"]["waiting"] == 1
        assert "projects" not in data and "PRIVATE_MARKER" not in json.dumps(response)
        assert runtime["token"] not in json.dumps(response)
        if view == "tasks":
            assert data["rows"][0]["id"] == task["id"]
    print("PASS binding, ten views and private fields", flush=True)


def run(executable, root):
    stage = PACKAGE / "stage"
    assert (stage / "package.json").is_file(), "Run npm run stage first"
    project, env = prepare(root, SimpleNamespace(server_port=port()))
    for name in ("APPDATA", "LOCALAPPDATA"):
        directory = root / name.lower()
        directory.mkdir()
        env[name] = str(directory)
    cfg = Path(env["OPENCODE_CONFIG_DIR"])
    (cfg / "plugins/coord.ts").unlink()
    config = cfg / "opencode.jsonc"
    data = json.loads(config.read_text(encoding="utf-8"))
    data["plugins"] = [stage.as_uri()]
    config.write_text(json.dumps(data), encoding="utf-8")
    cli = [sys.executable, "-B", ROOT / "tools/coord/cli.py"]
    subprocess.run(
        [*cli, "start"],
        cwd=project,
        env=env,
        timeout=60,
        capture_output=True,
        check=True,
    )
    try:
        runtime = json.loads((root / "coord/runtime.json").read_text())
        oc_port = port()
        process = subprocess.Popen(
            [executable, "serve", "--hostname", "127.0.0.1", "--port", str(oc_port)],
            cwd=project,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            verify(runtime, project, oc_port)
        finally:
            process.terminate()
            process.wait(timeout=15)
    finally:
        subprocess.run(
            [*cli, "stop"],
            cwd=project,
            env=env,
            timeout=25,
            capture_output=True,
            check=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", default="opencode")
    with tempfile.TemporaryDirectory(
        prefix="coord-desktop-", ignore_cleanup_errors=True
    ) as temp:
        run(parser.parse_args().opencode, Path(temp))
