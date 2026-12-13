"""Conferência dos arquivos nativos .hcn (CHC) e .cnb (ComNav) do OrbitBase.

Uso (a partir de backend/):
  python scripts/native_check.py inspect ARQUIVO.hcn|.cnb
      Cabeçalho de texto, contagem de logs NovAtel e primeira época.
  python scripts/native_check.py roundtrip hcn|cnb RINEX.obs SAIDA NAV1 [NAV2 ...]
      Gera o arquivo a partir do RINEX da VRS, decodifica de volta e compara
      código e fase satélite a satélite (fase a menos de um inteiro por arco).

Funciona também com arquivos de campo reais (inspect). Só grava SAIDA.
"""
from __future__ import annotations

import struct
import sys
from collections import Counter, defaultdict
from math import pi
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.vrs_advanced.novatel_export import (  # noqa: E402
    GLO_L1_BASE, GLO_L1_STEP, GLO_L2_BASE, GLO_L2_STEP, GPS_L1_HZ, GPS_L2_HZ, LIGHT_SPEED,
    decode_rangecmp_adr, glonass_hamming, iter_novatel_logs, write_native_from_rinex,
)

SIGNAL_BAND = {(0, 0): 1, (0, 9): 2, (1, 0): 1, (1, 5): 2}


def text_header(data: bytes) -> dict:
    end = data.find(b"\xaa\x44\x12")
    text = data[:end if end >= 0 else 1024].split(b"\x00", 1)[0].decode("ascii", "replace")
    out = {"_first": text.split("\r\n", 1)[0], "_size": end}
    for line in text.split("\r\n")[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            out[key] = value
    return out


def _wavelength(system: int, band: int, channel: int | None) -> float:
    if system == 0:
        return LIGHT_SPEED / (GPS_L1_HZ if band == 1 else GPS_L2_HZ)
    if band == 1:
        return LIGHT_SPEED / (GLO_L1_BASE + channel * GLO_L1_STEP)
    return LIGHT_SPEED / (GLO_L2_BASE + channel * GLO_L2_STEP)


def _bits(data: bytes, start: int, width: int, signed: bool = False) -> int:
    value = int.from_bytes(data, "big") >> (len(data) * 8 - start - width) & ((1 << width) - 1)
    if signed and value >> (width - 1):
        value -= 1 << width
    return value


def decode_subframes(raw: bytes) -> dict:
    """Subquadros LNAV 1-3 (30 bytes cada, sem paridade) -> parâmetros RINEX."""
    s1, s2, s3 = raw[0:30], raw[30:60], raw[60:90]
    out = {
        "preambles": (s1[0], s2[0], s3[0]),
        "ids": tuple(_bits(s, 43, 3) for s in (s1, s2, s3)),
        "week10": _bits(s1, 48, 10), "health": _bits(s1, 64, 6),
        "iodc": _bits(s1, 70, 2) << 8 | _bits(s1, 168, 8),
        "tgd": _bits(s1, 160, 8, True) * 2 ** -31, "toc": _bits(s1, 176, 16) * 16,
        "af2": _bits(s1, 192, 8, True) * 2 ** -55, "af1": _bits(s1, 200, 16, True) * 2 ** -43,
        "af0": _bits(s1, 216, 22, True) * 2 ** -31,
        "iode": _bits(s2, 48, 8), "crs": _bits(s2, 56, 16, True) * 2 ** -5,
        "delta_n": _bits(s2, 72, 16, True) * 2 ** -43 * pi, "m0": _bits(s2, 88, 32, True) * 2 ** -31 * pi,
        "cuc": _bits(s2, 120, 16, True) * 2 ** -29, "ecc": _bits(s2, 136, 32) * 2 ** -33,
        "cus": _bits(s2, 168, 16, True) * 2 ** -29, "sqrt_a": _bits(s2, 184, 32) * 2 ** -19,
        "toe": _bits(s2, 216, 16) * 16,
        "cic": _bits(s3, 48, 16, True) * 2 ** -29, "omega0": _bits(s3, 64, 32, True) * 2 ** -31 * pi,
        "cis": _bits(s3, 96, 16, True) * 2 ** -29, "i0": _bits(s3, 112, 32, True) * 2 ** -31 * pi,
        "crc": _bits(s3, 144, 16, True) * 2 ** -5, "w": _bits(s3, 160, 32, True) * 2 ** -31 * pi,
        "omega_dot": _bits(s3, 192, 24, True) * 2 ** -43 * pi, "iode3": _bits(s3, 216, 8),
        "idot": _bits(s3, 224, 14, True) * 2 ** -43 * pi,
    }
    return out


def _sm(value: int, width: int) -> int:
    magnitude = value & ((1 << (width - 1)) - 1)
    return -magnitude if value >> (width - 1) else magnitude


def decode_glonass_strings(strings: list[bytes]) -> dict:
    out = {"hamming_ok": True}
    for raw in strings:
        word = int.from_bytes(raw[:11], "big")
        out["hamming_ok"] &= glonass_hamming(word >> 8 << 8) == (word & 0xFF)

        def field(hi: int, width: int) -> int:
            return word >> (hi - width) & ((1 << width) - 1)

        m = field(84, 4)
        if m in (1, 2, 3):
            axis = "xyz"[m - 1]
            out["v" + axis] = _sm(field(64, 24), 24) * 2 ** -20 * 1000
            out["a" + axis] = _sm(field(40, 5), 5) * 2 ** -30 * 1000
            out[axis] = _sm(field(35, 27), 27) * 2 ** -11 * 1000
        if m == 1:
            out["tk"] = field(76, 5) * 3600 + field(71, 6) * 60 + field(65, 1) * 30
        elif m == 2:
            out["Bn"], out["tb"] = field(80, 3), field(76, 7) * 900
        elif m == 3:
            out["gamma_n"] = _sm(field(79, 11), 11) * 2 ** -40
        elif m == 4:
            out["tau_n"] = _sm(field(80, 22), 22) * 2 ** -30
            out["NT"], out["n"] = field(26, 11), field(15, 5)
    return out


def decode(data: bytes) -> dict:
    """{'header', 'epochs': [(semana, ms, [obs])], 'gps': {prn: [...]}, 'glo': {slot: [...]}, 'logs'}."""
    result = {"header": text_header(data), "epochs": [], "gps": defaultdict(list),
              "glo": defaultdict(list), "logs": Counter()}
    channels = {}
    pending = []
    for msg_id, week, millis, body in iter_novatel_logs(data):
        result["logs"][msg_id] += 1
        if msg_id == 7:
            values = struct.unpack_from("<IdIIIII" + "d" * 16 + "I" + "d" * 5 + "Idd", body)
            names = ("prn tow health iode1 iode2 week zweek toe A delta_n m0 ecc w cuc cus crc crs "
                     "cic cis i0 idot omega0 omega_dot iodc toc tgd af0 af1 af2 AS N URA").split()
            result["gps"][values[0]].append(dict(zip(names, values)))
        elif msg_id == 41:
            prn, ref_week, ref_secs = struct.unpack_from("<III", body)
            result["gps"][prn].append({"ref_week": ref_week, "ref_secs": ref_secs, **decode_subframes(body[12:102])})
        elif msg_id == 723:
            v = struct.unpack_from("<HHBBHIIHBBII" + "d" * 12 + "IIIII", body)
            slot, channel = v[0] - 37, v[1] - 7
            channels[slot] = channel
            result["glo"][slot].append({"channel": channel, "week": v[4], "millis": v[5], "issue": v[10],
                                        "pos": v[12:15], "vel": v[15:18], "acc": v[18:21],
                                        "tau_n": v[21], "gamma_n": v[23]})
        elif msg_id == 792:
            slot, freq, _, ref_week, ref_ms, count = struct.unpack_from("<HHIIII", body)
            channels[slot - 37] = freq - 7
            strings = [body[20 + 12 * i:31 + 12 * i] for i in range(count)]
            result["glo"][slot - 37].append({"channel": freq - 7, "week": ref_week, "millis": ref_ms,
                                             **decode_glonass_strings(strings)})
        elif msg_id == 43:
            count = struct.unpack_from("<I", body)[0]
            obs = []
            for i in range(count):
                prn, glofreq, psr, _, adr, _, doppler, cno, lock, status = struct.unpack_from(
                    "<HHdfdffffI", body, 4 + 44 * i)
                system, signal = status >> 16 & 7, status >> 21 & 31
                if (system, signal) not in SIGNAL_BAND:
                    continue
                obs.append({"system": system, "band": SIGNAL_BAND[(system, signal)],
                            "prn": prn if system == 0 else prn - 37, "psr": psr, "phase": -adr,
                            "doppler": doppler, "cno": cno, "lock": lock})
            result["epochs"].append((week, millis, obs))
        elif msg_id == 140:
            count = struct.unpack_from("<I", body)[0]
            raw_obs = []
            for i in range(count):
                p = 4 + 24 * i
                status = struct.unpack_from("<I", body, p)[0]
                system, signal = status >> 16 & 7, status >> 21 & 31
                if (system, signal) not in SIGNAL_BAND:
                    continue
                dop = struct.unpack_from("<I", body, p + 4)[0] & 0xFFFFFFF
                dop = (dop - (1 << 28) if dop >> 27 else dop) / 256.0
                psr = (struct.unpack_from("<I", body, p + 7)[0] >> 4) / 128.0 + body[p + 11] * 2097152.0
                adr_field = struct.unpack_from("<i", body, p + 12)[0]
                word = struct.unpack_from("<I", body, p + 18)[0]
                prn = body[p + 17]
                raw_obs.append((system, SIGNAL_BAND[(system, signal)], prn if system == 0 else prn - 37,
                                psr, adr_field, dop, (word >> 21 & 31) + 20, (word & 0x1FFFFF) / 32))
            pending.append((week, millis, raw_obs))
    for week, millis, raw_obs in pending:
        obs = []
        for system, band, prn, psr, adr_field, dop, cno, lock in raw_obs:
            channel = channels.get(prn) if system == 1 else None
            if system == 1 and channel is None:
                continue
            phase = decode_rangecmp_adr(psr, adr_field, _wavelength(system, band, channel))
            obs.append({"system": system, "band": band, "prn": prn, "psr": psr, "phase": phase,
                        "doppler": dop, "cno": cno, "lock": lock})
        result["epochs"].append((week, millis, obs))
    return result


def inspect(path: Path) -> None:
    info = decode(path.read_bytes())
    print("Cabeçalho:", info["header"])
    print("Logs:", dict(info["logs"]))
    print("Épocas:", len(info["epochs"]), "GPS eph:", len(info["gps"]), "GLONASS eph:", len(info["glo"]))
    if info["epochs"]:
        week, millis, obs = info["epochs"][0]
        print(f"1a época: semana {week} {millis / 1000:.1f} s, {len(obs)} observações")


def _read_rinex(path: Path):
    from app.services.vrs_advanced.advanced_tps_export import _parse_session
    return _parse_session(path)[2]


def roundtrip(fmt: str, obs: Path, out: Path, navs: list[str]) -> bool:
    report = write_native_from_rinex(obs, out, navs, "roundtrip", fmt)
    info = decode(out.read_bytes())
    source = {}
    from datetime import datetime
    from app.services.vrs_advanced.novatel_export import gps_week_ms
    for epoch in _read_rinex(obs):
        time = datetime.fromisoformat(epoch["epoch_utc"].replace("Z", "+00:00"))
        source[gps_week_ms(time)] = {item["satellite"]: item["observations"] for item in epoch["satellites"]}
    worst_code, bad_phase, arcs = 0.0, 0, {}
    for week, millis, observations in info["epochs"]:
        sats = source[(week, millis)]
        for o in observations:
            sat = ("G" if o["system"] == 0 else "R") + f"{o['prn']:02d}"
            ref = sats[sat]
            code = ref["C1"] if o["band"] == 1 else ref["P2"]
            phase = ref["L1"] if o["band"] == 1 else ref["L2"]
            worst_code = max(worst_code, abs(o["psr"] - code))
            shift = phase - o["phase"]
            if abs(shift - round(shift)) > 0.01:
                bad_phase += 1
            key = (sat, o["band"])
            previous = arcs.get(key)
            if previous is not None and o["lock"] > 0 and previous != round(shift):
                bad_phase += 1
            arcs[key] = round(shift)
    ok = worst_code < 0.01 and bad_phase == 0 and report["epochs"] == len(info["epochs"])
    print(f"Épocas {report['epochs']}, maior erro de código {worst_code:.4f} m, fases ruins {bad_phase}")
    print("RESULTADO:", "OK" if ok else "FALHOU")
    return ok


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "inspect":
        inspect(Path(sys.argv[2]))
    elif len(sys.argv) >= 6 and sys.argv[1] == "roundtrip":
        sys.exit(0 if roundtrip(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]), sys.argv[5:]) else 1)
    else:
        print(__doc__)
        sys.exit(2)
