#!/usr/bin/env python3
"""Start the daily workflows as a GitHub App instead of a GitHub ``schedule``.

A GitHub ``schedule`` runs as whoever last edited its cron line and stops when
that account can no longer run Actions. A systemd timer on the runner VM runs
this script instead, so the runs belong to the GitHub App, not a person.

The App's private key is a Key Vault key. The VM's managed identity asks Key
Vault to sign the App JWT, so no GitHub secret is stored on the VM.

Uses only the standard library so it runs on the VM's system Python, outside
any workflow or virtualenv.

Usage: dispatch_workflows.py WORKFLOW_FILE [WORKFLOW_FILE ...]

Environment:
  GITHUB_APP_CLIENT_ID              GitHub App client ID (the JWT issuer).
  GITHUB_APP_KEY_ID                 Versioned Key Vault key ID:
                                    https://<vault>.vault.azure.net/keys/<name>/<version>
  GITHUB_REPOSITORY                 owner/repo (default Azure/AzFilesAutoValidator).
  GITHUB_REF                        Branch to run on (default master).
  AZURE_MANAGED_IDENTITY_CLIENT_ID  User-assigned identity client ID; omit for
                                    a system-assigned identity.
"""

import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GITHUB_API = "https://api.github.com"
IMDS_TOKEN_URL = "http://169.254.169.254/metadata/identity/oauth2/token"
KEY_VAULT_API_VERSION = "7.4"
KEY_ID_PATTERN = re.compile(r"^https://[^/]+/keys/[^/]+/[^/]+$")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _request(method: str, url: str, headers: dict, body: dict | None = None):
    data = None if body is None else json.dumps(body).encode()
    if data is not None:
        headers = {**headers, "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise RuntimeError(f"{method} {url} returned {e.code}: {detail}") from None
    return json.loads(payload) if payload else None


def _github_headers(token: str) -> dict:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def key_vault_token(identity_client_id: str | None) -> str:
    query = {"api-version": "2018-02-01", "resource": "https://vault.azure.net"}
    if identity_client_id:
        query["client_id"] = identity_client_id
    url = f"{IMDS_TOKEN_URL}?{urllib.parse.urlencode(query)}"
    return _request("GET", url, {"Metadata": "true"})["access_token"]


def app_jwt(app_client_id: str, key_id: str, vault_token: str, now: float | None = None) -> str:
    now = int(time.time() if now is None else now)
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    # Backdated for clock drift; GitHub rejects tokens that expire more than 10 minutes out.
    claims = {"iat": now - 60, "exp": now + 540, "iss": app_client_id}
    signing_input = f"{header}.{_b64url(json.dumps(claims).encode())}"
    digest = hashlib.sha256(signing_input.encode()).digest()
    signed = _request(
        "POST",
        f"{key_id}/sign?api-version={KEY_VAULT_API_VERSION}",
        {"Authorization": f"Bearer {vault_token}"},
        {"alg": "RS256", "value": _b64url(digest)},
    )
    return f"{signing_input}.{signed['value'].rstrip('=')}"


def installation_token(jwt: str, repository: str) -> str:
    headers = _github_headers(jwt)
    installation = _request("GET", f"{GITHUB_API}/repos/{repository}/installation", headers)
    token = _request(
        "POST",
        f"{GITHUB_API}/app/installations/{installation['id']}/access_tokens",
        headers,
        {"repositories": [repository.split("/", 1)[1]], "permissions": {"actions": "write"}},
    )
    return token["token"]


def dispatch(token: str, repository: str, workflow: str, ref: str) -> None:
    _request(
        "POST",
        f"{GITHUB_API}/repos/{repository}/actions/workflows/{workflow}/dispatches",
        _github_headers(token),
        {"ref": ref},
    )


def main(workflows: list[str]) -> int:
    if not workflows:
        print("usage: dispatch_workflows.py WORKFLOW_FILE [WORKFLOW_FILE ...]", file=sys.stderr)
        return 2
    app_client_id = os.environ.get("GITHUB_APP_CLIENT_ID", "")
    key_id = os.environ.get("GITHUB_APP_KEY_ID", "")
    if not app_client_id or not KEY_ID_PATTERN.match(key_id):
        print("GITHUB_APP_CLIENT_ID and a versioned GITHUB_APP_KEY_ID are required.", file=sys.stderr)
        return 2
    repository = os.environ.get("GITHUB_REPOSITORY", "Azure/AzFilesAutoValidator")
    ref = os.environ.get("GITHUB_REF", "master")

    vault_token = key_vault_token(os.environ.get("AZURE_MANAGED_IDENTITY_CLIENT_ID"))
    token = installation_token(app_jwt(app_client_id, key_id, vault_token), repository)

    failed = False
    for workflow in workflows:
        try:
            dispatch(token, repository, workflow, ref)
            print(f"Dispatched {workflow} on {repository}@{ref}.")
        except RuntimeError as e:
            failed = True
            print(f"Failed to dispatch {workflow}: {e}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
