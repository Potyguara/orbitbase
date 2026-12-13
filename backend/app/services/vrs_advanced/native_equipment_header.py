"""Equipment metadata shared by the native writers, independent of the GNSS records."""
from __future__ import annotations


def equipment_fields(rinex_header: dict, equipment: dict | None = None) -> dict[str, str]:
    selected = equipment or {}
    rec = rinex_header.get("REC # / TYPE / VERS", "")
    ant = rinex_header.get("ANT # / TYPE", "")

    def field(key: str, fallback: str = "") -> str:
        value = str(selected.get(key) or fallback).strip()
        return "" if value.upper() in {"VRS", "VRSGEN", "VRSANT", "ORBITBASE VRS", "VIRTUAL", "VIRTUAL_ADV_ANT"} else value

    return {
        "receiver_id": field("receiver_id", rec[:20]),
        "serial": field("serial"),
        "model": field("model", rec[20:40]),
        "firmware": field("firmware", rec[40:60]),
        "antenna": field("antenna", ant[20:40]),
        "antenna_serial": field("antenna_serial", ant[:20]),
    }
