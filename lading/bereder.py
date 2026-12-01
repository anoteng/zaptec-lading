"""Varmtvannsbereder bak et Shelly-rele med effektmåling (Gen2 eller nyere), lest lokalt.

Foreløpig bare avlesing: effekt, energi per time, og når berederen sist varmet og sist var full
(releet på, men termostaten har slått av varmeelementet). Tjenesten slår aldri releet av eller på her.
"""
import asyncio
import logging
import time

import aiohttp

from .db import DB
from .tid import time_av
from .tilstand import Tilstand

log = logging.getLogger("lading.bereder")

SJEKK_SEK = 10
VARMER_W = 200        # over dette varmer elementet
FULL_W = 20           # under dette, med releet på, har termostaten slått av: berederen er full
FULL_ETTER_SEK = 300  # så lenge uten varme (med releet på) før den regnes som full
HISTORIKK_TIMER = 48
LAGRET = "bereder"    # nøkkel i innstilling: sist_varmet, sist_full


class Bereder:
    def __init__(self, cfg: dict, db: DB, tilstand: Tilstand):
        self.adresse = cfg["bereder"]["adresse"].strip().rstrip("/")
        if self.adresse and "://" not in self.adresse:
            self.adresse = "http://" + self.adresse
        self.passord = cfg["hemmelig"].get("SHELLY_PASSORD", "")
        self.db, self.tilstand = db, tilstand
        self.kilde = tilstand.kilder["bereder"]
        self.lagret = db.hent(LAGRET, {})
        self.forrige: tuple[float, float] | None = None  # (ts, aenergy.total i Wh)
        self.stille_fra: float | None = None             # releet på uten varme siden

    async def les(self, http: aiohttp.ClientSession) -> dict:
        async with http.get(f"{self.adresse}/rpc/Switch.GetStatus", params={"id": "0"}) as r:
            if r.status == 401:
                raise RuntimeError("Shellyen krever passord (SHELLY_PASSORD i .env mangler eller er feil)")
            r.raise_for_status()
            return await r.json(content_type=None)

    def _logg(self, ts: float, s: dict):
        rele, w = bool(s.get("output")), float(s.get("apower") or 0.0)
        wh = (s.get("aenergy") or {}).get("total")
        kwh = 0.0
        if self.forrige and wh is not None:
            dt_, dwh = ts - self.forrige[0], wh - self.forrige[1]
            # Telleren nullstilles ved omstart; bruk da effekten. Store hull (tjenesten nede) tas ikke med.
            if dt_ <= 600:
                kwh = (dwh if dwh >= 0 else w * dt_ / 3600) / 1000
        sek = min(ts - self.forrige[0], 600) if self.forrige else 0.0
        self.forrige = (ts, wh) if wh is not None else None
        t = time_av(ts)
        self.db.x("INSERT INTO time_bereder VALUES (?, ?, ?, ?, ?) ON CONFLICT(time) DO UPDATE SET "
                  "kwh = kwh + excluded.kwh, varme_sek = varme_sek + excluded.varme_sek, "
                  "rele_sek = rele_sek + excluded.rele_sek, maks_w = max(maks_w, excluded.maks_w)",
                  t, kwh, sek if w >= VARMER_W else 0.0, sek if rele else 0.0, w)

        endret = False
        if w >= VARMER_W:
            self.lagret["sist_varmet"] = ts
            self.stille_fra = None
            endret = True
        elif rele and w < FULL_W:
            self.stille_fra = self.stille_fra or ts
            # Full betyr at den har varmet ferdig: termostaten slo av etter en oppvarming, ikke bare at releet står på.
            if ts - self.stille_fra >= FULL_ETTER_SEK and self.lagret.get("sist_full", 0) < self.lagret.get("sist_varmet", 0):
                self.lagret["sist_full"] = ts
                endret = True
        else:
            self.stille_fra = None
        if endret:
            self.db.lagre(LAGRET, self.lagret)

    def publiser(self, ts: float, s: dict):
        w = float(s.get("apower") or 0.0)
        temp = (s.get("temperature") or {}).get("tC")
        self.tilstand.bereder = {
            "ts": ts, "rele": bool(s.get("output")), "effekt_w": round(w), "varmer": w >= VARMER_W,
            "spenning": s.get("voltage"), "shelly_temp": temp,
            "sist_varmet": self.lagret.get("sist_varmet"), "sist_full": self.lagret.get("sist_full"),
            "feil": s.get("errors") or [],
        }

    async def oppdater(self, http: aiohttp.ClientSession):
        ts = time.time()
        s = await self.les(http)
        self._logg(ts, s)
        self.publiser(ts, s)
        b = self.tilstand.bereder
        self.kilde.ok("varmer, " + f"{b['effekt_w']} W" if b["varmer"] else
                      "releet er på, varmer ikke" if b["rele"] else "releet er AV")


def historikk(db: DB, til: int) -> list[list]:
    """Siste 48 timer: [[time, kWh, minutter med varme], …]."""
    return [[r["time"], round(r["kwh"], 3), round(r["varme_sek"] / 60)]
            for r in db.alle("SELECT * FROM time_bereder WHERE time >= ? ORDER BY time", til - HISTORIKK_TIMER * 3600)]


async def kjor(cfg: dict, db: DB, tilstand: Tilstand, http=None):
    b = Bereder(cfg, db, tilstand)
    if not b.adresse:
        b.kilde.info = "ikke satt opp (LADING_BEREDER_ADRESSE i .env)"
        await asyncio.Event().wait()  # oppgaven må ikke avslutte, da stopper hele tjenesten
    mw = (aiohttp.DigestAuthMiddleware("admin", b.passord),) if b.passord else ()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), middlewares=mw) as egen:
        feil = 0
        while True:
            try:
                await b.oppdater(egen)
                feil = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                feil += 1
                b.forrige = None
                b.kilde.feilet(e)
                if feil in (1, 30) or feil % 360 == 0:
                    log.warning("bereder: %s", e)
            await asyncio.sleep(SJEKK_SEK)
