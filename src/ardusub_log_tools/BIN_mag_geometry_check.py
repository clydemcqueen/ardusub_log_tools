#!/usr/bin/env python3

"""
Read ArduSub DataFlash (.BIN) logs and perform a 2D magnetometer geometry check.

Tilt-compensates each MAG instance from body FRD into a level FRD frame using
ATT Roll/Pitch, excludes high-magnitude bus-glitch spikes, fits a 2D circle to
the horizontal components (Bx_lvl, By_lvl), and compares the fitted circle
against the expected World Magnetic Model (WMM) horizontal field H (and
vertical Z / inclination I when available).

Generates one single-page PDF report per .BIN file and prints a compact summary
table across all processed files.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from dataclasses import dataclass, field

import matplotlib

# Set backend before importing matplotlib.pyplot
matplotlib.use("pdf")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib import gridspec
from matplotlib.patches import Circle
from pymavlink import mavextra, mavutil

from ardusub_log_tools import util

LOW_COVERAGE_DEG = 180
DEFAULT_SPIKE_THRESHOLD_MG = 1500.0
MAX_PLOT_POINTS = 15000

EV_ARMED = 10
EV_DISARMED = 11

BUS_TYPE_NAMES: dict[int, str] = {
    1: "I2C",
    2: "SPI",
    3: "DroneCAN",
    4: "SITL",
    5: "SERIAL",
    6: "WSPI",
}

COMPASS_DEVTYPE_NAMES: dict[int, str] = {
    0x01: "HMC5883_OLD",
    0x02: "HMC5883",
    0x07: "AK8963",
    0x0B: "QMC5883L",
    0x0D: "IST8310",
    0x10: "RM3100",
    0x11: "AK09916",
    0x12: "BMM150",
    0x13: "MMC5983",
    0x15: "AK09915",
    0x16: "AK09918",
    0x17: "IIS2MDC",
    0x18: "IST8308",
    0x1A: "MMC3416",
    0x1B: "QMC5883P",
    0x1D: "BMM350",
}


class MissingLocationError(ValueError):
    """Raised when neither ORGN nor CLI location/expected-field overrides are available."""


@dataclass
class WmmReference:
    """Reference Earth magnetic field values in milligauss (mG) and degrees."""

    h_mg: float
    z_mg: float | None
    f_mg: float | None
    incl_deg: float | None
    decl_deg: float | None
    source: str


@dataclass
class RawBinMagData:
    """Raw messages extracted from a single .BIN file."""

    bin_path: str
    params: dict[str, float] = field(default_factory=dict)
    orgn: tuple[float, float] | None = None
    att_t: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=float))
    att_roll: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=float))
    att_pitch: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=float))
    mags: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = field(default_factory=dict)
    n_spikes: dict[int, int] = field(default_factory=dict)
    has_att: bool = False
    armed_intervals: list[tuple[float, float]] = field(default_factory=list)


@dataclass
class CompassGeometryResult:
    """2D horizontal circle fit and diagnostic metrics for one MAG instance."""

    instance: int
    dev_id: int
    chip_name: str
    use_flag: int | None
    stored_ofs: tuple[float, float, float] | None
    n_samples: int
    n_spikes: int
    cx_mg: float
    cy_mg: float
    radius_mg: float
    radial_rms_mg: float
    horiz_offset_err_mg: float
    max_heading_err_deg: float
    hemisphere_locked: bool
    median_bz_mg: float
    std_bz_mg: float
    median_dip_deg: float
    yaw_coverage_deg: int
    low_coverage: bool
    elapsed_s: np.ndarray
    bx_lvl: np.ndarray
    by_lvl: np.ndarray


def decode_compass_devid(dev_id: int) -> str:
    """Decode a 24-bit ArduPilot compass device ID into a concise chip/bus label."""
    if not dev_id:
        return "None"

    bus_type = dev_id & 0x07
    devtype = (dev_id >> 16) & 0xFF
    bus_name = BUS_TYPE_NAMES.get(bus_type, f"BUS{bus_type}")
    chip_name = COMPASS_DEVTYPE_NAMES.get(devtype, f"0x{devtype:02X}")
    return f"{chip_name} ({bus_name})"


def _wmm_from_lat_lon(lat: float, lon: float, source: str) -> WmmReference:
    """Compute WMM reference field in mG from latitude/longitude via pymavlink.mavextra."""
    decl_deg, incl_deg, total_gauss = mavextra.get_mag_field_ef(lat, lon)
    f_mg = float(total_gauss) * 1000.0
    incl_rad = math.radians(float(incl_deg))
    h_mg = f_mg * math.cos(incl_rad)
    z_mg = f_mg * math.sin(incl_rad)
    return WmmReference(
        h_mg=h_mg,
        z_mg=z_mg,
        f_mg=f_mg,
        incl_deg=float(incl_deg),
        decl_deg=float(decl_deg),
        source=source,
    )


def resolve_wmm_reference(
    orgn: tuple[float, float] | None,
    lat: float | None = None,
    lon: float | None = None,
    expected_h: float | None = None,
    expected_z: float | None = None,
) -> WmmReference:
    """Resolve the expected Earth magnetic field reference from CLI overrides or ORGN."""
    if (lat is None) != (lon is None):
        raise ValueError("Both --lat and --lon must be specified together.")

    if expected_h is not None:
        if expected_h <= 0:
            raise ValueError("--expected-h must be positive.")
        if expected_z is not None:
            f_mg = math.hypot(expected_h, expected_z)
            incl_deg = math.degrees(math.atan2(expected_z, expected_h))
        else:
            f_mg = None
            incl_deg = None
        return WmmReference(
            h_mg=float(expected_h),
            z_mg=float(expected_z) if expected_z is not None else None,
            f_mg=f_mg,
            incl_deg=incl_deg,
            decl_deg=None,
            source="CLI --expected-h",
        )

    if lat is not None and lon is not None:
        return _wmm_from_lat_lon(lat, lon, source=f"CLI --lat/--lon ({lat:.2f}, {lon:.2f})")

    if orgn is not None:
        orgn_lat, orgn_lon = orgn
        return _wmm_from_lat_lon(orgn_lat, orgn_lon, source=f"ORGN ({orgn_lat:.2f}, {orgn_lon:.2f})")

    raise MissingLocationError(
        "No valid ORGN message found in log. Pass --lat/--lon or --expected-h to supply the reference Earth field."
    )


def _normalize_orgn_lat_lon(raw_lat: float, raw_lon: float) -> tuple[float, float] | None:
    """Convert ORGN Lat/Lng to float degrees, returning None if zero/invalid."""
    lat = float(raw_lat)
    lon = float(raw_lon)
    if abs(lat) > 90.0 or abs(lon) > 180.0:
        lat /= 1e7
        lon /= 1e7
    if lat == 0.0 and lon == 0.0:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return (lat, lon)


def _build_armed_intervals(events: list[tuple[float, int]], log_end_s: float) -> list[tuple[float, float]]:
    """Convert EV armed/disarmed transitions into closed (start_s, end_s) intervals."""
    intervals: list[tuple[float, float]] = []
    arm_start: float | None = None
    for ts, ev_id in sorted(events, key=lambda x: x[0]):
        if ev_id == EV_ARMED and arm_start is None:
            arm_start = ts
        elif ev_id == EV_DISARMED and arm_start is not None:
            if ts >= arm_start:
                intervals.append((arm_start, ts))
            arm_start = None
    if arm_start is not None and log_end_s >= arm_start:
        intervals.append((arm_start, log_end_s))
    return intervals


def _in_intervals_mask(timestamps: np.ndarray, intervals: list[tuple[float, float]]) -> np.ndarray:
    """Return boolean mask of timestamps falling inside any [start, end] interval."""
    mask = np.zeros(len(timestamps), dtype=bool)
    for start_s, end_s in intervals:
        mask |= (timestamps >= start_s) & (timestamps <= end_s)
    return mask


def read_bin_mag_data(
    bin_path: str,
    armed_only: bool = False,
    spike_threshold: float = DEFAULT_SPIKE_THRESHOLD_MG,
) -> RawBinMagData:
    """Extract MAG, ATT, ORGN, COMPASS_* PARM, and EV messages from a .BIN file."""
    mlog = mavutil.mavlink_connection(bin_path, robust_parsing=False, dialect="ardupilotmega")

    params: dict[str, float] = {}
    orgn: tuple[float, float] | None = None
    att_rows: list[tuple[float, float, float]] = []
    ev_rows: list[tuple[float, int]] = []
    mag_rows: dict[int, list[tuple[float, float, float, float]]] = {}
    max_ts = 0.0

    wanted_params = {
        "COMPASS_DEV_ID",
        "COMPASS_DEV_ID2",
        "COMPASS_DEV_ID3",
        "COMPASS_USE",
        "COMPASS_USE2",
        "COMPASS_USE3",
        "COMPASS_PRIO1_ID",
        "COMPASS_PRIO2_ID",
        "COMPASS_PRIO3_ID",
        "COMPASS_OFS_X",
        "COMPASS_OFS_Y",
        "COMPASS_OFS_Z",
        "COMPASS_OFS2_X",
        "COMPASS_OFS2_Y",
        "COMPASS_OFS2_Z",
        "COMPASS_OFS3_X",
        "COMPASS_OFS3_Y",
        "COMPASS_OFS3_Z",
    }

    msg_types = ["MAG", "ATT", "ORGN", "PARM", "EV"] if armed_only else ["MAG", "ATT", "ORGN", "PARM"]

    try:
        while (msg := mlog.recv_match(blocking=False, type=msg_types)) is not None:
            mtype = msg.get_type()
            if mtype == "PARM":
                if msg.Name in wanted_params:
                    params[msg.Name] = float(msg.Value)
            elif mtype == "ORGN":
                if orgn is None:
                    norm = _normalize_orgn_lat_lon(msg.Lat, msg.Lng)
                    if norm is not None:
                        orgn = norm
            elif mtype == "ATT":
                ts = float(msg.TimeUS) * 1e-6
                if ts > max_ts:
                    max_ts = ts
                att_rows.append((ts, float(msg.Roll), float(msg.Pitch)))
            elif mtype == "EV":
                ts = float(msg.TimeUS) * 1e-6
                if ts > max_ts:
                    max_ts = ts
                if msg.Id in (EV_ARMED, EV_DISARMED):
                    ev_rows.append((ts, int(msg.Id)))
            elif mtype == "MAG":
                ts = float(msg.TimeUS) * 1e-6
                if ts > max_ts:
                    max_ts = ts
                inst = int(getattr(msg, "I", 0))
                if inst not in mag_rows:
                    mag_rows[inst] = []
                mag_rows[inst].append((ts, float(msg.MagX), float(msg.MagY), float(msg.MagZ)))
    finally:
        mlog.close()

    data = RawBinMagData(bin_path=bin_path, params=params, orgn=orgn)

    if att_rows:
        att_arr = np.asarray(att_rows, dtype=float)
        order = np.argsort(att_arr[:, 0])
        att_arr = att_arr[order]
        data.att_t = att_arr[:, 0]
        data.att_roll = att_arr[:, 1]
        data.att_pitch = att_arr[:, 2]
        data.has_att = True

    if armed_only:
        data.armed_intervals = _build_armed_intervals(ev_rows, max_ts)

    for inst in sorted(mag_rows.keys()):
        arr = np.asarray(mag_rows[inst], dtype=float)
        t_arr, mx, my, mz = arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3]
        if armed_only:
            arm_mask = _in_intervals_mask(t_arr, data.armed_intervals)
            t_arr, mx, my, mz = t_arr[arm_mask], mx[arm_mask], my[arm_mask], mz[arm_mask]

        norms = np.sqrt(mx * mx + my * my + mz * mz)
        spike_mask = norms >= spike_threshold
        n_spikes = int(np.sum(spike_mask))
        clean = ~spike_mask

        data.n_spikes[inst] = n_spikes
        data.mags[inst] = (t_arr[clean], mx[clean], my[clean], mz[clean])

    return data


def tilt_compensate_to_level_frd(
    mx: np.ndarray,
    my: np.ndarray,
    mz: np.ndarray,
    roll_deg: np.ndarray,
    pitch_deg: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Rotate body-frame FRD magnetic vectors into level FRD by removing roll and pitch."""
    rr = np.radians(roll_deg)
    pp = np.radians(pitch_deg)
    cos_r, sin_r = np.cos(rr), np.sin(rr)
    cos_p, sin_p = np.cos(pp), np.sin(pp)

    y1 = my * cos_r - mz * sin_r
    z1 = my * sin_r + mz * cos_r
    bx_lvl = mx * cos_p + z1 * sin_p
    by_lvl = y1
    bz_lvl = -mx * sin_p + z1 * cos_p
    return bx_lvl, by_lvl, bz_lvl


def fit_circle_2d(x: np.ndarray, y: np.ndarray) -> tuple[float, float, float, float]:
    """
    Fit a 2D circle via algebraic linear least squares.

    Solves x^2 + y^2 = 2*cx*x + 2*cy*y + d.
    Returns (cx, cy, radius, radial_rms).
    """
    if len(x) < 3:
        raise ValueError("Need at least 3 samples to fit a 2D circle.")

    design = np.column_stack([2.0 * x, 2.0 * y, np.ones(len(x), dtype=float)])
    rhs = x * x + y * y
    coef, _, _, _ = np.linalg.lstsq(design, rhs, rcond=None)
    cx = float(coef[0])
    cy = float(coef[1])
    radius_sq = float(coef[2]) + cx * cx + cy * cy
    radius = math.sqrt(max(0.0, radius_sq))
    dists = np.hypot(x - cx, y - cy)
    radial_rms = float(np.std(dists))
    return cx, cy, radius, radial_rms


def _get_instance_param_suffix(instance: int) -> str:
    """Return ArduPilot parameter suffix for MAG instance (0 -> '', 1 -> '2', 2 -> '3')."""
    return "" if instance == 0 else str(instance + 1)


def analyze_compass_geometry(
    instance: int,
    t_s: np.ndarray,
    mx: np.ndarray,
    my: np.ndarray,
    mz: np.ndarray,
    att_t: np.ndarray,
    att_roll: np.ndarray,
    att_pitch: np.ndarray,
    n_spikes: int = 0,
    params: dict[str, float] | None = None,
) -> CompassGeometryResult:
    """Tilt-compensate one MAG instance, fit its horizontal circle, and compute metrics."""
    if len(t_s) < 3:
        raise ValueError(f"MAG[{instance}] has only {len(t_s)} clean samples (need at least 3).")

    params = params or {}
    suf = _get_instance_param_suffix(instance)
    dev_id = int(params.get(f"COMPASS_DEV_ID{suf}", 0))
    chip_name = decode_compass_devid(dev_id)
    use_raw = params.get(f"COMPASS_USE{suf}")
    use_flag = int(use_raw) if use_raw is not None else None

    if all(f"COMPASS_OFS{suf}_{axis}" in params for axis in ("X", "Y", "Z")):
        stored_ofs: tuple[float, float, float] | None = (
            float(params[f"COMPASS_OFS{suf}_X"]),
            float(params[f"COMPASS_OFS{suf}_Y"]),
            float(params[f"COMPASS_OFS{suf}_Z"]),
        )
    else:
        stored_ofs = None

    if len(att_t) > 0:
        roll_deg = np.interp(t_s, att_t, att_roll)
        pitch_deg = np.interp(t_s, att_t, att_pitch)
    else:
        roll_deg = np.zeros_like(t_s)
        pitch_deg = np.zeros_like(t_s)

    bx_lvl, by_lvl, bz_lvl = tilt_compensate_to_level_frd(mx, my, mz, roll_deg, pitch_deg)
    cx, cy, radius, radial_rms = fit_circle_2d(bx_lvl, by_lvl)

    horiz_offset_err = math.hypot(cx, cy)
    hemisphere_locked = radius <= 0.0 or horiz_offset_err >= radius
    if hemisphere_locked:
        max_heading_err = 180.0
    else:
        max_heading_err = math.degrees(math.asin(horiz_offset_err / radius))

    median_bz = float(np.median(bz_lvl))
    std_bz = float(np.std(bz_lvl))
    dip_deg = np.degrees(np.arctan2(bz_lvl, np.hypot(bx_lvl, by_lvl)))
    median_dip = float(np.median(dip_deg))

    # Yaw coverage in 24 x 15-degree sectors using centered azimuth
    az_deg = np.degrees(np.arctan2(-(by_lvl - cy), bx_lvl - cx)) % 360.0
    sector_bins = np.floor(az_deg / 15.0).astype(int) % 24
    yaw_coverage_deg = int(len(np.unique(sector_bins)) * 15)
    low_coverage = yaw_coverage_deg < LOW_COVERAGE_DEG

    elapsed_s = t_s - float(t_s[0])

    return CompassGeometryResult(
        instance=instance,
        dev_id=dev_id,
        chip_name=chip_name,
        use_flag=use_flag,
        stored_ofs=stored_ofs,
        n_samples=int(len(t_s)),
        n_spikes=int(n_spikes),
        cx_mg=cx,
        cy_mg=cy,
        radius_mg=radius,
        radial_rms_mg=radial_rms,
        horiz_offset_err_mg=horiz_offset_err,
        max_heading_err_deg=max_heading_err,
        hemisphere_locked=hemisphere_locked,
        median_bz_mg=median_bz,
        std_bz_mg=std_bz,
        median_dip_deg=median_dip,
        yaw_coverage_deg=yaw_coverage_deg,
        low_coverage=low_coverage,
        elapsed_s=elapsed_s,
        bx_lvl=bx_lvl,
        by_lvl=by_lvl,
    )


def _format_table_rows(results: list[CompassGeometryResult], wmm: WmmReference) -> list[list[str]]:
    """Build formatted rows for the PDF summary table."""
    rows: list[list[str]] = []

    def add_row(label: str, values: list[str]) -> None:
        rows.append([label] + values)

    add_row(
        "Device (COMPASS_DEV_ID)",
        [f"{r.chip_name} [{r.dev_id}]" if r.dev_id else "Unknown" for r in results],
    )
    add_row(
        "Enabled (COMPASS_USE)",
        [str(r.use_flag) if r.use_flag is not None else "n/a" for r in results],
    )
    add_row(
        "Horiz offset err e_off (mG)",
        [f"{r.horiz_offset_err_mg:.1f}" for r in results],
    )
    add_row(
        "Max heading err (°)",
        ["180.0 (HEMISPHERE LOCK)" if r.hemisphere_locked else f"{r.max_heading_err_deg:.1f}" for r in results],
    )
    add_row(
        "Fitted center (cx, cy) (mG)",
        [f"({r.cx_mg:+.1f}, {r.cy_mg:+.1f})" for r in results],
    )
    add_row(
        "Fitted R vs WMM H (mG)",
        [f"{r.radius_mg:.1f} vs {wmm.h_mg:.1f} ({r.radius_mg - wmm.h_mg:+.1f})" for r in results],
    )
    add_row(
        "Radial RMS (mG)",
        [f"{r.radial_rms_mg:.1f}" for r in results],
    )
    if wmm.z_mg is not None:
        add_row(
            "Median Bz vs WMM Z (mG)",
            [f"{r.median_bz_mg:+.1f} vs {wmm.z_mg:+.1f} ({r.median_bz_mg - wmm.z_mg:+.1f})" for r in results],
        )
    else:
        add_row(
            "Median Bz ± std (mG)",
            [f"{r.median_bz_mg:+.1f} ± {r.std_bz_mg:.1f}" for r in results],
        )
    if wmm.incl_deg is not None:
        add_row(
            "Median Dip (as-cal) vs WMM I (°)",
            [f"{r.median_dip_deg:.1f} vs {wmm.incl_deg:.1f} ({r.median_dip_deg - wmm.incl_deg:+.1f})" for r in results],
        )
    else:
        add_row(
            "Median Dip (as-cal) (°)",
            [f"{r.median_dip_deg:.1f}" for r in results],
        )
    add_row(
        "Yaw coverage (°)",
        [f"{r.yaw_coverage_deg}° (LOW)" if r.low_coverage else f"{r.yaw_coverage_deg}°" for r in results],
    )
    add_row(
        "Clean samples / Spikes",
        [f"{r.n_samples:,} / {r.n_spikes:,}" for r in results],
    )
    add_row(
        "Stored COMPASS_OFS (X,Y,Z)",
        [
            f"({r.stored_ofs[0]:+.1f}, {r.stored_ofs[1]:+.1f}, {r.stored_ofs[2]:+.1f})"
            if r.stored_ofs is not None
            else "n/a"
            for r in results
        ],
    )
    return rows


def generate_pdf_report(
    bin_path: str,
    wmm: WmmReference,
    results: list[CompassGeometryResult],
    out_pdf: str,
    armed_only: bool = False,
    spike_threshold: float = DEFAULT_SPIKE_THRESHOLD_MG,
    has_att: bool = True,
) -> None:
    """Render and save a single-page PDF magnetometer geometry report."""
    n_mags = len(results)
    fig_w = max(7.4, 5.6 * n_mags + 0.8)
    fig_h = 8.4

    fig = plt.figure(figsize=(fig_w, fig_h))
    fig.patch.set_facecolor("white")

    gs = gridspec.GridSpec(
        2,
        n_mags,
        height_ratios=[1.55, 1.0],
        hspace=0.32,
        wspace=0.28,
        left=0.075,
        right=0.915,
        top=0.84,
        bottom=0.04,
    )

    last_sc = None
    for col, res in enumerate(results):
        ax = fig.add_subplot(gs[0, col])
        ax.set_facecolor("#fafafa")
        ax.axhline(0.0, color="#d1d5db", lw=0.9, zorder=0)
        ax.axvline(0.0, color="#d1d5db", lw=0.9, zorder=0)
        ax.grid(True, color="#e5e7eb", lw=0.6, zorder=0)

        # Downsample plotted scatter points if very dense while preserving time order
        if len(res.bx_lvl) > MAX_PLOT_POINTS:
            step = math.ceil(len(res.bx_lvl) / MAX_PLOT_POINTS)
            px = res.bx_lvl[::step]
            py = res.by_lvl[::step]
            pt = res.elapsed_s[::step]
        else:
            px, py, pt = res.bx_lvl, res.by_lvl, res.elapsed_s

        last_sc = ax.scatter(px, py, c=pt, cmap="viridis", s=5.5, alpha=0.55, edgecolors="none", zorder=2)

        # Expected WMM horizontal circle centered at origin
        ax.add_patch(
            Circle(
                (0.0, 0.0),
                wmm.h_mg,
                fill=False,
                edgecolor="#374151",
                linewidth=1.5,
                linestyle=(0, (5, 4)),
                label=f"WMM H = {wmm.h_mg:.1f} mG",
                zorder=3,
            )
        )

        # Fitted circle
        ax.add_patch(
            Circle(
                (res.cx_mg, res.cy_mg),
                res.radius_mg,
                fill=False,
                edgecolor="#1d4ed8",
                linewidth=2.0,
                label=f"Fitted R = {res.radius_mg:.1f} mG",
                zorder=4,
            )
        )

        # Origin crosshair and fitted center marker
        ax.scatter([0.0], [0.0], marker="+", s=70, color="#111827", linewidths=1.5, zorder=5)
        ax.scatter(
            [res.cx_mg],
            [res.cy_mg],
            marker="x",
            s=65,
            color="#1d4ed8",
            linewidths=1.8,
            label=f"Center ({res.cx_mg:+.0f}, {res.cy_mg:+.0f})",
            zorder=5,
        )

        # Offset error vector from origin to fitted center
        if res.horiz_offset_err_mg > 1.0:
            ax.annotate(
                "",
                xy=(res.cx_mg, res.cy_mg),
                xytext=(0.0, 0.0),
                arrowprops=dict(arrowstyle="->", color="#dc2626", lw=2.0, shrinkA=0, shrinkB=0),
                zorder=6,
            )

        # Compute symmetric-ish padded limits covering data and both circles
        xs_bound = [
            float(np.min(res.bx_lvl)),
            float(np.max(res.bx_lvl)),
            -wmm.h_mg,
            wmm.h_mg,
            res.cx_mg - res.radius_mg,
            res.cx_mg + res.radius_mg,
        ]
        ys_bound = [
            float(np.min(res.by_lvl)),
            float(np.max(res.by_lvl)),
            -wmm.h_mg,
            wmm.h_mg,
            res.cy_mg - res.radius_mg,
            res.cy_mg + res.radius_mg,
        ]
        xmin, xmax = min(xs_bound), max(xs_bound)
        ymin, ymax = min(ys_bound), max(ys_bound)
        half_span = 0.5 * max(xmax - xmin, ymax - ymin, 50.0) * 1.12
        xmid = 0.5 * (xmin + xmax)
        ymid = 0.5 * (ymin + ymax)
        ax.set_xlim(xmid - half_span, xmid + half_span)
        ax.set_ylim(ymid - half_span, ymid + half_span)
        ax.set_aspect("equal", adjustable="box")

        ax.set_xlabel("Level FRD Bx_lvl (mG)")
        ax.set_ylabel("Level FRD By_lvl (mG)")

        use_txt = f"USE={res.use_flag}" if res.use_flag is not None else "USE=n/a"
        err_txt = "180.0° (LOCK)" if res.hemisphere_locked else f"{res.max_heading_err_deg:.1f}°"
        ax.set_title(
            f"MAG{res.instance} — {res.chip_name} ({use_txt})\n"
            f"e_off = {res.horiz_offset_err_mg:.1f} mG | max err = {err_txt}",
            fontsize=10.0,
            pad=8,
        )
        ax.legend(
            loc="upper right", fontsize=7.6, frameon=True, facecolor="white", edgecolor="#d1d5db", framealpha=0.92
        )

        # Prominent warning badges
        warnings: list[str] = []
        if res.hemisphere_locked:
            warnings.append("ORIGIN OUTSIDE CIRCLE (max err = 180°)")
        if res.low_coverage:
            warnings.append(f"LOW YAW COVERAGE ({res.yaw_coverage_deg}° < {LOW_COVERAGE_DEG}°) — fit unreliable")
        if warnings:
            ax.text(
                0.5,
                0.03,
                "\n".join(warnings),
                transform=ax.transAxes,
                ha="center",
                va="bottom",
                fontsize=7.6,
                fontweight="bold",
                color="#991b1b",
                bbox=dict(
                    boxstyle="round,pad=0.28", facecolor="#fef2f2", edgecolor="#ef4444", linewidth=0.9, alpha=0.95
                ),
                zorder=7,
            )

    # Shared elapsed-time colorbar to the right of the top row
    if last_sc is not None:
        cbar_ax = fig.add_axes([0.93, 0.455, 0.015, 0.37])
        cbar = fig.colorbar(last_sc, cax=cbar_ax)
        cbar.set_label("Elapsed time (s)", fontsize=8.5)
        cbar.ax.tick_params(labelsize=7.8)

    # Summary metrics table in bottom row
    ax_tbl = fig.add_subplot(gs[1, :])
    ax_tbl.axis("off")

    col_labels = ["Metric"] + [f"MAG{r.instance}" for r in results]
    table_rows = _format_table_rows(results, wmm)
    col_widths = [0.34] + [0.66 / n_mags] * n_mags

    tbl = ax_tbl.table(
        cellText=table_rows,
        colLabels=col_labels,
        colWidths=col_widths,
        loc="center",
        cellLoc="center",
        bbox=[0.0, 0.0, 1.0, 0.96],
    )
    tbl.auto_set_font_size(False)
    tbl.set_fontsize(8.4)

    for (row_idx, col_idx), cell in tbl.get_celld().items():
        cell.set_edgecolor("#d1d5db")
        if row_idx == 0:
            cell.set_facecolor("#1f2937")
            cell.set_text_props(color="white", fontweight="bold")
        else:
            cell.set_facecolor("#f9fafb" if row_idx % 2 == 1 else "white")
            if col_idx == 0:
                cell.get_text().set_ha("left")
                cell.set_text_props(fontweight="bold", color="#111827")
            else:
                text_val = cell.get_text().get_text()
                if "HEMISPHERE LOCK" in text_val or "(LOW)" in text_val:
                    cell.set_facecolor("#fef2f2")
                    cell.set_text_props(color="#991b1b", fontweight="bold")

    # Title and subtitle
    wmm_parts = [f"H = {wmm.h_mg:.1f} mG"]
    if wmm.z_mg is not None:
        wmm_parts.append(f"Z = {wmm.z_mg:+.1f} mG")
    if wmm.incl_deg is not None:
        wmm_parts.append(f"I = {wmm.incl_deg:.1f}°")
    if wmm.decl_deg is not None:
        wmm_parts.append(f"D = {wmm.decl_deg:+.1f}°")
    wmm_line = f"WMM: {', '.join(wmm_parts)} [{wmm.source}]"

    filter_parts = [f"spike ≥ {spike_threshold:.0f} mG excluded"]
    if armed_only:
        filter_parts.append("armed-only")
    else:
        filter_parts.append("all samples")
    if not has_att:
        filter_parts.append("WARNING: no ATT (roll=pitch=0)")

    fig.suptitle(
        f"Magnetometer Geometry Check — {os.path.basename(bin_path)}", fontsize=13.0, fontweight="bold", y=0.955
    )
    fig.text(
        0.5,
        0.905,
        f"{wmm_line}   |   Filter: {', '.join(filter_parts)}",
        ha="center",
        va="center",
        fontsize=8.6,
        color="#374151",
    )

    out_dir = os.path.dirname(out_pdf)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    fig.savefig(out_pdf)
    plt.close(fig)


def compute_output_pdf_path(bin_file: str, output_dir: str | None, used_paths: set[str]) -> str:
    """Compute output PDF path, disambiguating collisions when --output-dir is used."""
    if output_dir is None:
        return util.get_outfile_name(bin_file, suffix="_mag_geometry", ext=".pdf")

    os.makedirs(output_dir, exist_ok=True)
    default_name = os.path.basename(util.get_outfile_name(bin_file, suffix="_mag_geometry", ext=".pdf"))
    candidate = os.path.join(output_dir, default_name)
    if candidate not in used_paths:
        used_paths.add(candidate)
        return candidate

    parent_name = os.path.basename(os.path.dirname(os.path.abspath(bin_file)))
    if parent_name:
        prefixed = os.path.join(output_dir, f"{parent_name}_{default_name}")
        if prefixed not in used_paths:
            used_paths.add(prefixed)
            return prefixed

    root, ext = os.path.splitext(default_name)
    counter = 2
    while True:
        numbered = os.path.join(output_dir, f"{root}_{counter}{ext}")
        if numbered not in used_paths:
            used_paths.add(numbered)
            return numbered
        counter += 1


def _print_summary_table(rows: list[tuple[str, str, str, str, str, str, str]]) -> None:
    """Print a compact summary table to stdout across all processed files."""
    if not rows:
        return
    headers = ("File", "MAG", "e_off(mG)", "max_err(°)", "R vs H (mG)", "cov(°)", "spikes / notes")
    widths = [max(len(h), max(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    sep = "  ".join("-" * w for w in widths)
    print()
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    print(sep)
    for row in rows:
        print("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))))


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fit 2D level-FRD horizontal circles to BIN MAG data and generate PDF geometry reports."
    )
    parser.add_argument("path", nargs="+", help="One or more .BIN files or directories containing .BIN files")
    parser.add_argument(
        "-r", "--recurse", action="store_true", help="Enter directories recursively looking for .BIN files"
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help="Optional directory to write generated PDFs into (default: next to each .BIN file)",
    )
    parser.add_argument("--lat", type=float, default=None, help="Latitude (deg) override for WMM reference lookup")
    parser.add_argument("--lon", type=float, default=None, help="Longitude (deg) override for WMM reference lookup")
    parser.add_argument(
        "--expected-h",
        type=float,
        default=None,
        help="Expected horizontal Earth magnetic field H in mG (overrides ORGN and --lat/--lon)",
    )
    parser.add_argument(
        "--expected-z",
        type=float,
        default=None,
        help="Optional expected vertical Earth magnetic field Z in mG (used with --expected-h)",
    )
    parser.add_argument(
        "--spike-threshold",
        type=float,
        default=DEFAULT_SPIKE_THRESHOLD_MG,
        help=f"Exclude MAG samples with |B| >= threshold mG (default: {DEFAULT_SPIKE_THRESHOLD_MG:.0f})",
    )
    parser.add_argument(
        "--armed-only",
        action="store_true",
        help="Include only MAG samples inside EV armed intervals (default: use all samples)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if (args.lat is None) != (args.lon is None):
        print("Error: both --lat and --lon must be specified together.", file=sys.stderr)
        return 1

    if args.expected_h is not None and args.expected_h <= 0:
        print("Error: --expected-h must be positive.", file=sys.stderr)
        return 1

    files = util.expand_path(args.path, args.recurse, ".BIN")
    if not files:
        print("No .BIN files found.", file=sys.stderr)
        return 1

    print(f"Processing {len(files)} file(s)")
    used_out_paths: set[str] = set()
    summary_rows: list[tuple[str, str, str, str, str, str, str]] = []
    n_ok = 0

    for bin_file in files:
        try:
            raw = read_bin_mag_data(bin_file, armed_only=args.armed_only, spike_threshold=args.spike_threshold)
        except Exception as exc:
            print(f"SKIP {bin_file}: failed to read ({exc})", file=sys.stderr)
            summary_rows.append((bin_file, "-", "-", "-", "-", "-", f"ERROR: {exc}"))
            continue

        try:
            wmm = resolve_wmm_reference(
                orgn=raw.orgn,
                lat=args.lat,
                lon=args.lon,
                expected_h=args.expected_h,
                expected_z=args.expected_z,
            )
        except (MissingLocationError, ValueError) as exc:
            print(f"SKIP {bin_file}: {exc}", file=sys.stderr)
            summary_rows.append((bin_file, "-", "-", "-", "-", "-", "SKIPPED: no ORGN"))
            continue

        results: list[CompassGeometryResult] = []
        for inst in sorted(raw.mags.keys()):
            t_s, mx, my, mz = raw.mags[inst]
            try:
                res = analyze_compass_geometry(
                    instance=inst,
                    t_s=t_s,
                    mx=mx,
                    my=my,
                    mz=mz,
                    att_t=raw.att_t,
                    att_roll=raw.att_roll,
                    att_pitch=raw.att_pitch,
                    n_spikes=raw.n_spikes.get(inst, 0),
                    params=raw.params,
                )
            except ValueError as exc:
                print(f"  WARNING {bin_file} MAG[{inst}]: {exc}", file=sys.stderr)
                continue
            results.append(res)

        if not results:
            print(f"SKIP {bin_file}: no MAG instance had enough clean samples.", file=sys.stderr)
            note = (
                "SKIPPED: no armed MAG data" if args.armed_only and not raw.armed_intervals else "SKIPPED: no MAG data"
            )
            summary_rows.append((bin_file, "-", "-", "-", "-", "-", note))
            continue

        out_pdf = compute_output_pdf_path(bin_file, args.output_dir, used_out_paths)
        generate_pdf_report(
            bin_path=bin_file,
            wmm=wmm,
            results=results,
            out_pdf=out_pdf,
            armed_only=args.armed_only,
            spike_threshold=args.spike_threshold,
            has_att=raw.has_att,
        )
        print(f"Wrote {out_pdf}")
        n_ok += 1

        for res in results:
            notes: list[str] = [f"{res.n_spikes} spikes"]
            if res.hemisphere_locked:
                notes.append("HEMISPHERE LOCK")
            if res.low_coverage:
                notes.append("LOW COV")
            if not raw.has_att:
                notes.append("NO ATT")
            summary_rows.append(
                (
                    bin_file,
                    f"MAG{res.instance}",
                    f"{res.horiz_offset_err_mg:.1f}",
                    f"{res.max_heading_err_deg:.1f}",
                    f"{res.radius_mg:.1f} vs {wmm.h_mg:.1f}",
                    f"{res.yaw_coverage_deg}",
                    ", ".join(notes),
                )
            )

    _print_summary_table(summary_rows)
    return 0 if n_ok > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
