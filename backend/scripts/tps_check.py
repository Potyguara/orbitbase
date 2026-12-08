"""Conferência de arquivos Topcon TPS (GREIS) gerados pelo OrbitBase.

Uso (a partir de backend/):
  python scripts/tps_check.py inspect ARQUIVO.tps
      Resumo da estrutura: cabeçalho, tipos de mensagem, sequência da 1a época.
  python scripts/tps_check.py roundtrip RINEX.obs SAIDA.tps NAV1 [NAV2 ...]
      Gera o TPS a partir do RINEX da VRS, decodifica de volta e compara
      código e fase satélite a satélite.

Só lê os arquivos de entrada; grava apenas SAIDA.tps.
"""
from __future__ import annotations

import math
import struct
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

C = 299792458.0
F1, F2 = 1575.42e6, 1227.60e6


def _is_id(b: bytes) -> bool:
    return len(b) == 2 and all(48 <= c <= 126 for c in b)


def iter_messages(data: bytes):
    """Percorre o fluxo GREIS: ID (2) + tamanho (3 hex) + corpo."""
    i, n = 0, len(data)
    while i + 5 <= n:
        if data[i] in (10, 13):
            i += 1
            continue
        ident = data[i:i + 2]
        try:
            length = int(data[i + 2:i + 5].decode("ascii"), 16)
        except (UnicodeDecodeError, ValueError):
            i += 1
            continue
        if not _is_id(ident) or i + 5 + length > n:
            i += 1
            continue
        yield ident.decode("latin-1"), data[i + 5:i + 5 + length]
        i += 5 + length


def decode_epochs(data: bytes):
    epochs, cur, date = [], None, None
    for ident, body in iter_messages(data):
        if ident == "RD":
            y, m, d, _ = struct.unpack("<HBBB", body[:5])
            date = (y, m, d)
        elif ident == "~~":
            cur = {"tod": struct.unpack("<I", body[:4])[0], "date": date, "msg": {}}
            epochs.append(cur)
        elif cur is not None and ident == "NN":
            slots = iter(body[:-1])
            cur["sats"] = [
                f"R{next(slots, 0):02d}" if 38 <= u <= 70 else (f"G{u:02d}" if u <= 37 else f"?{u}")
                for u in cur["msg"].get("SI", [])
            ]
        elif cur is not None and ident in {"SI", "RC", "CP", "1R", "2R", "2P", "3R", "TC", "FC"}:
            if ident == "SI":
                cur["msg"][ident] = list(body[:-1])
                cur["sats"] = [f"G{u:02d}" if u <= 37 else f"?{u}" for u in body[:-1]]
            else:
                kind = {"RC": "d", "TC": "H", "FC": "H"}.get(ident, "f")
                size = struct.calcsize(kind)
                count = (len(body) - 1) // size
                cur["msg"][ident] = list(struct.unpack(f"<{count}{kind}", body[:count * size]))
    return epochs


def inspect(path: Path) -> None:
    data = path.read_bytes()
    census, first_seq, params = Counter(), [], []
    epochs = 0
    for ident, body in iter_messages(data):
        census[ident] += 1
        if ident == "~~":
            epochs += 1
        if epochs in (1, 2) and len(first_seq) < 80:
            first_seq.append(ident)
        if ident in ("JP", "PM", "MF", "RM", "RV") and len(params) < 25:
            text = body.decode("latin-1", "replace").strip()
            params.append(f"[{ident}] {text[:150]}")
    print(f"Arquivo: {path.name} ({len(data)} bytes), épocas [~~]: {epochs}")
    print("Cabeçalho/parâmetros:")
    for p in params:
        print("  ", p)
    print("Mensagens por tipo:", dict(census.most_common()))
    print("Sequência das 2 primeiras épocas:", " ".join(first_seq))
    dec = decode_epochs(data)
    rcp, fc, interval = [], Counter(), Counter()
    for a, b in zip(dec, dec[1:]):
        interval[round((b["tod"] - a["tod"]) / 1000, 3)] += 1
    for ep in dec:
        rcp += [abs(v) for v in ep["msg"].get("CP", [])]
        fc.update(hex(v) for v in ep["msg"].get("FC", []))
    if rcp:
        print(f"|fase relativa CP| (s): máx {max(rcp):.3e}, mediana {sorted(rcp)[len(rcp)//2]:.3e}")
    print("Valores FC mais comuns:", fc.most_common(5))
    print("Intervalos entre épocas (s):", interval.most_common(5))
    with_gps = [ep for ep in dec if ep["msg"].get("SI")]
    if with_gps:
        ep = with_gps[len(with_gps) // 2]
        print("Época do meio: SI =", ep["msg"]["SI"][:20], "| mensagens:", sorted(ep["msg"]))


def _read_rinex(path: Path):
    from app.services.vrs_advanced.advanced_rinex_observation_reader_service import (
        extract_rinex_observations_for_window,
    )
    from datetime import datetime, timezone
    lo = datetime(1980, 1, 6, tzinfo=timezone.utc)
    hi = datetime(2100, 1, 1, tzinfo=timezone.utc)
    return extract_rinex_observations_for_window(path, lo, hi)["epochs"]


def roundtrip(obs: Path, out: Path, navs: list[str]) -> None:
    from app.services.vrs_advanced.advanced_tps_export import write_advanced_tps_from_rinex
    report = write_advanced_tps_from_rinex(obs, out, navs, "conferencia")
    print("Exportação:", report, f"| {out.stat().st_size} bytes")
    src = {}
    for ep in _read_rinex(obs):
        t = ep["epoch_utc"][11:19]
        for item in ep["satellites"]:
            if item["satellite"][:1] in "GR":
                src[(t, item["satellite"])] = item["observations"]
    worst = defaultdict(float)
    arcs = defaultdict(list)
    compared = 0
    for ep in decode_epochs(out.read_bytes()):
        tod = ep["tod"] / 1000
        t = f"{int(tod // 3600):02d}:{int(tod % 3600 // 60):02d}:{int(tod % 60):02d}"
        m = ep["msg"]
        for k, prn in enumerate(ep.get("sats", [])):
            usi = m["SI"][k]
            o = src.get((t, prn))
            if o is None:
                worst["época/satélite ausente no RINEX"] += 1
                continue
            pr = m["RC"][k] * C
            worst["C1 (m)"] = max(worst["C1 (m)"], abs(pr - o["C1"]))
            worst["P2 (m)"] = max(worst["P2 (m)"], abs((m["2R"][k] + m["RC"][k]) * C - o["P2"]))
            if prn[0] == "R":
                ch = usi - 45
                freqs = (1602.0e6 + ch * 0.5625e6, 1246.0e6 + ch * 0.4375e6)
            else:
                freqs = (F1, F2)
            for key, msg, freq in (("L1", "CP", freqs[0]), ("L2", "2P", freqs[1])):
                phase = (m[msg][k] + m["RC"][k]) * freq
                arcs[(prn, key)].append((tod, phase - o[key]))
            compared += 1
    spread, frac, arcs_count = 0.0, 0.0, 0
    for series in arcs.values():
        series.sort()
        start = 0
        for i in range(1, len(series) + 1):
            # novo arco quando o deslocamento inteiro muda (reinício de rastreio)
            if i == len(series) or abs(series[i][1] - series[i - 1][1]) > 0.5:
                seg = [d for _, d in series[start:i]]
                spread = max(spread, max(seg) - min(seg))
                frac = max(frac, abs(seg[0] - round(seg[0])))
                arcs_count += 1
                start = i
    glo = sum(1 for (p, _k) in arcs if p[0] == "R") // 2
    print(f"Satélite-épocas comparadas: {compared}; arcos de fase: {arcs_count}; satélites GLONASS: {glo}")
    for k, v in worst.items():
        print(f"  maior diferença {k}: {v:.4f}")
    print(f"  fase: variação dentro do arco {spread:.4f} ciclos; parte não inteira do deslocamento {frac:.4f} ciclos")
    ok = worst["C1 (m)"] < 0.002 and worst["P2 (m)"] < 0.01 and spread < 0.002 and frac < 0.002
    print("RESULTADO:", "OK" if ok else "DIVERGENTE")


if __name__ == "__main__":
    cmd, *args = sys.argv[1:] or ["help"]
    if cmd == "inspect":
        for a in args:
            inspect(Path(a))
            print()
    elif cmd == "roundtrip" and len(args) >= 3:
        roundtrip(Path(args[0]), Path(args[1]), args[2:])
    else:
        print(__doc__)
