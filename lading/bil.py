"""Batteri- og kjøredata fra bilen via en OBD2-modul (ESPHome, se bil/ampera-soc.yaml), lest lokalt over HTTP.

Modulen sitter i bilen og spør batteriet når bilen er våken (kjører eller lader), og beholder siste verdier. Bilen
kan ikke bruke eller få strøm uten å være våken, så siste batteriprosent gjelder også når bilen sover.
Hver ny måling legges inn som batterianslag i styringen (som om prosenten var skrevet inn), og planen regnes ut fra
den: bilen lades til målet før avreise. Resten (kilometerstand, temperaturer, kapasitet, cellespenninger) lagres i
`bil_logg` og gir forbruk per km. Tjenesten sender aldri noe til bilen; det gjør bare modulen.
"""
import asyncio
import datetime as dt
import logging
import time

import aiohttp

from . import styring
from .db import DB
from .tid import OSLO, time_av
from .tilstand import Tilstand

log = logging.getLogger("lading.bil")
SJEKK_SEK = 30
BORTE_SEK = 300   # så lenge uten svar før modulen regnes som borte (bilen er ute, eller modulen er uten strøm)
LOGG_SEK = 120    # høyst én rad i bil_logg så ofte
FERSK_SEK = 120   # en måling så ny betyr at bilen er våken: hent alt
NY_MALING_SEK = 20  # modulen oppdaterer alderen hvert 10. s, så tidspunktet vi regner ut, vandrer litt;
                    # nye målinger kommer hvert 30. s

# Felt → sensornavn i modulen (bil/ampera-soc.yaml)
SENSORER = {
    "batteritemp": "Batteritemp", "hv_v": "HV spenning", "lade_a": "Ladestrom", "lade_v": "Ladespenning",
    "kapasitet_a": "Kapasitet", "kapasitet_b": "Kapasitet 2019", "celle_min": "Celle min", "celle_maks": "Celle maks",
    "celle_snitt": "Celle snitt", "celler_alder": "Celler alder", "km_kjort": "Km kjort", "utetemp": "Utetemp",
    "i_gang": "I gang",
}
LOGG_FELT = ("soc", "km", "batteritemp", "utetemp", "hv_v", "lade_a", "lade_v", "kapasitet", "celle_min",
             "celle_maks", "celle_snitt", "i_gang")


async def _les(http: aiohttp.ClientSession, adresse: str, navn: str):
    async with http.get(f"{adresse}/sensor/{navn.replace(' ', '%20')}", timeout=aiohttp.ClientTimeout(total=8)) as r:
        r.raise_for_status()
        return (await r.json(content_type=None)).get("value")


KM = "bil_km"  # kalibrering av kilometerstanden: {km, teller, ts}; km nå = km + (teller nå − teller)


def kalibrer(db: DB, km: float, teller: float | None = None) -> dict:
    """Sett kilometerstanden bilen viser nå. Modulen summerer bare kjørt avstand fra farten (Ampera-e sender ikke
    kilometerstanden på bussen), så den må kalibreres mot telleren i bilen."""
    if isinstance(km, bool) or not isinstance(km, (int, float)) or not 0 <= km < 2_000_000:
        raise ValueError("km må være et tall")
    k = db.hent(KM) or {}
    t = teller if teller is not None else k.get("sist_teller", 0.0)
    ny = {"km": float(km), "teller": float(t), "ts": time.time(), "sist_teller": float(t)}
    db.lagre(KM, ny)
    log.info("kilometerstand kalibrert: %.0f km (teller %.2f)", km, t)
    return ny


def _km(db: DB, teller) -> float | None:
    """Kilometerstand fra den kjørte avstanden i modulen. Er telleren nullstilt (modulen byttet/tømt), fortsettes det
    fra siste kjente stand."""
    k = db.hent(KM)
    if not k or teller is None:
        return None
    teller = float(teller)
    if teller < k.get("sist_teller", k["teller"]) - 1:
        k = {**k, "km": k["km"] + k.get("sist_teller", k["teller"]) - k["teller"], "teller": teller}
        log.warning("telleren i bilmodulen er nullstilt; fortsetter fra %.0f km", k["km"])
    k["sist_teller"] = teller
    db.lagre(KM, k)
    return round(k["km"] + teller - k["teller"], 1)


def _kapasitet(a, b) -> float | None:
    """Kapasiteten i Ah: PID-en for 2017–18 eller for 2019+, den som gir en rimelig verdi."""
    for v in (a, b):
        if v is not None and 50 <= v <= 300:
            return round(v, 1)
    return None


def bruk_maling(db: DB, cfg: dict, prosent: float, ts: float) -> bool:
    """Legg målingen inn som batterianslag. Gammelt mål beholdes. Gir True hvis anslaget ble oppdatert."""
    an = db.hent(styring.ANSLAG) or {}
    if an.get("kilde") == "bil" and ts <= an.get("satt", 0) + NY_MALING_SEK:
        return False  # samme måling som sist
    if an.get("satt", 0) > ts:
        return False  # prosenten er skrevet inn etter målingen
    r = db.en("SELECT kwh FROM time_lader_egen WHERE time = ?", time_av(ts))
    db.lagre(styring.ANSLAG, {"prosent": round(prosent, 1), "maal": an.get("maal", cfg["styring"]["maal_prosent"]),
                              "satt": ts, "kwh_ved_start": r["kwh"] if r else 0.0, "kilde": "bil"})
    return True


def _logg(db: DB, b: dict):
    sist = db.en("SELECT MAX(ts) t FROM bil_logg")["t"] or 0
    if b["ts"] - sist < LOGG_SEK:
        return
    db.x(f"INSERT OR REPLACE INTO bil_logg (ts, {', '.join(LOGG_FELT)}) VALUES (?{', ?' * len(LOGG_FELT)})",
         int(b["ts"]), *(b.get("prosent") if f == "soc" else b.get(f) for f in LOGG_FELT))


def forbruk(db: DB, cfg: dict) -> dict:
    """Kjørt distanse og forbruk per måned, fra kilometerstanden i bil_logg og energien laderen har levert.

    Energien regnes fra første kilometerstand i måneden (eller fra måneden før) til siste, så den passer med
    distansen. kWh per 100 km er «fra stikkontakten», med ladetap.
    """
    rader = db.alle("SELECT ts, km FROM bil_logg WHERE km IS NOT NULL ORDER BY ts")
    if len(rader) < 2:
        return {"fra": rader[0]["ts"] if rader else None, "maaneder": []}
    per_mnd: dict[str, list] = {}
    forrige = None
    for r in rader:
        m = dt.datetime.fromtimestamp(r["ts"], OSLO).strftime("%Y-%m")
        if m not in per_mnd:
            per_mnd[m] = [forrige or (r["ts"], r["km"]), (r["ts"], r["km"])]
        per_mnd[m][1] = (r["ts"], r["km"])
        forrige = (r["ts"], r["km"])
    ut = []
    for m, ((t0, k0), (t1, k1)) in per_mnd.items():
        km = max(0.0, k1 - k0)
        kwh = db.en("SELECT COALESCE(SUM(kwh), 0) k FROM time_lader_egen WHERE time >= ? AND time < ?",
                    time_av(t0) + 3600, time_av(t1) + 3600)["k"]
        ut.append({"maaned": m, "km": round(km, 1), "kwh": round(kwh, 1),
                   "kwh_per_100km": round(kwh / km * 100, 1) if km >= 20 else None})
    return {"fra": rader[0]["ts"], "km_naa": round(rader[-1]["km"], 1), "maaneder": ut}


def behandle(db: DB, cfg: dict, tilstand: Tilstand, prosent, alder, v: dict | None, naa: float, via: str) -> bool:
    """Ta imot verdier fra modulen, enten hentet herfra eller sendt av modulen selv (POST /api/bil/push).

    `v` er de andre sensorene (nøklene i SENSORER), eller None når bare batteriprosenten er hentet.
    Gir False når modulen ikke har fått batteriprosent ennå.
    """
    kilde = tilstand.kilder["bil"]
    if prosent is None or alder is None:
        kilde.ok("modulen er på, men har ikke fått batteriprosent ennå (bilen har ikke vært våken)")
        return False
    ts = naa - float(alder)
    b = {**(tilstand.bil or {}), "prosent": round(float(prosent), 1), "ts": ts, "mottatt": naa, "via": via}
    b.pop("fra_logg", None)
    if v is not None:
        v = {k: v.get(k) for k in (*SENSORER, "fart")}
        b.update({k: (round(x, 3) if isinstance(x, float) else x) for k, x in v.items()
                  if k not in ("kapasitet_a", "kapasitet_b", "celler_alder", "km_kjort")})
        b["kapasitet"] = _kapasitet(v["kapasitet_a"], v["kapasitet_b"])
        b["celler_ts"] = naa - v["celler_alder"] if v["celler_alder"] is not None else None
        b["i_gang"] = None if v["i_gang"] is None else bool(v["i_gang"])
        b["km"] = _km(db, v["km_kjort"])
        _logg(db, b)
    tilstand.bil = b
    if bruk_maling(db, cfg, float(prosent), ts):
        tilstand.styr_naa.set()
    kilde.ok(f"{float(prosent):.0f} %, målt for {_varighet(alder)} siden" + (" (sendt fra bilen)" if via == "push" else ""))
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
    alt_hentet = False
    sist = db.en("SELECT * FROM bil_logg ORDER BY ts DESC LIMIT 1")
    if sist:  # vis siste kjente verdier til modulen har målt på nytt
        tilstand.bil = {**{f: sist[f] for f in LOGG_FELT if f != "soc"}, "prosent": sist["soc"], "ts": sist["ts"],
                        "i_gang": None, "fra_logg": True}
    while True:
        naa = time.time()
        try:
            prosent = await _les(http, adresse, "Batteri")
            alder = await _les(http, adresse, "SoC alder")
            sist_svar = naa
            v = None
            if prosent is not None and alder is not None and (float(alder) < FERSK_SEK or not alt_hentet):
                verdier = await asyncio.gather(*(_les(http, adresse, n) for n in SENSORER.values()))
                v = dict(zip(SENSORER, verdier))
                alt_hentet = True
            behandle(db, cfg, tilstand, prosent, alder, v, naa, "lokalt")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Borte er normalt når bilen ikke er hjemme, så det regnes ikke som feil. Siste måling står i anslaget.
            if sist_svar is not None and naa - sist_svar < BORTE_SEK:
                kilde.feilet(e)
            else:
                b = tilstand.bil or {}
                kilde.feil = None
                if not (b.get("via") == "push" and naa - b.get("mottatt", 0) < BORTE_SEK):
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
