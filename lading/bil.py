"""Batteriprosent fra bilen via en OBD2-modul (ESPHome, se bil/ampera-soc.yaml), lest lokalt over HTTP.

Modulen sitter i bilen og spør batteriet hvert 30. sekund når bilen er våken (kjører eller lader), og beholder siste
verdi. Bilen kan ikke bruke eller få strøm uten å være våken, så siste verdi gjelder også når bilen sover.
Hver ny måling legges inn som batterianslag i styringen (som om prosenten var skrevet inn), og planen regnes ut fra
den: bilen lades til målet før avreise. Tjenesten sender aldri noe til bilen; det gjør bare modulen.
"""
import asyncio
import logging
import time

import aiohttp

from . import styring
from .db import DB
from .tid import time_av
from .tilstand import Tilstand

log = logging.getLogger("lading.bil")
SJEKK_SEK = 30
BORTE_SEK = 300  # så lenge uten svar før modulen regnes som borte (bilen er ute, eller modulen er uten strøm)


async def _les(http: aiohttp.ClientSession, adresse: str, navn: str):
    async with http.get(f"{adresse}/sensor/{navn}", timeout=aiohttp.ClientTimeout(total=5)) as r:
        r.raise_for_status()
        return (await r.json(content_type=None)).get("value")


def bruk_maling(db: DB, cfg: dict, prosent: float, ts: float) -> bool:
    """Legg målingen inn som batterianslag. Gammelt mål beholdes. Gir True hvis anslaget ble oppdatert."""
    an = db.hent(styring.ANSLAG) or {}
    if an.get("kilde") == "bil" and ts <= an.get("satt", 0) + 1:
        return False
    if an.get("satt", 0) > ts:
        return False  # prosenten er skrevet inn etter målingen
    r = db.en("SELECT kwh FROM time_lader WHERE time = ?", time_av(ts))
    db.lagre(styring.ANSLAG, {"prosent": round(prosent, 1), "maal": an.get("maal", cfg["styring"]["maal_prosent"]),
                              "satt": ts, "kwh_ved_start": r["kwh"] if r else 0.0, "kilde": "bil"})
    return True


async def kjor(cfg: dict, db: DB, tilstand: Tilstand, http: aiohttp.ClientSession):
    kilde = tilstand.kilder["bil"]
    adresse = cfg["bil"]["adresse"].strip().rstrip("/")
    if not adresse:
        kilde.info = "ikke satt opp (LADING_BIL_ADRESSE i .env)"
        await asyncio.Event().wait()  # oppgaven må ikke avslutte, da stopper hele tjenesten
    if "://" not in adresse:
        adresse = "http://" + adresse
    sist_svar = None
    while True:
        naa = time.time()
        try:
            prosent = await _les(http, adresse, "Batteri")
            alder = await _les(http, adresse, "SoC%20alder")
            sist_svar = naa
            if prosent is None or alder is None:
                kilde.ok("modulen er på, men har ikke fått batteriprosent ennå (bilen har ikke vært våken)")
            else:
                ts = naa - float(alder)
                tilstand.bil = {"prosent": round(float(prosent), 1), "ts": ts, "mottatt": naa}
                if bruk_maling(db, cfg, float(prosent), ts):
                    tilstand.styr_naa.set()
                kilde.ok(f"{float(prosent):.0f} %, målt for {_varighet(alder)} siden")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Borte er normalt når bilen ikke er hjemme, så det regnes ikke som feil. Siste måling står i anslaget.
            if sist_svar is not None and naa - sist_svar < BORTE_SEK:
                kilde.feilet(e)
            else:
                kilde.feil = None
                kilde.info = "modulen svarer ikke (bilen er borte, eller modulen er uten strøm)"
        await asyncio.sleep(SJEKK_SEK)


def _varighet(sek: float) -> str:
    sek = float(sek)
    if sek < 90:
        return f"{sek:.0f} s"
    if sek < 5400:
        return f"{sek / 60:.0f} min"
    if sek < 172800:
        return f"{sek / 3600:.0f} t"
    return f"{sek / 86400:.0f} døgn"
