"""Fakes shared by the bench-free suite (tests/ at the repo root) and the site suites here."""

import json

import frappe


class Response:
    """A Graph API reply streamed in chunks; buffering the whole body is refused."""

    def __init__(self, status=200, payload=None, *, chunks=None, headers=None):
        self.status_code = status
        self.headers = {"Content-Type": "application/json"} if headers is None else headers
        self.chunks = chunks if chunks is not None else [json.dumps(payload).encode()]
        self.closed = False
        self.consumed = 0

    def iter_content(self, chunk_size):
        assert chunk_size == 8192
        for chunk in self.chunks:
            self.consumed += 1
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def close(self):
        self.closed = True

    @property
    def content(self):
        raise AssertionError("Unbounded response buffering is forbidden")


class Account(frappe._dict):
    def get_password(self, field, **kwargs):
        return self.secret


def account(name="a", app="app-a", secret="secret-a", business="waba-a", phone="phone-a", **kwargs):
    return Account(name=name, app_id=app, secret=secret, business_id=business,
                   phone_id=phone, status="Active", mode="Live", **kwargs)


def payload(phone="phone-a", business="waba-a"):
    return {"object": "whatsapp_business_account", "entry": [{"id": business,
            "changes": [{"field": "messages", "value": {"metadata": {"phone_number_id": phone},
            "messages": [{"id": "wamid.fictional", "from": "15555550100", "type": "text",
                          "text": {"body": "fictional"}}]}}]}]}
