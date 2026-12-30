import functools
import json

import pytest

from atsfill import cli, core
from atsfill.cli import parser, run
from atsfill.core import accounts, browser, commands
from atsfill.core.results import Status
from tests.fake import FakeAccount, FakeEmployerAccount


@pytest.fixture
def account(server, monkeypatch) -> FakeAccount:
    adapter = FakeAccount(server)
    monkeypatch.setattr(commands, "adapters", lambda: [adapter])
    monkeypatch.setattr(accounts, "POLL_MS", 100)
    monkeypatch.setattr(
        browser, "login_window", functools.partial(browser.login_window, headless=True)
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", "/nonexistent")
    return adapter


@pytest.fixture
def data(tmp_path):
    return tmp_path / "data"


@pytest.fixture
def url(server) -> str:
    return f"{server}/form.html?account"


def storage_state(path, value: str):
    cookie = {"name": "session", "value": value, "domain": "localhost", "path": "/"} | {
        "expires": -1,
        "httpOnly": False,
        "secure": False,
        "sameSite": "Lax",
    }
    path.write_text(json.dumps({"cookies": [cookie], "origins": []}))
    return path


def test_login_stores_the_session(account, data):
    report = core.login("fakeaccount", data_dir=data)
    assert (report.session, report.reason) == ("signed_in", None)
    assert report.path == data / "users/default/sessions/fakeaccount.json"
    assert report.path.stat().st_mode & 0o777 == 0o600
    (state,) = core.status(data_dir=data).sessions
    assert (state.user, state.adapter, state.session) == ("default", "fakeaccount", "signed_in")


def test_login_gives_up_when_nobody_signs_in(account, data, monkeypatch):
    monkeypatch.setattr(accounts, "LOGIN_TIMEOUT_S", 0.2)
    report = core.login("fakeaccount", data_dir=data)
    assert (report.session, report.reason) == ("missing", "login_timeout")
    assert not report.path.exists()


def test_login_needs_an_adapter_with_accounts(account, data):
    with pytest.raises(ValueError):
        core.login("ashby", data_dir=data)


def test_status_and_logout(account, data, capsys):
    session = data / "users/default/sessions/fakeaccount.json"
    session.parent.mkdir(parents=True)
    storage_state(session, "expired")
    assert run(parser().parse_args(["--data-dir", str(data), "status"])) == 1
    assert json.loads(capsys.readouterr().out)["sessions"][0]["session"] == "signed_out"
    assert core.logout("fakeaccount", data_dir=data).session == "missing"
    assert not session.exists()
    assert run(parser().parse_args(["--data-dir", str(data), "status"])) == 0


def test_a_session_the_system_cannot_tell_is_unknown(account, data, url, capsys, monkeypatch):
    session = data / "users/default/sessions/fakeaccount.json"
    session.parent.mkdir(parents=True)
    storage_state(session, "ok")
    monkeypatch.setattr(account, "signed_in", lambda request, scope: None)  # a challenge page
    assert run(parser().parse_args(["--data-dir", str(data), "status"])) == 0
    assert json.loads(capsys.readouterr().out)["sessions"][0]["session"] == "unknown"
    saved = session.read_bytes()
    result = core.read(url, data_dir=data)
    assert result.status is Status.BLOCKED
    assert result.reason.startswith("session_unknown:")
    assert session.read_bytes() == saved


def test_no_session_is_login_required(account, data, url, monkeypatch):
    monkeypatch.setattr(commands, "open_page", None)  # refused before any launch
    result = core.fill(url, {"name": "Ada"}, data_dir=data)
    assert (result.status, result.reason) == (
        Status.BLOCKED,
        "login_required: run `atsfill login fakeaccount`",
    )


def test_a_given_session_is_loaded(account, data, url, tmp_path):
    session = storage_state(tmp_path / "s.json", "ok")
    result = core.fill(url, {"name": "Ada"}, data_dir=data, sessions={"fakeaccount": session})
    assert result.status is Status.READY, result.reason


def test_an_expired_session_is_login_required(account, data, url, tmp_path):
    session = storage_state(tmp_path / "s.json", "expired")
    result = core.fill(url, {"name": "Ada"}, data_dir=data, sessions={"fakeaccount": session})
    assert (result.status, result.reason) == (
        Status.BLOCKED,
        "login_required: run `atsfill login fakeaccount`",
    )


@pytest.fixture
def employer_account(account, server, monkeypatch) -> FakeEmployerAccount:
    adapter = FakeEmployerAccount(server)
    monkeypatch.setattr(commands, "adapters", lambda: [adapter])
    return adapter


def test_each_employer_has_its_own_session(employer_account, data, server, tmp_path):
    acme = f"{server}/form.html?account&employer=acme"
    report = core.login("fakeaccount", url=acme, data_dir=data)
    assert (report.scope, report.session) == ("acme", "signed_in")
    assert report.path == data / "users/default/sessions/fakeaccount/acme.json"
    same = f"{server}/form.html?employer=Acme&account"
    assert core.fill(same, {"name": "Ada"}, data_dir=data).status is Status.READY
    other = f"{server}/form.html?account&employer=globex"
    result = core.fill(other, {"name": "Ada"}, user="jane", data_dir=data)
    assert (result.status, result.reason) == (
        Status.BLOCKED,
        f"login_required: run `atsfill login fakeaccount --user jane --url '{other}'`",
    )
    (state,) = core.status(data_dir=data).sessions
    assert (state.user, state.scope, state.session) == ("default", "acme", "signed_in")


def test_an_account_per_employer_needs_the_posting(employer_account, data, capsys, monkeypatch):
    monkeypatch.setattr(cli, "adapters", lambda: [employer_account])
    assert run(parser().parse_args(["--data-dir", str(data), "logout", "fakeaccount"])) == 2
    assert "pass --url <posting>" in capsys.readouterr().err


def test_a_scope_is_one_path_segment(tmp_path):
    with pytest.raises(ValueError):
        accounts.session_file(tmp_path, "fakeaccount", "../acme")


def test_read_restores_the_session_when_a_redirect_identifies_the_employer(
    employer_account, data, server
):
    posting = f"{server}/form.html?account&employer=acme"
    report = core.login("fakeaccount", url=posting, data_dir=data)
    assert report.session == "signed_in"
    assert core.read(posting, data_dir=data).status is Status.READY
    link = f"{server}/go/form.html%3Faccount%26employer%3Dacme"
    result = core.read(link, data_dir=data)
    assert result.status is Status.READY, result.reason
