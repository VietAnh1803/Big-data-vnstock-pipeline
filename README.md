# Vietnam Stock Pipeline

[![tests](https://github.com/VietAnh1803/Big-data-vnstock-pipeline/actions/workflows/tests.yml/badge.svg)](https://github.com/VietAnh1803/Big-data-vnstock-pipeline/actions/workflows/tests.yml)

Pipeline gần real-time cho lệnh khớp chứng khoán Việt Nam: Kafka → Spark Structured Streaming → TimescaleDB → Snowflake (Bronze / Silver / DW) → Streamlit. Airflow điều phối phần warehouse, dbt dựng Silver và star schema.

Dự án bắt đầu là bài tập lớn môn Big Data của một nhóm ba người, toàn bộ code do [VietAnh1803](https://github.com/VietAnh1803) viết. Đây là bản prototype chạy trên một máy bằng Docker Compose, không phải hệ thống production.

> **Trạng thái (12/2026): chưa chạy với dữ liệu live.** Producer dùng [DNSE Lightspeed API](https://developers.dnse.com.vn), thay cho `vnstock` 3.x đã ngừng hoạt động. API này cần tài khoản chứng khoán, nên luồng từ producer tới dashboard mới được kiểm chứng với một API giả lập và số liệu tự tạo. Bạn có thể [chạy thử bản demo đó](#chạy-thử-bản-demo) mà không cần tài khoản nào.

## Kiến trúc

![System Architecture](system-architecture.png)

| Bước | Thành phần | Việc làm |
|------|------------|----------|
| 1 | `kafka_producers/` | Gọi DNSE API theo vòng xoay mã, đổi mỗi lệnh khớp thành một message, gửi vào topic `realtime_quotes` |
| 2 | `consumers/spark_structured_streaming_consumer.py` | Đọc micro-batch 15 giây, kiểm tra dữ liệu, ghi vào TimescaleDB |
| 3 | TimescaleDB | Hypertable `public.realtime_quotes`, mỗi dòng là một lệnh khớp |
| 4 | `dags/vnstock_warehouse.py` | DAG Airflow, chạy 5 phút một lần trong giờ giao dịch, gồm bước 5 đến 7 |
| 5 | `consumers/snowflake_sync_job.py` | Nạp các dòng mới từ TimescaleDB vào Bronze |
| 6 | `warehouse/` (dbt) | Dựng Silver, dimension và fact theo phút, rồi chạy data test |
| 7 | `dbt source freshness` | Báo lỗi khi dữ liệu trong Bronze quá cũ |
| 8 | `dashboard/` | Streamlit, đọc Snowflake (mặc định) hoặc TimescaleDB (`DASHBOARD_DATA_SOURCE=legacy`) |

Trong hình, ô "Snowflake Sync" là DAG Airflow ở bước 4.

### Tần suất lấy dữ liệu

Danh sách có 210 mã. Mặc định producer xoay vòng **30 mã** với tối đa **100 mã mỗi phút**, tức 16 mã mỗi 10 giây, và mỗi mã được hỏi lại sau khoảng 20 giây. DNSE cho 10.000 request/giờ và 100.000 request/ngày với API này.

Mỗi lần gọi lấy mọi lệnh khớp kể từ lệnh cuối cùng đã gửi, lùi thêm 60 giây để bắt các lệnh nguồn trả về trễ. Lần gọi đầu ngày, hoặc sau khi khởi động lại, đọc lại cả phiên từ đầu; consumer bỏ qua những lệnh đã có. DNSE gửi kèm khối lượng lũy kế, nên producer biết và ghi cảnh báo khi có khối lượng không thuộc lệnh nào đã nhận.

## Mô hình dữ liệu

**Một message là một lệnh khớp**, định danh bằng `(ticker, time, trade_id)`:

- `time` là giờ khớp lệnh do nguồn trả về, theo giờ Việt Nam và chính xác tới mili giây, không phải giờ gọi API.
- `volume` là khối lượng của riêng lệnh đó, tính bằng cổ phiếu, không phải lũy kế trong ngày. Cộng `volume` chỉ đúng khi mỗi lệnh được đếm một lần, nên khóa ở trên được giữ xuyên suốt các tầng. DNSE gửi khối lượng theo đơn vị 10 cổ phiếu. Tài liệu của họ không ghi điều này; hệ số 10 suy ra từ hai ví dụ trong tài liệu, trong đó khối lượng × giá chỉ khớp với tổng giá trị khi nhân 10.
- `trade_id` là khối lượng lũy kế trong ngày ngay sau lệnh đó. DNSE không gửi mã lệnh, nhưng mỗi lệnh đều làm số lũy kế tăng, nên hai lệnh giống hệt nhau trong cùng một mili giây vẫn có khóa khác nhau. Số được thêm 0 ở đầu để sắp xếp theo chữ cũng ra đúng thứ tự khớp.
- `high`, `low`, `open_price` là số liệu của phiên do nguồn gửi. `close_price` để `NULL` vì nguồn không gửi. Pipeline không tự ước lượng.
- `change` là chênh lệch với lệnh khớp liền trước, hoặc `NULL` khi không có lệnh trước.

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

- **Gọi API lỗi:** một trang lỗi thì cả lần gọi bị bỏ, không gửi dữ liệu thiếu. Lần gọi sau bắt đầu lại từ lệnh cuối cùng đã gửi.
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

## Chạy thử bản demo

Chỉ cần Docker Compose 2.24 trở lên và khoảng 2 GB RAM. Không cần tài khoản, khóa API hay file `.env`, và chạy được vào bất kỳ giờ nào.

```bash
docker compose -f docker-compose.streaming-demo.yml up -d --build
```

Mở http://localhost:8501 sau khoảng một phút kể từ khi các container đã chạy. Compose sẽ cảnh báo các biến `SNOWFLAKE_*` chưa đặt; bản demo không dùng Snowflake nên bỏ qua được.

Đây là producer, Kafka, Spark, TimescaleDB và dashboard thật của dự án. Chỉ có DNSE được thay bằng `demo/fake_dnse.py`, một máy chủ nhỏ kiểm tra chữ ký, phân trang và trả về đúng cấu trúc trong tài liệu của DNSE. Mười mã `DEMOA` đến `DEMOJ` không có thật, giá và khối lượng là số ngẫu nhiên, và mọi dòng được ghi `data_source = 'DEMO'`.

Thử làm hỏng pipeline rồi kiểm tra có mất hay trùng lệnh nào không:

```bash
docker compose -f docker-compose.streaming-demo.yml restart -t 0 real-data-producer spark-consumer
docker compose -f docker-compose.streaming-demo.yml exec timescaledb psql -U stock_app -d stock_db -c "SELECT ticker, count(*) AS trades, sum(volume) AS shares, max(trade_id)::bigint AS running_total FROM realtime_quotes WHERE time >= date_trunc('day', now(), 'Asia/Ho_Chi_Minh') GROUP BY ticker ORDER BY ticker"
```

`running_total` là khối lượng lũy kế trong ngày do nguồn gửi. Nếu mỗi lệnh được đếm đúng một lần, `shares` phải bằng `running_total` ở mọi mã.

Dọn dẹp:

```bash
docker compose -f docker-compose.streaming-demo.yml down -v
```

## Kiểm thử

Cần Python 3.11 và Java 17.

```bash
pip install -r requirements-dev.txt
pytest
```

Nếu máy đã cài sẵn Spark, hãy bỏ biến `SPARK_HOME` khi chạy test để dùng đúng PySpark 3.5. Trên Windows, đặt thêm `PYSPARK_PYTHON` bằng đường dẫn tới `python.exe` của môi trường ảo.

Test không cần tài khoản DNSE: client gọi một máy chủ giả lập (`demo/fake_dnse.py`) có kiểm tra chữ ký và phân trang. Dữ liệu trong test là tự đặt theo cấu trúc trong tài liệu, vì điều khoản của DNSE không cho đưa dữ liệu của họ cho bên thứ ba.

Test cũng không cần tài khoản Snowflake. Loader và dbt (adapter `dbt-snowflake`) kết nối tới [fakesnow](https://github.com/tekumara/fakesnow), một server giả lập Snowflake dùng DuckDB, bằng đúng cấu hình dùng cho tài khoản thật. Vì vậy SQL chạy trong test chính là SQL Snowflake của dự án, không phải một bản viết lại cho DuckDB.

| File | Kiểm tra |
|------|----------|
| `tests/test_snowflake_sync.py` | Loader: dòng cùng timestamp, lệnh đến trễ, lô bị lỗi, backfill |
| `tests/test_dbt_models.py` | dbt: phút chia qua hai lần nạp, lệnh đến trễ, dòng không hợp lệ, backfill, freshness |
| `tests/test_dnse_client.py` | Gọi DNSE API: chữ ký, phân trang, lỗi giữa chừng |
| `tests/test_spark_consumer.py`, `tests/test_producer.py`, `tests/test_trade_events.py` | Từ producer tới TimescaleDB |
| `tests/test_dashboard_queries.py` | Số liệu trên dashboard: khối lượng cả phiên, tăng/giảm, mã không giao dịch hôm nay |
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

### Cần khóa DNSE thật để kiểm chứng

Chưa có lệnh khớp nào từ thị trường thật đi qua pipeline. Khi có khóa cần kiểm tra lại hai điều suy ra từ tài liệu: khối lượng tính theo 10 cổ phiếu, và số lũy kế tăng sau từng lệnh trên bảng lô chẵn.

Phần luồng và phần warehouse đã chạy riêng bằng Docker Compose, chưa chạy cùng lúc.

## Chạy bằng Docker Compose

Cần Docker Compose v2, khoảng 9 GB RAM (Airflow dùng hơn 1 GB) và 10 GB ổ đĩa cho các image.

Cần thêm tài khoản chứng khoán DNSE để [đăng ký Lightspeed API](https://developers.dnse.com.vn/docs/guide/intro/register_guide/) và nhận API Key, API Secret. Trước khi dùng, hãy đọc [điều khoản](https://hdsd.dnse.com.vn/die-u-khoa-n-di-ch-vu-dnse/dieu-khoan-san-pham-dich-vu/dieu-khoan-san-pham-lightspeed-api): dữ liệu chỉ phục vụ việc giao dịch chứng khoán của chính bạn và không được đưa cho bên thứ ba, kể cả khi đã xử lý. Khóa này cũng đọc được thông tin tài khoản của bạn. Producer chỉ gọi đúng một API đọc lệnh khớp, `GET /price/{mã}/trades`.

Tạo file `.env` ở thư mục gốc. File này đã nằm trong `.gitignore`.

```bash
POSTGRES_PASSWORD=<mật khẩu>
KAFKA_UI_PASSWORD=<mật khẩu>
DNSE_API_KEY=<API Key>
DNSE_API_SECRET=<API Secret>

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

Nếu không dùng Snowflake, đặt `DASHBOARD_DATA_SOURCE=legacy` trong `.env` rồi chỉ chạy các service cần thiết:

```bash
docker compose -f docker-compose-timescaledb.yml up -d real-data-producer spark-consumer dashboard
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

**Nâng cấp từ bản cũ:** dữ liệu lấy qua `vnstock` dùng cách đánh `trade_id` khác, và ở các bản đầu mỗi dòng còn là một lần gọi API, nên không ghép được với dữ liệu mới. Hãy dùng volume TimescaleDB mới và tạo lại các bảng Snowflake (xem DOCS/SNOWFLAKE_DWH.md).

## Cấu hình

| Biến | Mặc định | Ý nghĩa |
|------|----------|---------|
| `COLLECTION_INTERVAL` | 10 | Số giây giữa hai vòng gọi API |
| `DNSE_API_KEY`, `DNSE_API_SECRET` | trống | Khóa DNSE Lightspeed API. Thiếu khóa thì producer báo lỗi và không chạy |
| `DNSE_BASE_URL` | `https://openapi.dnse.com.vn` | Với địa chỉ khác, dữ liệu được ghi là `DEMO` |
| `MAX_REQUESTS_PER_MINUTE` | 100 | Số mã được hỏi mỗi phút. Mã có nhiều trang lệnh tốn thêm request |
| `MAX_TICKERS_IN_ROTATION` | 30 | Số mã trong vòng xoay |
| `USE_LARGECAP_FIRST` | true | Ưu tiên mã vốn hóa lớn |
| `SNOWFLAKE_SYNC_BATCH_LIMIT` | 5000 | Số dòng mỗi transaction khi nạp Bronze. Loader lặp tới khi hết dòng mới |
| `SNOWFLAKE_BOOTSTRAP_LOOKBACK_HOURS` | 6 | Lần chạy đầu lấy lại bao nhiêu giờ |
| `VN_MARKET_HOLIDAYS` | trống | Ngày nghỉ của thị trường, dạng `YYYY-MM-DD`, cách nhau bằng dấu phẩy. Airflow bỏ qua kiểm tra freshness trong những ngày này |
| `DASHBOARD_DATA_SOURCE` | snowflake | `snowflake` hoặc `legacy` (TimescaleDB) |
| `DASHBOARD_LOOKBACK_HOURS` | 2 | Khoảng thời gian dashboard hiển thị |

Thông số Spark (trigger 15 giây, tối đa 50.000 offset mỗi trigger, 200 shuffle partition, JDBC batch 10.000) đặt trong `docker-compose-timescaledb.yml`.

## Giới hạn đã biết

- Một broker Kafka, replication factor 1. Spark chạy ở chế độ `local[*]`.
- Dashboard tính tăng/giảm so với giá mở cửa của phiên, không phải giá tham chiếu như bảng giá thông thường, vì API lệnh khớp không gửi giá tham chiếu.
- Chỉ có lệnh khớp lô chẵn (bảng G1). Lô lẻ và giao dịch thỏa thuận không được lấy, nên tổng khối lượng có thể thấp hơn số liệu toàn thị trường.
- `TURNOVER` tính theo đơn vị giá của nguồn (nghìn đồng).
- Chưa đặt compression hoặc retention cho TimescaleDB.
- Lịch nghỉ lễ chỉ có các ngày cố định. Tết và ngày nghỉ bù cần khai báo qua `VN_MARKET_HOLIDAYS`, và Docker Compose mới chỉ truyền biến này cho Airflow, chưa truyền cho producer.
- Airflow chạy ở chế độ `standalone`: một container, metadata lưu bằng SQLite. Đủ cho một máy, không phải cấu hình production.
- Service systemd trong `scripts/systemd/` dùng đường dẫn cố định, cần sửa trước khi cài trên máy khác.

## Cấu trúc thư mục

```
kafka_producers/
  real_data_producer.py                    xoay vòng mã, lấy lệnh mới, gửi Kafka
  dnse_client.py                           gọi DNSE Lightspeed API
  trade_events.py                          đổi lệnh khớp của DNSE thành message
consumers/
  spark_structured_streaming_consumer.py   Kafka -> TimescaleDB
  snowflake_sync_job.py                    TimescaleDB -> Snowflake Bronze
dags/vnstock_warehouse.py                  DAG Airflow
warehouse/                                 dbt project
  models/staging, silver, dw               Bronze -> Silver -> dimension, fact, view
  tests/                                   hai test đối chiếu giữa các tầng
dashboard/
  ssi_style_dashboard.py                   các trang Streamlit
  queries.py                               khối lượng và tăng/giảm cả phiên của từng mã
scripts/
  timescaledb_init.sql
  snowflake/                               01_setup (chạy tay một lần), 02_tables (loader tự chạy)
  health/  security/  systemd/
demo/fake_dnse.py                          API giả lập cho bản demo và cho test
tests/                                     pytest, emulator và dữ liệu mẫu
airflow_tests/                             test của DAG, chạy trong container Airflow
DOCS/                                      thiết kế hệ thống và warehouse
requirements/                              thư viện riêng cho từng image
docker-compose-timescaledb.yml             toàn bộ pipeline
docker-compose.streaming-demo.yml          phần luồng với API giả lập
docker-compose.demo.yml                    phần warehouse với dữ liệu mẫu
```
