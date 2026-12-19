"""
Import selected MetaStock (.mst) files from a BOSSA mstall directory into PostgreSQL.

Maps each eligible file to five series in ``mdh.ts_dict`` (``EQ``, ``OP``, ``HI``,
``LO``, ``VM``) and bulk-inserts missing daily observations into ``mdh.eq_ts``.
"""

import argparse
import csv
import io
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any, cast

from psycopg2.extensions import cursor as PsycopgCursor
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from core.data_hub.connection_manager import connection_manager

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

DEFAULT_SOURCE_DIR = Path(r"C:\Users\bunbi\Downloads\mstall")
TS_ID_MIN = 110000
TS_ID_MAX_EXCLUSIVE = 120000
TS_CLASS = "EQ"
TS_FORM = "EQ"
TS_SOURCE = "BOSSA"
TS_TENOR = 0
TS_CCY = "PLN"
MISSING_VALUE_METHOD = "forward"
MISSING_VALUE_MODEL = "copy"

FOUR_TRAILING_DIGITS_RE = re.compile(r"\d{4}$")

SERIES_SPECS: tuple[tuple[str, str], ...] = (
    ("EQ", "<CLOSE>"),
    ("OP", "<OPEN>"),
    ("HI", "<HIGH>"),
    ("LO", "<LOW>"),
    ("VM", "<VOL>"),
)

INSERT_TS_DICT_SQL = text(
    """
    INSERT INTO mdh.ts_dict (
        ts_id,
        ts_name,
        ts_shortname,
        ts_source,
        ts_sourcename,
        ts_class,
        ts_form,
        ts_type,
        ts_tenor,
        ts_ccy,
        missing_value_method,
        missing_value_model
    ) VALUES (
        :ts_id,
        :ts_name,
        :ts_shortname,
        :ts_source,
        :ts_sourcename,
        :ts_class,
        :ts_form,
        :ts_type,
        :ts_tenor,
        :ts_ccy,
        :missing_value_method,
        :missing_value_model
    )
    """
)


def list_mst_files(source_dir: Path) -> list[Path]:
    """
    Return sorted files in ``source_dir``, excluding files whose stem ends in 4 digits.

    :param source_dir: Directory containing ``.mst`` files.
    :return: Sorted list of eligible file paths.
    """
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory does not exist: {source_dir}")

    return sorted(
        path
        for path in source_dir.iterdir()
        if path.is_file() and not FOUR_TRAILING_DIGITS_RE.search(path.stem)
    )


def parse_mst_date(raw_date: str) -> date:
    """
    Parse a ``YYYYMMDD`` date string into a ``date`` instance.

    :param raw_date: Raw date string from the ``<DTYYYYMMDD>`` column.
    :return: Parsed ``date`` object.
    """
    cleaned = raw_date.strip()
    if len(cleaned) != 8 or not cleaned.isdigit():
        raise ValueError(f"Invalid <DTYYYYMMDD> value: {raw_date!r}")
    return date(int(cleaned[:4]), int(cleaned[4:6]), int(cleaned[6:8]))


def read_mst_series(
    file_path: Path, value_column: str
) -> tuple[str | None, list[tuple[date, float]]]:
    """
    Read the ticker and ``(eod_date, value)`` rows for one column of an ``.mst`` file.

    :param file_path: Path to the ``.mst`` file.
    :param value_column: Column header to read as the rate value.
    :return: Tuple of ``(ticker, rows)``, or ``(None, [])`` when the file has no data rows.
    """
    required_columns = {"<TICKER>", "<DTYYYYMMDD>", value_column}
    records: list[tuple[date, float]] = []
    ticker: str | None = None

    with file_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = set(reader.fieldnames or ())
        missing = required_columns - fieldnames
        if missing:
            missing_list = ", ".join(sorted(missing))
            raise ValueError(
                f"File {file_path.name} is missing required column(s): {missing_list}"
            )

        for row in reader:
            raw_ticker = row["<TICKER>"]
            if raw_ticker is None or not raw_ticker.strip():
                continue
            if ticker is None:
                ticker = raw_ticker.strip()
            eod_date = parse_mst_date(row["<DTYYYYMMDD>"])
            rate = float(row[value_column])
            records.append((eod_date, rate))

    return ticker, records


def load_existing_eq_ts_map(conn: Connection) -> dict[tuple[str, str], int]:
    """
    Load existing ``mdh.ts_dict`` entries for ``ts_class = 'EQ'`` keyed by ``(ts_name, ts_type)``.

    :param conn: Active SQLAlchemy connection.
    :return: Mapping of ``(ts_name, ts_type)`` to ``ts_id``.
    """
    query = text(
        """
        SELECT ts_id, ts_name, ts_type
        FROM mdh.ts_dict
        WHERE ts_class = :ts_class
        """
    )
    result = conn.execute(query, {"ts_class": TS_CLASS})
    return {(row[1], row[2]): int(row[0]) for row in result}


def get_next_ts_id(conn: Connection) -> int:
    """
    Compute the next available ``ts_id`` strictly below ``120000``, starting after ``110000``.

    :param conn: Active SQLAlchemy connection.
    :return: ``max(110000, max(ts_id)) + 1`` for rows where ``ts_id < 120000``.
    """
    query = text(
        """
        SELECT GREATEST(:ts_id_min, COALESCE(MAX(ts_id), :ts_id_min)) + 1
        FROM mdh.ts_dict
        WHERE ts_id < :ts_id_max
        """
    )
    return int(
        conn.execute(
            query,
            {"ts_id_min": TS_ID_MIN, "ts_id_max": TS_ID_MAX_EXCLUSIVE},
        ).scalar_one()
    )


def insert_ts_dict_entry(
    conn: Connection,
    ts_id: int,
    ts_name: str,
    ticker: str,
    ts_type: str,
) -> None:
    """
    Insert a single BOSSA equity metadata row into ``mdh.ts_dict``.

    :param conn: Active SQLAlchemy connection inside a transaction.
    :param ts_id: Allocated ``ts_id`` (must be strictly less than ``120000``).
    :param ts_name: Series name (filename stem without extension).
    :param ticker: Ticker extracted from the file's ``<TICKER>`` column.
    :param ts_type: Series type (``EQ``, ``OP``, ``HI``, ``LO``, or ``VM``).
    """
    if ts_id >= TS_ID_MAX_EXCLUSIVE:
        raise ValueError(
            f"Allocated ts_id {ts_id} exceeds maximum allowed bound (< {TS_ID_MAX_EXCLUSIVE})."
        )

    conn.execute(
        INSERT_TS_DICT_SQL,
        {
            "ts_id": ts_id,
            "ts_name": ts_name,
            "ts_shortname": ticker,
            "ts_source": TS_SOURCE,
            "ts_sourcename": ticker,
            "ts_class": TS_CLASS,
            "ts_form": TS_FORM,
            "ts_type": ts_type,
            "ts_tenor": TS_TENOR,
            "ts_ccy": TS_CCY,
            "missing_value_method": MISSING_VALUE_METHOD,
            "missing_value_model": MISSING_VALUE_MODEL,
        },
    )


def load_existing_dates(conn: Connection, ts_id: int) -> set[date]:
    """
    Fetch all ``eod_date`` values already stored in ``mdh.eq_ts`` for ``ts_id``.

    :param conn: Active SQLAlchemy connection.
    :param ts_id: Time-series identifier.
    :return: Set of existing ``date`` values.
    """
    query = text("SELECT eod_date FROM mdh.eq_ts WHERE ts_id = :ts_id")
    result = conn.execute(query, {"ts_id": ts_id})
    return {row[0] for row in result}


def filter_new_rows(
    records: list[tuple[date, float]], existing_dates: set[date]
) -> list[tuple[date, float]]:
    """
    Return rows whose date is not in ``existing_dates``, deduplicating repeated dates in-order.

    :param records: Candidate ``(eod_date, rate)`` pairs from an ``.mst`` file.
    :param existing_dates: Dates already present in the database for the series.
    :return: Filtered list of new ``(eod_date, rate)`` pairs.
    """
    seen = set(existing_dates)
    new_rows: list[tuple[date, float]] = []
    for eod_date, rate in records:
        if eod_date in seen:
            continue
        seen.add(eod_date)
        new_rows.append((eod_date, rate))
    return new_rows


def insert_eq_ts_rows(
    conn: Connection, ts_id: int, rows: list[tuple[date, float]]
) -> int:
    """
    Bulk-insert ``(eod_date, ts_id, 0, rate)`` rows into ``mdh.eq_ts`` using PostgreSQL ``COPY``.

    :param conn: Active SQLAlchemy connection inside a transaction.
    :param ts_id: Time-series identifier.
    :param rows: New ``(eod_date, rate)`` pairs to insert.
    :return: Number of inserted rows.
    """
    if not rows:
        return 0

    buffer = io.StringIO()
    for eod_date, rate in rows:
        buffer.write(f"{eod_date.isoformat()},{ts_id},{TS_TENOR},{rate}\n")
    buffer.seek(0)

    with cast(PsycopgCursor, conn.connection.cursor()) as cursor:
        cursor.copy_expert(
            "COPY mdh.eq_ts (eod_date, ts_id, ts_tenor, rate) FROM STDIN WITH (FORMAT csv)",
            buffer,
        )

    return len(rows)


def import_mstall_directory(
    source_dir: Path = DEFAULT_SOURCE_DIR,
    db_engine: Engine | None = None,
) -> dict[str, Any]:
    """
    Import all eligible files from ``source_dir`` across ``EQ``, ``OP``, ``HI``, ``LO``, and ``VM``.

    Each ``(ts_type, file)`` pair is committed in its own transaction so re-runs safely
    skip previously registered series and already-loaded dates.

    :param source_dir: Directory containing ``.mst`` files.
    :param db_engine: Optional SQLAlchemy engine. Defaults to ``connection_manager.postgres_engine``.
    :return: Summary statistics dictionary.
    """
    if db_engine is None:
        db_engine = connection_manager.postgres_engine

    files = list_mst_files(source_dir)
    logger.info("Found %d eligible file(s) in %s.", len(files), source_dir)

    with db_engine.connect() as conn:
        ts_id_map = load_existing_eq_ts_map(conn)
        next_ts_id = get_next_ts_id(conn)

    summary: dict[str, Any] = {
        "files_found": len(files),
        "ts_dict_created": 0,
        "rows_inserted": 0,
        "rows_skipped": 0,
        "files_skipped_empty": 0,
        "by_type": {},
    }
    empty_files: set[Path] = set()

    for ts_type, value_column in SERIES_SPECS:
        step_created = 0
        step_inserted = 0
        step_skipped = 0
        logger.info("Starting step ts_type=%s (column=%s)...", ts_type, value_column)

        for file_path in files:
            if file_path in empty_files:
                continue
            ts_name = file_path.stem
            ticker, records = read_mst_series(file_path, value_column)
            if ticker is None:
                logger.warning("Skipping empty file: %s", file_path.name)
                empty_files.add(file_path)
                continue

            key = (ts_name, ts_type)
            created_new = key not in ts_id_map

            with db_engine.begin() as conn:
                if created_new:
                    ts_id = next_ts_id
                    insert_ts_dict_entry(conn, ts_id, ts_name, ticker, ts_type)
                    existing_dates: set[date] = set()
                else:
                    ts_id = ts_id_map[key]
                    existing_dates = load_existing_dates(conn, ts_id)

                new_rows = filter_new_rows(records, existing_dates)
                inserted = insert_eq_ts_rows(conn, ts_id, new_rows)

            if created_new:
                ts_id_map[key] = ts_id
                next_ts_id += 1
                step_created += 1

            skipped = len(records) - inserted
            step_inserted += inserted
            step_skipped += skipped

        summary["ts_dict_created"] += step_created
        summary["rows_inserted"] += step_inserted
        summary["rows_skipped"] += step_skipped
        summary["by_type"][ts_type] = {
            "ts_dict_created": step_created,
            "rows_inserted": step_inserted,
            "rows_skipped": step_skipped,
        }
        logger.info(
            "Finished step ts_type=%s: +%d ts_dict row(s), +%d eq_ts row(s), %d skipped.",
            ts_type,
            step_created,
            step_inserted,
            step_skipped,
        )

    summary["files_skipped_empty"] = len(empty_files)
    logger.info(
        "Import complete: +%d ts_dict row(s), +%d eq_ts row(s), %d skipped.",
        summary["ts_dict_created"],
        summary["rows_inserted"],
        summary["rows_skipped"],
    )
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """
    Parse command-line arguments for the mstall importer.

    :param argv: Optional argument list; defaults to ``sys.argv[1:]``.
    :return: Parsed namespace.
    """
    parser = argparse.ArgumentParser(
        description="Import BOSSA mstall files into mdh.ts_dict and mdh.eq_ts."
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=DEFAULT_SOURCE_DIR,
        help=f"Directory containing .mst files (default: {DEFAULT_SOURCE_DIR}).",
    )
    return parser.parse_args(argv)


def run_import(argv: list[str] | None = None) -> None:
    """CLI entry point for importing BOSSA mstall files."""
    args = parse_args(argv)
    summary = import_mstall_directory(source_dir=args.source_dir)
    print(
        f"Import complete: {summary['files_found']} file(s), "
        f"+{summary['ts_dict_created']} ts_dict row(s), "
        f"+{summary['rows_inserted']} eq_ts row(s), "
        f"{summary['rows_skipped']} skipped."
    )


if __name__ == "__main__":  # pragma: no cover
    run_import()
