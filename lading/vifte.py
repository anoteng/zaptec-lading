"""Ventilasjonsvifter med varmegjenvinning (Flexit Roomie Dual WiFi V2 = Blauberg Vento Expert V.2), lest lokalt.

Protokollen er Blauberg Vento sin UDP-protokoll på port 4000 (samme som Home Assistant-integrasjonene bruker).
Ved master/slave er bare masteren på nettet; slaven følger den trådløst.

Bare avlesing: tjenesten styrer ikke viftene, men varsler hvis de stopper, slås av, gir alarm, slutter å svare eller
trenger filterbytte. Den gir også råd om drift ut fra fukt inne (viftens sensor og avfukteren i samme rom) og ute
(Open-Meteo): kald uteluft holder lite vann, så da tørker ventilasjon; fuktig, mild uteluft gjør det motsatte.
"""
import asyncio
import logging
import math
import socket
import time

import aiohttp

from . import varsel
from .db import DB
from .tid import time_av
from .tilstand import Tilstand

log = logging.getLogger("lading.vifte")
PORT = 4000
SJEKK_SEK = 60
BORTE_VARSEL_SEK = 600
UTE_SEK = 1800
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"

# Parameter → (navn, antall byte). Lengden står i svaret, men brukes til tolking av noen felt.
PARAMETRE = {0x01: "paa", 0x02: "hastighet", 0x06: "boost", 0x07: "timer", 0x0F: "fukt_auto", 0x19: "fukt_grense",
             0x25: "fukt", 0x44: "manuell_hast", 0x4A: "rpm1", 0x4B: "rpm2", 0x83: "alarm", 0x88: "bytt_filter",
             0xB7: "modus", 0xB9: "type"}
MODUSER = {0: "ventilasjon", 1: "varmegjenvinning", 2: "tilluft"}
HASTIGHETER = {1: "lav", 2: "middels", 3: "høy", 255: "manuell"}
ALARMER = {0: None, 1: "alarm", 2: "advarsel"}


def _pakke(enhet_id: bytes, passord: bytes, params) -> bytes:
    data = bytes([0xFD, 0xFD, 0x02, len(enhet_id)]) + enhet_id + bytes([len(passord)]) + passord + bytes([0x01])
    data += bytes(params)
    cs = sum(data[2:]) & 0xFFFF
    return data + bytes([cs & 0xFF, cs >> 8])


def _tolk(d: bytes) -> dict:
    if len(d) < 8 or d[:2] != b"\xfd\xfd":
        raise ValueError("ukjent svar")
    if (sum(d[2:-2]) & 0xFFFF) != int.from_bytes(d[-2:], "little"):
        raise ValueError("feil sjekksum")
    i = 4 + d[3]
    i += 1 + d[i]
    i += 1  # funksjon
    ut, lengde = {}, 1
    while i < len(d) - 2:
        b = d[i]
        if b == 0xFE:
            lengde, p, i = d[i + 1], d[i + 2], i + 3
        elif b == 0xFD:
            i += 2
            continue
        elif b == 0xFF:
            i += 2
            continue
        else:
            p, i = b, i + 1
        ut[PARAMETRE.get(p, hex(p))] = int.from_bytes(d[i:i + lengde], "little")
        i += lengde
        lengde = 1
    return ut


async def les(adresse: str, enhet_id: str, passord: str) -> dict:
    """Les status fra viften (UDP, ett spørsmål og ett svar)."""
    loop = asyncio.get_running_loop()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setblocking(False)
    try:
        await loop.sock_connect(s, (adresse, PORT))
        await loop.sock_sendall(s, _pakke(enhet_id.encode(), passord.encode(), PARAMETRE))
        d = await asyncio.wait_for(loop.sock_recv(s, 1024), 3)
    finally:
        s.close()
    return _tolk(d)


def absolutt_fukt(temp: float, rf: float) -> float:
    """g vann per m³ luft (Magnus-formelen)."""
    es = 6.112 * math.exp(17.67 * temp / (temp + 243.5))
    return es * rf * 2.1674 / (273.15 + temp)


def raad(inne_t: float | None, inne_rf: float | None, ute_t: float | None, ute_rf: float | None) -> dict | None:
    """Anbefalt drift for å holde fukten nede, med begrunnelse. None uten nok data."""
    if None in (inne_t, inne_rf, ute_t, ute_rf):
        return None
    ah_inne, ah_ute = absolutt_fukt(inne_t, inne_rf), absolutt_fukt(ute_t, ute_rf)
    diff = ah_inne - ah_ute
    grunnlag = (f"inne {inne_t:.0f} °C og {inne_rf:.0f} % ({ah_inne:.1f} g/m³), "
                f"ute {ute_t:.0f} °C og {ute_rf:.0f} % ({ah_ute:.1f} g/m³)").replace(".", ",")
    if inne_rf <= 55:
        r = ("varmegjenvinning", "lav", "fukten er lav nok; lav styrke med gjenvinning sparer varme")
    elif diff >= 1.0:
        if ute_t < 5:
            r = ("varmegjenvinning", "høy", "uteluften er tørr og kald: høy styrke tørker, gjenvinning holder på varmen")
        else:
            r = ("ventilasjon", "høy", "uteluften er tørrere: mer luftutskifting tørker kjelleren")
    elif diff <= 0.3:
        r = ("varmegjenvinning", "lav", "uteluften er like fuktig eller fuktigere: ventilasjon hjelper ikke, la avfukteren ta det")
    else:
        r = ("varmegjenvinning", "middels", "uteluften er bare litt tørrere: moderat ventilasjon")
    return {"modus": r[0], "hastighet": r[1], "grunn": r[2], "grunnlag": grunnlag,
            "ah_inne": round(ah_inne, 1), "ah_ute": round(ah_ute, 1)}


class Vifte:
    def __init__(self, cfg: dict, db: DB, tilstand: Tilstand):
        vc = cfg["vifte"]
        self.adresse, self.enhet_id = vc["adresse"].strip(), vc["id"].strip()
        self.passord = cfg["hemmelig"].get("VIFTE_PASSORD", "1111")
        self.posisjon = str(cfg.get("vaer", {}).get("posisjon") or "").strip()
        self.cfg, self.db, self.tilstand = cfg, db, tilstand
        self.kilde = tilstand.kilder["vifte"]
        self.lagret = db.hent("vifte", {})   # sist_ok, varslet (sett med varselnøkler)
        self.sist_svar = time.time()
        self.ute: dict | None = None
        self.sist_ute = 0.0

    def _varslet(self, nokkel: str, aktiv: bool) -> bool:
        """True første gang en tilstand blir aktiv (så varselet sendes én gang); nullstilles når den går over."""
        v = set(self.lagret.get("varslet", []))
        ny = aktiv and nokkel not in v
        if aktiv:
            v.add(nokkel)
        else:
            v.discard(nokkel)
        if sorted(v) != sorted(self.lagret.get("varslet", [])):
            self.lagret["varslet"] = sorted(v)
            self.db.lagre("vifte", self.lagret)
        return ny

    async def _hent_ute(self, http: aiohttp.ClientSession):
        if not self.posisjon or time.time() - self.sist_ute < UTE_SEK:
            return
        b, l = (float(x) for x in self.posisjon.split(","))
        params = {"latitude": f"{b:.2f}", "longitude": f"{l:.2f}", "current": "temperature_2m,relative_humidity_2m"}
        async with http.get(OPEN_METEO, params=params, timeout=aiohttp.ClientTimeout(total=20)) as r:
            r.raise_for_status()
            c = (await r.json())["current"]
        self.ute = {"temp": c["temperature_2m"], "rf": c["relative_humidity_2m"]}
        self.sist_ute = time.time()

    def _avfukter(self) -> dict | None:
        t = self.tilstand.tuya or {}
        return next((e for e in t.get("enheter", []) if e.get("type") == "avfukter" and e.get("online")), None)

    def _logg(self, ts: float, s: dict, inne_rf: float | None):
        self.db.x("INSERT INTO time_vifte VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT(time) DO UPDATE SET "
                  "fukt = (COALESCE(fukt, 0) * n + COALESCE(excluded.fukt, 0)) / (n + 1), "
                  "fukt_rom = (COALESCE(fukt_rom, 0) * n + COALESCE(excluded.fukt_rom, 0)) / (n + 1), "
                  "hastighet = (hastighet * n + excluded.hastighet) / (n + 1), "
                  "i_gang = (i_gang * n + excluded.i_gang) / (n + 1), n = n + 1",
                  time_av(ts), s.get("fukt"), inne_rf, s.get("hastighet") if s.get("hastighet") in (1, 2, 3) else 0,
                  1.0 if s.get("paa") and (s.get("rpm1") or 0) > 0 else 0.0)

    async def oppdater(self, http: aiohttp.ClientSession):
        ts = time.time()
        try:
            await self._hent_ute(http)
        except Exception as e:
            log.info("vifte: uteluft fra Open-Meteo: %s", e)
        try:
            s = await les(self.adresse, self.enhet_id, self.passord)
        except Exception:
            if ts - self.sist_svar >= BORTE_VARSEL_SEK and self._varslet("borte", True):
                await varsel.send("Ventilasjonen svarer ikke",
                                  f"Viften i kjelleren har ikke svart på {round((ts - self.sist_svar) / 60)} min. "
                                  "Strømbrudd eller wifi-trøbbel? Sjekk at den går.", "high", "warning")
            raise
        self.sist_svar = ts
        if "borte" in self.lagret.get("varslet", []):
            self._varslet("borte", False)
            await varsel.send("Ventilasjonen svarer igjen", "Viften i kjelleren svarer igjen.", "default", "white_check_mark")
        avf = self._avfukter()
        rom_t, rom_rf = (avf or {}).get("temp"), (avf or {}).get("fukt")
        stopp = bool(s.get("paa")) and not s.get("rpm1") and not s.get("rpm2")
        b = {"ts": ts, "paa": bool(s.get("paa")), "modus": MODUSER.get(s.get("modus"), s.get("modus")),
             "hastighet": HASTIGHETER.get(s.get("hastighet"), s.get("hastighet")), "boost": bool(s.get("boost")),
             "fukt": s.get("fukt"), "fukt_auto": bool(s.get("fukt_auto")), "fukt_grense": s.get("fukt_grense"),
             "rpm": [s.get("rpm1"), s.get("rpm2")], "alarm": ALARMER.get(s.get("alarm"), s.get("alarm")),
             "bytt_filter": bool(s.get("bytt_filter")), "stoppet": stopp,
             "rom": {"temp": rom_t, "fukt": rom_rf, "kilde": avf.get("navn") if avf else None},
             "ute": self.ute,
             "raad": raad(rom_t, rom_rf if rom_rf is not None else s.get("fukt"),
                          (self.ute or {}).get("temp"), (self.ute or {}).get("rf"))}
        self.tilstand.vifte = b
        self._logg(ts, s, rom_rf)
        if self._varslet("av", not b["paa"]):
            await varsel.send("Ventilasjonen er slått av", "Viften i kjelleren står av. Slå den på i appen eller på "
                              "panelet hvis det ikke var meningen; den holder fukten nede.", "high", "warning")
        if self._varslet("stopp", stopp):
            await varsel.send("Ventilasjonen har stoppet", "Viften i kjelleren er på, men viftemotorene går ikke.",
                              "high", "warning")
        if self._varslet("alarm", bool(b["alarm"])):
            await varsel.send("Ventilasjonen melder feil", f"Viften i kjelleren gir {b['alarm']}. Sjekk panelet.",
                              "high", "warning")
        if self._varslet("filter", b["bytt_filter"]):
            await varsel.send("Ventilasjonen: bytt filter", "Viften i kjelleren melder at filteret bør byttes "
                              "eller rengjøres.", "default", "wrench")
        self.kilde.ok(("av" if not b["paa"] else "stoppet!" if stopp else f"{b['modus']}, {b['hastighet']}")
                      + (f", {b['fukt']} %" if b["fukt"] is not None else ""))


def historikk(db: DB, til: int, timer: int = 48) -> list[list]:
    """Siste døgn: [[time, fukt (viften), fukt (rommet), hastighet, andel i gang], …]."""
    return [[r["time"], r["fukt"] and round(r["fukt"]), r["fukt_rom"] and round(r["fukt_rom"]),
             round(r["hastighet"], 1), round(r["i_gang"], 2)]
            for r in db.alle("SELECT * FROM time_vifte WHERE time >= ? ORDER BY time", til - timer * 3600)]


async def kjor(cfg: dict, db: DB, tilstand: Tilstand, http: aiohttp.ClientSession):
    kilde = tilstand.kilder["vifte"]
    vc = cfg.get("vifte") or {}
    if not (vc.get("adresse") or "").strip() or not (vc.get("id") or "").strip():
        kilde.info = "ikke satt opp (LADING_VIFTE_ADRESSE og LADING_VIFTE_ID i .env)"
        await asyncio.Event().wait()  # oppgaven må ikke avslutte, da stopper hele tjenesten
    v = Vifte(cfg, db, tilstand)
    feil = 0
    while True:
        try:
            await v.oppdater(http)
            feil = 0
        except asyncio.CancelledError:
            raise
        except Exception as e:
            feil += 1
            kilde.feilet(e)
            if feil in (1, 30) or feil % 360 == 0:
                log.warning("vifte: %s", e)
        await asyncio.sleep(SJEKK_SEK)
