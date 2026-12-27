"""Ventilasjonsvifter med varmegjenvinning (Flexit Roomie Dual WiFi V2 = Blauberg Vento Expert V.2), lest lokalt.

Protokollen er Blauberg Vento sin UDP-protokoll på port 4000 (samme som Home Assistant-integrasjonene bruker).
Ved master/slave er bare masteren på nettet; slaven følger den trådløst.

Varsler hvis viften stopper, slås av, gir alarm, slutter å svare eller trenger filterbytte. Gir råd om drift ut fra
fukt inne (avfukteren i samme rom, ellers viftens sensor) og ute (Open-Meteo): kald uteluft holder lite vann, så da
tørker ventilasjon; fuktig, mild uteluft gjør det motsatte.

Styring ([vifte] styring = av / dryrun / aktiv): følger rådet (modus og styrke) når det har holdt seg i
STABIL_SEK og det er MIN_MELLOM_SEK siden forrige endring. Endrer noen viften selv (app, panel, fjernkontroll),
holdes styringen unna i MANUELL_SEK; den rører heller ikke viften når den er av, eller under boost, natt- eller
festmodus. Alt logges i vifte_logg, også det den ville gjort i dryrun.

Manuelt valg (POST /api/vifte): modus og styrke settes med en gang og gjelder i et antall timer, eller til
automatikken slås på igjen. Virker også når styring er av.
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
STABIL_SEK = 600          # rådet må ha vært det samme så lenge før det følges
MIN_MELLOM_SEK = 1800     # minst så lenge mellom endringer
MANUELL_SEK = 4 * 3600    # så lenge styringen holder seg unna etter en manuell endring
MODUS_KODE = {"ventilasjon": 0, "varmegjenvinning": 1, "tilluft": 2}
HAST_KODE = {"lav": 1, "middels": 2, "høy": 3}
MAKS_MANUELL_TIMER = 14 * 24
TORR_RF, FUKTIG_RF = 55, 60   # tørt nok ved 55 % eller mindre, og det gjelder til fukten når 60 %
_aktiv: "Vifte | None" = None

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


async def skriv(adresse: str, enhet_id: str, passord: str, verdier: dict[int, int]) -> dict:
    """Skriv parametre (én byte hver) og les svaret (funksjon 0x03: skriv med svar)."""
    data = bytes([0xFD, 0xFD, 0x02, len(enhet_id)]) + enhet_id.encode() + bytes([len(passord)]) + passord.encode()
    data += bytes([0x03]) + b"".join(bytes([p, v]) for p, v in verdier.items())
    cs = sum(data[2:]) & 0xFFFF
    loop = asyncio.get_running_loop()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setblocking(False)
    try:
        await loop.sock_connect(s, (adresse, PORT))
        await loop.sock_sendall(s, data + bytes([cs & 0xFF, cs >> 8]))
        d = await asyncio.wait_for(loop.sock_recv(s, 1024), 3)
    finally:
        s.close()
    return _tolk(d)


def absolutt_fukt(temp: float, rf: float) -> float:
    """g vann per m³ luft (Magnus-formelen)."""
    es = 6.112 * math.exp(17.67 * temp / (temp + 243.5))
    return es * rf * 2.1674 / (273.15 + temp)


def raad(inne_t: float | None, inne_rf: float | None, ute_t: float | None, ute_rf: float | None,
         forrige: dict | None = None) -> dict | None:
    """Anbefalt drift for å holde fukten nede, med begrunnelse. None uten nok data.

    `forrige` er forrige råd. Grensene har slingringsmonn ut fra det, ellers skifter viften styrke hver gang
    avfukteren slår seg av og på (den svinger noen prosentpoeng rundt sitt eget mål).
    """
    if None in (inne_t, inne_rf, ute_t, ute_rf):
        return None
    ah_inne, ah_ute = absolutt_fukt(inne_t, inne_rf), absolutt_fukt(ute_t, ute_rf)
    diff = ah_inne - ah_ute
    grunnlag = (f"inne {inne_t:.0f} °C og {inne_rf:.0f} % ({ah_inne:.1f} g/m³), "
                f"ute {ute_t:.0f} °C og {ute_rf:.0f} % ({ah_ute:.1f} g/m³)").replace(".", ",")
    f = forrige or {}
    sone = f.get("sone")
    if inne_rf <= TORR_RF or (sone == "tørr" and inne_rf < FUKTIG_RF):
        sone, r = "tørr", ("varmegjenvinning", "lav", "fukten er lav nok; lav styrke med gjenvinning sparer varme")
    elif diff >= (0.7 if sone == "høy" else 1.0):
        sone = "høy"
        if ute_t < (4 if f.get("modus") == "ventilasjon" else 5):
            r = ("varmegjenvinning", "høy", "uteluften er tørr og kald: høy styrke tørker, gjenvinning holder på varmen")
        else:
            r = ("ventilasjon", "høy", "uteluften er tørrere: mer luftutskifting tørker kjelleren")
    elif diff <= (0.5 if sone == "lav" else 0.3):
        sone, r = "lav", ("varmegjenvinning", "lav",
                          "uteluften er omtrent like fuktig eller fuktigere: ventilasjon hjelper ikke, la avfukteren ta det")
    else:
        sone, r = "middels", ("varmegjenvinning", "middels", "uteluften er bare litt tørrere: moderat ventilasjon")
    return {"modus": r[0], "hastighet": r[1], "grunn": r[2], "grunnlag": grunnlag, "sone": sone,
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
        self.styring = str(vc.get("styring") or "av").strip().lower()
        # satt {modus, hast, ts}, onske {modus, hast, fra}, sist_endret, manuell_til, laast (manuelt til videre), raad
        self.st = db.hent("vifte_styring", {})
        self.http: aiohttp.ClientSession | None = None
        self.laas = asyncio.Lock()

    def _manuell(self, ts: float) -> bool:
        return bool(self.st.get("laast")) or ts < self.st.get("manuell_til", 0)

    async def velg(self, modus: str, hastighet: str, timer: float | None):
        """Manuelt valg fra websiden: gjelder i `timer` timer, eller til automatikken slås på igjen (None)."""
        if modus not in MODUS_KODE or hastighet not in HAST_KODE:
            raise ValueError(f"modus må være {'/'.join(MODUS_KODE)} og hastighet {'/'.join(HAST_KODE)}")
        if timer is not None and (isinstance(timer, bool) or not isinstance(timer, (int, float))
                                  or not 0 < timer <= MAKS_MANUELL_TIMER):
            raise ValueError(f"timer må være 1–{MAKS_MANUELL_TIMER}, eller null (til videre)")
        async with self.laas:
            b = self.tilstand.vifte or {}
            if b and not b.get("paa"):
                raise ValueError("viften er slått av; slå den på i Flexit-appen eller på panelet først")
            m, h, ts = MODUS_KODE[modus], HAST_KODE[hastighet], time.time()
            try:
                await skriv(self.adresse, self.enhet_id, self.passord, {0xB7: m, 0x02: h})
            except Exception as e:
                raise RuntimeError("viften svarte ikke, så valget er ikke gjort") from e
            self.st.update(satt={"modus": m, "hast": h, "ts": ts}, sist_endret=ts, laast=timer is None,
                           manuell_til=ts + timer * 3600 if timer is not None else 0, onske=None)
            self.db.lagre("vifte_styring", self.st)
            self._loggfor(ts, "manuelt valg", f"{b.get('modus', '')} {b.get('hastighet', '')}".strip(), f"{modus} {hastighet}",
                          "valgt på websiden, " + ("til automatikken slås på igjen" if timer is None else f"i {timer:g} {'time' if timer == 1 else 'timer'}"), True)
        await self.oppdater(self.http)

    async def automatikk(self):
        """Avslutt manuelt valg, og følg gjeldende råd med en gang."""
        async with self.laas:
            r = (self.tilstand.vifte or {}).get("raad")
            self.st.update(laast=False, manuell_til=0, satt=None, sist_endret=0,
                           onske={"modus": MODUS_KODE[r["modus"]], "hast": HAST_KODE[r["hastighet"]], "fra": 0} if r else None)
            self.db.lagre("vifte_styring", self.st)
            self._loggfor(time.time(), "automatikk på", "", "", "valgt på websiden", True)
        await self.oppdater(self.http)

    def _loggfor(self, ts: float, handling: str, fra: str, til: str, grunn: str, utfort: bool):
        self.db.x("INSERT INTO vifte_logg VALUES (?, ?, ?, ?, ?, ?)", ts, handling, fra, til, grunn, int(utfort))
        log.info("vifte: %s %s → %s (%s)", handling, fra, til, grunn)

    async def _styr(self, ts: float, s: dict, raad_: dict | None):
        if self.styring not in ("aktiv", "dryrun"):
            return
        naa_m, naa_h = s.get("modus"), s.get("hastighet")
        navn = lambda m, h: f"{MODUSER.get(m, m)} {HASTIGHETER.get(h, h)}"
        satt = self.st.get("satt")
        # Manuell endring: viften står annerledes enn vi satte den (og det er ikke rett etter at vi satte den).
        if satt and ts - satt["ts"] > 90 and (naa_m, naa_h) != (satt["modus"], satt["hast"]):
            self.st.update(manuell_til=max(self.st.get("manuell_til", 0), ts + MANUELL_SEK), satt=None)
            self._loggfor(ts, "manuell endring", navn(satt["modus"], satt["hast"]), navn(naa_m, naa_h),
                          "endret i Flexit-appen eller på panelet; automatikken venter", False)
        try:
            if not raad_ or not s.get("paa") or s.get("boost") or s.get("timer") or self._manuell(ts):
                return
            m, h = MODUS_KODE[raad_["modus"]], HAST_KODE[raad_["hastighet"]]
            onske = self.st.get("onske") or {}
            if (onske.get("modus"), onske.get("hast")) != (m, h):
                self.st["onske"] = {"modus": m, "hast": h, "fra": ts}
                return
            if (naa_m, naa_h) == (m, h) or ts - onske["fra"] < STABIL_SEK \
                    or ts - self.st.get("sist_endret", 0) < MIN_MELLOM_SEK:
                return
            grunn = f"{raad_['grunn']} ({raad_['grunnlag']})"
            if self.styring == "aktiv":
                await skriv(self.adresse, self.enhet_id, self.passord, {0xB7: m, 0x02: h})
                self.st["satt"] = {"modus": m, "hast": h, "ts": ts}
            self.st["sist_endret"] = ts
            self._loggfor(ts, "endret" if self.styring == "aktiv" else "ville endret (dryrun)",
                          navn(naa_m, naa_h), navn(m, h), grunn, self.styring == "aktiv")
        finally:
            self.db.lagre("vifte_styring", self.st)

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
        self.http = http
        async with self.laas:
            await self._oppdater(http)

    async def _oppdater(self, http: aiohttp.ClientSession):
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
                                  "Strømbrudd eller wifi-trøbbel? Sjekk at den går.", "high", "warning", lenke_til="#klima")
            raise
        self.sist_svar = ts
        if "borte" in self.lagret.get("varslet", []):
            self._varslet("borte", False)
            await varsel.send("Ventilasjonen svarer igjen", "Viften i kjelleren svarer igjen.", "default", "white_check_mark", lenke_til="#klima")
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
                          (self.ute or {}).get("temp"), (self.ute or {}).get("rf"), self.st.get("raad"))}
        if b["raad"]:
            self.st["raad"] = {k: b["raad"][k] for k in ("sone", "modus")}
        try:
            await self._styr(ts, s, b["raad"])
        except Exception as e:
            log.warning("vifte: styring feilet: %s", e)
            self._loggfor(ts, "feil", "", "", str(e)[:200], False)
        b["styring"] = {"modus": self.styring, "manuell": self._manuell(ts), "til_videre": bool(self.st.get("laast")),
                        "manuell_til": self.st.get("manuell_til") if ts < self.st.get("manuell_til", 0) and not self.st.get("laast") else None,
                        "logg": [dict(x) for x in self.db.alle("SELECT * FROM vifte_logg ORDER BY ts DESC LIMIT 15")]}
        self.tilstand.vifte = b
        self._logg(ts, s, rom_rf)
        if self._varslet("av", not b["paa"]):
            await varsel.send("Ventilasjonen er slått av", "Viften i kjelleren står av. Slå den på i appen eller på "
                              "panelet hvis det ikke var meningen; den holder fukten nede.", "high", "warning", lenke_til="#klima")
        if self._varslet("stopp", stopp):
            await varsel.send("Ventilasjonen har stoppet", "Viften i kjelleren er på, men viftemotorene går ikke.",
                              "high", "warning", lenke_til="#klima")
        if self._varslet("alarm", bool(b["alarm"])):
            await varsel.send("Ventilasjonen melder feil", f"Viften i kjelleren gir {b['alarm']}. Sjekk panelet.",
                              "high", "warning", lenke_til="#klima")
        if self._varslet("filter", b["bytt_filter"]):
            await varsel.send("Ventilasjonen: bytt filter", "Viften i kjelleren melder at filteret bør byttes "
                              "eller rengjøres.", "default", "wrench", lenke_til="#klima")
        self.kilde.ok(("av" if not b["paa"] else "stoppet!" if stopp else f"{b['modus']}, {b['hastighet']}")
                      + (f", {b['fukt']} %" if b["fukt"] is not None else ""))


async def velg(d: dict):
    """Fra POST /api/vifte: {"auto": true} eller {"modus", "hastighet", "timer": tall eller null}."""
    if _aktiv is None:
        raise ValueError("viften er ikke satt opp")
    if d.get("auto") is True:
        await _aktiv.automatikk()
    else:
        await _aktiv.velg(d.get("modus"), d.get("hastighet"), d.get("timer"))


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
    global _aktiv
    v = _aktiv = Vifte(cfg, db, tilstand)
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
