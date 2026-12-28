"""Shelly-releer med effektmåling (Gen2 eller nyere), lest lokalt: varmtvannsbereder og basseng/utekontakt.

Bare avlesing: effekt, energi per time og når apparatet sist trakk strøm. For berederen også når den sist var full
(releet på, men termostaten har slått av varmeelementet). Tjenesten varsler hvis et rele går av eller en Shelly
slutter å svare, siden apparatet da står uten strøm.

Bassengets rele slås aldri av eller på herfra. Berederens slås av når bereder.py vil at den skal vente med å varme.
Kommandoen har alltid med toggle_after, så Shellyen slår på igjen av seg selv, også om tjenesten er nede. Slår noen den
på i mellomtiden, får den stå på til neste morgen. Er den slått av av andre, røres den ikke.
"""
import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass

import aiohttp

from . import bereder, varsel
from .db import DB
from .tid import time_av
from .tilstand import Tilstand

log = logging.getLogger("lading.shelly")

SJEKK_SEK = 10
FULL_W = 20             # berederen: under dette, med releet på, har termostaten slått av
FULL_ETTER_SEK = 300    # … så lenge, etter en oppvarming, før tanken regnes som full
BORTE_VARSEL_SEK = 600  # varsle når en Shelly ikke har svart på så lenge
HISTORIKK_TIMER = 48


@dataclass(frozen=True)
class Type:
    navn: str        # seksjon i config.toml og nøkkel i /api/status
    tittel: str
    aktiv_w: float   # over dette er apparatet i gang (berederen varmer, bassenget går)
    full: bool       # følg med på når tanken er full (bare bereder)
    stopp_min: int = 0  # varsle når releet er på, men apparatet ikke har gått på så mange minutter (0 = aldri)


# Bassengets pumpe går alltid; står den stille med strøm på, har spaen stoppet (f.eks. feilkode E02).
TYPER = (Type("bereder", "Berederen", 200, True), Type("basseng", "Bassenget", 20, False, stopp_min=5))


aktive: "dict[str, Rele]" = {}


class Rele:
    def __init__(self, cfg: dict, db: DB, tilstand: Tilstand, t: Type):
        self.t = t
        self.adresse = cfg[t.navn]["adresse"].strip().rstrip("/")
        if self.adresse and "://" not in self.adresse:
            self.adresse = "http://" + self.adresse
        self.cfg, self.db, self.tilstand = cfg, db, tilstand
        self.kilde = tilstand.kilder[t.navn]
        self.nokkel = "shelly_" + t.navn
        self.lagret = db.hent(self.nokkel, {})  # sist_aktiv, sist_full, rele, borte_varslet
        self.forrige: tuple[float, float] | None = None  # (ts, aenergy.total i Wh)
        self.stille_fra: float | None = None
        self.vurdering = bereder.Vurdering(cfg, db, tilstand) if t.navn == "bereder" else None
        self.dryrun: str | None = None
        for k in [k for k in self.lagret if k.startswith("ferie_")]:
            self.lagret.pop(k)  # navn fra første versjon av feriemodus
        self.sist_svar = time.time()  # regn fra oppstart, så en omstart ikke gir varsel med en gang

    async def les(self, http: aiohttp.ClientSession) -> dict:
        async with http.get(f"{self.adresse}/rpc/Switch.GetStatus", params={"id": "0"}) as r:
            if r.status == 401:
                raise RuntimeError("Shellyen krever passord (SHELLY_PASSORD i .env mangler eller er feil)")
            r.raise_for_status()
            return await r.json(content_type=None)

    async def _sett_bereder(self, http: aiohttp.ClientSession, paa: bool, slaa_paa_etter: float | None = None):
        """Eneste stedet et rele slås. Bare berederen, og «av» krever at Shellyen selv slår på igjen etterpå."""
        if self.t.navn != "bereder" or (not paa and not slaa_paa_etter):
            raise RuntimeError("releet skal ikke slås av herfra")
        body = {"id": 0, "on": paa, **({} if paa else {"toggle_after": round(slaa_paa_etter)})}
        async with http.post(f"{self.adresse}/rpc/Switch.Set", json=body) as r:
            r.raise_for_status()

    def _loggfor(self, ts: float, handling: str, til: float | None, grunn: str):
        self.db.x("INSERT INTO bereder_logg VALUES (?, ?, ?, ?)", ts, handling, til, grunn)
        log.info("berederen: %s%s (%s)", handling, time.strftime(" til %H:%M", time.localtime(til)) if til else "", grunn)

    def varm_naa(self, paa: bool):
        """«Varm nå» fra websiden: på med en gang, og i fred til neste morgen. False: tilbake til automatikken."""
        ts = time.time()
        self.lagret["hopp_til"] = bereder.neste_morgen(ts) if paa else 0
        self.db.lagre(self.nokkel, self.lagret)
        self._loggfor(ts, "varm nå" if paa else "automatikk på", self.lagret["hopp_til"] or None, "valgt på websiden")

    async def _styr(self, http: aiohttp.ClientSession, ts: float, s: dict):
        """Slå berederen av når bereder.py vil det, og på igjen etterpå. Andres valg respekteres."""
        if self.t.navn != "bereder":
            return
        l, rele, w = self.lagret, bool(s.get("output")), float(s.get("apower") or 0.0)
        o = self.vurdering.onske(ts, w)
        if o and o[1] != "ferie" and self.vurdering.bc["styring"] == "dryrun":
            if self.dryrun != o[1]:
                self._loggfor(ts, "ville slått av (dryrun)", o[0], bereder.TEKST[o[1]])
            self.dryrun, o = o[1], None
        elif not o:
            self.dryrun = None
        if ts < l.get("hopp_til", 0):
            o = None
        if l.get("av_til"):  # vi har slått den av
            siden = ts - l["av_ts"]
            if rele:
                if ts - l["sendt_ts"] < 60 and not l.get("paa_sendt"):
                    return  # Shellyen har ikke meldt av ennå
                if o and not l.get("paa_sendt") and s.get("source") not in ("timer", "init"):
                    l["hopp_til"] = bereder.neste_morgen(ts)
                    self._loggfor(ts, "slått på av noen", l["hopp_til"], "lar den være på til i morgen")
                for k in ("av_til", "av_ts", "av_grunn", "sendt_ts", "paa_sendt", "av_feil"):
                    l.pop(k, None)
                self.db.lagre(self.nokkel, l)
                return
            if o and o[1] != "ferie" and siden > bereder.MAKS_AV_T * 3600:
                l["hopp_til"] = ts + bereder.HVIL_T * 3600
                o = None
            if o and ts - l["sendt_ts"] > 15 and "timer_duration" not in s:
                l["hopp_til"] = bereder.neste_morgen(ts)  # uten sikring i Shellyen lar vi den heller stå på
                log.warning("berederen: Shellyen har ingen timer for å slå på igjen; slår på nå")
                o = None
            if o:
                if abs(o[0] - l["av_til"]) > 120 or o[1] != l["av_grunn"]:  # en annen grunn har tatt over, eller lengre/kortere tid
                    await self._sett_bereder(http, False, o[0] - ts + 30)
                    l.update(av_til=o[0], av_grunn=o[1], sendt_ts=ts)
                    self.db.lagre(self.nokkel, l)
                    self._loggfor(ts, "fortsatt av", o[0], bereder.TEKST[o[1]])
                return
            if ts > l["av_til"] + 600 and not l.get("av_feil"):
                l["av_feil"] = ts
                await varsel.send("Berederen ble ikke slått på igjen", "Tjenesten slo den av en stund, men releet er "
                                  "fortsatt av. Slå den på i Google Home.", "high", "warning", lenke_til="#vann")
            if not l.get("paa_sendt"):
                self._loggfor(ts, "på igjen", None, f"var av fra {time.strftime('%H:%M', time.localtime(l['av_ts']))}")
            l["paa_sendt"] = True
            self.db.lagre(self.nokkel, l)
            if self.vurdering.okt:
                self.vurdering.okt["sist"] = ts  # et opphold vi selv laget, skiller ikke to tappinger
            await self._sett_bereder(http, True)
        elif o and rele and o[0] - ts >= 120:
            l.update(av_til=o[0], av_ts=ts, av_grunn=o[1], sendt_ts=ts)
            self.db.lagre(self.nokkel, l)  # før kommandoen, så varselet om «uten strøm» ikke går
            try:
                await self._sett_bereder(http, False, o[0] - ts + 30)
                self._loggfor(ts, "av", o[0], bereder.TEKST[o[1]])
            except Exception as e:
                for k in ("av_til", "av_ts", "av_grunn", "sendt_ts"):
                    l.pop(k)
                l["hopp_til"] = ts + 1800
                self.db.lagre(self.nokkel, l)
                log.warning("berederen: fikk ikke slått av: %s", e)

    def _logg(self, ts: float, s: dict) -> bool:
        rele, w = bool(s.get("output")), float(s.get("apower") or 0.0)
        aktiv = w >= self.t.aktiv_w
        wh = (s.get("aenergy") or {}).get("total")
        kwh = sek = 0.0
        if self.forrige:
            sek = ts - self.forrige[0]
            if sek > 600:  # tjenesten eller Shellyen har vært borte: hullet tas ikke med
                sek = 0.0
            elif wh is not None:
                dwh = wh - self.forrige[1]
                kwh = (dwh if dwh >= 0 else w * sek / 3600) / 1000  # telleren nullstilles ved omstart
        self.forrige = (ts, wh) if wh is not None else None
        if self.vurdering:
            self.vurdering.maalt(ts, w, kwh, self.lagret.get("sist_aktiv", 0), self.lagret.get("sist_full", 0))
        self.db.x("INSERT INTO time_shelly VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(time, enhet) DO UPDATE SET "
                  "kwh = kwh + excluded.kwh, aktiv_sek = aktiv_sek + excluded.aktiv_sek, "
                  "rele_sek = rele_sek + excluded.rele_sek, maks_w = max(maks_w, excluded.maks_w)",
                  time_av(ts), self.t.navn, kwh, sek if aktiv else 0.0, sek if rele else 0.0, w)

        gammelt_rele = self.lagret.get("rele")
        self.lagret["rele"] = rele
        endret = gammelt_rele != rele
        if aktiv:
            self.lagret["sist_aktiv"] = ts
            self.stille_fra = None
            endret = True
        elif self.t.full and rele and w < FULL_W:
            self.stille_fra = self.stille_fra or ts
            if ts - self.stille_fra >= FULL_ETTER_SEK and self.lagret.get("sist_full", 0) < self.lagret.get("sist_aktiv", 0):
                self.lagret["sist_full"] = ts
                endret = True
        else:
            self.stille_fra = None
        if endret:
            self.db.lagre(self.nokkel, self.lagret)
        return gammelt_rele is True and not rele

    def _styring_status(self, ts: float, w: float) -> dict:
        l, modus = self.lagret, self.vurdering.bc["styring"]
        return {"av_til": l.get("av_til"), "av_grunn": bereder.TEKST.get(l.get("av_grunn")),
                # Kan berederen kuttes, trenger ikke bilen pause for å holde timen under grensen.
                "kan_kuttes": modus == "aktiv" and w >= bereder.AKTIV_W and ts >= l.get("hopp_til", 0),
                "styring": {"modus": modus, "manuell_til": l["hopp_til"] if ts < l.get("hopp_til", 0) else None,
                            "logg": [dict(x) for x in self.db.alle("SELECT * FROM bereder_logg ORDER BY ts DESC LIMIT 15")]}}

    def publiser(self, ts: float, s: dict):
        w = float(s.get("apower") or 0.0)
        setattr(self.tilstand, self.t.navn, {
            "ts": ts, "rele": bool(s.get("output")), "effekt_w": round(w), "aktiv": w >= self.t.aktiv_w,
            "spenning": s.get("voltage"), "kilde": s.get("source"),
            "sist_aktiv": self.lagret.get("sist_aktiv"), "sist_full": self.lagret.get("sist_full") if self.t.full else None,
            "feil": s.get("errors") or [],
            **(self._styring_status(ts, w) if self.vurdering else {}),
        })

    async def _sjekk_stopp(self, ts: float, s: dict):
        if not self.t.stopp_min:
            return
        rele, w = bool(s.get("output")), float(s.get("apower") or 0.0)
        stille = rele and w < self.t.aktiv_w and ts - self.lagret.get("sist_aktiv", ts) >= self.t.stopp_min * 60
        if stille and not self.lagret.get("stopp_varslet"):
            self.lagret["stopp_varslet"] = ts
            self.db.lagre(self.nokkel, self.lagret)
            log.warning("%s: står stille med releet på (%.0f W)", self.t.navn, w)
            await varsel.send(f"{self.t.tittel} har stoppet",
                              f"Releet er på og det er strøm, men {self.t.tittel.lower()} har ikke gått på "
                              f"{round((ts - self.lagret.get('sist_aktiv', ts)) / 60)} min ({w:.0f} W). "
                              "Sjekk panelet (f.eks. feilkode E02: for lite vannstrøm, tett filter, luft eller is).",
                              "high", "warning", lenke_til="#vann")
        elif not stille and w >= self.t.aktiv_w and self.lagret.pop("stopp_varslet", None):
            self.db.lagre(self.nokkel, self.lagret)
            await varsel.send(f"{self.t.tittel} går igjen", f"{self.t.tittel} trekker strøm igjen ({w:.0f} W).",
                              "default", "white_check_mark", lenke_til="#vann")

    async def oppdater(self, http: aiohttp.ClientSession):
        ts = time.time()
        try:
            s = await self.les(http)
        except Exception:
            self.forrige = None
            if ts - self.sist_svar >= BORTE_VARSEL_SEK and not self.lagret.get("borte_varslet"):
                self.lagret["borte_varslet"] = ts
                self.db.lagre(self.nokkel, self.lagret)
                await varsel.send(f"{self.t.tittel}: Shellyen svarer ikke",
                                  f"Ingen svar på {round((ts - self.sist_svar) / 60)} min. Strømbrudd på kursen, eller "
                                  "wifi-trøbbel? Sjekk at apparatet går.", "high", "warning", lenke_til="#vann")
            raise
        self.sist_svar = ts
        if self.lagret.pop("borte_varslet", None):
            self.db.lagre(self.nokkel, self.lagret)
            await varsel.send(f"{self.t.tittel}: Shellyen svarer igjen",
                              "Releet er " + ("på." if s.get("output") else "AV – apparatet står uten strøm."),
                              "default", "white_check_mark", lenke_til="#vann")
        slatt_av = self._logg(ts, s) and not self.lagret.get("av_til")
        await self._styr(http, ts, s)
        self.publiser(ts, s)
        await self._sjekk_stopp(ts, s)
        if slatt_av:
            hvem = {"matter": "fra Google Home/Matter", "init": "etter en omstart av Shellyen", "button": "med knappen",
                    "WS_in": "fra Shelly-appen eller nettsiden", "HTTP_in": "fra nettsiden"}.get(s.get("source"), "")
            log.warning("%s: releet ble slått av (%s)", self.t.navn, s.get("source"))
            await varsel.send(f"{self.t.tittel} er uten strøm",
                              f"Shelly-releet ble slått av {hvem}".rstrip() + ". Tjenesten slår det ikke på igjen; "
                              "slå det på i Google Home eller Shelly-appen hvis det ikke var meningen.", "high", "warning", lenke_til="#vann")
        b = getattr(self.tilstand, self.t.navn)
        self.kilde.ok(f"i gang, {b['effekt_w']} W" if b["aktiv"] else "releet er på, står stille" if b["rele"]
                      else f"av: {b['av_grunn']}" if b.get("av_til") else "releet er AV")


def historikk(db: DB, enhet: str, til: int) -> list[list]:
    """Siste 48 timer: [[time, kWh, minutter i gang], …]."""
    return [[r["time"], round(r["kwh"], 3), round(r["aktiv_sek"] / 60)]
            for r in db.alle("SELECT * FROM time_shelly WHERE enhet = ? AND time >= ? ORDER BY time",
                             enhet, til - HISTORIKK_TIMER * 3600)]


def _flytt_gammel_tabell(db: DB):
    if db.en("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'time_bereder'"):
        db.x("INSERT OR IGNORE INTO time_shelly SELECT time, 'bereder', kwh, varme_sek, rele_sek, maks_w FROM time_bereder")
        db.x("DROP TABLE time_bereder")
    gml = db.hent("bereder")
    if gml is not None:
        db.lagre("shelly_bereder", {**db.hent("shelly_bereder", {}), "sist_aktiv": gml.get("sist_varmet"),
                                    "sist_full": gml.get("sist_full")})
        db.lagre("bereder", None)


async def kjor(cfg: dict, db: DB, tilstand: Tilstand, http=None):
    _flytt_gammel_tabell(db)
    releer = [Rele(cfg, db, tilstand, t) for t in TYPER]
    for r in releer:
        if not r.adresse:
            r.kilde.info = f"ikke satt opp (LADING_{r.t.navn.upper()}_ADRESSE i .env)"
    releer = [r for r in releer if r.adresse]
    aktive.update({r.t.navn: r for r in releer})
    if not releer:
        await asyncio.Event().wait()  # oppgaven må ikke avslutte, da stopper hele tjenesten
    passord = cfg["hemmelig"].get("SHELLY_PASSORD", "")
    feil = {r.t.navn: 0 for r in releer}
    async with contextlib.AsyncExitStack() as stakk:
        # Egen økt per Shelly: digest-innloggingen husker utfordringen fra én vert.
        okter = {r.t.navn: await stakk.enter_async_context(aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=8),
            middlewares=(aiohttp.DigestAuthMiddleware("admin", passord),) if passord else ())) for r in releer}
        while True:
            for r in releer:
                try:
                    await r.oppdater(okter[r.t.navn])
                    feil[r.t.navn] = 0
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    feil[r.t.navn] += 1
                    r.kilde.feilet(e)
                    if feil[r.t.navn] in (1, 30) or feil[r.t.navn] % 360 == 0:
                        log.warning("%s: %s", r.t.navn, e)
            await asyncio.sleep(SJEKK_SEK)
