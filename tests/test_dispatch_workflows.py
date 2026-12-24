from __future__ import annotations

import base64
import hashlib
import json

import pytest

import dispatch_workflows

KEY_ID = "https://vault.vault.azure.net/keys/github-app/0123456789abcdef"


def _decode(part: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


@pytest.fixture
def calls(monkeypatch):
    recorded = []

    def fake_request(method, url, headers, body=None):
        recorded.append((method, url, headers, body))
        if url.startswith(dispatch_workflows.IMDS_TOKEN_URL):
            return {"access_token": "vault-token"}
        if url.endswith("/sign?api-version=7.4"):
            return {"value": "c2lnbmF0dXJl"}
        if url.endswith("/installation"):
            return {"id": 42}
        if url.endswith("/access_tokens"):
            return {"token": "installation-token"}
        if "chain-watchdog" in url:
            raise RuntimeError("POST chain-watchdog returned 500: boom")
        return None

    monkeypatch.setattr(dispatch_workflows, "_request", fake_request)
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "Iv1.app")
    monkeypatch.setenv("GITHUB_APP_KEY_ID", KEY_ID)
    monkeypatch.setenv("AZURE_MANAGED_IDENTITY_CLIENT_ID", "mi-client")
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)
    return recorded


def test_key_vault_signs_the_app_jwt(calls):
    jwt = dispatch_workflows.app_jwt("Iv1.app", KEY_ID, "vault-token", now=1_000_000)

    header, claims, signature = jwt.split(".")
    assert _decode(header) == {"alg": "RS256", "typ": "JWT"}
    assert _decode(claims) == {"iat": 999_940, "exp": 1_000_540, "iss": "Iv1.app"}
    assert signature == "c2lnbmF0dXJl"
    _, url, headers, body = calls[0]
    assert url == f"{KEY_ID}/sign?api-version=7.4"
    assert headers["Authorization"] == "Bearer vault-token"
    expected = hashlib.sha256(f"{header}.{claims}".encode()).digest()
    assert body == {"alg": "RS256", "value": dispatch_workflows._b64url(expected)}


def test_dispatches_every_workflow_as_the_app_and_reports_failures(calls, capsys):
    assert dispatch_workflows.main(["chain-watchdog.yml", "scan-marketplace.yml"]) == 1

    assert "client_id=mi-client" in calls[0][1]
    token_request = next(c for c in calls if c[1].endswith("/access_tokens"))
    assert token_request[3] == {"repositories": ["AzFilesAutoValidator"], "permissions": {"actions": "write"}}
    dispatches = [c for c in calls if c[1].endswith("/dispatches")]
    assert [c[1].rsplit("/", 2)[1] for c in dispatches] == ["chain-watchdog.yml", "scan-marketplace.yml"]
    assert all(c[2]["Authorization"] == "Bearer installation-token" and c[3] == {"ref": "master"} for c in dispatches)
    assert "Dispatched scan-marketplace.yml" in capsys.readouterr().out


def test_rejects_an_unversioned_key_before_calling_azure(calls, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_KEY_ID", "https://vault.vault.azure.net/keys/github-app")

    assert dispatch_workflows.main(["scan-marketplace.yml"]) == 2
    assert calls == []
