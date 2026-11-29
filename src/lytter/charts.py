"""Chart data helpers for the charts page.

Each helper turns scrobble rows into plain data. The figure builders that
consume them live here too, so the FastAPI routes stay thin.
"""

from __future__ import annotations

import datetime
import math
import sqlite3
from typing import cast

import plotly.graph_objects as go

PALETTE = [
    "#58a6ff",
    "#3fb950",
    "#f78166",
    "#d2a8ff",
    "#ffa657",
    "#79c0ff",
    "#56d364",
    "#ff7b72",
    "#e3b341",
    "#bc8cff",
    "#ff9bce",
    "#7ee787",
    "#ffa198",
    "#a5d6ff",
    "#f0883e",
    "#cae8ff",
    "#b3d4f5",
    "#ffdcd7",
    "#ddf4ff",
    "#d4edda",
    "#ffb3b3",
    "#b5f4a5",
    "#c5def5",
    "#ffe4c4",
    "#e2c9f5",
    "#ffd1a9",
    "#c9f0d1",
    "#f5c9e2",
    "#c9e2f5",
    "#f5f0c9",
]

_MONTH_ARTIST_COUNTS_SQL = """
    SELECT strftime('%Y-%m', timestamp, 'unixepoch') AS month,
           artist_key, COUNT(*) AS plays
    FROM musiclibrary
    GROUP BY month, artist_key
"""

_ARTIST_DISPLAY_NAMES_SQL = """
    SELECT m.artist_key, m.artist
    FROM musiclibrary m
    JOIN (
      SELECT artist_key, MAX(timestamp) AS ts
      FROM musiclibrary GROUP BY artist_key
    ) t ON t.artist_key = m.artist_key AND t.ts = m.timestamp
"""


def month_range(first: str, last: str) -> list[str]:
    """Return every "YYYY-MM" from first to last, inclusive.

    Parameters
    ----------
    first : str
        First month, as "YYYY-MM".
    last : str
        Last month, as "YYYY-MM".

    Returns
    -------
    list[str]
        Every month between the two months, inclusive.

    Raises
    ------
    ValueError
        When first is after last.
    """
    start = datetime.date.fromisoformat(f"{first}-01")
    end = datetime.date.fromisoformat(f"{last}-01")
    if start > end:
        raise ValueError(f"first month {first} is after last month {last}")
    months: list[str] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append(f"{year:04d}-{month:02d}")
        month += 1
        if month == 13:  # noqa: PLR2004
            year += 1
            month = 1
    return months


def month_artist_counts(
    conn: sqlite3.Connection,
) -> tuple[dict[str, dict[str, int]], dict[str, str]]:
    """Group scrobbles by month and artist key.

    Parameters
    ----------
    conn : sqlite3.Connection
        Open connection to the scrobble database.

    Returns
    -------
    tuple[dict[str, dict[str, int]], dict[str, str]]
        counts_by_month maps "YYYY-MM" to {artist_key: play count}.
        display_names maps artist_key to a readable artist name.
    """
    counts_by_month: dict[str, dict[str, int]] = {}
    for month, artist_key, plays in conn.execute(_MONTH_ARTIST_COUNTS_SQL):
        counts_by_month.setdefault(month, {})[artist_key] = plays
    display_names: dict[str, str] = {}
    for artist_key, artist in conn.execute(_ARTIST_DISPLAY_NAMES_SQL):
        display_names[artist_key] = artist
    return counts_by_month, display_names


def discovery_year_matrix(
    counts_by_month: dict[str, dict[str, int]],
) -> tuple[list[str], list[list[int]], list[int]]:
    """Bucket scrobbles by the year each artist was first heard.

    Parameters
    ----------
    counts_by_month : dict[str, dict[str, int]]
        Play counts, keyed by month then artist key.

    Returns
    -------
    tuple[list[str], list[list[int]], list[int]]
        years is the sorted list of calendar years. matrix[i][j] sums the
        scrobbles in years[j] by artists discovered in years[i]. new_items[i]
        counts the artists discovered in years[i].
    """
    if not counts_by_month:
        return [], [], []
    first_month: dict[str, str] = {}
    for month in sorted(counts_by_month):
        for key in counts_by_month[month]:
            first_month.setdefault(key, month)
    years = sorted({month[:4] for month in counts_by_month})
    year_index = {year: index for index, year in enumerate(years)}
    matrix = [[0] * len(years) for _ in years]
    new_items = [0] * len(years)
    for month in first_month.values():
        new_items[year_index[month[:4]]] += 1
    for month, key_counts in counts_by_month.items():
        calendar_index = year_index[month[:4]]
        for key, plays in key_counts.items():
            discovery_index = year_index[first_month[key][:4]]
            matrix[discovery_index][calendar_index] += plays
    return years, matrix, new_items


def discovery_figure(conn: sqlite3.Connection) -> go.Figure:
    """Build the scrobbles-by-discovery-year figure.

    Parameters
    ----------
    conn : sqlite3.Connection
        Open connection to the scrobble database.

    Returns
    -------
    go.Figure
        A stacked percent area per discovery year, plus a new-artist line.
    """
    counts_by_month, _ = month_artist_counts(conn)
    years, matrix, new_items = discovery_year_matrix(counts_by_month)
    fig = go.Figure()
    for index, year in enumerate(years):
        fig.add_trace(
            go.Scatter(
                x=years,
                y=matrix[index],
                name=year,
                mode="lines",
                stackgroup="one",
                groupnorm="percent",
                line={"width": 0.5, "color": PALETTE[index % len(PALETTE)]},
                hovertemplate=f"%{{y:.1f}}%<extra>{year}</extra>",
            )
        )
    fig.add_trace(
        go.Scatter(
            x=years,
            y=new_items,
            name="New artists",
            mode="lines+markers",
            yaxis="y2",
            line={"color": "#f0f6fc", "width": 2},
            marker={"size": 6, "color": "#f0f6fc"},
            hovertemplate="%{y} new artists<extra></extra>",
        )
    )
    fig.update_layout(
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font={"color": "#f0f6fc"},
        margin={"t": 30, "l": 60, "r": 60, "b": 50},
        hovermode="x unified",
        legend={"orientation": "h", "y": -0.2},
        xaxis={
            "gridcolor": "#30363d",
            "color": "#f0f6fc",
            "title": "Year",
            "type": "category",
        },
        yaxis={
            "gridcolor": "#30363d",
            "color": "#f0f6fc",
            "ticksuffix": "%",
            "rangemode": "tozero",
        },
        yaxis2={
            "overlaying": "y",
            "side": "right",
            "showgrid": False,
            "color": "#f0f6fc",
            "title": "New artists",
            "tickformat": "d",
        },
    )
    return fig


def diversity_series(
    months: list[str],
    counts_by_month: dict[str, dict[str, int]],
) -> tuple[list[float | None], list[float | None]]:
    """Compute the top-5 share and the variety score per month.

    Parameters
    ----------
    months : list[str]
        Months to report, in order, as "YYYY-MM".
    counts_by_month : dict[str, dict[str, int]]
        Play counts, keyed by month then artist key.

    Returns
    -------
    tuple[list[float | None], list[float | None]]
        The top-5 share in percent and the variety score, one value per
        month. A month with no scrobbles gives None for both.
    """
    top5_share: list[float | None] = []
    variety: list[float | None] = []
    for month in months:
        counts = sorted(counts_by_month.get(month, {}).values(), reverse=True)
        total = sum(counts)
        if total == 0:
            top5_share.append(None)
            variety.append(None)
            continue
        top5_share.append(sum(counts[:5]) / total * 100)
        entropy = -sum((count / total) * math.log(count / total) for count in counts)
        variety.append(math.exp(entropy))
    return top5_share, variety


def diversity_figure(conn: sqlite3.Connection) -> go.Figure:
    """Build the listening diversity figure.

    Parameters
    ----------
    conn : sqlite3.Connection
        Open connection to the scrobble database.

    Returns
    -------
    go.Figure
        The top-5 share line and the variety score line per month.
    """
    counts_by_month, _ = month_artist_counts(conn)
    if not counts_by_month:
        return go.Figure()
    months = month_range(min(counts_by_month), max(counts_by_month))
    top5_share, variety = diversity_series(months, counts_by_month)
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=months,
            y=top5_share,
            name="Top 5 artists share",
            mode="lines",
            line={"color": PALETTE[0], "width": 2},
            hovertemplate="%{y:.1f}%<extra>Top 5 share</extra>",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=months,
            y=variety,
            name="Variety score",
            mode="lines",
            yaxis="y2",
            line={"color": PALETTE[1], "width": 2},
            hovertemplate="%{y:.1f}<extra>Variety score</extra>",
        )
    )
    fig.update_layout(
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font={"color": "#f0f6fc"},
        margin={"t": 30, "l": 60, "r": 60, "b": 50},
        hovermode="x unified",
        legend={"orientation": "h", "y": -0.2},
        xaxis={"gridcolor": "#30363d", "color": "#f0f6fc"},
        yaxis={
            "gridcolor": "#30363d",
            "color": "#f0f6fc",
            "ticksuffix": "%",
            "rangemode": "tozero",
            "title": "Top 5 share",
        },
        yaxis2={
            "overlaying": "y",
            "side": "right",
            "showgrid": False,
            "color": "#f0f6fc",
            "title": "Variety score",
            "tickformat": "d",
        },
    )
    return fig


def unlikely_points(
    months: list[str],
    counts_by_month: dict[str, dict[str, int]],
    names: dict[str, str],
    min_mean: float = 1.0,
) -> list[dict[str, object]]:
    """Find the most statistically unlikely artist for each month.

    Each artist gets a running mean and standard deviation over the months
    from its first scrobble to the last month. A month with no scrobble
    counts as zero plays. The z-score of a month is the play count against
    that running history.

    Parameters
    ----------
    months : list[str]
        Months to report, in order, as "YYYY-MM".
    counts_by_month : dict[str, dict[str, int]]
        Play counts, keyed by month then artist key.
    names : dict[str, str]
        Display name per artist key.
    min_mean : float
        Smallest running mean an artist needs to enter the chart.

    Returns
    -------
    list[dict[str, object]]
        One entry per month that has a winner. Each entry holds month,
        name, z, plays, mean, and std.
    """
    if not months:
        return []
    month_index = {month: index for index, month in enumerate(months)}
    first_index: dict[str, int] = {}
    plays_by_key: dict[str, dict[int, int]] = {}
    for month, key_counts in counts_by_month.items():
        index = month_index.get(month)
        if index is None:
            continue
        for key, plays in key_counts.items():
            plays_by_key.setdefault(key, {})[index] = plays
            previous = first_index.get(key)
            if previous is None or index < previous:
                first_index[key] = index
    count: dict[str, int] = dict.fromkeys(plays_by_key, 0)
    mean: dict[str, float] = dict.fromkeys(plays_by_key, 0.0)
    m2: dict[str, float] = dict.fromkeys(plays_by_key, 0.0)
    best: dict[int, dict[str, object]] = {}
    best_z: dict[int, float] = {}
    for index, month in enumerate(months):
        for key, month_plays in plays_by_key.items():
            if index < first_index[key]:
                continue
            plays = month_plays.get(index, 0)
            count[key] += 1
            delta = plays - mean[key]
            mean[key] += delta / count[key]
            delta2 = plays - mean[key]
            m2[key] += delta * delta2
            if count[key] < 2:  # noqa: PLR2004
                continue
            std = math.sqrt(m2[key] / count[key])
            if std <= 0:
                continue
            z = (plays - mean[key]) / std
            if z <= 0 or mean[key] < min_mean:
                continue
            if z > best_z.get(index, float("-inf")):
                best_z[index] = z
                best[index] = {
                    "month": month,
                    "name": names.get(key, key),
                    "z": z,
                    "plays": plays,
                    "mean": mean[key],
                    "std": std,
                }
    return [best[index] for index in sorted(best)]


def unlikely_figure(conn: sqlite3.Connection) -> go.Figure:
    """Build the most-statistically-unlikely-per-month figure.

    Parameters
    ----------
    conn : sqlite3.Connection
        Open connection to the scrobble database.

    Returns
    -------
    go.Figure
        A column chart of the winning z-score per month.
    """
    counts_by_month, names = month_artist_counts(conn)
    if not counts_by_month:
        return go.Figure()
    months = month_range(min(counts_by_month), max(counts_by_month))
    points = unlikely_points(months, counts_by_month, names)
    color_map: dict[str, str] = {}
    for point in points:
        artist = str(point["name"])
        if artist not in color_map:
            color_map[artist] = PALETTE[len(color_map) % len(PALETTE)]
    fig = go.Figure(
        go.Bar(
            x=[str(point["month"]) for point in points],
            y=[cast(float, point["z"]) for point in points],
            marker_color=[color_map[str(point["name"])] for point in points],
            text=[str(point["name"]) for point in points],
            customdata=[
                [
                    cast(int, point["plays"]),
                    round(cast(float, point["mean"]), 2),
                    round(cast(float, point["std"]), 2),
                ]
                for point in points
            ],
            hovertemplate=(
                "<b>%{x}</b><br>Most unusual: %{text}<br>"
                "Z-score: %{y:.2f}<br>Plays: %{customdata[0]}<br>"
                "Average: %{customdata[1]}<br>Std dev: %{customdata[2]}"
                "<extra></extra>"
            ),
        )
    )
    fig.update_layout(
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font={"color": "#f0f6fc"},
        margin={"t": 30, "l": 60, "r": 40, "b": 40},
        xaxis={"visible": False},
        yaxis={"gridcolor": "#30363d", "color": "#f0f6fc", "title": "Z-score"},
        showlegend=False,
    )
    return fig


def race_frames(
    months: list[str],
    counts_by_month: dict[str, dict[str, int]],
    names: dict[str, str],
    top_n: int = 10,
    pool_size: int = 30,
) -> list[list[tuple[str, int]]]:
    """Build the cumulative running total per artist for each month.

    Parameters
    ----------
    months : list[str]
        Months to report, in order, as "YYYY-MM".
    counts_by_month : dict[str, dict[str, int]]
        Play counts, keyed by month then artist key.
    names : dict[str, str]
        Display name per artist key.
    top_n : int
        Artists shown in one frame.
    pool_size : int
        Artists kept in the candidate pool.

    Returns
    -------
    list[list[tuple[str, int]]]
        One frame per month. Each frame holds (display name, running
        total), highest first.
    """
    if not months:
        return []
    keys = {key for month in months for key in counts_by_month.get(month, {})}
    running: dict[str, int] = dict.fromkeys(keys, 0)
    cumulative: list[dict[str, int]] = []
    for month in months:
        for key, plays in counts_by_month.get(month, {}).items():
            running[key] += plays
        cumulative.append(dict(running))
    final = cumulative[-1]
    pool = sorted(final, key=lambda key: final[key], reverse=True)[:pool_size]
    frames: list[list[tuple[str, int]]] = []
    for totals in cumulative:
        ordered = sorted(pool, key=lambda key: totals.get(key, 0), reverse=True)[:top_n]
        frames.append([(names.get(key, key), totals.get(key, 0)) for key in ordered])
    return frames


def race_figure(conn: sqlite3.Connection) -> go.Figure:
    """Build the animated race chart of the top artists per month.

    Parameters
    ----------
    conn : sqlite3.Connection
        Open connection to the scrobble database.

    Returns
    -------
    go.Figure
        A Plotly frame race with a play button and a slider.
    """
    counts_by_month, names = month_artist_counts(conn)
    if not counts_by_month:
        return go.Figure()
    months = month_range(min(counts_by_month), max(counts_by_month))
    frames_data = race_frames(months, counts_by_month, names)
    color_map: dict[str, str] = {}
    for frame in frames_data:
        for name, _ in frame:
            if name not in color_map:
                color_map[name] = PALETTE[len(color_map) % len(PALETTE)]

    def ordered_labels(frame: list[tuple[str, int]]) -> list[str]:
        return [name for name, _ in sorted(frame, key=lambda item: item[1])]

    def bar(frame: list[tuple[str, int]]) -> go.Bar:
        ordered = sorted(frame, key=lambda item: item[1])
        labels = [name for name, _ in ordered]
        values = [value for _, value in ordered]
        return go.Bar(
            orientation="h",
            x=values,
            y=labels,
            marker_color=[color_map[name] for name in labels],
            text=[str(value) for value in values],
            textposition="outside",
            textfont={"color": "#f0f6fc", "size": 11},
            cliponaxis=False,
        )

    all_values = [value for frame in frames_data for _, value in frame]
    x_max = max(all_values, default=1) * 1.15

    frames = []
    for month, frame in zip(months, frames_data, strict=True):
        frames.append(
            go.Frame(
                data=[bar(frame)],
                layout=go.Layout(
                    yaxis={
                        "categoryorder": "array",
                        "categoryarray": ordered_labels(frame),
                    },
                    title_text=month,
                ),
                name=month,
            )
        )

    fig = go.Figure(data=[bar(frames_data[0])], frames=frames)
    fig.update_layout(
        title=f"Race chart — {months[0]}",
        paper_bgcolor="#161b22",
        plot_bgcolor="#161b22",
        font={"color": "#f0f6fc"},
        height=520,
        margin={"l": 160, "r": 60, "t": 70, "b": 90},
        xaxis={"gridcolor": "#30363d", "color": "#8b949e", "range": [0, x_max]},
        yaxis={
            "gridcolor": "#30363d",
            "color": "#f0f6fc",
            "categoryorder": "array",
            "categoryarray": ordered_labels(frames_data[0]),
        },
        updatemenus=[
            {
                "type": "buttons",
                "showactive": False,
                "y": 1.12,
                "x": 0,
                "xanchor": "left",
                "buttons": [
                    {
                        "label": "▶",
                        "method": "animate",
                        "args": [
                            None,
                            {
                                "frame": {"duration": 900, "redraw": True},
                                "fromcurrent": True,
                                "transition": {
                                    "duration": 500,
                                    "easing": "cubic-in-out",
                                },
                            },
                        ],
                    },
                    {
                        "label": "⏸",
                        "method": "animate",
                        "args": [
                            [None],
                            {
                                "frame": {"duration": 0, "redraw": False},
                                "mode": "immediate",
                                "transition": {"duration": 0},
                            },
                        ],
                    },
                ],
                "bgcolor": "#21262d",
                "bordercolor": "#30363d",
                "font": {"color": "#f0f6fc"},
            }
        ],
        sliders=[
            {
                "active": 0,
                "steps": [
                    {
                        "method": "animate",
                        "args": [
                            [month],
                            {
                                "mode": "immediate",
                                "frame": {"duration": 400, "redraw": True},
                                "transition": {"duration": 300},
                            },
                        ],
                        "label": month,
                    }
                    for month in months
                ],
                "x": 0,
                "y": 0,
                "len": 1.0,
                "currentvalue": {
                    "prefix": "Month: ",
                    "font": {"color": "#f0f6fc", "size": 13},
                    "visible": True,
                    "xanchor": "center",
                },
                "bgcolor": "#21262d",
                "bordercolor": "#30363d",
                "tickcolor": "#30363d",
                "font": {"color": "#8b949e", "size": 10},
                "pad": {"t": 50, "b": 10},
            }
        ],
    )
    return fig
