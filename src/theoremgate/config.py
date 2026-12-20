"""Server-owned identities and repository policies; credentials stay out of Git."""

import hashlib
import json
import math
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .input_policy import validate_input_policy
from .profiles import validate_environment

IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?::[A-Za-z0-9][A-Za-z0-9_.-]*)?$")
ROLES = {"reader", "worker", "verifier", "reviewer", "admin"}
IDENTITY_KINDS = {"human", "agent"}
GENERATIONS = {"legacy", "current", "platform", "other"}
REPOSITORY_FIELDS = {
    "required_checks",
    "test_checks",
    "generation",
    "guidance",
    "default_tags",
    "skills",
    "description",
    "overrides",
    "environment",
    "input_policy",
}
OVERRIDE_FIELDS = {
    "additional_checks",
    "additional_test_checks",
    "guidance_append",
    "default_tags_append",
}


def _identifier_list(values: Any, pattern: re.Pattern[str] = IDENTIFIER, limit: int = 16) -> bool:
    return (
        isinstance(values, list)
        and len(values) <= limit
        and all(isinstance(v, str) and len(v) <= 80 and pattern.fullmatch(v) for v in values)
    )


IDENTITY_FIELDS = {"token_sha256", "actor", "teams", "role", "kind", "expires_at"}
NOTIFICATION_FIELDS = {"slack_webhook"}
INTEGRATION_FIELDS = {"azure_devops"}
RATE_LIMIT_FIELDS = {"per_identity_per_minute"}
SLACK_FIELDS = {"signing_secret", "bindings"}
SLACK_BINDING_FIELDS = {"workspace_id", "channel_id", "user_id", "team", "actor", "role"}


def _validate_identities(tokens: list[dict]) -> None:
    seen = set()
    for record in tokens:
        if not isinstance(record, dict):
            raise ValueError("Identity record must be an object")
        if set(record) - IDENTITY_FIELDS:
            raise ValueError("Unknown identity fields")
        digest = record.get("token_sha256", "")
        if (
            not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or digest in seen
        ):
            raise ValueError("Token hashes must be valid and unique")
        seen.add(digest)
        if record.get("role") not in ROLES:
            raise ValueError("Unknown role")
        actor = record.get("actor", "")
        if not isinstance(actor, str) or not IDENTIFIER.fullmatch(actor):
            raise ValueError("Invalid actor")
        teams = record.get("teams")
        if (
            not isinstance(teams, list)
            or not teams
            or any(not isinstance(team, str) or not IDENTIFIER.fullmatch(team) for team in teams)
        ):
            raise ValueError("Explicit team membership is required")
        kind = record.setdefault("kind", "human")
        if kind not in IDENTITY_KINDS:
            raise ValueError("Identity kind must be human or agent")
        if kind == "agent" and record["role"] not in {"reader", "worker"}:
            raise ValueError("Agent identities may only be readers or workers")
        if "expires_at" in record and record["expires_at"] is not None:
            expires_at = record["expires_at"]
            if (
                isinstance(expires_at, bool)
                or not isinstance(expires_at, int | float)
                or not math.isfinite(expires_at)
                or expires_at <= 0
            ):
                raise ValueError("Invalid token expires_at")


def _validate_repository(name: str, policy: dict) -> None:
    checks = policy.get("required_checks", [])
    test_checks = policy.get("test_checks", checks)
    if not IDENTIFIER.fullmatch(name) or not checks or len(checks) > 32:
        raise ValueError("Invalid repository policy")
    if len(set(checks)) != len(checks) or any(not IDENTIFIER.fullmatch(c) for c in checks):
        raise ValueError("Invalid required checks")
    if not set(test_checks).issubset(checks):
        raise ValueError("Test checks must be mandatory checks")
    if policy.get("generation", "other") not in GENERATIONS:
        raise ValueError("Repository generation must be legacy, current, platform or other")
    guidance = policy.get("guidance", "")
    if not isinstance(guidance, str) or len(guidance) > 2000:
        raise ValueError("Repository guidance must be short text")
    for key, pattern in (("default_tags", TAG), ("skills", IDENTIFIER)):
        if not _identifier_list(policy.get(key, []), pattern):
            raise ValueError(f"Invalid repository {key}")
    if set(policy) - REPOSITORY_FIELDS:
        raise ValueError("Unknown repository policy fields")
    environment = policy.get("environment")
    if environment is not None:
        try:
            validate_environment(environment)
        except ValueError as exc:
            raise ValueError("Invalid repository environment profile") from exc
    if "input_policy" in policy:
        validate_input_policy(policy["input_policy"])
    overrides = policy.get("overrides", {})
    if not isinstance(overrides, dict):
        raise ValueError("Repository overrides must be an object")
    for team, override in overrides.items():
        if not IDENTIFIER.fullmatch(team) or not isinstance(override, dict):
            raise ValueError("Invalid repository override")
        if set(override) - OVERRIDE_FIELDS:
            raise ValueError("Unknown repository override fields")
        # Additive only: a team override can add rigor, never remove a
        # mandatory check, so no team can weaken another team's policy.
        if not _identifier_list(override.get("additional_checks", [])):
            raise ValueError("Invalid override additional_checks")
        if not _identifier_list(override.get("additional_test_checks", [])):
            raise ValueError("Invalid override additional_test_checks")
        if not _identifier_list(override.get("default_tags_append", []), TAG):
            raise ValueError("Invalid override default_tags_append")
        append = override.get("guidance_append", "")
        if not isinstance(append, str) or len(append) > 2000:
            raise ValueError("Invalid override guidance_append")


def _validate_teams(teams: dict[str, dict]) -> None:
    for team_id, info in teams.items():
        if not IDENTIFIER.fullmatch(team_id) or not isinstance(info, dict):
            raise ValueError("Invalid team registry entry")
        if set(info) - {"display_name", "track", "description"}:
            raise ValueError("Unknown team registry fields")
        display_name = info.get("display_name", team_id)
        if not isinstance(display_name, str) or len(display_name) > 120:
            raise ValueError("Team display_name too long")
        description = info.get("description", "")
        if not isinstance(description, str) or len(description) > 500:
            raise ValueError("Team description too long")
        track = info.get("track")
        if track is not None and (not isinstance(track, str) or not IDENTIFIER.fullmatch(track)):
            raise ValueError("Invalid team track")


def _validate_notifications(notifications: dict) -> None:
    if set(notifications) - NOTIFICATION_FIELDS:
        raise ValueError("Unknown notification fields")
    webhook = notifications.get("slack_webhook")
    if webhook is not None:
        if not isinstance(webhook, str):
            raise ValueError("Notification webhooks must use HTTPS")
        parsed = urlparse(webhook)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("Notification webhooks must use HTTPS")


def _validate_integrations(integrations: dict) -> None:
    if set(integrations) - INTEGRATION_FIELDS:
        raise ValueError("Unknown integration fields")
    ado = integrations.get("azure_devops")
    if ado is None:
        return
    if not isinstance(ado, dict):
        raise ValueError("azure_devops integration must be an object")
    if set(ado) - {
        "organization_url",
        "project",
        "pat",
        "status_context",
        "service_hook_secret",
    }:
        raise ValueError("Unknown azure_devops integration fields")
    parsed = urlparse(str(ado.get("organization_url", "")))
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("azure_devops organization_url must be HTTPS")
    if (
        not isinstance(ado.get("project"), str)
        or not ado["project"].strip()
        or not isinstance(ado.get("pat"), str)
        or not ado["pat"]
    ):
        raise ValueError("azure_devops requires project and a PAT")
    if "service_hook_secret" in ado and (
        not isinstance(ado["service_hook_secret"], str) or not ado["service_hook_secret"].strip()
    ):
        raise ValueError("azure_devops service_hook_secret must be a non-empty string")
    status_context = ado.get("status_context", "ai-verify-theoremgate")
    if not isinstance(status_context, str) or not IDENTIFIER.fullmatch(status_context):
        raise ValueError("Invalid azure_devops status_context")


def _validate_rate_limits(rate_limits: dict) -> None:
    if set(rate_limits) - RATE_LIMIT_FIELDS:
        raise ValueError("Unknown rate_limits fields")
    limit = rate_limits.get("per_identity_per_minute")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError("rate_limits.per_identity_per_minute must be a positive integer")


def _validate_slack(slack: dict) -> None:
    if not slack:
        return
    if set(slack) - SLACK_FIELDS:
        raise ValueError("Unknown slack fields")
    secret = slack.get("signing_secret")
    if secret is not None and (not isinstance(secret, str) or not secret):
        raise ValueError("Invalid slack signing_secret")
    bindings = slack.get("bindings", [])
    if not isinstance(bindings, list):
        raise ValueError("Invalid Slack bindings")
    seen: set[tuple[str, str, str]] = set()
    for raw in bindings:
        if not isinstance(raw, dict) or set(raw) != SLACK_BINDING_FIELDS:
            raise ValueError("Invalid Slack binding")
        if any(not isinstance(raw[k], str) or not raw[k] for k in SLACK_BINDING_FIELDS):
            raise ValueError("Invalid Slack binding")
        if raw["role"] not in {"reader", "worker"} or not IDENTIFIER.fullmatch(raw["team"]):
            raise ValueError("Invalid Slack binding")
        key = (raw["workspace_id"], raw["channel_id"], raw["user_id"])
        if key in seen:
            raise ValueError("Duplicate Slack binding")
        seen.add(key)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    db_path: Path
    tokens: list[dict]
    repositories: dict[str, dict]
    teams: dict[str, dict] = Field(default_factory=dict)
    slack: dict = Field(default_factory=dict)
    notifications: dict = Field(default_factory=dict)
    integrations: dict = Field(default_factory=dict)
    rate_limits: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_policy(self) -> "Settings":
        _validate_identities(self.tokens)
        if not self.tokens or not self.repositories:
            raise ValueError("Configure identities and repositories before serving")
        for name, policy in self.repositories.items():
            _validate_repository(name, policy)
        _validate_teams(self.teams)
        _validate_slack(self.slack)
        _validate_notifications(self.notifications)
        _validate_integrations(self.integrations)
        _validate_rate_limits(self.rate_limits)
        return self

    def repository_policy(self, name: str, team: str) -> dict:
        """The effective policy for one repository as seen by one team.

        Overrides are additive only: a team may gain extra required checks,
        extra test checks, appended guidance and extra default tags. It can
        never remove a check the base policy already requires.
        """
        base = self.repositories[name]
        override = base.get("overrides", {}).get(team, {})
        required = list(
            dict.fromkeys(base["required_checks"] + override.get("additional_checks", []))
        )
        test_checks = base.get("test_checks", base["required_checks"])
        test_checks = list(dict.fromkeys(test_checks + override.get("additional_test_checks", [])))
        guidance = base.get("guidance", "")
        if override.get("guidance_append"):
            guidance = (guidance + "\n\n" + override["guidance_append"]).strip()
        return {
            "required_checks": required,
            "test_checks": test_checks,
            "generation": base.get("generation", "other"),
            "description": base.get("description", ""),
            "guidance": guidance,
            "default_tags": list(base.get("default_tags", []))
            + list(override.get("default_tags_append", [])),
            "skills": base.get("skills", []),
            "environment": (
                validate_environment(base["environment"])
                if base.get("environment") is not None
                else None
            ),
            # Opt-in and base-only: a team override cannot weaken input enforcement.
            "input_policy": (
                validate_input_policy(base["input_policy"]) if "input_policy" in base else None
            ),
        }

    def identity_kind(self, actor: str) -> str | None:
        for record in self.tokens:
            if record["actor"] == actor:
                return cast(str | None, record.get("kind", "human"))
        return None

    def all_team_ids(self) -> set[str]:
        """Every team known to this server, from the registry or token membership."""
        return set(self.teams) | {t for token in self.tokens for t in token["teams"]}


def _resolve_env(section: dict, key: str, target: str) -> None:
    """Only named environment indirection; no credential interpolation in text."""
    if f"{key}_env" in section:
        name = section.pop(f"{key}_env")
        value = os.environ.get(name, "")
        if not value:
            raise ValueError(f"Configured environment variable {name} is missing")
        section[target] = value


def load_settings(path: str | Path) -> Settings:
    path = Path(path).resolve()
    data = json.loads(path.read_text(encoding="utf-8"))
    db_path = Path(os.environ.get("THEOREMGATE_DB_PATH", data["db_path"]))
    data["db_path"] = db_path
    if not db_path.is_absolute():
        data["db_path"] = path.parent / db_path
    _resolve_env(data.get("slack", {}), "signing_secret", "signing_secret")
    _resolve_env(data.get("notifications", {}), "slack_webhook", "slack_webhook")
    ado = data.get("integrations", {}).get("azure_devops")
    if ado is not None:
        _resolve_env(ado, "pat", "pat")
        _resolve_env(ado, "service_hook_secret", "service_hook_secret")
    return Settings.model_validate(data)


def _identity_record(actor, teams, role, token, kind="human", expires_at: float | None = None):
    record: dict[str, Any] = {
        "actor": actor,
        "teams": teams,
        "role": role,
        "kind": kind,
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
    }
    if expires_at is not None:
        record["expires_at"] = expires_at
    return record


STARTER_IDENTITIES = [
    ("admin", ["alpha", "beta"], "admin", "human"),
    ("alpha-developer-1", ["alpha"], "worker", "human"),
    ("alpha-developer-2", ["alpha"], "worker", "human"),
    ("beta-developer-1", ["beta"], "worker", "human"),
    ("alpha-verifier", ["alpha"], "verifier", "human"),
    ("beta-verifier", ["beta"], "verifier", "human"),
    ("alpha-reviewer", ["alpha"], "reviewer", "human"),
    ("alpha-reader", ["alpha"], "reader", "human"),
    ("alpha-claude", ["alpha"], "worker", "agent"),
]


def _identities_for(teams: list[str]) -> list[tuple[str, list[str], str, str]]:
    """One admin across all teams, and per team: a developer, a verifier, a
    reviewer and an agent identity for Claude Tag or unattended Claude Code."""
    identities = [("admin", list(teams), "admin", "human")]
    for team in teams:
        identities += [
            (f"{team}-developer-1", [team], "worker", "human"),
            (f"{team}-verifier", [team], "verifier", "human"),
            (f"{team}-reviewer", [team], "reviewer", "human"),
            (f"{team}-claude", [team], "worker", "agent"),
        ]
    return identities


def bootstrap(directory: str | Path, teams: list[str] | None = None) -> dict:
    directory = Path(directory).resolve()
    if directory.exists():
        raise FileExistsError("Choose a new state directory; existing state is never overwritten")
    if teams is not None:
        if not teams or len(set(teams)) != len(teams):
            raise ValueError("Teams must be a non-empty list of unique identifiers")
        for team in teams:
            if not IDENTIFIER.fullmatch(team):
                raise ValueError(f"Invalid team identifier: {team}")
    directory.mkdir(parents=True, mode=0o700)
    records = []
    identities = STARTER_IDENTITIES if teams is None else _identities_for(teams)
    team_ids = ["alpha", "beta"] if teams is None else list(teams)
    for actor, member_of, role, kind in identities:
        token = secrets.token_urlsafe(36)
        token_file = directory / f"{actor}.token"
        with token_file.open("x", encoding="utf-8") as stream:
            stream.write(token + "\n")
        token_file.chmod(0o600)
        records.append(_identity_record(actor, member_of, role, token, kind))
    config_path = directory / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "db_path": "theoremgate.db",
                "tokens": records,
                "teams": {
                    team: {
                        "display_name": team.replace("-", " ").title(),
                        "description": "Starter team. Edit display_name, track and description in config.json.",
                    }
                    for team in team_ids
                },
                "repositories": {
                    "demo": {
                        "required_checks": ["pytest"],
                        "test_checks": ["pytest"],
                        "generation": "other",
                        "description": "Synthetic starter repository. Replace with real TheoremGate repositories.",
                        "guidance": "Add a failing regression test before the fix. Keep the change minimal.",
                        "default_tags": ["claude:assist"],
                        "skills": [],
                    }
                },
                "notifications": {},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    return {
        "config": str(config_path),
        "credential_directory": str(directory),
        "teams": team_ids,
        "identities": [actor for actor, *_ in identities],
    }


def _atomic_write_config(config_file: Path, data: dict) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=config_file.parent,
            prefix=".identity-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(data, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o600)
        os.replace(temporary, config_file)
    except BaseException:
        if temporary:
            temporary.unlink(missing_ok=True)
        raise


def _add_identity(
    config_file: Path,
    actor: str,
    teams: list[str],
    role: str,
    token_file: Path,
    kind: str = "human",
    expires_at: float | None = None,
) -> dict:
    """Operator-only local configuration edit. Never prints the generated token."""
    config_file, token_file = Path(config_file), Path(token_file)
    if config_file.is_symlink() or token_file.is_symlink():
        raise ValueError("Refusing symlink credential/configuration targets")
    if token_file.exists():
        raise FileExistsError("Credential file already exists")
    data = json.loads(config_file.read_text(encoding="utf-8"))
    token = secrets.token_urlsafe(36)
    data["tokens"].append(_identity_record(actor, teams, role, token, kind, expires_at))
    Settings.model_validate(data)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    with token_file.open("x", encoding="utf-8") as stream:
        stream.write(token + "\n")
    token_file.chmod(0o600)
    try:
        _atomic_write_config(config_file, data)
    except BaseException:
        token_file.unlink(missing_ok=True)
        raise
    result: dict[str, Any] = {
        "actor": actor,
        "role": role,
        "kind": kind,
        "teams": teams,
        "token_file": str(token_file),
        "restart_required": True,
    }
    if expires_at is not None:
        result["expires_at"] = expires_at
    return result


def add_identity(
    config_file: Path,
    actor: str,
    teams: list[str],
    role: str,
    token_file: Path,
    kind: str = "human",
    expires_at: float | None = None,
) -> dict:
    config_file = Path(config_file)
    lock_file = config_file.with_suffix(config_file.suffix + ".lock")
    if lock_file.is_symlink():
        raise ValueError("Refusing symlink lock file")
    lock = lock_file.open("x", encoding="utf-8")
    try:
        with lock:
            return _add_identity(config_file, actor, teams, role, token_file, kind, expires_at)
    finally:
        lock_file.unlink(missing_ok=True)


def _resolve_config_target(config_file: Path | str) -> Path:
    """Return the absolute config path, refusing a symlink before it is followed."""
    candidate = Path(config_file)
    if candidate.is_symlink():
        raise ValueError("Refusing symlink configuration target")
    return candidate.resolve()


def verify_existing_database(db_path: Path) -> Path:
    """Verify an existing TheoremGate SQLite database without creating or mutating it."""
    import sqlite3

    if not db_path.is_file() or db_path.stat().st_size == 0:
        raise ValueError(
            "TheoremGate database not found at the configured db_path; set "
            "THEOREMGATE_DB_PATH to the service database or use POST /v1/admin/tokens/revoke"
        )
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise ValueError(
            "TheoremGate database at db_path is unreadable or not a valid SQLite database"
        ) from exc
    if not {"tasks", "revoked_tokens"}.issubset(tables):
        raise ValueError(
            "TheoremGate database schema not found at the configured db_path; set "
            "THEOREMGATE_DB_PATH to the service database or use POST /v1/admin/tokens/revoke"
        )
    return db_path


def _existing_database(config_file: Path, data: dict) -> Path:
    """Locate an existing TheoremGate database without creating or mutating it.

    Revocation must land in the database the running service reads; silently creating
    a fresh database next to a host-side config or writing into an unrelated SQLite
    file would report success while the live service keeps accepting the token.
    """
    db_path = Path(os.environ.get("THEOREMGATE_DB_PATH", data["db_path"]))
    if not db_path.is_absolute():
        db_path = config_file.parent / db_path
    return verify_existing_database(db_path)


def revoke_identity(
    config_file: Path,
    *,
    actor: str | None = None,
    token_sha256: str | None = None,
    reason: str = "",
) -> dict:
    """Revoke matching identities immediately in SQLite and remove from config.json."""
    from .store import Store

    if not actor and not token_sha256:
        raise ValueError("Provide actor or token_sha256 to revoke")
    config_file = _resolve_config_target(config_file)
    lock_file = config_file.with_suffix(config_file.suffix + ".lock")
    if lock_file.is_symlink():
        raise ValueError("Refusing symlink lock file")
    lock = lock_file.open("x", encoding="utf-8")
    try:
        with lock:
            data = json.loads(config_file.read_text(encoding="utf-8"))
            tokens = data.get("tokens", [])
            matched = [
                rec
                for rec in tokens
                if (token_sha256 and rec.get("token_sha256") == token_sha256)
                or (actor and not token_sha256 and rec.get("actor") == actor)
            ]
            if not matched:
                raise ValueError("No matching identity found to revoke")
            remaining = [rec for rec in tokens if rec not in matched]
            if not remaining:
                raise ValueError("Cannot revoke the last remaining identity in config.json")
            data["tokens"] = remaining
            Settings.model_validate(data)
            store = Store(_existing_database(config_file, data))
            revoked_hashes = [rec["token_sha256"] for rec in matched]
            # One transaction: either every matched token is denied, or none is and the
            # operator can retry. config.json is only rewritten after the commit.
            store.revoke_tokens(revoked_hashes, "cli-operator", reason)
            _atomic_write_config(config_file, data)
            return {
                "revoked_count": len(revoked_hashes),
                "revoked_token_sha256": revoked_hashes,
                "restart_required": False,
            }
    finally:
        lock_file.unlink(missing_ok=True)


def rotate_identity(
    config_file: Path,
    actor: str,
    token_file: Path,
    *,
    keep_previous: bool = False,
    expires_at: float | None = None,
) -> dict:
    """Issue a new token for an existing actor without printing it."""
    token_file = Path(token_file)
    if Path(config_file).is_symlink() or token_file.is_symlink():
        raise ValueError("Refusing symlink credential/configuration targets")
    config_file = _resolve_config_target(config_file)
    if token_file.exists():
        raise FileExistsError("Credential file already exists")
    lock_file = config_file.with_suffix(config_file.suffix + ".lock")
    if lock_file.is_symlink():
        raise ValueError("Refusing symlink lock file")
    lock = lock_file.open("x", encoding="utf-8")
    try:
        with lock:
            data = json.loads(config_file.read_text(encoding="utf-8"))
            tokens = data.get("tokens", [])
            existing = [rec for rec in tokens if rec.get("actor") == actor]
            if not existing:
                raise ValueError(f"Unknown actor: {actor}")
            template = existing[-1]
            token = secrets.token_urlsafe(36)
            new_record = _identity_record(
                actor,
                list(template["teams"]),
                template["role"],
                token,
                template.get("kind", "human"),
                expires_at,
            )
            if keep_previous:
                data["tokens"] = [*tokens, new_record]
            else:
                data["tokens"] = [rec for rec in tokens if rec.get("actor") != actor] + [new_record]
            Settings.model_validate(data)
            replaced = (
                []
                if keep_previous
                else [rec["token_sha256"] for rec in tokens if rec.get("actor") == actor]
            )
            revoked_in_database = False
            if replaced:
                from .store import Store

                try:
                    db_path = _existing_database(config_file, data)
                except ValueError:
                    db_path = None
                if db_path is not None:
                    # Fail closed: the replaced token is denied before config changes.
                    Store(db_path).revoke_tokens(replaced, "cli-operator", "rotated")
                    revoked_in_database = True
            token_file.parent.mkdir(parents=True, exist_ok=True)
            with token_file.open("x", encoding="utf-8") as stream:
                stream.write(token + "\n")
            token_file.chmod(0o600)
            try:
                _atomic_write_config(config_file, data)
            except BaseException:
                token_file.unlink(missing_ok=True)
                raise
            result: dict[str, Any] = {
                "actor": actor,
                "token_file": str(token_file),
                "keep_previous": keep_previous,
                "active_tokens_for_actor": sum(
                    1 for rec in data["tokens"] if rec.get("actor") == actor
                ),
                "restart_required": True,
                "revoked_previous_token_sha256": replaced if revoked_in_database else [],
            }
            if replaced and not revoked_in_database:
                result["warning"] = (
                    "No service database found; the replaced token stays valid on any "
                    "running service until restart or POST /v1/admin/tokens/revoke."
                )
            if expires_at is not None:
                result["expires_at"] = expires_at
            return result
    finally:
        lock_file.unlink(missing_ok=True)


def expires_in_days_to_epoch(days: float) -> float:
    if isinstance(days, bool) or not math.isfinite(days) or days <= 0 or days > 3650:
        raise ValueError("expires_in_days must be between 0 and 3650")
    return time.time() + days * 86400.0
