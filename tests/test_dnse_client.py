"""Reading a day of trades over HTTP: signature, paging and errors."""

from datetime import datetime

import pytest

from demo.fake_dnse import API_KEY, API_SECRET, VIETNAM, FakeDnse, day_of_trades
from kafka_producers.dnse_client import DnseClient, DnseError, signature_header

DAY = datetime(2026, 1, 14, tzinfo=VIETNAM)
FIVE_TRADES = day_of_trades(*[(f"09:15:0{i}.070", 25.0, 100) for i in range(5)])


@pytest.fixture
def dnse():
    server = FakeDnse(page_size=2)
    yield server
    server.close()


def client(server, secret=API_SECRET):
    return DnseClient(API_KEY, secret, server.url)


def test_the_signature_matches_the_official_sdk():
    # Reference value from build_signature() of DNSE's own Python SDK (dnse-sdk-openapi 2.4.2).
    header = signature_header(
        "k", "test-secret", "GET", "/price/HPG/trades", "Wed, 14 Jan 2026 02:15:03 +0000", "0123456789abcdef" * 2
    )

    assert header == (
        'Signature keyId="k",algorithm="hmac-sha256",headers="(request-target) date",'
        'signature="MDVMq6lgn8nfgRccatqjAcyrNjN0PGN8pYUKTRMCyrc%3D",nonce="0123456789abcdef0123456789abcdef"'
    )


def test_all_pages_of_the_window_are_read(dnse):
    dnse.trades["HPG"] = FIVE_TRADES

    rows = client(dnse).trades("HPG", DAY, DAY.replace(hour=15))

    assert sorted(row["totalVolumeTraded"] for row in rows) == [10, 20, 30, 40, 50]
    assert len(dnse.queries) == 3


def test_only_round_lots_are_requested(dnse):
    client(dnse).trades("HPG", DAY, DAY.replace(hour=15))

    assert dnse.queries[0]["boardId"] == "G1"


def test_a_wrong_secret_is_an_error_that_does_not_print_the_secret(dnse):
    with pytest.raises(DnseError, match="HTTP 400") as error:
        client(dnse, secret="wrong-secret").trades("HPG", DAY, DAY.replace(hour=15))

    assert "wrong-secret" not in str(error.value)


def test_a_failed_page_returns_no_partial_day(dnse):
    dnse.trades["HPG"] = FIVE_TRADES
    first_page = dnse.answer
    dnse.answer = lambda path, query, headers: (
        (429, {"error": "Rate Limit Exceeded"}) if "nextPageToken" in query else first_page(path, query, headers)
    )

    with pytest.raises(DnseError, match="HTTP 429"):
        client(dnse).trades("HPG", DAY, DAY.replace(hour=15))


def test_missing_credentials_are_reported_at_start():
    with pytest.raises(ValueError, match="DNSE_API_KEY and DNSE_API_SECRET"):
        DnseClient("", "")
