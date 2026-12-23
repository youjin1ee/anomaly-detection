"""No command may print or log a datasource secret."""

import base64
import logging

import pytest

from anomaly_detection.cli import main
from anomaly_detection.config import load_config
from anomaly_detection.prom import PromClient, QueryError

SECRET = "s3cr3t-value"
DETECTORS = "detectors: [{name: d, query: up}]\n"
URL = "url: 'http://x'"


def flow(body):
    return f"datasource: {{{body}}}\n" + DETECTORS


BAD = {
    "missing username": (flow(f"{URL}, auth: {{type: basic, password: {SECRET}}}"), "username"),
    "expanded variable": (flow(f"{URL}, auth: {{type: '${{S}}'}}"), "datasource.auth.type"),
    "misspelled key": (flow(f"{URL}, auth: {{type: bearer, tokn: {SECRET}}}"), "auth.tokn"),
    "no space after colon": (flow(f"{URL}, auth: {{token:{SECRET}}}"), "auth.token"),
    "secret as a key": (flow(f"{URL}, auth: {{type: bearer, {SECRET}}}"), "auth.<key>"),
    "secret as a header name": (flow(f"{URL}, headers: {{{SECRET}}}"), "headers.<key>"),
    "number as a header name": (flow(f"{URL}, headers: {{90210777: x}}"), "headers.<key>"),
    "header without colon": (flow(f"{URL}, headers: {{Bearer {SECRET}}}"), "datasource.headers"),
    "headers as a list": (flow(f"{URL}, headers: ['A: {SECRET}']"), "datasource.headers"),
    "token of wrong type": (flow(f"{URL}, auth: {{token: [{SECRET}]}}"), "auth.token"),
    "auth as a string": (flow(f"{URL}, auth: '{SECRET}'"), "datasource.auth"),
    "duration": (flow(f"{URL}") + f"defaults: {{interval: {SECRET}}}\n", "defaults.interval"),
    "url scheme": (flow(f"url: 'ftp://u:{SECRET}@x'"), "datasource.url"),
    "url port": (flow(f"url: 'http://u:{SECRET}/a@x'"), "datasource.url"),
    "url path": (flow(f"url: 'http://u:12/{SECRET}@x'"), "datasource.url"),
    "url brackets": (flow(f"url: 'http://u:[{SECRET}]@x'"), "datasource.url"),
    "token with newline": (
        flow(f'{URL}, auth: {{type: bearer, token: "{SECRET}\\n"}}'),
        "auth.token",
    ),
    "token with leading space": (
        flow(f"{URL}, auth: {{type: bearer, token: ' {SECRET}'}}"),
        "auth.token",
    ),
    "header with newline": (flow(f'{URL}, headers: {{X-Key: "{SECRET}\\n"}}'), "headers.X-Key"),
    "unclosed quote": (f'datasource:\n  auth:\n    token: "{SECRET}\n', "in token"),
    "second colon": (f"datasource:\n  auth:\n    password: {SECRET}: x\n", "in password"),
    "tag": (f"datasource:\n  auth:\n    password: !{SECRET}\n", "in password"),
    "alias": (f"datasource:\n  auth:\n    password: *{SECRET}\n", "in password"),
    "typed tag": (f"datasource:\n  timeout: !!float {SECRET}\n", "YAML error"),
}


@pytest.mark.parametrize("command", [["validate"], ["validate", "--check"], ["run"]])
@pytest.mark.parametrize(("text", "field"), BAD.values(), ids=BAD)
def test_invalid_config_names_the_field_only(
    tmp_path, monkeypatch, capsys, caplog, command, text, field
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("S", SECRET)
    path = tmp_path / "bad.yaml"
    path.write_text(text)
    assert main([*command, "--config", str(path)]) == 2
    out = capsys.readouterr()
    assert field in out.err
    assert SECRET not in out.out + out.err + caplog.text
    assert "90210777" not in out.err


def client_for(tmp_path, datasource):
    path = tmp_path / "c.yaml"
    path.write_text(flow(datasource))
    return PromClient(load_config(path).datasource)


def test_url_credentials_are_sent_but_not_logged(fake_prom, tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="httpx")  # other tests raise its level
    url = fake_prom.url.replace("//", f"//user:{SECRET}@")
    client = client_for(tmp_path, f"url: '{url}'")
    client.query_instant("up", 1)
    sent = base64.b64encode(f"user:{SECRET}".encode()).decode()
    assert fake_prom.requests[0]["headers"]["Authorization"] == f"Basic {sent}"
    assert "HTTP Request" in caplog.text
    assert SECRET not in caplog.text and sent not in caplog.text


@pytest.mark.parametrize(
    "auth",
    [
        f"auth: {{type: bearer, token: {SECRET}}}",
        f"auth: {{type: basic, username: u, password: {SECRET}}}",
        f"headers: {{X-Key: {SECRET}}}",
        f"auth: {{type: basic, username: {SECRET}, password: ''}}",
        f"headers: {{authorization: Bearer {SECRET}}}",
    ],
)
def test_store_echoing_a_secret_is_masked(fake_prom, tmp_path, auth):
    body = "x" * 190 + SECRET  # across the 200 character cut
    fake_prom.handler = lambda p, q: (401, {"status": "error", "error": body})
    client = client_for(tmp_path, f"url: '{fake_prom.url}', {auth}")
    with pytest.raises(QueryError, match="HTTP 401") as error:
        client.query_instant("up", 1)
    assert SECRET[:4] not in str(error.value)


def test_token_file_with_two_lines_is_refused_without_quoting_it(tmp_path):
    token = tmp_path / "token"
    token.write_text(f"{SECRET}\n{SECRET}\n")
    auth = f"auth: {{type: bearer, token_file: '{token}'}}"
    with pytest.raises(ValueError, match="token_file") as error:
        client_for(tmp_path, f"url: 'http://x', {auth}")
    assert SECRET not in str(error.value)


def test_store_echoing_a_token_given_as_url_user_name_is_masked(fake_prom, tmp_path):
    fake_prom.handler = lambda p, q: (401, {"status": "error", "error": f"bad {SECRET}"})
    client = client_for(tmp_path, f"url: '{fake_prom.url.replace('//', f'//{SECRET}@')}'")
    with pytest.raises(QueryError, match="bad \\*\\*\\*"):
        client.query_instant("up", 1)


@pytest.mark.parametrize(
    "wrap",
    [lambda s: {"status": "error", "error": {"got": s}}, lambda s: [s]],
    ids=["dict", "list"],
)
def test_structured_store_error_is_not_quoted(fake_prom, tmp_path, wrap):
    secret = "s3cr3t\\value"
    fake_prom.handler = lambda p, q: (401, wrap(secret))
    client = client_for(tmp_path, f"url: '{fake_prom.url}', headers: {{X-Key: '{secret}'}}")
    with pytest.raises(QueryError, match="HTTP 401: no error message"):
        client.query_instant("up", 1)


@pytest.mark.parametrize(("kind", "key"), [("bearer", "token"), ("basic", "password")])
def test_unreadable_secret_file_does_not_quote_the_path(tmp_path, kind, key):
    auth = f"auth: {{type: {kind}, username: u, {key}_file: {SECRET}}}"
    with pytest.raises(OSError, match=f"{key}_file") as error:
        client_for(tmp_path, f"url: 'http://x', {auth}")
    assert SECRET not in str(error.value)
