"""The registry guard must never mistake authentication/outage for absence."""

from unittest.mock import Mock

import pytest
import requests

from scripts.registry_preflight import PreflightError, ensure_absent, main


def response(status=200, body=None, headers=None):
    return Mock(status_code=status, json=Mock(return_value=body), headers=headers or {})


def session_for(probe):
    session = Mock()
    session.get.side_effect = [response(body={"token": "bearer"}), response(), probe]
    return session


def probe(session):
    return ensure_absent(session, "owner/repo", "v1.2.3", "actor", "stored-token")


@pytest.mark.parametrize("code", ["NAME_UNKNOWN", "MANIFEST_UNKNOWN"])
def test_only_authenticated_standard_not_found_is_absent(code):
    session = session_for(response(404, {"errors": [{"code": code}]}))
    assert probe(session) is None
    calls = session.get.call_args_list
    assert calls[0].kwargs["auth"] == ("actor", "stored-token")
    assert calls[0].kwargs["params"]["scope"] == "repository:owner/repo:pull,push"
    assert calls[1].args[0] == "https://ghcr.io/v2/"
    assert calls[2].args[0] == "https://ghcr.io/v2/owner/repo/manifests/v1.2.3"
    assert calls[2].kwargs["headers"]["Authorization"] == "Bearer bearer"
    for call in calls:
        assert call.kwargs["allow_redirects"] is False
        assert call.kwargs["timeout"] == 20


@pytest.mark.parametrize("status", [301, 302, 400, 401, 403, 429, 500, 502, 503])
def test_probe_unknown_status_always_stops(status):
    with pytest.raises(PreflightError):
        probe(session_for(response(status)))


@pytest.mark.parametrize("body", [
    {}, [], None, {"errors": []}, {"errors": [{}]}, {"errors": "MANIFEST_UNKNOWN"},
    {"errors": [{"code": "UNAUTHORIZED"}]},
    {"errors": [{"code": "MANIFEST_UNKNOWN"}, {"code": "DENIED"}]},
])
def test_ambiguous_404_always_stops(body):
    with pytest.raises(PreflightError):
        probe(session_for(response(404, body)))


def test_non_json_404_stops():
    result = response(404)
    result.json.side_effect = ValueError("not json")
    with pytest.raises(PreflightError, match="invalid JSON"):
        probe(session_for(result))


@pytest.mark.parametrize("digest", ["sha256:" + "a" * 64, "", "invalid"])
def test_existing_image_never_gets_overwritten(digest):
    with pytest.raises(PreflightError, match="already exists") as exc:
        probe(session_for(response(200, headers={"Docker-Content-Digest": digest})))
    if digest.startswith("sha256:"):
        assert digest in str(exc.value)
        assert "recover only" in str(exc.value)


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_authentication_exchange_failure_never_probes_manifest(status):
    session = Mock()
    session.get.return_value = response(status)
    with pytest.raises(PreflightError, match="token exchange"):
        probe(session)
    assert session.get.call_count == 1


@pytest.mark.parametrize("body", [{}, {"token": ""}, {"token": None}, {"token": 123}])
def test_missing_token_never_probes_manifest(body):
    session = Mock()
    session.get.return_value = response(body=body)
    with pytest.raises(PreflightError):
        probe(session)
    assert session.get.call_count == 1


def test_authenticated_v2_check_must_succeed():
    session = Mock()
    session.get.side_effect = [response(body={"token": "bearer"}), response(401)]
    with pytest.raises(PreflightError, match="authentication check"):
        probe(session)
    assert session.get.call_count == 2


@pytest.mark.parametrize("error", [requests.ConnectionError(), requests.Timeout(), requests.exceptions.SSLError()])
def test_network_errors_are_not_absence(error):
    session = Mock()
    session.get.side_effect = error
    with pytest.raises(requests.RequestException):
        probe(session)


def test_missing_credentials_do_not_attempt_anonymous_lookup():
    session = Mock()
    with pytest.raises(PreflightError, match="credentials"):
        ensure_absent(session, "owner/repo", "v1.2.3", "actor", "")
    session.get.assert_not_called()


def test_main_uses_only_explicit_credentials_and_redacts_network_error(monkeypatch, capsys):
    session = Mock()
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=False)
    session.get.side_effect = requests.ConnectionError("stored-token must not appear")
    monkeypatch.setattr(requests, "Session", lambda: session)
    monkeypatch.setattr("sys.argv", ["registry_preflight", "--repository", "owner/repo", "--tag", "v1.2.3"])
    monkeypatch.setenv("GITHUB_ACTOR", "actor")
    monkeypatch.setenv("GHCR_TOKEN", "stored-token")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    assert session.trust_env is False
    assert "stored-token" not in capsys.readouterr().err
