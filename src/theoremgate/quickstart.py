"""Zero-to-connected helpers: developer connection instructions and a health check.

``connect`` turns a service URL plus a private token file into copy-paste
configuration for every supported AI client without ever printing the token.
``doctor`` verifies from a developer machine that the URL, token, role and MCP
endpoint all work before anyone starts a task.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from .clients import (
    codex_block,
    jetbrains_entry,
    junie_entry,
    visualstudio_entry,
    vscode_entry,
)

CLIENT_NAMES = ("claude", "codex", "vscode", "visualstudio", "junie", "jetbrains")


def connect_instructions(
    url: str, team: str, token_file: str | Path, clients=CLIENT_NAMES
) -> dict[str, Any]:
    """Per-client snippets. The token is referenced, never embedded."""
    url = url.rstrip("/")
    token_path = str(token_file)
    out: dict[str, Any] = {
        "url": url,
        "team": team,
        "token_file": token_path,
        "environment": {
            "powershell": (
                f"$env:THEOREMGATE_URL = '{url}'; "
                f"$env:THEOREMGATE_TOKEN = (Get-Content -Raw '{token_path}').Trim()"
            ),
            "bash": f"export THEOREMGATE_URL=\"{url}\"; export THEOREMGATE_TOKEN=\"$(tr -d '\\n' < '{token_path}')\"",
        },
        "clients": {},
    }
    if "claude" in clients:
        out["clients"]["claude"] = {
            "user_scope_command": (
                "claude mcp add --transport http --scope user theoremgate "
                f'{url}/mcp --header "Authorization: Bearer ${{THEOREMGATE_TOKEN}}"'
            ),
            "project_mcp_json": {
                "mcpServers": {
                    "theoremgate": {
                        "type": "http",
                        "url": f"{url}/mcp",
                        "headers": {"Authorization": "Bearer ${THEOREMGATE_TOKEN}"},
                    }
                }
            },
            "note": "Set THEOREMGATE_TOKEN in your shell first; Claude Code expands ${THEOREMGATE_TOKEN} when it starts the server.",
        }
    if "codex" in clients:
        out["clients"]["codex"] = {
            "config_toml_block": codex_block(url, "http", team).strip(),
            "note": "Append to ~/.codex/config.toml (or .codex/config.toml in a trusted project). Codex reads THEOREMGATE_TOKEN from the environment via bearer_token_env_var.",
        }
    if "vscode" in clients:
        entry = vscode_entry(url, "http", team)
        out["clients"]["vscode"] = {
            "mcp_json": {
                "inputs": entry["inputs"],
                "servers": {"theoremgate": entry["server"]},
            },
            "note": "Save as .vscode/mcp.json. VS Code prompts for the token once and stores it securely.",
        }
    if "visualstudio" in clients:
        out["clients"]["visualstudio"] = {
            "mcp_json": {"servers": {"theoremgate": visualstudio_entry(url)}},
            "note": "Save as .vs/mcp.json beside the solution. Load the theoremgate Docker image on this developer machine and launch Visual Studio with THEOREMGATE_TOKEN set to a personal worker/agent credential. Enable tools in Copilot Agent mode.",
        }
    if "junie" in clients:
        out["clients"]["junie"] = {
            "mcp_json": {"mcpServers": {"theoremgate": junie_entry(url, team)}},
            "note": f"Save as ~/.junie/mcp/mcp.json. Copy your token to {token_path} first; requires `pip install theoremgate` for the theoremgate-mcp command.",
        }
    if "jetbrains" in clients:
        out["clients"]["jetbrains"] = {
            "paste_into_settings": jetbrains_entry(url, team),
            "note": "Settings | Tools | AI Assistant | Model Context Protocol (MCP) | Add. Requires the theoremgate-mcp command on PATH.",
        }
    return out


def doctor(url: str, token: str, timeout: float = 10.0) -> dict[str, Any]:
    """Check a developer's connection end to end. Never prints the token."""
    url = url.rstrip("/")
    report: dict[str, Any] = {"url": url, "checks": [], "ok": True}

    def record(name: str, ok: bool, detail: str = "") -> None:
        report["checks"].append({"check": name, "ok": ok, "detail": detail})
        if not ok:
            report["ok"] = False

    auth = {"Authorization": f"Bearer {token}"}
    try:
        with httpx.Client(base_url=url, timeout=timeout, follow_redirects=False) as client:
            health = client.get("/healthz")
            record(
                "service reachable",
                health.status_code == 200,
                f"version {health.json().get('version')}"
                if health.status_code == 200
                else f"HTTP {health.status_code}",
            )
            ready = client.get("/readyz")
            record("database ready", ready.status_code == 200, f"HTTP {ready.status_code}")
            me = client.get("/v1/me", headers=auth)
            if me.status_code != 200:
                record(
                    "token accepted",
                    False,
                    f"HTTP {me.status_code}: check the token file and that the service was restarted after user-add",
                )
                return report
            identity = me.json()
            record(
                "token accepted",
                True,
                f"{identity['actor']} · {identity['role']} · {identity.get('kind', 'human')} · teams {', '.join(identity['teams'])}",
            )
            teams = client.get("/v1/teams", headers=auth)
            record(
                "team directory",
                teams.status_code == 200,
                f"{len(teams.json().get('teams', []))} teams"
                if teams.status_code == 200
                else f"HTTP {teams.status_code}",
            )
            catalog = client.get("/v1/catalog?limit=1", headers=auth)
            record(
                "catalog readable",
                catalog.status_code == 200,
                "ok" if catalog.status_code == 200 else f"HTTP {catalog.status_code}",
            )
            mcp = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers=auth,
            )
            tools = mcp.json().get("result", {}).get("tools", []) if mcp.status_code == 200 else []
            record(
                "remote MCP endpoint",
                bool(tools),
                f"{len(tools)} tools" if tools else f"HTTP {mcp.status_code}",
            )
            if identity["role"] in {"worker", "admin"} and len(identity["teams"]) == 1:
                nxt = client.get(f"/v1/teams/{identity['teams'][0]}/tasks/next", headers=auth)
                record(
                    "can query the queue",
                    nxt.status_code == 200,
                    "ok" if nxt.status_code == 200 else f"HTTP {nxt.status_code}",
                )
    except httpx.HTTPError as exc:
        record(
            "service reachable",
            False,
            f"{type(exc).__name__}: is the URL right and the service running?",
        )
    return report


def render_report(report: dict[str, Any]) -> str:
    lines = [f"TheoremGate doctor · {report['url']}"]
    for check in report["checks"]:
        mark = "OK " if check["ok"] else "FAIL"
        lines.append(f"  [{mark}] {check['check']}: {check['detail']}")
    lines.append(
        "All good. Start with theoremgate_next or the dashboard."
        if report["ok"]
        else "Fix the failing checks above before starting a task."
    )
    return "\n".join(lines)


def read_token(token_file: str | Path) -> str:
    path = Path(token_file).expanduser()
    if path.is_symlink():
        raise ValueError("Refusing a symlink token file")
    return path.read_text(encoding="utf-8").strip()


def dumps(value: Any) -> str:
    return json.dumps(value, indent=2)
