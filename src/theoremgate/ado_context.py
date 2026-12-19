"""Read-only, bounded Azure DevOps work-item context projection."""

from __future__ import annotations

import base64
import json
import re
import time
from urllib.parse import quote, unquote, urlparse

import httpx

from .store import TheoremGateError

MAX_RESPONSE_BYTES = 64 * 1024


def _positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _unsafe_url_input(value):
    return (
        not isinstance(value, str)
        or "\\" in value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    )


class AdoContextService:
    def __init__(self, theoremgate_service, transport=None):
        self.theoremgate = theoremgate_service
        self.transport = transport
        self.config = (theoremgate_service.settings.integrations or {}).get("azure_devops")
        with theoremgate_service.store._connection(write=True) as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS theoremgate_work_items (
                    team TEXT NOT NULL, task_id TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY(team, task_id)
                )"""
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS theoremgate_work_item_requests "
                "(seq INTEGER PRIMARY KEY AUTOINCREMENT)"
            )

    def _auth(self, user, team, write=False):
        if write:
            self.theoremgate._role(user, team, {"worker", "admin"}, "worker_role_required")
            if not self.theoremgate.rate_limiter.allow(user["actor"]):
                raise TheoremGateError(429, "rate_limited")
        else:
            self.theoremgate._member(user, team)

    def _configuration(self):
        config = self.config or {}
        raw = config.get("organization_url", "")
        if _unsafe_url_input(raw):
            raise TheoremGateError(422, "unsupported_ado_host")
        try:
            parsed = urlparse(raw)
        except ValueError as exc:
            raise TheoremGateError(422, "unsupported_ado_host") from exc
        try:
            port = parsed.port
        except ValueError as exc:
            raise TheoremGateError(422, "unsupported_ado_host") from exc
        if (
            parsed.scheme != "https"
            or "@" in parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or port
        ):
            raise TheoremGateError(422, "unsupported_ado_host")
        host = (parsed.hostname or "").lower()
        if host == "dev.azure.com":
            parts = parsed.path.strip("/").split("/") if parsed.path else []
            if len(parts) != 1 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", parts[0]):
                raise TheoremGateError(422, "unsupported_ado_host")
            base = f"https://dev.azure.com/{parts[0]}"
        elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*\.visualstudio\.com", host):
            if parsed.path not in {"", "/"}:
                raise TheoremGateError(422, "unsupported_ado_host")
            base = f"https://{host}"
        else:
            raise TheoremGateError(422, "unsupported_ado_host")
        project = config.get("project")
        if (
            not isinstance(project, str)
            or not project.strip()
            or "/" in project
            or "\\" in project
            or "%" in project
        ):
            raise TheoremGateError(422, "invalid_ado_project")
        project = project.strip()
        return base, project, config.get("pat", "")

    def _link(self, task):
        links = [link for link in task.get("links", []) if link.get("kind") == "work_item"]
        if not links:
            raise TheoremGateError(422, "work_item_link_required")
        if len(links) > 1:
            raise TheoremGateError(422, "ambiguous_work_item")
        return links[0].get("url", "")

    def _parse_link(self, supplied, base, project):
        if _unsafe_url_input(supplied):
            raise TheoremGateError(422, "invalid_work_item_link")
        try:
            parsed = urlparse(supplied)
        except ValueError as exc:
            raise TheoremGateError(422, "invalid_work_item_link") from exc
        try:
            port = parsed.port
        except ValueError as exc:
            raise TheoremGateError(422, "invalid_work_item_link") from exc
        if (
            parsed.scheme != "https"
            or "@" in parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or port
        ):
            raise TheoremGateError(422, "invalid_work_item_link")
        if parsed.hostname != urlparse(base).hostname:
            raise TheoremGateError(422, "work_item_link_mismatch")
        if re.search(r"%(?:2f|5c|2e)", parsed.path, re.IGNORECASE):
            raise TheoremGateError(422, "invalid_work_item_link")
        base_path = urlparse(base).path.strip("/")
        path = parsed.path.strip("/")
        parts = path.split("/")
        if parsed.hostname == "dev.azure.com" and (not parts or parts[0] != base_path):
            raise TheoremGateError(422, "work_item_link_mismatch")
        offset = 1 if parsed.hostname == "dev.azure.com" else 0
        if (
            len(parts) != offset + 4
            or unquote(parts[offset]) != project
            or parts[offset + 1 : offset + 3] != ["_workitems", "edit"]
        ):
            raise TheoremGateError(422, "work_item_link_mismatch")
        if not re.fullmatch(r"[1-9][0-9]*", parts[offset + 3]):
            raise TheoremGateError(422, "invalid_work_item_link")
        return int(parts[offset + 3])

    def _row(self, team, task_id):
        with self.theoremgate.store._connection() as conn:
            row = conn.execute(
                "SELECT body FROM theoremgate_work_items WHERE team=? AND task_id=?",
                (team, task_id),
            ).fetchone()
            return json.loads(row["body"]) if row else None

    def cached(self, conn, task):
        """Read a cache projection on the caller's SQLite snapshot, never network."""
        row = conn.execute(
            "SELECT body FROM theoremgate_work_items WHERE team=? AND task_id=?",
            (task["team"], task["id"]),
        ).fetchone()
        result = json.loads(row["body"]) if row else None
        if result is None:
            return {"freshness": "unavailable", "error": "not_refreshed"}
        try:
            base, project, _ = self._configuration()
            item_id = self._parse_link(self._link(task), base, project)
            expected_url = f"{base}/{quote(project, safe='')}/_workitems/edit/{item_id}"
            if result.get("work_item_url") != expected_url:
                raise ValueError
        except (TheoremGateError, ValueError):
            return {"freshness": "unavailable", "error": "source_mismatch"}
        return result

    def get(self, user, team, task_id):
        self._auth(user, team)
        with self.theoremgate.store._connection() as conn:
            conn.execute("BEGIN")
            task_row = conn.execute(
                "SELECT body FROM tasks WHERE team=? AND id=?", (team, task_id)
            ).fetchone()
            if task_row is None:
                raise TheoremGateError(404, "task_not_found")
            return self.cached(conn, json.loads(task_row["body"]))

    def _save(self, team, task_id, body, request_sequence, source=None):
        with self.theoremgate.store._connection(write=True) as conn:
            if source is not None:
                task_row = conn.execute(
                    "SELECT body FROM tasks WHERE team=? AND id=?", (team, task_id)
                ).fetchone()
                current_task = json.loads(task_row["body"]) if task_row else None
                try:
                    if (
                        current_task is None
                        or self._parse_link(self._link(current_task), source[0], source[1])
                        != source[2]
                    ):
                        return {"freshness": "stale", "error": "stale_work_item_link"}
                except TheoremGateError:
                    return {"freshness": "stale", "error": "stale_work_item_link"}
            row = conn.execute(
                "SELECT body FROM theoremgate_work_items WHERE team=? AND task_id=?",
                (team, task_id),
            ).fetchone()
            old = json.loads(row["body"]) if row else None
            if old and old.get("request_sequence", 0) > request_sequence:
                return old
            failed = body.pop("_refresh_failed", False)
            if failed:
                canonical_url = body["work_item_url"]
                if old and old.get("work_item_url") == canonical_url and old.get("title"):
                    result = dict(old)
                    result.update(
                        {
                            "last_checked_at": body["last_checked_at"],
                            "freshness": "stale",
                            "error": body["error"],
                            "request_sequence": request_sequence,
                        }
                    )
                else:
                    result = body
                    result["freshness"] = "unavailable"
                conn.execute(
                    "INSERT INTO theoremgate_work_items(team,task_id,body) VALUES(?,?,?) "
                    "ON CONFLICT(team,task_id) DO UPDATE SET body=excluded.body",
                    (team, task_id, json.dumps(result, separators=(",", ":"))),
                )
                return result
            same_source = old and old.get("work_item_url") == body.get("work_item_url")
            if old and same_source and body.get("id") and old.get("rev", 0) > body.get("rev", 0):
                return dict(old, freshness="fresh", error="older_work_item_revision")
            if (
                old
                and same_source
                and body.get("id")
                and old.get("rev") == body.get("rev")
                and (old.get("title"), old.get("state")) != (body.get("title"), body.get("state"))
            ):
                return dict(old, freshness="stale", error="inconsistent_revision")
            conn.execute(
                "INSERT INTO theoremgate_work_items(team,task_id,body) VALUES(?,?,?) ON CONFLICT(team,task_id) DO UPDATE SET body=excluded.body",
                (team, task_id, json.dumps(body, separators=(",", ":"))),
            )
        return body

    def _next_sequence(self):
        with self.theoremgate.store._connection(write=True) as conn:
            cursor = conn.execute("INSERT INTO theoremgate_work_item_requests DEFAULT VALUES")
            sequence = cursor.lastrowid
            conn.execute("DELETE FROM theoremgate_work_item_requests WHERE seq=?", (sequence,))
            return sequence

    def refresh(self, user, team, task_id):
        self._auth(user, team, write=True)
        task = self.theoremgate.store.get_task(team, task_id)
        try:
            base, project, pat = self._configuration()
            supplied = self._link(task)
            item_id = self._parse_link(supplied, base, project)
        except TheoremGateError as exc:
            return {"freshness": "unavailable", "error": exc.code}
        captured = time.time()
        request_sequence = self._next_sequence()
        url = f"{base}/{quote(project, safe='')}/_apis/wit/workitems/{item_id}?api-version=7.1&fields=System.Title,System.State,System.TeamProject"
        try:
            headers = {
                "Authorization": "Basic " + base64.b64encode(f":{pat}".encode()).decode(),
                "Accept": "application/json",
            }
            with httpx.Client(
                transport=self.transport, timeout=8.0, follow_redirects=False
            ) as client:
                with client.stream("GET", url, headers=headers) as response:
                    if 300 <= response.status_code < 400:
                        raise ValueError("redirect_rejected")
                    if response.status_code >= 400:
                        raise ValueError("work_item_request_failed")
                    raw = bytearray()
                    for chunk in response.iter_bytes():
                        # Stop at the first over-limit chunk.  Extending first
                        # would allow a malicious SyncByteStream to force an
                        # arbitrarily large allocation before we reject it.
                        remaining = MAX_RESPONSE_BYTES - len(raw)
                        if len(chunk) > remaining:
                            raise ValueError("oversized_work_item_response")
                        raw.extend(chunk)
            payload = json.loads(bytes(raw))
            fields = payload.get("fields") if isinstance(payload, dict) else None
            if (
                not isinstance(payload, dict)
                or not _positive_int(payload.get("id"))
                or payload["id"] != item_id
                or not _positive_int(payload.get("rev"))
                or not isinstance(fields, dict)
            ):
                raise ValueError("invalid_work_item_response")
            title, state, team_project = (
                fields.get("System.Title"),
                fields.get("System.State"),
                fields.get("System.TeamProject"),
            )
            if (
                not isinstance(title, str)
                or not title.strip()
                or len(title) > 500
                or not isinstance(state, str)
                or not state.strip()
                or len(state) > 500
                or team_project != project
            ):
                raise ValueError("invalid_work_item_response")
            body = {
                "work_item_url": f"{base}/{quote(project, safe='')}/_workitems/edit/{item_id}",
                "id": item_id,
                "title": title.strip(),
                "state": state.strip(),
                "rev": payload["rev"],
                "observed_at": captured,
                "last_checked_at": captured,
                "freshness": "fresh",
                "error": None,
                "request_sequence": request_sequence,
            }
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError) as exc:
            # Expected failures of a remote, untrusted response. Programming errors
            # propagate and are not cached as a work-item request failure.
            canonical_url = f"{base}/{quote(project, safe='')}/_workitems/edit/{item_id}"
            body = {
                "work_item_url": canonical_url,
                "id": item_id,
                "last_checked_at": captured,
                "freshness": "unavailable",
                "error": "redirect_rejected"
                if str(exc) == "redirect_rejected"
                else (
                    "invalid_work_item_response"
                    if str(exc) == "invalid_work_item_response"
                    else (
                        "work_item_response_too_large"
                        if str(exc) == "oversized_work_item_response"
                        else "work_item_request_failed"
                    )
                ),
                "request_sequence": request_sequence,
                "_refresh_failed": True,
            }
            return self._save(
                team,
                task_id,
                body,
                request_sequence,
                (base, project, item_id),
            )
        return self._save(team, task_id, body, request_sequence, (base, project, item_id))
