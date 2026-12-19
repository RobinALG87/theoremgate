import hashlib
import hmac
import logging
import time
from urllib.parse import urlencode

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from theoremgate.config import Settings
from theoremgate.service import TheoremGateService
from theoremgate.slack import build_router
from theoremgate.store import Store

REPOSITORIES = {"demo": {"required_checks": ["pytest"]}}


def service(tmp_path):
    settings = Settings(
        db_path=tmp_path / "slack.db",
        tokens=[
            {
                "token_sha256": "0" * 64,
                "actor": "a",
                "teams": ["alpha"],
                "role": "worker",
            }
        ],
        repositories=REPOSITORIES,
    )
    return TheoremGateService(settings, Store(settings.db_path))


def headers(body, secret="secret", stamp=None):
    stamp = str(stamp or int(time.time()))
    sig = (
        "v0="
        + hmac.new(secret.encode(), f"v0:{stamp}:".encode() + body, hashlib.sha256).hexdigest()
    )
    return {"x-slack-request-timestamp": stamp, "x-slack-signature": sig}


async def client(svc):
    app = FastAPI()
    app.include_router(
        build_router(
            svc,
            {
                "signing_secret": "secret",
                "bindings": [
                    {
                        "workspace_id": "w",
                        "channel_id": "c",
                        "user_id": "u",
                        "team": "alpha",
                        "actor": "a",
                        "role": "worker",
                    }
                ],
            },
            REPOSITORIES,
        )
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_bad_and_stale_signatures_rejected(tmp_path):
    async with await client(service(tmp_path)) as c:
        body = b"command=/theoremgate&team_id=w&channel_id=c&user_id=u&text=list"
        assert (await c.post("/connectors/slack/commands", content=body)).status_code == 401
        assert (
            await c.post(
                "/connectors/slack/commands",
                content=body,
                headers=headers(body, stamp=int(time.time()) - 301),
            )
        ).status_code == 401


async def test_create_binds_role_and_repository_and_digest(tmp_path):
    svc = service(tmp_path)
    async with await client(svc) as c:
        body = (
            b"command=/theoremgate&team_id=w&channel_id=c&user_id=u&text=create demo "
            + b"a" * 40
            + b" Title"
        )
        # A fixed timestamp keeps the idempotency key identical across both
        # deliveries below regardless of which wall-clock second the test runs in.
        stamp = int(time.time())
        response = await c.post(
            "/connectors/slack/commands",
            content=body,
            headers=headers(body, stamp=stamp),
        )
        assert response.status_code == 200
        assert "Hand to Claude Tag" in response.json()["text"]
        tasks = svc.store.list_tasks("alpha")["items"]
        assert len(tasks) == 1 and tasks[0]["created_by"] == "a"
        # Same signed delivery again is deduplicated through the idempotency key.
        await c.post(
            "/connectors/slack/commands",
            content=body,
            headers=headers(body, stamp=stamp),
        )
        assert len(svc.store.list_tasks("alpha")["items"]) == 1
        task_id = tasks[0]["id"]
        for text, expected in [
            (f"tag {task_id} +claude:ready", "#claude:ready"),
            ("list claude:ready", task_id),
            ("next demo", "@Claude"),
            (f"brief {task_id}", "Definition of done"),
            (f"status {task_id}", "open"),
            ("nonsense", "Use:"),
        ]:
            body = urlencode(
                {
                    "command": "/theoremgate",
                    "team_id": "w",
                    "channel_id": "c",
                    "user_id": "u",
                    "text": text,
                }
            ).encode()
            reply = await c.post("/connectors/slack/commands", content=body, headers=headers(body))
            assert reply.status_code == 200, text
            assert expected in reply.json()["text"], text


async def test_unbound_user_rejected(tmp_path):
    async with await client(service(tmp_path)) as c:
        body = b"command=/theoremgate&team_id=w&channel_id=c&user_id=other&text=list"
        assert (
            await c.post("/connectors/slack/commands", content=body, headers=headers(body))
        ).status_code == 403


async def test_unexpected_error_returns_sanitized_500(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.ERROR)
    svc = service(tmp_path)

    def fail_list(*args):
        raise RuntimeError("sensitive internal detail")

    monkeypatch.setattr(svc, "list_tasks", fail_list)
    async with await client(svc) as c:
        body = b"command=/theoremgate&team_id=w&channel_id=c&user_id=u&text=list"
        response = await c.post("/connectors/slack/commands", content=body, headers=headers(body))

    assert response.status_code == 500
    assert response.json()["text"] == "Internal connector error."
    assert "sensitive internal detail" not in response.text
    assert "Unexpected Slack command failure" in caplog.text


async def test_invalid_create_remains_a_client_error(tmp_path):
    async with await client(service(tmp_path)) as c:
        body = (
            b"command=/theoremgate&team_id=w&channel_id=c&user_id=u"
            b"&text=create demo not-a-sha Title"
        )
        response = await c.post("/connectors/slack/commands", content=body, headers=headers(body))

    assert response.status_code == 400
    assert response.json()["text"] == "Request could not be completed."
