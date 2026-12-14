"""Situação do servidor de arquivos do IBGE (RBMC), para o indicador do painel."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import requests
from fastapi import APIRouter, Depends

from app.deps import get_current_user
from app.models import User

IBGE_URL = "https://geoftp.ibge.gov.br/"
CACHE_SECONDS = 60
TIMEOUT = (5, 8)  # conexão, leitura

router = APIRouter(prefix="/server-status", tags=["Server status"])

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "value": None}


def _probe() -> bool:
    try:
        with requests.get(IBGE_URL, timeout=TIMEOUT, stream=True) as response:
            return response.status_code < 500
    except requests.RequestException:
        return False


def ibge_status() -> dict:
    """Uma consulta ao IBGE por minuto, não importa quantos painéis estejam abertos."""
    with _lock:
        if _cache["value"] is None or time.monotonic() - _cache["at"] >= CACHE_SECONDS:
            online = _probe()
            _cache["value"] = {
                "online": online,
                "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            _cache["at"] = time.monotonic()
        return dict(_cache["value"])


@router.get("/ibge")
def get_ibge_status(current_user: User = Depends(get_current_user)) -> dict:
    return ibge_status()
