import hashlib
import json
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from data import login


@pytest.mark.parametrize(
    "suffix",
    [
        "?auth_code=x&state=wrong",
        "?state=ok",
        "?state=ok&auth_code=x&auth_code=y",
        "/other?state=ok&auth_code=x",
    ],
)
def test_bad_redirect(suffix):
    with pytest.raises(login.LoginError):
        login.callback_code(login.DEFAULT_REDIRECT + suffix, login.DEFAULT_REDIRECT, "ok")


def test_interactive_login(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FYERS_ACCESS_TOKEN", raising=False)
    path = tmp_path / ".env"
    original = "FYERS_CLIENT_ID=app\nFYERS_APP_SECRET=secret\nFYERS_ACCESS_TOKEN=old\nKEEP=yes\n"
    path.write_text(original)
    monkeypatch.setattr(login.sys, "argv", ["login", "--update-env"])
    monkeypatch.setattr(login.sys, "stdin", MagicMock())
    browser = MagicMock()
    monkeypatch.setattr(login.webbrowser, "open", browser)

    def paste(prompt):
        url = browser.call_args.args[0]
        assert "secret" not in url
        state = parse_qs(urlsplit(url).query)["state"][0]
        return login.DEFAULT_REDIRECT + "?state=" + state + "&auth_code=private"

    monkeypatch.setattr(login, "getpass", paste)
    opener = MagicMock()
    monkeypatch.setattr(login, "build_opener", lambda *handlers: opener)
    response = opener.open.return_value.__enter__.return_value
    response.read.return_value = b'{"s":"error","message":"secret"}'
    assert login.main() == 2
    assert path.read_text() == original
    response.read.return_value = b'{"s":"ok","access_token":"new-token"}'
    assert login.main() == 0
    request = opener.open.call_args.args[0]
    assert json.loads(request.data) == {
        "grant_type": "authorization_code",
        "code": "private",
        "appIdHash": hashlib.sha256(b"app:secret").hexdigest(),
    }
    assert path.read_text() == original.replace("=old", "=new-token")
    assert path.stat().st_mode & 0o077 == 0
    captured = capsys.readouterr()
    assert all(s not in captured.out + captured.err for s in ("private", "secret", "new-token"))
