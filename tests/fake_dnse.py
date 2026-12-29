"""
A local stand-in for GET /price/{symbol}/trades of the DNSE Lightspeed API.

The response has the documented fields, but every value is made up: DNSE's terms do not
allow publishing its data, so there is no recorded page in this repository.
"""

import json
import re
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from kafka_producers.dnse_client import signature_header

VIETNAM = timezone(timedelta(hours=7))
API_KEY, API_SECRET = "test-key", "test-secret"


def day_of_trades(*trades, symbol="HPG", day="2026-01-14"):
    """(clock time, price, shares) -> rows as DNSE documents them, volumes in units of 10 shares."""
    rows, total = [], 0
    prices = [price for _, price, _ in trades]
    for index, (clock, price, shares) in enumerate(trades):
        total += shares // 10
        so_far = prices[: index + 1]
        rows.append(
            {
                "marketId": "STO",
                "boardId": "G1",
                "isin": f"VN000000{symbol}0",
                "symbol": symbol,
                "matchPrice": price,
                "matchQtty": shares // 10,
                "side": "BUY",
                "avgPrice": price,
                "totalVolumeTraded": total,
                "grossTradeAmount": 0.0,
                "highestPrice": max(so_far),
                "lowestPrice": min(so_far),
                "openPrice": prices[0],
                "time": f"{day} {clock}",
            }
        )
    return rows


class FakeDnse:
    """Serves `trades[symbol]` newest first, `page_size` rows at a time, and records each query."""

    def __init__(self, page_size=2, host="127.0.0.1", port=0):
        self.trades = {}
        self.page_size = page_size
        self.queries = []
        self.fail_with = None  # HTTP status to answer every request with
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlparse(self.path)
                query = {name: values[0] for name, values in parse_qs(url.query).items()}
                fake.queries.append(query)
                self._send(*fake.answer(url.path, query, self.headers))

            def _send(self, status, body):
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer((host, port), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def answer(self, path, query, headers):
        if self.fail_with:
            return self.fail_with, {"error": "Rate Limit Exceeded"}
        nonce = re.search(r'nonce="([0-9a-f]{32})"', headers.get("X-Signature", ""))
        expected = nonce and signature_header(API_KEY, API_SECRET, "GET", path, headers.get("Date"), nonce.group(1))
        if headers.get("X-Api-Key") != API_KEY or headers.get("X-Signature") != expected:
            return 400, {"code": "OA-400", "message": "Authorization field missing, malformed or invalid"}

        symbol = path.split("/")[2]
        start, end = int(query["from"]), int(query["to"])
        rows = [row for row in self.trades.get(symbol, []) if start <= self._epoch(row) <= end][::-1]
        offset = int(query.get("nextPageToken", 0))
        following = offset + self.page_size
        return 200, {
            "trades": rows[offset:following],
            "nextPageToken": str(following) if following < len(rows) else None,
        }

    @staticmethod
    def _epoch(row):
        return datetime.fromisoformat(row["time"]).replace(tzinfo=VIETNAM).timestamp()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
