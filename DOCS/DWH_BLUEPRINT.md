# DWH Blueprint

Tài liệu này mô tả kiến trúc **mục tiêu**. Những gì đang chạy được ghi trong `README.md`.

## 1) Target Architecture

- **Realtime serving path**: `DNSE -> Kafka -> Spark -> TimescaleDB (serving cache)`
- **Warehouse path (source of truth)**: `Kafka/Timescale -> Snowflake BRONZE -> SILVER -> GOLD`
- **BI path**: Dashboard/BI tools chỉ đọc từ `GOLD`.

Nguyên tắc:
- Realtime nhanh nằm ở Timescale (ngắn hạn, low-latency).
- Analytics chuẩn, historical correctness nằm ở Snowflake.

## 2) Data Model (Medallion + Dim/Fact)

### BRONZE (immutable landing)
- `BRONZE.RAW_QUOTES`
  - Cột chính: `event_time`, `ingest_time`, `ticker`, `trade_id`, `price`, `volume`, `quote_time`
  - Metadata: `source_row_id` (dòng nguồn trong TimescaleDB)
  - Mục đích: replay/audit, không sửa record.

### SILVER (clean canonical)
- `SILVER.REALTIME_QUOTES_CLEAN`
  - Key logic: `ticker + event_time + trade_id`
  - Chuẩn hóa timezone, cast type, quality filter (`price > 0`, `volume >= 0`)
  - Dedup + merge incremental.

### GOLD (business marts)
- `DW.DIM_TICKER`
  - `ticker_sk` surrogate key
  - Ticker attributes (exchange/sector/industry), SCD2 khi cần tracking thay đổi.
- `DW.DIM_DATE`
  - `date_sk = YYYYMMDD`
- `DW.FACT_QUOTE_1M`
  - Grain: `1 row / ticker / minute`
  - Metrics: `open/high/low/close/volume/turnover/source_rows`

## 3) Keys & Merge Strategy

- **Bronze -> Silver**:
  - Natural key: `(ticker, event_time, trade_id)`
  - dbt incremental (`merge`) để idempotent.
- **Silver -> Fact 1m**:
  - Business key: `(ticker_sk, bucket_minute)`
  - Phút nào có dòng mới thì tính lại từ toàn bộ dòng Silver của phút đó, kể cả khi dữ liệu đến trễ.

## 4) Orchestration & Schedule

- **Hiện tại**: DAG Airflow `vnstock_warehouse`, 5 phút một lần trong giờ giao dịch: nạp Bronze, `dbt build`, kiểm tra freshness.
- **Backfill** (đã có): trigger DAG với `from_date`, `to_date`.
  - Nạp phần Bronze còn thiếu, dựng lại Silver và fact của khoảng ngày đó.

## 5) Data Quality Gates

Bắt buộc ở SILVER/GOLD. Đã có dưới dạng dbt test trong `warehouse/`, trừ định dạng mã: model Silver lọc theo định dạng này nên không cần test riêng.
- `not_null`: `ticker`, `event_time`, `price`, `volume`
- `accepted_values`: ticker format `^[A-Z]{2,5}$`
- `range`: `price > 0`, `volume >= 0`
- `uniqueness`: `(ticker, event_time, trade_id)` trên SILVER
- `freshness`: max lag theo SLA (hiện cảnh báo ở 15 phút, lỗi ở 30 phút)
- `reconciliation`: Silver đủ dòng so với Bronze, fact khớp khối lượng và số lệnh với Silver

KPI vận hành:
- ingest lag (`now - max(event_time)`)
- row throughput/min
- duplicate rate
- sync failure rate
- late-arrival rate

## 6) SLA/SLO đề xuất

- **Realtime freshness (serving cache)**: p95 < 2 phút
- **Warehouse freshness (gold)**: p95 < 5 phút
- **Pipeline success**: >= 99%
- **Data quality checks pass**: >= 99.9%

## 7) Security & Governance

- Secrets chỉ trong `.env` / secret manager, không commit.
- Least privilege role cho Snowflake (`STOCK_DWH_ROLE`).
- Tách role:
  - `INGEST_ROLE` (write bronze)
  - `TRANSFORM_ROLE` (silver/gold)
  - `BI_ROLE` (read gold only)
- Bật query/audit logs và policy retain.

## 8) Cost Control (Snowflake Free/Low Cost)

- Warehouse `XSMALL`, `AUTO_SUSPEND=60`.
- Cluster key chỉ đặt cho bảng query nặng.
- Hạn chế full scan bằng incremental windows.
- Theo dõi credit theo ngày/tuần.

## 9) Rollout Plan

1. Stabilize ingest (done): DNSE Lightspeed API + rate limit aware.
2. Create and validate Snowflake schemas/tables.
3. Run shadow mode: build gold song song, chưa switch dashboard.
4. Reconcile metrics giữa dashboard cũ và gold marts.
5. Cutover dashboard sang gold.
6. Backfill (done, xem `DOCS/SNOWFLAKE_DWH.md`) + incident playbook.

## 10) Definition of Done

- Dashboard lấy dữ liệu từ GOLD tables.
- Có backfill chạy được theo date range.
- Có alerting khi freshness/quality fail.
- Có runbook xử lý sự cố + kiểm thử khôi phục.
