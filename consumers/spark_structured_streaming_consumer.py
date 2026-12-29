#!/usr/bin/env python3
"""
Vietnam Stock Pipeline - Spark Structured Streaming Consumer
Real-time processing of Kafka stock data using Spark Structured Streaming
"""

import os
import logging

import psycopg2
from pyspark.sql import SparkSession
from pyspark.sql.functions import *
from pyspark.sql.types import *

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

STAGING_TABLE = "public.realtime_quotes_staging"
QUOTE_COLUMNS = [
    "ticker", "time", "trade_id", "price", "volume", "change", "percent_change",
    "high", "low", "open_price", "close_price", "quote_time", "ingest_time", "data_source",
]

# The advisory lock lets one batch commit at a time, so row_id grows in commit order.
# The Bronze loader relies on that: once it has read row N, no row below N can appear later.
LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('public.realtime_quotes'))"
UPSERT_SQL = f"""
    INSERT INTO public.realtime_quotes ({", ".join(QUOTE_COLUMNS)})
    SELECT {", ".join(QUOTE_COLUMNS)} FROM {STAGING_TABLE}
    ORDER BY time, ticker, trade_id
    ON CONFLICT (ticker, time, trade_id) DO NOTHING
"""


def upsert_staged_batch(conn) -> int:
    """Copy the staged batch to realtime_quotes in one transaction; return the new rows."""
    with conn, conn.cursor() as cur:
        cur.execute(LOCK_SQL)
        cur.execute(UPSERT_SQL)
        return cur.rowcount

class VietnamStockSparkConsumer:
    """Spark Structured Streaming Consumer for Vietnam Stock Data"""
    
    def __init__(self):
        """Initialize Spark session and configuration"""
        self.spark = None
        self.kafka_config = {
            "kafka.bootstrap.servers": os.getenv("KAFKA_BOOTSTRAP_SERVERS", "vietnam-stock-kafka:9092"),
            "subscribe": "realtime_quotes",
            # Used only when there is no checkpoint yet. "latest" would skip the trades the
            # producer sent before this query first started.
            "startingOffsets": "earliest",
            "failOnDataLoss": "false",
            # Control per-trigger offsets for stability
            "maxOffsetsPerTrigger": os.getenv("MAX_OFFSETS_PER_TRIGGER", "50000")
        }
        
        self.postgres_config = {
            "url": os.getenv("POSTGRES_URL", "jdbc:postgresql://vietnam-stock-postgres:5432/stock_db"),
            "user": os.getenv("POSTGRES_USER", "stock_app"),
            "password": os.getenv("POSTGRES_PASSWORD", ""),
            "driver": "org.postgresql.Driver"
        }
        # psycopg2 takes the same URL without the "jdbc:" prefix.
        self.postgres_dsn = self.postgres_config["url"].replace("jdbc:", "", 1)
        
        self._init_spark_session()
    
    def _init_spark_session(self):
        """Initialize Spark session with proper configuration"""
        try:
            self.spark = SparkSession.builder \
                .appName("Vietnam Stock Spark Consumer") \
                .config("spark.master", "local[*]") \
                .config("spark.sql.adaptive.enabled", "true") \
                .config("spark.sql.adaptive.coalescePartitions.enabled", "true") \
                .config("spark.sql.streaming.checkpointLocation", "/tmp/spark-checkpoint") \
                .config("spark.sql.streaming.kafka.useDeprecatedOffsetFetching", "false") \
                .config("spark.sql.shuffle.partitions", os.getenv("SPARK_SHUFFLE_PARTITIONS", "200")) \
                .config("spark.jars.packages", "org.apache.spark:spark-sql-kafka-0-10_2.12:3.4.0,org.postgresql:postgresql:42.6.0") \
                .getOrCreate()
            
            # Set log level
            self.spark.sparkContext.setLogLevel("WARN")
            
            logger.info("Spark session initialized successfully")
            logger.info(f"Spark UI: http://localhost:4040")
            
        except Exception as e:
            logger.error(f"Failed to initialize Spark session: {e}")
            raise
    
    def get_schema(self) -> StructType:
        """Define schema for stock data"""
        return StructType([
            StructField("ticker", StringType(), True),
            StructField("trade_time", StringType(), True),  # Match time, ISO 8601 with offset
            StructField("trade_id", StringType(), True),
            StructField("price", DoubleType(), True),
            StructField("volume", LongType(), True),
            StructField("change", DoubleType(), True),
            StructField("percent_change", DoubleType(), True),
            StructField("high", DoubleType(), True),
            StructField("low", DoubleType(), True),
            StructField("open_price", DoubleType(), True),
            StructField("close_price", DoubleType(), True),
            StructField("quote_time", StringType(), True),
            StructField("ingest_time", StringType(), True),  # Will be converted to timestamp
            StructField("data_source", StringType(), True)
        ])
    
    def read_kafka_stream(self):
        """Read data from Kafka topic"""
        try:
            # Read from Kafka
            kafka_df = self.spark \
                .readStream \
                .format("kafka") \
                .options(**self.kafka_config) \
                .load()
            
            # Parse JSON data
            parsed_df = kafka_df.select(
                from_json(col("value").cast("string"), self.get_schema()).alias("data")
            ).select("data.*")
            
            # Data cleaning and validation
            cleaned_df = self._clean_and_validate_data(parsed_df)
            
            logger.info("Kafka stream reading configured with data cleaning")
            return cleaned_df
            
        except Exception as e:
            logger.error(f"Failed to read Kafka stream: {e}")
            raise
    
    @staticmethod
    def _clean_and_validate_data(df):
        """
        Cast the timestamps and drop records that break a rule.

        A failure here must stop the query: writing unvalidated rows instead would
        only move the error to the database.
        """
        return df.select(
            col("ticker"),
            to_timestamp(col("trade_time")).alias("time"),
            col("trade_id"),
            col("price"),
            col("volume"),
            col("change"),
            col("percent_change"),
            col("high"),
            col("low"),
            col("open_price"),
            col("close_price"),
            col("quote_time"),
            coalesce(to_timestamp(col("ingest_time")), current_timestamp()).alias("ingest_time"),
            when(col("data_source").isNull() | (col("data_source") == ""), lit("VNStock Real Data"))
            .otherwise(col("data_source"))
            .alias("data_source"),
        ).filter(
            # Ticker must be 2-5 uppercase letters (exclude series/warrants like MSN02, VSH17, etc.)
            col("ticker").rlike("^[A-Z]{2,5}$")
            & col("time").isNotNull()
            & (length(col("trade_id")) > 0)
            & (col("price") > 0)
            & (col("volume") >= 0)
        )

    def write_to_postgres(self, df, epoch_id):
        """
        Write one micro-batch to TimescaleDB, safely repeatable.

        Spark saves the batch offsets only when this method returns, so an error must
        reach Spark: the query stops, the container restarts and the same batch
        runs again. The repeat is harmless because the batch goes to a staging table
        (truncated first) and rows already loaded are skipped by the primary key.
        """
        try:
            # Coalesce partitions to reduce JDBC connection fan-out
            df.select(*QUOTE_COLUMNS) \
                .coalesce(int(os.getenv("JDBC_WRITE_PARTITIONS", "8"))) \
                .write \
                .format("jdbc") \
                .option("url", self.postgres_config["url"]) \
                .option("dbtable", STAGING_TABLE) \
                .option("user", self.postgres_config["user"]) \
                .option("password", self.postgres_config["password"]) \
                .option("driver", self.postgres_config["driver"]) \
                .option("batchsize", os.getenv("JDBC_BATCH_SIZE", "10000")) \
                .option("truncate", "true") \
                .mode("overwrite") \
                .save()

            conn = psycopg2.connect(
                self.postgres_dsn,
                user=self.postgres_config["user"],
                password=self.postgres_config["password"],
            )
            try:
                inserted = upsert_staged_batch(conn)
            finally:
                conn.close()
            logger.info(f"Batch {epoch_id}: inserted {inserted} new trades")
        except Exception:
            logger.exception(f"Failed to write batch {epoch_id} to PostgreSQL")
            raise

    def start_streaming(self):
        """Start Spark Structured Streaming"""
        try:
            logger.info("Starting Spark Structured Streaming...")
            
            # Read Kafka stream
            stream_df = self.read_kafka_stream()
            
            # Start streaming query
            query = stream_df.writeStream \
                .foreachBatch(self.write_to_postgres) \
                .outputMode("append") \
                .trigger(processingTime=os.getenv("STREAM_TRIGGER", "15 seconds")) \
                .option("checkpointLocation", "/tmp/spark-checkpoint") \
                .start()
            
            logger.info("Spark Structured Streaming started")
            logger.info(f"Query ID: {query.id}")
            logger.info(f"Query Name: {query.name}")
            
            return query
            
        except Exception as e:
            logger.error(f"Failed to start streaming: {e}")
            raise
    
    def run(self):
        """Main execution method"""
        try:
            logger.info("Starting Vietnam Stock Spark Consumer...")
            
            # Start streaming
            query = self.start_streaming()
            
            # Keep running
            query.awaitTermination()
            
        except KeyboardInterrupt:
            logger.info("Received interrupt signal, shutting down...")
            if 'query' in locals():
                query.stop()
        except Exception as e:
            logger.error(f"Error in main execution: {e}")
            raise
        finally:
            if self.spark:
                self.spark.stop()
                logger.info("Spark session stopped")

def main():
    """Main entry point"""
    consumer = VietnamStockSparkConsumer()
    consumer.run()

if __name__ == "__main__":
    main()
