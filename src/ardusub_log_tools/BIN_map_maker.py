#!/usr/bin/env python3

"""
Read BIN files and build Leaflet (interactive HTML) maps from GPS coordinates.

By default, read these messages and draw them bottom-to-top:
    GPS -- sensor data received by ArduSub, light grey line
    POS -- the filtered position estimate, blue line

With --combine, overlay all input BIN files on a single combined_asl_map.html
in the current working directory (defaulting to POS only, one color per file,
with an interactive layer switcher).

Supports segments (except with --combine).

See dataflash/GPS.md and dataflash/POS.md for message details.
"""

import argparse
import html
import math
import os
from statistics import median

import folium
import pandas as pd

from ardusub_log_tools import util
from ardusub_log_tools.map_maker import MapMaker, add_map_maker_args
from ardusub_log_tools.segment_reader import add_segment_args, choose_reader_list

# The list order is also the z-order in the map
GPS_MSG_TYPES = ["GPS", "POS"]
GPS_MSG_COLORS = ["#999999", "#0000AA"]

# Bright, high-contrast qualitative palette tailored for dark satellite water
COMBINE_COLORS = [
    "#00FFFF",  # cyan
    "#FFD700",  # gold/yellow
    "#FF00FF",  # magenta
    "#FF8C00",  # orange
    "#7CFC00",  # lawn green
    "#FF4500",  # orange red
    "#87CEFA",  # light sky blue
    "#FFFFFF",  # white
    "#FF69B4",  # hot pink
    "#ADFF2F",  # green yellow
    "#BA55D3",  # medium orchid
    "#FFA07A",  # light salmon
]


def _is_valid_coord(lat, lng) -> bool:
    """Return True if (lat, lng) is a valid non-zero, non-Null-Island coordinate."""
    if lat is None or lng is None:
        return False
    if math.isnan(lat) or math.isnan(lng):
        return False
    if abs(lat) > 90 or abs(lng) > 180:
        return False
    if lat == 0 or lng == 0:
        return False
    if abs(lat) < 0.01 and abs(lng) < 0.01:
        return False
    return True


def _compute_labels(paths: list[str]) -> list[str]:
    """Return relative labels stripped of any shared parent directory prefix."""
    norm_paths = [os.path.normpath(p) for p in paths]
    if not norm_paths:
        return []
    try:
        common_dir = os.path.commonpath([os.path.dirname(p) for p in norm_paths])
    except ValueError:
        return norm_paths
    if common_dir and common_dir != ".":
        return [os.path.relpath(p, common_dir) for p in norm_paths]
    return norm_paths


def _read_bin_tables(reader, hdop_max: float) -> dict[str, list[dict]]:
    tables: dict[str, list[dict]] = {}

    for msg in reader:
        msg_type = msg.get_type()
        data = msg.to_dict()

        if msg_type == "GPS":
            if data["HDop"] > hdop_max:
                continue
            if not _is_valid_coord(data["Lat"], data["Lng"]):
                continue
        elif msg_type == "POS":
            if not _is_valid_coord(data["Lat"], data["Lng"]):
                continue
        else:
            continue

        if msg_type not in tables:
            print(f"Good {msg_type} messages in {reader.name}")
            tables[msg_type] = []

        tables[msg_type].append(data)

    return tables


def build_map_from_BIN(reader, outfile, verbose, center, zoom, hdop_max):
    tables = _read_bin_tables(reader, hdop_max)

    mm = MapMaker(verbose, center, zoom)

    for msg_type, msg_color in zip(GPS_MSG_TYPES, GPS_MSG_COLORS):
        if msg_type in tables and len(tables[msg_type]):
            # Build a dataframe with just the Lat and Lng columns
            df = pd.DataFrame(tables[msg_type])
            df = df[["Lat", "Lng"]]
            mm.add_df(df, "Lat", "Lng", msg_color)

    mm.write(outfile)


def build_combined_map_from_BINs(readers, outfile, verbose, center, zoom, hdop_max, msg_types):
    ordered_types = [t for t in GPS_MSG_TYPES if t in msg_types] + [t for t in msg_types if t not in GPS_MSG_TYPES]

    entries: list[tuple[str, dict[str, list[dict]]]] = []
    for reader in readers:
        tables = _read_bin_tables(reader, hdop_max)
        if any(tables.get(t) for t in ordered_types):
            entries.append((reader.name, tables))

    if not entries:
        print("Nothing to write")
        return

    labels = _compute_labels([path for path, _ in entries])

    resolved_center = list(center)
    all_lats: list[float] = []
    all_lons: list[float] = []
    for _, tables in entries:
        for msg_type in ordered_types:
            for row in tables.get(msg_type, []):
                all_lats.append(row["Lat"])
                all_lons.append(row["Lng"])
    if resolved_center[0] is None:
        resolved_center[0] = float(median(all_lats))
    if resolved_center[1] is None:
        resolved_center[1] = float(median(all_lons))

    mm = MapMaker(verbose, resolved_center, zoom)

    for idx, ((_, tables), label) in enumerate(zip(entries, labels)):
        color = COMBINE_COLORS[idx % len(COMBINE_COLORS)]
        total_pts = sum(len(tables.get(t, [])) for t in ordered_types)
        print(f"  {color}: {label} ({total_pts} points)")

        layer_name = (
            f'<span style="display:inline-block;width:12px;height:12px;'
            f"background:{color};margin-right:6px;border-radius:2px;"
            f'vertical-align:middle;"></span>{html.escape(label)}'
        )
        fg = folium.FeatureGroup(name=layer_name)

        for msg_type in ordered_types:
            rows = tables.get(msg_type)
            if not rows:
                continue
            df = pd.DataFrame(rows)[["Lat", "Lng"]]
            if len(ordered_types) > 1 and msg_type == "GPS":
                opacity = 0.6
                dash_array = "4, 4"
                tooltip = f"{label} ({msg_type})"
            else:
                opacity = 1.0
                dash_array = None
                tooltip = f"{label} ({msg_type})" if len(ordered_types) > 1 else label
            mm.add_df(
                df,
                "Lat",
                "Lng",
                color,
                weight=2,
                opacity=opacity,
                dash_array=dash_array,
                tooltip=tooltip,
                layer=fg,
            )

        fg.add_to(mm.m)

    folium.LayerControl(collapsed=False).add_to(mm.m)
    mm.write(outfile)


def main():
    parser = argparse.ArgumentParser(formatter_class=argparse.RawDescriptionHelpFormatter, description=__doc__)
    add_segment_args(parser, ".BIN")
    add_map_maker_args(parser)
    parser.add_argument("--types", default=None, help="comma separated list of message types")
    parser.add_argument(
        "--hdop-max",
        default=100.0,
        type=float,
        help="reject GPS messages where hdop exceeds this limit, default 100.0 (no limit)",
    )
    parser.add_argument(
        "--combine",
        action="store_true",
        help="overlay all BIN files on a single combined_asl_map.html in the current directory",
    )
    args = parser.parse_args()

    if args.combine and (args.all or args.keep or args.segments):
        parser.error("--combine cannot be used with --all, --keep, or --segments")

    if args.types is None:
        msg_types = ["POS"] if args.combine else GPS_MSG_TYPES
    else:
        msg_types = [t.strip() for t in args.types.upper().split(",") if t.strip()]

    readers = choose_reader_list(args, msg_types, ".BIN")

    if args.combine:
        build_combined_map_from_BINs(
            readers, "combined_asl_map.html", args.verbose, [args.lat, args.lon], args.zoom, args.hdop_max, msg_types
        )
    else:
        print("GPS: GPS_INPUT received, light grey line")
        print("POS: EKF output, blue line")

        for reader in readers:
            outfile = util.get_outfile_name(reader.name, suffix="_map", ext=".html")
            build_map_from_BIN(reader, outfile, args.verbose, [args.lat, args.lon], args.zoom, args.hdop_max)


if __name__ == "__main__":
    main()
