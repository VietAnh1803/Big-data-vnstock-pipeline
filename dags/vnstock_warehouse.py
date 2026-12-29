"""
Warehouse DAG: load new trades into Snowflake Bronze, build Silver and the star schema with dbt,
then check that the source is fresh.

- Missed runs need no catchup. The loader reads from its cursor and dbt from the highest row_id
  it has built, so the next run picks up everything that was left behind.
- To backfill, trigger the DAG with from_date and to_date (trading days, both included). Bronze
  gets the trades it lacks, then dbt rebuilds Silver and the fact for those days.
"""

import os
from datetime import timedelta
from pathlib import Path

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG, Param, task
from airflow.timetables.trigger import MultipleCronTriggerTimetable

TIMEZONE = "Asia/Ho_Chi_Minh"
PROJECT = Path(__file__).resolve().parents[1]
# The loader and dbt have their own virtual environment (requirements/warehouse.txt).
VENV_BIN = os.getenv("WAREHOUSE_VENV", "/opt/warehouse") + "/bin"

FIXED_HOLIDAYS = {"01-01", "04-30", "05-01", "09-02"}  # same as the producer
EXTRA_HOLIDAYS = set(os.getenv("VN_MARKET_HOLIDAYS", "").replace(" ", "").split(","))


def expects_new_trades(moment) -> bool:
    """Whether the newest trade must be recent. The first 30 minutes of a session are left out."""
    if moment.weekday() >= 5 or f"{moment:%m-%d}" in FIXED_HOLIDAYS or f"{moment:%Y-%m-%d}" in EXTRA_HOLIDAYS:
        return False
    return "09:30" <= f"{moment:%H:%M}" <= "11:30" or "13:30" <= f"{moment:%H:%M}" <= "14:45"


with DAG(
    dag_id="vnstock_warehouse",
    description="TimescaleDB -> Snowflake Bronze -> Silver -> star schema",
    doc_md=__doc__,
    # Both sessions (9:00-11:30 and 13:00-15:00), then three runs for trades that arrive late.
    schedule=MultipleCronTriggerTimetable(
        "*/5 9-11 * * 1-5", "*/5 13-14 * * 1-5", "0,10,30 15 * * 1-5", timezone=TIMEZONE
    ),
    catchup=False,
    max_active_runs=1,
    default_args={
        "retries": 2,
        "retry_delay": timedelta(minutes=1),
        "execution_timeout": timedelta(minutes=30),
    },
    params={
        "from_date": Param(None, type=["null", "string"], format="date", description="First day to backfill"),
        "to_date": Param(None, type=["null", "string"], format="date", description="Last day to backfill"),
    },
    tags=["snowflake", "dbt"],
):
    load_bronze = BashOperator(
        task_id="load_bronze",
        bash_command=(
            f"{VENV_BIN}/python -m consumers.snowflake_sync_job"
            "{% if params.from_date %} --from-date {{ params.from_date }}{% endif %}"
            "{% if params.to_date %} --to-date {{ params.to_date }}{% endif %}"
        ),
        cwd=str(PROJECT),
    )

    dbt_build = BashOperator(
        task_id="dbt_build",
        bash_command=(
            f"{VENV_BIN}/dbt build --vars "
            """'{{ {"from_date": params.from_date, "to_date": params.to_date} | tojson }}'"""
        ),
        cwd=str(PROJECT / "warehouse"),
    )

    @task.short_circuit
    def should_check_freshness(dag_run, params):
        """Old data is normal outside the sessions and in a backfill."""
        from pendulum import instance

        return not params["from_date"] and expects_new_trades(instance(dag_run.run_after).in_timezone(TIMEZONE))

    check_freshness = BashOperator(
        task_id="check_freshness",
        bash_command=f"{VENV_BIN}/dbt source freshness",
        cwd=str(PROJECT / "warehouse"),
    )

    load_bronze >> dbt_build >> should_check_freshness() >> check_freshness
