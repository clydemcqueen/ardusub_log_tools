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
import re
import sys
from collections import Counter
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

MIN_RADIUS_RATIO = 0.5
MAX_RADIUS_RATIO = 1.5
MIN_ROTATION_SPREAD_MG = 25.0
MAX_RADIUS_TO_SPAN_RATIO = 2.5
MIN_CIRCLE_GROUPS = 4
MIN_CIRCLE_SECTORS = 4
MIN_YZ_PLOT_HALF_SPAN_MG = 100.0
ANALYSIS_PDF_NAME = "mag_shift_analysis.pdf"
CONTAINER_DIR_NAMES = {"bin", "logs", "firmware"}
SENSOR_COLORS = ["#2563eb", "#ea580c", "#16a34a", "#9333ea"]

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
    cz_mg: float | None = None
    raw_cx_mg: float = 0.0
    raw_cy_mg: float = 0.0
    raw_cz_mg: float | None = None
    raw_radius_mg: float = 0.0


@dataclass
class Stage1FileRecord:
    """Stage 1 output for a single .BIN file."""

    bin_path: str
    wmm: WmmReference
    results: list[CompassGeometryResult]


@dataclass
class CrossDivePoint:
    """One dive-group median or individual log point in raw uncalibrated body-level space."""

    group_key: str
    label: str
    raw_cx_mg: float
    raw_cy_mg: float
    raw_cz_mg: float
    bin_path: str = ""


@dataclass
class PlaneCircleFit:
    """2D orthogonal-plane shift statistics and optional guarded circle fit."""

    plane: str
    axis_h: str
    axis_v: str
    center_h_mg: float
    center_v_mg: float
    ptp_h_mg: float
    ptp_v_mg: float
    rms_spread_mg: float
    has_circle_fit: bool
    radius_mg: float | None
    radial_rms_mg: float | None
    arc_sectors: int
    dh_mg: np.ndarray
    dv_mg: np.ndarray
    theta_deg: np.ndarray


@dataclass
class SensorYzAnalysis:
    """Stage 2 cross-dive 3D shift analysis for one physical compass sensor."""

    sensor_key: int
    dev_id: int
    chip_name: str
    instance_label: str
    n_logs: int
    n_groups: int
    group_points: list[CrossDivePoint]
    log_points: list[CrossDivePoint]
    center_y_mg: float
    center_z_mg: float
    ptp_y_mg: float
    ptp_z_mg: float
    rms_spread_yz_mg: float
    has_circle_fit: bool
    radius_mg: float | None
    radial_rms_mg: float | None
    pca_var_pct: tuple[float, float, float] | None
    dy_mg: np.ndarray
    dz_mg: np.ndarray
    theta_deg: np.ndarray
    center_x_mg: float = 0.0
    ptp_x_mg: float = 0.0
    pca_normal: tuple[float, float, float] | None = None
    planes: dict[str, PlaneCircleFit] = field(default_factory=dict)


@dataclass
class PairwiseSensorMetrics:
    """Cross-sensor agreement metrics across shared dive groups."""

    sensor_a_label: str
    sensor_b_label: str
    n_shared: int
    r_y: float | None
    r_z: float | None
    slope_y: float | None
    slope_z: float | None
    radius_ratio: float | None
    mean_abs_phase_diff_deg: float | None
    r_x: float | None = None
    slope_x: float | None = None


@dataclass
class CrossDiveYzAnalysis:
    """Complete Stage 2 cross-dive Y-Z analysis result."""

    sensors: list[SensorYzAnalysis]
    pairwise: list[PairwiseSensorMetrics]
    excluded_counts: dict[str, int]
    n_input_files: int
    n_valid_logs: int
    n_groups: int
    grouped_by_dir: bool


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
        "COMPASS_DIA_X",
        "COMPASS_DIA_Y",
        "COMPASS_DIA_Z",
        "COMPASS_DIA2_X",
        "COMPASS_DIA2_Y",
        "COMPASS_DIA2_Z",
        "COMPASS_DIA3_X",
        "COMPASS_DIA3_Y",
        "COMPASS_DIA3_Z",
        "COMPASS_ODI_X",
        "COMPASS_ODI_Y",
        "COMPASS_ODI_Z",
        "COMPASS_ODI2_X",
        "COMPASS_ODI2_Y",
        "COMPASS_ODI2_Z",
        "COMPASS_ODI3_X",
        "COMPASS_ODI3_Y",
        "COMPASS_ODI3_Z",
        "COMPASS_SCALE",
        "COMPASS_SCALE2",
        "COMPASS_SCALE3",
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


def uncalibrate_mag(
    mx: np.ndarray,
    my: np.ndarray,
    mz: np.ndarray,
    params: dict[str, float] | None,
    instance: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Invert ArduPilot's AP_Compass_Backend::correct_field transform.

    Forward transform: m_cal = M @ (scale * (m_raw + ofs)).
    Returns (rx, ry, rz) in raw uncalibrated mG.
    """
    params = params or {}
    suf = _get_instance_param_suffix(instance)

    ofs = np.array(
        [
            float(params.get(f"COMPASS_OFS{suf}_X", 0.0)),
            float(params.get(f"COMPASS_OFS{suf}_Y", 0.0)),
            float(params.get(f"COMPASS_OFS{suf}_Z", 0.0)),
        ],
        dtype=float,
    )

    scale_raw = params.get(f"COMPASS_SCALE{suf}")
    scale = float(scale_raw) if scale_raw is not None and 0.5 <= float(scale_raw) <= 2.0 else 1.0

    dia_keys = (f"COMPASS_DIA{suf}_X", f"COMPASS_DIA{suf}_Y", f"COMPASS_DIA{suf}_Z")
    if all(k in params for k in dia_keys):
        dia = np.array([float(params[k]) for k in dia_keys], dtype=float)
        if np.any(np.abs(dia) > 1e-6):
            odi = np.array(
                [
                    float(params.get(f"COMPASS_ODI{suf}_X", 0.0)),
                    float(params.get(f"COMPASS_ODI{suf}_Y", 0.0)),
                    float(params.get(f"COMPASS_ODI{suf}_Z", 0.0)),
                ],
                dtype=float,
            )
            mat = np.array(
                [
                    [dia[0], odi[0], odi[1]],
                    [odi[0], dia[1], odi[2]],
                    [odi[1], odi[2], dia[2]],
                ],
                dtype=float,
            )
            if abs(float(np.linalg.det(mat))) >= 1e-9:
                mat_inv = np.linalg.inv(mat)
            else:
                mat_inv = np.eye(3, dtype=float)
        else:
            mat_inv = np.eye(3, dtype=float)
    else:
        mat_inv = np.eye(3, dtype=float)

    m_cal = np.vstack([mx, my, mz])
    m_raw = (mat_inv @ m_cal) / scale - ofs[:, None]
    return m_raw[0], m_raw[1], m_raw[2]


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
    wmm_z_mg: float | None = None,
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
    cz_mg = median_bz - wmm_z_mg if wmm_z_mg is not None else None

    # Raw (uncalibrated) level-FRD fit for cross-dive comparison across recalibrations
    rx, ry, rz = uncalibrate_mag(mx, my, mz, params, instance)
    rx_lvl, ry_lvl, rz_lvl = tilt_compensate_to_level_frd(rx, ry, rz, roll_deg, pitch_deg)
    raw_cx, raw_cy, raw_radius, _ = fit_circle_2d(rx_lvl, ry_lvl)
    raw_cz = float(np.median(rz_lvl)) - wmm_z_mg if wmm_z_mg is not None else None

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
        cz_mg=cz_mg,
        raw_cx_mg=raw_cx,
        raw_cy_mg=raw_cy,
        raw_cz_mg=raw_cz,
        raw_radius_mg=raw_radius,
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


def compute_analysis_pdf_path(output_dir: str | None) -> str:
    """Compute output path for the Stage 2 cross-dive Y-Z analysis PDF."""
    if output_dir is None:
        return os.path.join(os.getcwd(), ANALYSIS_PDF_NAME)
    os.makedirs(output_dir, exist_ok=True)
    return os.path.join(output_dir, ANALYSIS_PDF_NAME)


def _extract_dive_group(bin_path: str) -> str:
    """Walk up from a .BIN file skipping generic container dirs to find its dive directory name."""
    cur = os.path.dirname(os.path.abspath(bin_path))
    while True:
        name = os.path.basename(cur)
        parent = os.path.dirname(cur)
        if not name or parent == cur:
            return os.path.basename(os.path.dirname(os.path.abspath(bin_path))) or bin_path
        if name.lower() not in CONTAINER_DIR_NAMES:
            return name
        cur = parent


def _format_group_labels(group_keys: list[str]) -> dict[str, str]:
    """Shorten dive directory names for plot labels, disambiguating shared MM-DD dates."""
    date_re = re.compile(r"^(\d{4})[_-](\d{2})[_-](\d{2})(?:[_-](.*))?$")
    base_labels: dict[str, str] = {}
    rest_parts: dict[str, str] = {}
    for key in group_keys:
        match = date_re.match(key)
        if match:
            mm, dd, rest = match.group(2), match.group(3), match.group(4) or ""
            base_labels[key] = f"{mm}-{dd}"
            rest_parts[key] = rest
        else:
            base_labels[key] = key[:20]
            rest_parts[key] = ""

    counts = Counter(base_labels.values())
    labels: dict[str, str] = {}
    for key in group_keys:
        base = base_labels[key]
        if counts[base] > 1 and rest_parts[key]:
            suffix = rest_parts[key][:16]
            labels[key] = f"{base} {suffix}"
        else:
            labels[key] = base
    return labels


def _safe_pearson(a: np.ndarray, b: np.ndarray) -> float | None:
    """Compute Pearson correlation coefficient, returning None if variance is zero."""
    if len(a) < 2 or float(np.std(a)) < 1e-9 or float(np.std(b)) < 1e-9:
        return None
    return float(np.corrcoef(a, b)[0, 1])


def _safe_slope(y: np.ndarray, x: np.ndarray) -> float | None:
    """Compute OLS slope dy/dx, returning None if var(x) is zero."""
    if len(x) < 2:
        return None
    var_x = float(np.var(x))
    if var_x < 1e-9:
        return None
    cov_xy = float(np.cov(y, x, ddof=0)[0, 1])
    return cov_xy / var_x


def _fit_plane_shift(
    plane: str,
    axis_h: str,
    axis_v: str,
    h_vals: np.ndarray,
    v_vals: np.ndarray,
) -> PlaneCircleFit:
    """Compute spread statistics and a guarded 2D circle fit for one orthogonal plane."""
    ptp_h = float(np.ptp(h_vals))
    ptp_v = float(np.ptp(v_vals))
    rms_spread = float(math.sqrt(float(np.var(h_vals)) + float(np.var(v_vals))))

    has_circle_fit = False
    radius_mg: float | None = None
    radial_rms_mg: float | None = None
    center_h = float(np.mean(h_vals))
    center_v = float(np.mean(v_vals))
    arc_sectors = 0

    if len(h_vals) >= MIN_CIRCLE_GROUPS:
        hc, vc, rad, rad_rms = fit_circle_2d(h_vals, v_vals)
        ang_deg = np.degrees(np.arctan2(v_vals - vc, h_vals - hc)) % 360.0
        arc_sectors = int(len(np.unique(np.floor(ang_deg / 45.0).astype(int) % 8)))
        span_max = max(ptp_h, ptp_v, 1.0)
        if (
            rms_spread >= MIN_ROTATION_SPREAD_MG
            and rad > 0.0
            and rad <= MAX_RADIUS_TO_SPAN_RATIO * span_max
            and rad_rms < 0.45 * rad
            and arc_sectors >= MIN_CIRCLE_SECTORS
        ):
            has_circle_fit = True
            center_h = hc
            center_v = vc
            radius_mg = rad
            radial_rms_mg = rad_rms

    dh = h_vals - center_h
    dv = v_vals - center_v
    theta_deg = np.degrees(np.arctan2(dv, dh))

    return PlaneCircleFit(
        plane=plane,
        axis_h=axis_h,
        axis_v=axis_v,
        center_h_mg=center_h,
        center_v_mg=center_v,
        ptp_h_mg=ptp_h,
        ptp_v_mg=ptp_v,
        rms_spread_mg=rms_spread,
        has_circle_fit=has_circle_fit,
        radius_mg=radius_mg,
        radial_rms_mg=radial_rms_mg,
        arc_sectors=arc_sectors,
        dh_mg=dh,
        dv_mg=dv,
        theta_deg=theta_deg,
    )


def _plane_raw_coords(pt: CrossDivePoint, plane_key: str) -> tuple[float, float]:
    """Return raw uncalibrated (h, v) coordinates for one orthogonal plane."""
    if plane_key == "YZ":
        return pt.raw_cy_mg, pt.raw_cz_mg
    if plane_key == "XY":
        return pt.raw_cx_mg, pt.raw_cy_mg
    return pt.raw_cx_mg, pt.raw_cz_mg


def analyze_cross_dive_yz(records: list[Stage1FileRecord]) -> CrossDiveYzAnalysis:
    """
    Analyze raw uncalibrated Y-Z hard-iron shifts across multiple .BIN files.

    Groups observations by physical compass sensor (COMPASS_DEV_ID) and by dive
    directory (falling back to per-file when all valid logs share one directory).
    """
    excluded_counts: dict[str, int] = {}

    def _exclude(reason: str) -> None:
        excluded_counts[reason] = excluded_counts.get(reason, 0) + 1

    # Collect valid per-sensor log observations
    raw_entries: list[tuple[int, int, str, int, str, float, float, float]] = []
    # (sensor_key, dev_id, chip_name, instance, bin_path, raw_cx, raw_cy, raw_cz)
    distinct_dirs: set[str] = set()
    valid_bin_paths: set[str] = set()

    for rec in records:
        wmm = rec.wmm
        min_r = MIN_RADIUS_RATIO * wmm.h_mg
        max_r = MAX_RADIUS_RATIO * wmm.h_mg
        for res in rec.results:
            if res.raw_cz_mg is None:
                _exclude("missing WMM Z")
                continue
            if res.yaw_coverage_deg < LOW_COVERAGE_DEG:
                _exclude(f"low yaw coverage (<{LOW_COVERAGE_DEG}°)")
                continue
            if not (min_r <= res.radius_mg <= max_r):
                _exclude("degenerate radius")
                continue
            sensor_key = res.dev_id if res.dev_id else -(res.instance + 1)
            raw_entries.append(
                (
                    sensor_key,
                    res.dev_id,
                    res.chip_name,
                    res.instance,
                    rec.bin_path,
                    res.raw_cx_mg,
                    res.raw_cy_mg,
                    res.raw_cz_mg,
                )
            )
            distinct_dirs.add(_extract_dive_group(rec.bin_path))
            valid_bin_paths.add(rec.bin_path)

    grouped_by_dir = len(distinct_dirs) >= 2
    all_group_keys = sorted(
        distinct_dirs if grouped_by_dir else {os.path.splitext(os.path.basename(p))[0] for p in valid_bin_paths}
    )
    label_map = _format_group_labels(all_group_keys) if grouped_by_dir else {k: k[:16] for k in all_group_keys}

    by_sensor: dict[int, list[tuple[int, str, int, str, float, float, float]]] = {}
    for sensor_key, dev_id, chip_name, inst, bin_path, rcx, rcy, rcz in raw_entries:
        by_sensor.setdefault(sensor_key, []).append((dev_id, chip_name, inst, bin_path, rcx, rcy, rcz))

    sensors: list[SensorYzAnalysis] = []
    for sensor_key, items in by_sensor.items():
        dev_id = items[0][0]
        chip_name = items[0][1]
        inst_counts = Counter(item[2] for item in items)
        primary_inst = inst_counts.most_common(1)[0][0]
        instance_label = f"MAG{primary_inst}"

        log_points: list[CrossDivePoint] = []
        grouped: dict[str, list[CrossDivePoint]] = {}
        for _, _, _, bin_path, rcx, rcy, rcz in items:
            gkey = _extract_dive_group(bin_path) if grouped_by_dir else os.path.splitext(os.path.basename(bin_path))[0]
            pt = CrossDivePoint(
                group_key=gkey,
                label=label_map.get(gkey, gkey),
                raw_cx_mg=rcx,
                raw_cy_mg=rcy,
                raw_cz_mg=rcz,
                bin_path=bin_path,
            )
            log_points.append(pt)
            grouped.setdefault(gkey, []).append(pt)

        if len(grouped) < 2:
            continue

        group_points: list[CrossDivePoint] = []
        for gkey in sorted(grouped.keys()):
            gpts = grouped[gkey]
            group_points.append(
                CrossDivePoint(
                    group_key=gkey,
                    label=label_map.get(gkey, gkey),
                    raw_cx_mg=float(np.median([p.raw_cx_mg for p in gpts])),
                    raw_cy_mg=float(np.median([p.raw_cy_mg for p in gpts])),
                    raw_cz_mg=float(np.median([p.raw_cz_mg for p in gpts])),
                )
            )

        xs = np.array([p.raw_cx_mg for p in group_points], dtype=float)
        ys = np.array([p.raw_cy_mg for p in group_points], dtype=float)
        zs = np.array([p.raw_cz_mg for p in group_points], dtype=float)

        pca_var_pct: tuple[float, float, float] | None = None
        if len(group_points) >= 3:
            pts3 = np.column_stack([xs, ys, zs])
            pts3_c = pts3 - np.mean(pts3, axis=0)
            _, sing_vals, vt = np.linalg.svd(pts3_c, full_matrices=False)
            var_vals = sing_vals * sing_vals
            total_var = float(np.sum(var_vals))
            if total_var > 1e-9:
                pcts = 100.0 * var_vals / total_var
                pca_var_pct = (float(pcts[0]), float(pcts[1]), float(pcts[2]))
                normal_vec = vt[2].copy()
                # Orient normal so its largest-magnitude component is positive for stable display
                if normal_vec[int(np.argmax(np.abs(normal_vec)))] < 0.0:
                    normal_vec = -normal_vec
                pca_normal: tuple[float, float, float] | None = (
                    float(normal_vec[0]),
                    float(normal_vec[1]),
                    float(normal_vec[2]),
                )
            else:
                pca_normal = None
        else:
            pca_normal = None

        planes = {
            "YZ": _fit_plane_shift("YZ", "Y", "Z", ys, zs),
            "XY": _fit_plane_shift("XY", "X", "Y", xs, ys),
            "XZ": _fit_plane_shift("XZ", "X", "Z", xs, zs),
        }
        yz_fit = planes["YZ"]

        sensors.append(
            SensorYzAnalysis(
                sensor_key=sensor_key,
                dev_id=dev_id,
                chip_name=chip_name,
                instance_label=instance_label,
                n_logs=len(log_points),
                n_groups=len(group_points),
                group_points=group_points,
                log_points=log_points,
                center_y_mg=yz_fit.center_h_mg,
                center_z_mg=yz_fit.center_v_mg,
                ptp_y_mg=yz_fit.ptp_h_mg,
                ptp_z_mg=yz_fit.ptp_v_mg,
                rms_spread_yz_mg=yz_fit.rms_spread_mg,
                has_circle_fit=yz_fit.has_circle_fit,
                radius_mg=yz_fit.radius_mg,
                radial_rms_mg=yz_fit.radial_rms_mg,
                pca_var_pct=pca_var_pct,
                dy_mg=yz_fit.dh_mg,
                dz_mg=yz_fit.dv_mg,
                theta_deg=yz_fit.theta_deg,
                center_x_mg=float(np.mean(xs)),
                ptp_x_mg=float(np.ptp(xs)),
                pca_normal=pca_normal,
                planes=planes,
            )
        )

    # Sort sensors by instance label (MAG0, MAG1, ...) then dev_id
    sensors.sort(key=lambda s: (s.instance_label, s.dev_id))

    pairwise: list[PairwiseSensorMetrics] = []
    for idx_a in range(len(sensors)):
        for idx_b in range(idx_a + 1, len(sensors)):
            sa, sb = sensors[idx_a], sensors[idx_b]
            map_a = {pt.group_key: i for i, pt in enumerate(sa.group_points)}
            map_b = {pt.group_key: i for i, pt in enumerate(sb.group_points)}
            shared = sorted(set(map_a) & set(map_b))
            if len(shared) < 3:
                continue
            ia = [map_a[k] for k in shared]
            ib = [map_b[k] for k in shared]
            xa = np.array([sa.group_points[i].raw_cx_mg for i in ia], dtype=float)
            xb = np.array([sb.group_points[i].raw_cx_mg for i in ib], dtype=float)
            ya, za = sa.dy_mg[ia], sa.dz_mg[ia]
            yb, zb = sb.dy_mg[ib], sb.dz_mg[ib]

            r_x = _safe_pearson(xa, xb)
            r_y = _safe_pearson(ya, yb)
            r_z = _safe_pearson(za, zb)
            slope_x = _safe_slope(xa, xb)
            slope_y = _safe_slope(ya, yb)
            slope_z = _safe_slope(za, zb)

            radius_ratio: float | None = None
            mean_phase_diff: float | None = None
            if sa.has_circle_fit and sb.has_circle_fit and sa.radius_mg and sb.radius_mg:
                radius_ratio = sa.radius_mg / sb.radius_mg
                dtheta = (sa.theta_deg[ia] - sb.theta_deg[ib] + 180.0) % 360.0 - 180.0
                mean_phase_diff = float(np.mean(np.abs(dtheta)))

            pairwise.append(
                PairwiseSensorMetrics(
                    sensor_a_label=f"{sa.instance_label} ({sa.chip_name.split()[0]})",
                    sensor_b_label=f"{sb.instance_label} ({sb.chip_name.split()[0]})",
                    n_shared=len(shared),
                    r_y=r_y,
                    r_z=r_z,
                    slope_y=slope_y,
                    slope_z=slope_z,
                    radius_ratio=radius_ratio,
                    mean_abs_phase_diff_deg=mean_phase_diff,
                    r_x=r_x,
                    slope_x=slope_x,
                )
            )

    return CrossDiveYzAnalysis(
        sensors=sensors,
        pairwise=pairwise,
        excluded_counts=excluded_counts,
        n_input_files=len(records),
        n_valid_logs=len(valid_bin_paths),
        n_groups=len(all_group_keys),
        grouped_by_dir=grouped_by_dir,
    )


def _format_plane_fit_cell(pfit: PlaneCircleFit) -> str:
    """Format one plane's circle fit or RMS spread for table display."""
    if pfit.has_circle_fit and pfit.radius_mg is not None and pfit.radial_rms_mg is not None:
        return f"R = {pfit.radius_mg:.1f} ± {pfit.radial_rms_mg:.1f}"
    return f"no circle (RMS {pfit.rms_spread_mg:.1f})"


def generate_yz_analysis_pdf(analysis: CrossDiveYzAnalysis, out_pdf: str) -> None:
    """Render and save the single-page Stage 2 cross-dive 3-plane (Y-Z, X-Y, X-Z) shift PDF."""
    plane_specs = [
        ("YZ", "Y–Z Plane (Roll / X-axis)"),
        ("XY", "X–Y Plane (Yaw / Z-axis & heading)"),
        ("XZ", "X–Z Plane (Pitch / Y-axis & vertical)"),
    ]

    fig = plt.figure(figsize=(14.8, 8.4))
    fig.patch.set_facecolor("white")

    gs = gridspec.GridSpec(
        2,
        3,
        height_ratios=[1.85, 0.95],
        hspace=0.26,
        wspace=0.25,
        left=0.055,
        right=0.98,
        top=0.77,
        bottom=0.065,
    )

    # Single shared half-span across all 3 planes for direct visual comparison
    max_extent = MIN_YZ_PLOT_HALF_SPAN_MG
    for plane_key, _ in plane_specs:
        for sensor in analysis.sensors:
            pfit = sensor.planes[plane_key]
            max_extent = max(
                max_extent,
                float(np.max(np.abs(pfit.dh_mg))),
                float(np.max(np.abs(pfit.dv_mg))),
            )
            if pfit.has_circle_fit and pfit.radius_mg is not None:
                max_extent = max(max_extent, pfit.radius_mg)
            if analysis.grouped_by_dir and sensor.log_points:
                coords = [_plane_raw_coords(p, plane_key) for p in sensor.log_points]
                ldh = np.array([c[0] - pfit.center_h_mg for c in coords], dtype=float)
                ldv = np.array([c[1] - pfit.center_v_mg for c in coords], dtype=float)
                max_extent = max(max_extent, float(np.max(np.abs(ldh))), float(np.max(np.abs(ldv))))

    half_span = max_extent * 1.28
    legend_handles: list = []
    legend_labels: list[str] = []

    for col, (plane_key, plane_title) in enumerate(plane_specs):
        ax = fig.add_subplot(gs[0, col])
        ax.set_facecolor("#fafafa")
        ax.axhline(0.0, color="#d1d5db", lw=0.9, zorder=0)
        ax.axvline(0.0, color="#d1d5db", lw=0.9, zorder=0)
        ax.grid(True, color="#e5e7eb", lw=0.6, zorder=0)

        panel_summary_bits: list[str] = []
        for idx, sensor in enumerate(analysis.sensors):
            color = SENSOR_COLORS[idx % len(SENSOR_COLORS)]
            pfit = sensor.planes[plane_key]

            if analysis.grouped_by_dir and sensor.log_points:
                coords = [_plane_raw_coords(p, plane_key) for p in sensor.log_points]
                ldh = np.array([c[0] - pfit.center_h_mg for c in coords], dtype=float)
                ldv = np.array([c[1] - pfit.center_v_mg for c in coords], dtype=float)
                ax.scatter(ldh, ldv, s=18, color=color, alpha=0.28, edgecolors="none", zorder=2)

            if pfit.has_circle_fit and pfit.radius_mg is not None:
                ax.add_patch(
                    Circle(
                        (0.0, 0.0),
                        pfit.radius_mg,
                        fill=False,
                        edgecolor=color,
                        linewidth=2.0,
                        alpha=0.9,
                        zorder=3,
                    )
                )
                panel_summary_bits.append(f"{sensor.instance_label} R={pfit.radius_mg:.0f}")
            else:
                panel_summary_bits.append(f"{sensor.instance_label} RMS={pfit.rms_spread_mg:.0f}")

            sc = ax.scatter(
                pfit.dh_mg,
                pfit.dv_mg,
                s=46,
                color=color,
                edgecolors="white",
                linewidths=0.8,
                zorder=5,
            )
            if col == 0:
                chip_short = sensor.chip_name.split()[0]
                dev_txt = f" [{sensor.dev_id}]" if sensor.dev_id else ""
                legend_handles.append(sc)
                legend_labels.append(f"{sensor.instance_label} {chip_short}{dev_txt}")

        # Connector lines between paired sensor points for the same dive group
        if len(analysis.sensors) == 2:
            sa, sb = analysis.sensors[0], analysis.sensors[1]
            pa, pb = sa.planes[plane_key], sb.planes[plane_key]
            if pa.has_circle_fit or pb.has_circle_fit:
                map_a = {pt.group_key: i for i, pt in enumerate(sa.group_points)}
                map_b = {pt.group_key: i for i, pt in enumerate(sb.group_points)}
                for gkey in sorted(set(map_a) & set(map_b)):
                    ia, ib = map_a[gkey], map_b[gkey]
                    ax.plot(
                        [pa.dh_mg[ia], pb.dh_mg[ib]],
                        [pa.dv_mg[ia], pb.dv_mg[ib]],
                        color="#6b7280",
                        linestyle=":",
                        linewidth=0.9,
                        alpha=0.6,
                        zorder=1,
                    )
                    if pa.has_circle_fit and pb.has_circle_fit:
                        ra = math.hypot(pa.dh_mg[ia], pa.dv_mg[ia])
                        rb = math.hypot(pb.dh_mg[ib], pb.dv_mg[ib])
                        inner = (pb.dh_mg[ib], pb.dv_mg[ib]) if ra >= rb else (pa.dh_mg[ia], pa.dv_mg[ia])
                        ax.plot([0.0, inner[0]], [0.0, inner[1]], color="#9ca3af", linewidth=0.65, alpha=0.5, zorder=1)

        ax.scatter([0.0], [0.0], marker="+", s=80, color="#111827", linewidths=1.4, zorder=6)

        # Annotate dive-group labels on the widest-spread sensor in this plane
        label_sensor = max(analysis.sensors, key=lambda s: s.planes[plane_key].rms_spread_mg)
        lfit = label_sensor.planes[plane_key]
        ax.set_xlim(-half_span, half_span)
        ax.set_ylim(-half_span, half_span)
        ax.set_aspect("equal", adjustable="box")

        n_lbl = len(label_sensor.group_points)
        anchor_x = np.array([float(lfit.dh_mg[i]) for i in range(n_lbl)], dtype=float)
        anchor_y = np.array([float(lfit.dv_mg[i]) for i in range(n_lbl)], dtype=float)
        label_tx = np.zeros(n_lbl, dtype=float)
        label_ty = np.zeros(n_lbl, dtype=float)
        label_hw = np.zeros(n_lbl, dtype=float)
        label_hh = np.full(n_lbl, 0.040 * half_span, dtype=float)

        for i, pt in enumerate(label_sensor.group_points):
            dist = math.hypot(anchor_x[i], anchor_y[i])
            if dist > 1e-6:
                ux, uy = anchor_x[i] / dist, anchor_y[i] / dist
            else:
                ang = 2.0 * math.pi * i / max(n_lbl, 1)
                ux, uy = math.cos(ang), math.sin(ang)
            offset = 0.12 * half_span
            label_tx[i] = anchor_x[i] + ux * offset
            label_ty[i] = anchor_y[i] + uy * offset
            label_hw[i] = max(0.088, 0.0155 * len(pt.label)) * half_span

        dot_xs = np.concatenate([s.planes[plane_key].dh_mg for s in analysis.sensors])
        dot_ys = np.concatenate([s.planes[plane_key].dv_mg for s in analysis.sensors])
        dot_pad = 0.032 * half_span
        pad_x = 0.024 * half_span
        pad_y = 0.018 * half_span

        for _ in range(30):
            moved = False
            for i in range(n_lbl):
                for j in range(i + 1, n_lbl):
                    dx = label_tx[j] - label_tx[i]
                    dy = label_ty[j] - label_ty[i]
                    ov_x = (label_hw[i] + label_hw[j] + pad_x) - abs(dx)
                    ov_y = (label_hh[i] + label_hh[j] + pad_y) - abs(dy)
                    if ov_x > 0.0 and ov_y > 0.0:
                        moved = True
                        mean_abs_x = 0.5 * (abs(anchor_x[i]) + abs(anchor_x[j]))
                        mean_abs_y = 0.5 * (abs(anchor_y[i]) + abs(anchor_y[j]))
                        prefer_x = ov_x <= ov_y * (1.25 if mean_abs_y > mean_abs_x else 0.85)
                        if prefer_x:
                            if abs(dx) < 1e-6:
                                sign = (
                                    1.0
                                    if (
                                        anchor_x[j] >= anchor_x[i]
                                        if abs(anchor_x[j] - anchor_x[i]) > 1e-6
                                        else (j % 2 == 0)
                                    )
                                    else -1.0
                                )
                            else:
                                sign = 1.0 if dx > 0.0 else -1.0
                            shift = 0.52 * ov_x * sign
                            label_tx[i] -= shift
                            label_tx[j] += shift
                        else:
                            if abs(dy) < 1e-6:
                                sign = (
                                    1.0
                                    if (
                                        anchor_y[j] >= anchor_y[i]
                                        if abs(anchor_y[j] - anchor_y[i]) > 1e-6
                                        else (j % 2 == 0)
                                    )
                                    else -1.0
                                )
                            else:
                                sign = 1.0 if dy > 0.0 else -1.0
                            shift = 0.52 * ov_y * sign
                            label_ty[i] -= shift
                            label_ty[j] += shift

            for i in range(n_lbl):
                for k in range(len(dot_xs)):
                    dx = label_tx[i] - float(dot_xs[k])
                    dy = label_ty[i] - float(dot_ys[k])
                    ov_x = (label_hw[i] + dot_pad) - abs(dx)
                    ov_y = (label_hh[i] + dot_pad) - abs(dy)
                    if ov_x > 0.0 and ov_y > 0.0:
                        moved = True
                        if ov_x < ov_y:
                            label_tx[i] += 0.35 * ov_x * (1.0 if dx >= 0.0 else -1.0)
                        else:
                            label_ty[i] += 0.35 * ov_y * (1.0 if dy >= 0.0 else -1.0)

            for i in range(n_lbl):
                lim_x = max(0.2 * half_span, 0.96 * half_span - label_hw[i])
                lim_y = max(0.2 * half_span, 0.96 * half_span - label_hh[i])
                label_tx[i] = max(-lim_x, min(lim_x, label_tx[i]))
                label_ty[i] = max(-lim_y, min(lim_y, label_ty[i]))

            if not moved:
                break

        for i, pt in enumerate(label_sensor.group_points):
            ax.annotate(
                pt.label,
                xy=(anchor_x[i], anchor_y[i]),
                xytext=(label_tx[i], label_ty[i]),
                ha="center",
                va="center",
                fontsize=7.0,
                color="#1f2937",
                arrowprops=dict(arrowstyle="-", color="#9ca3af", lw=0.65, shrinkA=2, shrinkB=4),
                zorder=7,
            )

        ax.set_xlabel(f"Centered Δ{lfit.axis_h} (mG)", fontsize=9.2)
        ax.set_ylabel(f"Centered Δ{lfit.axis_v} (mG)", fontsize=9.2)
        ax.tick_params(labelsize=8.0)
        ax.set_title(
            f"{plane_title}\n{'  |  '.join(panel_summary_bits)} mG",
            fontsize=9.8,
            pad=8,
        )

    if legend_handles:
        fig.legend(
            legend_handles,
            legend_labels,
            loc="upper center",
            bbox_to_anchor=(0.5, 0.875),
            ncol=min(len(analysis.sensors), 2),
            fontsize=8.6,
            frameon=True,
            facecolor="white",
            edgecolor="#d1d5db",
            framealpha=0.95,
        )

    # Bottom summary table spanning all 3 columns
    ax_tbl = fig.add_subplot(gs[1, :])
    ax_tbl.axis("off")

    n_sens = len(analysis.sensors)
    col_labels = ["Metric"] + [f"{s.instance_label} ({s.chip_name.split()[0]})" for s in analysis.sensors]
    col_widths = [0.28] + [0.72 / n_sens] * n_sens
    rows: list[list[str]] = [
        ["Device ID"] + [str(s.dev_id) if s.dev_id else "Unknown" for s in analysis.sensors],
        ["Valid groups / logs"] + [f"{s.n_groups} / {s.n_logs}" for s in analysis.sensors],
        ["Raw spread ΔX × ΔY × ΔZ (mG)"]
        + [f"{s.ptp_x_mg:.1f} × {s.ptp_y_mg:.1f} × {s.ptp_z_mg:.1f}" for s in analysis.sensors],
        ["Y–Z fit (mG)"] + [_format_plane_fit_cell(s.planes["YZ"]) for s in analysis.sensors],
        ["X–Y fit (mG)"] + [_format_plane_fit_cell(s.planes["XY"]) for s in analysis.sensors],
        ["X–Z fit (mG)"] + [_format_plane_fit_cell(s.planes["XZ"]) for s in analysis.sensors],
        ["3D PCA variance (%)"]
        + [
            f"{s.pca_var_pct[0]:.1f} / {s.pca_var_pct[1]:.1f} / {s.pca_var_pct[2]:.1f}"
            if s.pca_var_pct is not None
            else "n/a"
            for s in analysis.sensors
        ],
        ["PCA plane normal (nX, nY, nZ)"]
        + [
            f"({s.pca_normal[0]:+.2f}, {s.pca_normal[1]:+.2f}, {s.pca_normal[2]:+.2f})"
            if s.pca_normal is not None
            else "n/a"
            for s in analysis.sensors
        ],
    ]

    tbl = ax_tbl.table(
        cellText=rows,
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

    group_word = "dive groups" if analysis.grouped_by_dir else "logs"
    subtitle_parts = [
        f"Raw uncalibrated body-level offset minus plane center ({analysis.n_groups} {group_word}, {analysis.n_valid_logs} valid logs)"
    ]
    if analysis.pairwise:
        pw = analysis.pairwise[0]
        pw_bits: list[str] = []
        if pw.r_x is not None:
            pw_bits.append(f"r_X={pw.r_x:+.2f}")
        if pw.r_y is not None:
            pw_bits.append(f"r_Y={pw.r_y:+.2f}")
        if pw.r_z is not None:
            pw_bits.append(f"r_Z={pw.r_z:+.2f}")
        if pw.radius_ratio is not None:
            pw_bits.append(f"Y–Z R ratio={pw.radius_ratio:.2f}×")
        if pw.mean_abs_phase_diff_deg is not None:
            pw_bits.append(f"mean |Δθ|={pw.mean_abs_phase_diff_deg:.1f}°")
        if pw_bits:
            subtitle_parts.append(" | ".join(pw_bits))

    fig.suptitle(
        "Cross-Dive Raw 3D Hard-Iron Shift Analysis (Y–Z, X–Y, X–Z)",
        fontsize=14.0,
        fontweight="bold",
        y=0.965,
    )
    fig.text(0.5, 0.918, "\n".join(subtitle_parts), ha="center", va="center", fontsize=8.9, color="#374151")

    footer_bits: list[str] = []
    if analysis.grouped_by_dir:
        footer_bits.append("Faint dots = individual logs; bold markers = dive-group medians")
    if analysis.excluded_counts:
        excl_str = ", ".join(f"{cnt} {reason}" for reason, cnt in sorted(analysis.excluded_counts.items()))
        footer_bits.append(f"Excluded sensor entries: {excl_str}")
    if footer_bits:
        fig.text(0.5, 0.024, "  |  ".join(footer_bits), ha="center", va="center", fontsize=7.9, color="#4b5563")

    out_dir = os.path.dirname(out_pdf)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    fig.savefig(out_pdf)
    plt.close(fig)


def _print_yz_analysis_summary(analysis: CrossDiveYzAnalysis) -> None:
    """Print Stage 2 cross-dive 3-plane shift analysis summary to stdout."""
    print()
    group_kind = "dive groups" if analysis.grouped_by_dir else "logs"
    print(f"Cross-Dive Raw 3D Shift Analysis ({analysis.n_groups} {group_kind}, {analysis.n_valid_logs} valid logs)")
    if analysis.excluded_counts:
        excl_str = ", ".join(f"{cnt} {reason}" for reason, cnt in sorted(analysis.excluded_counts.items()))
        print(f"  Excluded entries: {excl_str}")

    headers = ("Sensor", "DevID", "Grp/Log", "Spread XxYxZ", "Y-Z Fit", "X-Y Fit", "X-Z Fit", "PCA %", "Normal")
    rows: list[tuple[str, ...]] = []
    for s in analysis.sensors:
        pca_txt = (
            f"{s.pca_var_pct[0]:.0f}/{s.pca_var_pct[1]:.0f}/{s.pca_var_pct[2]:.0f}"
            if s.pca_var_pct is not None
            else "n/a"
        )
        norm_txt = (
            f"({s.pca_normal[0]:+.2f},{s.pca_normal[1]:+.2f},{s.pca_normal[2]:+.2f})"
            if s.pca_normal is not None
            else "n/a"
        )
        rows.append(
            (
                f"{s.instance_label} {s.chip_name.split()[0]}",
                str(s.dev_id),
                f"{s.n_groups}/{s.n_logs}",
                f"{s.ptp_x_mg:.0f}x{s.ptp_y_mg:.0f}x{s.ptp_z_mg:.0f}",
                _format_plane_fit_cell(s.planes["YZ"]),
                _format_plane_fit_cell(s.planes["XY"]),
                _format_plane_fit_cell(s.planes["XZ"]),
                pca_txt,
                norm_txt,
            )
        )
    if rows:
        widths = [max(len(h), max(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
        sep = "  ".join("-" * w for w in widths)
        print("  " + "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
        print("  " + sep)
        for row in rows:
            print("  " + "  ".join(row[i].ljust(widths[i]) for i in range(len(headers))))

    for pw in analysis.pairwise:
        parts = [f"n={pw.n_shared}"]
        if pw.r_x is not None:
            parts.append(f"r_X={pw.r_x:+.3f}")
        if pw.r_y is not None:
            parts.append(f"r_Y={pw.r_y:+.3f}")
        if pw.r_z is not None:
            parts.append(f"r_Z={pw.r_z:+.3f}")
        if pw.slope_x is not None:
            parts.append(f"dX ratio={pw.slope_x:.2f}x")
        if pw.slope_y is not None:
            parts.append(f"dY ratio={pw.slope_y:.2f}x")
        if pw.slope_z is not None:
            parts.append(f"dZ ratio={pw.slope_z:.2f}x")
        if pw.radius_ratio is not None:
            parts.append(f"Y-Z R ratio={pw.radius_ratio:.2f}x")
        if pw.mean_abs_phase_diff_deg is not None:
            parts.append(f"mean |dTheta|={pw.mean_abs_phase_diff_deg:.1f}°")
        print(f"  Pair {pw.sensor_a_label} vs {pw.sensor_b_label}: {', '.join(parts)}")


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
        "--output_dir",
        dest="output_dir",
        default=None,
        help="Optional directory to write generated PDFs into (default: per-dive next to each .BIN; 3-plane analysis in cwd)",
    )
    parser.add_argument(
        "--analyze",
        action="store_true",
        help="After per-dive reports, analyze raw Y-Z, X-Y, and X-Z hard-iron shifts across dives and write a summary 3-plane PDF (requires >= 2 .BIN files)",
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
    stage1_records: list[Stage1FileRecord] = []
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
                    wmm_z_mg=wmm.z_mg,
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
        stage1_records.append(Stage1FileRecord(bin_path=bin_file, wmm=wmm, results=results))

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

    if args.analyze:
        if len(files) < 2:
            print("Skipping --analyze: requires at least 2 .BIN files.")
        else:
            analysis = analyze_cross_dive_yz(stage1_records)
            if not analysis.sensors:
                excl_str = ", ".join(f"{cnt} {reason}" for reason, cnt in sorted(analysis.excluded_counts.items()))
                suffix = f" (excluded: {excl_str})" if excl_str else ""
                print(f"Skipping --analyze: fewer than 2 valid dive groups/logs after filtering{suffix}.")
            else:
                yz_pdf = compute_analysis_pdf_path(args.output_dir)
                generate_yz_analysis_pdf(analysis, yz_pdf)
                print(f"Wrote {yz_pdf}")
                _print_yz_analysis_summary(analysis)

    return 0 if n_ok > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
