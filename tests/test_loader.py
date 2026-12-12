"""Unit and optional DB integration tests for ``scripts/load_taxi.py`` (P1 gate)."""

from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.load_taxi import (
    TRIPS_COLUMNS,
    build_parquet_url,
    compute_pending_loads,
    ensure_indexes_and_analyze,
    ensure_schema,
    iter_csv_batches,
    load_parquet_month,
    load_taxi_zones,
    normalize_trips_table,
    parse_months,
    parse_taxi_zones_csv,
    parse_vendors,
)


def _make_synthetic_yellow_parquet(path: Path, n_rows: int = 10_000) -> Path:
    """Write a synthetic yellow taxi Parquet file with ``tpep_`` columns in reverse time order."""
    base = dt.datetime(2024, 1, 1, 0, 0, 0)
    # Deliberately reverse timestamps so we verify sort_by(pickup_datetime) works.
    pickups = [base + dt.timedelta(seconds=(n_rows - i) * 15) for i in range(n_rows)]
    dropoffs = [t + dt.timedelta(minutes=12) for t in pickups]

    table = pa.table(
        {
            "VendorID": pa.array([1] * n_rows, type=pa.int32()),
            "tpep_pickup_datetime": pa.array(pickups, type=pa.timestamp("us")),
            "tpep_dropoff_datetime": pa.array(dropoffs, type=pa.timestamp("us")),
            "PULocationID": pa.array([(i % 263) + 1 for i in range(n_rows)], type=pa.int32()),
            "DOLocationID": pa.array([((i + 7) % 263) + 1 for i in range(n_rows)], type=pa.int32()),
            "RatecodeID": pa.array([1.0 if i % 10 else float("nan") for i in range(n_rows)], type=pa.float64()),
            "passenger_count": pa.array(
                [None if i % 20 == 0 else float((i % 4) + 1) for i in range(n_rows)],
                type=pa.float64(),
            ),
            "trip_distance": pa.array([round(1.5 + (i % 10) * 0.5, 2) for i in range(n_rows)], type=pa.float64()),
            "payment_type": pa.array([(i % 2) + 1 for i in range(n_rows)], type=pa.int64()),
            "fare_amount": pa.array([10.0 + (i % 25) for i in range(n_rows)], type=pa.float64()),
            "total_amount": pa.array([14.5 + (i % 25) for i in range(n_rows)], type=pa.float64()),
            "congestion_surcharge": pa.array([2.5] * n_rows, type=pa.float64()),
            # Match real TLC yellow schema casing ("Airport_fee").
            "Airport_fee": pa.array([0.0 if i % 5 else 1.75 for i in range(n_rows)], type=pa.float64()),
            "improvement_surcharge": pa.array([1.0] * n_rows, type=pa.float64()),
            "store_and_fwd_flag": pa.array(["N" if i % 50 else "Y" for i in range(n_rows)], type=pa.large_string()),
            # Extra column that should be dropped.
            "mta_tax": pa.array([0.5] * n_rows, type=pa.float64()),
        }
    )
    pq.write_table(table, path)
    return path


def _make_synthetic_green_table(n_rows: int = 500) -> pa.Table:
    """Build a synthetic green taxi Arrow table with ``lpep_`` columns and no ``airport_fee``."""
    base = dt.datetime(2024, 2, 1, 0, 0, 0)
    pickups = [base + dt.timedelta(seconds=(n_rows - i) * 30) for i in range(n_rows)]
    dropoffs = [t + dt.timedelta(minutes=10) for t in pickups]
    return pa.table(
        {
            "lpep_pickup_datetime": pa.array(pickups, type=pa.timestamp("us")),
            "lpep_dropoff_datetime": pa.array(dropoffs, type=pa.timestamp("us")),
            "PULocationID": pa.array([74] * n_rows, type=pa.int32()),
            "DOLocationID": pa.array([75] * n_rows, type=pa.int32()),
            "RatecodeID": pa.array([1] * n_rows, type=pa.int64()),
            "passenger_count": pa.array([1] * n_rows, type=pa.int64()),
            "trip_distance": pa.array([2.3] * n_rows, type=pa.float64()),
            "payment_type": pa.array([1] * n_rows, type=pa.int64()),
            "fare_amount": pa.array([12.0] * n_rows, type=pa.float64()),
            "total_amount": pa.array([15.5] * n_rows, type=pa.float64()),
            "congestion_surcharge": pa.array([0.0] * n_rows, type=pa.float64()),
            "improvement_surcharge": pa.array([1.0] * n_rows, type=pa.float64()),
            "store_and_fwd_flag": pa.array(["N"] * n_rows, type=pa.string()),
        }
    )


# --- Unit tests (no Docker / DB required) ---


def test_normalize_yellow_10k_parquet(tmp_path: Path):
    parquet_path = _make_synthetic_yellow_parquet(tmp_path / "yellow_2024-01.parquet", n_rows=10_000)
    raw = pq.read_table(parquet_path)

    norm = normalize_trips_table(raw, "yellow")

    assert norm.num_rows == 10_000
    assert tuple(norm.column_names) == TRIPS_COLUMNS
    assert set(norm.column("vendor").to_pylist()) == {"yellow"}

    # Sorted ascending by pickup_datetime
    pickups = norm.column("pickup_datetime").to_pylist()
    assert pickups == sorted(pickups)
    assert pickups[0] < pickups[-1]

    # Float-with-NaN columns cleanly cast to int64 with nulls preserved
    assert norm.schema.field("passenger_count").type == pa.int64()
    assert norm.schema.field("RatecodeID").type == pa.int64()
    assert norm.column("passenger_count").null_count == 500
    assert norm.column("RatecodeID").null_count == 1_000

    # Case-insensitive match of Airport_fee -> airport_fee
    assert norm.schema.field("airport_fee").type == pa.float64()
    assert any(v == 1.75 for v in norm.column("airport_fee").to_pylist())


def test_normalize_green_table_without_airport_fee():
    raw = _make_synthetic_green_table(n_rows=500)
    norm = normalize_trips_table(raw, "green")

    assert norm.num_rows == 500
    assert tuple(norm.column_names) == TRIPS_COLUMNS
    assert set(norm.column("vendor").to_pylist()) == {"green"}
    assert norm.column("airport_fee").null_count == 500

    pickups = norm.column("pickup_datetime").to_pylist()
    assert pickups == sorted(pickups)


def test_normalize_fails_loudly_on_missing_column(tmp_path: Path):
    parquet_path = _make_synthetic_yellow_parquet(tmp_path / "yellow_bad.parquet", n_rows=10)
    raw = pq.read_table(parquet_path).drop(["fare_amount", "tpep_pickup_datetime"])

    with pytest.raises(ValueError, match="Missing required column") as exc_info:
        normalize_trips_table(raw, "yellow")

    msg = str(exc_info.value)
    assert "fare_amount" in msg
    assert "tpep_pickup_datetime" in msg


def test_normalize_rejects_unknown_vendor():
    raw = _make_synthetic_green_table(n_rows=5)
    with pytest.raises(ValueError, match="Invalid vendor"):
        normalize_trips_table(raw, "fhv")


def test_parse_months_and_urls():
    assert parse_months("2024-01..2024-06") == [
        "2024-01",
        "2024-02",
        "2024-03",
        "2024-04",
        "2024-05",
        "2024-06",
    ]
    assert parse_months("2023-11..2024-02") == ["2023-11", "2023-12", "2024-01", "2024-02"]
    assert parse_months("2024-03, 2024-01, 2024-03") == ["2024-03", "2024-01"]
    assert parse_vendors("yellow, green") == ["yellow", "green"]

    assert (
        build_parquet_url("yellow", "2024-01")
        == "https://d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_2024-01.parquet"
    )
    assert (
        build_parquet_url("green", "2024-06")
        == "https://d37ci6vzurychx.cloudfront.net/trip-data/green_tripdata_2024-06.parquet"
    )

    with pytest.raises(ValueError):
        parse_months("2024-06..2024-01")
    with pytest.raises(ValueError):
        parse_months("2024-13")
    with pytest.raises(ValueError):
        parse_vendors("uber")


def test_compute_pending_loads_idempotency():
    months = parse_months("2024-01..2024-03")
    vendors = ["yellow", "green"]

    # First run: nothing loaded yet
    pending_1 = compute_pending_loads(months, vendors, already_loaded=set())
    assert len(pending_1) == 6
    assert pending_1[0] == ("yellow", "2024-01")
    assert pending_1[-1] == ("green", "2024-03")

    # Partial run: yellow 2024-01 and 2024-02 already loaded
    loaded = {("yellow", "2024-01"), ("yellow", "2024-02")}
    pending_2 = compute_pending_loads(months, vendors, already_loaded=loaded)
    assert pending_2 == [
        ("yellow", "2024-03"),
        ("green", "2024-01"),
        ("green", "2024-02"),
        ("green", "2024-03"),
    ]

    # Full re-run: everything already loaded -> empty pending list
    all_loaded = set(pending_1)
    assert compute_pending_loads(months, vendors, already_loaded=all_loaded) == []


def test_iter_csv_batches(tmp_path: Path):
    parquet_path = _make_synthetic_yellow_parquet(tmp_path / "yellow_10k.parquet", n_rows=10_000)
    norm = normalize_trips_table(pq.read_table(parquet_path), "yellow")

    chunks = list(iter_csv_batches(norm, batch_size=3_000))
    assert len(chunks) == 4
    total_lines = sum(c.count(b"\n") for c in chunks)
    assert total_lines == 10_000
    assert not chunks[0].startswith(b"vendor,")


def test_parse_taxi_zones_csv(tmp_path: Path):
    csv_file = tmp_path / "taxi_zone_lookup.csv"
    csv_file.write_text(
        '"LocationID","Borough","Zone","service_zone"\n'
        '1,"EWR","Newark Airport","EWR"\n'
        '132,"Queens","JFK Airport","Airports"\n',
        encoding="utf-8",
    )
    rows = parse_taxi_zones_csv(csv_file)
    assert rows == [(1, "EWR", "Newark Airport"), (132, "Queens", "JFK Airport")]

    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("LocationID,Borough\n1,EWR\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing required columns"):
        parse_taxi_zones_csv(bad_csv)


def test_docker_compose_has_loader_service():
    yaml = pytest.importorskip("yaml", reason="pyyaml not installed")
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert "loader" in services
    loader = services["loader"]
    assert loader["depends_on"]["db"]["condition"] == "service_healthy"
    assert any("load_taxi.py" in str(part) for part in loader["command"])


# --- DB integration test (skipped unless DATABASE_URL is set) ---


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; skipping live PostgreSQL loader test",
)
def test_loader_db_roundtrip_and_idempotency(tmp_path: Path):
    """Run full schema + COPY + index + idempotent re-run in an isolated schema."""
    import psycopg

    parquet_path = _make_synthetic_yellow_parquet(tmp_path / "yellow_2024-01.parquet", n_rows=10_000)
    zones_csv = tmp_path / "taxi_zone_lookup.csv"
    zones_csv.write_text(
        '"LocationID","Borough","Zone","service_zone"\n'
        '1,"EWR","Newark Airport","EWR"\n'
        '132,"Queens","JFK Airport","Airports"\n',
        encoding="utf-8",
    )

    test_schema = "test_p1_loader_isolated"
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute(f"DROP SCHEMA IF EXISTS {test_schema} CASCADE;")
                cur.execute(f"CREATE SCHEMA {test_schema};")
                cur.execute(f"SET search_path TO {test_schema};")
            conn.commit()

            ensure_schema(conn)
            assert load_taxi_zones(conn, zones_csv) == 2
            # Second zones call is idempotent
            assert load_taxi_zones(conn, zones_csv) == 2

            inserted_1 = load_parquet_month(conn, parquet_path, vendor="yellow", month="2024-01")
            assert inserted_1 == 10_000

            # Re-run must skip and insert 0 rows
            inserted_2 = load_parquet_month(conn, parquet_path, vendor="yellow", month="2024-01")
            assert inserted_2 == 0

            ensure_indexes_and_analyze(conn)

            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM trips;")
                assert cur.fetchone()[0] == 10_000
                cur.execute("SELECT COUNT(*) FROM taxi_zones;")
                assert cur.fetchone()[0] == 2
                cur.execute(
                    """
                    SELECT indexname FROM pg_indexes
                    WHERE schemaname = %s AND tablename = 'trips'
                    """,
                    (test_schema,),
                )
                idx_names = {r[0] for r in cur.fetchall()}
                assert "idx_trips_pickup_datetime_brin" in idx_names
                assert "idx_trips_pulocationid" in idx_names
                assert "idx_trips_dolocationid" in idx_names
        finally:
            with conn.cursor() as cur:
                cur.execute(f"DROP SCHEMA IF EXISTS {test_schema} CASCADE;")
            conn.commit()
