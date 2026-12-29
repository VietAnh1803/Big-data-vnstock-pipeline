#!/usr/bin/env python3
"""
Vietnam Stock Real Data Producer
Polls matched trades from the DNSE Lightspeed API and publishes them to Kafka
"""

import os
import json
import logging
import time
from datetime import datetime, timedelta
from typing import List, Dict, Any, Set
from concurrent.futures import ThreadPoolExecutor, as_completed
from kafka import KafkaProducer
from kafka.errors import KafkaError
import pytz

try:
    from kafka_producers.dnse_client import BASE_URL, DnseClient
    from kafka_producers.trade_events import EventKey, event_key, missing_shares, trades_to_events
except ImportError:  # the Docker image runs this file from /app
    from dnse_client import BASE_URL, DnseClient
    from trade_events import EventKey, event_key, missing_shares, trades_to_events

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Each poll asks again for the last minute before the newest published trade, in case the
# source delivers some trades late. Trades already published are filtered out.
POLL_OVERLAP = timedelta(seconds=60)

class VietnamStockRealDataProducer:
    """Polls matched trades of a ticker rotation and publishes each trade once"""

    def __init__(self):
        self.kafka_bootstrap_servers = os.getenv('KAFKA_BOOTSTRAP_SERVERS', 'localhost:9092')
        self.collection_interval = int(os.getenv('COLLECTION_INTERVAL', '30'))  # seconds
        self.market_open_hour = int(os.getenv('MARKET_OPEN_HOUR', '9'))
        self.market_close_hour = int(os.getenv('MARKET_CLOSE_HOUR', '15'))
        self.timezone = pytz.timezone('Asia/Ho_Chi_Minh')
        self.max_workers = int(os.getenv('MAX_WORKERS', '8'))
        base_url = os.getenv("DNSE_BASE_URL", "").strip() or BASE_URL
        self.source = DnseClient(
            os.getenv("DNSE_API_KEY", "").strip(), os.getenv("DNSE_API_SECRET", "").strip(), base_url
        )
        # Rows from any other address (the demo, DNSE's sandbox) must never look like market data.
        self.data_source = "DNSE" if base_url == BASE_URL else "DEMO"
        self.ignore_market_hours = os.getenv("IGNORE_MARKET_HOURS", "false").strip().lower() == "true"
        self.max_requests_per_minute = int(os.getenv("MAX_REQUESTS_PER_MINUTE", "100"))
        self.use_largecap_first = os.getenv("USE_LARGECAP_FIRST", "true").strip().lower() == "true"
        self.max_tickers_in_rotation = int(os.getenv("MAX_TICKERS_IN_ROTATION", "30"))
        self._ticker_cursor = 0
        self._published: Dict[str, Set[EventKey]] = {}  # today's published trades per ticker
        self.vn_market_holidays = self._load_vn_market_holidays()

        self.producer = self._init_kafka_producer()
        self.popular_stocks = self._load_tickers()
        self.popular_stocks = self._optimize_ticker_universe(self.popular_stocks)
        self.market_indices = ['VNINDEX', 'HNXINDEX', 'UPCOMINDEX', 'VN30']

        logger.info(f"Loaded {len(self.popular_stocks)} Vietnam stocks for real data collection")

    def _load_vn_market_holidays(self) -> set[str]:
        """Load Vietnamese market holiday list in YYYY-MM-DD format."""
        raw = os.getenv("VN_MARKET_HOLIDAYS", "").strip()
        holidays = {d.strip() for d in raw.split(",") if d.strip()} if raw else set()
        return holidays

    def _init_kafka_producer(self):
        """Initialize Kafka Producer"""
        try:
            producer = KafkaProducer(
                bootstrap_servers=self.kafka_bootstrap_servers,
                value_serializer=lambda v: json.dumps(v).encode('utf-8'),
                acks='all',
                retries=3,
                batch_size=32768,
                linger_ms=100,
                buffer_memory=67108864,
                max_block_ms=60000,
                request_timeout_ms=30000
            )
            logger.info("Kafka Producer initialized successfully")
            return producer
        except KafkaError as e:
            logger.error(f"Kafka Producer initialization failed: {e}")
            exit(1)

    def _load_tickers(self) -> List[str]:
        """Load tickers from env/file if provided; fallback to top200_tickers.txt, then curated list."""
        tickers_env = os.getenv('TICKERS')
        tickers_file = os.getenv('TICKERS_FILE', '').strip()
        
        # Priority 1: TICKERS environment variable
        if tickers_env:
            items = [t.strip().upper() for t in tickers_env.split(',') if t.strip()]
            if items:
                logger.info(f"Loaded {len(items)} tickers from TICKERS env variable")
                return items
        
        # Priority 2: TICKERS_FILE environment variable
        if tickers_file:
            try:
                with open(tickers_file, 'r') as f:
                    items = [line.strip().upper() for line in f if line.strip() and not line.startswith('#')]
                if items:
                    logger.info(f"Loaded {len(items)} tickers from TICKERS_FILE: {tickers_file}")
                    return items
            except Exception as e:
                logger.warning(f"Failed to read TICKERS_FILE '{tickers_file}': {e}")
        
        # Priority 3: Try default top200_tickers.txt file
        default_file = '/app/data/top200_tickers.txt'
        try:
            with open(default_file, 'r') as f:
                items = [line.strip().upper() for line in f if line.strip() and not line.startswith('#')]
                if items:
                    logger.info(f"Loaded {len(items)} tickers from default file: {default_file}")
                    return items
        except Exception as e:
            logger.warning(f"Failed to read default tickers file '{default_file}': {e}")
        
        # Fallback: curated list (~60)
        logger.warning("Using fallback curated list (~60 tickers). Consider providing TICKERS_FILE for more tickers.")
        return [
            # VN30 core
            'VCB', 'VIC', 'VHM', 'HPG', 'FPT', 'MWG', 'PNJ', 'VNM', 'GAS', 'PLX',
            'SAB', 'VRE', 'SSI', 'HCM', 'VND', 'CTG', 'BID', 'MBB', 'TCB', 'ACB',
            'MSN', 'VPB', 'GVR', 'POW', 'VJC',

            # Large-cap banks & finance
            'STB', 'HDB', 'SSB', 'EIB', 'SHB', 'OCB', 'LPB', 'VIB', 'TPB', 'VCI',

            # Real estate & retail
            'VPI', 'VSC', 'KDH', 'PDR', 'VRE', 'NVL', 'NLG',

            # Industrial & utilities
            'GEX', 'REE', 'VSH', 'POW', 'PLX', 'PVT', 'PVD', 'GAS', 'DGC',

            # Consumer & materials
            'DPM', 'DCM', 'HSG', 'VHC', 'ANV', 'SAB', 'MSN', 'PNJ', 'MWG',

            # Transport & logistics
            'HVN', 'HAH', 'VTP',

            # Additional diversified/liquid names
            'HPG', 'HAG', 'HAX', 'VGC', 'VTO'
        ]

    def _optimize_ticker_universe(self, tickers: List[str]) -> List[str]:
        """
        Optimize ticker rotation for the API rate limit:
        - prioritize large/liquid tickers first
        - cap rotation universe to improve revisit frequency
        """
        if not tickers:
            return tickers

        deduped = list(dict.fromkeys([t.strip().upper() for t in tickers if t.strip()]))
        if not deduped:
            return deduped

        # Prioritized large-cap/liquid basket (VN30/banks/market leaders).
        priority_order = [
            "VCB", "BID", "CTG", "TCB", "MBB", "ACB", "VPB", "HDB", "STB", "EIB",
            "VIC", "VHM", "VRE", "NVL", "KDH", "NLG",
            "HPG", "GVR", "DGC", "GAS", "PLX", "POW",
            "FPT", "MWG", "PNJ", "VNM", "MSN", "SAB",
            "SSI", "VND", "HCM", "VCI",
            "VJC", "HVN", "HAH", "VTP",
        ]

        if self.use_largecap_first:
            priority = [t for t in priority_order if t in deduped]
            remain = [t for t in deduped if t not in set(priority)]
            ordered = priority + remain
        else:
            ordered = deduped

        if self.max_tickers_in_rotation > 0:
            ordered = ordered[: self.max_tickers_in_rotation]

        logger.info(
            "Ticker rotation optimized: total=%s, largecap_first=%s, top10=%s",
            len(ordered),
            self.use_largecap_first,
            ",".join(ordered[:10]),
        )
        return ordered

    def _is_market_open(self) -> bool:
        """Check if the Vietnam stock market is open (GMT+7)"""
        if self.ignore_market_hours:
            return True
        now_utc = datetime.now(pytz.utc)
        now_hcm = now_utc.astimezone(self.timezone)
        now_date = now_hcm.date()
        date_key = now_date.isoformat()
        month_day = now_date.strftime("%m-%d")

        # Fixed-date public holidays (approx baseline, can override via VN_MARKET_HOLIDAYS)
        fixed_holidays = {"01-01", "04-30", "05-01", "09-02"}
        if date_key in self.vn_market_holidays or month_day in fixed_holidays:
            return False
        
        # Check if it's a weekday
        if now_hcm.weekday() >= 5:  # Saturday = 5, Sunday = 6
            return False
            
        # Check market hours (9:00 - 15:00 GMT+7)
        if self.market_open_hour <= now_hcm.hour < self.market_close_hour:
            return True
        return False

    def _published_today(self, ticker: str, now: datetime) -> Set[EventKey]:
        """Keys of the trades already published today; yesterday's keys are dropped."""
        keys = self._published.get(ticker, set())
        if keys and max(key[1] for key in keys)[:10] != now.date().isoformat():
            keys = set()
        self._published[ticker] = keys
        return keys

    def _fetch_new_trades(self, ticker: str) -> List[Dict[str, Any]]:
        """
        Fetch the trades of a ticker matched since the last published one.

        The first poll of the day, or after a restart, reads the whole session so far.
        The consumer ignores the trades it already has.
        """
        now = datetime.now(self.timezone)
        published = self._published_today(ticker, now)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        total_before = 0
        if published:
            _, last_time, last_id = max(published, key=lambda key: key[1:])
            start = max(start, datetime.fromisoformat(last_time) - POLL_OVERLAP)
            total_before = int(last_id)

        try:
            trades = self.source.trades(ticker, start, now)
        except Exception as e:  # the next poll starts from the same trade, so nothing is lost
            logger.error("Error fetching trades for %s: %s", ticker, e)
            return []

        events = trades_to_events(trades, ticker, now, self.data_source)
        if len(events) < len(trades):
            logger.warning("%s: skipped %s trades without price, volume or time", ticker, len(trades) - len(events))

        new_events = [event for event in events if event_key(event) not in published]
        missing = missing_shares(new_events, total_before)
        if missing > 0:
            logger.warning("%s: %s matched shares are in the day's total but in no trade received", ticker, missing)
        return new_events

    def _publish_to_kafka(self, topic: str, ticker: str, events: List[Dict[str, Any]]) -> None:
        """
        Publish events and wait for the broker to acknowledge all of them.

        The trades are remembered as published only after that. If a send fails the
        exception goes to the caller and the next poll sends the same trades again;
        the consumer ignores the ones it already has.
        """
        futures = [self.producer.send(topic, key=ticker.encode("utf-8"), value=event) for event in events]
        self.producer.flush()
        for future in futures:
            future.get(timeout=30)

        self._published.setdefault(ticker, set()).update(event_key(event) for event in events)
        logger.info(f"Published to topic '{topic}': {ticker} ({len(events)} trades)")

    def collect_real_realtime_quotes(self):
        """Collect the new trades of the next tickers in the rotation"""
        if not self._is_market_open():
            logger.info("Market is closed. Skipping real-time quote collection.")
            return

        # Respect the API rate limit by selecting a capped ticker slice per cycle.
        per_cycle_limit = max(1, int(self.max_requests_per_minute * self.collection_interval / 60))
        selected_tickers = self._select_tickers_for_cycle(per_cycle_limit)
        logger.info(
            f"Collecting REAL-TIME quotes for {len(selected_tickers)} tickers this cycle "
            f"(limit={per_cycle_limit}/cycle, source={self.data_source})"
        )

        success_count = 0
        error_count = 0
        no_data_count = 0

        # Parallel fetch to increase throughput; control workers via MAX_WORKERS
        worker_count = max(1, min(self.max_workers, len(selected_tickers), per_cycle_limit))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            future_map = {executor.submit(self._fetch_new_trades, t): t for t in selected_tickers}
            for future in as_completed(future_map):
                ticker = future_map[future]
                try:
                    events = future.result()
                    if events:
                        self._publish_to_kafka('realtime_quotes', ticker, events)
                        success_count += 1
                    else:
                        no_data_count += 1
                except Exception as e:
                    logger.error(f"Error publishing trades of {ticker}: {e}")
                    error_count += 1

        logger.info(
            f"Cycle stats: tickers_published={success_count}, no_new_trades={no_data_count}, errors={error_count}, "
            f"tickers={len(selected_tickers)}, cursor={self._ticker_cursor}"
        )

    def _select_tickers_for_cycle(self, limit: int) -> List[str]:
        """Round-robin ticker selection to distribute requests across full universe."""
        total = len(self.popular_stocks)
        if total == 0:
            return []
        limit = max(1, min(limit, total))
        start = self._ticker_cursor % total
        end = start + limit
        if end <= total:
            selected = self.popular_stocks[start:end]
        else:
            selected = self.popular_stocks[start:] + self.popular_stocks[:end - total]
        self._ticker_cursor = (start + limit) % total
        return selected

    def run_schedule(self):
        """Schedule real data collection"""
        logger.info("Starting Vietnam Stock REAL DATA Producer...")
        logger.info(f"Data source: {self.data_source}")
        
        cycle_count = 0
        while True:
            cycle_count += 1
            logger.info(f"Real Data Collection Cycle #{cycle_count}")
            
            vietnam_time = datetime.now(self.timezone)
            logger.info(f"Vietnam Time (GMT+7): {vietnam_time.strftime('%Y-%m-%d %H:%M:%S %z')}")
            
            if self._is_market_open():
                logger.info("Market Status: OPEN - Collecting REAL data")
                self.collect_real_realtime_quotes()
            else:
                logger.info("Market Status: CLOSED")
            
            logger.info(f"Real data collection cycle #{cycle_count} completed")
            time.sleep(self.collection_interval)

    def stop(self):
        """Stop the Kafka producer"""
        if self.producer:
            self.producer.flush()
            self.producer.close()
            logger.info("Real data producer stopped successfully")

if __name__ == "__main__":
    producer = VietnamStockRealDataProducer()
    try:
        producer.run_schedule()
    except KeyboardInterrupt:
        logger.info("Stopping Vietnam Stock Real Data Producer...")
    finally:
        producer.stop()
