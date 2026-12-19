"""CLI for local setup, onboarding, developer connection and the HTTP service."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .onboarding import OnboardingConflict, onboard_repository

CLIENTS = ["claude", "vscode", "visualstudio", "codex", "junie", "jetbrains"]


def parser():
    root = argparse.ArgumentParser(prog="theoremgate")
    root.add_argument("--config", type=Path, default=Path(".state/config.json"))
    commands = root.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="Bootstrap local configuration")
    init.add_argument("--directory", type=Path, required=True)
    init.add_argument(
        "--team",
        action="append",
        help="team id (repeatable). Creates a developer, verifier, reviewer and agent "
        "identity per team plus one admin. Default: starter teams alpha and beta.",
    )

    quick = commands.add_parser(
        "quickstart",
        help="init + serve in one step and print how developers connect",
    )
    quick.add_argument("--directory", type=Path, default=Path(".state"))
    quick.add_argument("--team", action="append")
    quick.add_argument("--host", default="127.0.0.1")
    quick.add_argument("--port", type=int, default=8000)
    quick.add_argument(
        "--public-url",
        help="URL developers will use (default http://HOST:PORT); printed in the connect instructions",
    )
    quick.add_argument(
        "--no-serve", action="store_true", help="bootstrap and print instructions only"
    )

    identity = commands.add_parser(
        "user-add", help="Create a personal identity; restart the service afterwards"
    )
    identity.add_argument("--config-file", type=Path, required=True)
    identity.add_argument("--actor", required=True)
    identity.add_argument("--team", action="append", required=True)
    identity.add_argument(
        "--role",
        choices=["worker", "reader", "verifier", "reviewer", "admin"],
        required=True,
    )
    identity.add_argument(
        "--kind",
        choices=["human", "agent"],
        default="human",
        help="agent identities (Claude Tag, CI bots) only claim tasks tagged claude:ready",
    )
    identity.add_argument("--token-file", type=Path, required=True)
    identity.add_argument(
        "--expires-in-days",
        type=float,
        help="optional token expiry in days from now (max 3650)",
    )

    revoke = commands.add_parser(
        "user-revoke",
        help="Immediately revoke an identity in SQLite (no restart required) and remove it from config.json",
    )
    revoke.add_argument("--actor", help="actor name whose token(s) should be revoked")
    revoke.add_argument("--token-sha256", help="specific 64-hex token SHA-256 hash to revoke")
    revoke.add_argument("--reason", default="", help="audit reason for revocation")

    rotate = commands.add_parser(
        "user-rotate",
        help="Issue a replacement token for an existing actor (never prints the token)",
    )
    rotate.add_argument("--actor", required=True)
    rotate.add_argument("--token-file", type=Path, required=True)
    rotate.add_argument(
        "--keep-previous",
        action="store_true",
        help="keep existing token hash(es) alongside the new one for zero-downtime rollover",
    )
    rotate.add_argument(
        "--expires-in-days",
        type=float,
        help="optional expiry in days for the newly issued token",
    )

    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    onboard = commands.add_parser(
        "onboard", help="Add repository guidance and Claude MCP configuration"
    )
    onboard.add_argument("--directory", type=Path, required=True)
    onboard.add_argument("--url", required=True)
    onboard.add_argument("--team", required=True)
    onboard.add_argument("--repository", default="demo")
    onboard.add_argument("--dry-run", action="store_true")
    onboard.add_argument(
        "--client",
        action="append",
        choices=CLIENTS,
        help="also write this client's configuration (repeatable; claude is implied)",
    )
    onboard.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="http writes a remote MCP entry that needs no local Python install",
    )

    connect = commands.add_parser(
        "connect",
        help="Print copy-paste MCP configuration for a developer's AI clients (no token is printed)",
    )
    connect.add_argument("--url", required=True)
    connect.add_argument("--team", required=True)
    connect.add_argument(
        "--token-file",
        default="~/.theoremgate/token",
        help="where the developer keeps their private token",
    )
    connect.add_argument("--client", action="append", choices=CLIENTS)

    doctor = commands.add_parser(
        "doctor", help="Check URL, token, role and the MCP endpoint from this machine"
    )
    doctor.add_argument("--url", required=True)
    doctor.add_argument("--token-file", type=Path, required=True)
    doctor.add_argument("--json", action="store_true", dest="as_json")

    backup = commands.add_parser(
        "backup",
        help="Write a consistent, integrity-checked online SQLite backup",
    )
    backup.add_argument("--output", type=Path, required=True)

    commands.add_parser(
        "audit-verify",
        help="Verify the SHA-256 hash chain across all recorded SQLite audit events",
    )
    return root


def _serve(config: Path, host: str, port: int) -> int:
    import uvicorn

    from .api import create_app
    from .config import load_settings

    uvicorn.run(create_app(load_settings(config)), host=host, port=port)
    return 0


def _quickstart(args) -> int:
    from .config import bootstrap
    from .quickstart import connect_instructions

    result = bootstrap(args.directory, args.team)
    url = args.public_url or f"http://{args.host}:{args.port}"
    team = result["teams"][0]
    directory = Path(result["credential_directory"])
    developer = f"{team}-developer-1"
    print(json.dumps(result, indent=2))
    print()
    print("Next steps")
    print(f"  Dashboard:     {url}  (connect with {directory / (developer + '.token')})")
    print(f"  Admin token:   {directory / 'admin.token'}")
    print(f"  Agent token:   {directory / (team + '-claude.token')}  (Claude Tag MCP connector)")
    print(f"  Developers:    theoremgate connect --url {url} --team {team}")
    print(
        f"  Health check:  theoremgate doctor --url {url} --token-file {directory / (developer + '.token')}"
    )
    print("  Token files are secrets. Hand each one to exactly one person or system.")
    print()
    instructions = connect_instructions(url, team, directory / (developer + ".token"), ("claude",))
    print("Claude Code, user scope (after setting THEOREMGATE_TOKEN in your shell):")
    print("  " + instructions["environment"]["powershell"])
    print("  " + instructions["clients"]["claude"]["user_scope_command"])
    if args.no_serve:
        return 0
    print()
    print(f"Serving on {url} ... (Ctrl+C to stop)")
    return _serve(Path(result["config"]), args.host, args.port)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "init":
            from .config import bootstrap

            result = bootstrap(args.directory, args.team)
        elif args.command == "quickstart":
            return _quickstart(args)
        elif args.command == "user-add":
            from .config import add_identity, expires_in_days_to_epoch

            expires_at = (
                expires_in_days_to_epoch(args.expires_in_days)
                if args.expires_in_days is not None
                else None
            )
            result = add_identity(
                args.config_file,
                args.actor,
                args.team,
                args.role,
                args.token_file,
                args.kind,
                expires_at=expires_at,
            )
        elif args.command == "user-revoke":
            from .config import revoke_identity

            result = revoke_identity(
                args.config,
                actor=args.actor,
                token_sha256=args.token_sha256,
                reason=args.reason,
            )
        elif args.command == "user-rotate":
            from .config import expires_in_days_to_epoch, rotate_identity

            expires_at = (
                expires_in_days_to_epoch(args.expires_in_days)
                if args.expires_in_days is not None
                else None
            )
            result = rotate_identity(
                args.config,
                args.actor,
                args.token_file,
                keep_previous=args.keep_previous,
                expires_at=expires_at,
            )
        elif args.command == "onboard":
            result = onboard_repository(
                args.directory,
                args.url,
                args.team,
                args.repository,
                dry_run=args.dry_run,
                transport=args.transport,
                clients=("claude", *(args.client or [])),
            )
        elif args.command == "connect":
            from .quickstart import connect_instructions

            result = connect_instructions(
                args.url, args.team, args.token_file, tuple(args.client or CLIENTS)
            )
        elif args.command == "doctor":
            from .quickstart import doctor, read_token, render_report

            report = doctor(args.url, read_token(args.token_file))
            print(json.dumps(report, indent=2) if args.as_json else render_report(report))
            return 0 if report["ok"] else 1
        elif args.command == "backup":
            from .config import load_settings, verify_existing_database
            from .store import Store

            settings = load_settings(args.config)
            verify_existing_database(settings.db_path)
            result = Store(settings.db_path).backup(args.output)
        elif args.command == "audit-verify":
            from .config import load_settings
            from .store import verify_audit_database

            settings = load_settings(args.config)
            report = verify_audit_database(settings.db_path)
            print(json.dumps(report, indent=2))
            return 0 if report["ok"] else 1
        else:
            return _serve(args.config, args.host, args.port)
        print(json.dumps(result, indent=2))
        return 0
    except (OnboardingConflict, OSError, ValueError, KeyError, sqlite3.Error):
        print(
            json.dumps(
                {
                    "error": {
                        "code": "LOCAL_INPUT_ERROR",
                        "message": "Invalid local input.",
                    }
                }
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
