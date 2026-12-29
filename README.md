# Vietnam Stock Pipeline

[![tests](https://github.com/VietAnh1803/Big-data-vnstock-pipeline/actions/workflows/tests.yml/badge.svg)](https://github.com/VietAnh1803/Big-data-vnstock-pipeline/actions/workflows/tests.yml)

Pipeline gần real-time cho lệnh khớp chứng khoán Việt Nam: Kafka → Spark Structured Streaming → TimescaleDB → Snowflake (Bronze / Silver / DW) → Streamlit. Airflow điều phối phần warehouse, dbt dựng Silver và star schema.

Dự án bắt đầu là bài tập lớn môn Big Data của một nhóm ba người. Đây là bản prototype chạy trên một máy bằng Docker Compose, không phải hệ thống production.

> **Trạng thái (12/2026): chưa lấy được dữ liệu live.** Producer dùng `vnstock` 3.x. Gói này không còn trên PyPI, và theo [thông báo của tác giả](https://github.com/thinh-vu/vnstock), các bản trước thế hệ 6 ngừng hoạt động từ 10/11/2026. Vì `requirements.txt` vẫn khai báo `vnstock`, image của producer, Spark consumer và dashboard hiện không build được. Logic từ producer tới bảng fact được kiểm chứng bằng test tự động với dữ liệu mẫu, xem [Kiểm thử](#kiểm-thử).

## Kiến trúc

![System Architecture](system-architecture.png)

| Bước | Thành phần | Việc làm |
|------|------------|----------|
| 1 | `kafka_producers/` | Gọi API theo vòng xoay mã, tách mỗi trang kết quả thành từng lệnh khớp, gửi vào topic `realtime_quotes` |
| 2 | `consumers/spark_structured_streaming_consumer.py` | Đọc micro-batch 15 giây, kiểm tra dữ liệu, ghi vào TimescaleDB |
| 3 | TimescaleDB | Hypertable `public.realtime_quotes`, mỗi dòng là một lệnh khớp |
| 4 | `dags/vnstock_warehouse.py` | DAG Airflow, chạy 5 phút một lần trong giờ giao dịch, gồm bước 5 đến 7 |
| 5 | `consumers/snowflake_sync_job.py` | Nạp các dòng mới từ TimescaleDB vào Bronze |
| 6 | `warehouse/` (dbt) | Dựng Silver, dimension và fact theo phút, rồi chạy data test |
| 7 | `dbt source freshness` | Báo lỗi khi dữ liệu trong Bronze quá cũ |
| 8 | `dashboard/` | Streamlit, đọc Snowflake (mặc định) hoặc TimescaleDB (`DASHBOARD_DATA_SOURCE=legacy`) |

Trong hình, ô "Snowflake Sync" là DAG Airflow ở bước 4.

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

| Bảng | Ghi bởi | Nội dung |
|------|---------|----------|
| `BRONZE.RAW_QUOTES` | Loader | Bản sao append-only của dòng nguồn, kèm `SOURCE_ROW_ID` |
| `DW.SYNC_CURSOR` | Loader | `row_id` cuối cùng đã nạp vào Bronze |
| `SILVER.REALTIME_QUOTES_CLEAN` | dbt | Lệnh hợp lệ, một dòng cho mỗi `(TICKER, EVENT_TIME, TRADE_ID)` |
| `DW.DIM_TICKER`, `DW.DIM_DATE` | dbt | Dimension. `DIM_TICKER` mới chỉ có mã, chưa có tên công ty, sàn, ngành |
| `DW.FACT_QUOTE_1M` | dbt | OHLCV theo phút, grain là một mã × một phút |
| `DW.VW_FACT_QUOTE_1M_ENRICHED` | dbt | View cho dashboard: fact kèm mã và thay đổi so với phút trước |

**Quy tắc kiểm tra** (áp dụng ở Spark và ở Silver): mã khớp `^[A-Z]{2,5}$`, `price > 0`, `volume >= 0`, có giờ khớp và `trade_id`. Quy tắc mã dùng để loại chứng quyền, nhưng cũng loại 7 mã cổ phiếu có chữ số trong danh sách (`A32`, `AG1`, `C32`, `C47`, `C69`, `D2D`, `DC4`).

## Cách pipeline giữ dữ liệu đúng

- **Gửi Kafka lỗi:** producer chỉ đánh dấu một lệnh là đã gửi khi broker xác nhận. Nếu lỗi, lần gọi sau gửi lại.
- **Ghi database lỗi:** `write_to_postgres` ném lỗi ra ngoài để Spark không lưu offset. Container khởi động lại và chạy lại đúng batch đó. Batch được ghi vào bảng staging rồi `INSERT ... ON CONFLICT DO NOTHING` trong một transaction, nên chạy lại không tạo dòng trùng.
- **Không sót dòng khi đồng bộ:** con trỏ là `row_id`, không phải timestamp. `row_id` không trùng nhau nên `LIMIT` không cắt giữa các dòng cùng giờ. Một advisory lock buộc các batch commit lần lượt, nên lệnh đến trễ luôn có `row_id` lớn hơn những dòng đã đồng bộ.
- **Nạp Bronze lỗi giữa chừng:** mỗi lô và con trỏ thay đổi trong cùng một transaction Snowflake, nên lần sau đọc lại đúng những dòng đó.
- **dbt lỗi giữa chừng:** Silver và fact tự tìm dòng mới theo `SOURCE_ROW_ID` lớn nhất mà chính bảng đó đã có. Phần bị bỏ dở được dựng ở lần chạy sau.
- **Phút bị chia qua hai lần nạp:** model fact tìm những phút có dòng mới, rồi tính lại từng phút từ toàn bộ dòng Silver của phút đó.
- **Đối chiếu sau mỗi lần chạy:** hai data test so Bronze với Silver, và so khối lượng, số lệnh của từng phút trong fact với Silver.

### Vì sao không dùng Snowflake Streams & Tasks

Bản đầu có thêm `03_tasks.sql`, dựng Silver và fact bằng Streams & Tasks, song song với một job Python làm đúng việc đó. File này đã bị xóa vì:

1. Vẫn cần một job bên ngoài để đưa dữ liệu từ TimescaleDB lên Snowflake. Airflow chạy job đó rồi tới dbt theo đúng thứ tự, còn task trong Snowflake không biết khi nào Bronze nạp xong.
2. Task dimension và task fact đọc chung một stream. Câu lệnh DML đầu tiên đã tiêu thụ stream, nên task fact không còn gì để đọc. Các task con cũng chưa bao giờ được `RESUME`.
3. Stream chỉ chứa phần thay đổi, trong khi fact theo phút cần tính lại từ toàn bộ dòng của phút.
4. Task chạy mỗi phút giữ warehouse luôn bật, tốn credit kể cả khi thị trường đóng cửa.

Streams & Tasks sẽ hợp lý hơn nếu dữ liệu vào thẳng Snowflake qua Kafka connector hoặc Snowpipe Streaming, không cần job nạp riêng.

## Điều phối bằng Airflow

DAG `vnstock_warehouse` có bốn task nối tiếp:

`load_bronze` → `dbt_build` → `should_check_freshness` → `check_freshness`

- **Lịch:** 5 phút một lần, từ 9:00 đến 11:55 và từ 13:00 đến 14:55, thứ Hai đến thứ Sáu. Thêm ba lần lúc 15:00, 15:10 và 15:30 để lấy lệnh đến trễ.
- **Không chạy chồng:** `max_active_runs=1`. Run sau đợi run trước kết thúc.
- **Retry:** mỗi task thử lại 2 lần, cách nhau 1 phút. Chạy lại không tạo dòng trùng.
- **Không cần catchup:** run kế tiếp tự lấy hết phần mà các run bị lỡ để lại.
- **Freshness:** cảnh báo khi đã quá 15 phút kể từ lúc lệnh mới nhất trong Bronze được ghi vào TimescaleDB (`INGEST_TIME`), lỗi khi quá 30 phút. Task này được bỏ qua ngoài phiên, trong 30 phút đầu mỗi phiên, ngày nghỉ và khi backfill, vì lúc đó dữ liệu cũ là bình thường.

**Backfill:** trigger DAG với `from_date` và `to_date` (ngày giao dịch, tính cả hai đầu). Loader nạp những lệnh của các ngày đó mà Bronze còn thiếu, rồi dbt dựng lại Silver và fact của đúng khoảng đó. Nếu một run backfill lỗi giữa chừng, các run thường không tự bù phần đó. Một trong hai test đối chiếu (`valid_bronze_rows_are_in_silver` hoặc `fact_matches_silver`) sẽ báo lỗi ở các run sau cho tới khi backfill được chạy lại.

### Chạy thử DAG

Phần này không cần tài khoản Snowflake hay API chứng khoán. `docker-compose.demo.yml` thay Snowflake bằng bản giả lập fakesnow và dùng lệnh khớp tự sinh.

```bash
export COMPOSE_FILE=docker-compose.demo.yml
docker compose up -d --build --wait
docker compose exec airflow /opt/warehouse/bin/python -m tests.sample_trades
docker compose exec airflow airflow dags unpause vnstock_warehouse
docker compose exec airflow airflow dags trigger vnstock_warehouse
```

Mở http://localhost:18083 để xem các run. Tài khoản là `admin`, mật khẩu được sinh khi khởi động:

```bash
docker compose logs airflow | grep "Password for user"
```

Dữ liệu mẫu gồm một giờ của hôm nay và một giờ của hôm qua. Run thường chỉ nạp phần hôm nay, vì lần chạy đầu bắt đầu từ 6 giờ gần nhất. Muốn thử backfill thì trigger với ngày hôm qua, trên giao diện hoặc bằng lệnh sau. Thay `YYYY-MM-DD` bằng ngày đầu tiên mà `sample_trades` in ra:

```bash
docker compose exec airflow airflow dags trigger vnstock_warehouse --conf '{"from_date": "YYYY-MM-DD", "to_date": "YYYY-MM-DD"}'
```

Xem kết quả, rồi dọn dẹp:

```bash
docker compose exec -w /opt/pipeline/warehouse airflow /opt/warehouse/bin/dbt show --limit 10 --inline "select * from {{ ref('vw_fact_quote_1m_enriched') }}"
docker compose down -v
```

## Kiểm thử

Cần Python 3.11 và Java 17.

```bash
pip install -r requirements-dev.txt
pytest
```

Nếu máy đã cài sẵn Spark, hãy bỏ biến `SPARK_HOME` khi chạy test để dùng đúng PySpark 3.5. Trên Windows, đặt thêm `PYSPARK_PYTHON` bằng đường dẫn tới `python.exe` của môi trường ảo.

Test không cần tài khoản Snowflake. Loader và dbt (adapter `dbt-snowflake`) kết nối tới [fakesnow](https://github.com/tekumara/fakesnow), một server giả lập Snowflake dùng DuckDB, bằng đúng cấu hình dùng cho tài khoản thật. Vì vậy SQL chạy trong test chính là SQL Snowflake của dự án, không phải một bản viết lại cho DuckDB.

| File | Kiểm tra |
|------|----------|
| `tests/test_snowflake_sync.py` | Loader: dòng cùng timestamp, lệnh đến trễ, lô bị lỗi, backfill |
| `tests/test_dbt_models.py` | dbt: phút chia qua hai lần nạp, lệnh đến trễ, dòng không hợp lệ, backfill, freshness |
| `tests/test_spark_consumer.py`, `tests/test_producer.py`, `tests/test_trade_events.py` | Từ producer tới TimescaleDB |
| `airflow_tests/` | DAG: import, thứ tự task, retry, giờ kiểm tra freshness |

Để chạy thêm các test cần TimescaleDB thật:

```bash
docker run -d --name stock-test-db -e POSTGRES_PASSWORD=test-only -p 127.0.0.1:55432:5432 timescale/timescaledb:latest-pg15
TEST_POSTGRES_URL=postgresql://postgres:test-only@localhost:55432/postgres pytest
```

Airflow không chạy trên Windows, nên test của DAG chạy trong container của bản demo:

```bash
docker compose -f docker-compose.demo.yml exec airflow sh -c "pip install -q pytest==8.4.2 && python -m pytest -p no:cacheprovider airflow_tests"
```

GitHub Actions có hai job cho mỗi pull request và mỗi lần push vào `main`. Job `pytest` chạy toàn bộ test, gồm cả phần TimescaleDB. Job `airflow` build image, chạy test của DAG, rồi chạy DAG hai lần trên bản demo: một run thường và một run backfill.

### Cần tài khoản Snowflake thật để kiểm chứng

Bản giả lập không thay được tài khoản thật ở những điểm sau:

1. **Quyền:** `scripts/snowflake/01_setup.sql` (warehouse, role, grant) chưa chạy lần nào. Cần xác nhận `STOCK_DWH_ROLE` đủ quyền cho cả loader và dbt.
2. **Đăng nhập:** Snowflake đang [bỏ dần đăng nhập chỉ bằng mật khẩu](https://docs.snowflake.com/en/user-guide/security-mfa-rollout). Có thể phải dùng programmatic access token hoặc key pair. Dự án mới chỉ đọc `SNOWFLAKE_PASSWORD`.
3. **Kiểu dữ liệu và transaction:** cách Snowflake so sánh `TIMESTAMP_TZ`, độ chính xác của `NUMBER`, và rollback khi mất kết nối.
4. **Chi phí và tốc độ:** số credit khi chạy 5 phút một lần, tác dụng của cluster key, và lượng dữ liệu mỗi lần quét. Data test hiện quét toàn bộ bảng.
5. **Dashboard** đọc các bảng do dbt tạo.

Ngoài ra còn hai phần chưa kiểm chứng: dữ liệu live từ `vnstock`, và cả hệ thống chạy cùng lúc bằng Docker Compose.

## Chạy bằng Docker Compose

Cần Docker Compose v2 và khoảng 9 GB RAM, trong đó Airflow dùng hơn 1 GB. Đọc phần [trạng thái](#vietnam-stock-pipeline) ở đầu trang trước: hiện cần xử lý `vnstock` thì các image mới build được.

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
./scripts/health/check_freshness.sh            # độ trễ của dữ liệu trong TimescaleDB
```

Nếu dùng Snowflake: chạy `scripts/snowflake/01_setup.sql` một lần bằng quyền quản trị (xem [DOCS/SNOWFLAKE_DWH.md](DOCS/SNOWFLAKE_DWH.md)), rồi bật DAG `vnstock_warehouse` trong Airflow. DAG tắt theo mặc định.

| Dịch vụ | Địa chỉ | Đăng nhập |
|---------|---------|-----------|
| Dashboard | http://localhost:8501 (mở trên mọi interface) | Không có |
| Kafka UI | http://localhost:18081 | `admin` / `KAFKA_UI_PASSWORD` |
| Airflow | http://localhost:18083 | `admin` / mật khẩu trong `docker logs vietnam-stock-airflow` |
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
| `SNOWFLAKE_SYNC_BATCH_LIMIT` | 5000 | Số dòng mỗi transaction khi nạp Bronze. Loader lặp tới khi hết dòng mới |
| `SNOWFLAKE_BOOTSTRAP_LOOKBACK_HOURS` | 6 | Lần chạy đầu lấy lại bao nhiêu giờ |
| `VN_MARKET_HOLIDAYS` | trống | Ngày nghỉ của thị trường, dạng `YYYY-MM-DD`, cách nhau bằng dấu phẩy. Airflow bỏ qua kiểm tra freshness trong những ngày này |
| `DASHBOARD_DATA_SOURCE` | snowflake | `snowflake` hoặc `legacy` (TimescaleDB) |
| `DASHBOARD_LOOKBACK_HOURS` | 2 | Khoảng thời gian dashboard hiển thị |

Thông số Spark (trigger 15 giây, tối đa 50.000 offset mỗi trigger, 200 shuffle partition, JDBC batch 10.000) đặt trong `docker-compose-timescaledb.yml`.

## Giới hạn đã biết

- Một broker Kafka, replication factor 1. Spark chạy ở chế độ `local[*]`.
- Giờ khớp lệnh chỉ chính xác tới giây. Khi giây đầu hoặc giây cuối của một phút có nhiều lệnh khác giá, giá mở hoặc đóng của phút đó được chọn theo thứ tự nạp.
- `TURNOVER` tính theo đơn vị giá của nguồn (nghìn đồng).
- Chưa đặt compression hoặc retention cho TimescaleDB.
- Lịch nghỉ lễ chỉ có các ngày cố định. Tết và ngày nghỉ bù cần khai báo qua `VN_MARKET_HOLIDAYS`, và Docker Compose mới chỉ truyền biến này cho Airflow, chưa truyền cho producer.
- Airflow chạy ở chế độ `standalone`: một container, metadata lưu bằng SQLite. Đủ cho một máy, không phải cấu hình production.
- Service systemd trong `scripts/systemd/` dùng đường dẫn cố định, cần sửa trước khi cài trên máy khác.

## Cấu trúc thư mục

```
kafka_producers/
  real_data_producer.py                    gọi API, xoay vòng mã, gửi Kafka
  trade_events.py                          tách trang kết quả thành từng lệnh khớp
consumers/
  spark_structured_streaming_consumer.py   Kafka -> TimescaleDB
  snowflake_sync_job.py                    TimescaleDB -> Snowflake Bronze
dags/vnstock_warehouse.py                  DAG Airflow
warehouse/                                 dbt project
  models/staging, silver, dw               Bronze -> Silver -> dimension, fact, view
  tests/                                   hai test đối chiếu giữa các tầng
dashboard/ssi_style_dashboard.py
scripts/
  timescaledb_init.sql
  snowflake/                               01_setup (chạy tay một lần), 02_tables (loader tự chạy)
  health/  security/  systemd/
tests/                                     pytest, emulator và dữ liệu mẫu
airflow_tests/                             test của DAG, chạy trong container Airflow
DOCS/                                      thiết kế hệ thống và warehouse
docker-compose-timescaledb.yml             toàn bộ pipeline
docker-compose.demo.yml                    phần warehouse với dữ liệu mẫu
```
