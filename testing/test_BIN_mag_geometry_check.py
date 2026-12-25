import math
import shutil

import numpy as np
import pytest

from ardusub_log_tools import BIN_mag_geometry_check as mgc


def _make_synthetic_body_mag(
    yaw_deg: np.ndarray,
    roll_deg: np.ndarray,
    pitch_deg: np.ndarray,
    h_mg: float,
    z_mg: float,
    offset_level: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Generate body-frame FRD MAG vectors from level-frame field + offset."""
    psi = np.radians(yaw_deg)
    bx_lvl = h_mg * np.cos(psi) + offset_level[0]
    by_lvl = -h_mg * np.sin(psi) + offset_level[1]
    bz_lvl = np.full_like(psi, z_mg) + offset_level[2]

    # Forward rotation from level FRD to body FRD (inverse of tilt_compensate_to_level_frd)
    rr = np.radians(roll_deg)
    pp = np.radians(pitch_deg)
    cos_p, sin_p = np.cos(pp), np.sin(pp)
    cos_r, sin_r = np.cos(rr), np.sin(rr)

    mx = bx_lvl * cos_p - bz_lvl * sin_p
    y1 = by_lvl
    z1 = bx_lvl * sin_p + bz_lvl * cos_p
    my = y1 * cos_r + z1 * sin_r
    mz = -y1 * sin_r + z1 * cos_r
    return mx, my, mz


class TestBinMagGeometryCheck:
    def test_decode_compass_devid(self):
        assert mgc.decode_compass_devid(1245450) == "MMC5983 (SPI)"
        assert mgc.decode_compass_devid(1379337) == "AK09915 (I2C)"
        assert mgc.decode_compass_devid(0) == "None"
        # Unknown devtype 0xFE on I2C (bus_type=1)
        unknown_id = (0xFE << 16) | 1
        assert mgc.decode_compass_devid(unknown_id) == "0xFE (I2C)"

    def test_tilt_compensate_and_circle_fit(self):
        yaw = np.linspace(0.0, 355.0, 120)
        roll = 15.0 * np.sin(np.radians(yaw * 2.0))
        pitch = 12.0 * np.cos(np.radians(yaw * 3.0))
        t_s = np.arange(len(yaw), dtype=float) * 0.1

        mx, my, mz = _make_synthetic_body_mag(yaw, roll, pitch, h_mg=187.0, z_mg=500.0, offset_level=(60.0, -80.0, 0.0))
        res = mgc.analyze_compass_geometry(
            instance=0,
            t_s=t_s,
            mx=mx,
            my=my,
            mz=mz,
            att_t=t_s,
            att_roll=roll,
            att_pitch=pitch,
            n_spikes=0,
            params={
                "COMPASS_DEV_ID": 1245450,
                "COMPASS_USE": 1,
                "COMPASS_OFS_X": -10.0,
                "COMPASS_OFS_Y": 20.0,
                "COMPASS_OFS_Z": -30.0,
            },
        )

        assert res.chip_name == "MMC5983 (SPI)"
        assert res.use_flag == 1
        assert res.stored_ofs == (-10.0, 20.0, -30.0)
        assert res.cx_mg == pytest.approx(60.0, abs=0.5)
        assert res.cy_mg == pytest.approx(-80.0, abs=0.5)
        assert res.radius_mg == pytest.approx(187.0, abs=0.5)
        assert res.radial_rms_mg < 0.5
        assert res.horiz_offset_err_mg == pytest.approx(100.0, abs=0.5)
        assert res.max_heading_err_deg == pytest.approx(math.degrees(math.asin(100.0 / 187.0)), abs=0.5)
        assert res.median_bz_mg == pytest.approx(500.0, abs=0.5)
        assert res.yaw_coverage_deg == 360
        assert res.hemisphere_locked is False
        assert res.low_coverage is False

    def test_hemisphere_lock_and_low_coverage(self):
        # 90-degree arc with offset larger than radius
        yaw = np.linspace(0.0, 90.0, 40)
        zeros = np.zeros_like(yaw)
        t_s = np.arange(len(yaw), dtype=float) * 0.1
        mx, my, mz = _make_synthetic_body_mag(yaw, zeros, zeros, h_mg=180.0, z_mg=450.0, offset_level=(250.0, 0.0, 0.0))

        res = mgc.analyze_compass_geometry(
            instance=1,
            t_s=t_s,
            mx=mx,
            my=my,
            mz=mz,
            att_t=t_s,
            att_roll=zeros,
            att_pitch=zeros,
        )

        assert res.hemisphere_locked is True
        assert res.max_heading_err_deg == 180.0
        assert res.low_coverage is True
        assert res.yaw_coverage_deg < mgc.LOW_COVERAGE_DEG

    def test_spike_filtering_in_reader_helper(self, tmp_path):
        yaw = np.linspace(0.0, 355.0, 72)
        zeros = np.zeros_like(yaw)
        t_s = np.arange(len(yaw), dtype=float) * 0.1
        mx, my, mz = _make_synthetic_body_mag(
            yaw, zeros, zeros, h_mg=185.0, z_mg=480.0, offset_level=(30.0, -40.0, 0.0)
        )

        # Inject two large spikes (> 1500 mG)
        mx_spiked = mx.copy()
        mx_spiked[5] = 5000.0
        mx_spiked[40] = -4200.0
        norms = np.sqrt(mx_spiked * mx_spiked + my * my + mz * mz)
        clean = norms < mgc.DEFAULT_SPIKE_THRESHOLD_MG
        n_spikes = int(np.sum(~clean))

        res = mgc.analyze_compass_geometry(
            instance=0,
            t_s=t_s[clean],
            mx=mx_spiked[clean],
            my=my[clean],
            mz=mz[clean],
            att_t=t_s,
            att_roll=zeros,
            att_pitch=zeros,
            n_spikes=n_spikes,
        )

        assert res.n_spikes == 2
        assert res.radius_mg == pytest.approx(185.0, abs=0.5)
        assert res.cx_mg == pytest.approx(30.0, abs=0.5)
        assert res.cy_mg == pytest.approx(-40.0, abs=0.5)

    def test_resolve_wmm_reference(self):
        # ORGN lookup (Los Angeles area, matching testing/small2.BIN)
        ref_orgn = mgc.resolve_wmm_reference(orgn=(33.810313, -118.393867))
        assert ref_orgn.h_mg > 150.0
        assert ref_orgn.z_mg is not None and ref_orgn.z_mg > 200.0
        assert "ORGN" in ref_orgn.source

        # CLI --lat/--lon overrides ORGN
        ref_cli = mgc.resolve_wmm_reference(orgn=(33.81, -118.39), lat=0.0, lon=0.0)
        assert "CLI --lat/--lon" in ref_cli.source
        assert ref_cli.h_mg != pytest.approx(ref_orgn.h_mg, abs=10.0)

        # CLI --expected-h overrides everything
        ref_exp = mgc.resolve_wmm_reference(orgn=(33.81, -118.39), expected_h=200.0, expected_z=400.0)
        assert ref_exp.h_mg == 200.0
        assert ref_exp.z_mg == 400.0
        assert ref_exp.f_mg == pytest.approx(math.hypot(200.0, 400.0))
        assert ref_exp.incl_deg == pytest.approx(math.degrees(math.atan2(400.0, 200.0)))

        # Missing ORGN and no CLI override raises MissingLocationError
        with pytest.raises(mgc.MissingLocationError):
            mgc.resolve_wmm_reference(orgn=None)

        # Only one of lat/lon raises ValueError
        with pytest.raises(ValueError):
            mgc.resolve_wmm_reference(orgn=None, lat=33.8)

    def test_end_to_end_small2_bin(self, tmp_path, capsys):
        rc = mgc.main(["testing/small2.BIN", "-o", str(tmp_path)])
        assert rc == 0

        pdfs = list(tmp_path.glob("*.pdf"))
        assert len(pdfs) == 1
        content = pdfs[0].read_bytes()
        assert content.startswith(b"%PDF-")
        assert len(content) > 5000

        out = capsys.readouterr().out
        assert "e_off(mG)" in out
        assert "max_err" in out
        assert "MAG0" in out

    def test_recursive_and_output_dir_disambiguation(self, tmp_path):
        d1 = tmp_path / "dive_a"
        d2 = tmp_path / "dive_b"
        out_dir = tmp_path / "pdfs"
        d1.mkdir()
        d2.mkdir()
        shutil.copy2("testing/small2.BIN", d1 / "small2.BIN")
        shutil.copy2("testing/small2.BIN", d2 / "small2.BIN")

        rc = mgc.main(["-r", str(d1), str(d2), "-o", str(out_dir)])
        assert rc == 0

        pdfs = sorted(out_dir.glob("*.pdf"))
        assert len(pdfs) == 2
        assert all(p.read_bytes().startswith(b"%PDF-") for p in pdfs)

    def test_missing_orgn_returns_nonzero(self, tmp_path, monkeypatch):
        fake_data = mgc.RawBinMagData(bin_path="testing/small2.BIN", orgn=None)
        monkeypatch.setattr(mgc, "read_bin_mag_data", lambda *args, **kwargs: fake_data)

        rc = mgc.main(["testing/small2.BIN", "-o", str(tmp_path)])
        assert rc == 1
        assert list(tmp_path.glob("*.pdf")) == []

    def test_uncalibrate_mag_exact_inverse(self):
        rng = np.random.default_rng(42)
        m_raw = rng.normal(0.0, 250.0, size=(3, 50))
        ofs = np.array([-192.6, 110.2, 183.0])
        scale = 1.079
        dia = np.array([0.884, 0.946, 0.949])
        odi = np.array([0.012, -0.018, 0.009])
        mat = np.array(
            [
                [dia[0], odi[0], odi[1]],
                [odi[0], dia[1], odi[2]],
                [odi[1], odi[2], dia[2]],
            ]
        )
        m_cal = mat @ (scale * (m_raw + ofs[:, None]))

        params = {
            "COMPASS_OFS2_X": ofs[0],
            "COMPASS_OFS2_Y": ofs[1],
            "COMPASS_OFS2_Z": ofs[2],
            "COMPASS_SCALE2": scale,
            "COMPASS_DIA2_X": dia[0],
            "COMPASS_DIA2_Y": dia[1],
            "COMPASS_DIA2_Z": dia[2],
            "COMPASS_ODI2_X": odi[0],
            "COMPASS_ODI2_Y": odi[1],
            "COMPASS_ODI2_Z": odi[2],
        }
        rx, ry, rz = mgc.uncalibrate_mag(m_cal[0], m_cal[1], m_cal[2], params, instance=1)
        np.testing.assert_allclose(np.vstack([rx, ry, rz]), m_raw, atol=1e-9)

    def test_cross_dive_yz_rotating_dipole(self, tmp_path):
        wmm = mgc.WmmReference(h_mg=187.0, z_mg=500.0, f_mg=534.0, incl_deg=69.5, decl_deg=14.8, source="test")
        angles_deg = [0.0, 55.0, 125.0, 190.0, 250.0, 310.0]
        dev0, dev1 = 1245450, 1379337
        center0 = (-120.0, 50.0)
        center1 = (-280.0, -220.0)
        r0_true, r1_true = 220.0, 80.0
        yaw = np.linspace(0.0, 355.0, 72)
        zeros = np.zeros_like(yaw)
        t_s = np.arange(len(yaw), dtype=float) * 0.1

        records = []
        for idx, ang_deg in enumerate(angles_deg):
            ang = math.radians(ang_deg)
            raw_int0 = (40.0, center0[0] + r0_true * math.cos(ang), center0[1] + r0_true * math.sin(ang))
            raw_int1 = (-90.0, center1[0] + r1_true * math.cos(ang), center1[1] + r1_true * math.sin(ang))

            # Change calibration parameters halfway through the dataset
            if idx < 3:
                p0 = {
                    "COMPASS_DEV_ID": dev0,
                    "COMPASS_OFS_X": -47.5,
                    "COMPASS_OFS_Y": 250.3,
                    "COMPASS_OFS_Z": -55.6,
                    "COMPASS_DIA_X": 1.031,
                    "COMPASS_DIA_Y": 1.044,
                    "COMPASS_DIA_Z": 0.979,
                    "COMPASS_SCALE": 0.990,
                }
                p1 = {
                    "COMPASS_DEV_ID2": dev1,
                    "COMPASS_OFS2_X": 95.0,
                    "COMPASS_OFS2_Y": 360.4,
                    "COMPASS_OFS2_Z": 196.3,
                    "COMPASS_DIA2_X": 1.0,
                    "COMPASS_DIA2_Y": 1.0,
                    "COMPASS_DIA2_Z": 1.0,
                    "COMPASS_SCALE2": 1.027,
                }
            else:
                p0 = {
                    "COMPASS_DEV_ID": dev0,
                    "COMPASS_OFS_X": -192.6,
                    "COMPASS_OFS_Y": 110.2,
                    "COMPASS_OFS_Z": 183.0,
                    "COMPASS_DIA_X": 1.007,
                    "COMPASS_DIA_Y": 1.036,
                    "COMPASS_DIA_Z": 0.937,
                    "COMPASS_SCALE": 1.025,
                }
                p1 = {
                    "COMPASS_DEV_ID2": dev1,
                    "COMPASS_OFS2_X": -47.7,
                    "COMPASS_OFS2_Y": 288.7,
                    "COMPASS_OFS2_Z": 312.3,
                    "COMPASS_DIA2_X": 0.884,
                    "COMPASS_DIA2_Y": 0.946,
                    "COMPASS_DIA2_Z": 0.949,
                    "COMPASS_SCALE2": 1.079,
                }

            # Build raw readings, then apply ArduPilot forward cal transform
            def apply_cal(raw_xyz, params, inst):
                suf = mgc._get_instance_param_suffix(inst)
                ofs = np.array(
                    [params[f"COMPASS_OFS{suf}_X"], params[f"COMPASS_OFS{suf}_Y"], params[f"COMPASS_OFS{suf}_Z"]]
                )
                dia = np.array(
                    [params[f"COMPASS_DIA{suf}_X"], params[f"COMPASS_DIA{suf}_Y"], params[f"COMPASS_DIA{suf}_Z"]]
                )
                scale = params[f"COMPASS_SCALE{suf}"]
                m = np.vstack(raw_xyz)
                m = (m + ofs[:, None]) * scale
                m = np.diag(dia) @ m
                return m[0], m[1], m[2]

            raw0 = _make_synthetic_body_mag(yaw, zeros, zeros, wmm.h_mg, wmm.z_mg, offset_level=raw_int0)
            raw1 = _make_synthetic_body_mag(yaw, zeros, zeros, wmm.h_mg, wmm.z_mg, offset_level=raw_int1)
            cal0 = apply_cal(raw0, p0, 0)
            cal1 = apply_cal(raw1, p1, 1)

            # Swap MAG0/MAG1 instance ordering on dive index 4 to verify grouping by DEV_ID
            if idx == 4:
                swapped0 = {k.replace("COMPASS_DEV_ID2", "COMPASS_DEV_ID").replace("2", ""): v for k, v in p1.items()}
                swapped0["COMPASS_DEV_ID"] = dev1
                swapped1 = {
                    k.replace("COMPASS_DEV_ID", "COMPASS_DEV_ID2")
                    .replace("COMPASS_OFS_", "COMPASS_OFS2_")
                    .replace("COMPASS_DIA_", "COMPASS_DIA2_")
                    .replace("COMPASS_SCALE", "COMPASS_SCALE2"): v
                    for k, v in p0.items()
                }
                swapped1["COMPASS_DEV_ID2"] = dev0
                r0 = mgc.analyze_compass_geometry(0, t_s, *cal1, t_s, zeros, zeros, params=swapped0, wmm_z_mg=wmm.z_mg)
                r1 = mgc.analyze_compass_geometry(1, t_s, *cal0, t_s, zeros, zeros, params=swapped1, wmm_z_mg=wmm.z_mg)
                res_list = [r0, r1]
            else:
                r0 = mgc.analyze_compass_geometry(0, t_s, *cal0, t_s, zeros, zeros, params=p0, wmm_z_mg=wmm.z_mg)
                r1 = mgc.analyze_compass_geometry(1, t_s, *cal1, t_s, zeros, zeros, params=p1, wmm_z_mg=wmm.z_mg)
                res_list = [r0, r1]

            records.append(
                mgc.Stage1FileRecord(
                    bin_path=f"/fake/2026_05_0{idx + 1}_dive/0000000{idx + 1}.BIN",
                    wmm=wmm,
                    results=res_list,
                )
            )

        analysis = mgc.analyze_cross_dive_yz(records)
        assert len(analysis.sensors) == 2
        s0 = next(s for s in analysis.sensors if s.dev_id == dev0)
        s1 = next(s for s in analysis.sensors if s.dev_id == dev1)

        assert s0.has_circle_fit is True
        assert s1.has_circle_fit is True
        assert s0.radius_mg == pytest.approx(r0_true, abs=5.0)
        assert s1.radius_mg == pytest.approx(r1_true, abs=5.0)
        assert set(s0.planes.keys()) == {"YZ", "XY", "XZ"}
        assert s0.pca_normal is not None
        assert abs(s0.pca_normal[0]) > 0.9

        assert len(analysis.pairwise) == 1
        pw = analysis.pairwise[0]
        assert pw.r_y is not None and pw.r_y > 0.99
        assert pw.r_z is not None and pw.r_z > 0.99
        assert pw.radius_ratio == pytest.approx(r0_true / r1_true, abs=0.1)
        assert pw.mean_abs_phase_diff_deg is not None and pw.mean_abs_phase_diff_deg < 3.0

        out_pdf = tmp_path / "mag_shift_analysis.pdf"
        mgc.generate_yz_analysis_pdf(analysis, str(out_pdf))
        assert out_pdf.exists()
        assert out_pdf.read_bytes().startswith(b"%PDF-")

    def test_cross_dive_three_clusters_no_false_circle(self, tmp_path):
        wmm = mgc.WmmReference(h_mg=187.0, z_mg=500.0, f_mg=534.0, incl_deg=69.5, decl_deg=14.8, source="test")
        # 9 dives arranged in 3 tight discrete clusters separated by ~250 mG
        clusters = [(190.0, -140.0), (-120.0, -240.0), (-120.0, -340.0)]
        jitters = [(-4.0, 3.0), (0.0, 0.0), (5.0, -2.0)]
        records = []
        idx = 0
        for cx, cz in clusters:
            for dx, dz in jitters:
                idx += 1
                res = mgc.CompassGeometryResult(
                    instance=0,
                    dev_id=1245450,
                    chip_name="MMC5983 (SPI)",
                    use_flag=1,
                    stored_ofs=(0.0, 0.0, 0.0),
                    n_samples=100,
                    n_spikes=0,
                    cx_mg=0.0,
                    cy_mg=0.0,
                    radius_mg=187.0,
                    radial_rms_mg=5.0,
                    horiz_offset_err_mg=0.0,
                    max_heading_err_deg=0.0,
                    hemisphere_locked=False,
                    median_bz_mg=500.0,
                    std_bz_mg=5.0,
                    median_dip_deg=69.5,
                    yaw_coverage_deg=360,
                    low_coverage=False,
                    elapsed_s=np.zeros(10),
                    bx_lvl=np.zeros(10),
                    by_lvl=np.zeros(10),
                    raw_cx_mg=cx + dx,
                    raw_cy_mg=-100.0 + dx,
                    raw_cz_mg=cz + dz,
                    raw_radius_mg=187.0,
                )
                records.append(
                    mgc.Stage1FileRecord(
                        bin_path=f"/fake/2026_07_0{idx}_dive/0000000{idx}.BIN",
                        wmm=wmm,
                        results=[res],
                    )
                )

        analysis = mgc.analyze_cross_dive_yz(records)
        assert len(analysis.sensors) == 1
        s0 = analysis.sensors[0]
        assert s0.planes["XZ"].has_circle_fit is False
        assert s0.planes["XZ"].arc_sectors < mgc.MIN_CIRCLE_SECTORS

        out_pdf = tmp_path / "mag_shift_3clusters.pdf"
        mgc.generate_yz_analysis_pdf(analysis, str(out_pdf))
        assert out_pdf.exists()
        assert out_pdf.read_bytes().startswith(b"%PDF-")

    def test_cross_dive_yz_stable_no_rotation(self, tmp_path):
        wmm = mgc.WmmReference(h_mg=187.0, z_mg=500.0, f_mg=534.0, incl_deg=69.5, decl_deg=14.8, source="test")
        jitters = [(0.0, 0.0), (8.0, -5.0), (-6.0, 7.0), (4.0, 9.0), (-7.0, -4.0)]
        records = []
        for idx, (dy, dz) in enumerate(jitters):
            res = mgc.CompassGeometryResult(
                instance=0,
                dev_id=1245450,
                chip_name="MMC5983 (SPI)",
                use_flag=1,
                stored_ofs=(0.0, 0.0, 0.0),
                n_samples=100,
                n_spikes=0,
                cx_mg=0.0,
                cy_mg=0.0,
                radius_mg=187.0,
                radial_rms_mg=5.0,
                horiz_offset_err_mg=0.0,
                max_heading_err_deg=0.0,
                hemisphere_locked=False,
                median_bz_mg=500.0,
                std_bz_mg=5.0,
                median_dip_deg=69.5,
                yaw_coverage_deg=360,
                low_coverage=False,
                elapsed_s=np.zeros(10),
                bx_lvl=np.zeros(10),
                by_lvl=np.zeros(10),
                raw_cx_mg=10.0,
                raw_cy_mg=100.0 + dy,
                raw_cz_mg=-50.0 + dz,
                raw_radius_mg=187.0,
            )
            records.append(
                mgc.Stage1FileRecord(
                    bin_path=f"/fake/2026_06_0{idx + 1}_dive/0000000{idx + 1}.BIN",
                    wmm=wmm,
                    results=[res],
                )
            )

        analysis = mgc.analyze_cross_dive_yz(records)
        assert len(analysis.sensors) == 1
        s0 = analysis.sensors[0]
        assert s0.has_circle_fit is False
        assert s0.rms_spread_yz_mg < 20.0

        out_pdf = tmp_path / "mag_yz_stable.pdf"
        mgc.generate_yz_analysis_pdf(analysis, str(out_pdf))
        assert out_pdf.exists()
        assert out_pdf.read_bytes().startswith(b"%PDF-")

    def test_cli_analyze_flag_and_output_dir(self, tmp_path, monkeypatch, capsys):
        # 1 file with --analyze should skip Y-Z PDF
        d_single = tmp_path / "single"
        d_single.mkdir()
        rc = mgc.main(["testing/small2.BIN", "--analyze", "-o", str(d_single)])
        assert rc == 0
        assert not (d_single / "mag_shift_analysis.pdf").exists()
        assert "Skipping --analyze" in capsys.readouterr().out

        # 2+ files with --analyze and no output dir writes mag_shift_analysis.pdf in cwd
        cwd_dir = tmp_path / "cwd"
        cwd_dir.mkdir()
        d1 = tmp_path / "2026_01_01_a"
        d2 = tmp_path / "2026_01_02_b"
        d1.mkdir()
        d2.mkdir()
        shutil.copy2("testing/small2.BIN", d1 / "small2.BIN")
        shutil.copy2("testing/small2.BIN", d2 / "small2.BIN")

        def _fake_analyze(
            instance, t_s, mx, my, mz, att_t, att_roll, att_pitch, n_spikes=0, params=None, wmm_z_mg=None
        ):
            return mgc.CompassGeometryResult(
                instance=instance,
                dev_id=1245450,
                chip_name="MMC5983 (SPI)",
                use_flag=1,
                stored_ofs=(0.0, 0.0, 0.0),
                n_samples=len(t_s),
                n_spikes=n_spikes,
                cx_mg=5.0,
                cy_mg=-5.0,
                radius_mg=230.0,
                radial_rms_mg=4.0,
                horiz_offset_err_mg=7.0,
                max_heading_err_deg=2.0,
                hemisphere_locked=False,
                median_bz_mg=wmm_z_mg or 400.0,
                std_bz_mg=4.0,
                median_dip_deg=60.0,
                yaw_coverage_deg=360,
                low_coverage=False,
                elapsed_s=t_s - t_s[0],
                bx_lvl=np.linspace(-200, 200, len(t_s)),
                by_lvl=np.linspace(-200, 200, len(t_s)),
                cz_mg=0.0,
                raw_cx_mg=10.0,
                raw_cy_mg=20.0,
                raw_cz_mg=30.0,
                raw_radius_mg=230.0,
            )

        monkeypatch.setattr(mgc, "analyze_compass_geometry", _fake_analyze)
        monkeypatch.chdir(cwd_dir)

        rc = mgc.main([str(d1 / "small2.BIN"), str(d2 / "small2.BIN"), "--analyze"])
        assert rc == 0
        assert (cwd_dir / "mag_shift_analysis.pdf").exists()

        # --output_dir alias writes mag_shift_analysis.pdf into specified dir
        out_alias = tmp_path / "alias_out"
        rc = mgc.main([str(d1 / "small2.BIN"), str(d2 / "small2.BIN"), "--analyze", "--output_dir", str(out_alias)])
        assert rc == 0
        assert (out_alias / "mag_shift_analysis.pdf").exists()
        assert (out_alias / "mag_shift_analysis.pdf").read_bytes().startswith(b"%PDF-")
