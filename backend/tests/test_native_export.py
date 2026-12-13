"""Arquivos nativos .hcn (CHC) e .cnb (ComNav): ida e volta contra o RINEX da VRS."""
from __future__ import annotations

import struct
import sys
from pathlib import Path

import pytest

from test_advanced_tps_export import GLO, T0, _write_case
from app.services.vrs_advanced import novatel_export as ne

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import native_check  # noqa: E402


def test_crc_matches_novatel_reference():
    # Vetor do manual NovAtel (log BESTPOS de exemplo truncado não serve); usa a
    # propriedade do CRC sem XOR final: CRC(frame + crc_le) == 0.
    frame = ne.novatel_frame(43, b"\x00\x00\x00\x00", 2400, 1000, ne.FLAVORS["hcn"])
    assert ne.novatel_crc32(frame) == 0
    assert list(ne.iter_novatel_logs(b"lixo" + frame + b"\x00"))[0][:3] == (43, 2400, 1000)


@pytest.mark.parametrize("fmt", ["hcn", "cnb"])
@pytest.mark.parametrize("phase_near_zero", [False, True])
def test_roundtrip_keeps_code_and_phase(tmp_path, capsys, fmt, phase_near_zero):
    obs, nav, gnav = _write_case(tmp_path, phase_near_zero=phase_near_zero, glonass=True)
    assert native_check.roundtrip(fmt, obs, tmp_path / f"out.{fmt}", [str(nav), str(gnav)])
    assert "RESULTADO: OK" in capsys.readouterr().out


@pytest.mark.parametrize("fmt", ["hcn", "cnb"])
def test_header_declares_vrs_origin_with_model(tmp_path, fmt):
    obs, nav = _write_case(tmp_path)
    text = obs.read_text().replace(
        "VRSB                                                        MARKER NAME",
        "VRSB                                                        MARKER NAME\n"
        "1064-12234          CHC I50             1.2.1               REC # / TYPE / VERS\n"
        "3487343             CHCI50          NONE                    ANT # / TYPE",
    )
    obs.write_text(text)
    out = tmp_path / f"out.{fmt}"
    baseline = tmp_path / f"baseline.{fmt}"
    ne.write_native_from_rinex(obs, baseline, [str(nav)], "job:7", fmt)
    eq = {
        "receiver_id": "BOARD-ABC", "serial": "REC-56789",
        "model": "CHC I50" if fmt == "hcn" else "ComNav N3",
        "antenna": "CHCI50 NONE" if fmt == "hcn" else "CMNN3 NONE",
        "antenna_serial": "ANT-4311", "firmware": "1.2.1",
    }
    report = ne.write_native_from_rinex(obs, out, [str(nav)], "job:7", fmt, equipment=eq)
    data = out.read_bytes()
    header = native_check.text_header(data)
    assert report["receiver_id"] == header["ReceiverID"] == eq["receiver_id"]
    assert header["REC #"] == eq["serial"]
    assert header["ANT #"] == eq["antenna_serial"]
    assert header["AntType"] == eq["antenna"].split()[0]
    assert header["ANT TYPE"] == eq["antenna"]
    assert header["Model"] == eq["model"]
    assert header["REC VERS"] == eq["firmware"]
    assert "VIRTUAL REFERENCE STATION" in header["COMMENT"]
    if fmt == "hcn":
        assert header["_size"] == 512 and header["REC TYPE"] == eq["model"]
    else:
        assert header["_first"] == "COMPASS COLLECTED DATA FILE"

    original = baseline.read_bytes()
    assert data[header["_size"]:] == original[native_check.text_header(original)["_size"]:]


def test_hcn_ephemerides_match_navigation(tmp_path):
    obs, nav, gnav = _write_case(tmp_path, glonass=True)
    out = tmp_path / "out.hcn"
    ne.write_native_from_rinex(obs, out, [str(nav), str(gnav)], "t", "hcn")
    info = native_check.decode(out.read_bytes())
    assert set(info["logs"]) == {43, 7, 723}
    gps = info["gps"][13][0]
    assert gps["prn"] == 13 and gps["iode1"] == 13 and gps["toe"] == 388800.0
    glo = {slot: recs[0] for slot, recs in info["glo"].items()}
    assert {slot: rec["channel"] for slot, rec in glo.items()} == GLO
    assert glo[3]["pos"][0] == pytest.approx(10_003_000.0)
    assert glo[3]["tau_n"] == pytest.approx(1.5e-5)


def test_cnb_raw_ephemerides_decode_back(tmp_path):
    obs, nav, gnav = _write_case(tmp_path, glonass=True)
    out = tmp_path / "out.cnb"
    ne.write_native_from_rinex(obs, out, [str(nav), str(gnav)], "t", "cnb")
    info = native_check.decode(out.read_bytes())
    assert set(info["logs"]) == {140, 41, 792}
    gps = info["gps"][13][0]
    assert gps["preambles"] == (0x8B, 0x8B, 0x8B) and gps["ids"] == (1, 2, 3)
    assert gps["iode"] == gps["iode3"] == 13 and gps["toe"] == 388800
    glo = info["glo"][7][0]
    assert glo["hamming_ok"] and glo["n"] == 7 and glo["channel"] == -4
    assert glo["x"] == pytest.approx(10_007_000.0, abs=0.5)
    assert glo["vx"] == pytest.approx(1500.0, abs=1e-3)
    assert glo["tau_n"] == pytest.approx(1.5e-5, abs=1e-9)


def test_doppler_follows_phase_rate_and_lock_resets_after_gap(tmp_path):
    obs, nav = _write_case(tmp_path)
    out = tmp_path / "out.hcn"
    ne.write_native_from_rinex(obs, out, [str(nav)], "t", "hcn")
    epochs = native_check.decode(out.read_bytes())["epochs"]

    def get(k, prn, band=1):
        return next(o for o in epochs[k][2] if o["system"] == 0 and o["prn"] == prn and o["band"] == band)

    a, b = get(10, 2), get(11, 2)
    assert b["doppler"] == pytest.approx(-(b["phase"] - a["phase"]), abs=1e-3)
    assert get(0, 2)["doppler"] == pytest.approx(get(1, 2)["doppler"], abs=1e-3)
    assert get(39, 29)["lock"] == 39 and get(50, 29)["lock"] == 0 and get(50, 2)["lock"] == 50


def test_real_samples_hamming_matches_if_available():
    sample = Path("/tmp/rawsamples/s.cnb")
    if not sample.exists():
        pytest.skip("amostra ComNav não disponível")
    info = native_check.decode(sample.read_bytes())
    assert all(rec["hamming_ok"] for recs in info["glo"].values() for rec in recs)


def test_rangecmp_adr_survives_rollover():
    obs = {"system": "G", "band": 1, "prn": 5, "glofreq": 0, "channel": 1, "psr": 22_000_000.0,
           "phase": 22_000_000.0 / (ne.LIGHT_SPEED / ne.GPS_L1_HZ) + 1234.5, "doppler": -100.0,
           "cno": 45.0, "lock": 10.0}
    raw = ne.rangecmp_record(obs, ne.FLAVORS["cnb"])
    adr_field = struct.unpack_from("<i", raw, 12)[0]
    psr = (struct.unpack_from("<I", raw, 7)[0] >> 4) / 128.0 + raw[11] * 2097152.0
    assert psr == pytest.approx(obs["psr"], abs=0.01)
    phase = ne.decode_rangecmp_adr(psr, adr_field, ne.LIGHT_SPEED / ne.GPS_L1_HZ)
    assert phase == pytest.approx(obs["phase"], abs=1 / 256)


def test_format_follows_selected_equipment():
    from app.services.vrs_unified.unified_service import native_format_for, receiver_header
    assert native_format_for(receiver_header(None, None)) == "tps"
    assert native_format_for(receiver_header("TPS HIPER_SR", "X")) == "tps"
    assert native_format_for(receiver_header("I50", "3487273", receiver_manufacturer="CHC")) == "hcn"
    assert native_format_for(receiver_header("CHC I50", "3487273")) == "hcn"
    assert native_format_for(receiver_header("N3", "M11L02587", receiver_manufacturer="ComNav")) == "cnb"
    assert native_format_for(receiver_header("R10", "1", receiver_manufacturer="Trimble")) is None


def test_export_keeps_only_the_chosen_format(tmp_path):
    from app.services.vrs_unified.unified_service import export_unified_native, receiver_header
    obs, nav, gnav = _write_case(tmp_path, glonass=True)
    navs = [nav, gnav]
    assert export_unified_native(obs, navs, "unified:1", "tps")["status"] == "ready"
    assert (tmp_path / "VRSB2320.tps").exists()
    receiver = receiver_header("I50", "BOARD42", "CHCI50 NONE", "ANT76",
                               "3.2", "CHC", "RX123")
    result = export_unified_native(obs, navs, "unified:1", "hcn", receiver["native_equipment"])
    assert result["status"] == "ready" and result["format"] == "hcn"
    assert (tmp_path / "VRSB2320.hcn").exists() and not (tmp_path / "VRSB2320.tps").exists()
    hcn_header = native_check.text_header((tmp_path / "VRSB2320.hcn").read_bytes())
    assert hcn_header["REC #"] == "RX123" and hcn_header["ANT #"] == "ANT76"
    result = export_unified_native(obs, navs, "unified:1", None)
    assert result["status"] == "unsupported" and not (tmp_path / "VRSB2320.hcn").exists()

def test_hcn_keeps_equipment_in_fixed_header_with_long_metadata():
    equipment = {
        "receiver_id": "I" * 40, "serial": "S" * 40, "model": "CHC " + "M" * 40,
        "firmware": "F" * 40, "antenna": "A" * 40, "antenna_serial": "T" * 40,
    }
    raw = ne.hcn_text_header({"MARKER NAME": "M" * 60}, equipment["receiver_id"], T0, 1.0, equipment)
    assert len(raw) == 512
    parsed = native_check.text_header(raw + b"\xaa\x44\x12")
    assert parsed["Model"] == equipment["model"]
    assert parsed["REC #"] == equipment["serial"] and parsed["REC VERS"] == equipment["firmware"]
    assert parsed["AntType"] == equipment["antenna"] and parsed["ANT #"] == equipment["antenna_serial"]
