"""Team-aware bootstrap, developer connection instructions and the doctor check."""

import json

from test_integration import TOKEN

from theoremgate.cli import main
from theoremgate.config import bootstrap, load_settings
from theoremgate.quickstart import connect_instructions, doctor, render_report


def test_bootstrap_with_real_team_names_creates_a_full_identity_set(tmp_path):
    result = bootstrap(tmp_path / "state", ["track-1", "track-3"])
    settings = load_settings(tmp_path / "state" / "config.json")
    actors = {t["actor"]: t for t in settings.tokens}
    assert set(result["identities"]) == set(actors)
    assert actors["admin"]["teams"] == ["track-1", "track-3"]
    for team in ("track-1", "track-3"):
        assert actors[f"{team}-developer-1"]["role"] == "worker"
        assert actors[f"{team}-verifier"]["role"] == "verifier"
        assert actors[f"{team}-reviewer"]["role"] == "reviewer"
        assert actors[f"{team}-claude"]["kind"] == "agent"
        assert (tmp_path / "state" / f"{team}-claude.token").exists()
    assert settings.teams["track-1"]["display_name"] == "Track 1"
    # Default bootstrap is unchanged for existing callers.
    legacy = bootstrap(tmp_path / "legacy")
    assert "alpha-claude" in legacy["identities"] and legacy["teams"] == [
        "alpha",
        "beta",
    ]


def test_bootstrap_rejects_bad_team_lists(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        bootstrap(tmp_path / "a", [])
    with pytest.raises(ValueError):
        bootstrap(tmp_path / "b", ["ok", "ok"])
    with pytest.raises(ValueError):
        bootstrap(tmp_path / "c", ["bad team"])
    assert not (tmp_path / "c").exists()


def test_connect_instructions_reference_the_token_but_never_contain_one():
    out = connect_instructions("https://theoremgate.example/", "track-1", "~/.theoremgate/token")
    assert out["url"] == "https://theoremgate.example"
    claude = out["clients"]["claude"]
    assert claude["project_mcp_json"]["mcpServers"]["theoremgate"]["url"] == (
        "https://theoremgate.example/mcp"
    )
    assert "${THEOREMGATE_TOKEN}" in claude["user_scope_command"]
    assert "bearer_token_env_var" in out["clients"]["codex"]["config_toml_block"]
    assert out["clients"]["vscode"]["mcp_json"]["inputs"][0]["password"] is True
    assert "~/.theoremgate/token" in out["clients"]["junie"]["note"]
    serialised = json.dumps(out)
    assert "Bearer $" in serialised and "Bearer ey" not in serialised
    only_claude = connect_instructions("https://h.example", "t", "x", ("claude",))
    assert set(only_claude["clients"]) == {"claude"}


def test_doctor_reports_a_healthy_connection_and_a_bad_token(live_server):
    report = doctor(live_server, TOKEN)
    assert report["ok"], report
    names = {c["check"]: c for c in report["checks"]}
    assert names["token accepted"]["ok"] and "alice" in names["token accepted"]["detail"]
    assert names["remote MCP endpoint"]["ok"] and "tools" in names["remote MCP endpoint"]["detail"]
    assert names["can query the queue"]["ok"]
    text = render_report(report)
    assert "All good" in text and TOKEN not in text

    bad = doctor(live_server, "x" * 40)
    assert not bad["ok"]
    assert not {c["check"]: c for c in bad["checks"]}["token accepted"]["ok"]

    unreachable = doctor("http://127.0.0.1:9", "x" * 40, timeout=1.0)
    assert not unreachable["ok"]


def test_cli_quickstart_no_serve_and_connect_and_doctor(tmp_path, capsys, live_server):
    token_file = tmp_path / "dev.token"
    token_file.write_text(TOKEN + "\n")
    assert (
        main(
            [
                "quickstart",
                "--directory",
                str(tmp_path / "qs"),
                "--team",
                "track-1",
                "--no-serve",
                "--public-url",
                "https://theoremgate.example",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "track-1-developer-1.token" in out
    assert "claude mcp add --transport http" in out
    assert (tmp_path / "qs" / "config.json").exists()

    assert (
        main(
            [
                "connect",
                "--url",
                "https://theoremgate.example",
                "--team",
                "track-1",
                "--client",
                "codex",
            ]
        )
        == 0
    )
    connect_out = json.loads(capsys.readouterr().out)
    assert set(connect_out["clients"]) == {"codex"}

    assert main(["doctor", "--url", live_server, "--token-file", str(token_file)]) == 0
    assert "All good" in capsys.readouterr().out
    assert main(["doctor", "--url", live_server, "--token-file", str(token_file), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
