from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from math import isfinite, pi
from pathlib import Path
import struct

from app.services.rinex_nav_satpos_service import parse_rinex_nav_gps
from app.services.vrs_unified.glonass_nav import parse_glonass_nav
from .advanced_rinex_observation_reader_service import extract_rinex_observations_for_window
from .native_equipment_header import equipment_fields

LIGHT_SPEED = 299792458.0
GPS_L1_HZ = 1575.42e6
GPS_L2_HZ = 1227.60e6
GPS_ORIGIN = datetime(1980, 1, 6, tzinfo=timezone.utc)
GPS_WEEK_SECONDS = 604800
GLO_L1_BASE, GLO_L1_STEP = 1602.0e6, 0.5625e6
GLO_L2_BASE, GLO_L2_STEP = 1246.0e6, 0.4375e6
GPS_UTC_LEAP_SECONDS = 18
MOSCOW_OFFSET = timedelta(hours=3)
GLONASS_EPHEMERIS_WINDOW = 1800


def _checksum(data: bytes) -> int:
    value = 0
    for octet in data:
        value = (((value << 2) | (value >> 6)) & 255) ^ octet
    return ((value << 2) | (value >> 6)) & 255


def _binary_message(identifier: bytes, data: bytes) -> bytes:
    frame = identifier + f"{len(data) + 1:03X}".encode("ascii") + data
    return frame + bytes([_checksum(frame)])


def _parameter(text: bytes) -> bytes:
    body = text + b"@"
    frame = b"PM" + f"{len(body) + 2:03X}".encode("ascii") + body
    return frame + f"{_checksum(frame):02X}".encode("ascii")


def _array(identifier: bytes, kind: str, values: list) -> bytes:
    return _binary_message(identifier, struct.pack(f"<{len(values)}{kind}", *values))


def _parse_session(path: Path) -> tuple[tuple, dict, list]:
    header = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            label = line[60:80].strip()
            if label == "END OF HEADER":
                break
            header[label] = line[:60]

    first = header.get("TIME OF FIRST OBS", "").split()
    last = header.get("TIME OF LAST OBS", "").split()
    if len(first) != 7 or len(last) != 7 or first[-1] != "GPS" or last[-1] != "GPS":
        raise ValueError("O RINEX precisa informar o intervalo no sistema de tempo GPS.")

    def timestamp(parts: list[str]) -> datetime:
        return datetime.fromisoformat(
            f"{parts[0]}-{int(parts[1]):02d}-{int(parts[2]):02d}T"
            f"{int(parts[3]):02d}:{int(parts[4]):02d}:{float(parts[5]):09.6f}+00:00"
        )

    xyz = tuple(map(float, header["APPROX POSITION XYZ"].split()))
    if len(xyz) != 3 or not all(map(isfinite, xyz)) or not any(xyz):
        raise ValueError("A VRS precisa ter coordenada cartesiana válida no RINEX.")

    # The RINEX writer labels its calendar fields GPS. The reader attaches a
    # UTC tzinfo to those fields without converting them. Preserve the fields.
    data = extract_rinex_observations_for_window(path, timestamp(first), timestamp(last))
    return xyz, header, data["epochs"]


def _encode_ephemeris(prn: int, nav: dict) -> tuple[float, bytes]:
    toc_total = (nav["toc"].replace(tzinfo=timezone.utc) - GPS_ORIGIN).total_seconds()
    week, toc = divmod(toc_total, GPS_WEEK_SECONDS)
    week = int(week)
    toe = int(nav["toe"])
    if toe - toc > GPS_WEEK_SECONDS / 2:
        week -= 1
    elif toc - toe > GPS_WEEK_SECONDS / 2:
        week += 1
    accuracy = nav["sv_accuracy"]
    ura_bounds = (2.4, 3.4, 4.85, 6.85, 9.65, 13.65, 24, 48, 96, 192, 384, 768, 1536, 3072, 6144)
    ura = next((i for i, limit in enumerate(ura_bounds)
                if accuracy is not None and 0 < accuracy <= limit), 15)
    flags = (int(nav["codes_l2"] or 0) & 3) << 2
    flags |= (int(nav["l2_p_flag"] or 0) & 1) << 1
    flags |= int((nav["fit_interval"] or 4) > 4)
    tow = int(nav["transmission_time"] if nav["transmission_time"] is not None else toc)
    body = struct.pack(
        "<BIBhibBh4fih6d9f",
        prn, tow % GPS_WEEK_SECONDS, flags, int(nav["iodc"]), int(toc), ura,
        int(nav["sv_health"]), week, nav["tgd"], nav["af2"], nav["af1"], nav["af0"],
        toe, int(nav["iode"]), nav["sqrt_a"], nav["ecc"], nav["m0"] / pi,
        nav["omega0"] / pi, nav["i0"] / pi, nav["w"] / pi,
        nav["delta_n"] / pi, nav["omega_dot"] / pi, nav["idot"] / pi, nav["crc"],
        nav["crs"], nav["cuc"], nav["cus"], nav["cic"], nav["cis"],
    )
    return week * GPS_WEEK_SECONDS + toe, _binary_message(b"GE", body)


def _load_navigation(nav_paths: list[str]) -> dict:
    records = defaultdict(dict)
    for path in dict.fromkeys(nav_paths):
        try:
            navigation = parse_rinex_nav_gps(path)
        except (OSError, ValueError):
            continue
        for satellite, entries in navigation.items():
            prn = int(satellite[1:])
            for entry in entries:
                if not 1 <= prn <= 37 or entry.get("sv_health") != 0:
                    continue
                try:
                    toe, frame = _encode_ephemeris(prn, entry)
                except (KeyError, ValueError, TypeError, OverflowError, struct.error):
                    continue
                records[prn][toe] = frame
    return records


# Placa e prefixo do serial como os próprios receptores gravam no .tps
# (conferido em logs reais HiPer e HiPer SR). Outros modelos usam o HiPer SR.
TOPCON_MODELS = {
    "HIPER_SR": ("B110_5", "HiPer SR "),
    "HIPER": ("HGGDT_7", ""),
}
DEFAULT_MODEL = "HIPER_SR"
DEFAULT_FIRMWARE = "4.8 HSR"


def _ascii(text: str) -> bytes:
    return "".join(c for c in text if 32 <= ord(c) < 127 and c not in '"{}').strip().encode("ascii")


def _receiver_header(rinex_header: dict, receiver_key: str, equipment: dict | None = None) -> list[bytes]:
    fields = equipment_fields(rinex_header, equipment)
    words = fields["model"].upper().replace("-", "_").split()
    while words and words[0] in {"TOPCON", "TPS", "JPS", "JAVAD"}:
        words.pop(0)
    model = "".join(c for c in "_".join(words) if c.isascii() and (c.isalnum() or c == "_"))
    model = model or DEFAULT_MODEL
    board, sn_prefix = TOPCON_MODELS.get(model, ("", ""))
    virtual_id = ("VRS" + sha256(receiver_key.encode()).hexdigest()[:8].upper()).encode("ascii")
    physical_id = _ascii(fields["receiver_id"])
    identifier = physical_id if len(physical_id) == 11 and physical_id.isalnum() else virtual_id
    firmware = fields["firmware"]
    if not firmware or firmware.upper().startswith("ORBITBASE") or (not fields["model"] and firmware == "1.0"):
        firmware = DEFAULT_FIRMWARE
    serial = _ascii(fields["serial"])
    if serial and sn_prefix and not serial.lower().startswith(sn_prefix.lower().encode("ascii")):
        serial = sn_prefix.encode("ascii") + serial
    if not serial:
        serial = sn_prefix.encode("ascii") + virtual_id

    header = [
        b"JP055RLOGF" + f" JPS {model[:44]} Receiver Log File".encode("ascii").ljust(80),
        b"MF009JP010008F",
        _parameter(b'rcv/ver/main="' + _ascii(firmware) + b'",'),
        _parameter(b'rcv/id="' + identifier + b'",'),
    ]
    if board:
        header.append(_parameter(b'rcv/ver/board="' + board.encode("ascii") + b'",'))
    header.extend([
        _parameter(b'rcv/sn="' + serial + b'",'),
        _parameter(b"/cur/stream={0,/cur/file/a}"),
        _parameter(b'/par={note={{"VIRTUAL REFERENCE STATION - OrbitBase","","","","","","",""},{y,y,y,y,y,y,y,y}}}'),
    ])
    antenna = _ascii(fields["antenna"])
    if antenna:
        header.append(_parameter(b'/par/ref/ant/id="' + antenna + b'"'))
    antenna_serial = _ascii(fields["antenna_serial"])
    if antenna_serial:
        header.append(_parameter(b'/par/ref/ant/sernum="' + antenna_serial + b'"'))
    return header


def _nav_header(path: str) -> tuple[float, str, str]:
    """(versão, tipo, sistema) da linha RINEX VERSION / TYPE."""
    from app.services.rinex_nav_satpos_service import open_navigation_text
    first = open_navigation_text(path).split("\n", 1)[0]
    try:
        version = float(first[:9])
    except ValueError:
        version = 0.0
    return version, first[20:21].upper(), first[40:41].upper()


def _encode_glonass_ephemeris(slot: int, rec: dict) -> tuple[datetime, bytes]:
    toc_msk = rec["toc"] + MOSCOW_OFFSET
    tb = (toc_msk - toc_msk.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds()
    leap_start = date(toc_msk.year - toc_msk.year % 4, 1, 1)
    day_number = (toc_msk.date() - leap_start).days + 1
    pos = [v / 1000.0 for v in rec["pos"]]
    vel = [v / 1000.0 for v in rec["vel"]]
    acc = [v / 1000.0 for v in rec["acc"]]
    body = struct.pack(
        "<BbhiiBBB3d3f3fdff",
        slot, int(rec["channel"]), day_number, int(tb), int(tb),
        1 if rec.get("health") else 0, 0, 0,
        *pos, *vel, *acc, 0.0, rec["tau_n"], rec["gamma_n"],
    )
    return rec["toc"], _binary_message(b"NE", body)


def _load_glonass(nav_paths: list[str]) -> tuple[dict, dict]:
    """({slot: {toc_utc: frame}}, {slot: canal de frequência})."""
    records, channels = defaultdict(dict), {}
    for path in dict.fromkeys(nav_paths):
        try:
            version, kind, system = _nav_header(path)
        except OSError:
            continue
        is_glonass = (version < 3 and kind == "G") or (version >= 3 and kind == "N" and system in "RM")
        if not is_glonass:
            continue
        try:
            parsed = parse_glonass_nav(path)
        except (OSError, ValueError):
            continue
        for sat, recs in parsed.items():
            slot = int(sat[1:])
            for rec in recs:
                if rec.get("channel") is None or rec.get("health") or not 1 <= slot <= 32:
                    continue
                try:
                    toc, frame = _encode_glonass_ephemeris(slot, rec)
                except (KeyError, ValueError, TypeError, OverflowError, struct.error):
                    continue
                records[slot][toc] = frame
                channels[slot] = int(rec["channel"])
    return records, channels


def write_advanced_tps_from_rinex(
    rinex_path: Path, output_path: Path, nav_paths: list[str], receiver_key: str,
    *, equipment: dict | None = None,
) -> dict:
    xyz, rinex_header, epochs = _parse_session(rinex_path)
    nav = _load_navigation(nav_paths)
    glo_nav, glo_channels = _load_glonass(nav_paths)
    if not nav:
        raise ValueError("A exportação TPS precisa de um NAV GPS de radiodifusão utilizável, mesmo se a VRS usou SP3 ou CLK.")

    header = _receiver_header(rinex_header, receiver_key, equipment)
    antenna = _ascii(equipment_fields(rinex_header, equipment)["antenna"])[:20]
    tracking = Counter()
    previous_prns = set()
    previous_time = None
    previous_date = None
    emitted_nav = {}
    # Deslocamento inteiro de ciclos por arco contínuo (L1, L2). O TPS guarda a
    # fase relativa ao código em float32; com a ambiguidade arbitrária do
    # RINEX esse valor pode ficar grande e perder ciclos. Um inteiro constante
    # por arco é absorvido pela ambiguidade e não muda a solução.
    phase_shift = {}
    stats = {"epochs": 0, "skipped_epochs": 0, "dropped_no_nav": Counter(), "partial_p1": 0, "partial_c2": 0, "glonass": 0}

    with output_path.open("wb") as file:
        file.write(b"\r\n".join(header) + b"\r\n")
        for epoch in epochs:
            time = datetime.fromisoformat(epoch["epoch_utc"].replace("Z", "+00:00"))
            gps_seconds = (time - GPS_ORIGIN).total_seconds()
            millis = ((time.hour * 60 + time.minute) * 60 + time.second) * 1000 + time.microsecond // 1000
            if time.microsecond % 1000:
                raise ValueError("TPS suporta épocas com resolução de um milissegundo.")
            if previous_time is not None and time <= previous_time:
                raise ValueError("As épocas da VRS precisam ser crescentes.")

            rows = []
            epoch_nav = []
            time_utc = time.replace(tzinfo=None) - timedelta(seconds=GPS_UTC_LEAP_SECONDS)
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
                    candidates = nav.get(number)
                    toe = min(candidates, key=lambda value: abs(gps_seconds - value)) if candidates else None
                    if toe is None or abs(gps_seconds - toe) > 7200:
                        stats["dropped_no_nav"][sat] += 1
                        continue
                    usi, f1, f2 = number, GPS_L1_HZ, GPS_L2_HZ
                else:
                    candidates = glo_nav.get(number)
                    toc = min(candidates, key=lambda value: abs((time_utc - value).total_seconds())) if candidates else None
                    if toc is None or abs((time_utc - toc).total_seconds()) > GLONASS_EPHEMERIS_WINDOW:
                        stats["dropped_no_nav"][sat] += 1
                        continue
                    channel = glo_channels[number]
                    usi = channel + 45
                    f1 = GLO_L1_BASE + channel * GLO_L1_STEP
                    f2 = GLO_L2_BASE + channel * GLO_L2_STEP
                    toe = toc
                epoch_nav.append((sat, toe, candidates[toe]))
                rows.append((sat, usi, number, f1, f2, obs, code1, code2, phase1, phase2))

            if sum(1 for row in rows if row[0][0] == "G") < 4 and len(rows) < 5:
                stats["skipped_epochs"] += 1
                continue
            # GREIS: GPS antes de GLONASS, como nos arquivos dos receptores.
            rows.sort(key=lambda row: (row[0][0] != "G", row[2]))

            elapsed = (time - previous_time).total_seconds() if previous_time else 0
            usis, slots, ca, l1, p1, p2, l2, c2, keys = [], [], [], [], [], [], [], [], []
            for sat, usi, number, f1, f2, obs, code1, code2, phase1, phase2 in rows:
                continuous = sat in previous_prns
                tracking[sat] = min(65534, tracking[sat] + round(elapsed)) if continuous else 0
                ref = code1 / LIGHT_SPEED
                if not continuous or sat not in phase_shift:
                    phase_shift[sat] = (
                        round(phase1 - code1 * f1 / LIGHT_SPEED),
                        round(phase2 - code1 * f2 / LIGHT_SPEED),
                    )
                shift1, shift2 = phase_shift[sat]
                keys.append(sat)
                usis.append(usi)
                if sat[0] == "R":
                    slots.append(number)
                ca.append(ref)
                l1.append((phase1 - shift1) / f1 - ref)
                l2.append((phase2 - shift2) / f2 - ref)
                p2.append(code2 / LIGHT_SPEED - ref)
                value = obs.get("P1")
                p1.append(value / LIGHT_SPEED - ref if value else None)
                value = obs.get("C2")
                c2.append(value / LIGHT_SPEED - ref if value else None)

            frames = [_binary_message(b"~~", struct.pack("<I", millis))]
            if time.date() != previous_date:
                frames.append(_binary_message(b"RD", struct.pack("<HBBB", time.year, time.month, time.day, 0)))
            if stats["epochs"] == 0 and antenna:
                # Topcon's documented antenna-type event at the start of the occupation.
                frames.append(_binary_message(b"==", struct.pack("<IB", millis, 0) + b"_ANT=" + antenna))
            frames.extend((
                _binary_message(b"SI", bytes(usis)),
            ))
            if slots:
                frames.append(_binary_message(b"NN", bytes(slots)))
            frames.extend((
                _array(b"FC", "H", [0x8353] * len(usis)),
                _array(b"RC", "d", ca),
                _array(b"TC", "H", [tracking[sat] for sat in keys]),
                _array(b"CP", "f", l1),
            ))
            # Uma mensagem GREIS cobre todos os satélites do [SI]; sem o valor
            # para algum deles, a mensagem inteira fica de fora em vez de NaN.
            if all(v is not None for v in p1):
                frames.append(_array(b"1R", "f", p1))
            elif any(v is not None for v in p1):
                stats["partial_p1"] += 1
            frames.extend((_array(b"2R", "f", p2), _array(b"2P", "f", l2)))
            if all(v is not None for v in c2):
                frames.append(_array(b"3R", "f", c2))
            elif any(v is not None for v in c2):
                stats["partial_c2"] += 1
            frames.extend((
                _binary_message(b"PV", struct.pack("<3d5fB", *xyz, 8., 0., 0., 0., 0., 1)),
                _binary_message(b"ST", struct.pack("<IB", millis, 1)),
            ))
            for sat, toe, frame in epoch_nav:
                if emitted_nav.get(sat) != toe:
                    frames.append(frame)
                    emitted_nav[sat] = toe
            file.write(b"\n".join(frames) + b"\n")
            stats["epochs"] += 1
            stats["glonass"] += len(slots)
            previous_prns, previous_time, previous_date = set(keys), time, time.date()
    if stats["epochs"] < 2:
        raise ValueError("A VRS precisa de pelo menos duas épocas com 4 ou mais GPS com C1, P2, L1, L2 e efeméride.")
    return {
        "epochs": stats["epochs"],
        "skipped_epochs": stats["skipped_epochs"],
        "satellites_without_nav": sorted(stats["dropped_no_nav"]),
        "epochs_without_p1": stats["partial_p1"],
        "epochs_without_c2": stats["partial_c2"],
        "glonass_observations": stats["glonass"],
    }


