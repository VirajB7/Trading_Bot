"""Interactive FYERS sign-in for the existing local .env file."""

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import warnings
import webbrowser
from getpass import GetPassWarning, getpass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPSHandler, Request, build_opener

from data.fyers_sample import _NoRedirect, _tls_context

BASE = "https://api-t1.fyers.in/api/v3/"
DEFAULT_REDIRECT = "https://trade.fyers.in/api-login/redirect-uri/index.html"


class LoginError(Exception):
    """Safe diagnostic without provider responses or credentials."""


def field(text: str, name: str) -> str:
    matches = re.findall(rf"(?m)^[ \t]*(?:export[ \t]+)?{name}[ \t]*=[ \t]*(.*)$", text)
    if len(matches) != 1:
        raise LoginError(f"Expected one {name} line in .env")
    return matches[0].strip().strip("\"'")


def callback_code(url: str, redirect: str, state: str) -> str:
    target = urlsplit(url.strip())
    if target._replace(query="").geturl() != redirect:
        raise LoginError("Unexpected redirect. Copy the full browser address after FYERS login.")
    params = parse_qs(target.query, keep_blank_values=True)
    codes = params.get("auth_code", [])
    if params.get("state") != [state] or len(codes) != 1 or not codes[0]:
        raise LoginError("Missing code or mismatched login. Restart and use the newest tab.")
    return codes[0]


def exchange(client: str, secret: str, code: str) -> str:
    payload = {
        "grant_type": "authorization_code",
        "appIdHash": hashlib.sha256(f"{client}:{secret}".encode()).hexdigest(),
        "code": code,
    }
    request = Request(
        BASE + "validate-authcode",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "nifty-straddle-bot/0.1"},
    )
    opener = build_opener(_NoRedirect(), HTTPSHandler(context=_tls_context()))
    with opener.open(request, timeout=30) as response:
        result = json.load(response)
    if not isinstance(result, dict) or result.get("s") != "ok":
        raise LoginError("FYERS rejected the login. Check the app details and start again.")
    token = result.get("access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
        raise LoginError("Invalid FYERS token response")
    return token


def update(path: Path, original: str, token: str) -> None:
    """Replace just the token assignment with an owner-only atomic file."""
    field(original, "FYERS_ACCESS_TOKEN")
    updated = re.sub(
        r"(?m)^[ \t]*(?:export[ \t]+)?FYERS_ACCESS_TOKEN[ \t]*=.*$",
        lambda _: "FYERS_ACCESS_TOKEN=" + token,
        original,
    )
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tmp.write_text(updated, encoding="utf-8")
        if path.is_symlink() or path.read_text(encoding="utf-8") != original:
            raise LoginError(".env changed during login. Restart the command.")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--update-env",
        action="store_true",
        required=True,
        help="Replace FYERS_ACCESS_TOKEN in the existing private .env",
    )
    parser.add_argument(
        "--redirect-uri", default=DEFAULT_REDIRECT, help="Exact registered callback for your app"
    )
    args = parser.parse_args()
    path = Path(".env")
    try:
        if not sys.stdin.isatty() or path.is_symlink() or not path.is_file():
            raise LoginError("Run from the project terminal with a regular .env file.")
        if os.getenv("FYERS_ACCESS_TOKEN"):
            raise LoginError("Run unset FYERS_ACCESS_TOKEN first so .env takes effect.")
        original = path.read_text(encoding="utf-8")
        client = field(original, "FYERS_CLIENT_ID")
        secret = field(original, "FYERS_APP_SECRET")
        field(original, "FYERS_ACCESS_TOKEN")
        redirect = args.redirect_uri
        uri = urlsplit(redirect)
        if (
            not client
            or not secret
            or not uri.hostname
            or uri.query
            or uri.fragment
            or uri.username
            or (
                uri.scheme != "https"
                and not (uri.scheme == "http" and uri.hostname in ("localhost", "127.0.0.1"))
            )
        ):
            raise LoginError("Check app credentials and registered HTTPS or localhost callback.")
        state = secrets.token_hex(24)
        url = (
            BASE
            + "generate-authcode?"
            + urlencode(
                {
                    "client_id": client,
                    "redirect_uri": redirect,
                    "response_type": "code",
                    "state": state,
                }
            )
        )
        print("Sign in on FYERS and complete 2FA. Copy the full URL with Cmd+L, Cmd+C.")
        if not webbrowser.open(url):
            raise LoginError("Could not open the browser. Check the default browser settings.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            url = getpass("Paste the full redirected URL here (hidden), then press Return: ")
        token = exchange(client, secret, callback_code(url, redirect, state))
        update(path, original, token)
        print("Updated FYERS_ACCESS_TOKEN in .env. Clear the clipboard by copying ordinary text.")
        return 0
    except LoginError as exc:
        print(exc, file=sys.stderr)
    except (OSError, ValueError, EOFError, KeyboardInterrupt, GetPassWarning):
        print(
            "Login interrupted or exchange failed. Check the connection and restart.",
            file=sys.stderr,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
