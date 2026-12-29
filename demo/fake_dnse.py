"""
A local stand-in for GET /price/{symbol}/trades of the DNSE Lightspeed API.

It checks the request signature and serves pages, like the real endpoint. The response has
the documented fields, but every value is made up: DNSE's terms do not allow publishing
its data, so there is no recorded page in this repository.

The tests start it in-process. Run as a script it serves a growing day of trades for
docker-compose.demo.yml. The demo tickers do not exist, so nobody can take their prices
for real ones. It uses only the standard library, so the demo needs no extra image.
"""

import base64
import hashlib
import hmac
import json
import os
import random
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

VIETNAM = timezone(timedelta(hours=7))
API_KEY, API_SECRET = "demo-key", "demo-secret"
DEMO_TICKERS = [f"DEMO{letter}" for letter in "ABCDEFGHIJ"]


class Session:
    """One ticker's trading day: turns (clock time, price, shares) into rows as DNSE documents them."""

    def __init__(self, symbol, day):
        self.symbol, self.day = symbol, day
        self.total = 0  # running volume of the day, in units of 10 shares
        self.value = 0.0
        self.open = self.high = self.low = None

    def trade(self, clock, price, shares):
        self.total += shares // 10
        self.value += price * shares
        self.open = self.open or price
        self.high = max(self.high or price, price)
        self.low = min(self.low or price, price)
        return {
            "marketId": "STO",
            "boardId": "G1",
            "isin": f"VN000000{self.symbol}",
            "symbol": self.symbol,
            "matchPrice": price,
            "matchQtty": shares // 10,
            "side": "BUY",
            "avgPrice": round(self.value / (self.total * 10), 3),
            "totalVolumeTraded": self.total,
            "grossTradeAmount": round(self.value / 1e6, 5),  # billion VND
            "highestPrice": self.high,
            "lowestPrice": self.low,
            "openPrice": self.open,
            "time": f"{self.day} {clock}",
        }


def day_of_trades(*trades, symbol="HPG", day="2026-01-14"):
    session = Session(symbol, day)
    return [session.trade(*trade) for trade in trades]


class FakeDnse:
    """Serves `trades[symbol]` newest first, `page_size` rows at a time, and records the last queries."""

    def __init__(self, page_size=2, host="127.0.0.1", port=0):
        self.trades = {}
        self.page_size = page_size
        self.queries = deque(maxlen=1000)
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
        if headers.get("X-Api-Key") != API_KEY or not self._signed(path, headers):
            return 400, {"code": "OA-400", "message": "Authorization field missing, malformed or invalid"}
        route = re.fullmatch(r"/price/([A-Z0-9]+)/trades", path)
        if not route:
            return 404, {"message": "API ROUTE NOT FOUND"}

        start, end = int(query["from"]), int(query["to"])
        rows = [row for row in list(self.trades.get(route[1], [])) if start <= self._epoch(row) <= end][::-1]
        offset = int(query.get("nextPageToken", 0))
        following = offset + self.page_size
        return 200, {
            "trades": rows[offset:following],
            "nextPageToken": str(following) if following < len(rows) else None,
        }

    @staticmethod
    def _signed(path, headers):
        """Check X-Signature as DNSE describes it, without using the client's own code."""
        sent = dict(re.findall(r'(\w+)="([^"]*)"', headers.get("X-Signature", "")))
        text = f"(request-target): get {path}\ndate: {headers.get('Date')}\nnonce: {sent.get('nonce')}"
        expected = base64.b64encode(hmac.new(API_SECRET.encode(), text.encode(), hashlib.sha256).digest())
        return hmac.compare_digest(unquote(sent.get("signature", "")).encode(), expected)

    @staticmethod
    def _epoch(row):
        return datetime.fromisoformat(row["time"]).replace(tzinfo=VIETNAM).timestamp()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


class DemoMarket:
    """Random trades for the demo tickers: half an hour of history, then a few trades every second."""

    KEEP = 10_000  # trades served per ticker; about a third of a day at this pace

    def __init__(self, server, now, seed=None):
        self.server = server
        self.random = random.Random(seed)
        self.price = {ticker: self.random.randint(200, 1200) for ticker in DEMO_TICKERS}  # in ticks of 0.05
        self.day = None
        for seconds in range(1800, 0, -1):
            self.tick(now - timedelta(seconds=seconds))

    def tick(self, now):
        """Add the trades of one second. A new day starts from empty sessions, as on the exchange."""
        day = now.date().isoformat()
        if day != self.day:
            self.day = day
            self.sessions = {ticker: Session(ticker, day) for ticker in DEMO_TICKERS}
            self.server.trades = {ticker: deque(maxlen=self.KEEP) for ticker in DEMO_TICKERS}
        for ticker in DEMO_TICKERS:
            while self.random.random() < 0.25:  # sometimes several trades in one millisecond
                self.price[ticker] = max(100, self.price[ticker] + self.random.choice((-1, 0, 0, 1)))
                self.server.trades[ticker].append(
                    self.sessions[ticker].trade(
                        now.strftime("%H:%M:%S.") + f"{now.microsecond // 1000:03d}",
                        round(self.price[ticker] * 0.05, 2),
                        self.random.randint(1, 50) * 100,
                    )
                )


def main():
    server = FakeDnse(page_size=100, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
    market = DemoMarket(server, datetime.now(VIETNAM))
    print(f"Serving made-up trades of {', '.join(DEMO_TICKERS)}", flush=True)
    while True:
        time.sleep(1)
        market.tick(datetime.now(VIETNAM))


if __name__ == "__main__":
    main()
