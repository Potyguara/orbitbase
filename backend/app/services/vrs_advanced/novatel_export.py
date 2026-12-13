"""Arquivo bruto nativo da VRS para receptores CHC (.hcn) e ComNav (.cnb).

Os dois formatos são um cabeçalho de texto seguido de logs binários NovAtel
OEM (sincronismo AA 44 12, cabeçalho de 28 bytes, CRC32), conferidos em
arquivos reais (CHC I50 e ComNav, dezembro de 2026):

* .hcn  "HUACENAV COLLECTED DATA FILE", cabeçalho completado com NUL até 512
  bytes; RANGE (43), GPSEPHEM (7) e GLOEPHEMERIS (723).
* .cnb  "COMPASS COLLECTED DATA FILE"; RANGECMP (140), RAWEPHEM (41, subquadros
  LNAV 1-3 sem paridade) e GLORAWEPHEM (792, strings 1-4 com código de Hamming).

O cabeçalho identifica a origem virtual e inclui os metadados do equipamento escolhido.

O RINEX da VRS não tem C/N0 nem Doppler. O C/N0 vai com um valor nominal
fixo (NOMINAL_CNO) e o Doppler é a taxa da própria fase (diferença entre
épocas), com sinal NovAtel (ADR = -fase).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from math import floor, isfinite, pi, sqrt
from pathlib import Path
import struct

from app.services.rinex_nav_satpos_service import parse_rinex_nav_gps
from app.services.vrs_unified.glonass_nav import parse_glonass_nav
from .advanced_tps_export import _nav_header, _parse_session
from .native_equipment_header import equipment_fields

LIGHT_SPEED = 299792458.0
GPS_L1_HZ, GPS_L2_HZ = 1575.42e6, 1227.60e6
GLO_L1_BASE, GLO_L1_STEP = 1602.0e6, 0.5625e6
GLO_L2_BASE, GLO_L2_STEP = 1246.0e6, 0.4375e6
GPS_ORIGIN = datetime(1980, 1, 6, tzinfo=timezone.utc)
WEEK = 604800
LEAP = 18
MOSCOW = timedelta(hours=3)
GM = 3.986005e14
GPS_EPH_WINDOW = 7200
GLO_EPH_WINDOW = 1800
NOMINAL_CNO = {("G", 1): 45.0, ("G", 2): 40.0, ("R", 1): 45.0, ("R", 2): 40.0}
ADR_MAXVAL = 8388608.0

ID_RANGE, ID_GPSEPHEM, ID_GLOEPHEMERIS = 43, 7, 723
ID_RANGECMP, ID_RAWEPHEM, ID_GLORAWEPHEM = 140, 41, 792

# Campos do cabeçalho de log como cada fabricante grava (amostras reais).
FLAVORS = {
    "hcn": {"msg_type": 0, "port": 0x02, "time_status": 160, "sw": 18, "idle": 40,
            "track": 0x20181C03},
    "cnb": {"msg_type": 2, "port": 0x20, "time_status": 180, "sw": 1, "idle": 175,
            "track": 0x08009C04},
}
# Sinal NovAtel (bits 21-25 do status de rastreio) por sistema e frequência.
SIGNAL = {("G", 1): 0, ("G", 2): 9, ("R", 1): 0, ("R", 2): 5}
SYSTEM = {"G": 0, "R": 1}


# --------------------------------------------------------------------------
# Enquadramento NovAtel

_CRC_TABLE = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ 0xEDB88320 if _c & 1 else _c >> 1
    _CRC_TABLE.append(_c)


def novatel_crc32(data: bytes) -> int:
    """CRC32 NovAtel: polinômio refletido 0xEDB88320, início 0, sem XOR final."""
    crc = 0
    for octet in data:
        crc = _CRC_TABLE[(crc ^ octet) & 0xFF] ^ (crc >> 8)
    return crc


def novatel_frame(msg_id: int, body: bytes, week: int, millis: int, flavor: dict) -> bytes:
    header = struct.pack(
        "<3sBHBBHHBBHIIHH", b"\xaa\x44\x12", 28, msg_id, flavor["msg_type"], flavor["port"],
        len(body), 0, flavor["idle"], flavor["time_status"], week, millis, 0, 0, flavor["sw"],
    )
    frame = header + body
    return frame + struct.pack("<I", novatel_crc32(frame))


def iter_novatel_logs(buffer: bytes):
    """(id, semana, ms, corpo) de cada log com CRC válido."""
    index = 0
    while True:
        index = buffer.find(b"\xaa\x44\x12", index)
        if index < 0 or index + 28 > len(buffer):
            return
        header_len = buffer[index + 3]
        msg_id, _, _, length = struct.unpack_from("<HBBH", buffer, index + 4)
        week, millis = struct.unpack_from("<HI", buffer, index + 14)
        end = index + header_len + length
        if end + 4 <= len(buffer) and struct.unpack_from("<I", buffer, end)[0] == novatel_crc32(buffer[index:end]):
            yield msg_id, week, millis, buffer[index + header_len:end]
            index = end + 4
        else:
            index += 1


# --------------------------------------------------------------------------
# Tempo

def gps_week_ms(time: datetime) -> tuple[int, int]:
    total = round((time - GPS_ORIGIN).total_seconds() * 1000)
    week, millis = divmod(total, WEEK * 1000)
    return int(week), int(millis)


def _gps_nav_week(nav: dict) -> int:
    toc_total = (nav["toc"].replace(tzinfo=timezone.utc) - GPS_ORIGIN).total_seconds()
    week, toc = divmod(toc_total, WEEK)
    week, toe = int(week), float(nav["toe"])
    if toe - toc > WEEK / 2:
        week -= 1
    elif toc - toe > WEEK / 2:
        week += 1
    return week


def _toc_seconds(nav: dict) -> float:
    return (nav["toc"].replace(tzinfo=timezone.utc) - GPS_ORIGIN).total_seconds() % WEEK


# --------------------------------------------------------------------------
# Efemérides GPS

def _load_gps(nav_paths: list[str]) -> dict:
    """{prn: {t_toe_gps_seconds: nav}} só com satélites saudáveis."""
    out = defaultdict(dict)
    for path in dict.fromkeys(nav_paths):
        try:
            navigation = parse_rinex_nav_gps(path)
        except (OSError, ValueError):
            continue
        for sat, entries in navigation.items():
            prn = int(sat[1:])
            for nav in entries:
                if not 1 <= prn <= 32 or nav.get("sv_health") != 0:
                    continue
                try:
                    week = _gps_nav_week(nav)
                    out[prn][week * WEEK + float(nav["toe"])] = {**nav, "week": week}
                except (KeyError, TypeError, ValueError):
                    continue
    return out


def gpsephem_body(prn: int, nav: dict) -> bytes:
    a = nav["sqrt_a"] ** 2
    week = nav["week"]
    tow = nav["transmission_time"] if nav.get("transmission_time") is not None else nav["toe"]
    accuracy = nav.get("sv_accuracy") or 2.0
    return struct.pack(
        "<IdIIIII" + "d" * 16 + "I" + "d" * 5 + "Idd",
        prn, float(tow) % WEEK, int(nav["sv_health"]), int(nav["iode"]) & 0xFF, int(nav["iode"]) & 0xFF,
        week, week, float(nav["toe"]), a, nav["delta_n"], nav["m0"], nav["ecc"], nav["w"],
        nav["cuc"], nav["cus"], nav["crc"], nav["crs"], nav["cic"], nav["cis"],
        nav["i0"], nav["idot"], nav["omega0"], nav["omega_dot"],
        int(nav["iodc"]), _toc_seconds(nav), nav["tgd"], nav["af0"], nav["af1"], nav["af2"],
        1, sqrt(GM / a ** 3) + nav["delta_n"], float(accuracy) ** 2,
    )


class _Bits:
    """Escritor de bits MSB primeiro."""

    def __init__(self):
        self.value, self.size = 0, 0

    def put(self, value: int, width: int) -> None:
        self.value = (self.value << width) | (int(value) & ((1 << width) - 1))
        self.size += width

    def bytes(self) -> bytes:
        return self.value.to_bytes((self.size + 7) // 8, "big")


def _scaled(value: float, scale: float, width: int, signed: bool = True) -> int:
    number = round(value / scale)
    limit = 1 << (width - 1 if signed else width)
    if (signed and not -limit <= number < limit) or (not signed and not 0 <= number < limit):
        raise ValueError(f"valor fora do campo ({value} / {scale}, {width} bits)")
    return number


def _tlm_how(bits: _Bits, tow_count: int, subframe: int) -> None:
    bits.put(0x8B, 8)
    bits.put(0, 16)                     # mensagem TLM, integridade, reservado
    bits.put(tow_count, 17)
    bits.put(0, 1)                      # alerta
    bits.put(1, 1)                      # anti-spoofing
    bits.put(subframe, 3)
    bits.put(0, 2)


def _semicircles(angle: float) -> float:
    """Ângulo (rad) em semicírculos no intervalo [-1, 1)."""
    return (angle / pi + 1.0) % 2.0 - 1.0


def gps_subframes(nav: dict) -> bytes:
    """Subquadros LNAV 1, 2 e 3 (10 palavras de 24 bits, sem paridade)."""
    sc = pi  # campos angulares em semicírculos
    tow = int(nav["transmission_time"] if nav.get("transmission_time") is not None else nav["toe"])
    tow_count = (tow % WEEK) // 6
    iodc, iode = int(nav["iodc"]), int(nav["iode"]) & 0xFF
    accuracy = nav.get("sv_accuracy")
    ura_bounds = (2.4, 3.4, 4.85, 6.85, 9.65, 13.65, 24, 48, 96, 192, 384, 768, 1536, 3072, 6144)
    ura = next((i for i, limit in enumerate(ura_bounds) if accuracy and 0 < accuracy <= limit), 15)

    s1 = _Bits()
    _tlm_how(s1, tow_count + 1, 1)
    s1.put(nav["week"] % 1024, 10)
    s1.put(int(nav.get("codes_l2") or 1), 2)
    s1.put(ura, 4)
    s1.put(int(nav["sv_health"]), 6)
    s1.put(iodc >> 8, 2)
    s1.put(int(nav.get("l2_p_flag") or 0), 1)
    s1.put(0, 23 + 24 + 24 + 16)
    s1.put(_scaled(nav["tgd"], 2 ** -31, 8), 8)
    s1.put(iodc & 0xFF, 8)
    s1.put(_scaled(_toc_seconds(nav), 16, 16, signed=False), 16)
    s1.put(_scaled(nav["af2"], 2 ** -55, 8), 8)
    s1.put(_scaled(nav["af1"], 2 ** -43, 16), 16)
    s1.put(_scaled(nav["af0"], 2 ** -31, 22), 22)
    s1.put(0, 2)

    s2 = _Bits()
    _tlm_how(s2, tow_count + 2, 2)
    s2.put(iode, 8)
    s2.put(_scaled(nav["crs"], 2 ** -5, 16), 16)
    s2.put(_scaled(nav["delta_n"] / sc, 2 ** -43, 16), 16)
    s2.put(_scaled(_semicircles(nav["m0"]), 2 ** -31, 32), 32)
    s2.put(_scaled(nav["cuc"], 2 ** -29, 16), 16)
    s2.put(_scaled(nav["ecc"], 2 ** -33, 32, signed=False), 32)
    s2.put(_scaled(nav["cus"], 2 ** -29, 16), 16)
    s2.put(_scaled(nav["sqrt_a"], 2 ** -19, 32, signed=False), 32)
    s2.put(_scaled(float(nav["toe"]), 16, 16, signed=False), 16)
    s2.put(int((nav.get("fit_interval") or 4) > 4), 1)
    s2.put(0, 5 + 2)

    s3 = _Bits()
    _tlm_how(s3, tow_count + 3, 3)
    s3.put(_scaled(nav["cic"], 2 ** -29, 16), 16)
    s3.put(_scaled(_semicircles(nav["omega0"]), 2 ** -31, 32), 32)
    s3.put(_scaled(nav["cis"], 2 ** -29, 16), 16)
    s3.put(_scaled(nav["i0"] / sc, 2 ** -31, 32), 32)
    s3.put(_scaled(nav["crc"], 2 ** -5, 16), 16)
    s3.put(_scaled(_semicircles(nav["w"]), 2 ** -31, 32), 32)
    s3.put(_scaled(nav["omega_dot"] / sc, 2 ** -43, 24), 24)
    s3.put(iode, 8)
    s3.put(_scaled(nav["idot"] / sc, 2 ** -43, 14), 14)
    s3.put(0, 2)
    return s1.bytes() + s2.bytes() + s3.bytes()


def rawephem_body(prn: int, nav: dict) -> bytes:
    return struct.pack("<III", prn, nav["week"], int(nav["toe"])) + gps_subframes(nav)


# --------------------------------------------------------------------------
# Efemérides GLONASS

def _load_glonass(nav_paths: list[str]) -> dict:
    """{slot: {toc_utc: rec}} (toc em UTC sem fuso, como o parse_glonass_nav)."""
    out = defaultdict(dict)
    for path in dict.fromkeys(nav_paths):
        try:
            version, kind, system = _nav_header(path)
        except OSError:
            continue
        if not ((version < 3 and kind == "G") or (version >= 3 and kind == "N" and system in "RM")):
            continue
        try:
            parsed = parse_glonass_nav(path)
        except (OSError, ValueError):
            continue
        for sat, recs in parsed.items():
            slot = int(sat[1:])
            for rec in recs:
                if rec.get("channel") is None or rec.get("health") or not 1 <= slot <= 24:
                    continue
                out[slot][rec["toc"]] = rec
    return out


def _glonass_times(rec: dict) -> dict:
    toc_msk = rec["toc"] + MOSCOW
    tb = int(round((toc_msk - toc_msk.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds()))
    leap_start = date(toc_msk.year - toc_msk.year % 4, 1, 1)
    tk = (tb - 900) % 86400
    gps_time = rec["toc"].replace(tzinfo=timezone.utc) + timedelta(seconds=LEAP)
    week, millis = gps_week_ms(gps_time)
    return {
        "tb": tb, "tk": tk, "nt": (toc_msk.date() - leap_start).days + 1,
        "n4": (toc_msk.year - 1996) // 4 + 1, "week": week, "millis": millis,
    }


def gloephemeris_body(slot: int, rec: dict) -> bytes:
    t = _glonass_times(rec)
    return struct.pack(
        "<HHBBHIIHBBII" + "d" * 12 + "IIIII",
        slot + 37, int(rec["channel"]) + 7, 1, 0, t["week"], t["millis"], 10800 - LEAP, t["nt"], 0, 0,
        t["tb"] // 900, int(rec.get("health") or 0), *rec["pos"], *rec["vel"], *rec["acc"],
        rec["tau_n"], 0.0, rec["gamma_n"], t["tk"], 2, 4, 0, 13,
    )


def _sign_magnitude(value: float, scale: float, width: int) -> int:
    magnitude = round(abs(value) / scale)
    if magnitude >= 1 << (width - 1):
        raise ValueError(f"valor fora do campo GLONASS ({value})")
    return (1 << (width - 1)) | magnitude if value < 0 and magnitude else magnitude


# Posições de Hamming dos 77 bits de dados (bits 9..85 da string), na ordem.
_HAMMING_POS = [p for p in range(3, 200) if p & (p - 1)][:77]


def glonass_hamming(word: int) -> int:
    """Bits KX (1..8) de uma string GLONASS de 85 bits (bit k em 1 << (k-1))."""
    data = [(word >> (k - 1)) & 1 for k in range(9, 86)]
    check = 0
    for j in range(7):
        bit = 0
        for position, value in zip(_HAMMING_POS, data):
            if position >> j & 1:
                bit ^= value
        check |= bit << j
    total = sum(data) + bin(check).count("1")
    return check | (total & 1) << 7


def _glo_string(fields: list[tuple[int, int]]) -> bytes:
    """Monta bits 84..9 da string, acrescenta KX e devolve 11 bytes (3 bits de enchimento + bit ocioso)."""
    word = 0
    width = 0
    for value, size in fields:
        word = (word << size) | (int(value) & ((1 << size) - 1))
        width += size
    if width != 76:
        raise AssertionError(width)
    word <<= 8
    word |= glonass_hamming(word)
    return word.to_bytes(11, "big")


def glonass_strings(slot: int, rec: dict) -> list[bytes]:
    t = _glonass_times(rec)
    km = [v / 1000.0 for v in rec["pos"]]
    kms = [v / 1000.0 for v in rec["vel"]]
    kms2 = [v / 1000.0 for v in rec["acc"]]
    hours, rest = divmod(t["tk"], 3600)
    minutes, seconds = divmod(rest, 60)

    def axis(i):
        return [
            (_sign_magnitude(kms[i], 2 ** -20, 24), 24),
            (_sign_magnitude(kms2[i], 2 ** -30, 5), 5),
            (_sign_magnitude(km[i], 2 ** -11, 27), 27),
        ]

    health = 4 if rec.get("health") else 0
    return [
        _glo_string([(1, 4), (0, 2), (0, 2), (hours, 5), (minutes, 6), (seconds // 30, 1)] + axis(0)),
        _glo_string([(2, 4), (health, 3), (1, 1), (t["tb"] // 900, 7), (0, 5)] + axis(1)),
        _glo_string([(3, 4), (1, 1), (_sign_magnitude(rec["gamma_n"], 2 ** -40, 11), 11), (0, 1),
                     (3, 2), (0, 1)] + axis(2)),
        _glo_string([(4, 4), (_sign_magnitude(rec["tau_n"], 2 ** -30, 22), 22), (0, 5), (0, 5), (0, 14),
                     (1, 1), (2, 4), (0, 3), (t["nt"], 11), (slot, 5), (1, 2)]),
    ]


def glorawephem_body(slot: int, rec: dict) -> bytes:
    t = _glonass_times(rec)
    strings = glonass_strings(slot, rec)
    head = struct.pack("<HHIIII", slot + 37, int(rec["channel"]) + 7, 0, t["week"], t["millis"], len(strings))
    return head + b"".join(s + b"\x00" for s in strings)


# --------------------------------------------------------------------------
# Observações

def _status(flavor: dict, system: str, band: int, channel: int) -> int:
    return flavor["track"] | (channel & 31) << 5 | SYSTEM[system] << 16 | SIGNAL[(system, band)] << 21


def _psr_std_index(value: float) -> int:
    table = (0.050, 0.075, 0.113, 0.169, 0.253, 0.380, 0.570, 0.854, 1.281, 2.375, 4.750, 9.500, 19.000, 38.000, 76.000, 152.000)
    return next((i for i, limit in enumerate(table) if value <= limit), 15)


def range_record(obs: dict, flavor: dict) -> bytes:
    """44 bytes: PRN, freq. GLONASS+7, psr, σpsr, ADR (= -fase), σADR, Doppler, C/N0, travamento, status."""
    return struct.pack(
        "<HHdfdffffI", obs["prn"], obs["glofreq"], obs["psr"], 0.1, -obs["phase"], 0.005,
        obs["doppler"], obs["cno"], obs["lock"], _status(flavor, obs["system"], obs["band"], obs["channel"]),
    )


def rangecmp_record(obs: dict, flavor: dict) -> bytes:
    status = _status(flavor, obs["system"], obs["band"], obs["channel"])
    doppler = round(obs["doppler"] * 256) & 0xFFFFFFF
    psr = round(obs["psr"] * 128)
    if not 0 <= psr < 1 << 36:
        raise ValueError("pseudodistância fora do campo RANGECMP")
    adr = -obs["phase"]
    adr_field = round(adr * 256)
    adr_field = ((adr_field + (1 << 31)) % (1 << 32)) - (1 << 31)
    lock = min(int(obs["lock"] * 32), 0x1FFFFF)
    cno = max(0, min(31, round(obs["cno"] - 20)))
    word_4_7 = doppler | (psr & 0xF) << 28
    return struct.pack(
        "<IIIiBBIH", status, word_4_7, psr >> 4, adr_field, _psr_std_index(0.1) | 1 << 4,
        obs["prn"], lock | cno << 21, 0,
    )


def decode_rangecmp_adr(psr: float, adr_field: int, wavelength: float) -> float:
    """Fase (ciclos, sinal RINEX) reconstruída como o RTKLIB faz."""
    adr = adr_field / 256.0
    rolls = (psr / wavelength + adr) / ADR_MAXVAL
    return -adr + ADR_MAXVAL * floor(rolls + (-0.5 if rolls <= 0 else 0.5))


def _collect(epochs: list, gps_nav: dict, glo_nav: dict, stats: dict) -> list:
    """Linhas por época: [(tempo, [obs], [(sat, chave_efeméride)])]."""
    rows_by_epoch = []
    previous_time = None
    for epoch in epochs:
        time = datetime.fromisoformat(epoch["epoch_utc"].replace("Z", "+00:00"))
        if previous_time is not None and time <= previous_time:
            raise ValueError("As épocas da VRS precisam ser crescentes.")
        gps_seconds = (time - GPS_ORIGIN).total_seconds()
        time_utc = time.replace(tzinfo=None) - timedelta(seconds=LEAP)
        sats, needs = [], []
        for item in epoch["satellites"]:
            sat = item["satellite"]
            system, number = sat[:1], int(sat[1:])
            if system not in "GR":
                continue
            obs = item["observations"]
            code1, code2 = obs.get("C1"), obs.get("P2")
            phase1, phase2 = obs.get("L1"), obs.get("L2")
            if not all(v is not None and isfinite(v) and v != 0 for v in (code1, code2, phase1, phase2)):
                continue
            if system == "G":
                candidates = gps_nav.get(number)
                key = min(candidates, key=lambda v: abs(gps_seconds - v)) if candidates else None
                if key is None or abs(gps_seconds - key) > GPS_EPH_WINDOW:
                    stats["dropped_no_nav"].add(sat)
                    continue
                f1, f2, channel = GPS_L1_HZ, GPS_L2_HZ, None
            else:
                candidates = glo_nav.get(number)
                key = min(candidates, key=lambda v: abs((time_utc - v).total_seconds())) if candidates else None
                if key is None or abs((time_utc - key).total_seconds()) > GLO_EPH_WINDOW:
                    stats["dropped_no_nav"].add(sat)
                    continue
                channel = int(candidates[key]["channel"])
                f1 = GLO_L1_BASE + channel * GLO_L1_STEP
                f2 = GLO_L2_BASE + channel * GLO_L2_STEP
            needs.append((sat, key))
            sats.append((sat, system, number, channel, f1, f2, code1, code2, phase1, phase2))
        if sum(1 for s in sats if s[1] == "G") < 4 and len(sats) < 5:
            stats["skipped_epochs"] += 1
            continue
        sats.sort(key=lambda s: (s[1] != "G", s[2]))
        rows_by_epoch.append((time, sats, needs))
        previous_time = time
    return rows_by_epoch


def _observations(rows_by_epoch: list) -> list:
    """Converte em observações NovAtel: fase deslocada por arco, Doppler e tempo de travamento."""
    phase_shift, arc_start, last_seen, last_phase = {}, {}, {}, {}
    out = []
    previous_time = None
    for time, sats, needs in rows_by_epoch:
        epoch_obs = []
        current = set()
        for index, (sat, system, number, channel, f1, f2, code1, code2, phase1, phase2) in enumerate(sats):
            current.add(sat)
            continuous = previous_time is not None and last_seen.get(sat) == previous_time
            if not continuous:
                phase_shift[sat] = (round(phase1 - code1 * f1 / LIGHT_SPEED), round(phase2 - code1 * f2 / LIGHT_SPEED))
                arc_start[sat] = time
            shift1, shift2 = phase_shift[sat]
            lock = (time - arc_start[sat]).total_seconds()
            for band, code, phase, shift in ((1, code1, phase1, shift1), (2, code2, phase2, shift2)):
                value = phase - shift
                previous = last_phase.get((sat, band)) if continuous else None
                dt = (time - previous_time).total_seconds() if previous is not None else 0
                doppler = -(value - previous) / dt if dt else None
                epoch_obs.append({
                    "sat": sat, "system": system, "band": band,
                    "prn": number if system == "G" else number + 37,
                    "glofreq": 0 if system == "G" else channel + 7,
                    "channel": index + 1, "psr": code, "phase": value, "doppler": doppler,
                    "cno": NOMINAL_CNO[(system, band)], "lock": lock,
                })
                last_phase[(sat, band)] = value
            last_seen[sat] = time
        out.append([time, epoch_obs, needs])
        previous_time = time
    # Primeira época de cada arco: Doppler da época seguinte.
    following = {}
    for _, epoch_obs, _ in reversed(out):
        for obs in epoch_obs:
            key = (obs["sat"], obs["band"])
            if obs["doppler"] is None:
                obs["doppler"] = following.get(key, 0.0)
            following[key] = obs["doppler"]
        current_keys = {(o["sat"], o["band"]) for o in epoch_obs}
        for key in list(following):
            if key not in current_keys:
                del following[key]
    return out


# --------------------------------------------------------------------------
# Cabeçalhos de texto

def _ascii(text: str) -> str:
    return "".join(c for c in str(text or "") if 32 <= ord(c) < 127).strip()


def vrs_receiver_id(receiver_key: str) -> str:
    return "VRS" + sha256(receiver_key.encode()).hexdigest()[:8].upper()


def _header_fields(rinex_header: dict, equipment: dict | None) -> dict:
    fields = equipment_fields(rinex_header, equipment)
    antenna = fields["antenna"]
    parts = antenna.rsplit(None, 1)
    radomes = {"NONE", "SCIS", "SCIT", "TZGD", "LEIT", "LEIS", "TCWD", "DOME", "UNAV"}
    antenna_model = parts[0] if len(parts) == 2 and parts[1].upper() in radomes else antenna
    return {
        **fields,
        "model": fields["model"] or "VRS",
        "version": fields["firmware"] or "1.0",
        "antenna": antenna or "VIRTUAL",
        "antenna_model": antenna_model or "VIRTUAL",
        "marker": rinex_header.get("MARKER NAME", "").strip() or "BASE",
        "observer": rinex_header.get("OBSERVER / AGENCY", "")[:20].strip(),
        "agency": rinex_header.get("OBSERVER / AGENCY", "")[20:60].strip(),
    }


def _text_bytes(lines: list[str]) -> bytes:
    return "".join(_ascii(line) + "\r\n" for line in lines).encode("ascii")


def hcn_text_header(
    rinex_header: dict, receiver_id: str, first: datetime, interval: float, equipment: dict | None = None,
) -> bytes:
    f = _header_fields(rinex_header, equipment)
    required = [
        "HUACENAV COLLECTED DATA FILE", "ver 1.00", f"ReceiverID:{receiver_id}",
        f"Date:{first:%Y/%m/%d}", f"Model:{f['model']}", "AntHigh:0.0000",
        f"AntType:{f['antenna_model']}", "MeasuredTo:1", "X:", "Y:", "Z:",
        f"MARKER NAME:{f['marker']}",
        f"REC #:{f['serial']}", f"REC TYPE:{f['model']}", f"REC VERS:{f['version']}",
        f"ANT #:{f['antenna_serial']}", f"ANT TYPE:{f['antenna']}", f"INTERVAL:{interval:.6f}",
        f"TIME OF FIRST OBS:{first:%Y/%m/%d/%H/%M}/{first.second + first.microsecond / 1e6:.4f}",
        "LEAP SECONDS:0", "COMMENT:VIRTUAL REFERENCE STATION - OrbitBase",
    ]
    optional = [
        f"MARKER NUMBER:{f['marker']}", f"OBSERVER:{f['observer'] or 'ORBITBASE VRS'}",
        f"AGENCY:{f['agency'] or 'ORBITBASE'}",
    ]
    while optional and len(_text_bytes(required + optional)) > 512:
        optional.pop()
    if len(_text_bytes(required)) > 512:
        required.remove(f"REC TYPE:{f['model']}")  # Model already carries the full value.
    if len(_text_bytes(required)) > 512:
        required.remove(f"ANT TYPE:{f['antenna']}")
        required[6] = f"AntType:{f['antenna']}"
    if len(_text_bytes(required)) > 512:
        # Shorten only descriptive fields; the serials and equipment models
        # take priority within the fixed 512-byte header.
        required[11] = "MARKER NAME:" + _ascii(f["marker"])[:20]
    for field in ("X:", "Y:", "Z:", "MARKER NAME:", "TIME OF FIRST OBS:"):
        if len(_text_bytes(required)) <= 512:
            break
        required = [line for line in required if not line.startswith(field)]
    text = _text_bytes(required[:12] + optional + required[12:])
    if len(text) > 512:
        raise ValueError("Cabeçalho .hcn maior que 512 bytes.")
    return text.ljust(512, b"\x00")


def cnb_text_header(
    rinex_header: dict, receiver_id: str, first: datetime, equipment: dict | None = None,
) -> bytes:
    f = _header_fields(rinex_header, equipment)
    lines = [
        "COMPASS COLLECTED DATA FILE", "ver 55.0", f"ReceiverID:{receiver_id}",
        f"Date:{first:%Y/%m/%d}", f"MarkerName:{f['marker']}", f"AntType:{f['antenna_model']}",
        "AntHigh:0.000000", f"Model:{f['model']}", f"REC #:{f['serial']}",
        f"REC VERS:{f['version']}", f"ANT #:{f['antenna_serial']}", f"ANT TYPE:{f['antenna']}",
        "COMMENT:VIRTUAL REFERENCE STATION - OrbitBase",
    ]
    return _text_bytes(lines) + b"\x00" * 22


# --------------------------------------------------------------------------
# Escrita

NATIVE_FORMATS = ("hcn", "cnb")


def write_native_from_rinex(
    rinex_path: Path, output_path: Path, nav_paths: list[str], receiver_key: str, fmt: str,
    *, equipment: dict | None = None,
) -> dict:
    if fmt not in NATIVE_FORMATS:
        raise ValueError(f"Formato nativo desconhecido: {fmt}")
    flavor = FLAVORS[fmt]
    _xyz, rinex_header, epochs = _parse_session(rinex_path)
    gps_nav = _load_gps(nav_paths)
    glo_nav = _load_glonass(nav_paths)
    if not gps_nav:
        raise ValueError("O arquivo nativo precisa de um NAV GPS de radiodifusão utilizável.")

    stats = {"skipped_epochs": 0, "dropped_no_nav": set()}
    epochs_out = _observations(_collect(epochs, gps_nav, glo_nav, stats))
    if len(epochs_out) < 2:
        raise ValueError("A VRS precisa de pelo menos duas épocas com 4 ou mais GPS com C1, P2, L1, L2 e efeméride.")

    fields = equipment_fields(rinex_header, equipment)
    receiver_id = fields["receiver_id"] or fields["serial"] or vrs_receiver_id(receiver_key)
    first = epochs_out[0][0]
    interval = (epochs_out[1][0] - first).total_seconds()
    emitted = {}
    glonass_obs = 0
    with output_path.open("wb") as handle:
        if fmt == "hcn":
            handle.write(hcn_text_header(rinex_header, receiver_id, first, interval, equipment))
        else:
            handle.write(cnb_text_header(rinex_header, receiver_id, first, equipment))
        for time, epoch_obs, needs in epochs_out:
            week, millis = gps_week_ms(time)
            for sat, key in needs:
                if emitted.get(sat) == key:
                    continue
                emitted[sat] = key
                number = int(sat[1:])
                if sat[0] == "G":
                    nav = gps_nav[number][key]
                    if fmt == "hcn":
                        handle.write(novatel_frame(ID_GPSEPHEM, gpsephem_body(number, nav), week, millis, flavor))
                    else:
                        handle.write(novatel_frame(ID_RAWEPHEM, rawephem_body(number, nav), week, millis, flavor))
                else:
                    rec = glo_nav[number][key]
                    if fmt == "hcn":
                        handle.write(novatel_frame(ID_GLOEPHEMERIS, gloephemeris_body(number, rec), week, millis, flavor))
                    else:
                        handle.write(novatel_frame(ID_GLORAWEPHEM, glorawephem_body(number, rec), week, millis, flavor))
            if fmt == "hcn":
                body = struct.pack("<I", len(epoch_obs)) + b"".join(range_record(o, flavor) for o in epoch_obs)
                handle.write(novatel_frame(ID_RANGE, body, week, millis, flavor))
            else:
                body = struct.pack("<I", len(epoch_obs)) + b"".join(rangecmp_record(o, flavor) for o in epoch_obs)
                handle.write(novatel_frame(ID_RANGECMP, body, week, millis, flavor))
            glonass_obs += sum(1 for o in epoch_obs if o["system"] == "R" and o["band"] == 1)
    return {
        "format": fmt,
        "receiver_id": receiver_id,
        "epochs": len(epochs_out),
        "skipped_epochs": stats["skipped_epochs"],
        "satellites_without_nav": sorted(stats["dropped_no_nav"]),
        "glonass_observations": glonass_obs,
    }
