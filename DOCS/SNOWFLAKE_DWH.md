# Snowflake DWH Quickstart (Free Trial)

Tài liệu này giúp bạn dựng mô hình data warehouse với `dim/fact` trên Snowflake, song song với pipeline Kafka + Spark hiện tại.

## 1) Chuẩn bị tài khoản

- Tạo Snowflake free trial.
- Lấy thông tin: account identifier, user, password.
- Mở worksheet bằng role có quyền tạo object (khuyến nghị `ACCOUNTADMIN` cho lần đầu).

## 2) Tạo nền tảng DWH

Chạy các script theo thứ tự:

1. `scripts/snowflake/01_setup.sql`
2. `scripts/snowflake/02_tables.sql`
3. `scripts/snowflake/04_seed_dim_date.sql`
4. `scripts/snowflake/05_bi_views.sql`

`snowflake-sync` cũng tự chạy các script này khi khởi động, nên chỉ cần chạy tay khi role của job không có quyền tạo object.

## 3) Data model

- `BRONZE.RAW_QUOTES`: bản sao append-only của dòng nguồn, một dòng là một lệnh khớp.
- `SILVER.REALTIME_QUOTES_CLEAN`: lệnh hợp lệ, MERGE theo `(ticker, event_time, trade_id)`.
- `DW.DIM_TICKER`: dimension ticker.
- `DW.DIM_DATE`: dimension date.
- `DW.FACT_QUOTE_1M`: fact OHLCV theo phút.
- `DW.SYNC_CURSOR`: `row_id` cuối cùng đã nạp.

## 4) Nạp dữ liệu

`consumers/snowflake_sync_job.py` là đường ghi duy nhất vào warehouse. Mỗi lô chạy trong một transaction:

1. Đọc các dòng có `row_id` lớn hơn `DW.SYNC_CURSOR.LAST_ROW_ID` từ TimescaleDB.
2. Thêm vào `BRONZE.RAW_QUOTES`.
3. MERGE các dòng hợp lệ sang `SILVER.REALTIME_QUOTES_CLEAN`.
4. Thêm mã mới vào `DW.DIM_TICKER`.
5. Tính lại mọi phút có dòng mới trong `DW.FACT_QUOTE_1M`, từ toàn bộ dòng Silver của phút đó.
6. Cập nhật con trỏ.

Bản đầu còn có `03_tasks.sql` (Streams & Tasks) làm lại bước 3 đến 5. README giải thích vì sao đường này bị bỏ.

### Nâng cấp từ bản cũ

Bảng cũ không có `TRADE_ID` và `SOURCE_ROW_ID`, và mỗi dòng cũ là một lần gọi API nên không chuyển đổi được. Các lệnh sau **xóa dữ liệu warehouse cũ**. Chạy chúng rồi chạy lại `02_tables.sql` và `05_bi_views.sql`:

```sql
ALTER TASK IF EXISTS STOCK_DWH.SILVER.TASK_MERGE_QUOTES_TO_SILVER SUSPEND;
DROP TASK IF EXISTS STOCK_DWH.DW.TASK_BUILD_FACT_QUOTE_1M;
DROP TASK IF EXISTS STOCK_DWH.DW.TASK_UPSERT_DIM_TICKER;
DROP TASK IF EXISTS STOCK_DWH.SILVER.TASK_MERGE_QUOTES_TO_SILVER;
DROP STREAM IF EXISTS STOCK_DWH.SILVER.REALTIME_QUOTES_STREAM;
DROP STREAM IF EXISTS STOCK_DWH.BRONZE.RAW_QUOTES_STREAM;
DROP TABLE IF EXISTS STOCK_DWH.BRONZE.RAW_QUOTES;
DROP TABLE IF EXISTS STOCK_DWH.SILVER.REALTIME_QUOTES_CLEAN;
DROP TABLE IF EXISTS STOCK_DWH.DW.FACT_QUOTE_1M;
DROP TABLE IF EXISTS STOCK_DWH.DW.ETL_STATE;
```

## 5) Kiểm tra nhanh

```sql
SELECT COUNT(*) AS bronze_rows FROM STOCK_DWH.BRONZE.RAW_QUOTES;
SELECT COUNT(*) AS silver_rows FROM STOCK_DWH.SILVER.REALTIME_QUOTES_CLEAN;
SELECT COUNT(*) AS dim_ticker_rows FROM STOCK_DWH.DW.DIM_TICKER;
SELECT COUNT(*) AS fact_rows FROM STOCK_DWH.DW.FACT_QUOTE_1M;
```

```sql
SELECT *
FROM STOCK_DWH.DW.FACT_QUOTE_1M
ORDER BY BUCKET_MINUTE DESC
LIMIT 50;
```

## 6) Chi phí free-trial

- Giữ `WAREHOUSE_SIZE = XSMALL`.
- `AUTO_SUSPEND = 60` giây để giảm credit.
- Dừng `snowflake-sync` khi không cần nạp dữ liệu, vì mỗi lần đồng bộ sẽ bật warehouse.
- Theo dõi credit trong `ADMIN -> Usage`.
