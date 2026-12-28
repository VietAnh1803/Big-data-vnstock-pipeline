# Vietnam Stock Pipeline

[![tests](https://github.com/VietAnh1803/Big-data-vnstock-pipeline/actions/workflows/tests.yml/badge.svg)](https://github.com/VietAnh1803/Big-data-vnstock-pipeline/actions/workflows/tests.yml)

Pipeline gần real-time cho lệnh khớp chứng khoán Việt Nam: Kafka → Spark Structured Streaming → TimescaleDB → Snowflake (Bronze / Silver / DW) → Streamlit.

Dự án bắt đầu là bài tập lớn môn Big Data của một nhóm ba người. Đây là bản prototype chạy trên một máy bằng Docker Compose, không phải hệ thống production.

> **Trạng thái (12/2026): chưa lấy được dữ liệu live.** Producer dùng `vnstock` 3.x. Gói này không còn trên PyPI, và theo [thông báo của tác giả](https://github.com/thinh-vu/vnstock), các bản trước thế hệ 6 ngừng hoạt động từ 10/11/2026. Vì `requirements.txt` vẫn khai báo `vnstock`, image của producer, Spark consumer và dashboard hiện không build được. Logic từ producer tới bảng fact được kiểm chứng bằng test tự động với dữ liệu mẫu, xem [Kiểm thử](#kiểm-thử).

## Kiến trúc

![System Architecture](system-architecture.png)

| Bước | Thành phần | Việc làm |
|------|------------|----------|
| 1 | `kafka_producers/` | Gọi API theo vòng xoay mã, tách mỗi trang kết quả thành từng lệnh khớp, gửi vào topic `realtime_quotes` |
| 2 | `consumers/spark_structured_streaming_consumer.py` | Đọc micro-batch 15 giây, kiểm tra dữ liệu, ghi vào TimescaleDB |
| 3 | TimescaleDB | Hypertable `public.realtime_quotes`, mỗi dòng là một lệnh khớp |
| 4 | `consumers/snowflake_sync_job.py` | Mỗi 120 giây nạp các dòng mới lên Snowflake và dựng fact theo phút |
| 5 | `dashboard/` | Streamlit, đọc Snowflake (mặc định) hoặc TimescaleDB (`DASHBOARD_DATA_SOURCE=legacy`) |

### Tần suất lấy dữ liệu

Danh sách mã có 210 mã, nhưng giới hạn request của API không cho phép lấy hết mỗi vòng. Mặc định producer chỉ xoay vòng **30 mã** với **20 request/phút**, tức 3 mã mỗi 10 giây và mỗi mã được hỏi lại sau khoảng 100 giây.

Mỗi lần gọi lấy 100 lệnh khớp gần nhất của mã. Nếu giữa hai lần gọi có nhiều hơn 100 lệnh, một số lệnh bị sót và producer ghi cảnh báo vào log. Khi đó cần tăng `VNSTOCK_INTRADAY_PAGE_SIZE` hoặc giảm số mã.

## Mô hình dữ liệu

**Một message là một lệnh khớp**, định danh bằng `(ticker, time, trade_id)`:

- `time` là giờ khớp lệnh do nguồn trả về, không phải giờ gọi API.
- `volume` là khối lượng của riêng lệnh đó, không phải lũy kế trong ngày. Cộng `volume` chỉ đúng khi mỗi lệnh được đếm một lần, nên khóa ở trên được giữ xuyên suốt các tầng.
- `trade_id` lấy từ nguồn. Nguồn KBS tạo id từ giờ, giá và khối lượng, nên hai lệnh giống hệt nhau trong cùng một giây được đánh số thêm (`#1`, `#2`).
- `high`, `low`, `open_price`, `close_price` là số liệu của phiên. Chúng để `NULL` nếu nguồn không gửi, và pipeline không tự ước lượng.
- `change` lấy từ nguồn. Nếu nguồn không có, đó là chênh lệch với lệnh khớp liền trước, hoặc `NULL` khi không có lệnh trước.

```sql
CREATE TABLE public.realtime_quotes (
    row_id BIGSERIAL,          -- thứ tự nạp, dùng làm con trỏ đồng bộ
    time TIMESTAMPTZ NOT NULL,
    ticker VARCHAR(10) NOT NULL,
    trade_id TEXT NOT NULL,
    price NUMERIC(18,4),
    volume BIGINT,
    -- ... xem scripts/timescaledb_init.sql
    PRIMARY KEY (ticker, time, trade_id)
);
```

Trên Snowflake:

| Bảng | Nội dung |
|------|----------|
| `BRONZE.RAW_QUOTES` | Bản sao append-only của dòng nguồn, kèm `SOURCE_ROW_ID` |
| `SILVER.REALTIME_QUOTES_CLEAN` | Lệnh hợp lệ, một dòng cho mỗi `(TICKER, EVENT_TIME, TRADE_ID)` |
| `DW.DIM_TICKER`, `DW.DIM_DATE` | Dimension. `DIM_TICKER` mới chỉ có mã, chưa có tên công ty, sàn, ngành |
| `DW.FACT_QUOTE_1M` | OHLCV theo phút, grain là một mã × một phút |
| `DW.SYNC_CURSOR` | `row_id` cuối cùng đã nạp |

**Quy tắc kiểm tra** (áp dụng ở Spark và ở Silver): mã khớp `^[A-Z]{2,5}$`, `price > 0`, `volume >= 0`, có giờ khớp và `trade_id`. Quy tắc mã dùng để loại chứng quyền, nhưng cũng loại 7 mã cổ phiếu có chữ số trong danh sách (`A32`, `AG1`, `C32`, `C47`, `C69`, `D2D`, `DC4`).

## Cách pipeline giữ dữ liệu đúng

- **Gửi Kafka lỗi:** producer chỉ đánh dấu một lệnh là đã gửi khi broker xác nhận. Nếu lỗi, lần gọi sau gửi lại.
- **Ghi database lỗi:** `write_to_postgres` ném lỗi ra ngoài để Spark không lưu offset. Container khởi động lại và chạy lại đúng batch đó. Batch được ghi vào bảng staging rồi `INSERT ... ON CONFLICT DO NOTHING` trong một transaction, nên chạy lại không tạo dòng trùng.
- **Không sót dòng khi đồng bộ:** con trỏ là `row_id`, không phải timestamp. `row_id` không trùng nhau nên `LIMIT` không cắt giữa các dòng cùng giờ. Một advisory lock buộc các batch commit lần lượt, nên lệnh đến trễ luôn có `row_id` lớn hơn những dòng đã đồng bộ.
- **Đồng bộ lỗi giữa chừng:** Bronze, Silver, dimension, fact và con trỏ thay đổi trong cùng một transaction Snowflake.
- **Phút bị chia qua hai lần đồng bộ:** job tìm những phút có dòng mới, rồi tính lại từng phút từ toàn bộ dòng Silver của phút đó.

### Vì sao không dùng Snowflake Streams & Tasks

Bản đầu có thêm `03_tasks.sql`, làm lại đúng các bước merge mà sync job đã làm. File này đã bị xóa vì:

1. Sync job vẫn bắt buộc phải có để đưa dữ liệu từ TimescaleDB lên Snowflake. Giữ cả hai nghĩa là hai tiến trình cùng ghi một bảng.
2. Task dimension và task fact đọc chung một stream. Câu lệnh DML đầu tiên đã tiêu thụ stream, nên task fact không còn gì để đọc. Các task con cũng chưa bao giờ được `RESUME`.
3. Stream chỉ chứa phần thay đổi, trong khi fact theo phút cần tính lại từ toàn bộ dòng của phút.
4. Task chạy mỗi phút giữ warehouse luôn bật, tốn credit kể cả khi thị trường đóng cửa.

Streams & Tasks sẽ hợp lý hơn nếu dữ liệu vào thẳng Snowflake qua Kafka connector hoặc Snowpipe Streaming, không đi qua sync job.

## Kiểm thử

Cần Python 3.11 và Java 17.

```bash
pip install -r requirements-dev.txt
pytest
```

Test không cần tài khoản Snowflake. SQL thật của sync job chạy trên [fakesnow](https://github.com/tekumara/fakesnow), một bản giả lập Snowflake dùng DuckDB. Để chạy thêm các test cần TimescaleDB thật:

```bash
docker run -d --name stock-test-db -e POSTGRES_PASSWORD=test-only -p 127.0.0.1:55432:5432 timescale/timescaledb:latest-pg15
TEST_POSTGRES_URL=postgresql://postgres:test-only@localhost:55432/postgres pytest
```

GitHub Actions chạy toàn bộ test, gồm cả phần TimescaleDB, cho mỗi pull request và mỗi lần push vào `main`.

**Chưa kiểm chứng:** SQL trên tài khoản Snowflake thật, dữ liệu live từ `vnstock`, và cả hệ thống chạy cùng lúc bằng Docker Compose.

## Chạy bằng Docker Compose

Cần Docker Compose v2 và khoảng 8 GB RAM. Đọc phần [trạng thái](#vietnam-stock-pipeline) ở đầu trang trước: hiện cần xử lý `vnstock` thì các image mới build được.

Tạo file `.env` ở thư mục gốc. File này đã nằm trong `.gitignore`.

```bash
POSTGRES_PASSWORD=<mật khẩu>
KAFKA_UI_PASSWORD=<mật khẩu>

# Chỉ cần khi dùng Snowflake
SNOWFLAKE_ACCOUNT=<org-account>
SNOWFLAKE_USER=<username>
SNOWFLAKE_PASSWORD=<mật khẩu>
SNOWFLAKE_ROLE=STOCK_DWH_ROLE
SNOWFLAKE_WAREHOUSE=STOCK_WH
SNOWFLAKE_DATABASE=STOCK_DWH
SNOWFLAKE_SCHEMA=DW
```

```bash
./scripts/security/preflight_env_check.sh      # kiểm tra độ mạnh của mật khẩu
docker compose -f docker-compose-timescaledb.yml up -d
docker compose -f docker-compose-timescaledb.yml logs -f snowflake-sync
./scripts/health/check_freshness.sh            # độ trễ của dữ liệu trong TimescaleDB
```

Sync job tự chạy các script trong `scripts/snowflake/` khi khởi động. Xem [DOCS/SNOWFLAKE_DWH.md](DOCS/SNOWFLAKE_DWH.md) nếu muốn chạy tay.

| Dịch vụ | Địa chỉ | Đăng nhập |
|---------|---------|-----------|
| Dashboard | http://localhost:8501 (mở trên mọi interface) | Không có |
| Kafka UI | http://localhost:18081 | `admin` / `KAFKA_UI_PASSWORD` |
| Spark UI | http://localhost:4041 | Không có |
| Proxy cho Kafka UI và Spark UI | http://localhost:18082 | `admin` / `changeme`, đặt cứng trong `dockerfiles/Dockerfile.nginx-reverse-proxy` |
| Spark History | http://localhost:18080 | Không có |
| pgAdmin | http://localhost:15050 | Không có |
| TimescaleDB | `localhost:15433` | `stock_app` / `POSTGRES_PASSWORD` |

Trừ dashboard, các cổng chỉ mở trên `127.0.0.1`.

**Nâng cấp từ bản cũ:** mỗi dòng cũ là một lần gọi API, không phải một lệnh khớp, nên không chuyển đổi được sang schema mới. Hãy dùng volume TimescaleDB mới và tạo lại các bảng Snowflake (xem DOCS/SNOWFLAKE_DWH.md).

## Cấu hình

| Biến | Mặc định | Ý nghĩa |
|------|----------|---------|
| `COLLECTION_INTERVAL` | 10 | Số giây giữa hai vòng gọi API |
| `VNSTOCK_MAX_REQUESTS_PER_MINUTE` | 20 | Giới hạn request |
| `VNSTOCK_MAX_TICKERS_IN_ROTATION` | 30 | Số mã trong vòng xoay |
| `VNSTOCK_INTRADAY_PAGE_SIZE` | 100 | Số lệnh khớp lấy mỗi lần gọi |
| `VNSTOCK_USE_LARGECAP_FIRST` | true | Ưu tiên mã vốn hóa lớn |
| `VNSTOCK_SOURCE` | KBS | Nguồn dữ liệu của vnstock |
| `VNSTOCK_API_KEY` | trống | Tùy chọn |
| `SNOWFLAKE_SYNC_INTERVAL_SECONDS` | 120 | Chu kỳ đồng bộ |
| `SNOWFLAKE_SYNC_BATCH_LIMIT` | 5000 | Số dòng mỗi transaction. Job lặp tới khi hết dòng mới |
| `SNOWFLAKE_BOOTSTRAP_LOOKBACK_HOURS` | 6 | Lần chạy đầu lấy lại bao nhiêu giờ |
| `DASHBOARD_DATA_SOURCE` | snowflake | `snowflake` hoặc `legacy` (TimescaleDB) |
| `DASHBOARD_LOOKBACK_HOURS` | 2 | Khoảng thời gian dashboard hiển thị |

Thông số Spark (trigger 15 giây, tối đa 50.000 offset mỗi trigger, 200 shuffle partition, JDBC batch 10.000) đặt trong `docker-compose-timescaledb.yml`.

## Giới hạn đã biết

- Một broker Kafka, replication factor 1. Spark chạy ở chế độ `local[*]`.
- Giờ khớp lệnh chỉ chính xác tới giây. Khi giây đầu hoặc giây cuối của một phút có nhiều lệnh khác giá, giá mở hoặc đóng của phút đó được chọn theo thứ tự nạp.
- `TURNOVER` tính theo đơn vị giá của nguồn (nghìn đồng).
- Chưa đặt compression hoặc retention cho TimescaleDB.
- Lịch nghỉ lễ chỉ có các ngày cố định. Tết và ngày nghỉ bù cần khai báo qua `VN_MARKET_HOLIDAYS`, và biến này chưa được truyền qua Docker Compose.
- Service systemd trong `scripts/systemd/` dùng đường dẫn cố định, cần sửa trước khi cài trên máy khác.

## Cấu trúc thư mục

```
kafka_producers/
  real_data_producer.py                    gọi API, xoay vòng mã, gửi Kafka
  trade_events.py                          tách trang kết quả thành từng lệnh khớp
consumers/
  spark_structured_streaming_consumer.py   Kafka -> TimescaleDB
  snowflake_sync_job.py                    TimescaleDB -> Snowflake
dashboard/ssi_style_dashboard.py
scripts/
  timescaledb_init.sql
  snowflake/                               01_setup, 02_tables, 04_seed_dim_date, 05_bi_views
  health/  security/  systemd/
tests/
DOCS/                                      thiết kế hệ thống và warehouse
docker-compose-timescaledb.yml
```
