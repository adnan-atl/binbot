"""POST /webhooks/meta only accepts bodies signed with the app secret (X-Hub-Signature-256)."""
import hashlib
import hmac
import json

import pytest

from app.core.config import get_settings

BODY = json.dumps({"entry": [{"changes": [{"value": {"messages": [
    {"from": "447700900999", "type": "text", "text": {"body": "hi"}}]}}]}]}).encode()


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setenv("META_APP_SECRET", "s3cret")
    get_settings.cache_clear()
    yield "s3cret"
    monkeypatch.delenv("META_APP_SECRET")
    get_settings.cache_clear()


def _post(client, body, sig=None):
    headers = {"Content-Type": "application/json"}
    if sig is not None:
        headers["X-Hub-Signature-256"] = sig
    return client.post("/webhooks/meta", content=body, headers=headers)


def test_signed_body_is_accepted(client, secret):
    r = _post(client, BODY, _sign(BODY, secret))
    assert r.status_code == 200 and r.json() == {"ok": True}


@pytest.mark.parametrize("sig", [None, "", "sha256=deadbeef", "sha1=abc"])
def test_missing_or_wrong_signature_is_rejected(client, secret, sig):
    assert _post(client, BODY, sig).status_code == 403


def test_signature_for_a_different_body_is_rejected(client, secret):
    assert _post(client, BODY + b" ", _sign(BODY, secret)).status_code == 403


def test_wrong_secret_is_rejected(client, secret):
    assert _post(client, BODY, _sign(BODY, "other")).status_code == 403


def test_no_secret_skips_the_check_for_local_testing(client):
    assert _post(client, BODY).status_code == 200


@pytest.fixture
def live(monkeypatch):
    """The settings the live server runs with, as far as security goes."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("MESSAGE_PROVIDER", "meta")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


@pytest.mark.parametrize("text", ["STOP", "DELETE YES", "hi"])
def test_nobody_can_pretend_to_be_a_resident_in_production(client, live, text):
    r = client.post("/api/inbound", json={"phone": "+447700900123", "text": text})
    assert r.status_code == 404


def test_the_pretend_inbound_goes_whenever_real_messages_go_out(client, monkeypatch):
    monkeypatch.setenv("MESSAGE_PROVIDER", "meta")
    get_settings.cache_clear()
    try:
        assert client.post("/api/inbound", json={"phone": "+447700900123", "text": "hi"}).status_code == 404
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_a_missing_secret_closes_the_webhook_in_production(client, live):
    assert _post(client, BODY).status_code == 403
    assert _post(client, BODY, _sign(BODY, "")).status_code == 403


def test_the_api_docs_are_not_public():
    """Checked in a fresh process: the app decides when it's imported."""
    import os
    import subprocess
    import sys
    code = ("from fastapi.testclient import TestClient; from app.main import app; c = TestClient(app); "
            "print([c.get(p).status_code for p in ('/docs', '/redoc', '/openapi.json')])")
    for env, want in (("production", "[404, 404, 404]"), ("local", "[200, 200, 200]")):
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                             env={**os.environ, "APP_ENV": env})
        assert out.stdout.strip() == want
