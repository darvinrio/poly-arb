"""analysis."""

import zoneinfo
from datetime import datetime

import plotly.graph_objects as go
import polars as pl
from plotly.subplots import make_subplots


def plot_latency(
    location: str,
    fig: go.Figure,
    ts_col: str = "timestamp_ms",
    received_ts_col: str = "received_ts_ms",
    venue: str | None = None,
):
    """Plot latency over time. Needs `timestamp_ms` and received_ts_ms."""
    lf = pl.scan_parquet(location, hive_partitioning=True)
    label = location.replace("data/", "")
    mode = "markers" if label == "book" else "lines"

    venue_expr = pl.col("venue")
    if venue is not None:
        venue_expr = pl.lit(venue)

    # print(lf.collect_schema().names())
    # print(lf.head(10).collect())

    ts_lf = (
        lf.with_columns(
            pl.col(ts_col).cast(pl.Int64).alias("timestamp_ms"),
            pl.col(received_ts_col).cast(pl.Int64).alias("received_ts_ms"),
        )
        .with_columns(
            pl.col("received_ts_ms").sub("timestamp_ms").alias("ts_diff"),
            venue_expr.alias("venue"),
        )
        .select(
            pl.col("ts_diff"),
            pl.col("venue"),
            pl.col("timestamp_ms"),
            pl.col("received_ts_ms"),
        )
        .cast(
            {
                "timestamp_ms": pl.Datetime(time_unit="ms"),
                "received_ts_ms": pl.Datetime(time_unit="ms"),
            }
        )
        .with_columns(
            pl.col("timestamp_ms").dt.convert_time_zone("Asia/Kolkata").alias("timestamp_ms"),
            pl.col("received_ts_ms").dt.convert_time_zone("Asia/Kolkata").alias("received_ts_ms"),
        )
        .filter(
            pl.col("timestamp_ms").gt(
                datetime(2026, 9, 10, 0, 0, 0, tzinfo=zoneinfo.ZoneInfo("Asia/Kolkata"))
            ),
            pl.col("timestamp_ms").lt(
                datetime(2026, 9, 13, 0, 0, 0, tzinfo=zoneinfo.ZoneInfo("Asia/Kolkata"))
            ),
        )
    )

    plot_df = ts_lf.collect().sort("timestamp_ms")
    hyperliquid_plot_df = plot_df.filter(pl.col("venue") == "hyperliquid")
    polymarket_plot_df = plot_df.filter(pl.col("venue") == "polymarket")

    hy_timestamp_ms = (
        hyperliquid_plot_df.select(
            pl.col("timestamp_ms"),
        )
        .to_series()
        .to_list()
    )

    hy_ts_diff = (
        hyperliquid_plot_df.select(
            pl.col("ts_diff"),
        )
        .to_series()
        .to_list()
    )

    pm_timestamp_ms = (
        polymarket_plot_df.select(
            pl.col("timestamp_ms"),
        )
        .to_series()
        .to_list()
    )

    pm_ts_diff = (
        polymarket_plot_df.select(
            pl.col("ts_diff"),
        )
        .to_series()
        .to_list()
    )

    fig.add_trace(
        go.Scatter(
            x=hy_timestamp_ms,
            y=hy_ts_diff,
            mode=mode,
            name=label,
            legendgroup="hyperliquid",
            legendgrouptitle_text="Hyperliquid",
        ),
        row=1,
        col=1,
    )

    fig.add_trace(
        go.Scatter(
            x=pm_timestamp_ms,
            y=pm_ts_diff,
            mode=mode,
            name=label,
            legendgroup="polymarket",
            legendgrouptitle_text="Polymarket",
        ),
        row=1,
        col=1,
    )


ROWS = 1
COLS = 1
fig = make_subplots(
    rows=ROWS,
    cols=COLS,
    subplot_titles=("Latency"),
    horizontal_spacing=0.1,
    vertical_spacing=0.15,
)

plot_latency("data/book", fig)
plot_latency("data/hyperliquid_l2_book_snapshot", fig, ts_col="time", venue="hyperliquid")
plot_latency("data/hyperliquid_l2_snapshot", fig, ts_col="time", venue="hyperliquid")
plot_latency("data/hyperliquid_l2_update", fig, ts_col="time", venue="hyperliquid")
plot_latency("data/polymarket_book", fig, ts_col="timestamp", venue="polymarket")
plot_latency("data/polymarket_price_change", fig, ts_col="timestamp", venue="polymarket")


# fig.update_xaxes(type="log")
# fig.update_yaxes(type="log")
fig.update_layout(
    # height=700 * ROWS,
    # width=900 * COLS,
    template="seaborn",
)

fig.write_html("analytics/charts/latency.html")
