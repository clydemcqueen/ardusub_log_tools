# Run tests:
# python -m pytest

# Run tests and show captured stdout:
# python -m pytest -rP

# Run a particular test:
# python -m pytest -rP testing/test_tools.py::TestTools::test_add_rate_field

import os

import pytest

from ardusub_log_tools import (
    BIN_ekf_status,
    BIN_explode,
    BIN_extract_files,
    BIN_graph_alt,
    BIN_info,
    BIN_map_maker,
    BIN_merge,
    BIN_param,
    BIN_plot_local,
    BIN_plot_surftrak,
    BIN_plot_transect,
    BIN_timeline,
    map_maker,
    mcap_channels,
    mcap_dump_logs,
    mcap_explode_extension_logs,
    mcap_map_maker,
    mcap_merge,
    mcap_plot_local,
    mcap_strip_video,
    mcap_to_tlog,
    mcap_wl_ugps_acoustic_info,
    show_types,
    table_types,
    tlog_bad_data,
    tlog_info,
    tlog_map_maker,
    tlog_merge,
    tlog_param,
    tlog_plot_local,
    tlog_scan,
    tlog_timeline,
    util,
)
from ardusub_log_tools.file_reader import FileReader
from ardusub_log_tools.segment_reader import Segment, SegmentFormatException, SegmentReader, parse_segment


class TestTools:
    def test_dataflash_merge(self):
        tool = BIN_merge.DataflashLogReader("testing/small2.BIN", ["VIBE"], 10000, 10000, False, False, -1.0, -1.0)
        tool.read()
        tool.write_merged_csv_file()
        if os.path.exists("testing/small2_asl_merged.csv"):
            os.remove("testing/small2_asl_merged.csv")

    def test_dataflash_merge_rate(self):
        tool = BIN_merge.DataflashLogReader(
            "testing/small2.BIN", ["RFND", "PARM"], 10000, 10000, False, False, -1.0, -1.0
        )
        tool.read()
        # Populate cached DataFrame beforehand to verify add_rate_field invalidates _df
        assert "RFND.rate" not in tool.tables["RFND"].get_dataframe(False).columns

        tool.add_rate_field()

        rfnd_df = tool.tables["RFND"].get_dataframe(False)
        assert "RFND.rate" in rfnd_df.columns
        mid = len(rfnd_df) // 2
        assert pytest.approx(20.0, rel=0.1) == rfnd_df["RFND.rate"].iloc[mid]

        parm_df = tool.tables["PARM"].get_dataframe(False)
        assert "PARM.rate" in parm_df.columns

    def test_bin_explode_rate_cli(self, tmp_path, monkeypatch):
        import shutil
        import sys

        import pandas as pd

        bin_copy = tmp_path / "small2.BIN"
        shutil.copy("testing/small2.BIN", bin_copy)
        monkeypatch.setattr(sys, "argv", ["BIN_explode.py", "--rate", "--types", "RFND", str(bin_copy)])
        BIN_explode.main()

        rfnd_csv = tmp_path / "small2_asl_RFND.csv"
        assert rfnd_csv.is_file()
        df = pd.read_csv(rfnd_csv)
        assert "RFND.rate" in df.columns

    def test_tlog_map_maker(self):
        tlog_map_maker.build_map_from_tlog(
            FileReader("testing/small.tlog", ["GLOBAL_POSITION_INT"]),
            "testing/small.html",
            False,
            [None, None],
            18,
            10.0,
        )

    def test_tlog_map_maker_segment(self):
        segment_reader = SegmentReader(
            Segment(1683220544, 1683220546, "segment99"),
            FileReader("testing/small.tlog", ["GLOBAL_POSITION_INT"]),
            None,
        )
        tlog_map_maker.build_map_from_tlog(segment_reader, "testing/segment99.html", False, [None, None], 18, 10.0)

    def test_nmea_map_maker(self):
        map_maker.build_map_from_txt("testing/nmea_log.txt", "testing/nmea_log.html", False, [None, None], 18)

    def test_map_maker_tiles(self, tmp_path):
        outfile = tmp_path / "tiles_map.html"
        map_maker.MapMaker.build_map_from_txt(
            [(47.6062, -122.3321), (47.6070, -122.3330)],
            str(outfile),
            False,
            [None, None],
            18,
        )
        content = outfile.read_text(encoding="utf-8")
        assert "tile.openstreetmap.org" not in content
        assert "basemaps.cartocdn.com" not in content
        assert "L.control.layers" not in content
        assert "arcgisonline.com" in content
        assert '"maxNativeZoom": 19' in content

    def test_bin_map_maker_is_valid_coord(self):
        assert not BIN_map_maker._is_valid_coord(None, -122.0)
        assert not BIN_map_maker._is_valid_coord(48.0, None)
        assert not BIN_map_maker._is_valid_coord(float("nan"), -122.0)
        assert not BIN_map_maker._is_valid_coord(48.0, float("nan"))
        assert not BIN_map_maker._is_valid_coord(0.0, 0.0)
        assert not BIN_map_maker._is_valid_coord(0.0, -122.0)
        assert not BIN_map_maker._is_valid_coord(48.0, 0.0)
        assert not BIN_map_maker._is_valid_coord(0.005, -0.005)
        assert not BIN_map_maker._is_valid_coord(91.0, 0.0)
        assert not BIN_map_maker._is_valid_coord(0.0, 181.0)
        assert BIN_map_maker._is_valid_coord(48.078, -122.887)
        assert BIN_map_maker._is_valid_coord(47.63, -122.40)

    def test_bin_map_maker_compute_labels(self):
        assert BIN_map_maker._compute_labels([]) == []
        assert BIN_map_maker._compute_labels(["./dive1/a.BIN", "./dive2/b.BIN"]) == ["dive1/a.BIN", "dive2/b.BIN"]
        assert BIN_map_maker._compute_labels(["logs/a.BIN", "logs/b.BIN"]) == ["a.BIN", "b.BIN"]
        assert BIN_map_maker._compute_labels(["dir/a.BIN"]) == ["a.BIN"]
        assert BIN_map_maker._compute_labels(["/abs/dive1/a.BIN", "rel/dive2/b.BIN"]) == [
            "/abs/dive1/a.BIN",
            "rel/dive2/b.BIN",
        ]

    def test_bin_map_maker_combine(self, tmp_path):
        class FakeMsg:
            def __init__(self, msg_type, data):
                self._type = msg_type
                self._data = data

            def get_type(self):
                return self._type

            def to_dict(self):
                return self._data

        class FakeReader:
            def __init__(self, name, msgs):
                self.name = name
                self._msgs = msgs

            def __iter__(self):
                return iter(self._msgs)

        readers = [
            FakeReader(
                "./logs/dive1/00000001.BIN",
                [
                    FakeMsg("POS", {"Lat": 0.0, "Lng": 0.0}),
                    FakeMsg("POS", {"Lat": 0.002, "Lng": -0.002}),
                    FakeMsg("POS", {"Lat": float("nan"), "Lng": -122.0}),
                    FakeMsg("POS", {"Lat": 48.0780, "Lng": -122.8870}),
                    FakeMsg("POS", {"Lat": 48.0781, "Lng": -122.8871}),
                ],
            ),
            FakeReader(
                "./logs/dive2/00000002.BIN",
                [
                    FakeMsg("POS", {"Lat": 48.0782, "Lng": -122.8872}),
                    FakeMsg("POS", {"Lat": 48.0783, "Lng": -122.8873}),
                ],
            ),
            FakeReader(
                "./logs/sim/00000003.BIN",
                [
                    FakeMsg("POS", {"Lat": 47.6302, "Lng": -122.3982}),
                ],
            ),
            FakeReader("./logs/empty/00000004.BIN", []),
        ]

        outfile = tmp_path / "combined_asl_map.html"
        BIN_map_maker.build_combined_map_from_BINs(readers, str(outfile), False, [None, None], 18, 100.0, ["POS"])
        assert outfile.is_file()
        content = outfile.read_text(encoding="utf-8")

        # Median center should stay on the dive cluster (~48.078, -122.887), not pulled toward sim (~47.63)
        import re

        m = re.search(r"center:\s*\[([0-9.\-]+),\s*([0-9.\-]+)\]", content)
        assert m is not None
        center_lat, center_lon = float(m.group(1)), float(m.group(2))
        assert abs(center_lat - 48.0781) < 0.001
        assert abs(center_lon - (-122.8871)) < 0.001

        assert "dive1/00000001.BIN" in content
        assert "dive2/00000002.BIN" in content
        assert "sim/00000003.BIN" in content
        assert "empty/00000004.BIN" not in content
        assert BIN_map_maker.COMBINE_COLORS[0] in content
        assert BIN_map_maker.COMBINE_COLORS[1] in content
        assert BIN_map_maker.COMBINE_COLORS[2] in content
        assert '"weight": 2' in content
        assert '"collapsed": false' in content
        assert "L.control.layers" in content
        assert "bindTooltip" in content
        # Esri base layer has control=False, so base_layers should be empty
        assert "base_layers : {\n                }" in content

    def test_bin_map_maker_combine_gps_and_pos(self, tmp_path):
        class FakeMsg:
            def __init__(self, msg_type, data):
                self._type = msg_type
                self._data = data

            def get_type(self):
                return self._type

            def to_dict(self):
                return self._data

        class FakeReader:
            def __init__(self, name, msgs):
                self.name = name
                self._msgs = msgs

            def __iter__(self):
                return iter(self._msgs)

        readers = [
            FakeReader(
                "./dive1/00000001.BIN",
                [
                    FakeMsg("GPS", {"Lat": 48.0780, "Lng": -122.8870, "HDop": 1.0}),
                    FakeMsg("POS", {"Lat": 48.0781, "Lng": -122.8871}),
                ],
            )
        ]
        outfile = tmp_path / "combined_gps_pos.html"
        BIN_map_maker.build_combined_map_from_BINs(
            readers, str(outfile), False, [None, None], 18, 100.0, ["GPS", "POS"]
        )
        content = outfile.read_text(encoding="utf-8")
        assert '"dashArray": "4, 4"' in content
        assert '"opacity": 0.6' in content
        assert "00000001.BIN (GPS)" in content
        assert "00000001.BIN (POS)" in content

    def test_bin_map_maker_cli_combine_conflicts(self, monkeypatch):
        import sys

        monkeypatch.setattr(sys, "argv", ["BIN_map_maker.py", "--combine", "--all", "."])
        with pytest.raises(SystemExit) as exc:
            BIN_map_maker.main()
        assert exc.value.code != 0

    def test_bin_map_maker_cli_combine_writes_cwd(self, monkeypatch, tmp_path):
        import sys

        class FakeMsg:
            def __init__(self, msg_type, data):
                self._type = msg_type
                self._data = data

            def get_type(self):
                return self._type

            def to_dict(self):
                return self._data

        class FakeReader:
            def __init__(self, name, msgs):
                self.name = name
                self._msgs = msgs

            def __iter__(self):
                return iter(self._msgs)

        fake_readers = [
            FakeReader(
                str(tmp_path / "dive1" / "00000001.BIN"),
                [FakeMsg("POS", {"Lat": 48.078, "Lng": -122.887})],
            ),
            FakeReader(
                str(tmp_path / "dive2" / "00000002.BIN"),
                [FakeMsg("POS", {"Lat": 48.079, "Lng": -122.888})],
            ),
        ]

        captured_types = {}

        def fake_choose(args, types, ext):
            captured_types["types"] = types
            captured_types["ext"] = ext
            return fake_readers

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(BIN_map_maker, "choose_reader_list", fake_choose)
        monkeypatch.setattr(sys, "argv", ["BIN_map_maker.py", "--combine", "-r", "."])
        BIN_map_maker.main()

        assert captured_types == {"types": ["POS"], "ext": ".BIN"}
        assert (tmp_path / "combined_asl_map.html").is_file()
        assert not (tmp_path / "dive1" / "combined_asl_map.html").exists()

    def test_tlog_plot_local(self):
        tlog_plot_local.plot_local_position(
            FileReader("testing/small.tlog", tlog_plot_local.MSG_TYPES), "testing/small.pdf"
        )

    def test_tlog_plot_local_segment(self):
        segment_reader = SegmentReader(
            Segment(1683220544, 1683220546, "segment1"),
            FileReader("testing/small.tlog", tlog_plot_local.MSG_TYPES),
            None,
        )
        tlog_plot_local.plot_local_position(segment_reader, "testing/segment1.pdf")

    def test_tlog_types(self):
        tool = show_types.TypeFinder("testing/small.tlog")
        tool.read()

    def test_dataflash_types(self):
        tool = show_types.TypeFinder("testing/small2.BIN")
        tool.read()

    def test_bad_data(self):
        tool = tlog_bad_data.BadDataFinder("testing/small.tlog", True)
        tool.read()

    def test_tlog_info(self):
        tool = tlog_info.TelemetryLogInfo(FileReader("testing/small.tlog", tlog_info.MSG_TYPES))
        tool.read_and_report()

    def test_dataflash_info(self):
        tool = BIN_info.DataflashLogInfo("testing/small2.BIN")
        tool.read_and_report()

    def test_dataflash_info_file_messages(self, monkeypatch, capsys):
        class MockFileMsg:
            def __init__(self, name, off, length):
                self.FileName = name
                self.Offset = off
                self.Length = length

            def get_type(self):
                return "FILE"

        class MockMlog:
            def __init__(self, msgs):
                self.msgs = iter(msgs)

            def recv_match(self, blocking=False, type=None):
                return next(self.msgs, None)

        msgs = [
            MockFileMsg("@ROMFS/sensors/IMU_CAL", 0, 64),
            MockFileMsg("@ROMFS/sensors/IMU_CAL", 64, 32),
            MockFileMsg("sys_config.txt", 0, 100),
        ]
        monkeypatch.setattr("pymavlink.mavutil.mavlink_connection", lambda *args, **kwargs: MockMlog(msgs))
        tool = BIN_info.DataflashLogInfo("dummy.BIN")
        tool.read_and_report()
        captured = capsys.readouterr().out
        assert "3 FILE records, embedded files:" in captured
        assert "@ROMFS/sensors/IMU_CAL (96 bytes)" in captured
        assert "sys_config.txt (100 bytes)" in captured

    def test_dataflash_extract(self, tmp_path, monkeypatch):
        class MockFileMsg:
            def __init__(self, name, off, length):
                self.FileName = name
                self.Offset = off
                self.Length = length
                self.Data = b"x" * length

            def get_type(self):
                return "FILE"

        class MockMlog:
            def __init__(self, msgs):
                self.msgs = iter(msgs)

            def recv_match(self, blocking=False, type=None):
                return next(self.msgs, None)

        msgs = [
            MockFileMsg("@ROMFS/sensors/IMU_CAL", 0, 64),
            MockFileMsg("@ROMFS/sensors/IMU_CAL", 64, 32),
            MockFileMsg("sys_config.txt", 0, 100),
        ]
        monkeypatch.setattr("pymavlink.mavutil.mavlink_connection", lambda *args, **kwargs: MockMlog(msgs))

        test_bin = tmp_path / "dummy.BIN"
        test_bin.touch()

        extractor = BIN_extract_files.DataflashFileExtractor(str(test_bin))
        extractor.extract()

        out_dir = tmp_path / "dummy_asl_extracted"
        assert out_dir.is_dir()
        assert (out_dir / "ROMFS_sensors_IMU_CAL").is_file()
        assert (out_dir / "ROMFS_sensors_IMU_CAL").stat().st_size == 96
        assert (out_dir / "sys_config.txt").is_file()
        assert (out_dir / "sys_config.txt").stat().st_size == 100

    def test_bin_graph_alt(self):
        BIN_graph_alt.process_reader(FileReader("testing/small2.BIN", ["AHR2", "XKF1", "BARO", "ORGN", "POS"]))
        if os.path.exists("testing/small2_asl_alt.pdf"):
            os.remove("testing/small2_asl_alt.pdf")

    def test_bin_ekf_status(self):
        tool = BIN_ekf_status.FilterStatusReport("testing/small2.BIN")
        tool.read_and_report()

    def test_tlog_merge(self):
        tool = tlog_merge.TelemetryLogReader(
            FileReader("testing/small.tlog", ["GLOBAL_POSITION_INT"]), 10000, 10000, False, 0, 0, False, True, False
        )
        tool.read_tlog()
        tool.add_rate_field()
        tool.write_merged_csv_file()
        if os.path.exists("testing/small_asl_merged.csv"):
            os.remove("testing/small_asl_merged.csv")

    def test_tlog_merge_segment(self):
        segment_reader = SegmentReader(
            Segment(1683220544, 1683220546, "segment1"), FileReader("testing/small.tlog", ["GLOBAL_POSITION_INT"]), None
        )
        tool = tlog_merge.TelemetryLogReader(segment_reader, 10000, 10000, False, None, None, False, True, False)
        tool.read_tlog()
        assert len(tool.tables["GLOBAL_POSITION_INT_1_1"]) == 6

    def test_tlog_param(self):
        tool = tlog_param.TelemetryLogParam("testing/small.tlog", True)
        tool.write_params_file("testing/small.params")

    def test_tlog_param_mavproxy_parm(self, tmp_path):
        from pymavlink import mavparm

        tool = tlog_param.TelemetryLogParam("testing/small.tlog", False)
        outfile = tmp_path / "small.parm"
        tool.write_parm_file(str(outfile))

        lines = outfile.read_text(encoding="utf-8").splitlines()
        assert len(lines) == len(tool.params)
        for line in lines:
            parts = line.split(" ")
            assert len(parts) == 2
            name, value_str = parts
            assert name in tool.params
            param = tool.params[name]
            assert value_str == param.value_str()
            if param.is_int():
                assert int(value_str) == int(param.value)
            else:
                assert float(value_str) == pytest.approx(param.value, rel=1e-6)

        loaded = mavparm.MAVParmDict()
        loaded.load(str(outfile), use_excludes=False)
        assert len(loaded) == len(tool.params)
        assert loaded["ACRO_TRAINER"] == 2
        assert loaded["ACRO_EXPO"] == pytest.approx(0.3, rel=1e-6)
        assert loaded["EK3_MAGB_P_NSE"] == pytest.approx(1e-4, rel=1e-6)

        empty_tool = tlog_param.TelemetryLogParam("testing/small.tlog", False, params=["NO_SUCH_PARAM"])
        empty_out = tmp_path / "empty.parm"
        empty_tool.write_parm_file(str(empty_out))
        assert not empty_out.exists()

    def test_tlog_param_mavproxy_cli(self, monkeypatch, tmp_path):
        import shutil
        import sys

        tlog_copy = tmp_path / "sample.tlog"
        shutil.copy("testing/small.tlog", tlog_copy)

        monkeypatch.setattr(sys, "argv", ["tlog_param.py", "--mavproxy", str(tlog_copy)])
        tlog_param.main()

        parm_file = tmp_path / "sample_asl_params.parm"
        assert parm_file.is_file()
        assert not (tmp_path / "sample_asl_params.params").exists()
        lines = parm_file.read_text(encoding="utf-8").splitlines()
        assert "ACRO_TRAINER 2" in lines
        assert "ACRO_EXPO 0.3" in lines

    def test_bin_param(self):
        from pymavlink import mavutil

        mlog = mavutil.mavlink_connection("testing/small2.BIN", robust_parsing=False, dialect="ardupilotmega")
        params = BIN_param.DataFlashParams()
        while (msg := mlog.recv_match(blocking=False, type=["PARM"])) is not None:
            params.add(msg)
        params.write_params_file("testing/small2.params")
        assert len(params.params) > 0
        BIN_param.print_changes(params, params)

    def test_tlog_scan(self):
        tool = tlog_scan.Scanner("testing/small.tlog", ["GLOBAL_POSITION_INT"])
        tool.read()

    def test_lowercase_types_arg(self, monkeypatch, capsys):
        import sys

        monkeypatch.setattr(sys, "argv", ["tlog_scan.py", "--types", "global_position_int", "testing/small.tlog"])
        tlog_scan.main()
        captured = capsys.readouterr()
        # The tlog contains GLOBAL_POSITION_INT messages which should be read when the argument is uppercased.
        assert "Read 792 messages from testing/small.tlog" in captured.out

    def test_add_rate_field(self):
        messages = [
            {"timestamp": 0.0},
            {"timestamp": 0.1122},
            {"timestamp": 0.2532},
            {"timestamp": 0.3432},
            {"timestamp": 0.4974},
            {"timestamp": 0.5342},
            {"timestamp": 0.6324},
            {"timestamp": 0.7883},
            # First gap
            {"timestamp": 10.0123},
            {"timestamp": 10.1897},
            {"timestamp": 10.2321},
            {"timestamp": 10.3998},
            {"timestamp": 10.4234},
            {"timestamp": 10.5643},
            {"timestamp": 10.6248},
            {"timestamp": 10.7431},
            # Second gap, right near end
            {"timestamp": 20.0123},
            {"timestamp": 20.1328},
            {"timestamp": 20.2888},
        ]

        # Look for crashes
        util.add_rate_field(messages, 1, 4.0, "rate")
        util.add_rate_field(messages, 2, 4.0, "rate")
        util.add_rate_field(messages, 4, 4.0, "rate")
        util.add_rate_field(messages, 5, 4.0, "rate")
        util.add_rate_field(messages, 9, 4.0, "rate")

        # Compare output at half_n == 3 to make sure we're calculating correctly
        rates = [
            3.0 / (messages[3]["timestamp"] - messages[0]["timestamp"]),
            4.0 / (messages[4]["timestamp"] - messages[0]["timestamp"]),
            5.0 / (messages[5]["timestamp"] - messages[0]["timestamp"]),
            6.0 / (messages[6]["timestamp"] - messages[0]["timestamp"]),
            6.0 / (messages[7]["timestamp"] - messages[1]["timestamp"]),
            5.0 / (messages[7]["timestamp"] - messages[2]["timestamp"]),
            4.0 / (messages[7]["timestamp"] - messages[3]["timestamp"]),
            # First gap:
            0.0,
            0.0,
            4.0 / (messages[12]["timestamp"] - messages[8]["timestamp"]),
            5.0 / (messages[13]["timestamp"] - messages[8]["timestamp"]),
            6.0 / (messages[14]["timestamp"] - messages[8]["timestamp"]),
            6.0 / (messages[15]["timestamp"] - messages[9]["timestamp"]),
            5.0 / (messages[15]["timestamp"] - messages[10]["timestamp"]),
            4.0 / (messages[15]["timestamp"] - messages[11]["timestamp"]),
            # Second gap, right near the end:
            0.0,
            0.0,
            2.0 / (messages[18]["timestamp"] - messages[16]["timestamp"]),
            # Last message:
            0.0,
        ]

        util.add_rate_field(messages, 3, 4.0, "rate")

        for rate, message in zip(rates, messages):
            assert pytest.approx(rate) == message["rate"]

    def test_parse_segment_args(self):
        segments = []
        for keep_arg in ["1683220546.0,1683220547.0,foo", "1683220546,1683220547", "bar", "fee,fie"]:
            try:
                segments.append(parse_segment(keep_arg))
            except SegmentFormatException:
                pass

        assert len(segments) == 2
        s1, s2 = segments
        assert s1.start == 1683220546.0 and s1.end == 1683220547.0 and s1.name == "foo"
        assert s2.start == 1683220546.0 and s2.end == 1683220547.0 and s2.name == "1683220546_1683220547"

    def test_unknown_comp_and_state_name(self):
        assert table_types.comp_name(230) == "mav_comp_id_230"
        assert table_types.state_name(999) == "mav_state_999"

    def test_mcap_explode(self, tmp_path):
        out_prefix = str(tmp_path / "recorder_20260816_203739")
        reader = mcap_merge.McapLogReader(
            "testing/recorder_20260816_203739.mcap",
            ["AHRS", "HEARTBEAT"],
            500000,
            False,
            None,
            None,
            False,
            False,
            False,
        )
        reader.infile = out_prefix + ".mcap"
        reader.read_mcap()
        assert len(reader.tables["AHRS"]) == 1113
        assert len(reader.tables["HEARTBEAT"]) == 346

        reader.add_rate_field()
        assert "HEARTBEAT.rate" in reader.tables["HEARTBEAT"]._rows[0]

        reader.write_msg_csv_files()
        ahrs_csv = tmp_path / "recorder_20260816_203739_asl_AHRS.csv"
        heartbeat_csv = tmp_path / "recorder_20260816_203739_asl_HEARTBEAT.csv"
        assert ahrs_csv.is_file()
        assert heartbeat_csv.is_file()

    def test_mcap_resolve_field(self):
        assert mcap_merge.resolve_field_value("mavtype", {"type": "MAV_TYPE_SUBMARINE"}) == ("type", 12)
        assert mcap_merge.resolve_field_value("base_mode", "") == ("base_mode", 0)
        assert mcap_merge.resolve_field_value("base_mode", "MAV_MODE_FLAG_SAFETY_ARMED") == ("base_mode", 128)
        assert mcap_merge.resolve_field_value("param_id", "BRD_SAFETYENABLE") == ("param_id", "BRD_SAFETYENABLE")

    def test_mcap_plot_local(self, tmp_path):
        outfile = str(tmp_path / "recorder.pdf")
        mcap_plot_local.plot_mcap_local("testing/recorder_20260816_203739.mcap", outfile, dvl=True)
        assert (tmp_path / "recorder.pdf").is_file()

    def test_mcap_explode_extension_tables(self, tmp_path):
        out_prefix = str(tmp_path / "rec")
        reader = mcap_merge.McapLogReader(
            "testing/recorder_20260826_181307_no_video.mcap",
            ["wl_ugps", "wl_ugps_external"],
            500000,
            False,
            None,
            None,
            False,
            False,
            False,
        )
        reader.infile = out_prefix + ".mcap"
        reader.read_mcap()
        assert len(reader.tables["wl_ugps"]) == 23
        assert len(reader.tables["wl_ugps_external"]) == 40
        assert "wl_ugps.acoustic_x" in reader.tables["wl_ugps"].get_dataframe(False).columns
        assert "wl_ugps_external.lat" in reader.tables["wl_ugps_external"]._rows[0]

        reader.add_rate_field()
        assert "wl_ugps.rate" in reader.tables["wl_ugps"]._rows[0]
        assert "wl_ugps_external.rate" in reader.tables["wl_ugps_external"]._rows[0]

        reader.write_msg_csv_files()
        assert (tmp_path / "rec_asl_wl_ugps.csv").is_file()
        assert (tmp_path / "rec_asl_wl_ugps_external.csv").is_file()

    def test_mcap_explode_merge(self, tmp_path):
        out_prefix = str(tmp_path / "rec_merge")
        reader = mcap_merge.McapLogReader(
            "testing/recorder_20260826_181307_no_video.mcap",
            ["HEARTBEAT", "wl_ugps"],
            500000,
            False,
            None,
            None,
            False,
            False,
            False,
        )
        reader.infile = out_prefix + ".mcap"
        reader.read_mcap()
        reader.write_merged_csv_file()
        merged_csv = tmp_path / "rec_merge_asl_merged.csv"
        assert merged_csv.is_file()
        import pandas as pd

        df = pd.read_csv(merged_csv)
        assert "HEARTBEAT.custom_mode" in df.columns
        assert "wl_ugps.master_lat" in df.columns

    def test_mcap_merge(self, tmp_path):
        out_prefix = str(tmp_path / "rec_merge_tool")
        reader = mcap_merge.McapLogReader(
            "testing/recorder_20260826_181307_no_video.mcap",
            ["HEARTBEAT", "wl_ugps"],
            500000,
            False,
            None,
            None,
            False,
            False,
            False,
        )
        reader.infile = out_prefix + ".mcap"
        reader.read_mcap()
        reader.write_merged_csv_file()
        merged_csv = tmp_path / "rec_merge_tool_asl_merged.csv"
        assert merged_csv.is_file()
        import pandas as pd

        df = pd.read_csv(merged_csv)
        assert "HEARTBEAT.custom_mode" in df.columns
        assert "wl_ugps.master_lat" in df.columns

    def test_mcap_merge_cli(self, tmp_path):
        import shutil
        import subprocess
        import sys
        from pathlib import Path

        test_mcap = tmp_path / "test.mcap"
        shutil.copy("testing/recorder_20260826_181307_no_video.mcap", test_mcap)

        cmd = [
            sys.executable,
            "-m",
            "ardusub_log_tools.mcap_merge",
            "--types",
            "HEARTBEAT",
            str(test_mcap),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, cwd=Path(".").resolve())
        assert res.returncode == 0, f"mcap_merge failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
        assert (tmp_path / "test_asl_merged.csv").is_file()
        assert not (tmp_path / "test_asl_HEARTBEAT.csv").is_file()

        # Explode CLI should write per-type file and not merged file
        cmd_explode = [
            sys.executable,
            "-m",
            "ardusub_log_tools.mcap_explode",
            "--types",
            "HEARTBEAT",
            str(test_mcap),
        ]
        res_explode = subprocess.run(cmd_explode, capture_output=True, text=True, cwd=Path(".").resolve())
        assert res_explode.returncode == 0, (
            f"mcap_explode failed:\nSTDOUT: {res_explode.stdout}\nSTDERR: {res_explode.stderr}"
        )
        assert (tmp_path / "test_asl_HEARTBEAT.csv").is_file()

    def test_mcap_explode_segment(self, tmp_path):
        seg = Segment(1787767988.0, 1787767998.0, "seg1")
        out_prefix = str(tmp_path / "seg1")
        reader = mcap_merge.McapLogReader(
            "testing/recorder_20260826_181307_no_video.mcap",
            ["wl_ugps", "HEARTBEAT"],
            500000,
            False,
            None,
            None,
            False,
            False,
            False,
            segment=seg,
        )
        reader.infile = out_prefix + ".mcap"
        reader.read_mcap()
        assert len(reader.tables["wl_ugps"]) == 14
        assert len(reader.tables["HEARTBEAT"]) == 58
        reader.write_msg_csv_files()
        assert (tmp_path / "seg1_asl_wl_ugps.csv").is_file()
        assert (tmp_path / "seg1_asl_HEARTBEAT.csv").is_file()

    def test_mcap_explode_extension_logs_segment(self, tmp_path):
        seg = Segment(1787767988.0, 1787767998.0, "seg1")
        out_prefix = str(tmp_path / "seg1")
        counts = mcap_explode_extension_logs.explode_extension_logs(
            "testing/recorder_20260826_181307_no_video.mcap",
            segment=seg,
            outfile_prefix=out_prefix,
        )
        assert counts["waterlinked.ugps"] == 14
        assert (tmp_path / "seg1_asl_waterlinked.ugps.csv").is_file()

    def test_bin_plot_local(self, tmp_path):
        outfile = str(tmp_path / "small2.pdf")
        BIN_plot_local.plot_bin_local(FileReader("testing/small2.BIN", BIN_plot_local.MSG_TYPES), outfile, dvl=True)
        assert (tmp_path / "small2.pdf").is_file()

    def test_bin_plot_transect(self, tmp_path):
        import pandas as pd

        reader = FileReader("testing/small2.BIN", None)
        dfs = BIN_plot_transect.load_data(reader)
        t0 = dfs["XKF1"]["TimeUS"].iloc[0]
        dfs["TRNS"] = pd.DataFrame(
            [
                {
                    "TimeUS": t0,
                    "Mode": 21,
                    "RFTarg": 2.0,
                    "RFRead": 1.9,
                    "SurfTarg": 2.0,
                    "Depth": 1.0,
                    "TargZ": -1.0,
                    "Head": 0.0,
                    "Spd": 0.5,
                },
                {
                    "TimeUS": t0 + 100000,
                    "Mode": 21,
                    "RFTarg": 2.0,
                    "RFRead": 2.0,
                    "SurfTarg": 2.0,
                    "Depth": 1.2,
                    "TargZ": -1.0,
                    "Head": 0.0,
                    "Spd": 0.5,
                },
                {
                    "TimeUS": t0 + 200000,
                    "Mode": 4,
                    "RFTarg": 2.0,
                    "RFRead": 2.0,
                    "SurfTarg": -1.0,
                    "Depth": 1.5,
                    "TargZ": 1.5,
                    "Head": 0.0,
                    "Spd": 0.5,
                },
            ]
        )
        pdf_out = str(tmp_path / "small2_transect.pdf")
        csv_out = str(tmp_path / "small2_transect.csv")
        BIN_plot_transect.plot_transect(dfs, pdf_out, csv_out, False, reader_name="small2.BIN")
        assert (tmp_path / "small2_transect.pdf").is_file()
        assert (tmp_path / "small2_transect.csv").is_file()
        df_csv = pd.read_csv(csv_out)
        assert "Spd" in df_csv.columns
        assert df_csv["Spd"].iloc[0] == 0.5

        # Test check_surftrak_targets with matching targets
        clean_trns = pd.DataFrame(
            [
                {"TimeUS": 1000, "Mode": 21, "RFTarg": 2.0, "SurfTarg": 2.0},
                {"TimeUS": 2000, "Mode": 21, "RFTarg": 2.0, "SurfTarg": 2.0},
            ]
        )
        ok, problems = BIN_plot_transect.check_surftrak_targets({"TRNS": clean_trns}, "clean")
        assert ok is True
        assert len(problems) == 0

        # Test check_surftrak_targets with mismatched target
        mismatch_trns = pd.DataFrame(
            [
                {"TimeUS": 1000, "Mode": 21, "RFTarg": 1.9, "SurfTarg": 1.85},
            ]
        )
        ok, problems = BIN_plot_transect.check_surftrak_targets({"TRNS": mismatch_trns}, "mismatch")
        assert ok is False
        assert len(problems) == 1

        # Test check_surftrak_targets with unset target in SURFTRAK
        unset_trns = pd.DataFrame(
            [
                {"TimeUS": 1000, "Mode": 21, "RFTarg": 2.0, "SurfTarg": -1.0},
            ]
        )
        ok, problems = BIN_plot_transect.check_surftrak_targets({"TRNS": unset_trns}, "unset")
        assert ok is False
        assert len(problems) == 1

    def test_bin_plot_surftrak(self, tmp_path):
        import pandas as pd

        # Test against real BIN fixture (no TRNS, no SURFTRAK mode, unhealthy sonar)
        reader = FileReader("testing/small2.BIN", BIN_plot_surftrak.WANTED_TYPES)
        dfs = BIN_plot_surftrak.load_data(reader)
        pdf_out = str(tmp_path / "small2_surftrak.pdf")
        csv_out = str(tmp_path / "small2_surftrak.csv")
        stats = BIN_plot_surftrak.plot_surftrak(dfs, pdf_out, csv_out, False, reader_name="small2.BIN")
        assert (tmp_path / "small2_surftrak.pdf").is_file()
        assert (tmp_path / "small2_surftrak.csv").is_file()
        assert stats["surftrak_duration_s"] == 0.0
        df_csv = pd.read_csv(csv_out)
        assert "SurftrakDepthM" in df_csv.columns
        assert df_csv["SurftrakDepthM"].iloc[0] == pytest.approx(-0.50)

        # Synthetic SURFTRAK dive: above SURFTRAK_DEPTH, unclamped tracking, ceiling-clamped, then exit to STABILIZE
        synth_dfs = {
            "CTUN": pd.DataFrame(
                [
                    # t=0.0: SURFTRAK above SURFTRAK_DEPTH (-0.50 m), no target
                    {
                        "TimeUS": 1_000_000,
                        "ThI": 0.5,
                        "ThO": 0.45,
                        "ThH": 0.5,
                        "DAlt": -0.30,
                        "Alt": -0.30,
                        "BAlt": -0.30,
                        "DSAlt": -0.01,
                        "SAlt": 1.20,
                        "TAlt": -1.50,
                        "DCRt": 0,
                        "CRt": 0,
                    },
                    # t=0.1: SURFTRAK unclamped active, target=1.0, SAlt=1.05, EstAGL=1.00
                    {
                        "TimeUS": 1_100_000,
                        "ThI": 0.5,
                        "ThO": 0.42,
                        "ThH": 0.5,
                        "DAlt": -1.20,
                        "Alt": -1.20,
                        "BAlt": -1.20,
                        "DSAlt": 1.00,
                        "SAlt": 1.05,
                        "TAlt": -2.20,
                        "DCRt": -5,
                        "CRt": -4,
                    },
                    # t=0.2: SURFTRAK unclamped active, low quality sonar (should be excluded from healthy SAlt)
                    {
                        "TimeUS": 1_200_000,
                        "ThI": 0.5,
                        "ThO": 0.42,
                        "ThH": 0.5,
                        "DAlt": -1.20,
                        "Alt": -1.20,
                        "BAlt": -1.20,
                        "DSAlt": 1.00,
                        "SAlt": 25.0,
                        "TAlt": -2.20,
                        "DCRt": 0,
                        "CRt": 0,
                    },
                    # t=0.3: SURFTRAK ceiling-clamped (DAlt == -0.50 == SURFTRAK_DEPTH)
                    {
                        "TimeUS": 1_300_000,
                        "ThI": 0.5,
                        "ThO": 0.40,
                        "ThH": 0.5,
                        "DAlt": -0.50,
                        "Alt": -0.49,
                        "BAlt": -0.49,
                        "DSAlt": 1.00,
                        "SAlt": 0.80,
                        "TAlt": -1.30,
                        "DCRt": 0,
                        "CRt": 0,
                    },
                    # t=0.4: Exited to STABILIZE (stale DSAlt=1.00 must be masked)
                    {
                        "TimeUS": 1_400_000,
                        "ThI": 0.5,
                        "ThO": 0.50,
                        "ThH": 0.5,
                        "DAlt": -0.50,
                        "Alt": -0.20,
                        "BAlt": -0.20,
                        "DSAlt": 1.00,
                        "SAlt": 0.40,
                        "TAlt": -0.60,
                        "DCRt": 10,
                        "CRt": 10,
                    },
                ]
            ),
            "RFND": pd.DataFrame(
                [
                    {"TimeUS": 1_000_000, "Instance": 0, "Dist": 1.20, "Stat": 4, "Quality": 100},
                    {"TimeUS": 1_100_000, "Instance": 0, "Dist": 1.05, "Stat": 4, "Quality": 100},
                    {"TimeUS": 1_200_000, "Instance": 0, "Dist": 25.0, "Stat": 4, "Quality": 10},
                    {"TimeUS": 1_300_000, "Instance": 0, "Dist": 0.80, "Stat": 4, "Quality": 100},
                    {"TimeUS": 1_400_000, "Instance": 0, "Dist": 0.40, "Stat": 4, "Quality": 100},
                ]
            ),
            "MODE": pd.DataFrame(
                [
                    {"TimeUS": 1_000_000, "Mode": 21},
                    {"TimeUS": 1_400_000, "Mode": 0},
                ]
            ),
            "PARM": pd.DataFrame(
                [
                    {"TimeUS": 900_000, "Name": "SURFTRAK_DEPTH", "Value": -50.0},
                    {"TimeUS": 900_000, "Name": "SURFACE_DEPTH", "Value": -10.0},
                    {"TimeUS": 900_000, "Name": "RNGFND_SQ_MIN", "Value": 90.0},
                ]
            ),
            "EV": pd.DataFrame(),
            "MSG": pd.DataFrame([{"TimeUS": 900_000, "Message": "ArduSub V4.7.3 (test)"}]),
            "RCIN": pd.DataFrame(),
            "ATT": pd.DataFrame(),
        }

        df_merged, meta = BIN_plot_surftrak.build_dataframe(synth_dfs)
        assert meta["surftrak_depth_from_log"] is True
        assert meta["surftrak_depth_m"] == pytest.approx(-0.50)
        # Sample 2 (Quality=10 < 90) must be marked unhealthy
        assert bool(df_merged["RFHealthy"].iloc[2]) is False
        assert pd.isna(df_merged["SAltHealthy"].iloc[2])
        # Samples 0 (above SURFTRAK_DEPTH) and 3 (DAlt clamped) must be flagged Constrained
        assert list(df_merged["Constrained"]) == [True, False, False, True, False]
        # Sample 4 (STABILIZE) must mask stale DSAlt and DAlt
        assert pd.isna(df_merged["DSAltClean"].iloc[4])
        assert pd.isna(df_merged["DAltActive"].iloc[4])

        synth_pdf = str(tmp_path / "synth_surftrak.pdf")
        synth_csv = str(tmp_path / "synth_surftrak.csv")
        synth_stats = BIN_plot_surftrak.plot_surftrak(
            synth_dfs, synth_pdf, synth_csv, False, reader_name="synth.BIN", surftrak_only=True
        )
        assert (tmp_path / "synth_surftrak.pdf").is_file()
        assert (tmp_path / "synth_surftrak.csv").is_file()
        # Only the 1 healthy unclamped active sample (RawErr = +0.05) should enter rmse_raw_m
        assert synth_stats["rmse_raw_m"] == pytest.approx(0.05)
        assert synth_stats["unhealthy_rf_samples"] == 1
        # --surftrak-only CSV should only contain the 4 SURFTRAK rows
        df_st_csv = pd.read_csv(synth_csv)
        assert len(df_st_csv) == 4

    def test_mcap_to_tlog(self, tmp_path):
        import shutil

        from pymavlink import mavutil

        test_mcap = tmp_path / "test.mcap"
        shutil.copy("testing/recorder_20260816_203739.mcap", test_mcap)
        mcap_to_tlog.mcap_to_tlog(str(test_mcap))

        out_tlog = tmp_path / "test_asl.tlog"
        assert out_tlog.is_file()

        conn = mavutil.mavlink_connection(str(out_tlog), dialect="ardupilotmega")
        bad_count = 0
        good_count = 0
        while True:
            msg = conn.recv_msg()
            if msg is None:
                break
            if msg.get_type() == "BAD_DATA":
                bad_count += 1
            else:
                good_count += 1

        assert bad_count == 0
        assert good_count == 10361

    def test_mcap_dump_extension_logs(self, tmp_path):
        import shutil

        test_mcap = tmp_path / "test.mcap"
        shutil.copy("testing/recorder_20260826_181307_no_video.mcap", test_mcap)
        counts = mcap_dump_logs.dump_logs(str(test_mcap), extensions_only=True)

        assert counts["waterlinked.ugps"] == 779
        assert counts["clydemcqueen.wl_ugps_external"] == 120
        assert counts["blueos.major_tom"] == 92
        assert counts["clydemcqueen.surftrak_fixit"] == 21

        assert (tmp_path / "test_asl_waterlinked.ugps.txt").is_file()
        assert (tmp_path / "test_asl_clydemcqueen.wl_ugps_external.txt").is_file()
        assert (tmp_path / "test_asl_blueos.major_tom.txt").is_file()
        assert (tmp_path / "test_asl_clydemcqueen.surftrak_fixit.txt").is_file()

    def test_mcap_dump_logs(self, tmp_path):
        import shutil

        test_mcap = tmp_path / "test.mcap"
        shutil.copy("testing/recorder_20260826_181307_no_video.mcap", test_mcap)
        counts = mcap_dump_logs.dump_logs(str(test_mcap))

        # Extensions
        assert counts["waterlinked.ugps"] == 779
        assert counts["clydemcqueen.wl_ugps_external"] == 120
        assert counts["blueos.major_tom"] == 92
        assert counts["clydemcqueen.surftrak_fixit"] == 21
        # Services
        assert counts["wifi-manager"] == 75
        assert counts["beacon"] == 62
        assert counts["kraken"] == 32
        assert counts["helper"] == 22
        assert counts["cable-guy"] == 18
        assert counts["version-chooser"] == 17
        assert counts["bag-of-holding"] == 16
        assert counts["ping"] == 12
        assert counts["ardupilot-manager"] == 2
        # Frontend
        assert counts["frontend_iTSFfEaSz"] == 2

        assert (tmp_path / "test_asl_waterlinked.ugps.txt").is_file()
        assert (tmp_path / "test_asl_wifi-manager.txt").is_file()
        assert (tmp_path / "test_asl_ping.txt").is_file()
        assert (tmp_path / "test_asl_frontend_iTSFfEaSz.txt").is_file()

        # Test file with no extension logs
        test_mcap2 = tmp_path / "test2.mcap"
        shutil.copy("testing/recorder_20260816_203739.mcap", test_mcap2)
        ext_counts = mcap_dump_logs.dump_logs(str(test_mcap2), extensions_only=True)
        assert ext_counts == {}

        all_counts = mcap_dump_logs.dump_logs(str(test_mcap2))
        assert all_counts["wifi-manager"] == 317
        assert all_counts["kraken"] == 176
        assert (tmp_path / "test2_asl_wifi-manager.txt").is_file()

    def test_mcap_explode_extension_logs_csv(self, tmp_path):
        import shutil

        test_mcap = tmp_path / "test.mcap"
        shutil.copy("testing/recorder_20260826_181307_no_video.mcap", test_mcap)
        counts = mcap_explode_extension_logs.explode_extension_logs(str(test_mcap), use_json=False)

        assert counts["wl_ugps_external"] == 40
        assert counts["waterlinked.ugps"] == 23

        assert (tmp_path / "test_asl_wl_ugps_external.csv").is_file()
        assert (tmp_path / "test_asl_waterlinked.ugps.csv").is_file()

    def test_mcap_explode_extension_logs_json(self, tmp_path):
        import shutil

        test_mcap = tmp_path / "test.mcap"
        shutil.copy("testing/recorder_20260826_181307_no_video.mcap", test_mcap)
        counts = mcap_explode_extension_logs.explode_extension_logs(str(test_mcap), use_json=True)

        assert counts["wl_ugps_external"] == 40
        assert counts["waterlinked.ugps"] == 23

        assert (tmp_path / "test_asl_wl_ugps_external.json").is_file()
        assert (tmp_path / "test_asl_waterlinked.ugps.json").is_file()

    def test_waterlinked_dvl_parser(self):
        import os

        parser = mcap_explode_extension_logs.WaterlinkedDvlParser()
        example_lines = [
            '192.168.2.1 - - [01/Sep/2026 16:20:17] "[37mGET /get_status HTTP/1.1[0m" 200 -',
            '192.168.2.1 - - [01/Sep/2026 16:20:19] "[37mGET /get_status HTTP/1.1[0m" 200 -',
            "2026-09-01 16:20:20.889 | INFO     | dvl:handle_velocity:378 - Invalid  dvl reading, ignoring it.",
            '192.168.2.1 - - [01/Sep/2026 16:20:21] "[37mGET /get_status HTTP/1.1[0m" 200 -',
            "2026-09-01 16:20:22.898 | INFO     | dvl:handle_velocity:378 - Invalid  dvl reading, ignoring it.",
            '192.168.2.1 - - [01/Sep/2026 16:20:23] "[37mGET /get_status HTTP/1.1[0m" 200 -',
            '192.168.2.1 - - [01/Sep/2026 16:20:25] "[37mGET /get_status HTTP/1.1[0m" 200 -',
        ]
        records = []
        for i, line in enumerate(example_lines):
            records.extend(parser.parse_line(line))

        assert len(records) == 7
        assert [r["status"] for r in records] == [0, 0, 1, 0, 1, 0, 0]
        assert [r["timestamp"] for r in records] == [
            1788279617.0,
            1788279619.0,
            1788279620.889,
            1788279621.0,
            1788279622.898,
            1788279623.0,
            1788279625.0,
        ]
        # Test fallback when line lacks timestamp
        fallback_record = parser.parse_line("Invalid  dvl reading, ignoring it.")
        assert fallback_record == []

        if os.path.exists("tmp/recorder_20260901_161800.mcap"):
            rows = mcap_explode_extension_logs.parse_bluerobotics_water_linked_dvl("tmp/recorder_20260901_161800.mcap")
            assert len(rows) == 114
            assert sum(1 for r in rows if r["status"] == 0) == 75
            assert sum(1 for r in rows if r["status"] == 1) == 39

    def test_mcap_wl_ugps_acoustic_info(self, capsys):
        info = mcap_wl_ugps_acoustic_info.AcousticLogInfo("testing/recorder_20260826_181307_no_video.mcap")
        info.read_and_report()
        captured = capsys.readouterr().out

        assert "Total readings: 23" in captured
        assert "Valid acoustic fixes: 0 / 23 (0.00%)" in captured
        assert "Time of first valid acoustic fix: None" in captured
        assert "Transducer 0 (R1, -x, aft)" in captured

    def test_bin_timeline(self, capsys):
        reader = FileReader("testing/small2.BIN", BIN_timeline.MSG_TYPES)
        BIN_timeline.Timeline(reader, ansi=False)
        captured = capsys.readouterr().out
        assert "Arming motors" in captured
        assert "DISARMED MANUAL (19)" in captured
        assert "Event: SURFACED" in captured
        assert "Global origin set to" in captured
        assert "EKF status:" in captured

    def test_tlog_timeline(self, capsys):
        reader = FileReader("testing/small.tlog", tlog_timeline.MSG_TYPES)
        tlog_timeline.Timeline(reader, ansi=False)
        captured = capsys.readouterr().out
        assert "Time" in captured

    def test_mcap_map_maker_legend(self, capsys):
        mcap_map_maker.print_legend(mcap_map_maker.SOURCES)
        captured = capsys.readouterr().out
        assert "Global position sources" in captured
        assert "orange" in captured
        assert "red" in captured
        assert "cyan" in captured
        assert "magenta" in captured
        assert "light grey" in captured
        assert "dark grey" in captured
        assert "blue" in captured

    def test_mcap_map_maker(self, tmp_path):
        mcap_file = "testing/recorder_20260826_181307_no_video.mcap"
        outfile = tmp_path / "test_map.html"
        wanted_keys = {s[0] for s in mcap_map_maker.SOURCES}
        sources_data = mcap_map_maker.parse_mcap_sources(
            mcap_file, wanted_keys, hdop_max=100.0, segment=None, raw=False
        )
        assert "ugps_global" in sources_data
        mcap_map_maker.build_map_from_points(
            sources_data, str(outfile), False, [None, None], 18, mcap_map_maker.SOURCES
        )
        assert outfile.is_file()
        content = outfile.read_text(encoding="utf-8")
        assert "Global Position Sources" in content
        assert "leaflet" in content.lower()

    def test_mcap_summary_info(self):
        mcap_file = "testing/recorder_20260826_181307_no_video.mcap"
        info = util.get_mcap_summary_info(mcap_file)
        assert info is not None
        assert info.message_count > 0
        assert info.duration_s > 0
        assert len(info.channels) > 0
        assert len(info.channel_counts) > 0

    def test_mcap_iter_messages(self):
        mcap_file = "testing/recorder_20260826_181307_no_video.mcap"
        msgs = list(util.iter_mcap_messages(mcap_file, message_types=["HEARTBEAT"], sys_id=1, comp_id=1))
        assert len(msgs) > 0
        for schema, channel, msg in msgs:
            assert channel.topic == "mavlink/1/1/HEARTBEAT"
            assert msg.log_time > 0
            assert msg.log_time_s > 0
            assert "type" in msg.json["message"]

    def test_mcap_channels_tool(self, capsys):
        mcap_file = "testing/recorder_20260826_181307_no_video.mcap"
        # Test default fast path
        mcap_channels.count_mcap_messages(mcap_file, extract=False, raw=False)
        out_fast = capsys.readouterr().out
        assert "Message Counts for" in out_fast

        # Test raw fallback path
        mcap_channels.count_mcap_messages(mcap_file, extract=False, raw=True)
        out_raw = capsys.readouterr().out
        assert "Message Counts for" in out_raw

        # Outputs must match
        assert out_fast == out_raw

    def test_mcap_strip_video_standard(self, tmp_path):
        from mcap.writer import Writer

        input_file = tmp_path / "test_standard.mcap"
        with open(input_file, "wb") as f:
            w = Writer(f)
            w.start()
            s_vid = w.register_schema(name="foxglove.CompressedVideo", encoding="jsonschema", data=b"{}")
            c_vid = w.register_channel(topic="video/cam0", message_encoding="json", schema_id=s_vid)
            w.add_message(c_vid, 1000, b"video_frame", 1000)
            s_tel = w.register_schema(name="telemetry", encoding="jsonschema", data=b"{}")
            c_tel = w.register_channel(topic="mavlink/telem", message_encoding="json", schema_id=s_tel)
            w.add_message(c_tel, 1000, b"telem_data", 1000)
            w.finish()

        orig_size = input_file.stat().st_size
        success = mcap_strip_video.strip_video_from_mcap(str(input_file), in_place=False)
        assert success
        assert input_file.is_file()
        assert input_file.stat().st_size == orig_size

        out_file = tmp_path / "test_standard_asl_no_video.mcap"
        assert out_file.is_file()
        summary = util.get_mcap_summary_info(str(out_file))
        assert summary is not None
        assert not any("video" in k.lower() for k in summary.channel_counts)
        assert any("telem" in k.lower() for k in summary.channel_counts)

    def test_mcap_strip_video_in_place(self, tmp_path):
        from mcap.writer import Writer

        input_file = tmp_path / "dive.mcap"
        with open(input_file, "wb") as f:
            w = Writer(f)
            w.start()
            s_vid = w.register_schema(name="foxglove.CompressedVideo", encoding="jsonschema", data=b"{}")
            c_vid = w.register_channel(topic="video/Streamdevvideo0/stream", message_encoding="json", schema_id=s_vid)
            w.add_message(c_vid, 1000, b"video_frame", 1000)
            s_tel = w.register_schema(name="telemetry", encoding="jsonschema", data=b"{}")
            c_tel = w.register_channel(topic="telemetry", message_encoding="json", schema_id=s_tel)
            w.add_message(c_tel, 1000, b"telem_data", 1000)
            w.finish()

        orig_size = input_file.stat().st_size
        success = mcap_strip_video.strip_video_from_mcap(str(input_file), in_place=True)
        assert success

        video_backup = tmp_path / "dive_video.mcap"
        assert video_backup.is_file()
        assert video_backup.stat().st_size == orig_size
        assert input_file.is_file()

        # Check channels
        summary_video = util.get_mcap_summary_info(str(video_backup))
        summary_stripped = util.get_mcap_summary_info(str(input_file))
        assert any("video" in k.lower() for k in summary_video.channel_counts)
        assert not any("video" in k.lower() for k in summary_stripped.channel_counts)
        assert any("telemetry" in k.lower() for k in summary_stripped.channel_counts)

    def test_mcap_strip_video_in_place_safety_checks(self, tmp_path):
        from mcap.writer import Writer

        # 1. Test safety when target _video.mcap already exists
        target_video = tmp_path / "test_video.mcap"
        target_video.write_bytes(b"existing_video_content")
        input_file = tmp_path / "test.mcap"
        input_file.write_bytes(b"input_content")

        success = mcap_strip_video.strip_video_from_mcap(str(input_file), in_place=True)
        assert not success
        # Ensure existing data was not overwritten
        assert target_video.read_bytes() == b"existing_video_content"
        assert input_file.read_bytes() == b"input_content"

        # 2. Test safety when input file already ends with _video.mcap
        success2 = mcap_strip_video.strip_video_from_mcap(str(target_video), in_place=True)
        assert not success2
        assert target_video.read_bytes() == b"existing_video_content"

        # 3. Test safety when file has no video: file left unchanged, no _video.mcap created
        no_vid_file = tmp_path / "novideo.mcap"
        with open(no_vid_file, "wb") as f:
            w = Writer(f)
            w.start()
            s_tel = w.register_schema(name="telemetry", encoding="jsonschema", data=b"{}")
            c_tel = w.register_channel(topic="telemetry", message_encoding="json", schema_id=s_tel)
            w.add_message(c_tel, 1000, b"telem_data", 1000)
            w.finish()

        orig_novid_size = no_vid_file.stat().st_size
        success3 = mcap_strip_video.strip_video_from_mcap(str(no_vid_file), in_place=True)
        assert success3
        assert not (tmp_path / "novideo_video.mcap").exists()
        assert no_vid_file.stat().st_size == orig_novid_size

    def test_console_script_entry_points(self):
        import subprocess
        import sys
        from pathlib import Path

        bin_dir = Path(sys.executable).parent
        for script_name in [
            "BIN_info.py",
            "mcap_explode.py",
            "dive_logs.py",
            "check_offset_stability.py",
            "tlog_split_beams.py",
        ]:
            script_path = bin_dir / script_name
            assert script_path.is_file(), f"Missing console script: {script_path}"
            res = subprocess.run([str(script_path), "--help"], capture_output=True, text=True)
            assert res.returncode == 0, f"{script_name} --help failed:\n{res.stderr}"
