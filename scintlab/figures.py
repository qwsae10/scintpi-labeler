"""Plotly figures for the app tabs. Each function returns a figure as a plain dict."""

from __future__ import annotations

from functools import lru_cache

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from scintlab import config, data

CH_COLORS = {1: "#2f6fed", 2: "#e1802f", 3: "#2e9b75"}
CH_DASH = {1: "solid", 2: "solid", 3: "dot"}
SHADE = "#f5b942"
GRID = "rgba(93,108,128,0.15)"
COMP_COLORS = ["#2f6fed", "#23a7a0", "#8a63d2", "#e17b3a", "#cf4d6f", "#5d8f3f", "#8d6e63", "#0086b3",
               "#aa6d00", "#667085", "#b5487d", "#3c7d9e"]


# Per trace; longer series are reduced to a min/max envelope. The 20 Hz tab asks again for the
# visible range at full rate once you zoom in, so this only has to cover a screen width or two.
MAX_POINTS = 8000


def envelope(t: pd.Series, y: pd.Series, max_points: int = MAX_POINTS):
    """Reduce a long series to the min and max of each of max_points/2 time bins, keeping deep fades visible."""
    n = len(y)
    if n <= max_points:
        return t, y
    nb = max_points // 2
    idx = np.arange(n) * nb // n
    v = y.to_numpy(dtype=float)
    df = pd.DataFrame({"b": idx, "v": v, "i": np.arange(n)}).dropna()
    lo = df.loc[df.groupby("b")["v"].idxmin(), "i"].to_numpy()
    hi = df.loc[df.groupby("b")["v"].idxmax(), "i"].to_numpy()
    keep = np.unique(np.concatenate([lo, hi]))
    return t.iloc[keep], y.iloc[keep]


class Missing(Exception):
    """No data for this view; the message is shown to the user."""


def _times(event: dict, settings: dict, pad: float | None = None):
    pad = float(settings.get("pad_minutes", 20) if pad is None else pad)
    start, end = pd.Timestamp(event["start_utc"]), pd.Timestamp(event["end_utc"])
    return start, end, start - pd.Timedelta(minutes=pad), end + pd.Timedelta(minutes=pad)


def _channels(df: pd.DataFrame, prefix: str) -> list[int]:
    return [i for i in (1, 2, 3) if f"{prefix}{i}" in df.columns and df[f"{prefix}{i}"].notna().any()]


def _signal_names(minute: pd.DataFrame) -> dict[int, str]:
    names = {}
    for i in (1, 2, 3):
        col = f"sig_{i}"
        if col in minute and minute[col].notna().any():
            names[i] = str(minute[col].dropna().mode().iloc[0]).replace("_", " ")
        else:
            names[i] = f"ch{i}"
    return names


# Values beyond these are filter-edge or leveling artefacts, never physical.
PHASE_LIMIT_RAD = 50.0
SIGMA_PHI_LIMIT_RAD = 10.0
TEC_LIMIT_TECU = 1000.0


def robust_range(values, lo_q=0.5, hi_q=99.5, pad=0.1, zero=False, symmetric=False, min_span=None):
    """Axis range from quantiles of the finite values, so a few outliers cannot squash the plot."""
    v = np.asarray(pd.to_numeric(pd.Series(values), errors="coerce"), dtype=float)
    v = v[np.isfinite(v)]
    if not len(v):
        return None
    if symmetric:
        m = float(np.percentile(np.abs(v), hi_q)) * (1 + pad)
        m = max(m, min_span or 0)
        return [-m, m]
    lo, hi = float(np.percentile(v, lo_q)), float(np.percentile(v, hi_q))
    if zero:
        lo = 0.0
    span = hi - lo
    if min_span and span < min_span:
        hi = lo + min_span
        span = min_span
    return [lo if zero else lo - pad * span, hi + pad * span]


def _union(ranges):
    rs = [r for r in ranges if r]
    return [min(r[0] for r in rs), max(r[1] for r in rs)] if rs else None


def _comparison(sec: pd.DataFrame, prn: str, mask: float, n: int) -> list[str]:
    """The n other satellites above the mask with the most seconds of L1 C/N0 in the window."""
    others = sec[sec["prn"].ne(prn) & sec["snr1"].notna() & sec["elev"].gt(mask)]
    return others.groupby("prn")["datetime"].nunique().sort_values(ascending=False).head(n).index.tolist()


def _repeats(rx: str, prn: str, t0: pd.Timestamp, t1: pd.Timestamp):
    """The day before and after: [(label, color, time shift or None, note)]."""
    out = []
    for days, color, label in ((-1, "#e1802f", "day before"), (1, "#2f6fed", "day after")):
        rep = data.geometric_repeat(rx, prn, t0, t1, days)
        if rep is None:
            out.append((label, color, None, f"{label}: no data"))
        elif rep[1] > 2.0:
            out.append((label, color, None, f"{label}: no repeat of this sky track (best match {rep[1]:.1f}° off)"))
        else:
            out.append((label, color, pd.Timedelta(seconds=rep[0]),
                        f"{label}: shifted {rep[0] / 3600:+.3f} h, track matches within {rep[1]:.1f}°"))
    return out


def repeat_found(event: dict, settings: dict) -> list[str]:
    """Which neighbouring days repeat this sky track: just the geometric search (cached, ~0.1 s a
    day), so the app can bold the Sidereal tab's name without building that tab's figure."""
    _, _, t0, t1 = _times(event, settings)
    return [label for label, _, dt, _ in _repeats(event["receiver"], event["prn"], t0, t1) if dt is not None]


def shared_ranges(event: dict, settings: dict) -> dict:
    """One y range per quantity for all time tabs of an event, so switching tabs keeps the scale:
    {"cn0": dB-Hz, "s4": S4, "elev": degrees}. Each is the union of the ranges the tabs would pick on
    their own from the event's day (Overview: this satellite's 1 s C/N0 on every channel; 20 Hz: its
    full-rate C/N0; Other satellites: the comparison satellites), so no tab cuts off more of a fade
    than it did by itself. The neighbouring days (Sidereal) are left out: finding them reads two more
    whole days of 1 s data, which made every tab of a new event wait for the sidereal search; their
    curves follow the same track at the same elevation and fall inside the range almost always."""
    return _shared_ranges(event["receiver"], event["prn"], str(event["start_utc"]), str(event["end_utc"]),
                          float(settings.get("pad_minutes", 20)), float(settings.get("elevation_mask_deg", 10)),
                          int(settings.get("comparison_satellites", 10)), float(settings.get("highrate_decimate_hz", 20)))


@lru_cache(maxsize=256)
def _shared_ranges(rx, prn, start_utc, end_utc, pad, mask, n, rate_hz):
    start, end, t0, t1 = _times({"start_utc": start_utc, "end_utc": end_utc}, {"pad_minutes": pad})
    thr = float(config.load()["candidates"]["s4_threshold"])
    cn0_q = {"lo_q": 0.1, "hi_q": 99.9, "min_span": 6}
    s4_q = {"hi_q": 100, "zero": True, "min_span": thr * 1.5}
    sec = data.window(rx, "second", t0, t1)
    mins = data.window(rx, "minute", t0.floor("min"), t1, prn)
    cn0, s4 = [], []
    tgt = sec[sec["prn"] == prn] if len(sec) else sec
    if _channels(tgt, "snr"):
        cn0.append(robust_range(pd.concat([tgt[f"snr{i}"] for i in _channels(tgt, "snr")]), lo_q=0.2, hi_q=99.8, min_span=6))
        comp = _comparison(sec, prn, mask, n)
        cn0.append(robust_range(sec.loc[sec["prn"].isin(comp), "snr1"], **cn0_q))
    hr = data.window(rx, "highrate", t0, t1, prn)
    step = max(1, int(round(20 / rate_hz)))
    cn0 += [robust_range(hr[f"snr{i}"].iloc[::step], **cn0_q) for i in _channels(hr, "snr")]
    if _channels(mins, "s4_"):
        s4.append(robust_range(pd.concat([mins[f"s4_{i}"] for i in _channels(mins, "s4_")]), **s4_q))
    return {"cn0": _union(cn0), "s4": _union(s4), "elev": [0, 92]}


def _tag(out: dict, fig, rows: dict) -> dict:
    """Name the quantity on each tagged row's y axis, layout.meta.yq = {"yaxis3": "cn0", ...}: the
    app keeps a y range set by hand per quantity, so it carries across tabs as the shared ones do."""
    yq = {fig.get_subplot(r, 1).yaxis.plotly_name: q for r, q in rows.items()}
    out["layout"].setdefault("meta", {})["yq"] = yq
    return out


def _yaxis_rows(fig, rows):
    """Map each y-axis name ('y', 'y2', ...) to its subplot row, secondary axes included."""
    out = {}
    for r in range(1, rows + 1):
        name = fig.get_subplot(r, 1).yaxis.plotly_name.replace("axis", "")
        out[name] = r
    for key in fig.layout:
        if key.startswith("yaxis"):
            ax = fig.layout[key]
            if getattr(ax, "overlaying", None) and ax.overlaying in out:
                out[key.replace("axis", "")] = out[ax.overlaying]
    return out


def _layout(fig, height, start, end, t0, t1, rows, title_rows=None):
    for r in range(1, rows + 1):
        fig.add_vrect(x0=start, x1=end, fillcolor=SHADE, opacity=0.16, line_width=0, row=r, col=1)
    fig.update_xaxes(range=[t0, t1], showgrid=True, gridcolor=GRID, matches="x")
    fig.update_yaxes(showgrid=True, gridcolor=GRID, zeroline=False)
    # No "Time (UTC)" axis title (the header gives the event in UTC) and slim top/bottom margins:
    # the app fits figures to the screen, and every pixel here is taken from the panels.
    fig.update_layout(
        height=height, margin={"l": 70, "r": 60, "t": 34, "b": 26}, paper_bgcolor="white", plot_bgcolor="white",
        font={"family": "Inter, system-ui, sans-serif", "size": 12}, hovermode="x unified", uirevision="keep",
    )
    # One legend per panel, right-aligned on the panel's title line.
    ymap = _yaxis_rows(fig, rows)
    for tr in fig.data:
        r = ymap.get(tr.yaxis or "y", 1)
        tr.legend = "legend" if r == 1 else f"legend{r}"
    for r in range(1, rows + 1):
        top = fig.get_subplot(r, 1).yaxis.domain[1]
        fig.update_layout(**{("legend" if r == 1 else f"legend{r}"): {
            "orientation": "h", "x": 1, "xanchor": "right", "y": top, "yanchor": "bottom",
            "font": {"size": 10}, "bgcolor": "rgba(255,255,255,0)", "itemsizing": "constant"}})
    for a in fig.layout.annotations:
        if a.xanchor == "center" and a.yanchor == "bottom":  # subplot titles from make_subplots
            a.font = {"size": 12, "color": "#344054"}
            a.x, a.xanchor = 0, "left"
    return fig.to_plotly_json()


# Time plots are SVG, not WebGL: during a pan or zoom the app moves the drawn SVG with a transform
# (as Plotly's own drag does) and redraws once the gesture pauses; WebGL canvases would stay behind.
def _line(fig, x, y, name, row, color, dash="solid", width=1.4, secondary=False, show=True, mode="lines",
          gl=False, unit=""):
    cls = go.Scattergl if gl else go.Scatter
    fig.add_trace(cls(x=x, y=y, mode=mode, name=name, showlegend=show, line={"color": color, "width": width,
                                                                               "dash": dash},
                      marker={"size": 4, "color": color},
                      hovertemplate=f"{name} %{{y:.3f}}{unit}<extra></extra>"),
                  row=row, col=1, secondary_y=secondary if secondary else None)


# --------------------------------------------------------------------------- overview

def overview(event: dict, settings: dict) -> dict:
    start, end, t0, t1 = _times(event, settings)
    rx, prn = event["receiver"], event["prn"]
    sec = data.window(rx, "second", t0, t1, prn)
    mins = data.window(rx, "minute", t0.floor("min"), t1, prn)
    if sec.empty and mins.empty:
        raise Missing("No data for this satellite in the window.")
    names = _signal_names(mins)
    mask = float(settings.get("elevation_mask_deg", 10))
    thr = float(config.load()["candidates"]["s4_threshold"])
    show_tau = bool(settings.get("show_tau", False)) and bool(_channels(mins, "tau1e_"))
    show_s4c = bool(settings.get("show_s4_corrected", False))
    has_tec = "tec_cph12" in sec and sec["tec_cph12"].abs().lt(TEC_LIMIT_TECU).any()
    has_sp = bool(_channels(mins, "sigma_phi_"))

    panels = [("cn0", f"C/N₀ · {rx} {prn} (1 s)", 0.22), ("geo", "Elevation and azimuth", 0.13),
              ("s4", "S4 (1 min)" + ("; dotted = receiver noise removed" if show_s4c else ""), 0.18)]
    if show_tau:
        panels.append(("tau", "τ, 1/e decorrelation time (1 min)", 0.15))
    if has_tec:
        panels.append(("tec", "Relative slant TEC (carrier phase)", 0.15))
    if has_sp:
        panels.append(("sp", "σφ, receiver clock removed (1 min; grey = quality flag)", 0.18))
    row = {k: i + 1 for i, (k, _, _) in enumerate(panels)}
    n = len(panels)
    fig = make_subplots(rows=n, cols=1, shared_xaxes=True, vertical_spacing=0.045,
                        row_heights=[h for _, _, h in panels],
                        specs=[[{"secondary_y": k == "geo"}] for k, _, _ in panels],
                        subplot_titles=[t for _, t, _ in panels])

    for i in _channels(sec, "snr"):
        _line(fig, sec["datetime"], sec[f"snr{i}"], f"C/N₀ {names[i]}", row["cn0"], CH_COLORS[i], unit=" dB-Hz")
    _line(fig, sec["datetime"], sec["elev"], "Elevation", row["geo"], "#d94a5a", width=1.8)
    _line(fig, sec["datetime"], sec["azim"], "Azimuth", row["geo"], "#7c5ce5", secondary=True)
    fig.add_hline(y=mask, line_dash="dot", line_color="#d94a5a", line_width=1, row=row["geo"], col=1)

    s4_all = []
    for i in _channels(mins, "s4_"):
        _line(fig, mins["datetime"], mins[f"s4_{i}"], f"S4 {names[i]}", row["s4"], CH_COLORS[i],
              mode="lines+markers", gl=False)
        s4_all.append(mins[f"s4_{i}"])
        if show_s4c and f"s4_corrected_{i}" in mins and mins[f"s4_corrected_{i}"].notna().any():
            _line(fig, mins["datetime"], mins[f"s4_corrected_{i}"], f"S4 corr. {names[i]}", row["s4"],
                  CH_COLORS[i], dash="dot", width=1.1, gl=False)
    fig.add_hline(y=thr, line_dash="dash", line_color="#c23b4a", line_width=1.2, row=row["s4"], col=1)
    shared = shared_ranges(event, settings)
    s4r = shared["s4"] or robust_range(pd.concat(s4_all) if s4_all else [], hi_q=100, zero=True, min_span=thr * 1.5)

    if show_tau:
        taus = []
        for i in _channels(mins, "tau1e_"):
            _line(fig, mins["datetime"], mins[f"tau1e_{i}"], f"τ {names[i]}", row["tau"], CH_COLORS[i],
                  mode="lines+markers", gl=False, unit=" s")
            taus.append(mins[f"tau1e_{i}"])
        fig.update_yaxes(title_text="s", range=robust_range(pd.concat(taus), hi_q=99, zero=True, min_span=0.5),
                         row=row["tau"], col=1)

    if has_tec:
        tec = sec["tec_cph12"].where(sec["tec_cph12"].abs() < TEC_LIMIT_TECU)
        tec = tec - np.nanpercentile(tec, 1)
        _line(fig, sec["datetime"], tec, "STEC", row["tec"], "#1d2939", unit=" TECU")
        fig.update_yaxes(title_text="TECU", range=robust_range(tec, lo_q=2, hi_q=98, pad=0.2, min_span=1.0),
                         row=row["tec"], col=1)

    if has_sp:
        good_vals = []
        for i in _channels(mins, "sigma_phi_"):
            sp = mins[f"sigma_phi_{i}"].where(mins[f"sigma_phi_{i}"] < SIGMA_PHI_LIMIT_RAD)
            good = mins[f"sigma_phi_quality_flag_{i}"].eq(0) if f"sigma_phi_quality_flag_{i}" in mins else True
            _line(fig, mins["datetime"], sp.where(good), f"σφ {names[i]}", row["sp"], CH_COLORS[i],
                  mode="lines+markers", gl=False, unit=" rad")
            good_vals.append(sp.where(good))
            bad = sp.where(~good)
            if bad.notna().any():
                fig.add_trace(go.Scatter(x=mins["datetime"], y=bad, mode="markers", name=f"σφ {names[i]} flagged",
                                         marker={"size": 5, "color": "#98a2b3", "symbol": "circle-open"},
                                         showlegend=False, hovertemplate="flagged σφ %{y:.3f}<extra></extra>"),
                              row=row["sp"], col=1)
        # Range from the good values only; flagged points above it are off the chart.
        fig.update_yaxes(title_text="rad", range=robust_range(pd.concat(good_vals), hi_q=100, zero=True,
                                                              min_span=0.2), row=row["sp"], col=1)

    fig.update_yaxes(title_text="dB-Hz", range=shared["cn0"], row=row["cn0"], col=1)
    fig.update_yaxes(title_text="Elev (°)", range=shared["elev"], row=row["geo"], col=1, secondary_y=False)
    fig.update_yaxes(title_text="Azim (°)", range=[0, 360], row=row["geo"], col=1, secondary_y=True, showgrid=False)
    fig.update_yaxes(title_text="S4", range=s4r, row=row["s4"], col=1)
    if event.get("rx_type") == "sc2":
        fig.add_annotation(text="ScintPi 2: integer L1 C/N₀ only (no phase, L2 or TEC)", xref="paper",
                           yref="paper", x=0.5, y=1.0, yshift=4, xanchor="center", yanchor="bottom",
                           showarrow=False, font={"color": "#b54708", "size": 11})
    heights = {"cn0": 230, "geo": 140, "s4": 190, "tau": 160, "tec": 160, "sp": 190}
    out = _layout(fig, sum(heights[k] for k, _, _ in panels) + 120, start, end, t0, t1, n)
    tags = {row["cn0"]: "cn0", row["geo"]: "elev", row["s4"]: "s4"}
    if has_tec:  # the app's T key finds the TEC panel by this tag
        tags[row["tec"]] = "tec"
    return _tag(out, fig, tags)


# --------------------------------------------------------------------------- high rate

def highrate(event: dict, settings: dict) -> dict:
    start, end, t0, t1 = _times(event, settings)
    rx, prn = event["receiver"], event["prn"]
    view = None
    if settings.get("t0") and settings.get("t1"):  # zoomed: reload only the visible range
        view = (pd.Timestamp(settings["t0"]), pd.Timestamp(settings["t1"]))
        view = tuple(v.tz_localize("UTC") if v.tzinfo is None else v for v in view)
    hr = data.window(rx, "highrate", *(view or (t0, t1)), prn)
    if hr.empty:
        raise Missing("No full-rate data stored for this window.")
    step = max(1, int(round(20 / float(settings.get("highrate_decimate_hz", 20)))))
    hr = hr.iloc[::step]
    reduced = len(hr) > MAX_POINTS
    mins = data.window(rx, "minute", t0.floor("min"), t1, prn)
    names = _signal_names(mins)
    snr_ch, ph_ch = _channels(hr, "snr"), _channels(hr, "ph")
    rows = len(snr_ch) + len(ph_ch)
    rate = "min/max envelope, zoom in for every sample" if reduced else "every sample"
    titles = [f"C/N₀ {names[i]} ({rate})" for i in snr_ch] + \
             [f"Detrended phase, receiver clock removed, {names[i]} (0.1 Hz high-pass; |φ| > 50 rad hidden)"
              for i in ph_ch]
    fig = make_subplots(rows=rows, cols=1, shared_xaxes=True, vertical_spacing=0.04, subplot_titles=titles)
    cn0 = shared_ranges(event, settings)["cn0"]
    r = 1
    for i in snr_ch:
        _line(fig, *envelope(hr["datetime"], hr[f"snr{i}"]), f"C/N₀ {names[i]}", r, CH_COLORS[i], width=0.8,
              unit=" dB-Hz")
        fig.update_yaxes(title_text="dB-Hz", range=cn0 or robust_range(hr[f"snr{i}"], lo_q=0.1, hi_q=99.9, min_span=6),
                         row=r, col=1)
        r += 1
    for i in ph_ch:
        # Filter edges after gaps produce huge values; hide them and scale to the rest.
        ph = hr[f"ph{i}"].where(hr[f"ph{i}"].abs() < PHASE_LIMIT_RAD)
        _line(fig, *envelope(hr["datetime"], ph), f"φ {names[i]}", r, CH_COLORS[i], width=0.8, unit=" rad")
        slip = hr.get(f"slip{i}")
        if slip is not None and slip.fillna(False).astype(bool).any():
            sl = slip.fillna(False).astype(bool) & ph.notna()
            fig.add_trace(go.Scatter(x=hr.loc[sl, "datetime"], y=ph[sl], mode="markers",
                                     name=f"cycle slip {names[i]}",
                                     marker={"color": "#d92d20", "size": 7, "symbol": "x"}), row=r, col=1)
        fig.update_yaxes(title_text="rad", range=robust_range(ph, hi_q=99.5, symmetric=True, pad=0.25,
                                                              min_span=0.3), row=r, col=1)
        r += 1
    out = _layout(fig, 230 * rows + 80, start, end, t0, t1, rows)
    lo, hi = view or (t0, t1)
    if view:
        out["layout"]["xaxis"]["range"] = [lo, hi]
    # For the app: the span this figure holds and whether it is an envelope, so it knows when a
    # zoom or pan needs the full-rate samples of the new range (UTC epoch ms).
    out["layout"]["meta"] = {"reduced": bool(reduced), "lo_ms": int(lo.value // 10**6), "hi_ms": int(hi.value // 10**6)}
    return _tag(out, fig, {k + 1: "cn0" for k in range(len(snr_ch))})


# --------------------------------------------------------------------------- other satellites

def satellites(event: dict, settings: dict) -> dict:
    start, end, t0, t1 = _times(event, settings)
    rx, prn = event["receiver"], event["prn"]
    sec = data.window(rx, "second", t0, t1)
    mins = data.window(rx, "minute", t0.floor("min"), t1)
    if sec.empty:
        raise Missing("No other satellites in the window.")
    mask = float(settings.get("elevation_mask_deg", 10))
    thr = float(config.load()["candidates"]["s4_threshold"])
    n = int(settings.get("comparison_satellites", 10))
    comp = _comparison(sec, prn, mask, n)
    fig = make_subplots(rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.06, row_heights=[0.42, 0.38, 0.2],
                        subplot_titles=(f"C/N₀ L1 of the {len(comp)} best-covered other satellites above {mask:g}° "
                                        f"(target in black)",
                                        "S4 L1 of every satellite above the elevation mask",
                                        f"Satellites with S4 L1 > {thr:g}"))
    for k, p in enumerate(comp):
        s = sec[sec["prn"] == p]
        _line(fig, s["datetime"], s["snr1"], p, 1, COMP_COLORS[k % len(COMP_COLORS)], width=1.0, show=True,
              unit=" dB-Hz")
    tgt = sec[sec["prn"] == prn]
    _line(fig, tgt["datetime"], tgt["snr1"], f"{prn} (target)", 1, "#101828", width=1.8, unit=" dB-Hz")
    m = mins[mins["elev"] > mask]
    if len(m) and "s4_1" in m:
        piv = m.pivot_table(index="prn", columns="datetime", values="s4_1", aggfunc="first")
        piv = piv.loc[sorted(piv.index, key=lambda p: (p != prn, p))]
        fig.add_trace(go.Heatmap(z=piv.to_numpy(), x=piv.columns, y=piv.index, zmin=0, zmax=0.6,
                                 colorscale="Viridis", colorbar={"title": "S4", "len": 0.35, "y": 0.45},
                                 hovertemplate="%{y} %{x|%H:%M} S4 %{z:.2f}<extra></extra>"), row=2, col=1)
        count = m.assign(hi=m["s4_1"] > thr).groupby("datetime")["hi"].sum()
        fig.add_trace(go.Bar(x=count.index, y=count.values, name="N sats S4>thr", marker_color="#667085",
                             showlegend=False), row=3, col=1)
    fig.update_yaxes(title_text="dB-Hz", range=shared_ranges(event, settings)["cn0"], row=1, col=1)
    fig.update_yaxes(title_text="", row=2, col=1, tickfont={"size": 9})
    fig.update_yaxes(title_text="count", row=3, col=1)
    return _tag(_layout(fig, 980, start, end, t0, t1, 3), fig, {1: "cn0"})


# --------------------------------------------------------------------------- sidereal repeat

def sidereal(event: dict, settings: dict) -> dict:
    start, end, t0, t1 = _times(event, settings)
    rx, prn = event["receiver"], event["prn"]
    sec = data.window(rx, "second", t0, t1, prn)
    mins = data.window(rx, "minute", t0.floor("min"), t1, prn)
    if sec.empty:
        raise Missing("No data for this satellite in the window.")
    fig = make_subplots(rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.06,
                        subplot_titles=("C/N₀ L1: this day and the same sky track on the neighbouring day(s)",
                                        "S4 L1", "Elevation"))
    _line(fig, sec["datetime"], sec["snr1"], "this day", 1, "#101828", width=1.6, unit=" dB-Hz")
    _line(fig, mins["datetime"], mins.get("s4_1"), "this day", 2, "#101828", mode="lines+markers", gl=False,
          show=False)
    _line(fig, sec["datetime"], sec["elev"], "this day", 3, "#101828", show=False)
    notes, found = [], []
    for label, color, dt, note in _repeats(rx, prn, t0, t1):
        notes.append(note)
        if dt is None:
            continue
        found.append(label)
        o = data.window(rx, "second", t0 + dt, t1 + dt, prn)
        om = data.window(rx, "minute", (t0 + dt).floor("min"), t1 + dt, prn)
        _line(fig, o["datetime"] - dt, o["snr1"], label, 1, color, width=1.1, unit=" dB-Hz")
        if "s4_1" in om:
            _line(fig, om["datetime"] - dt, om["s4_1"], label, 2, color, mode="lines+markers", gl=False, show=False)
        _line(fig, o["datetime"] - dt, o["elev"], label, 3, color, show=False)
    fig.add_annotation(text="<br>".join(notes), xref="paper", yref="paper", x=1, y=1.0, yshift=20,
                       xanchor="right", yanchor="bottom", showarrow=False, align="right",
                       font={"size": 11, "color": "#475467"})
    shared = shared_ranges(event, settings)
    fig.update_yaxes(title_text="dB-Hz", range=shared["cn0"], row=1, col=1)
    fig.update_yaxes(title_text="S4", range=shared["s4"], rangemode="tozero", row=2, col=1)
    fig.update_yaxes(title_text="Elev (°)", range=shared["elev"], row=3, col=1)
    out = _layout(fig, 840, start, end, t0, t1, 3)
    out["layout"]["margin"]["t"] = 64  # the two repeat notes (2 × ~14 px) sit above the legend (~20 px)
    out = _tag(out, fig, {1: "cn0", 2: "s4", 3: "elev"})
    out["layout"]["meta"]["repeat"] = found  # the app bolds the tab's name when a repeat was found
    return out


# --------------------------------------------------------------------------- skyplot

SKY_CHUNK = 9000  # points per sky-map trace: under regl-scatter2d's 1e4, so drawing keeps their order
SKY_INDICES = [("s4_1", "S4 L1", 0, 0.6, "Viridis"), ("sigma_phi_1", "σφ L1 (rad)", 0, 0.5, "Plasma"),
               ("tau1e_1", "τ L1 (s)", 0, 3, "Cividis_r"), ("snr1_mean", "C/N₀ L1 (dB-Hz)", 25, 50, "Greys_r")]


def skyplot(event: dict, settings: dict) -> dict:
    rx = event["receiver"]
    day = data.day_minutes(rx, event["date"])
    if day is None:
        raise Missing("No minute products for this day.")
    mask = float(settings.get("elevation_mask_deg", 10))
    day = day[day["elev"] > mask]
    hours = settings.get("skyplot_hours")
    start, end = pd.Timestamp(event["start_utc"]), pd.Timestamp(event["end_utc"])
    if hours:
        h = pd.Timedelta(hours=float(hours))
        day = day[(day["datetime"] >= start - h) & (day["datetime"] < end + h)]
    fig = make_subplots(rows=2, cols=2, specs=[[{"type": "polar"}] * 2] * 2, horizontal_spacing=0.12,
                        vertical_spacing=0.12, subplot_titles=[s[1] for s in SKY_INDICES])
    for a in fig.layout.annotations:
        a.yshift = 22
    trk = day[(day["prn"] == event["prn"]) & (day["datetime"] >= start) & (day["datetime"] < end)]
    for k, (col, title, lo, hi, cmap) in enumerate(SKY_INDICES):
        r, c = k // 2 + 1, k % 2 + 1
        polar = "polar" if k == 0 else f"polar{k + 1}"
        if col not in day or day[col].isna().all():
            continue
        if col == "sigma_phi_1" and "sigma_phi_quality_flag_1" in day:
            d = day[day["sigma_phi_quality_flag_1"].eq(0)]
        else:
            d = day
        # Sorted so the highest values are drawn last, on top. A day is ~30k satellite-minutes per map,
        # and plotly's polar WebGL trace leaves regl-scatter2d's default snap (1e4) in place: above
        # 10k points it draws them in the order of a spatial index, not of the data, and the sort is
        # lost. So the sorted points go in consecutive traces of at most SKY_CHUNK, which keep their
        # order inside, and traces are drawn in turn.
        d = d.sort_values(col, na_position="first")
        # Rounded to what a 4 px dot can show (as float64: a rounded float32 still prints as
        # 1.1299999952316284), the payload is much smaller.
        rr, th = (90 - d["elev"].astype(float)).round(1), d["azim"].astype(float).round(1)
        val, txt = d[col].astype(float).round(3), d["prn"] + " " + d["datetime"].dt.strftime("%H:%M")
        for i0 in range(0, max(len(d), 1), SKY_CHUNK):
            sl = slice(i0, i0 + SKY_CHUNK)
            marker = {"size": 4, "color": val.iloc[sl], "cmin": lo, "cmax": hi, "colorscale": cmap}
            if i0 == 0:
                marker["colorbar"] = {"title": "", "len": 0.38, "x": 0.44 + 0.56 * (c - 1),
                                      "y": 0.79 - 0.58 * (r - 1), "thickness": 10}
            else:
                marker["showscale"] = False
            fig.add_trace(go.Scatterpolargl(
                r=rr.iloc[sl], theta=th.iloc[sl], mode="markers", marker=marker, text=txt.iloc[sl], showlegend=False,
                hovertemplate="%{text}<br>" + title + " %{marker.color:.2f}<extra></extra>"), row=r, col=c)
        fig.add_trace(go.Scatterpolargl(r=90 - trk["elev"], theta=trk["azim"], mode="lines+markers",
                                        line={"color": "#d92d20", "width": 4},
                                        marker={"size": 7, "color": "#d92d20", "line": {"color": "white", "width": 1}},
                                        name=f"{event['prn']} event", showlegend=k == 0,
                                        hoverinfo="skip"), row=r, col=c)
        fig.update_layout(**{polar: {"radialaxis": {"range": [0, 90 - min(mask, 0)], "tickvals": [0, 30, 60, 80],
                                                     "ticktext": ["90°", "60°", "30°", "10°"], "showline": False},
                                     "angularaxis": {"rotation": 90, "direction": "clockwise",
                                                     "tickvals": [0, 90, 180, 270],
                                                     "ticktext": ["N", "E", "S", "W"]}}})
    span = f"±{hours} h of the event" if hours else "whole UTC day"
    fig.update_layout(height=900, margin={"l": 30, "r": 30, "t": 70, "b": 30}, paper_bgcolor="white",
                      title={"text": f"{rx} {event['date']} · every satellite-minute above {mask:g}° ({span}); "
                                     f"red = event track", "font": {"size": 13}, "x": 0},
                      legend={"x": 0, "y": -0.02, "orientation": "h"}, uirevision="keep")
    return fig.to_plotly_json()


# --------------------------------------------------------------------------- network

def network(event: dict, settings: dict) -> dict:
    start, end = pd.Timestamp(event["start_utc"]), pd.Timestamp(event["end_utc"])
    t0, t1 = start - pd.Timedelta(hours=3), end + pd.Timedelta(hours=3)
    mask = float(settings.get("elevation_mask_deg", 10))
    others = data.receivers_on(event["date"])
    if len(others) < 2:
        raise Missing("No other receiver was processed for this day.")
    rec = __import__("pandas").read_csv(config.data_root() / "inventory" / "receivers.csv").set_index("receiver")
    lat, lon = event.get("latitude"), event.get("longitude")

    def dist(r):
        if r not in rec.index or lat is None:
            return 1e9
        return float(np.hypot(rec.loc[r, "latitude"] - lat, (rec.loc[r, "longitude"] - lon)
                              * np.cos(np.radians(lat))) * 111.2)
    others = sorted(others, key=dist)[:12]
    fig = make_subplots(rows=len(others), cols=1, shared_xaxes=True, vertical_spacing=0.012,
                        subplot_titles=[f"{r} ({dist(r):.0f} km)" for r in others])
    for k, r in enumerate(others, start=1):
        m = data.window(r, "minute", t0.floor("min"), t1)
        if m.empty or "s4_1" not in m:
            continue
        m = m[m["elev"] > mask]
        mx = m.groupby("datetime")["s4_1"].max()
        color = "#d92d20" if r == event["receiver"] else "#475467"
        _line(fig, mx.index, mx.values, r, k, color, show=False, gl=False)
        fig.update_yaxes(range=[0, 1], row=k, col=1, tickfont={"size": 9})
    fig.update_layout(title={"text": f"Highest S4 L1 among satellites above {mask:g}°, nearest receivers "
                                     f"(±3 h)", "font": {"size": 13}, "x": 0})
    out = _layout(fig, 110 * len(others) + 120, start, end, t0, t1, len(others))
    out["layout"]["margin"]["t"] = 70
    return out


# --------------------------------------------------------------------------- indices

def indices(event: dict, settings: dict) -> dict:
    kp = data.kp_table()
    if kp is None:
        raise Missing("Kp file not found; run scintlab fetch-indices.")
    d = pd.Timestamp(event["date"])
    days = [(d + pd.Timedelta(days=k)).strftime("%Y-%m-%d") for k in (-2, -1, 0, 1)]
    t, v = [], []
    for day in days:
        if day in kp.index:
            for i, val in enumerate(kp.loc[day, "kp3h"]):
                t.append(pd.Timestamp(day) + pd.Timedelta(hours=3 * i + 1.5))
                v.append(val)
    colors = ["#12b76a" if x < 4 else "#f79009" if x < 6 else "#d92d20" for x in v]
    fig = go.Figure(go.Bar(x=t, y=v, marker_color=colors, width=3 * 3600 * 1000 * 0.9,
                           hovertemplate="Kp %{y:.2f}<extra></extra>"))
    start = pd.Timestamp(event["start_utc"]).tz_localize(None)
    fig.add_vline(x=start, line_color="#101828", line_width=2)
    f107 = kp["f107"].get(event["date"], np.nan)
    fig.update_layout(height=360, margin={"l": 60, "r": 30, "t": 60, "b": 40}, paper_bgcolor="white",
                      plot_bgcolor="white", yaxis={"range": [0, 9], "title": "Kp", "gridcolor": GRID},
                      title={"text": f"Kp, two days before to one day after (line = event start). "
                                     f"F10.7 on the day: {f107:.0f} sfu", "font": {"size": 13}, "x": 0})
    return fig.to_plotly_json()


TABS = {"overview": overview, "highrate": highrate, "satellites": satellites, "sidereal": sidereal,
        "skyplot": skyplot, "network": network, "indices": indices}
TAB_TITLES = {"overview": "Overview", "highrate": "20 Hz", "satellites": "Other satellites",
              "sidereal": "Sidereal repeat", "skyplot": "Sky maps", "network": "Network", "indices": "Kp / F10.7"}
