import io
import json
import urllib.error

import pytest

import auth
import identity


class _Stub:
    def __init__(self):
        self.request = None
        self.respond()

    def respond(self, body=None, status=200, exc=None):
        self._body = ({"email": "Operator@Example.com", "email_verified": True}
                      if body is None else body)
        self._status = status
        self._exc = exc

    def __call__(self, request, timeout=None):
        self.request = request
        if self._exc is not None:
            raise self._exc
        if self._status >= 400:
            raise urllib.error.HTTPError(
                request.full_url, self._status, "err", {}, io.BytesIO(b"{}"))
        return io.BytesIO(json.dumps(self._body).encode())


@pytest.fixture
def stub(monkeypatch):
    s = _Stub()
    monkeypatch.setattr(identity.urllib.request, "urlopen", s)
    return s


def test_account_email_reads_userinfo(stub):
    assert identity.account_email("tok") == "operator@example.com"
    assert stub.request.full_url == "https://openidconnect.googleapis.com/v1/userinfo"
    assert stub.request.get_header("Authorization") == "Bearer tok"


def test_no_email_is_empty(stub):
    stub.respond(body={})
    assert identity.account_email("tok") == ""


def test_unverified_email_is_empty(stub):
    stub.respond(body={"email": "operator@example.com", "email_verified": False})
    assert identity.account_email("tok") == ""


def test_server_error_is_retryable(stub):
    stub.respond(status=503)
    with pytest.raises(auth.RefreshRetryable):
        identity.account_email("tok")


def test_timeout_is_retryable(stub):
    stub.respond(exc=TimeoutError())
    with pytest.raises(auth.RefreshRetryable):
        identity.account_email("tok")


@pytest.mark.parametrize("status", [401, 403])
def test_unauthorized_is_retryable(stub, status):
    stub.respond(status=status)
    with pytest.raises(auth.RefreshRetryable):
        identity.account_email("tok")
