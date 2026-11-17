"""Per-second latency distribution charts for market data feeds.

Aggregates receive latency (`received_ts_ms - <exchange ts>`) into per-second
buckets and renders, per event type, a box plot of the latency distribution
plus bars with the number of updates in each bucket.
"""

import zoneinfo
from datetime import datetime
from pathlib import Path
from typing import Final

import plotly.graph_objects as go
import polars as pl
from loguru import logger
from plotly.subplots import make_subplots

IST = zoneinfo.ZoneInfo("Asia/Kolkata")
WINDOW_START = datetime(2026, 9, 13, 19, 30, tzinfo=IST)
WINDOW_END = datetime(2026, 9, 13, 23, 30, tzinfo=IST)
BUCKET = "1s"
OUT_PATH = "analytics/charts/latency_boxes.html"

_TIME_KEYS: Final[tuple[str, ...]] = ("hour", "bucket")
"""Time-partition folder keys: hourly data predates the 5-minute bucket layout."""

# 3 rows x 6 cols grid. Rows 1-2: two subplots spanning 3 cols each.
# Row 3: three subplots spanning 2 cols each. Every subplot has a secondary y.
SUBPLOT_SPECS = [
    [
        {"colspan": 3, "secondary_y": True},
        None,
        None,
        {"colspan": 3, "secondary_y": True},
        None,
        None,
    ],
    [
        {"colspan": 3, "secondary_y": True},
        None,
        None,
        {"colspan": 3, "secondary_y": True},
        None,
        None,
    ],
    [
        {"colspan": 2, "secondary_y": True},
        None,
        {"colspan": 2, "secondary_y": True},
        None,
        {"colspan": 2, "secondary_y": True},
        None,
    ],
]


def _scan_layouts(location: str) -> pl.LazyFrame:
    """Scan a dataset tree across every time-partition layout it contains.

    The sink wrote ``hour=`` folders before the 5-minute bucket layout and
    ``bucket=`` folders now. Polars' hive inference rejects a single scan whose
    matched paths mix two key names, so each layout is scanned on its own and the
    frames are concatenated diagonally; the time folder is never selected, so the
    extra ``hour``/``bucket`` columns drop out downstream.

    Args:
        location: Parquet dataset directory, e.g. ``data/book``.

    Returns:
        Lazy frame over every part file found under any present layout.

    Raises:
        FileNotFoundError: If the directory holds no partition files at all.
    """
    root = Path(location)
    frames = [
        pl.scan_parquet(f"{location}/**/{key}=*/asset_id=*/*.parquet", hive_partitioning=True)
        for key in _TIME_KEYS
        if any(root.glob(f"**/{key}=*/asset_id=*/*.parquet"))
    ]
    if not frames:
        raise FileNotFoundError(f"no parquet partitions under {location}")
    return frames[0] if len(frames) == 1 else pl.concat(frames, how="diagonal_relaxed")


def load_latency(location: str, ts_col: str, with_venue: bool = False) -> pl.LazyFrame:
    """Load events from parquet and compute receive latency within the window.

    Args:
        location: Parquet dataset directory.
        ts_col: Name of the exchange timestamp column (epoch milliseconds).
        with_venue: Keep the hive `venue` column, for the combined `book` dataset.

    Returns:
        Lazy frame with `timestamp` (IST datetime), `ts_diff` (ms) and optional `venue`.
    """
    venue_cols = [pl.col("venue")] if with_venue else []
    out_cols = ["timestamp", "ts_diff", *(["venue"] if with_venue else [])]
    return (
        _scan_layouts(location)
        .select(
            pl.col(ts_col).cast(pl.Int64).alias("timestamp_ms"),
            pl.col("received_ts_ms").cast(pl.Int64).alias("received_ts_ms"),
            *venue_cols,
        )
        .with_columns(
            pl.col("received_ts_ms").sub("timestamp_ms").alias("ts_diff"),
            pl.col("timestamp_ms")
            .cast(pl.Datetime(time_unit="ms"))
            .dt.replace_time_zone("UTC")
            .dt.convert_time_zone("Asia/Kolkata")
            .alias("timestamp"),
        )
        .filter(
            pl.col("timestamp").ge(WINDOW_START),
            pl.col("timestamp").le(WINDOW_END),
        )
        .select(out_cols)
    )


def aggregate_per_second(lf: pl.LazyFrame) -> pl.LazyFrame:
    """Aggregate per-bucket latency stats and event counts.

    Args:
        lf: Lazy frame with `timestamp` and `ts_diff` columns.

    Returns:
        Lazy frame with `bucket`, latency min/q1/median/q3/max and `updates` count.
    """
    return (
        lf.group_by(pl.col("timestamp").dt.truncate(BUCKET).alias("bucket"))
        .agg(
            pl.col("ts_diff").min().alias("lat_min"),
            pl.col("ts_diff").quantile(0.25, interpolation="linear").alias("lat_q1"),
            pl.col("ts_diff").median().alias("lat_median"),
            pl.col("ts_diff").quantile(0.75, interpolation="linear").alias("lat_q3"),
            pl.col("ts_diff").max().alias("lat_max"),
            pl.len().alias("updates"),
        )
        .sort("bucket")
    )


def add_box_subplot(
    fig: go.Figure,
    stats: pl.LazyFrame,
    row: int,
    col: int,
    title: str,
) -> None:
    """Add one per-second latency box subplot with update-count bars.

    Args:
        fig: Target figure.
        stats: Aggregated per-second stats (see `aggregate_per_second`).
        row: Subplot row.
        col: Subplot column (start of its colspan).
        title: Subplot title, also used as the box trace name.
    """
    df = stats.collect()
    buckets = df.get_column("bucket").to_list()
    logger.info("{title}: {buckets} buckets", title=title, buckets=df.height)

    fig.add_trace(
        go.Bar(
            x=buckets,
            y=df.get_column("updates").to_list(),
            name="updates/s",
            opacity=0.35,
            showlegend=False,
        ),
        row=row,
        col=col,
        secondary_y=True,
    )
    fig.add_trace(
        go.Box(
            x=buckets,
            lowerfence=df.get_column("lat_min").to_list(),
            q1=df.get_column("lat_q1").to_list(),
            median=df.get_column("lat_median").to_list(),
            q3=df.get_column("lat_q3").to_list(),
            upperfence=df.get_column("lat_max").to_list(),
            name=title,
            showlegend=False,
        ),
        row=row,
        col=col,
        secondary_y=False,
    )


fig = make_subplots(
    rows=3,
    cols=6,
    specs=SUBPLOT_SPECS,
    subplot_titles=(
        "book - hyperliquid",
        "book - polymarket",
        "polymarket_book",
        "polymarket_price_change",
        "hyperliquid_l2_book_snapshot",
        "hyperliquid_l2_snapshot",
        "hyperliquid_l2_update",
    ),
    horizontal_spacing=0.03,
    vertical_spacing=0.07,
)

book = load_latency("data/book", ts_col="timestamp_ms", with_venue=True)
add_box_subplot(
    fig,
    aggregate_per_second(book.filter(pl.col("venue") == "hyperliquid")),
    row=1,
    col=1,
    title="book - hyperliquid",
)
add_box_subplot(
    fig,
    aggregate_per_second(book.filter(pl.col("venue") == "polymarket")),
    row=1,
    col=4,
    title="book - polymarket",
)
add_box_subplot(
    fig,
    aggregate_per_second(load_latency("data/polymarket_book", ts_col="timestamp")),
    row=2,
    col=1,
    title="polymarket_book",
)
add_box_subplot(
    fig,
    aggregate_per_second(load_latency("data/polymarket_price_change", ts_col="timestamp")),
    row=2,
    col=4,
    title="polymarket_price_change",
)
add_box_subplot(
    fig,
    aggregate_per_second(load_latency("data/hyperliquid_l2_book_snapshot", ts_col="time")),
    row=3,
    col=1,
    title="hyperliquid_l2_book_snapshot",
)
add_box_subplot(
    fig,
    aggregate_per_second(load_latency("data/hyperliquid_l2_snapshot", ts_col="time")),
    row=3,
    col=3,
    title="hyperliquid_l2_snapshot",
)
add_box_subplot(
    fig,
    aggregate_per_second(load_latency("data/hyperliquid_l2_update", ts_col="time")),
    row=3,
    col=5,
    title="hyperliquid_l2_update",
)

fig.update_xaxes(matches="x")
fig.update_yaxes(title_text="latency (ms)", row=1, col=1, secondary_y=False)
fig.update_yaxes(title_text="latency (ms)", row=2, col=1, secondary_y=False)
fig.update_yaxes(title_text="latency (ms)", row=3, col=1, secondary_y=False)
fig.update_yaxes(title_text="updates/s", row=1, col=4, secondary_y=True)
fig.update_yaxes(title_text="updates/s", row=2, col=4, secondary_y=True)
fig.update_yaxes(title_text="updates/s", row=3, col=5, secondary_y=True)
fig.update_layout(
    height=1100,
    width=1700,
    template="seaborn",
    title_text=(
        f"Per-second latency distribution, {WINDOW_START:%d %b %Y %H:%M} - "
        f"{WINDOW_END:%d %b %H:%M} IST"
    ),
)
fig.write_html(OUT_PATH)
logger.info("wrote {path}", path=OUT_PATH)
