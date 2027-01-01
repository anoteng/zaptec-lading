"""Styring av ladingen: plan (hvilke timer), effektvakt (hvor mye strøm) og utførelse mot Zaptec.

Modus i config.toml [styring]:
  av      – styringen kjører ikke
  dryrun  – regner og logger hva den ville gjort, sender ingen kommandoer
  aktiv   – sender kommandoer til laderen (pause/gjenoppta og tilgjengelig strøm)

Overstyring fra websiden (lagres i databasen): auto, lad_naa, pause, timer (N timer i dette vinduet) og
batteri (batteriprosent nå og mål; antall timer regnes ut av energibehovet og den vanlige ladefarten).

Batteriprosenten huskes til bilen kobles fra, også etter at overstyringen er ute (ved avreise, eller når noen
velger «auto»). Står bilen fortsatt i laderen, har den ikke kjørt, så anslaget gjelder og vanlig døgnbehov
brukes ikke.

Langtur (innstilling «langtur»): lad til 100 % før neste avreise, med større reserve i planen. Nivået er et anslag
mens bilen lader (den sover da), så ved 100 % er det bilen selv som avgjør når den er full. Avsluttes når bilen
kjører, så neste natt gjelder det vanlige målet igjen.

Etterslep: er målet ikke nådd ved avreise, og bilen fortsatt står i laderen, lades det videre til målet er nådd
(også på dagtariff, men aldri over effektvakta).

Forvarming: melder OBD-modulen at bilen er i gang mens den står i laderen (den kan ikke kjøre da), forvarmer den.
Da gjenopptas laderen med lav strøm (forvarm_strom, og aldri over effektvakta), så varmen tas fra nettet og ikke
fra batteriet, også om bilen er full eller vi er utenfor ladetimene. Manuell pause gjelder likevel.

Annen bil i laderen (gjest.py): lades med en gang til den er full eller kobles fra, uansett vår bils plan og nivå.

Bilen full: stopper bilen ladingen selv (eller trekker nesten ingenting over tid) etter å ha ladet i denne
tilkoblingen, lagres det i databasen. Da lar styringen laderen være (ingen gjenopptak eller pause, bare
effektvakta begrenser strømmen) til bilen kobles fra, eller «Lad nå»/egendefinert antall timer velges.
"""
import asyncio
import datetime as dt
import json
import logging
import math
import time

import aiohttp

from . import gjest, plan, status, tariff, varsel
from .db import DB
from .tid import lokal, maanedstart, naa, time_av
from .tilstand import Tilstand
from .zaptec import Zaptec

log = logging.getLogger("lading.styring")
PAUSE, GJENOPPTA = 506, 507
TICK = 15
OVERSTYRINGER = ("auto", "lad_naa", "pause", "timer", "batteri")
FERDIG = "bil_ferdig"
ANSLAG = "batteri_anslag"  # sist innlagte batteriprosent; gjelder til bilen kobles fra
LANGTUR = "langtur"        # {dato, satt, maal, hev?}: lad til maal før avreise denne datoen
ETTERSLEP = "etterslep"    # {avreise, maal}: målet var ikke nådd ved avreise, lad videre
VINDU = "ladevindu"        # siste {avreise, maal, trenger, onsket}: for å se om målet var nådd ved avreise
LANGTUR_MAAL = 100
LANGTUR_MIN_TIMER = 3      # nærmere avreise enn dette gjelder knappen neste dag
LANGTUR_REISE_TIMER = 6    # kobles bilen fra så kort før avreise (eller etter), regnes turen som startet
LANGTUR_UTLOP_TIMER = 12   # så lenge etter avreise venter vi på at bilen kobles til
KOBLE_TIL_TIMER = 10       # varsle så lenge før avreise hvis bilen ikke er koblet til før en langtur
REST_KWH = 1.0             # mangler det mindre enn dette når ladingen står, startes den ikke igjen (gir bare flere stopp)
SISTE_MIN = 5              # så sent i timen holdes strømmen uendret så lenge timen ikke går over grensen
FULL_REST_KWH = 1.0        # mot 100 % planlegges alltid minst så mye til bilen selv sier at den er full
FERDIG_MIN = 10       # bilen har stått stoppet av seg selv så lenge (ikke pauset av oss)
TRIKLE_MIN = 30       # eller trukket under TRIKLE_KW så lenge, selv om den har fått lade
TRIKLE_KW = 0.5
MIN_OKT_KWH = 0.5     # bilen må ha ladet litt i denne tilkoblingen
FART_MIN_KWH = 3.0    # timer med minst så mye lading brukes til å finne vanlig ladefart
FART_DAGER = 60
PROFIL_DAGER = 14     # husets forbruksprofil og bilens vanlige behov regnes fra så mange dager
BEHOV_MARGIN = 1.2    # planlegg litt mer enn snittet; bilen stopper selv når den er full
VALG_VENT_MIN = 3     # push-varsel om «lade helt opp?» hvis ingen har svart på websiden innen så mange minutter


def overstyring(db: DB, naa_ts: float) -> dict | None:
    o = db.hent("overstyring")
    if o and o.get("til") and naa_ts >= o["til"]:
        db.lagre("overstyring", None)
        return None
    return o


def sett_langtur(db: DB, cfg: dict, aktiv: bool, avreise: str | None = None) -> dict | None:
    """Langtur på/av fra websiden. `avreise` («HH:MM») gir egen avreisetid for den dagen."""
    gml = db.hent(LANGTUR)
    if gml:
        plan.sett_unntak(cfg, db, dt.date.fromisoformat(gml["dato"]), None)
    if not aktiv:
        db.lagre(LANGTUR, None)
        return None
    dato = langtur_dato(cfg, naa())
    if avreise:
        plan.sett_unntak(cfg, db, dato, avreise)
    l = {"dato": dato.isoformat(), "satt": time.time(), "maal": LANGTUR_MAAL, "hev": None}
    db.lagre(LANGTUR, l)
    db.lagre(ETTERSLEP, None)
    if (db.hent("overstyring") or {}).get("type") != "lad_naa":
        db.lagre("overstyring", None)  # «ikke lad i natt», antall timer o.l. ville hindret at målet nås
    if db.hent(FERDIG):
        db.lagre(FERDIG, None)
    return l


def langtur_dato(cfg: dict, naa_dt: dt.datetime) -> dt.date:
    """Dagen langtur-knappen gjelder for: neste avreise, men ikke en som er rett rundt hjørnet."""
    return plan.vindu(cfg, naa_dt + dt.timedelta(hours=LANGTUR_MIN_TIMER))[1].date()


def ladefart(db: DB, cfg: dict, naa_ts: float) -> float:
    """Vanlig kWh per ladetime: median av timer med full lading siste dager, ellers regnet fra maks strøm."""
    rader = [r["kwh"] for r in db.alle("SELECT kwh FROM time_lader_egen WHERE time >= ? AND time < ? AND kwh >= ? ORDER BY kwh",
                                        naa_ts - FART_DAGER * 86400, time_av(naa_ts), FART_MIN_KWH)]
    if len(rader) >= 3:
        return round(rader[len(rader) // 2], 2)
    sc = cfg["styring"]
    return round(sc["maks_strom"] * sc["volt"] / 1000 * 0.95, 2)


def batteribehov(db: DB, cfg: dict, o: dict, naa_ts: float) -> dict:
    """Anslått batterinivå nå og timer som trengs for å nå målet, ut fra det laderen har levert siden."""
    sc = cfg["styring"]
    kap, eta = sc["batteri_kwh"], sc["virkningsgrad"]
    levert = db.en("SELECT COALESCE(SUM(kwh), 0) k FROM time_lader_egen WHERE time >= ?", time_av(o["satt"]))["k"]
    levert = max(0.0, levert - o.get("kwh_ved_start", 0.0))
    naa_pst = min(100.0, o["prosent"] + levert * eta / kap * 100)
    trenger = max(0.0, (o["maal"] - naa_pst) / 100 * kap / eta)
    fart = ladefart(db, cfg, naa_ts)
    # Timen vi er i, har bare resten igjen: regn den delen som allerede er gått, som brukt. Litt slingringsmonn
    # så 13,01 kWh ved 6,5 kWh/t ikke blir tre timer.
    gaatt = (naa_ts - time_av(naa_ts)) / 3600
    timer = math.ceil(trenger / fart + gaatt - 0.05) if trenger > 0.1 else 0
    return {"prosent": o["prosent"], "satt": o["satt"], "kilde": o.get("kilde", "manuelt"),
            "maal": o["maal"], "prosent_naa": round(naa_pst, 1), "levert_kwh": round(levert, 1),
            "trenger_kwh": round(trenger, 1), "kwh_per_time": fart, "timer": max(0, timer)}


def sett_overstyring(db: DB, cfg: dict, type_: str, timer: int | None = None,
                     prosent: float | None = None, maal: float | None = None, hev: bool | None = None) -> dict | None:
    if type_ not in OVERSTYRINGER:
        raise ValueError(f"ukjent type {type_!r}, gyldige: {', '.join(OVERSTYRINGER)}")
    if type_ == "batteri" and prosent is None and hev is not None:
        # Svar på «lade helt opp?»: endrer bare valget i den batteriprosenten (eller langturen) som gjelder.
        l = db.hent(LANGTUR)
        if l:
            l["hev"] = bool(hev)
            db.lagre(LANGTUR, l)
            return db.hent("overstyring")
        o = db.hent("overstyring")
        if not o or o.get("type") != "batteri":
            raise ValueError("ingen batteriprosent er lagt inn")
        o["hev"] = bool(hev)
        db.lagre("overstyring", o)
        return o
    if type_ == "auto":
        db.lagre("overstyring", None)
        return None
    if type_ in ("lad_naa", "timer", "batteri") and db.hent(FERDIG):
        db.lagre(FERDIG, None)  # brukeren vil lade likevel
        log.info("«bilen er full» nullstilt: overstyring %s", type_)
    naa_dt = naa()
    _, avreise = plan.vindu(cfg, naa_dt)
    til = avreise.timestamp()
    if type_ == "lad_naa":
        til = naa_dt.timestamp() + cfg["styring"]["lad_naa_timer"] * 3600
    o = {"type": type_, "satt": naa_dt.timestamp(), "til": til}
    if type_ == "timer":
        if timer is None or not 0 <= timer <= 24:
            raise ValueError("timer må være 0–24")
        o["timer"] = int(timer)
    if type_ == "batteri":
        maal = cfg["styring"]["maal_prosent"] if maal is None else maal
        if prosent is None or not 0 <= float(prosent) <= 100:
            raise ValueError("batteriprosent må være 0–100")
        if not float(prosent) < float(maal) <= 100:
            raise ValueError("målet må være over batteriprosenten nå og høyst 100")
        denne = time_av(naa_dt.timestamp())
        r = db.en("SELECT kwh FROM time_lader_egen WHERE time = ?", denne)
        o.update(prosent=round(float(prosent), 1), maal=round(float(maal), 1), kwh_ved_start=r["kwh"] if r else 0.0,
                 hev=None if hev is None else bool(hev))
        db.lagre(ANSLAG, {k: o[k] for k in ("prosent", "maal", "satt", "kwh_ved_start")})
    if type_ in ("pause", "timer", "batteri"):  # et uttrykkelig valg går foran langtur og etterslep
        sett_langtur(db, cfg, False)
        db.lagre(ETTERSLEP, None)
    db.lagre("overstyring", o)
    return o


def husprofil(db: DB, naa_ts: float, dager: int = PROFIL_DAGER, uten_bereder: bool = False) -> dict:
    """Husets forbruk uten elbilen de siste dagene: snitt per klokketime og typisk døgntopp (median).

    `uten_bereder`: døgntoppen regnes uten berederen, som kan vente når timen blir for høy.
    """
    til = time_av(naa_ts)
    per_time: dict[int, list[float]] = {}
    dogn: dict[dt.date, float] = {}
    for t, v in status.timeserie(db, til - dager * 86400, til).items():
        if v.get("hus") is None:
            continue
        kwh = max(0.0, v["hus"] - (v.get("lader") or 0.0))
        per_time.setdefault(lokal(t).hour, []).append(kwh)
        d = lokal(t).date()
        dogn[d] = max(dogn.get(d, 0.0), kwh - ((v.get("bereder") or 0.0) if uten_bereder else 0.0))
    topper = sorted(dogn.values())
    return {"time": {h: sum(x) / len(x) for h, x in per_time.items()},
            "dogntopp": topper[len(topper) // 2] if len(topper) >= 3 else None}


def timetak(db: DB, cfg: dict, tilstand: Tilstand, naa_ts: float, hev: int = 0, profil: dict | None = None) -> dict:
    """Grensen for kWh i denne klokketimen: sikter på det laveste kapasitetstrinnet som fortsatt kan nås.

    Et trinn droppes når månedens tre høyeste døgntopper allerede har passert det (de gjenstående dagene regnes
    med husets vanlige døgntopp), eller når huset alene vanligvis har høyere døgntopp (da er det urealistisk). Dagens tak er trinnets grense, men lavere hvis
    to tidligere dager allerede har brukt av «budsjettet» (snittet av tre høyeste skal holde seg under).
    `hev` går så mange trinn opp, for å rekke avreise når det laveste trinnet ikke gir plass nok.
    """
    sc = cfg["styring"]
    idag = lokal(naa_ts).date()
    m = status.maaned(db, cfg, status.time_prognose(tilstand, naa_ts), idag)
    trinn = tariff.for_dato(cfg, idag)["trinn"]
    dogn = {d["dato"]: d["kwh"] for d in m["dognmaks"]}
    idag_kwh = dogn.pop(idag.isoformat(), 0.0)
    topp = (profil or husprofil(db, naa_ts))["dogntopp"]
    # Dagene som gjenstår, får minst husets vanlige døgntopp. De teller med når vi vurderer hva som kan nås.
    neste_mnd = (idag.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    fremtid = [topp] * min(3, (neste_mnd - idag).days - 1) if topp is not None else []
    andre = sorted(list(dogn.values()) + fremtid, reverse=True) + [0.0, 0.0, 0.0]
    mulige = []
    for nr, tr in enumerate(trinn, 1):
        grense = tr["til"]
        if math.isinf(grense):
            mulige.append((nr, None, None))
            break
        if sum(sorted(andre[:3] + [idag_kwh], reverse=True)[:3]) >= 3 * grense:
            continue  # nås ikke lenger denne måneden
        if topp is not None and topp >= grense:
            continue  # huset alene ligger vanligvis over
        tak = max(min(grense, 3 * grense - andre[0] - andre[1]), idag_kwh)
        mulige.append((nr, grense, tak))
    nr, grense, tak = mulige[min(hev, len(mulige) - 1)]
    ut = {"maal_trinn": nr, "trinn_til": grense, "kr": trinn[nr - 1]["kr"], "hevet": hev > 0 and len(mulige) > 1,
          "husets_dogntopp": round(topp, 2) if topp is not None else None,
          "maaned_trinn": m["trinn"]["nr"], "flere": len(mulige) - 1 > hev}
    if grense is None:
        return {**ut, "kwh": None, "kilde": "ingen trinngrense"}
    kilde = f"sikter på trinn {nr} (under {grense:g} kWh)"
    if tak < grense:
        kilde += ", lavere i dag fordi andre dager har brukt av snittet"
    if ut["hevet"]:
        kilde += ", hevet for å rekke avreise"
    return {**ut, "kwh": round(tak - sc["margin_kwh"], 2), "kilde": kilde}


def ladebehov(db: DB, cfg: dict, naa_ts: float) -> float:
    """Vanlig ladebehov per døgn: elbilens snitt siste dager, med litt margin. Uten historikk: timer × fart."""
    til = time_av(naa_ts)
    forste = db.en("SELECT MIN(time) t FROM time_lader_egen")["t"]
    if forste is None or til - forste < 3 * 86400:
        return cfg["styring"]["timer_per_dogn"] * ladefart(db, cfg, naa_ts)
    fra = max(forste, til - PROFIL_DAGER * 86400)
    kwh = db.en("SELECT COALESCE(SUM(kwh), 0) k FROM time_lader_egen WHERE time >= ? AND time < ?", fra, til)["k"]
    return round(kwh / ((til - fra) / 86400) * BEHOV_MARGIN, 1)


class Styring:
    def __init__(self, cfg: dict, db: DB, tilstand: Tilstand, http: aiohttp.ClientSession):
        self.cfg, self.sc, self.db, self.tilstand = cfg, cfg["styring"], db, tilstand
        self.aktiv = self.sc["modus"] == "aktiv"
        self.z = Zaptec(http, cfg["hemmelig"]["ZAPTEC_USER"], cfg["hemmelig"]["ZAPTEC_PASSWORD"])
        self.satt_strom: float | None = None     # det vi sist satte (aktiv modus)
        self.sist_strom = 0.0
        self.sist_pause = 0.0
        self.stopp_i_okt = 0
        self.var_tilkoblet = False
        self.gjenopptak_uten_lading = 0
        self.sist_logget: tuple | None = None
        self.bilvalg = gjest.Bilvalg(cfg, db, tilstand)
        self.valgt_time: int | None = None       # klokketimen planen sist ladet i; den lades ferdig selv om planen endres
        self.ferdig_siden: float | None = None   # når bilen sist ble stående stoppet av seg selv

    # --- beslutning ---
    def onske(self, naa_ts: float) -> dict:
        """Hva vi vil: lade eller ikke, og med hvilken strøm. Ren beregning uten sideeffekter."""
        sc, t = self.sc, self.tilstand
        o = overstyring(self.db, naa_ts)
        # Batteriprosenten fra overstyringen, eller den sist innlagte så lenge bilen ikke er koblet fra (bare i auto).
        an = self.db.hent(ANSLAG)
        gj = self.bilvalg.hvem == "gjest"
        if gj:  # vår bils nivå og valg gjelder ikke; «Lad nå» gjør det, og «Ikke lad» hvis det er valgt for denne bilen
            an = None
            if o and o["type"] != "lad_naa" and not (o["type"] == "pause" and o["satt"] >= self.bilvalg.st["okt"]):
                o = None
        bo = o if o and o["type"] == "batteri" else None if o else an
        if bo is o and o and an and an.get("kilde") == "bil" and an["satt"] > o["satt"]:
            # Målt fra bilen etter at prosenten ble skrevet inn: målingen gjelder, målet fra overstyringen.
            bo = {**o, **{k: an[k] for k in ("prosent", "satt", "kwh_ved_start", "kilde")}}
        l, e = self.db.hent(LANGTUR), self.db.hent(ETTERSLEP)
        if gj or (o and o["type"] != "lad_naa"):
            l = e = None
        maal = e["maal"] if e else l["maal"] if l else None
        if maal and (bo or an):
            bo = {**(bo or an), "maal": maal}
        batteri = batteribehov(self.db, self.cfg, bo, naa_ts) if bo else None
        full = bool(self.db.hent(FERDIG)) or bool(batteri and batteri["prosent"] >= 99.5 and batteri["levert_kwh"] < 0.1)
        if batteri and batteri["maal"] >= 100:
            # Anslaget kan bomme et par prosent, så bilen får selv avgjøre når den er full.
            batteri["trenger_kwh"] = 0.0 if full else max(FULL_REST_KWH, batteri["trenger_kwh"])
        elif batteri and (t.lader or {}).get("modus") != 3 and batteri["trenger_kwh"] < REST_KWH:
            batteri["trenger_kwh"], batteri["timer"] = 0.0, 0
        # Uten kjent batterinivå: sett av nok til et tomt batteri; bilen stopper selv.
        trenger = batteri["trenger_kwh"] if batteri else (0.0 if full else sc["batteri_kwh"] / sc["virkningsgrad"]) if maal else None
        profil = husprofil(self.db, naa_ts, uten_bereder=self.cfg["bereder"]["styring"] == "aktiv")
        fart = ladefart(self.db, self.cfg, naa_ts)
        dogn_kwh = 0.0 if gj else None if trenger is not None or (o and o["type"] == "timer") else ladebehov(self.db, self.cfg, naa_ts)

        def lag_plan(tak: dict) -> dict:
            if o and o["type"] == "timer":
                return plan.lag(self.db, self.cfg, lokal(naa_ts), o["timer"])
            return plan.lag(self.db, self.cfg, lokal(naa_ts), kwh=trenger, kwh_vindu=dogn_kwh, tak=tak["kwh"],
                            profil=profil["time"], fart=fart,
                            reserve_kwh=fart * sc["reserve_timer_langtur" if l else "reserve_timer"] if trenger is not None else 0.0)

        # Sikt på laveste mulige kapasitetstrinn. Bare med batteriprosent kan taket heves for å nå målet, og bare
        # når brukeren har sagt ja («lade helt opp?»). Ellers lades det som får plass under trinnet.
        tak = timetak(self.db, self.cfg, t, naa_ts, profil=profil)
        p = lag_plan(tak)
        valg = None
        kilde_valg = l if l and not e else o if o and o["type"] == "batteri" else None  # der svaret på spørsmålet lagres
        # Spør ikke når det bare så vidt ikke rekker: ladingen fortsetter uansett etter avreise hvis bilen står der.
        nesten = batteri and batteri["prosent_naa"] + p.get("planlagt_kwh", 0) * sc["virkningsgrad"] / sc["batteri_kwh"] * 100 \
            >= batteri["maal"] - 3
        if batteri and kilde_valg and p["rekker_ikke"] and not nesten and tak.get("flere"):
            # Laveste heving som når målet, eller den som gir mest. Er det ladefarten som begrenser, hjelper ingen.
            kap, eta = sc["batteri_kwh"], sc["virkningsgrad"]
            hev, tak2, p2, t3 = 0, tak, p, tak
            while p2["rekker_ikke"] and t3.get("flere") and hev < 3:
                hev += 1
                t3 = timetak(self.db, self.cfg, t, naa_ts, hev=hev, profil=profil)
                p3 = lag_plan(t3)
                if p3["planlagt_kwh"] > p2["planlagt_kwh"] + 0.03 * kap:
                    tak2, p2 = t3, p3
            if p2 is not p:
                valg = {"svar": kilde_valg.get("hev"), "satt": kilde_valg["satt"], "maal": batteri["maal"],
                        "prosent_under": round(min(batteri["maal"], batteri["prosent_naa"] + p["planlagt_kwh"] * eta / kap * 100)),
                        "trinn": tak["maal_trinn"], "til": tak["trinn_til"],
                        "hevet_trinn": tak2["maal_trinn"], "hevet_til": tak2["trinn_til"],
                        "ekstra_kr": tak2["kr"] - tak["kr"], "rekker_hevet": not p2["rekker_ikke"]}
            if kilde_valg.get("hev"):
                tak, p = tak2, p2
        p["dogn_kwh"], p["fart"] = dogn_kwh, fart
        denne = time_av(naa_ts)
        # Planen regnes på nytt hele tiden. Har vi begynt å lade i denne timen, gjør vi den ferdig, så bilen ikke
        # stoppes midt i en time fordi behovet akkurat ble lite nok til å utelate den.
        if denne in p["valgte"]:
            self.valgt_time = denne if (t.lader or {}).get("modus") == 3 else self.valgt_time
        elif self.valgt_time == denne and (t.lader or {}).get("modus") == 3 and (p.get("behov_kwh") or 0) > 0.1:
            p["valgte"] = sorted([denne, *p["valgte"]])
            for x in p["timer"]:
                x["valgt"] = x["valgt"] or x["start"] == denne
        ferdig = self.db.hent(FERDIG)
        ut = {"ts": naa_ts, "overstyring": o, "plan": p, "tak": tak, "lade": False, "strom": None, "grunn": "",
              "ferdig": ferdig, "batteri": batteri, "batteri_valg": valg, "trenger_kwh": trenger,
              "langtur": {"avreise": plan.avreise_for(self.cfg, dt.date.fromisoformat(l["dato"])).timestamp(),
                          "maal": l["maal"]} if l else None,
              "langtur_neste": plan.avreise_for(self.cfg, langtur_dato(self.cfg, lokal(naa_ts))).timestamp(),
              "etterslep": e, "avreise_tider": sc.get("_avreise")}
        ut["laderbil"] = {**(self.bilvalg.st or {}), "navn": gjest.navn(self.db)} if self.bilvalg.st else None
        videre = (gj and not full) or bool(e and trenger and not full)  # målet var ikke nådd ved avreise: lad nå, uansett pris

        if o and o["type"] == "pause":
            ut["grunn"] = "pauset manuelt"
            return ut
        lad_naa = bool(o and o["type"] == "lad_naa")
        ferdig = ferdig if not lad_naa else None
        # Forvarming utenom ladetimene: lad med lav strøm så varmen kommer fra nettet.
        b = t.bil or {}
        forvarm = bool(b.get("i_gang") and naa_ts - b.get("mottatt", 0) < 90 and b["mottatt"] - b.get("ts", 0) < 120
                       and not lad_naa and not videre and not gj and (ferdig or denne not in p["valgte"]))
        ut["forvarm"] = forvarm
        if forvarm:
            ferdig = None
        ut["onsket"] = lad_naa or videre or denne in p["valgte"]
        if not lad_naa and not ferdig and not forvarm and not videre and denne not in p["valgte"]:
            nest = next((s for s in p["valgte"] if s > denne), None)
            if batteri and batteri["trenger_kwh"] <= 0.1:
                ut["grunn"] = f"batteriet er anslått å være på {batteri['prosent_naa']:.0f} % (mål {batteri['maal']:.0f} %)"
            elif not nest and p.get("behov_kwh") == 0:
                ut["grunn"] = "dagens ladebehov er dekket"
            else:
                ut["grunn"] = f"venter til {lokal(nest):%H:%M}" if nest else "ingen flere ladetimer før avreise"
            return ut

        # Effektvakt: hvor mye kan laderen bruke resten av timen uten å bryte taket?
        hus, lader = t.hus, t.lader or {}
        maks = min(sc["maks_strom"], lader.get("maks_strom") or sc["maks_strom"])
        fersk = hus and naa_ts - hus["mottatt"] < 60 and hus.get("time_kwh") is not None \
            and time_av(hus["ts"]) == denne
        if lad_naa:
            strom, grunn = maks, "lad nå (full effekt)"
        elif not fersk:
            strom, grunn = sc["trygg_strom"], "mangler ferske data fra Pulse, lader forsiktig"
        elif tak["kwh"] is None:
            strom, grunn = maks, "ingen trinngrense"
        else:
            rest_h = max(60.0, denne + 3600 - hus["ts"]) / 3600
            lader_kw = (lader.get("effekt_w") or 0.0) / 1000
            grunnlast_kw = max(0.0, hus["effekt_w"] / 1000 - lader_kw)
            budsjett = tak["kwh"] - hus["time_kwh"] - grunnlast_kw * rest_h
            strom = math.floor(max(0.0, budsjett / rest_h) * 1000 / sc["volt"])
            # Mot slutten av timen gir små avvik store utslag i strømmen. Hold den da uendret hvis timen ender
            # innenfor marginen under trinngrensen, i stedet for å pause noen minutter og bruke opp et stopp.
            satt = self.satt_strom or lader.get("strom_satt")
            if rest_h * 60 <= SISTE_MIN and lader.get("modus") == 3 and satt and strom < satt \
                    and hus["time_kwh"] + (grunnlast_kw + lader_kw) * rest_h <= tak["kwh"] + sc["margin_kwh"] * 0.8:
                strom = satt
            grunn = (f"timetak {tak['kwh']:.1f} kWh: brukt {hus['time_kwh']:.2f}, "
                     f"huset ellers {grunnlast_kw:.1f} kW, {rest_h * 60:.0f} min igjen")
        # Fasevakt: hold fasestrømmen under varselgrensen.
        if hus and fersk:
            fase = max(x or 0.0 for x in (hus.get("i1"), hus.get("i3")))
            over = fase - self.cfg["sikring"]["varsel_a"]
            if over > 0:
                naa_strom = self.satt_strom or lader.get("strom_satt") or maks
                strom = min(strom, math.floor(naa_strom - over - 2))
                grunn += f"; fasevakt ({fase:.0f} A)"
                ut["fasevakt"] = True
        strom = min(maks, strom)
        if forvarm:
            strom = min(strom, sc.get("forvarm_strom", 10))
            grunn = f"bilen forvarmer, lader med høyst {sc.get('forvarm_strom', 10)} A så varmen tas fra nettet; " + grunn
        if gj and videre and not lad_naa:
            grunn = "en annen bil lades til den er full eller kobles fra; " + grunn
        elif videre and e:
            grunn = f"målet på {e['maal']:.0f} % var ikke nådd til avreise kl. {lokal(e['avreise']):%H:%M}, lader videre; " + grunn
        if ferdig:  # bare et tak i tilfelle bilen trekker strøm (balansering, forvarming)
            ut.update(strom=max(sc["min_strom"], strom),
                      grunn=f"bilen ble full {lokal(ferdig['ts']):%d.%m. kl. %H:%M} ({ferdig['grunn']}); "
                            "lader ikke mer før den kobles fra")
            return ut
        ber = t.bereder or {}
        if strom < sc["min_strom"] and ber.get("kan_kuttes") and naa_ts - ber["ts"] < 60 and denne + 3600 - naa_ts > 180:
            strom, grunn = sc["min_strom"], "berederen kuttes før bilen; " + grunn
        if strom < sc["min_strom"]:
            ut["grunn"] = f"timetaket er nådd ({grunn})"
            return ut
        ut.update(lade=True, strom=strom, grunn=grunn)
        return ut

    # --- utførelse ---
    async def _utfor(self, handling: str, detaljer: dict, fn):
        """Kjører kommandoen i aktiv modus, logger alltid (dry-run: bare ved endring)."""
        nokkel = (handling, detaljer.get("strom"))
        if not self.aktiv and nokkel == self.sist_logget:
            return
        self.sist_logget = nokkel
        feil = None
        if self.aktiv:
            try:
                await fn()
                self.tilstand.oppfrisk.set()
            except Exception as e:
                feil = str(e)[:300]
                log.warning("kommando %s feilet: %s", handling, feil)
                await varsel.send("Lading: kommando feilet", f"{handling}: {feil}", "high")
        log.info("%s%s %s", "" if self.aktiv else "[dry-run] ", handling, json.dumps(detaljer, ensure_ascii=False))
        self.db.x("INSERT INTO styring_logg VALUES (?,?,?,?,?)", time.time(), handling,
                  json.dumps(detaljer, ensure_ascii=False), int(self.aktiv and feil is None), feil)

    def _nullstill_ferdig(self, grunn: str):
        self.db.lagre(FERDIG, None)
        log.info("«bilen er full» nullstilt: %s", grunn)

    def _sjekk_ferdig(self, naa_ts: float, lader: dict, tilkoblet: bool):
        """Registrer at bilen er full, og nullstill når den kobles fra (eller en ny økt har startet)."""
        f = self.db.hent(FERDIG)
        okt = lader.get("okt_kwh")
        if f:
            if not tilkoblet:
                self._nullstill_ferdig("bilen er koblet fra")
            elif okt is not None and f.get("okt_kwh") is not None and okt < f["okt_kwh"] - 0.1:
                self._nullstill_ferdig("ny ladeøkt (koblet fra og til mens tjenesten var nede)")
            return
        if not tilkoblet or (okt or 0) < MIN_OKT_KWH or lader.get("final_stop"):
            self.ferdig_siden = None
            return
        grunn = None
        if lader["modus"] == 5:  # stoppet uten at vi pauset den
            self.ferdig_siden = self.ferdig_siden or naa_ts
            if naa_ts - self.ferdig_siden >= FERDIG_MIN * 60:
                grunn = "bilen stoppet ladingen selv"
        else:
            self.ferdig_siden = None
            if lader["modus"] == 3 and naa_ts - max(self.sist_pause, self.sist_strom) >= TRIKLE_MIN * 60 \
                    and (lader.get("strom_satt") or 0) >= self.sc["min_strom"]:
                r = self.db.en("SELECT AVG(effekt_w) e, COUNT(*) n, MIN(modus) a, MAX(modus) b, MAX(final_stop) fs "
                               "FROM lader WHERE ts >= ?", int(naa_ts - TRIKLE_MIN * 60))
                if r and r["n"] >= TRIKLE_MIN * 0.8 and r["a"] == r["b"] == 3 and not r["fs"] \
                        and r["e"] < TRIKLE_KW * 1000:
                    grunn = f"under {_tall(TRIKLE_KW)} kW i {TRIKLE_MIN} min"
        if grunn:
            self.ferdig_siden = None
            self.db.lagre(FERDIG, {"ts": naa_ts, "okt_kwh": okt, "grunn": grunn})
            log.info("bilen er full: %s (%.1f kWh denne tilkoblingen)", grunn, okt or 0)

    async def _varsle_batterivalg(self, u: dict, naa_ts: float):
        """Spør med push-varsel om bilen skal lades helt opp når det krever høyere trinn og ingen har svart.

        Websiden spør selv med en gang; varselet sendes bare hvis det ikke er svart innen VALG_VENT_MIN
        (f.eks. når batteriprosenten kommer automatisk fra bilen).
        """
        v, nokkel = u.get("batteri_valg"), LANGTUR if u.get("langtur") else "overstyring"
        o = self.db.hent(nokkel)
        if not v or v["svar"] is not None or not o or o.get("varslet") or naa_ts - o["satt"] < VALG_VENT_MIN * 60:
            return
        o["varslet"] = naa_ts
        self.db.lagre(nokkel, o)
        b = u["batteri"]
        tekst = (f"Bilen er på {b['prosent_naa']:.0f} %. Under {v['til']:g} kWh i timen rekker den ca. {v['prosent_under']} % "
                 f"til {lokal(u['plan']['avreise']):%H:%M}. Til {v['maal']:.0f} % må grensen heves til {v['hevet_til']:g} kWh, "
                 f"ca. {v['ekstra_kr']:.0f} kr ekstra i nettleie denne måneden. Uten svar holdes grensen, og ladingen "
                 "fortsetter etter avreise hvis bilen står der.")
        await varsel.send("Lading: lade helt opp?", tekst, "default", "battery", lenke_til="#batterivalg")

    async def _folg_avreise(self, naa_ts: float, modus: int | None):
        """Før hver beslutning: avslutt langtur og etterslep når de er ferdige, og fortsett til målet hvis avreisetiden
        er passert uten at det er nådd."""
        db, tilkoblet = self.db, modus in (2, 3, 5)
        if self.bilvalg.hvem == "gjest":  # vår bil er ikke i laderen: ingenting å fullføre
            db.lagre(ETTERSLEP, None)
            l = db.hent(LANGTUR)
            if l and naa_ts >= plan.avreise_for(self.cfg, dt.date.fromisoformat(l["dato"])).timestamp():
                db.lagre(LANGTUR, None)
            return
        v, l, e = db.hent(VINDU), db.hent(LANGTUR), db.hent(ETTERSLEP)
        if modus not in (1, 2, 3, 5):
            return  # ukjent status fra laderen: vent
        if e and not tilkoblet:
            db.lagre(ETTERSLEP, None)
            e = None
        if v and naa_ts >= v["avreise"]:
            db.lagre(VINDU, None)
            if tilkoblet and v["onsket"] and v["trenger"] > 0.6 and naa_ts - v["avreise"] < 3600 and not e:
                await self._start_etterslep(v["avreise"], v["maal"], v.get("prosent"), bool(l))
                e = db.hent(ETTERSLEP)
        if not l:
            return
        avreise = plan.avreise_for(self.cfg, dt.date.fromisoformat(l["dato"])).timestamp()
        fra = avreise - LANGTUR_REISE_TIMER * 3600
        kjort = naa_ts >= fra and db.en(
            "SELECT 1 FROM (SELECT ts, modus, LAG(modus) OVER (ORDER BY ts) f FROM lader WHERE ts >= ? AND modus IN (1,2,3,5)) "
            "WHERE modus = 1 AND f != 1 AND ts >= ? LIMIT 1", int(fra) - 300, int(max(fra, l["satt"])))
        slutt = None
        if kjort:
            slutt = "bilen har kjørt"
        elif naa_ts >= avreise and tilkoblet:
            if not e and not (v and v["trenger"] <= 0.6) and not db.hent(FERDIG):
                await self._start_etterslep(avreise, l["maal"], (v or {}).get("prosent"), True)  # koblet til etter avreise
            slutt = "avreisetiden er passert"
        elif naa_ts >= avreise + LANGTUR_UTLOP_TIMER * 3600:
            slutt = "bilen ble ikke koblet til"
        elif modus == 1 and naa_ts >= avreise - KOBLE_TIL_TIMER * 3600 and naa_ts < avreise and not l.get("koble_varslet"):
            l["koble_varslet"] = naa_ts
            db.lagre(LANGTUR, l)
            await varsel.send("Langtur: bilen er ikke koblet til", f"Den skal lades til {l['maal']} % før avreise "
                              f"{lokal(avreise):%d.%m. kl. %H:%M}, men står ikke i laderen.", "high", "electric_plug", lenke_til="#bil")
        if slutt:
            db.lagre(LANGTUR, None)
            log.info("langtur avsluttet: %s", slutt)

    async def _start_etterslep(self, avreise: float, maal: float, prosent: float | None, langtur: bool):
        self.db.lagre(ETTERSLEP, {"avreise": avreise, "maal": maal})
        log.info("målet på %.0f %% var ikke nådd ved avreise (%s %%), lader videre", maal, prosent)
        if langtur and (prosent is None or prosent < 99):
            await varsel.send("Langtur: bilen er ikke full ennå",
                              (f"Den er på ca. {prosent:.0f} %. " if prosent is not None else "") +
                              f"Ladingen fortsetter til {maal:.0f} %, eller til du kobler fra.", "high", "battery", lenke_til="#bil")

    async def steg(self):
        naa_ts = time.time()
        lader = self.tilstand.lader or {}
        modus, final_stop = lader.get("modus"), lader.get("final_stop")
        tilkoblet = modus in (2, 3, 5)
        foer = self.bilvalg.hvem
        naa_hvem = await self.bilvalg.oppdater(naa_ts)
        if naa_hvem and naa_hvem != foer and (foer is None or naa_hvem == "gjest"):
            self.sist_pause = 0.0  # bilen er kjent: start igjen med en gang hvis den skal lade
        if lader.get("ts") is not None and naa_ts - lader["ts"] <= 300:
            self._sjekk_ferdig(naa_ts, lader, tilkoblet)
            await self._folg_avreise(naa_ts, modus)
        u = self.onske(naa_ts)
        if u["etterslep"] and (u["ferdig"] or u["trenger_kwh"] is None or u["trenger_kwh"] <= 0.1):
            self.db.lagre(ETTERSLEP, None)  # målet er nådd
        if u["trenger_kwh"] is not None and (u["overstyring"] or {}).get("type") in (None, "batteri"):
            b = u["batteri"]
            self.db.lagre(VINDU, {"avreise": u["plan"]["avreise"], "trenger": 0.0 if u["ferdig"] else u["trenger_kwh"],
                                  "maal": b["maal"] if b else LANGTUR_MAAL, "prosent": b and b["prosent_naa"],
                                  "onsket": bool(u.get("onsket"))})
        else:
            self.db.lagre(VINDU, None)
        if lader.get("ts") is not None:
            if tilkoblet and not self.var_tilkoblet:
                self.stopp_i_okt = 0
            if not tilkoblet and self.var_tilkoblet and (u["overstyring"] or {}).get("type") in ("lad_naa", "batteri"):
                # «Lad nå» gjelder til bilen kobles fra, og batteriprosenten stemmer ikke etter en kjøretur.
                self.db.lagre("overstyring", None)
            self.var_tilkoblet = tilkoblet
            an = self.db.hent(ANSLAG)
            if an and modus == 1 and naa_ts - lader["ts"] <= 300 and self.db.en(
                    "SELECT 1 FROM lader WHERE ts >= ? AND modus IN (2, 3, 5) LIMIT 1", int(an["satt"])):
                # Koblet fra etter at prosenten ble lagt inn (også om tjenesten var nede da). Lagt inn før bilen
                # ble koblet til, gjelder den fortsatt.
                self.db.lagre(ANSLAG, None)
                log.info("batteriprosenten er glemt: bilen er koblet fra")
        if modus == 3:
            self.gjenopptak_uten_lading = 0
        satt = self.satt_strom if self.satt_strom is not None else lader.get("strom_satt")
        u["satt_strom"], u["stopp_i_okt"], u["handling"] = satt, self.stopp_i_okt, None
        inst = self.tilstand.installasjon or {}
        u["advarsler"] = []
        if "Eco-modus" in inst.get("funksjoner", []):
            u["advarsler"].append("Eco-modus er på i Zaptec og styrer ladingen selv. Slå den av før aktiv styring.")
        self.tilstand.styring = u
        await self._varsle_batterivalg(u, naa_ts)
        if lader.get("ts") is None or naa_ts - lader["ts"] > 300:
            u["handling"] = "venter på status fra laderen"
            return
        if not tilkoblet:
            u["handling"] = "bilen er ikke tilkoblet"
            return
        siden_pause = naa_ts - self.sist_pause
        siden_strom = naa_ts - self.sist_strom
        d = {"grunn": u["grunn"], "modus": modus}

        if u["ferdig"] and not u.get("forvarm") and (u["overstyring"] or {}).get("type") not in ("lad_naa", "pause"):
            # Bilen er full: la laderen være, men hold strømmen innenfor effektvakta hvis bilen trekker noe.
            if modus == 3 and satt is not None and u["strom"] < satt and (
                    u.get("fasevakt") or siden_strom >= self.sc["strom_ned_min"] * 60):
                await self._sett_strom(u["strom"], d)
            u["handling"] = "bilen er full"
            return

        if self.aktiv and self.bilvalg.skal_teste(naa_ts):
            u["handling"] = "sjekker hvilken bil som står i laderen"
            self.sist_pause = naa_ts
            self.stopp_i_okt += 1
            self.bilvalg.test_startet(naa_ts)
            await self._utfor("pause", {"grunn": "sjekker om det er vår bil som står i laderen", "modus": modus},
                              lambda: self.z.kommando(self.cfg["zaptec"]["charger_id"], PAUSE))
            return
        if self.bilvalg.tester(naa_ts):
            u["handling"] = "sjekker hvilken bil som står i laderen"
            return
        if u["lade"]:
            # Strømmen først, så den er riktig når ladingen starter.
            if satt is None or u["strom"] < satt:
                if satt is None or u.get("fasevakt") or siden_strom >= self.sc["strom_ned_min"] * 60:
                    await self._sett_strom(u["strom"], d)
            elif u["strom"] >= satt + 2 and siden_strom >= self.sc["strom_opp_min"] * 60:
                await self._sett_strom(u["strom"], d)
            if modus == 3:
                u["handling"] = f"lader med {u['strom']} A"
            elif modus == 5 and not final_stop:
                u["handling"] = "bilen er ferdig (eller vil ikke lade)"
            elif siden_pause >= self.sc["pause_min"] * 60:
                u["handling"] = "gjenopptar ladingen"
                self.sist_pause = naa_ts
                if self.aktiv:
                    self.gjenopptak_uten_lading += 1
                    if self.gjenopptak_uten_lading == 3:
                        await varsel.send("Lading starter ikke",
                                          "Tre forsøk på å gjenoppta ladingen uten at bilen lader. Sjekk bilen.", "high")
                await self._utfor("gjenoppta", d, lambda: self.z.kommando(self.cfg["zaptec"]["charger_id"], GJENOPPTA))
            else:
                u["handling"] = "venter litt før gjenopptak"
        elif self.bilvalg.holder(naa_ts) and (u["overstyring"] or {}).get("type") != "pause":
            u["handling"] = "finner ut hvilken bil som står i laderen"
        else:
            if modus in (2, 3) and not final_stop:
                if self.stopp_i_okt >= self.sc["maks_stopp"]:
                    u["handling"] = "for mange stopp i denne økta, lader på minimum"
                    if satt is None or satt > self.sc["min_strom"]:
                        await self._sett_strom(self.sc["min_strom"], d)
                elif siden_pause >= self.sc["pause_min"] * 60:
                    u["handling"] = "pauser ladingen"
                    self.sist_pause = naa_ts
                    if self.aktiv:
                        self.stopp_i_okt += 1
                    await self._utfor("pause", d, lambda: self.z.kommando(self.cfg["zaptec"]["charger_id"], PAUSE))
                else:
                    u["handling"] = "venter litt før pause"
            else:
                u["handling"] = "pauset" if final_stop else "bilen er ferdig" if modus == 5 else "lader ikke"

    async def _sett_strom(self, strom: int, d: dict):
        self.sist_strom = time.time()
        if self.aktiv:
            self.satt_strom = strom
        await self._utfor("sett strøm", {**d, "strom": strom},
                          lambda: self.z.sett_strom(self.cfg["zaptec"]["installation_id"], strom))


def _tall(x: float) -> str:
    return f"{x:g}".replace(".", ",")


def logg(db: DB, antall: int = 15) -> list[dict]:
    return [{"ts": r["ts"], "handling": r["handling"], "detaljer": json.loads(r["detaljer"] or "{}"),
             "utfort": bool(r["utfort"]), "feil": r["feil"]}
            for r in db.alle("SELECT * FROM styring_logg ORDER BY ts DESC LIMIT ?", antall)]


async def kjor(cfg: dict, db: DB, tilstand: Tilstand, http: aiohttp.ClientSession):
    if cfg["styring"]["modus"] == "av":
        tilstand.styring = {"handling": "styringen er av"}
        await asyncio.Event().wait()
    s = tilstand.styrer = Styring(cfg, db, tilstand, http)
    log.info("styring startet i modus %s", cfg["styring"]["modus"])
    await asyncio.sleep(20)  # la Pulse og Zaptec levere første data
    while True:
        try:
            await s.steg()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("styringsfeil: %s", e)
            if tilstand.styring is not None:
                tilstand.styring["feil"] = str(e)[:300]
        try:  # en endret overstyring fra websiden vekker løkka med en gang
            await asyncio.wait_for(tilstand.styr_naa.wait(), TICK)
        except asyncio.TimeoutError:
            pass
        tilstand.styr_naa.clear()
