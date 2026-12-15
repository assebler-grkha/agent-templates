"""Build and register the Coord Desktop OpenCode plugin package."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

PACKAGE_DIR = "plugins/coord-desktop"
PLUGIN_NAME = "coord-desktop"
LEGACY_PLUGIN = "coord.ts"
JSON_WHITESPACE = " \t\r\n"
JSON_PUNCTUATION = "{}[]:,"


def executable(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"Required command is missing: {name}")
    return str(Path(path).resolve())


def default_config_dir() -> Path:
    return Path(
        os.environ.get("OPENCODE_CONFIG_DIR")
        or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        / "opencode"
    ).expanduser()


def stage_package(repo: Path) -> Path:
    package = repo / PACKAGE_DIR
    if not (package / "package.json").is_file():
        raise RuntimeError(f"Coord Desktop package is missing: {package}")
    if not (package / "node_modules").is_dir():
        subprocess.run(
            [executable("npm"), "ci", "--no-audit", "--no-fund"],
            cwd=package,
            check=True,
        )
    subprocess.run([executable("npm"), "run", "stage"], cwd=package, check=True)
    stage = package / "stage"
    for name in (
        "package.json",
        "dist/server.mjs",
        "dist/gui-experimental.cjs",
    ):
        if not (stage / name).is_file():
            raise RuntimeError(
                f"Coord Desktop stage build is incomplete: {stage / name}"
            )
    return stage


def install_package(repo: Path, runtime: Path) -> Path:
    stage = stage_package(repo)
    target = runtime / "plugins" / PLUGIN_NAME / "stage"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".stage-{os.getpid()}")
    if temporary.exists():
        shutil.rmtree(temporary)
    shutil.copytree(stage, temporary)
    if target.exists():
        shutil.rmtree(target)
    temporary.replace(target)
    return target


def backup_legacy_plugin(config_dir: Path) -> Path | None:
    legacy = config_dir / "plugins" / LEGACY_PLUGIN
    if not legacy.exists():
        return None
    backup_dir = config_dir / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    destination = backup_dir / f"{LEGACY_PLUGIN}.{stamp}.bak"
    suffix = 1
    while destination.exists():
        destination = backup_dir / f"{LEGACY_PLUGIN}.{stamp}-{suffix}.bak"
        suffix += 1
    shutil.move(str(legacy), str(destination))
    return destination


def _strip_jsonc(text: str) -> str:
    chars = list(text)
    length = len(chars)
    index = 0
    in_string = False
    while index < length:
        char = text[index]
        if in_string:
            if char == "\\":
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            index += 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "/":
            while index < length and text[index] not in "\r\n":
                chars[index] = " "
                index += 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "*":
            chars[index] = chars[index + 1] = " "
            index += 2
            while index < length:
                if text[index] == "*" and index + 1 < length and text[index + 1] == "/":
                    chars[index] = chars[index + 1] = " "
                    index += 2
                    break
                if text[index] not in "\r\n":
                    chars[index] = " "
                index += 1
            continue
        index += 1

    result = "".join(chars)
    chars = list(result)
    index = 0
    in_string = False
    while index < length:
        char = result[index]
        if in_string:
            if char == "\\":
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            index += 1
            continue
        if char == ",":
            following = index + 1
            while following < length and result[following] in JSON_WHITESPACE:
                following += 1
            if following < length and result[following] in "]}":
                chars[index] = " "
        index += 1
    return "".join(chars)


def _parse_jsonc(text: str) -> dict:
    stripped = _strip_jsonc(text)
    data = json.loads(stripped) if stripped.strip() else {}
    if not isinstance(data, dict):
        raise RuntimeError("OpenCode config root must be a JSON object")
    return data


def _tokens(text: str) -> list[tuple[str, int, int, object]]:
    tokens: list[tuple[str, int, int, object]] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in JSON_WHITESPACE:
            index += 1
            continue
        if char == '"':
            end = index + 1
            while end < length:
                if text[end] == "\\":
                    end += 2
                    continue
                if text[end] == '"':
                    end += 1
                    break
                end += 1
            else:
                raise RuntimeError("Unterminated JSON string in OpenCode config")
            tokens.append(("string", index, end, json.loads(text[index:end])))
            index = end
            continue
        if char in JSON_PUNCTUATION:
            tokens.append((char, index, index + 1, None))
            index += 1
            continue
        end = index
        while end < length and text[end] not in JSON_WHITESPACE + JSON_PUNCTUATION:
            end += 1
        raw = text[index:end]
        value = {"true": True, "false": False, "null": None}.get(raw)
        if value is None and raw != "null":
            value = json.loads(raw)
        tokens.append(("value", index, end, value))
        index = end
    return tokens


def _value_end(tokens: list[tuple[str, int, int, object]], start: int) -> int:
    closing = {"[": "]", "{": "}"}
    kind = tokens[start][0]
    if kind not in closing:
        if kind in {"string", "value"}:
            return start + 1
        raise RuntimeError("Invalid JSON value in OpenCode config")
    stack = [closing[kind]]
    index = start + 1
    while index < len(tokens):
        token = tokens[index][0]
        if token in closing:
            stack.append(closing[token])
        elif token in {"]", "}"}:
            if not stack or stack[-1] != token:
                raise RuntimeError("Mismatched JSON brackets in OpenCode config")
            stack.pop()
            if not stack:
                return index + 1
        index += 1
    raise RuntimeError("Unterminated JSON value in OpenCode config")


def _properties(
    tokens: list[tuple[str, int, int, object]],
) -> list[tuple[str, int, int, int]]:
    if not tokens or tokens[0][0] != "{" or _value_end(tokens, 0) != len(tokens):
        raise RuntimeError("OpenCode config root must be a JSON object")
    close = len(tokens) - 1
    properties: list[tuple[str, int, int, int]] = []
    index = 1
    while index < close:
        key_token = tokens[index]
        if key_token[0] != "string" or tokens[index + 1][0] != ":":
            raise RuntimeError("Invalid JSON object key in OpenCode config")
        value_start = index + 2
        value_end = _value_end(tokens, value_start)
        properties.append((str(key_token[3]), value_start, value_end, index))
        index = value_end
        if index < close:
            if tokens[index][0] != ",":
                raise RuntimeError("Expected comma in OpenCode config")
            index += 1
    return properties


def _array_elements(
    tokens: list[tuple[str, int, int, object]], start: int, end: int
) -> list[tuple[int, int]]:
    if tokens[start][0] != "[" or end <= start or tokens[end - 1][0] != "]":
        raise RuntimeError("OpenCode plugins config must be an array")
    elements: list[tuple[int, int]] = []
    index = start + 1
    close = end - 1
    while index < close:
        element_end = _value_end(tokens, index)
        elements.append((index, element_end))
        index = element_end
        if index < close:
            if tokens[index][0] != ",":
                raise RuntimeError("Expected comma in OpenCode plugins array")
            index += 1
    return elements


def _as_uri(path: Path) -> str:
    return path.resolve().as_uri().rstrip("/")


def _is_desktop_plugin(value: object) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.replace("\\", "/").split("?", 1)[0].rstrip("/")
    return normalized.endswith("/coord-desktop/stage") or normalized.endswith(
        "/coord-desktop"
    )


def _is_legacy_plugin(value: object) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.replace("\\", "/").split("?", 1)[0].rstrip("/")
    return normalized.rsplit("/", 1)[-1] == LEGACY_PLUGIN


def _matches_uri(value: object, uri: str) -> bool:
    if not isinstance(value, str):
        return False
    if os.name == "nt":
        return value.rstrip("/").lower() == uri.lower()
    return value.rstrip("/") == uri


def _validate_config(text: str, uri: str) -> None:
    data = _parse_jsonc(text)
    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        raise RuntimeError("OpenCode plugins config must be an array")
    desktop = [item for item in plugins if _is_desktop_plugin(item)]
    if len(desktop) != 1 or not _matches_uri(desktop[0], uri):
        raise RuntimeError(
            "OpenCode plugins config does not reference Coord Desktop once"
        )
    if any(_is_legacy_plugin(item) for item in plugins):
        raise RuntimeError("OpenCode plugins config still references legacy coord.ts")


def _rewrite_with_json(text: str, uri: str, plugins: list[object]) -> str:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = _parse_jsonc(text)
    kept = [
        item
        for item in plugins
        if not _is_desktop_plugin(item) and not _is_legacy_plugin(item)
    ]
    data["plugins"] = [*kept, uri]
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _plugin_array_end(
    properties: list[tuple[str, int, int, int]],
) -> tuple[int, int] | None:
    for name, start, end, _ in properties:
        if name == "plugins":
            return start, end
    return None


def update_config(text: str, uri: str) -> str:
    stripped = _strip_jsonc(text)
    tokens = _tokens(stripped)
    properties = _properties(tokens)
    plugins_span = _plugin_array_end(properties)
    if plugins_span is None:
        escaped = json.dumps(uri)
        if properties:
            last_value_end = properties[-1][2] - 1
            position = tokens[last_value_end][2]
            updated = text[:position] + f',\n  "plugins": [{escaped}]' + text[position:]
        else:
            position = tokens[0][2]
            updated = (
                text[:position] + f'\n  "plugins": [{escaped}]\n' + text[position:]
            )
        return updated

    start, end = plugins_span
    elements = _array_elements(tokens, start, end)
    strings = [
        (element_start, element_end, tokens[element_start][3])
        for element_start, element_end in elements
        if element_end == element_start + 1 and tokens[element_start][0] == "string"
    ]
    legacy = [item for item in strings if _is_legacy_plugin(item[2])]
    desktop = [item for item in strings if _is_desktop_plugin(item[2])]
    if legacy or len(desktop) > 1:
        data = _parse_jsonc(text)
        return _rewrite_with_json(text, uri, list(data["plugins"]))
    if desktop:
        element_start, element_end, value = desktop[0]
        if _matches_uri(value, uri):
            return text
        token = tokens[element_start]
        return text[: token[1]] + json.dumps(uri) + text[token[2] :]

    escaped = json.dumps(uri)
    if elements:
        last_end = elements[-1][1] - 1
        position = tokens[last_end][2]
        updated = text[:position] + f", {escaped}" + text[position:]
    else:
        position = tokens[start][2]
        updated = text[:position] + escaped + text[position:]
    return updated


def config_path(config_dir: Path) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    candidates = [
        path
        for path in (config_dir / "opencode.json", config_dir / "opencode.jsonc")
        if path.is_file()
    ]
    if not candidates:
        return config_dir / "opencode.json"

    def has_plugins(path: Path) -> bool:
        try:
            data = _parse_jsonc(path.read_bytes().decode("utf-8-sig"))
            return "plugins" in data
        except (OSError, ValueError, RuntimeError):
            return False

    with_plugins = [path for path in candidates if has_plugins(path)]
    if len(with_plugins) == 1:
        return with_plugins[0]
    return candidates[0]


def update_config_file(config_dir: Path, uri: str) -> Path:
    path = config_path(config_dir)
    raw = path.read_bytes() if path.is_file() else b""
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    if not text.strip():
        text = "{}\n"
    updated = update_config(text, uri)
    _validate_config(updated, uri)
    if updated == text:
        if not path.is_file():
            path.write_bytes(
                (b"\xef\xbb\xbf" if bom else b"") + updated.encode("utf-8")
            )
        return path
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + updated.encode("utf-8"))
    return path


def install(repo: Path, runtime: Path, config_dir: Path) -> None:
    stage = install_package(repo, runtime)
    uri = stage.resolve().as_uri()
    backup = backup_legacy_plugin(config_dir)
    config = update_config_file(config_dir, uri)
    print(f"Coord Desktop package installed: {stage}")
    if backup:
        print(f"Legacy OpenCode plugin moved to backup: {backup}")
    print(f"OpenCode plugin reference ready: {config} -> {uri}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--runtime", default=str(Path.home() / ".agent-templates"))
    parser.add_argument("--config", default=str(default_config_dir()))
    args = parser.parse_args()
    install(Path(args.repo), Path(args.runtime), Path(args.config).expanduser())
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Coord Desktop installation did not complete: {error}", file=sys.stderr)
        raise SystemExit(1)
