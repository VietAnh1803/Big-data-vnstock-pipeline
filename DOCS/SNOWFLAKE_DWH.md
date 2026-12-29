# Snowflake DWH Quickstart (Free Trial)

Tài liệu này giúp bạn dựng mô hình data warehouse với `dim/fact` trên Snowflake, song song với pipeline Kafka + Spark hiện tại.

## 1) Chuẩn bị tài khoản

- Tạo Snowflake free trial.
- Lấy thông tin: account identifier, user, password.
- Mở worksheet bằng role có quyền tạo object (khuyến nghị `ACCOUNTADMIN` cho lần đầu).

## 2) Tạo nền tảng DWH

1. Chạy `scripts/snowflake/01_setup.sql` một lần trong worksheet. Script tạo warehouse, database, schema và role `STOCK_DWH_ROLE`.
2. Gán role cho user mà pipeline dùng, là giá trị của `SNOWFLAKE_USER`:

```sql
GRANT ROLE STOCK_DWH_ROLE TO USER <user>;
```

Các bảng không cần tạo tay. Loader tự chạy `scripts/snowflake/02_tables.sql` cho Bronze và con trỏ, dbt tạo phần còn lại. Loader và dbt phải dùng cùng một role, vì role nào tạo bảng thì sở hữu bảng đó.

Snowflake đang bỏ dần đăng nhập chỉ bằng mật khẩu. Nếu tài khoản đã bị chặn, hãy thử đặt một programmatic access token vào `SNOWFLAKE_PASSWORD`. Cách này chưa được kiểm chứng trong dự án.

## 3) Data model

| Bảng | Ghi bởi | Nội dung |
|------|---------|----------|
| `BRONZE.RAW_QUOTES` | Loader | Bản sao append-only của dòng nguồn, một dòng là một lệnh khớp |
| `DW.SYNC_CURSOR` | Loader | `row_id` cuối cùng đã nạp |
| `SILVER.REALTIME_QUOTES_CLEAN` | dbt | Lệnh hợp lệ, khóa `(TICKER, EVENT_TIME, TRADE_ID)` |
| `DW.DIM_TICKER` | dbt | Dimension mã. `TICKER_SK` là hash MD5 của mã, nên dựng lại bảng không làm hỏng fact |
| `DW.DIM_DATE` | dbt | Lịch 2020–2035 |
| `DW.FACT_QUOTE_1M` | dbt | OHLCV theo phút, khóa `(TICKER_SK, BUCKET_MINUTE)` |
| `DW.VW_FACT_QUOTE_1M_ENRICHED` | dbt | View cho dashboard |

## 4) Nạp dữ liệu

DAG `vnstock_warehouse` là đường ghi duy nhất vào warehouse:

1. **`load_bronze`** đọc các dòng có `row_id` lớn hơn `DW.SYNC_CURSOR.LAST_ROW_ID` từ TimescaleDB và thêm vào Bronze. Mỗi lô và con trỏ nằm trong một transaction.
2. **`dbt_build`** dựng Silver, dimension rồi fact, và chạy data test ngay sau từng bảng. Test lỗi thì các bảng phía sau không được dựng.
3. **`check_freshness`** so giờ nạp (`INGEST_TIME`) mới nhất trong Bronze với giờ hiện tại.

Silver và fact là model incremental kiểu `merge`:

- Silver lấy các dòng Bronze có `SOURCE_ROW_ID` lớn hơn giá trị lớn nhất đã có trong Silver.
- Fact lưu `LAST_SOURCE_ROW_ID` của mỗi phút. Dòng Silver nào mới hơn giá trị lớn nhất trong fact thì phút của nó được tính lại từ toàn bộ dòng Silver của phút đó.

### Backfill

Trigger DAG với `from_date` và `to_date`, tính cả hai đầu, theo giờ Việt Nam. Loader chỉ thêm những dòng Bronze còn thiếu, dbt dựng lại Silver và fact của khoảng đó.

Khi đổi logic của model cho toàn bộ dữ liệu, dựng lại tất cả từ Bronze:

```bash
dbt build --full-refresh
```

### Nâng cấp từ bản cũ

Bảng cũ không có `TRADE_ID` và `SOURCE_ROW_ID`, và mỗi dòng cũ là một lần gọi API nên không chuyển đổi được. Các lệnh sau **xóa dữ liệu warehouse cũ**. Sau đó bật DAG, các bảng sẽ được tạo lại từ 6 giờ dữ liệu gần nhất trong TimescaleDB. Phần cũ hơn nạp lại bằng backfill.

```sql
ALTER TASK IF EXISTS STOCK_DWH.SILVER.TASK_MERGE_QUOTES_TO_SILVER SUSPEND;
DROP TASK IF EXISTS STOCK_DWH.DW.TASK_BUILD_FACT_QUOTE_1M;
DROP TASK IF EXISTS STOCK_DWH.DW.TASK_UPSERT_DIM_TICKER;
DROP TASK IF EXISTS STOCK_DWH.SILVER.TASK_MERGE_QUOTES_TO_SILVER;
DROP STREAM IF EXISTS STOCK_DWH.SILVER.REALTIME_QUOTES_STREAM;
DROP STREAM IF EXISTS STOCK_DWH.BRONZE.RAW_QUOTES_STREAM;
DROP TABLE IF EXISTS STOCK_DWH.BRONZE.RAW_QUOTES;
DROP TABLE IF EXISTS STOCK_DWH.SILVER.REALTIME_QUOTES_CLEAN;
DROP VIEW IF EXISTS STOCK_DWH.DW.VW_FACT_QUOTE_1M_ENRICHED;
DROP TABLE IF EXISTS STOCK_DWH.DW.FACT_QUOTE_1M;
DROP TABLE IF EXISTS STOCK_DWH.DW.DIM_TICKER;
DROP TABLE IF EXISTS STOCK_DWH.DW.DIM_DATE;
DROP TABLE IF EXISTS STOCK_DWH.DW.SYNC_CURSOR;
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
- Tắt DAG `vnstock_warehouse` khi không cần nạp dữ liệu, vì mỗi run sẽ bật warehouse, kể cả khi không có dòng mới.
- Theo dõi credit trong `ADMIN -> Usage`.
