from ardusub_log_tools import util


class TestUtil:
    def test_expand_path_unexpanded_patterns(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        for name in ["02.BIN", "01.BIN", "01.tlog", "other.txt"]:
            (tmp_path / name).touch()

        assert util.expand_path(["*.BIN"], False, ".BIN") == ["01.BIN", "02.BIN"]
        paths = ["01.BIN", "0?.*", "*.tlog", "missing*.BIN"]
        assert util.expand_path(paths, False, [".BIN", ".tlog"]) == ["01.BIN", "01.tlog", "02.BIN"]

    def test_expand_path_pattern_and_recursive_directory(self, tmp_path):
        nested = tmp_path / "dive 1" / "logs"
        nested.mkdir(parents=True)
        log = nested / "01.BIN"
        log.touch()

        assert util.expand_path([str(tmp_path / "dive *" / "logs" / "*.BIN")], False, ".BIN") == [str(log)]
        assert util.expand_path([str(tmp_path / "dive *")], False, ".BIN") == []
        assert util.expand_path([str(tmp_path / "dive *")], True, ".BIN") == [str(log)]

    def test_expand_path_preserves_literal_brackets(self, tmp_path):
        for name in ["dive[1]", "dive1"]:
            (tmp_path / name).mkdir()
            (tmp_path / name / "log.BIN").touch()
        directory = tmp_path / "dive[1]"
        assert util.expand_path([str(directory)], False, ".BIN") == [str(directory / "log.BIN")]

    def test_filter_blueos_tlog_paths(self):
        paths = [
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00093-2025-09-26_17-29-52.tlog",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00090-2025-09-11_21-23-28.tlog",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00000047.BIN",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00000049.BIN",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00097-2025-09-26_18-34-27.tlog",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00000050.BIN",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/transects",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/transects/2025_09_26_satellite_island_T2.csv",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/transects/2025_09_26_satellite_island_T1.csv",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00095-2025-09-26_18-11-16.tlog",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00091-2025-09-26_17-22-01.tlog",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00000048.BIN",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00000051.BIN",
        ]

        result = util.filter_blueos_tlog_paths(paths)

        expected = [
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00090-2025-09-11_21-23-28.tlog",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00091-2025-09-26_17-22-01.tlog",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00093-2025-09-26_17-29-52.tlog",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00095-2025-09-26_18-11-16.tlog",
            "2025_09_26_sj/Lutris_ardupilot_logs_pt1/00097-2025-09-26_18-34-27.tlog",
        ]

        assert result == expected

    def test_filter_qgc_tlog_paths(self):
        paths = [
            "2023_04_18_surftrak3/00000016.BIN",
            "2023_04_18_surftrak3/2023-04-18 10-58-13.tlog",
            "2023_04_18_surftrak3/20230418-110542666.bin",
            "2023_04_18_surftrak3/2023-04-18 11-15-35 vehicle1.csv",
            "2023_04_18_surftrak3/2023-04-18 11-12-09.tlog",
            "2023_04_18_surftrak3/2023-04-18 09-00-52.tlog",
            "2023_04_18_surftrak3/2023-04-18 10-07-08.tlog",
            "2023_04_18_surftrak3/2023-04-18 09-19-46.tlog",
            "2023_04_18_surftrak3/2023-04-18 11-22-27.tlog",
            "2023_04_18_surftrak3/2023-04-18 08-52-56 vehicle1.csv",
            "2023_04_18_surftrak3/20230418-110646909.bin",
            "2023_04_18_surftrak3/00000012.BIN",
            "2023_04_18_surftrak3/2023-04-18 11-28-50 vehicle1.csv",
            "2023_04_18_surftrak3/2023-04-18 11-08-53.tlog",
            "2023_04_18_surftrak3/2023-04-18 11-09-39 vehicle1.csv",
            "2023_04_18_surftrak3/00000015.BIN",
            "2023_04_18_surftrak3/2023-04-18 10-15-35 vehicle1.csv",
            "2023_04_18_surftrak3/20230418-110925839.bin",
            "2023_04_18_surftrak3/2023-04-18 09-03-16.tlog",
            "2023_04_18_surftrak3/2023-04-18 09-18-33 vehicle1.csv",
            "2023_04_18_surftrak3/2023-04-18 09-02-30 vehicle1.csv",
            "2023_04_18_surftrak3/2023-04-18 11-03-34.tlog",
            "2023_04_18_surftrak3/00000013.BIN",
            "2023_04_18_surftrak3/00000014.BIN",
            "2023_04_18_surftrak3/20230418-113444299.bin",
            "2023_04_18_surftrak3/2023-04-18 09-37-11.tlog",
            "2023_04_18_surftrak3/20230418-110925677.bin",
        ]

        result = util.filter_qgc_tlog_paths(paths)

        expected = [
            "2023_04_18_surftrak3/2023-04-18 09-00-52.tlog",
            "2023_04_18_surftrak3/2023-04-18 09-03-16.tlog",
            "2023_04_18_surftrak3/2023-04-18 09-19-46.tlog",
            "2023_04_18_surftrak3/2023-04-18 09-37-11.tlog",
            "2023_04_18_surftrak3/2023-04-18 10-07-08.tlog",
            "2023_04_18_surftrak3/2023-04-18 10-58-13.tlog",
            "2023_04_18_surftrak3/2023-04-18 11-03-34.tlog",
            "2023_04_18_surftrak3/2023-04-18 11-08-53.tlog",
            "2023_04_18_surftrak3/2023-04-18 11-12-09.tlog",
            "2023_04_18_surftrak3/2023-04-18 11-22-27.tlog",
        ]

        assert result == expected

    def test_get_outfile_name(self):
        # Default suffix and ext
        assert util.get_outfile_name("path/to/foo.mcap") == "path/to/foo_asl.csv"

        # Suffix with leading underscore
        assert util.get_outfile_name("path/to/foo.mcap", suffix="_HEARTBEAT") == "path/to/foo_asl_HEARTBEAT.csv"

        # Suffix without leading underscore
        assert util.get_outfile_name("path/to/foo.mcap", suffix="HEARTBEAT") == "path/to/foo_asl_HEARTBEAT.csv"

        # Suffix already containing _asl_
        assert util.get_outfile_name("path/to/foo.mcap", suffix="_asl_HEARTBEAT") == "path/to/foo_asl_HEARTBEAT.csv"

        # Custom extension
        assert (
            util.get_outfile_name("path/to/foo.tlog", suffix="_filtered", ext=".tlog")
            == "path/to/foo_asl_filtered.tlog"
        )
        assert util.get_outfile_name("path/to/foo.BIN", suffix="_battery", ext=".pdf") == "path/to/foo_asl_battery.pdf"
        assert util.get_outfile_name("foo.mcap", suffix="_no_video", ext=".mcap") == "foo_asl_no_video.mcap"
