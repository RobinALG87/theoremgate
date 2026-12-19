"""Additive MCP client configuration for the tools an TheoremGate team actually uses.

Claude Code reads ``.mcp.json`` (written by ``onboarding.py``). This module writes
the equivalent, secret-free entries for VS Code / Copilot, Codex, Junie and
JetBrains AI Assistant. Two rules hold everywhere:

* a token never appears in a file that lives in a repository; clients get it from
  the environment, an interactive prompt, or a private token file outside the
  checkout that the stdio adapter reads (``--token-file``);
* existing files are extended, never overwritten, and a differing ``theoremgate``
  entry is reported as a conflict.

The client formats follow each vendor's published documentation. JetBrains AI
Assistant documents only ``command``/``args`` for stdio servers and a bare ``url``
for HTTP servers, which is why the adapter accepts everything as arguments.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import __version__
from .file_ops import atomic_write_text, read_text_exact

SERVER_NAME = "theoremgate"
CLIENTS = ("claude", "vscode", "visualstudio", "codex", "junie", "jetbrains")
MARKER = "# theoremgate-onboarding"


class ClientConflict(RuntimeError):
    pass


def visualstudio_entry(url: str) -> dict:
    """Use the image's stdio bridge; credentials are inherited, never embedded."""
    parsed = urlsplit(url)
    if parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        host = "host.docker.internal"
        if parsed.port:
            host += f":{parsed.port}"
        url = urlunsplit(parsed._replace(netloc=host))
    return {
        "type": "stdio",
        "command": "docker",
        "args": [
            "run",
            "--rm",
            "-i",
            "--add-host",
            "host.docker.internal:host-gateway",
            "--env",
            "THEOREMGATE_TOKEN",
            f"theoremgate:{__version__}",
            "theoremgate-mcp",
            "--url",
            url,
        ],
    }


def token_file_for(team: str) -> str:
    """Conventional private location for a developer's token, outside any checkout."""
    return f"~/.theoremgate/{team}.token"


def stdio_args(url: str, team: str) -> list[str]:
    return ["--url", url, "--token-file", token_file_for(team)]


def vscode_entry(url: str, transport: str, team: str) -> dict:
    """``.vscode/mcp.json``: ``servers`` plus an ``inputs`` prompt for the token."""
    inputs = [
        {
            "id": "theoremgate-token",
            "type": "promptString",
            "description": "Your personal TheoremGate token",
            "password": True,
        }
    ]
    if transport == "http":
        server = {
            "type": "http",
            "url": url.rstrip("/") + "/mcp",
            "headers": {"Authorization": "Bearer ${input:theoremgate-token}"},
        }
    else:
        server = {
            "type": "stdio",
            "command": "theoremgate-mcp",
            "args": [],
            "env": {"THEOREMGATE_URL": url, "THEOREMGATE_TOKEN": "${input:theoremgate-token}"},
        }
    return {"inputs": inputs, "server": server}


def junie_entry(url: str, team: str) -> dict:
    """``.junie/mcp/mcp.json`` uses ``mcpServers`` with command/args; token via file."""
    return {"command": "theoremgate-mcp", "args": stdio_args(url, team)}


def jetbrains_entry(url: str, team: str) -> dict:
    """JetBrains AI Assistant: paste into Settings | Tools | AI Assistant | MCP."""
    return {"mcpServers": {SERVER_NAME: junie_entry(url, team)}}


def codex_block(url: str, transport: str, team: str) -> str:
    """``.codex/config.toml`` table for Codex CLI, IDE extension and desktop app."""
    if transport == "http":
        body = f'url = "{url.rstrip("/")}/mcp"\nbearer_token_env_var = "THEOREMGATE_TOKEN"\n'
    else:
        args = ", ".join(json.dumps(a) for a in stdio_args(url, team))
        body = f'command = "theoremgate-mcp"\nargs = [{args}]\n'
    return f"\n{MARKER}\n[mcp_servers.{SERVER_NAME}]\n{body}"


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ClientConflict(f"{path.name} is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise ClientConflict(f"{path.name} must contain an object.")
    return data


def _merge(config: dict, key: str, entry: dict, path: Path) -> bool:
    servers = config.setdefault(key, {})
    if not isinstance(servers, dict):
        raise ClientConflict(f"{path.name}: {key} must be an object.")
    if SERVER_NAME in servers:
        if servers[SERVER_NAME] != entry:
            raise ClientConflict(f"{path.name} already has a different {SERVER_NAME}.")
        return False
    servers[SERVER_NAME] = entry
    return True


def _write_json(path: Path, data: dict, dry_run: bool) -> None:
    if dry_run:
        return
    atomic_write_text(path, json.dumps(data, indent=2) + "\n")


def _check_safe_path(path: Path, root: Path) -> None:
    # The repository root is checked too; ancestors above it are the caller's choice.
    if root.is_symlink():
        raise ClientConflict("Refusing symlink target.")
    current = path
    while current != root and current != current.parent:
        if current.is_symlink():
            raise ClientConflict("Refusing symlink target.")
        current = current.parent


def write_client(
    client: str,
    directory: Path,
    url: str,
    team: str,
    transport: str = "stdio",
    *,
    dry_run: bool = False,
) -> dict:
    """Write one client's configuration. Returns ``{"client", "path", "changed"}``."""
    if client not in CLIENTS or client == "claude":
        raise ClientConflict("Unknown client.")
    directory = Path(directory)
    if client == "vscode":
        path = directory / ".vscode" / "mcp.json"
        _check_safe_path(path, directory)
        config = _read_json(path)
        entry = vscode_entry(url, transport, team)
        changed = _merge(config, "servers", entry["server"], path)
        inputs = config.setdefault("inputs", [])
        if not isinstance(inputs, list):
            raise ClientConflict("mcp.json inputs must be a list.")
        if not any(i.get("id") == "theoremgate-token" for i in inputs if isinstance(i, dict)):
            inputs.extend(entry["inputs"])
            changed = True
        if changed:
            _write_json(path, config, dry_run)
    elif client == "visualstudio":
        path = directory / ".vs" / "mcp.json"
        _check_safe_path(path, directory)
        config = _read_json(path)
        changed = _merge(config, "servers", visualstudio_entry(url), path)
        if changed:
            _write_json(path, config, dry_run)
    elif client == "junie":
        path = directory / ".junie" / "mcp" / "mcp.json"
        _check_safe_path(path, directory)
        config = _read_json(path)
        changed = _merge(config, "mcpServers", junie_entry(url, team), path)
        if changed:
            _write_json(path, config, dry_run)
    elif client == "jetbrains":
        # No documented project-level file; produce a paste-ready snippet.
        path = directory / ".theoremgate" / "jetbrains-ai-assistant.json"
        _check_safe_path(path, directory)
        entry = jetbrains_entry(url, team)
        existing = _read_json(path)
        if existing and existing != entry:
            raise ClientConflict("Existing JetBrains snippet differs.")
        changed = existing != entry
        if changed:
            _write_json(path, entry, dry_run)
    else:  # codex
        path = directory / ".codex" / "config.toml"
        _check_safe_path(path, directory)
        try:
            existing_text = read_text_exact(path) if path.exists() else ""
            parsed = tomllib.loads(existing_text) if existing_text else {}
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ClientConflict("config.toml is not valid TOML.") from exc
        block = codex_block(url, transport, team)
        wanted = tomllib.loads(block)["mcp_servers"][SERVER_NAME]
        servers = parsed.get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ClientConflict("config.toml: mcp_servers must be a table.")
        current = servers.get(SERVER_NAME)
        if current is not None:
            if current != wanted:
                raise ClientConflict("config.toml already has a different theoremgate.")
            changed = False
        else:
            changed = True
            if not dry_run:
                separator = "" if not existing_text or existing_text.endswith("\n") else "\n"
                atomic_write_text(path, existing_text + separator + block)
    return {"client": client, "path": str(path), "changed": changed}
