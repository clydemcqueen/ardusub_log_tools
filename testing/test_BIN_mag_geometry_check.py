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
