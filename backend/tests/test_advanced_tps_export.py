"""Exportação Topcon TPS (GREIS): ida e volta contra o RINEX de origem."""
from __future__ import annotations

import io
import math
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from gnss_fixtures import analytic_circular_position, make_record, write_rinex2_nav
from app.routers.vrs_advanced import build_advanced_export_zip
from app.services.vrs_advanced.advanced_tps_export import write_advanced_tps_from_rinex

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import tps_check  # noqa: E402

C = 299792458.0
L1, L2 = C / 1575.42e6, C / 1227.60e6
T0 = datetime(2026, 8, 20, 12, 0, 0)
PRNS = [2, 5, 7, 13, 15, 18, 21, 24, 29]
STA = (4100000.0, -4650000.0, -160000.0)


def _write_case(tmp_path: Path, n: int = 120, phase_near_zero: bool = False,
                drop_nav: int | None = None, thin_epoch: int | None = None):
    recs = {p: make_record(T0, m0=0.3 * p, omega0=0.7 * p, iode=float(p), iodc=float(p)) for p in PRNS}
    nav = write_rinex2_nav(tmp_path / "test2320.26n",
                           [(p, T0, recs[p]) for p in PRNS if p != drop_nav])
    last = T0 + timedelta(seconds=n - 1)
    lines = [
        "     2.11           OBSERVATION DATA    G (GPS)             RINEX VERSION / TYPE",
        "VRSB                                                        MARKER NAME",
        f"{STA[0]:14.4f}{STA[1]:14.4f}{STA[2]:14.4f}                  APPROX POSITION XYZ",
        "     6    C1    P1    L1    C2    P2    L2                  # / TYPES OF OBSERV",
        "  2026     8    20    12     0    0.0000000     GPS         TIME OF FIRST OBS",
        f"  2026     8    20    12 {last.minute:5d} {float(last.second):12.7f}     GPS         TIME OF LAST OBS",
        "                                                            END OF HEADER",
    ]
    first = {}
    for k in range(n):
        t = T0 + timedelta(seconds=k)
        sats = PRNS[:3] if k == thin_epoch else (PRNS if not 40 <= k < 50 else PRNS[:-1])
        lines.append(f" 26  8 20 {t.hour:2d} {t.minute:2d}{t.second:11.7f}  0{len(sats):3d}"
                     + "".join(f"G{p:02d}" for p in sats))
        for p in sats:
            r = math.dist(analytic_circular_position(recs[p], t), STA) + 120.0
            first.setdefault(p, r)
            if phase_near_zero:   # receptor que zera a fase no início do rastreio
                ph1, ph2 = (r - first[p]) / L1 + 0.25, (r - first[p]) / L2 - 0.4
            else:
                ph1, ph2 = r / L1 + 1000 * p + 0.25, r / L2 + 800 * p - 0.4
            vals = [r, r + 0.3, ph1, r + 1.1, r + 1.2]
            lines.append("".join(f"{v:14.3f}  " for v in vals).rstrip())
            lines.append(f"{ph2:14.3f}")
    obs = tmp_path / "VRSB2320.26o"
    obs.write_text("\n".join(lines) + "\n")
    return obs, nav


@pytest.mark.parametrize("phase_near_zero", [False, True])
def test_roundtrip_keeps_code_and_phase(tmp_path, capsys, phase_near_zero):
    obs, nav = _write_case(tmp_path, phase_near_zero=phase_near_zero)
    tps_check.roundtrip(obs, tmp_path / "out.tps", [str(nav)])
    out = capsys.readouterr().out
    assert "RESULTADO: OK" in out, out


def test_slip_after_gap_resets_tracking(tmp_path):
    obs, nav = _write_case(tmp_path)
    tps = tmp_path / "out.tps"
    write_advanced_tps_from_rinex(obs, tps, [str(nav)], "t")
    epochs = tps_check.decode_epochs(tps.read_bytes())
    def tc(k, prn):
        m = epochs[k]["msg"]
        return m["TC"][m["SI"].index(prn)]
    assert tc(39, 29) == 39 and tc(50, 29) == 0 and tc(50, 2) == 50


def test_skips_bad_epoch_and_satellite_without_nav(tmp_path):
    obs, nav = _write_case(tmp_path, drop_nav=29, thin_epoch=10)
    report = write_advanced_tps_from_rinex(obs, tmp_path / "out.tps", [str(nav)], "t")
    assert report["skipped_epochs"] == 1
    assert report["satellites_without_nav"] == ["G29"]
    assert report["epochs"] == 119
    epochs = tps_check.decode_epochs((tmp_path / "out.tps").read_bytes())
    assert all(29 not in ep["msg"]["SI"] for ep in epochs)


def test_no_navigation_is_reported(tmp_path):
    obs, _ = _write_case(tmp_path)
    with pytest.raises(ValueError, match="NAV GPS"):
        write_advanced_tps_from_rinex(obs, tmp_path / "out.tps", [], "t")


def test_zip_includes_tps_of_same_session(tmp_path):
    results = tmp_path / "results"
    export = results / "exports" / "abc"
    export.mkdir(parents=True)
    (results / "ADVANCED_BASE.obs").write_text("RINEX A")
    (export / "ORBITBASE_VRS.obs").write_text("RINEX A")
    (export / "ORBITBASE_VRS.tps").write_bytes(b"TPS")
    names = zipfile.ZipFile(io.BytesIO(build_advanced_export_zip(tmp_path, "BASE2320.26o"))).namelist()
    assert "BASE2320.tps" in names
    (results / "ADVANCED_BASE.obs").write_text("RINEX B")   # reprocessado sem TPS
    names = zipfile.ZipFile(io.BytesIO(build_advanced_export_zip(tmp_path, "BASE2320.26o"))).namelist()
    assert "BASE2320.tps" not in names
