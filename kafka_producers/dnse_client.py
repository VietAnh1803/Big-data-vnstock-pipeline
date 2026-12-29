"""
Read matched trades from the DNSE Lightspeed API (https://developers.dnse.com.vn).

Only GET /price/{symbol}/trades is implemented. The same key can also read the
account, so nothing here can reach another path.
"""

import base64
import hashlib
import hmac
import uuid
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Any, Dict, List
from urllib.parse import quote

import requests

BASE_URL = "https://openapi.dnse.com.vn"
API_VERSION = "2026-07-23"
ROUND_LOT_BOARD = "G1"  # leaves out odd lots (G4) and put-through deals (T1-T6)
PAGE_LIMIT = 1000
MAX_PAGES = 100


class DnseError(RuntimeError):
    """The API refused a request or sent something that is not a page of trades."""


def signature_header(api_key: str, api_secret: str, method: str, path: str, date: str, nonce: str) -> str:
    """Value of X-Signature: HMAC-SHA256 of the method, path, date and nonce. The query is not signed."""
    text = f"(request-target): {method.lower()} {path}\ndate: {date}\nnonce: {nonce}"
    digest = hmac.new(api_secret.encode(), text.encode(), hashlib.sha256).digest()
    signature = quote(base64.b64encode(digest).decode(), safe="")
    return (
        f'Signature keyId="{api_key}",algorithm="hmac-sha256",'
        f'headers="(request-target) date",signature="{signature}",nonce="{nonce}"'
    )


class DnseClient:
    def __init__(self, api_key: str, api_secret: str, base_url: str = BASE_URL, timeout: float = 15):
        if not api_key or not api_secret:
            raise ValueError("DNSE_API_KEY and DNSE_API_SECRET are required")
        self._api_key = api_key
        self._api_secret = api_secret
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._session = requests.Session()

    def trades(self, symbol: str, start: datetime, end: datetime) -> List[Dict[str, Any]]:
        """
        Return every round-lot trade between two aware datetimes, at most 24 hours apart.

        All pages are read before anything is returned. If one page fails the caller gets
        an error instead of a list with a hole in it.
        """
        params: Dict[str, Any] = {
            "boardId": ROUND_LOT_BOARD,
            "from": int(start.timestamp()),
            "to": int(end.timestamp()),
            "limit": PAGE_LIMIT,
        }
        rows: List[Dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            body = self._get(f"/price/{symbol}/trades", params)
            rows.extend(body.get("trades") or [])
            token = body.get("nextPageToken")
            if not token:
                return rows
            params["nextPageToken"] = token
        raise DnseError(f"{symbol}: more than {MAX_PAGES} pages of trades")

    def _get(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        date = format_datetime(datetime.now(timezone.utc))
        response = self._session.get(
            self._base_url + path,
            params=params,
            headers={
                "X-Api-Key": self._api_key,
                "X-Signature": signature_header(
                    self._api_key, self._api_secret, "GET", path, date, uuid.uuid4().hex
                ),
                "Date": date,
                "version": API_VERSION,
            },
            timeout=self._timeout,
            allow_redirects=False,  # never send the key to another host
        )
        if response.status_code != 200:
            raise DnseError(f"GET {path}: HTTP {response.status_code} {response.text[:200]}")
        body = response.json()
        if not isinstance(body, dict):
            raise DnseError(f"GET {path}: unexpected response")
        return body
