#!/usr/bin/env python3

"""
Read BIN files and plot SURFTRAK performance using CTUN, RFND, MODE, and PARM data.

Plots:
1. Vertical profile: Sub altitude (CTUN.Alt), target altitude (CTUN.DAlt), terrain altitude (CTUN.TAlt),
   and SURFTRAK_DEPTH ceiling, with mode shading and surface-constrained regions highlighted.
2. Rangefinder (AGL) vs Target: Healthy sonar reading (CTUN.SAlt), controller AGL estimate (EstAGL),
   and SURFTRAK target (CTUN.DSAlt).
3. AGL Tracking Error: Raw error (SAlt - DSAlt) and estimated AGL error (EstAGL - DSAlt).
4. Vertical Control: Climb rate (CRt, DCRt) and throttle output (ThO).

Note on EstAGL (backing out h_est across filter types):
ArduSub logs terrain altitude as CTUN.TAlt = CTUN.Alt - h_est, where h_est is the controller's active
AGL estimate. Subtracting EstAGL = CTUN.Alt - CTUN.TAlt recovers h_est uniformly across firmware and
filter configurations without needing filter-specific messages:
- ArduSub 4.5 / 4.7 / 4.8 SURFTRAK_FILT=0: recovers the 0.25 Hz low-pass-filtered sonar range (alt_filt).
- ArduSub 4.8 SURFTRAK_FILT=1: recovers the IMU-aided, tilt-corrected AGL Kalman filter estimate (SAKF.HAgl).
Comparing Raw Error (SAlt - DSAlt) against Est Error (EstAGL - DSAlt) separates sonar/estimator effects
(noise, glitches, filter lag, tilt bias) from inner-loop depth tracking error.
"""

import argparse
import os

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from ardusub_log_tools import util
from ardusub_log_tools.segment_reader import add_segment_args, choose_reader_list
from ardusub_log_tools.table_types import MODE_NAMES

WANTED_TYPES = ["CTUN", "RFND", "MODE", "PARM", "EV", "MSG", "RCIN", "ATT"]

SURFTRAK_MODE = 21
DEPTH_HOLD_MODES = {2, 3, 4, 7, 9, 16, 21}  # ALT_HOLD, AUTO, GUIDED, CIRCLE, SURFACE, POS_HOLD, SURFTRAK
DEFAULT_SURFTRAK_DEPTH_CM = -50.0
DEFAULT_RNGFND_SQ_MIN = 90.0
CLAMP_MARGIN_M = 0.02

RELEVANT_PARAMS = {
    "SURFTRAK_DEPTH",
    "SURFACE_DEPTH",
    "SURFTRAK_FILT",
    "RNGFND_SQ_MIN",
    "RNGFND1_MIN",
    "RNGFND1_MAX",
    "RNGFND1_MIN_CM",
    "RNGFND1_MAX_CM",
}

EVENT_NAMES = {
    10: "ARMED",
    11: "DISARMED",
    163: "SURFACED",
    164: "NOT_SURFACED",
    165: "BOTTOMED",
    166: "NOT_BOTTOMED",
}

MODE_COLORS = {
    "SURFTRAK": "orange",
    "GUIDED": "green",
    "ALT_HOLD": "blue",
    "STABILIZE": "cyan",
    "MANUAL": "gray",
    "AUTO": "magenta",
    "POS_HOLD": "purple",
    "SURFACE": "teal",
}


def get_mode_name(mode_num):
    if pd.isna(mode_num):
        return "UNKNOWN"
    return MODE_NAMES.get(int(mode_num), f"Unknown({int(mode_num)})")


def load_data(reader):
    data = {
        "CTUN": [],
        "RFND": [],
        "MODE": [],
        "PARM": [],
        "EV": [],
        "MSG": [],
        "RCIN": [],
        "ATT": [],
    }

    for msg in reader:
        mtype = msg.get_type()
        if mtype not in data:
            continue

        d = msg.to_dict()
        if mtype == "PARM":
            if d.get("Name") not in RELEVANT_PARAMS:
                continue
            data["PARM"].append({"TimeUS": d.get("TimeUS", 0), "Name": d["Name"], "Value": d["Value"]})
        elif mtype == "RFND":
            # Filter to downward-facing rangefinder (Orient == 25) or instance 0 if Orient unavailable
            orient = d.get("Orient")
            if orient is not None and orient != 25:
                continue
            if orient is None and d.get("Instance", 0) != 0:
                continue
            data["RFND"].append(
                {
                    "TimeUS": d["TimeUS"],
                    "Instance": d.get("Instance", 0),
                    "Dist": d.get("Dist", np.nan),
                    "Stat": d.get("Stat", -1),
                    "Quality": d.get("Quality", -1),
                }
            )
        elif mtype == "MODE":
            mode_num = d.get("ModeNum", d.get("Mode", -9))
            data["MODE"].append({"TimeUS": d["TimeUS"], "Mode": mode_num})
        elif mtype == "EV":
            ev_id = d.get("Id")
            if ev_id in EVENT_NAMES:
                data["EV"].append({"TimeUS": d["TimeUS"], "Id": ev_id})
        elif mtype == "MSG":
            text = d.get("Message", "")
            if (
                text.startswith("ArduSub")
                or "Arming motors" in text
                or "Disarming motors" in text
                or "rangefinder target" in text
                or "descend below" in text
            ):
                data["MSG"].append({"TimeUS": d["TimeUS"], "Message": text})
        elif mtype == "RCIN":
            data["RCIN"].append(
                {
                    "TimeUS": d["TimeUS"],
                    "C3": d.get("C3", np.nan),
                    "C5": d.get("C5", np.nan),
                    "C6": d.get("C6", np.nan),
                }
            )
        elif mtype == "ATT":
            data["ATT"].append(
                {
                    "TimeUS": d["TimeUS"],
                    "Roll": d.get("Roll", np.nan),
                    "Pitch": d.get("Pitch", np.nan),
                }
            )
        else:
            data[mtype].append(d)

    dfs = {}
    for k, v in data.items():
        dfs[k] = pd.DataFrame(v) if v else pd.DataFrame()

    return dfs


def _extract_param_series(df_parm, name):
    if df_parm.empty:
        return pd.DataFrame(columns=["TimeUS", "Value"])
    sub = df_parm[df_parm["Name"] == name][["TimeUS", "Value"]].copy()
    if sub.empty:
        return sub
    return sub.sort_values("TimeUS").drop_duplicates(subset=["TimeUS"], keep="last")


def _extract_arm_events(dfs):
    events = []
    if not dfs["EV"].empty:
        for _, row in dfs["EV"].iterrows():
            if row["Id"] == 10:
                events.append((row["TimeUS"], True))
            elif row["Id"] == 11:
                events.append((row["TimeUS"], False))
    if not dfs["MSG"].empty:
        for _, row in dfs["MSG"].iterrows():
            msg = str(row["Message"])
            if "Arming motors" in msg:
                events.append((row["TimeUS"], True))
            elif "Disarming motors" in msg:
                events.append((row["TimeUS"], False))
    if not events:
        return pd.DataFrame(columns=["TimeUS", "Armed"])
    df_arm = pd.DataFrame(events, columns=["TimeUS", "Armed"])
    return df_arm.sort_values("TimeUS").drop_duplicates(subset=["TimeUS"], keep="last")


def build_dataframe(dfs):
    """
    Merge CTUN with MODE, RFND, PARM, RCIN, ATT, and arming state into a single analysis DataFrame.
    Returns (merged_df, meta_dict).
    """
    meta = {
        "firmware": None,
        "surftrak_depth_m": DEFAULT_SURFTRAK_DEPTH_CM * 0.01,
        "surftrak_depth_from_log": False,
        "surface_depth_m": None,
        "surftrak_filt": None,
        "rngfnd_sq_min": DEFAULT_RNGFND_SQ_MIN,
        "t0": 0,
        "events": [],
    }

    if dfs["CTUN"].empty:
        return pd.DataFrame(), meta

    # Firmware version from MSG
    if not dfs["MSG"].empty:
        fw_msgs = dfs["MSG"][dfs["MSG"]["Message"].str.startswith("ArduSub", na=False)]
        if not fw_msgs.empty:
            meta["firmware"] = str(fw_msgs["Message"].iloc[0])

    # Master time base: CTUN
    ctun_cols = ["TimeUS", "ThI", "ThO", "ThH", "DAlt", "Alt", "BAlt", "DSAlt", "SAlt", "TAlt", "DCRt", "CRt"]
    present_cols = [c for c in ctun_cols if c in dfs["CTUN"].columns]
    df = dfs["CTUN"][present_cols].copy()
    df.sort_values("TimeUS", inplace=True)
    df.reset_index(drop=True, inplace=True)

    t0 = df["TimeUS"].iloc[0]
    meta["t0"] = t0
    df["TimeS"] = (df["TimeUS"] - t0) / 1e6

    # Merge MODE (backward fill edge samples before first MODE record)
    if not dfs["MODE"].empty:
        df_mode = dfs["MODE"][["TimeUS", "Mode"]].sort_values("TimeUS").drop_duplicates(subset=["TimeUS"], keep="last")
        df = pd.merge_asof(df, df_mode, on="TimeUS", direction="backward")
        df["Mode"] = df["Mode"].bfill()
    else:
        # Fallback if MODE was clipped by a segment: infer SURFTRAK where DSAlt > 0
        df["Mode"] = np.where(df["DSAlt"] > 0, SURFTRAK_MODE, -9)

    df["ModeName"] = df["Mode"].map(get_mode_name)

    # Merge PARM: SURFTRAK_DEPTH (cm -> m)
    st_depth_df = _extract_param_series(dfs["PARM"], "SURFTRAK_DEPTH")
    if not st_depth_df.empty:
        meta["surftrak_depth_from_log"] = True
        meta["surftrak_depth_m"] = float(st_depth_df["Value"].iloc[-1]) * 0.01
        st_depth_df = st_depth_df.rename(columns={"Value": "SurftrakDepthCm"})
        df = pd.merge_asof(df, st_depth_df, on="TimeUS", direction="backward")
        df["SurftrakDepthCm"] = df["SurftrakDepthCm"].bfill()
        df["SurftrakDepthM"] = df["SurftrakDepthCm"] * 0.01
        df.drop(columns=["SurftrakDepthCm"], inplace=True)
    else:
        df["SurftrakDepthM"] = DEFAULT_SURFTRAK_DEPTH_CM * 0.01

    # SURFACE_DEPTH (cm -> m)
    surf_depth_df = _extract_param_series(dfs["PARM"], "SURFACE_DEPTH")
    if not surf_depth_df.empty:
        meta["surface_depth_m"] = float(surf_depth_df["Value"].iloc[-1]) * 0.01

    # SURFTRAK_FILT (ArduSub 4.8+)
    filt_df = _extract_param_series(dfs["PARM"], "SURFTRAK_FILT")
    if not filt_df.empty:
        vals = sorted(filt_df["Value"].unique().tolist())
        meta["surftrak_filt"] = [int(v) for v in vals]

    # RNGFND_SQ_MIN
    sq_df = _extract_param_series(dfs["PARM"], "RNGFND_SQ_MIN")
    if not sq_df.empty:
        meta["rngfnd_sq_min"] = float(sq_df["Value"].iloc[-1])
        sq_df = sq_df.rename(columns={"Value": "RngfndSqMin"})
        df = pd.merge_asof(df, sq_df, on="TimeUS", direction="backward")
        df["RngfndSqMin"] = df["RngfndSqMin"].bfill()
    else:
        df["RngfndSqMin"] = DEFAULT_RNGFND_SQ_MIN

    # Merge RFND for sonar health / signal quality
    if not dfs["RFND"].empty:
        df_rfnd = dfs["RFND"][["TimeUS", "Dist", "Stat", "Quality"]].sort_values("TimeUS")
        df = pd.merge_asof(df, df_rfnd, on="TimeUS", direction="nearest", tolerance=200000)
        quality_ok = (df["Quality"] < 0) | (df["Quality"] >= df["RngfndSqMin"])
        df["RFHealthy"] = (df["Stat"] == 4) & quality_ok & (df["SAlt"] > 0)
    else:
        df["Dist"] = np.nan
        df["Stat"] = np.nan
        df["Quality"] = np.nan
        df["RFHealthy"] = df["SAlt"] > 0

    df.drop(columns=["RngfndSqMin"], inplace=True)

    # Merge Armed state
    df_arm = _extract_arm_events(dfs)
    if not df_arm.empty:
        df = pd.merge_asof(df, df_arm, on="TimeUS", direction="backward")
        # If no event before first sample, assume armed if first event is disarm, else disarmed
        first_armed = bool(df_arm["Armed"].iloc[0])
        df["Armed"] = df["Armed"].fillna(not first_armed).astype(bool)
    else:
        df["Armed"] = True

    # Merge optional RCIN & ATT
    if not dfs["RCIN"].empty:
        df_rc = dfs["RCIN"][["TimeUS", "C3", "C5", "C6"]].sort_values("TimeUS")
        df = pd.merge_asof(df, df_rc, on="TimeUS", direction="nearest", tolerance=200000)
    if not dfs["ATT"].empty:
        df_att = dfs["ATT"][["TimeUS", "Roll", "Pitch"]].sort_values("TimeUS")
        df = pd.merge_asof(df, df_att, on="TimeUS", direction="nearest", tolerance=200000)

    # Derived clean signals
    df["SAltHealthy"] = np.where(df["RFHealthy"], df["SAlt"], np.nan)
    df["TAltClean"] = np.where(df["TAlt"] != 0.0, df["TAlt"], np.nan)

    est_agl = df["Alt"] - df["TAltClean"]
    df["EstAGL"] = np.where(est_agl > 0, est_agl, np.nan)

    df["DSAltClean"] = np.where((df["Mode"] == SURFTRAK_MODE) & (df["DSAlt"] > 0), df["DSAlt"], np.nan)
    df["DAltActive"] = np.where(df["Mode"].isin(DEPTH_HOLD_MODES), df["DAlt"], np.nan)

    df["RawErr"] = df["SAltHealthy"] - df["DSAltClean"]
    df["EstErr"] = df["EstAGL"] - df["DSAltClean"]
    df["AltErr"] = df["Alt"] - df["DAltActive"]

    if "CRt" in df.columns:
        df["CRtMs"] = df["CRt"] / 100.0
    if "DCRt" in df.columns:
        df["DCRtMs"] = df["DCRt"] / 100.0

    # Identify when SURFTRAK is constrained by SURFTRAK_DEPTH:
    # 1. Above SURFTRAK_DEPTH in SURFTRAK mode (cannot lock target or pushed against ceiling)
    # 2. Active SURFTRAK target where desired altitude (DAlt) is clamped at SURFTRAK_DEPTH
    in_st_armed = (df["Mode"] == SURFTRAK_MODE) & df["Armed"]
    above_depth = df["Alt"] >= df["SurftrakDepthM"]
    dalt_clamped = df["DSAltClean"].notna() & (df["DAlt"] >= df["SurftrakDepthM"] - CLAMP_MARGIN_M)
    df["Constrained"] = in_st_armed & (above_depth | dalt_clamped)

    # Boundary events (SURFACED, BOTTOMED) with relative timestamps
    if not dfs["EV"].empty:
        for _, row in dfs["EV"].iterrows():
            ev_id = int(row["Id"])
            if ev_id in (163, 165):
                meta["events"].append(((row["TimeUS"] - t0) / 1e6, EVENT_NAMES[ev_id]))

    return df, meta


def _estimate_duration_s(df_sub, median_dt):
    if df_sub.empty:
        return 0.0
    return len(df_sub) * median_dt


def summarize_surftrak(df, meta, reader_name=None):
    """
    Compute and print a concise SURFTRAK performance summary.
    """
    prefix = f"[{reader_name}] " if reader_name else ""
    stats = {}

    if df.empty:
        print(f"{prefix}No CTUN data found.")
        return stats

    dt_series = df["TimeS"].diff().dropna()
    median_dt = float(dt_series.median()) if not dt_series.empty else 0.1
    total_dur = float(df["TimeS"].iloc[-1] - df["TimeS"].iloc[0])

    depth_src = "" if meta["surftrak_depth_from_log"] else " (default)"
    header_parts = [f"duration={total_dur:.1f}s", f"SURFTRAK_DEPTH={meta['surftrak_depth_m']:.2f}m{depth_src}"]
    if meta["firmware"]:
        header_parts.insert(0, meta["firmware"])
    if meta["surftrak_filt"] is not None:
        filt_str = ",".join(str(v) for v in meta["surftrak_filt"])
        header_parts.append(f"SURFTRAK_FILT={filt_str}")
    print(f"{prefix}" + " | ".join(header_parts))

    st_all = df[(df["Mode"] == SURFTRAK_MODE) & df["Armed"]]
    if st_all.empty:
        print(f"{prefix}No armed SURFTRAK mode samples found.")
        stats["surftrak_duration_s"] = 0.0
        return stats

    st_dur = _estimate_duration_s(st_all, median_dt)
    st_active = st_all[st_all["DSAltClean"].notna()]
    active_dur = _estimate_duration_s(st_active, median_dt)
    constrained = st_all[st_all["Constrained"]]
    constrained_dur = _estimate_duration_s(constrained, median_dt)
    constrained_pct = 100.0 * len(constrained) / len(st_all)

    above_no_target = st_all[st_all["DSAltClean"].isna() & (st_all["Alt"] >= st_all["SurftrakDepthM"])]
    clamped_active = st_active[st_active["Constrained"]]

    stats["surftrak_duration_s"] = st_dur
    stats["active_duration_s"] = active_dur
    stats["constrained_duration_s"] = constrained_dur
    stats["constrained_pct"] = constrained_pct

    print(
        f"{prefix}SURFTRAK: {st_dur:.1f}s total, {active_dur:.1f}s with active target, "
        f"{constrained_dur:.1f}s ({constrained_pct:.1f}%) constrained by SURFTRAK_DEPTH"
    )
    if not above_no_target.empty or not clamped_active.empty:
        above_dur = _estimate_duration_s(above_no_target, median_dt)
        clamp_dur = _estimate_duration_s(clamped_active, median_dt)
        print(
            f"{prefix}  Surface constraint breakdown: "
            f"{above_dur:.1f}s above SURFTRAK_DEPTH (no target), {clamp_dur:.1f}s ceiling-clamped while tracking"
        )

    unclamped = st_active[~st_active["Constrained"]]
    eval_df = unclamped if not unclamped.empty else st_active
    regime_label = "unclamped active" if not unclamped.empty else "active (all constrained)"

    if not eval_df.empty:
        raw_err = eval_df["RawErr"].dropna()
        est_err = eval_df["EstErr"].dropna()
        alt_err = eval_df["AltErr"].dropna()

        if not raw_err.empty:
            rmse_raw = float(np.sqrt(np.mean(raw_err**2)))
            bias_raw = float(np.mean(raw_err))
            p95_raw = float(np.percentile(np.abs(raw_err), 95))
            max_raw = float(np.max(np.abs(raw_err)))
            stats["rmse_raw_m"] = rmse_raw
            stats["bias_raw_m"] = bias_raw
            stats["p95_raw_m"] = p95_raw
            stats["max_raw_m"] = max_raw
            print(
                f"{prefix}  Raw AGL error ({regime_label}): "
                f"RMSE={rmse_raw:.3f}m, bias={bias_raw:+.3f}m, P95={p95_raw:.3f}m, max={max_raw:.3f}m"
            )

        if not est_err.empty:
            rmse_est = float(np.sqrt(np.mean(est_err**2)))
            stats["rmse_est_m"] = rmse_est
            ctrl_str = ""
            if not alt_err.empty:
                rmse_ctrl = float(np.sqrt(np.mean(alt_err**2)))
                stats["rmse_ctrl_m"] = rmse_ctrl
                ctrl_str = f", depth ctrl RMSE={rmse_ctrl:.3f}m"
            print(f"{prefix}  Est AGL error ({regime_label}): RMSE={rmse_est:.3f}m{ctrl_str}")

        # Report full active RMSE as well if there was ceiling clamping
        if not unclamped.empty and not clamped_active.empty:
            full_raw = st_active["RawErr"].dropna()
            if not full_raw.empty:
                rmse_full = float(np.sqrt(np.mean(full_raw**2)))
                stats["rmse_raw_full_m"] = rmse_full
                print(f"{prefix}  Raw AGL error (full active incl. clamped): RMSE={rmse_full:.3f}m")

    # Sensor health & min clearance across all armed SURFTRAK
    healthy_salt = st_all["SAltHealthy"].dropna()
    unhealthy_cnt = int((~st_all["RFHealthy"]).sum())
    unhealthy_pct = 100.0 * unhealthy_cnt / len(st_all)
    stats["unhealthy_rf_samples"] = unhealthy_cnt
    min_str = f"min healthy AGL={healthy_salt.min():.2f}m, " if not healthy_salt.empty else ""
    print(f"{prefix}  Sonar in SURFTRAK: {min_str}unhealthy={unhealthy_cnt}/{len(st_all)} ({unhealthy_pct:.1f}%)")

    # Boundary events during SURFTRAK
    t_st_min, t_st_max = float(st_all["TimeS"].iloc[0]), float(st_all["TimeS"].iloc[-1])
    st_events = [(t, name) for t, name in meta["events"] if t_st_min <= t <= t_st_max]
    if st_events:
        ev_summary = ", ".join(f"{name}@{t:.1f}s" for t, name in st_events)
        print(f"{prefix}  Boundary events during SURFTRAK: {ev_summary}")

    return stats


def _find_true_spans(time_s, mask):
    """Return list of (t_start, t_end) spans where boolean mask is True."""
    spans = []
    if len(time_s) == 0:
        return spans
    arr = np.asarray(mask, dtype=bool)
    times = np.asarray(time_s, dtype=float)
    in_span = False
    start_t = 0.0
    for i, val in enumerate(arr):
        if val and not in_span:
            start_t = times[i]
            in_span = True
        elif not val and in_span:
            spans.append((start_t, times[i - 1]))
            in_span = False
    if in_span:
        spans.append((start_t, times[-1]))
    return spans


def _shade_modes(ax, df):
    """Shade mode regions lightly in the background and label spans along the top."""
    mode_changes = df["Mode"].diff().ne(0).cumsum()
    total_span = max(float(df["TimeS"].iloc[-1] - df["TimeS"].iloc[0]), 1e-6)
    seen_labels = set()

    for _, group in df.groupby(mode_changes):
        t0 = float(group["TimeS"].iloc[0])
        t1 = float(group["TimeS"].iloc[-1])
        mode_name = get_mode_name(group["Mode"].iloc[0])
        color = MODE_COLORS.get(mode_name, "lightgray")
        ax.axvspan(t0, t1, color=color, alpha=0.08, zorder=0)

        # Annotate mode name along top if span is wide enough to read cleanly
        if (t1 - t0) / total_span >= 0.04:
            mid = 0.5 * (t0 + t1)
            ax.text(
                mid,
                0.98,
                mode_name,
                transform=ax.get_xaxis_transform(),
                ha="center",
                va="top",
                fontsize=8,
                color=color if color != "cyan" else "darkcyan",
                fontweight="bold",
                alpha=0.85,
            )
            seen_labels.add(mode_name)


def _shade_constrained(ax, spans, add_label=False):
    for i, (t0, t1) in enumerate(spans):
        label = "Constrained by SURFTRAK_DEPTH" if (add_label and i == 0) else None
        ax.axvspan(t0, t1, color="red", alpha=0.14, zorder=1, label=label)


def plot_surftrak(dfs, pdf_outfile, csv_outfile, show_plot, reader_name=None, surftrak_only=False):
    df, meta = build_dataframe(dfs)
    if df.empty:
        print(
            f"[{reader_name}] No CTUN data found. Cannot plot." if reader_name else "No CTUN data found. Cannot plot."
        )
        return {}

    stats = summarize_surftrak(df, meta, reader_name=reader_name)

    plot_df = df
    if surftrak_only:
        st_df = df[df["Mode"] == SURFTRAK_MODE]
        if not st_df.empty:
            plot_df = st_df.reset_index(drop=True)
        else:
            prefix = f"[{reader_name}] " if reader_name else ""
            print(f"{prefix}No SURFTRAK samples found; plotting full log instead.")

    if csv_outfile:
        plot_df.to_csv(csv_outfile, index=False)
        print(f"CSV saved to {csv_outfile}")

    if not (pdf_outfile or show_plot):
        return stats

    constrained_spans = _find_true_spans(plot_df["TimeS"], plot_df["Constrained"])

    fig, axes = plt.subplots(4, 1, figsize=(12, 12), sharex=True)

    # Title banner
    title_parts = [os.path.basename(reader_name) if reader_name else "SURFTRAK"]
    if meta["firmware"]:
        title_parts.append(meta["firmware"])
    if meta["surftrak_filt"] is not None:
        title_parts.append("SURFTRAK_FILT=" + ",".join(str(v) for v in meta["surftrak_filt"]))
    depth_suffix = "" if meta["surftrak_depth_from_log"] else " default"
    title_parts.append(f"SURFTRAK_DEPTH={meta['surftrak_depth_m']:.2f} m{depth_suffix}")
    fig.suptitle(" | ".join(title_parts), fontsize=11, fontweight="bold")

    # --- PLOT 1: Vertical Profile (Alt, DAlt, TAlt, SURFTRAK_DEPTH) ---
    ax_z = axes[0]
    ax_z.set_title("Vertical Profile & SURFTRAK_DEPTH Ceiling")
    ax_z.set_ylabel("Altitude (m)")
    ax_z.grid(True, alpha=0.4)

    _shade_modes(ax_z, plot_df)
    _shade_constrained(ax_z, constrained_spans, add_label=True)

    ax_z.plot(plot_df["TimeS"], plot_df["Alt"], label="Sub Altitude (Alt)", color="tab:blue", linewidth=1.4)
    if not plot_df["DAltActive"].isna().all():
        ax_z.plot(
            plot_df["TimeS"],
            plot_df["DAltActive"],
            label="Target Altitude (DAlt)",
            color="tab:green",
            linestyle="--",
            linewidth=1.2,
            alpha=0.9,
        )
    if not plot_df["TAltClean"].isna().all():
        ax_z.plot(
            plot_df["TimeS"],
            plot_df["TAltClean"],
            label="Terrain Altitude (TAlt)",
            color="saddlebrown",
            linewidth=1.2,
            alpha=0.8,
        )

    # SURFTRAK_DEPTH line (supports mid-dive changes via step/line)
    st_depth_label = f"SURFTRAK_DEPTH ({meta['surftrak_depth_m']:.2f} m{depth_suffix})"
    ax_z.step(
        plot_df["TimeS"],
        plot_df["SurftrakDepthM"],
        where="post",
        label=st_depth_label,
        color="crimson",
        linestyle="--",
        linewidth=1.6,
    )

    if meta["surface_depth_m"] is not None:
        ax_z.axhline(
            meta["surface_depth_m"],
            color="gray",
            linestyle=":",
            linewidth=1.0,
            alpha=0.8,
            label=f"SURFACE_DEPTH ({meta['surface_depth_m']:.2f} m)",
        )

    # Mark SURFACED / BOTTOMED events within plotted time window
    t_min, t_max = float(plot_df["TimeS"].iloc[0]), float(plot_df["TimeS"].iloc[-1])
    labeled_ev = set()
    for ev_t, ev_name in meta["events"]:
        if t_min <= ev_t <= t_max:
            ev_color = "darkviolet" if ev_name == "SURFACED" else "darkred"
            lbl = f"Event: {ev_name}" if ev_name not in labeled_ev else None
            labeled_ev.add(ev_name)
            ax_z.axvline(ev_t, color=ev_color, linestyle="-.", linewidth=1.0, alpha=0.7, label=lbl)

    # Add headroom above water surface so top mode labels never overlap Alt near 0 m
    ymin, ymax = ax_z.get_ylim()
    yspan = max(ymax - ymin, 0.5)
    ax_z.set_ylim(ymin, max(ymax, 0.0) + 0.14 * yspan)

    ax_z.legend(loc="lower left", fontsize=8, ncol=2, framealpha=0.85)

    # --- PLOT 2: Rangefinder (AGL) vs Target ---
    ax_rf = axes[1]
    ax_rf.set_title("Rangefinder (AGL) vs SURFTRAK Target")
    ax_rf.set_ylabel("AGL / Range (m)")
    ax_rf.grid(True, alpha=0.4)

    _shade_constrained(ax_rf, constrained_spans, add_label=False)

    if not plot_df["SAltHealthy"].isna().all():
        ax_rf.plot(
            plot_df["TimeS"],
            plot_df["SAltHealthy"],
            label="Raw RF Reading (SAlt, healthy)",
            color="black",
            alpha=0.55,
            linewidth=1.0,
        )

    if not plot_df["EstAGL"].isna().all():
        ax_rf.plot(
            plot_df["TimeS"],
            plot_df["EstAGL"],
            label="Estimated AGL (Alt - TAlt)",
            color="tab:blue",
            linewidth=1.4,
        )

    if not plot_df["DSAltClean"].isna().all():
        ax_rf.plot(
            plot_df["TimeS"],
            plot_df["DSAltClean"],
            label="SURFTRAK Target (DSAlt)",
            color="darkorange",
            linewidth=2.0,
        )

    unhealthy = plot_df[~plot_df["RFHealthy"]]
    if not unhealthy.empty:
        ax_rf.scatter(
            unhealthy["TimeS"],
            np.zeros(len(unhealthy)),
            marker="x",
            s=18,
            color="red",
            alpha=0.7,
            zorder=4,
            label="RF Unhealthy / Low Quality",
        )

    ax_rf.legend(loc="upper right", fontsize=8, ncol=2)

    # --- PLOT 3: AGL Tracking Error ---
    ax_err = axes[2]
    ax_err.set_title("AGL Tracking Error (AGL - DSAlt)")
    ax_err.set_ylabel("Error (m)")
    ax_err.grid(True, alpha=0.4)

    _shade_constrained(ax_err, constrained_spans, add_label=False)
    ax_err.axhline(0.0, color="black", linestyle="--", linewidth=0.8, alpha=0.7)

    has_err = not plot_df["RawErr"].isna().all() or not plot_df["EstErr"].isna().all()
    if has_err:
        ax_err.axhline(0.10, color="gray", linestyle=":", linewidth=0.7, alpha=0.6)
        ax_err.axhline(-0.10, color="gray", linestyle=":", linewidth=0.7, alpha=0.6)
        if not plot_df["RawErr"].isna().all():
            ax_err.plot(
                plot_df["TimeS"],
                plot_df["RawErr"],
                label="Raw Error (SAlt - DSAlt)",
                color="black",
                alpha=0.5,
                linewidth=1.0,
            )
        if not plot_df["EstErr"].isna().all():
            ax_err.plot(
                plot_df["TimeS"],
                plot_df["EstErr"],
                label="Est Error (EstAGL - DSAlt)",
                color="tab:blue",
                alpha=0.85,
                linewidth=1.2,
            )
        ax_err.legend(loc="upper right", fontsize=8)
    else:
        ax_err.text(
            0.5,
            0.5,
            "No active SURFTRAK target (DSAlt <= 0)",
            transform=ax_err.transAxes,
            ha="center",
            va="center",
            fontsize=10,
            color="gray",
        )

    # --- PLOT 4: Vertical Control (Climb Rate & Throttle Out) ---
    ax_ctl = axes[3]
    ax_ctl.set_title("Vertical Control (Climb Rate & Throttle)")
    ax_ctl.set_xlabel("Time (s)")
    ax_ctl.set_ylabel("Climb Rate (m/s)")
    ax_ctl.grid(True, alpha=0.4)

    _shade_constrained(ax_ctl, constrained_spans, add_label=False)
    ax_ctl.axhline(0.0, color="black", linestyle="--", linewidth=0.7, alpha=0.5)

    handles = []
    labels = []
    if "CRtMs" in plot_df.columns:
        (line_crt,) = ax_ctl.plot(
            plot_df["TimeS"], plot_df["CRtMs"], label="Climb Rate (CRt)", color="tab:blue", linewidth=1.1
        )
        handles.append(line_crt)
        labels.append(line_crt.get_label())
    if "DCRtMs" in plot_df.columns:
        (line_dcrt,) = ax_ctl.plot(
            plot_df["TimeS"],
            plot_df["DCRtMs"],
            label="Desired Climb Rate (DCRt)",
            color="tab:green",
            linestyle="--",
            linewidth=1.0,
            alpha=0.8,
        )
        handles.append(line_dcrt)
        labels.append(line_dcrt.get_label())

    if "ThO" in plot_df.columns:
        ax_thr = ax_ctl.twinx()
        ax_thr.set_ylabel("Throttle Out (0-1)", color="darkorange")
        ax_thr.set_ylim(-0.05, 1.05)
        (line_tho,) = ax_thr.plot(
            plot_df["TimeS"],
            plot_df["ThO"],
            label="Throttle Out (ThO)",
            color="darkorange",
            alpha=0.75,
            linewidth=1.1,
        )
        handles.append(line_tho)
        labels.append(line_tho.get_label())

    if handles:
        ax_ctl.legend(handles, labels, loc="upper right", fontsize=8, ncol=3)

    fig.tight_layout(rect=[0, 0, 1, 0.97])

    if pdf_outfile:
        fig.savefig(pdf_outfile)
        print(f"Plot saved to {pdf_outfile}")

    if show_plot:
        plt.show()

    plt.close(fig)
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_segment_args(parser, ".BIN")
    parser.add_argument("--pdf", action="store_true", help="Write plot to PDF instead of showing it")
    parser.add_argument("--csv", action="store_true", help="Write merged data to CSV")
    parser.add_argument(
        "--surftrak-only",
        action="store_true",
        help="Restrict plot and CSV output to SURFTRAK mode intervals",
    )

    args = parser.parse_args()

    readers = choose_reader_list(args, WANTED_TYPES, ".BIN")

    for reader in readers:
        print(f"Processing {reader.name}...")
        dfs = load_data(reader)

        if dfs["CTUN"].empty:
            print(f"[{reader.name}] No CTUN table found in log.")
            continue

        pdf_outfile = None
        if args.pdf:
            pdf_outfile = util.get_outfile_name(reader.name, suffix="_surftrak", ext=".pdf")

        csv_outfile = None
        if args.csv:
            csv_outfile = util.get_outfile_name(reader.name, suffix="_surftrak", ext=".csv")

        show_plot = not (args.pdf or args.csv)
        plot_surftrak(
            dfs,
            pdf_outfile,
            csv_outfile,
            show_plot,
            reader_name=reader.name,
            surftrak_only=args.surftrak_only,
        )


if __name__ == "__main__":
    main()
