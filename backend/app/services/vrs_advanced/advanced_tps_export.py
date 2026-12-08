from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from math import isfinite, pi
from pathlib import Path
import struct

from app.services.rinex_nav_satpos_service import parse_rinex_nav_gps
from .advanced_rinex_observation_reader_service import extract_rinex_observations_for_window

LIGHT_SPEED = 299792458.0
GPS_L1_HZ = 1575.42e6
GPS_L2_HZ = 1227.60e6
GPS_ORIGIN = datetime(1980, 1, 6, tzinfo=timezone.utc)
GPS_WEEK_SECONDS = 604800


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


def _parse_session(path: Path) -> tuple[tuple, str, list]:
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
    return xyz, header.get("MARKER NAME", "").strip(), data["epochs"]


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


def write_advanced_tps_from_rinex(
    rinex_path: Path, output_path: Path, nav_paths: list[str], receiver_key: str,
) -> dict:
    xyz, marker, epochs = _parse_session(rinex_path)
    nav = _load_navigation(nav_paths)
    if not nav:
        raise ValueError("A exportação TPS precisa de um NAV GPS de radiodifusão utilizável, mesmo se a VRS usou SP3 ou CLK.")

    product = b" JPS HIPER_SR Receiver Log File | ORBITBASE VRS VIRTUAL"
    origin = _encode_marker(marker)
    receiver_id = "VRS" + sha256(receiver_key.encode()).hexdigest()[:8].upper()
    identifier = receiver_id.encode("ascii")
    # Topcon Tools 8.2.3 expects the HiPer SR family envelope. The marker,
    # serial and firmware description identify this as a virtual export.
    serial = b"HiPer SR VRS " + identifier
    header = [
        b"JP055RLOGF" + product.ljust(80),
        b"MF009JP010008F",
        _parameter(b'rcv/ver/main="4.8 HSR OrbitBase VRS",'),
        _parameter(b'rcv/id="' + identifier + b'",'),
        _parameter(b'rcv/ver/board="B110_5",'),
        _parameter(b'rcv/sn="' + serial + b'",'),
        _parameter(b"/cur/stream={0,/cur/file/a}"),
        _parameter(b'/par={note={{"VRS VIRTUAL ORBITBASE","' + origin
                   + b'","","","","","",""},{y,y,y,y,y,y,y,y}}}'),
    ]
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
    stats = {"epochs": 0, "skipped_epochs": 0, "dropped_no_nav": Counter(), "partial_p1": 0, "partial_c2": 0}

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
            gps_nav = {}
            for item in epoch["satellites"]:
                sat = item["satellite"]
                if not sat.startswith("G"):
                    continue
                obs = item["observations"]
                code1, code2 = obs.get("C1"), obs.get("P2")
                phase1, phase2 = obs.get("L1"), obs.get("L2")
                if not all(v is not None and isfinite(v) and v != 0 for v in (code1, code2, phase1, phase2)):
                    continue
                prn = int(sat[1:])
                candidates = nav.get(prn)
                toe = min(candidates, key=lambda value: abs(gps_seconds - value)) if candidates else None
                if toe is None or abs(gps_seconds - toe) > 7200:
                    stats["dropped_no_nav"][sat] += 1
                    continue
                gps_nav[prn] = (toe, candidates[toe])
                rows.append((prn, obs, code1, code2, phase1, phase2))

            if len(rows) < 4:
                stats["skipped_epochs"] += 1
                continue

            elapsed = (time - previous_time).total_seconds() if previous_time else 0
            prns, ca, l1, p1, p2, l2, c2 = [], [], [], [], [], [], []
            for prn, obs, code1, code2, phase1, phase2 in rows:
                continuous = prn in previous_prns
                tracking[prn] = min(65534, tracking[prn] + round(elapsed)) if continuous else 0
                ref = code1 / LIGHT_SPEED
                if not continuous or prn not in phase_shift:
                    phase_shift[prn] = (
                        round(phase1 - code1 * GPS_L1_HZ / LIGHT_SPEED),
                        round(phase2 - code1 * GPS_L2_HZ / LIGHT_SPEED),
                    )
                shift1, shift2 = phase_shift[prn]
                prns.append(prn)
                ca.append(ref)
                l1.append((phase1 - shift1) / GPS_L1_HZ - ref)
                l2.append((phase2 - shift2) / GPS_L2_HZ - ref)
                p2.append(code2 / LIGHT_SPEED - ref)
                value = obs.get("P1")
                p1.append(value / LIGHT_SPEED - ref if value else None)
                value = obs.get("C2")
                c2.append(value / LIGHT_SPEED - ref if value else None)

            frames = [_binary_message(b"~~", struct.pack("<I", millis))]
            if time.date() != previous_date:
                frames.append(_binary_message(b"RD", struct.pack("<HBBB", time.year, time.month, time.day, 0)))
            frames.extend((
                _binary_message(b"SI", bytes(prns)),
                _array(b"FC", "H", [0x8353] * len(prns)),
                _array(b"RC", "d", ca),
                _array(b"TC", "H", [tracking[prn] for prn in prns]),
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
            for prn, (toe, frame) in gps_nav.items():
                if emitted_nav.get(prn) != toe:
                    frames.append(frame)
                    emitted_nav[prn] = toe
            file.write(b"\n".join(frames) + b"\n")
            stats["epochs"] += 1
            previous_prns, previous_time, previous_date = set(prns), time, time.date()
    if stats["epochs"] < 2:
        raise ValueError("A VRS precisa de pelo menos duas épocas com 4 ou mais GPS com C1, P2, L1, L2 e efeméride.")
    return {
        "epochs": stats["epochs"],
        "skipped_epochs": stats["skipped_epochs"],
        "satellites_without_nav": sorted(stats["dropped_no_nav"]),
        "epochs_without_p1": stats["partial_p1"],
        "epochs_without_c2": stats["partial_c2"],
    }


def _encode_marker(marker: str) -> bytes:
    return "".join(c for c in marker if c.isascii() and (c.isalnum() or c in "-_ ")).encode("ascii")[:24]
