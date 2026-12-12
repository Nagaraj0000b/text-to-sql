"""NYC TLC Taxi data loader for PostgreSQL.

Downloads NYC TLC yellow and green taxi monthly Parquet files plus the taxi zone
lookup CSV, normalizes schemas into a single unified ``trips`` table, sorts each
month by ``pickup_datetime`` for BRIN efficiency, loads via batched PostgreSQL
``COPY``, tracks loaded ``(vendor, month)`` pairs in ``loaded_months`` for
idempotency, creates BRIN + btree indexes, and runs ``ANALYZE``.

CLI usage:
    python scripts/load_taxi.py --months 2024-01..2024-06 --database-url postgresql://...
"""

from __future__ import annotations

import argparse
import csv
import io
import logging
import os
import re
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

import httpx
import psycopg
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pa_csv
import pyarrow.parquet as pq

LOGGER = logging.getLogger("load_taxi")

TLC_TRIP_BASE_URL = "https://d37ci6vzurychx.cloudfront.net/trip-data"
TLC_ZONES_URL = "https://d37ci6vzurychx.cloudfront.net/misc/taxi_zone_lookup.csv"

VALID_VENDORS: tuple[str, ...] = ("yellow", "green")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

# Canonical column names in insertion order for the unified `trips` table.
TRIPS_COLUMNS: tuple[str, ...] = (
    "vendor",
    "pickup_datetime",
    "dropoff_datetime",
    "PULocationID",
    "DOLocationID",
    "RatecodeID",
    "passenger_count",
    "trip_distance",
    "payment_type",
    "fare_amount",
    "total_amount",
    "congestion_surcharge",
    "airport_fee",
    "improvement_surcharge",
    "store_and_fwd_flag",
)

# Vendor-specific pickup/dropoff source column names in TLC Parquet files.
VENDOR_DATETIME_MAP: dict[str, tuple[str, str]] = {
    "yellow": ("tpep_pickup_datetime", "tpep_dropoff_datetime"),
    "green": ("lpep_pickup_datetime", "lpep_dropoff_datetime"),
}

# Columns that are legitimately absent in certain vendor schemas and filled with NULL.
VENDOR_OPTIONAL_COLUMNS: dict[str, frozenset[str]] = {
    "yellow": frozenset(),
    "green": frozenset({"airport_fee"}),
}

INT_COLUMNS: frozenset[str] = frozenset(
    {
        "PULocationID",
        "DOLocationID",
        "RatecodeID",
        "passenger_count",
        "payment_type",
    }
)

FLOAT_COLUMNS: frozenset[str] = frozenset(
    {
        "trip_distance",
        "fare_amount",
        "total_amount",
        "congestion_surcharge",
        "airport_fee",
        "improvement_surcharge",
    }
)

STRING_COLUMNS: frozenset[str] = frozenset({"vendor", "store_and_fwd_flag"})
TIMESTAMP_COLUMNS: frozenset[str] = frozenset({"pickup_datetime", "dropoff_datetime"})

DEFAULT_BATCH_SIZE = 250_000
DEFAULT_MONTHS = "2024-01..2024-06"
DEFAULT_DATA_DIR = Path("data")


def parse_months(spec: str) -> list[str]:
    """Parse a month specification into an ordered list of ``YYYY-MM`` strings.

    Supports:
      - Range syntax: ``"2024-01..2024-06"`` (inclusive)
      - Comma-separated list: ``"2024-01,2024-03,2024-05"``
      - Single month: ``"2024-01"``

    Args:
        spec: Month specification string.

    Returns:
        Deduplicated list of ``YYYY-MM`` strings in order.

    Raises:
        ValueError: If any month is malformed or a range has start > end.
    """
    cleaned = spec.strip()
    if not cleaned:
        raise ValueError("Month specification must not be empty.")

    months: list[str] = []
    for part in cleaned.split(","):
        token = part.strip()
        if ".." in token:
            pieces = token.split("..")
            if len(pieces) != 2:
                raise ValueError(f"Invalid month range syntax: {token!r}")
            start_s, end_s = pieces[0].strip(), pieces[1].strip()
            _validate_month(start_s)
            _validate_month(end_s)
            sy, sm = map(int, start_s.split("-"))
            ey, em = map(int, end_s.split("-"))
            if (sy, sm) > (ey, em):
                raise ValueError(f"Range start {start_s!r} is after end {end_s!r}.")
            y, m = sy, sm
            while (y, m) <= (ey, em):
                months.append(f"{y:04d}-{m:02d}")
                m += 1
                if m > 12:
                    m = 1
                    y += 1
        else:
            _validate_month(token)
            months.append(token)

    # Preserve order while removing duplicates.
    return list(dict.fromkeys(months))


def _validate_month(month: str) -> None:
    """Validate that ``month`` matches ``YYYY-MM`` with month in 01..12."""
    if not MONTH_RE.match(month):
        raise ValueError(f"Invalid month {month!r}; expected YYYY-MM (01..12).")


def parse_vendors(spec: str) -> list[str]:
    """Parse and validate a comma-separated vendor list (``yellow``, ``green``).

    Args:
        spec: Comma-separated vendor string, e.g. ``"yellow,green"``.

    Returns:
        Deduplicated list of validated vendor names.

    Raises:
        ValueError: If empty or contains an unknown vendor.
    """
    vendors = [v.strip().lower() for v in spec.split(",") if v.strip()]
    if not vendors:
        raise ValueError("At least one vendor must be specified.")
    invalid = [v for v in vendors if v not in VALID_VENDORS]
    if invalid:
        raise ValueError(f"Invalid vendor(s) {invalid}; expected subset of {VALID_VENDORS}.")
    return list(dict.fromkeys(vendors))


def build_parquet_url(vendor: str, month: str) -> str:
    """Construct the official NYC TLC CloudFront Parquet URL.

    Args:
        vendor: ``"yellow"`` or ``"green"``.
        month: ``"YYYY-MM"`` month string.

    Returns:
        HTTPS URL for the TLC Parquet file.

    Raises:
        ValueError: If ``vendor`` or ``month`` is invalid.
    """
    vendor_norm = vendor.strip().lower()
    if vendor_norm not in VALID_VENDORS:
        raise ValueError(f"Invalid vendor {vendor!r}; expected one of {VALID_VENDORS}.")
    _validate_month(month)
    return f"{TLC_TRIP_BASE_URL}/{vendor_norm}_tripdata_{month}.parquet"


def compute_pending_loads(
    months: Sequence[str],
    vendors: Sequence[str],
    already_loaded: set[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Determine which ``(vendor, month)`` pairs still need to be loaded.

    Pure helper for idempotency checks so skipping logic is unit-testable
    without a live PostgreSQL instance.

    Args:
        months: Ordered sequence of ``YYYY-MM`` months requested.
        vendors: Ordered sequence of vendors requested (e.g. ``["yellow", "green"]``).
        already_loaded: Set of ``(vendor, month)`` pairs already recorded in DB.

    Returns:
        List of ``(vendor, month)`` pairs not yet present in ``already_loaded``.
    """
    pending: list[tuple[str, str]] = []
    for vendor in vendors:
        for month in months:
            key = (vendor, month)
            if key not in already_loaded:
                pending.append(key)
    return pending


def _cast_to_int64(arr: pa.ChunkedArray) -> pa.ChunkedArray:
    """Cast an Arrow numeric/string array to int64, turning NaNs into nulls."""
    if pa.types.is_integer(arr.type):
        return pc.cast(arr, pa.int64())
    if pa.types.is_floating(arr.type):
        cleaned = pc.if_else(pc.is_nan(arr), pa.scalar(None, type=arr.type), arr)
        return pc.cast(cleaned, pa.int64(), safe=False)
    return pc.cast(arr, pa.int64())


def _cast_to_float64(arr: pa.ChunkedArray) -> pa.ChunkedArray:
    """Cast an Arrow array to float64, turning NaN/Inf into nulls for clean SQL."""
    floated = pc.cast(arr, pa.float64())
    return pc.if_else(pc.is_finite(floated), floated, pa.scalar(None, type=pa.float64()))


def _cast_to_timestamp_us(arr: pa.ChunkedArray) -> pa.ChunkedArray:
    """Cast an Arrow timestamp/string array to naive ``timestamp[us]``."""
    if pa.types.is_timestamp(arr.type) and arr.type.tz is not None:
        # Strip timezone cleanly after converting to UTC so Postgres TIMESTAMP stores wall/UTC time.
        return pc.cast(arr, pa.timestamp("us"))
    return pc.cast(arr, pa.timestamp("us"))


def normalize_trips_table(table: pa.Table, vendor: str) -> pa.Table:
    """Normalize a raw NYC TLC Parquet table into the unified ``trips`` schema.

    Performs schema-tolerant case-insensitive lookup by column name, fails
    loudly if any expected column for the vendor is missing, adds the
    ``vendor`` discriminator column, casts columns to PostgreSQL-safe types,
    and sorts rows by ``pickup_datetime`` ascending for BRIN index efficiency.

    Args:
        table: Raw PyArrow table read from a yellow or green TLC Parquet file.
        vendor: ``"yellow"`` or ``"green"``.

    Returns:
        Normalized and ``pickup_datetime``-sorted PyArrow table with exact
        columns matching :data:`TRIPS_COLUMNS`.

    Raises:
        ValueError: If ``vendor`` is invalid or any required column is missing.
    """
    vendor_norm = vendor.strip().lower()
    if vendor_norm not in VALID_VENDORS:
        raise ValueError(f"Invalid vendor {vendor!r}; expected one of {VALID_VENDORS}.")

    # Build case-insensitive map from lowercase column name -> actual name in Parquet.
    actual_by_lower: dict[str, str] = {name.lower(): name for name in table.column_names}
    pickup_src, dropoff_src = VENDOR_DATETIME_MAP[vendor_norm]
    optional_cols = VENDOR_OPTIONAL_COLUMNS[vendor_norm]

    source_map: dict[str, str] = {
        "pickup_datetime": pickup_src,
        "dropoff_datetime": dropoff_src,
    }
    for col in TRIPS_COLUMNS:
        if col in ("vendor", "pickup_datetime", "dropoff_datetime"):
            continue
        source_map[col] = col

    missing: list[str] = []
    for target_col, expected_src in source_map.items():
        if expected_src.lower() not in actual_by_lower and target_col not in optional_cols:
            missing.append(expected_src)

    if missing:
        raise ValueError(
            f"Missing required column(s) for vendor={vendor_norm!r}: {missing}. "
            f"Available columns: {table.column_names}"
        )

    num_rows = table.num_rows
    columns_out: list[pa.ChunkedArray | pa.Array] = []

    for col in TRIPS_COLUMNS:
        if col == "vendor":
            columns_out.append(pa.array([vendor_norm] * num_rows, type=pa.string()))
            continue

        expected_src = source_map[col]
        actual_name = actual_by_lower.get(expected_src.lower())

        if actual_name is None:
            # Optional column for this vendor (e.g. airport_fee on green taxis).
            columns_out.append(pa.nulls(num_rows, type=pa.float64()))
            continue

        raw_col = table.column(actual_name)
        if col in TIMESTAMP_COLUMNS:
            columns_out.append(_cast_to_timestamp_us(raw_col))
        elif col in INT_COLUMNS:
            columns_out.append(_cast_to_int64(raw_col))
        elif col in FLOAT_COLUMNS:
            columns_out.append(_cast_to_float64(raw_col))
        elif col in STRING_COLUMNS:
            columns_out.append(pc.cast(raw_col, pa.string()))
        else:
            columns_out.append(raw_col)

    normalized = pa.Table.from_arrays(columns_out, names=list(TRIPS_COLUMNS))
    # Sort by pickup_datetime ascending so BRIN page ranges stay tightly clustered.
    return normalized.sort_by([("pickup_datetime", "ascending")])


def iter_csv_batches(
    table: pa.Table,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> Iterator[bytes]:
    """Yield headerless CSV byte chunks from a PyArrow table for PG ``COPY``.

    Uses PyArrow's C++ CSV writer to avoid Python per-row serialization overhead.

    Args:
        table: Normalized PyArrow table.
        batch_size: Maximum rows per batch.

    Yields:
        UTF-8 CSV bytes for each batch (no header row; nulls written as empty fields).

    Raises:
        ValueError: If ``batch_size`` is not positive.
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be a positive integer.")

    write_opts = pa_csv.WriteOptions(include_header=False)
    total = table.num_rows
    for offset in range(0, total, batch_size):
        chunk = table.slice(offset, min(batch_size, total - offset))
        buf = io.BytesIO()
        pa_csv.write_csv(chunk, buf, write_options=write_opts)
        yield buf.getvalue()


def parse_taxi_zones_csv(csv_path: Path) -> list[tuple[int, str, str]]:
    """Parse the TLC ``taxi_zone_lookup.csv`` file into ``(LocationID, Borough, Zone)`` tuples.

    Args:
        csv_path: Path to ``taxi_zone_lookup.csv``.

    Returns:
        List of ``(location_id, borough, zone)`` tuples.

    Raises:
        ValueError: If required columns are missing from the CSV header.
    """
    required = {"LocationID", "Borough", "Zone"}
    rows: list[tuple[int, str, str]] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise ValueError(f"Empty taxi zones CSV: {csv_path}")
        missing = required - set(reader.fieldnames)
        if missing:
            raise ValueError(
                f"Missing required columns in {csv_path}: {sorted(missing)}"
            )
        for row in reader:
            loc_id = int(row["LocationID"])
            borough = (row["Borough"] or "").strip()
            zone = (row["Zone"] or "").strip()
            rows.append((loc_id, borough, zone))
    return rows


def download_file(url: str, dest: Path, timeout_s: float = 180.0) -> Path:
    """Download a remote file to ``dest`` if not already cached on disk.

    Writes to a ``.part`` temporary file first and renames atomically on
    completion so interrupted downloads never corrupt the cache.

    Args:
        url: Remote HTTP/HTTPS URL.
        dest: Local cache path.
        timeout_s: Read/connect timeout in seconds.

    Returns:
        The local path ``dest``.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        LOGGER.info("Using cached file %s (%d bytes)", dest, dest.stat().st_size)
        return dest

    tmp_path = dest.with_suffix(dest.suffix + ".part")
    LOGGER.info("Downloading %s -> %s", url, dest)
    start = time.monotonic()
    with httpx.stream("GET", url, follow_redirects=True, timeout=timeout_s) as resp:
        resp.raise_for_status()
        with tmp_path.open("wb") as f:
            for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                f.write(chunk)
    tmp_path.replace(dest)
    elapsed = time.monotonic() - start
    LOGGER.info(
        "Downloaded %s (%.1f MB in %.1fs)",
        dest.name,
        dest.stat().st_size / (1024 * 1024),
        elapsed,
    )
    return dest


# --- PostgreSQL DDL & loading ---

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS trips (
    vendor TEXT NOT NULL,
    pickup_datetime TIMESTAMP,
    dropoff_datetime TIMESTAMP,
    PULocationID INTEGER,
    DOLocationID INTEGER,
    RatecodeID INTEGER,
    passenger_count INTEGER,
    trip_distance DOUBLE PRECISION,
    payment_type INTEGER,
    fare_amount DOUBLE PRECISION,
    total_amount DOUBLE PRECISION,
    congestion_surcharge DOUBLE PRECISION,
    airport_fee DOUBLE PRECISION,
    improvement_surcharge DOUBLE PRECISION,
    store_and_fwd_flag TEXT
);

CREATE TABLE IF NOT EXISTS loaded_months (
    vendor TEXT NOT NULL,
    month TEXT NOT NULL,
    row_count BIGINT NOT NULL,
    loaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (vendor, month)
);

CREATE TABLE IF NOT EXISTS taxi_zones (
    LocationID INTEGER PRIMARY KEY,
    Borough TEXT NOT NULL,
    Zone TEXT NOT NULL
);
"""

INDEX_DDL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_trips_pickup_datetime_brin ON trips USING brin (pickup_datetime);",
    "CREATE INDEX IF NOT EXISTS idx_trips_pulocationid ON trips (PULocationID);",
    "CREATE INDEX IF NOT EXISTS idx_trips_dolocationid ON trips (DOLocationID);",
)

COPY_SQL = (
    f"COPY trips ({', '.join(TRIPS_COLUMNS)}) FROM STDIN WITH (FORMAT CSV)"
)


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create ``trips``, ``loaded_months``, and ``taxi_zones`` tables if absent."""
    with conn.cursor() as cur:
        cur.execute(SCHEMA_DDL)
    conn.commit()


def get_loaded_months(conn: psycopg.Connection) -> set[tuple[str, str]]:
    """Fetch the set of ``(vendor, month)`` pairs already recorded in ``loaded_months``."""
    with conn.cursor() as cur:
        cur.execute("SELECT vendor, month FROM loaded_months")
        return {(row[0], row[1]) for row in cur.fetchall()}


def load_taxi_zones(conn: psycopg.Connection, csv_path: Path) -> int:
    """Idempotently upsert taxi zone lookup rows into ``taxi_zones``.

    Args:
        conn: Open PostgreSQL connection.
        csv_path: Path to ``taxi_zone_lookup.csv``.

    Returns:
        Number of zone rows upserted.
    """
    rows = parse_taxi_zones_csv(csv_path)
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO taxi_zones (LocationID, Borough, Zone)
            VALUES (%s, %s, %s)
            ON CONFLICT (LocationID) DO UPDATE
            SET Borough = EXCLUDED.Borough,
                Zone = EXCLUDED.Zone
            """,
            rows,
        )
    conn.commit()
    LOGGER.info("Upserted %d rows into taxi_zones", len(rows))
    return len(rows)


def load_parquet_month(
    conn: psycopg.Connection,
    parquet_path: Path,
    vendor: str,
    month: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> int:
    """Load a single ``(vendor, month)`` Parquet file into ``trips`` transactionally.

    Checks ``loaded_months`` first and skips if already present. Otherwise reads
    the Parquet file, normalizes and sorts it by ``pickup_datetime``, streams it
    into PostgreSQL via batched ``COPY``, and records completion in
    ``loaded_months`` within the same transaction.

    Args:
        conn: Open PostgreSQL connection.
        parquet_path: Local path to the Parquet file.
        vendor: ``"yellow"`` or ``"green"``.
        month: ``"YYYY-MM"`` month string.
        batch_size: Rows per CSV ``COPY`` batch.

    Returns:
        Number of rows inserted (``0`` if already loaded and skipped).
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM loaded_months WHERE vendor = %s AND month = %s",
            (vendor, month),
        )
        if cur.fetchone() is not None:
            LOGGER.info("Skipping %s %s (already recorded in loaded_months)", vendor, month)
            return 0

    start = time.monotonic()
    raw_table = pq.read_table(parquet_path)
    normalized = normalize_trips_table(raw_table, vendor)
    row_count = normalized.num_rows

    with conn.cursor() as cur:
        with cur.copy(COPY_SQL) as copy:
            for csv_chunk in iter_csv_batches(normalized, batch_size=batch_size):
                copy.write(csv_chunk)
        cur.execute(
            """
            INSERT INTO loaded_months (vendor, month, row_count)
            VALUES (%s, %s, %s)
            """,
            (vendor, month, row_count),
        )
    conn.commit()
    elapsed = time.monotonic() - start
    LOGGER.info(
        "Loaded %s %s: %s rows in %.1fs (%.0f rows/s)",
        vendor,
        month,
        f"{row_count:,}",
        elapsed,
        row_count / max(elapsed, 0.001),
    )
    return row_count


def ensure_indexes_and_analyze(conn: psycopg.Connection) -> None:
    """Create BRIN + btree indexes on ``trips`` (if absent) and run ``ANALYZE``."""
    start = time.monotonic()
    with conn.cursor() as cur:
        for ddl in INDEX_DDL:
            LOGGER.info("Ensuring index: %s", ddl)
            cur.execute(ddl)
        LOGGER.info("Running ANALYZE on trips and taxi_zones")
        cur.execute("ANALYZE trips;")
        cur.execute("ANALYZE taxi_zones;")
    conn.commit()
    LOGGER.info("Indexes and ANALYZE complete in %.1fs", time.monotonic() - start)


def run_loader(
    database_url: str,
    months_spec: str = DEFAULT_MONTHS,
    vendors_spec: str = "yellow,green",
    data_dir: Path = DEFAULT_DATA_DIR,
    batch_size: int = DEFAULT_BATCH_SIZE,
    skip_zones: bool = False,
) -> dict[str, int]:
    """Run the full end-to-end download + schema + COPY + index pipeline.

    Args:
        database_url: PostgreSQL connection URI.
        months_spec: Month range or comma list, e.g. ``"2024-01..2024-06"``.
        vendors_spec: Comma-separated vendors, e.g. ``"yellow,green"``.
        data_dir: Directory for caching downloaded Parquet/CSV files.
        batch_size: Rows per CSV ``COPY`` batch.
        skip_zones: If ``True``, skip downloading/loading ``taxi_zones``.

    Returns:
        Summary dictionary with ``rows_loaded``, ``months_loaded``,
        ``months_skipped``, and ``zones_loaded``.
    """
    months = parse_months(months_spec)
    vendors = parse_vendors(vendors_spec)
    overall_start = time.monotonic()

    total_rows_loaded = 0
    months_loaded = 0
    months_skipped = 0
    zones_loaded = 0

    with psycopg.connect(database_url) as conn:
        ensure_schema(conn)

        if not skip_zones:
            zones_path = download_file(TLC_ZONES_URL, data_dir / "taxi_zone_lookup.csv")
            zones_loaded = load_taxi_zones(conn, zones_path)

        already_loaded = get_loaded_months(conn)
        pending = compute_pending_loads(months, vendors, already_loaded)
        months_skipped = (len(months) * len(vendors)) - len(pending)

        if months_skipped:
            LOGGER.info("Skipping %d already-loaded vendor/month partition(s)", months_skipped)

        for vendor, month in pending:
            url = build_parquet_url(vendor, month)
            local_path = data_dir / f"{vendor}_tripdata_{month}.parquet"
            download_file(url, local_path)
            inserted = load_parquet_month(
                conn,
                local_path,
                vendor=vendor,
                month=month,
                batch_size=batch_size,
            )
            if inserted > 0:
                total_rows_loaded += inserted
                months_loaded += 1

        ensure_indexes_and_analyze(conn)

    elapsed = time.monotonic() - overall_start
    LOGGER.info(
        "Done in %.1fs — loaded %s rows across %d partition(s), skipped %d, zones=%d",
        elapsed,
        f"{total_rows_loaded:,}",
        months_loaded,
        months_skipped,
        zones_loaded,
    )
    return {
        "rows_loaded": total_rows_loaded,
        "months_loaded": months_loaded,
        "months_skipped": months_skipped,
        "zones_loaded": zones_loaded,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``scripts/load_taxi.py``."""
    parser = argparse.ArgumentParser(
        description="Download and load NYC TLC Taxi Parquet data into PostgreSQL."
    )
    parser.add_argument(
        "--months",
        default=DEFAULT_MONTHS,
        help=f"Months to load, e.g. '2024-01..2024-06' or '2024-01,2024-02' (default: {DEFAULT_MONTHS}).",
    )
    parser.add_argument(
        "--vendors",
        default="yellow,green",
        help="Comma-separated vendors to load: yellow, green (default: yellow,green).",
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL", ""),
        help="PostgreSQL connection URL (defaults to DATABASE_URL env var).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="Local cache directory for downloaded files (default: data/).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Rows per COPY batch (default: {DEFAULT_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--skip-zones",
        action="store_true",
        help="Skip downloading and loading taxi_zone_lookup.csv.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``scripts/load_taxi.py``."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not args.database_url:
        parser.error("--database-url is required (or set DATABASE_URL in environment).")

    run_loader(
        database_url=args.database_url,
        months_spec=args.months,
        vendors_spec=args.vendors,
        data_dir=args.data_dir,
        batch_size=args.batch_size,
        skip_zones=args.skip_zones,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
