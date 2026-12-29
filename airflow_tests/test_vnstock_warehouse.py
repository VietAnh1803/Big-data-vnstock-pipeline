"""
Checks of the DAG definition. They need Airflow, which does not run on Windows, so they run
inside the Airflow container (see README.md) and not with the other tests.
"""

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from airflow.dag_processing.dagbag import DagBag

VIETNAM = ZoneInfo("Asia/Ho_Chi_Minh")


@pytest.fixture(scope="module")
def dagbag():
    return DagBag(dag_folder=Path(__file__).resolve().parents[1] / "dags")


@pytest.fixture(scope="module")
def dag(dagbag):
    return dagbag.dags["vnstock_warehouse"]


def test_dags_import_without_errors(dagbag):
    assert dagbag.import_errors == {}
    assert list(dagbag.dags) == ["vnstock_warehouse"]


def test_tasks_run_one_after_the_other(dag):
    order = ["load_bronze", "dbt_build", "should_check_freshness", "check_freshness"]
    assert [task.task_id for task in dag.topological_sort()] == order
    for upstream, downstream in zip(order, order[1:]):
        assert dag.get_task(downstream).upstream_task_ids == {upstream}


def test_runs_do_not_overlap_and_tasks_retry(dag):
    assert dag.max_active_runs == 1
    assert dag.catchup is False
    for task in dag.tasks:
        assert (task.retries, task.retry_delay) == (2, timedelta(minutes=1))


@pytest.mark.parametrize(
    "day, hour, minute, expected",
    [
        (14, 9, 0, False),  # Wednesday: the session has just opened
        (14, 9, 30, True),
        (14, 11, 30, True),
        (14, 12, 0, False),  # lunch break
        (14, 13, 30, True),
        (14, 15, 0, False),  # closed
        (17, 10, 0, False),  # Saturday
        (1, 10, 0, False),  # 1 January
        (15, 10, 0, False),  # listed in VN_MARKET_HOLIDAYS
    ],
)
def test_freshness_is_checked_only_when_trades_are_expected(dag, monkeypatch, day, hour, minute, expected):
    expects_new_trades = dag.get_task("should_check_freshness").python_callable.__globals__["expects_new_trades"]
    monkeypatch.setitem(expects_new_trades.__globals__, "EXTRA_HOLIDAYS", {"2026-01-15"})

    assert expects_new_trades(datetime(2026, 1, day, hour, minute, tzinfo=VIETNAM)) is expected
