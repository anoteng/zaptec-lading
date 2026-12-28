"""Feriemodus: mens huset er tomt varmes berederen bare på natt/helg-tariff, og varmepumpa kan senkes (valgfritt).

- Berederen slås av på dagtariff via Shelly-releet, se shelly.py. Shellyen får med en gang beskjed om å slå på igjen av
  seg selv (toggle_after), så den kommer på også om tjenesten eller nettet er nede. Tanken varmes helt opp hver natt.
- Varmepumpa: senkes ved avreise og varmer opp igjen før hjemkomst, med planlagte endringer (varmepumpe.planlegg).
  Bare termostat og ukeprogram; pumpa slås aldri av.
- Bassenget styres aldri. `basseng` regner ut om det lønner seg å skru det ned, ut fra målt forbruk.
"""
import datetime as dt
import logging
import math
import time

from . import tariff, varmepumpe
from .avtale import kwh_pris
from .db import DB
from .klima import ute_per_time
from .tid import lokal, time_av

log = logging.getLogger("lading.ferie")
NOKKEL = "ferie"
MAKS_DAGER = 120
MIN_DOGN = 10          # så mange hele døgn med måling trengs for bassengberegningen
KWH_PER_GRAD = 1.163   # per m³ vann


def hent(db: DB, ts: float | None = None) -> dict | None:
    """Ferien som pågår eller er planlagt (None når den er over)."""
    f = db.hent(NOKKEL)
    return f if f and (ts or time.time()) < f["til"] else None


def aktiv(db: DB, ts: float) -> dict | None:
    f = hent(db, ts)
    return f if f and ts >= f["fra"] else None


def _tall(v, lav, hoy, navn) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lav <= v <= hoy:
        raise ValueError(f"{navn} må være {lav:g}–{hoy:g}")
    return float(v)


def _slett_vp(db: DB, f: dict):
    for i in f.get("vp_ider", []):
        varmepumpe.avlys(db, i)


def start(db: DB, d: dict) -> dict:
    """{"fra": epoch (valgfri), "til": epoch, "bereder": bool, "vp": null eller {"borte": °C, "hjemme": °C, "timer_foer": t}}"""
    naa = time.time()
    fra = naa if d.get("fra") is None else max(naa, _tall(d["fra"], 0, naa + 365 * 86400, "fra"))
    til = _tall(d.get("til"), 0, naa + 365 * 86400, "til")
    if til < fra + 3600:
        raise ValueError("hjemkomst må være etter avreise")
    if til - fra > MAKS_DAGER * 86400:
        raise ValueError(f"ferien kan være høyst {MAKS_DAGER} dager")
    f = {"fra": fra, "til": til, "bereder": d.get("bereder") is not False, "vp": None, "vp_ider": []}
    vp = d.get("vp")
    if vp is not None:
        if not isinstance(vp, dict):
            raise ValueError("vp må være et objekt eller null")
        f["vp"] = vp = {"borte": _tall(vp.get("borte"), 12, 25, "temperaturen mens dere er borte"),
                        "hjemme": _tall(vp.get("hjemme"), 12, 28, "temperaturen ved hjemkomst"),
                        "timer_foer": _tall(vp.get("timer_foer", 8), 0, 48, "timer før hjemkomst")}
    gml = hent(db)
    if vp:
        ider = [varmepumpe.planlegg(db, fra, {"temperatur": vp["borte"]}, {"handling": "aktiv", "aktiv": False})["id"]]
        try:
            ider.append(varmepumpe.planlegg(db, max(fra + 60, til - vp["timer_foer"] * 3600), {"temperatur": vp["hjemme"]},
                                            {"handling": "aktiv", "aktiv": True})["id"])
        except ValueError:
            varmepumpe.avlys(db, ider[0])
            raise
        f["vp_ider"] = ider
    if gml:
        _slett_vp(db, gml)
        if gml.get("vp") and not vp and gml["fra"] <= naa:  # senkingen er alt gjort: varm opp igjen
            varmepumpe.planlegg(db, naa, {"temperatur": gml["vp"]["hjemme"]}, {"handling": "aktiv", "aktiv": True})
    db.lagre(NOKKEL, f)
    log.info("feriemodus: %s", f)
    return f


def avslutt(db: DB):
    """Avslutt nå: berederen slås på igjen innen noen sekunder (shelly.py), og varmepumpa tilbake til vanlig."""
    f = hent(db)
    db.lagre(NOKKEL, None)
    if not f:
        return
    _slett_vp(db, f)
    if f.get("vp") and f["fra"] <= time.time():
        varmepumpe.planlegg(db, time.time(), {"temperatur": f["vp"]["hjemme"]}, {"handling": "aktiv", "aktiv": True})
    log.info("feriemodus avsluttet")


def av_til(cfg: dict, f: dict, ts: float) -> float | None:
    """Når berederen skal på igjen, hvis den skal være av nå (dagtariff i ferien); ellers None."""
    if not f["bereder"] or tariff.energiledd(cfg, lokal(ts))[1]:
        return None
    t = time_av(ts) + 3600
    while not tariff.energiledd(cfg, lokal(t))[1]:
        t += 3600
    return min(t, f["til"])


# --- beregninger ---
def _pris(cfg: dict, t: float, spot: float | None = None) -> float:
    lt = lokal(t)
    kraft, stotte = kwh_pris(cfg, lt, spot)
    return kraft - stotte + tariff.energiledd(cfg, lt)[0]


def bereder(db: DB, cfg: dict, fra: float, til: float) -> dict | None:
    """Omtrentlig besparelse ved å flytte berederens forbruk på dagtariff til natta."""
    naa = time_av(time.time())
    rader = db.alle("SELECT time, kwh FROM time_shelly WHERE enhet = 'bereder' AND time >= ? AND time < ?", naa - 14 * 86400, naa)
    lav = lambda t: tariff.energiledd(cfg, lokal(t))[1]
    dagtimer = sum(1 for r in rader if not lav(r["time"]))
    if dagtimer < 48:
        return None
    per_time = sum(r["kwh"] for r in rader if not lav(r["time"])) / dagtimer
    kwh = kr = 0.0
    for t in range(time_av(fra), time_av(til), 3600):
        ledd, er_lav = tariff.energiledd(cfg, lokal(t))
        if not er_lav:
            natt = tariff.for_dato(cfg, lokal(t).date())["energiledd_natt"]
            kwh, kr = kwh + per_time, kr + per_time * (ledd - natt)
    return {"flyttet_kwh": round(kwh, 1), "spart_kr": round(kr)}


def basseng(db: DB, cfg: dict, fra: float, til: float, naa_temp: float, senk_til: float) -> dict:
    """Hva det sparer å skru bassenget ned mens dere er borte, og hvor lang tid det tar å varme opp igjen.

    Varmetapet er proporsjonalt med temperaturforskjellen til omgivelsene, men vi kjenner bare tapet ved dagens
    temperatur. Tapstallet (kWh per døgn og grad) får derfor et spenn: høyt når alt tapet følger forskjellen til
    uteluften, lavt når bare den delen som i målingene faktisk varierer med utetemperaturen, gjør det.
    """
    from .regning import spot_per_time  # her, siden regning → status → ferie ellers går i ring
    bc = cfg["basseng"]
    naa_temp = _tall(naa_temp, 20, 42, "vanntemperaturen nå")
    senk_til = _tall(senk_til, 5, 41, "temperaturen det senkes til")
    if senk_til >= naa_temp:
        raise ValueError("temperaturen det senkes til, må være lavere enn nå")
    ute = ute_per_time(db, 0, int(til) + 3600, varsel=True)
    dogn: dict[dt.date, list] = {}
    for r in db.alle("SELECT time, kwh, aktiv_sek FROM time_shelly WHERE enhet = 'basseng' ORDER BY time"):
        if r["time"] in ute:
            dogn.setdefault(lokal(r["time"]).date(), []).append((r["kwh"], r["aktiv_sek"], ute[r["time"]]))
    pkt = [(sum(x[2] for x in v) / len(v), sum(x[0] for x in v)) for v in dogn.values()
           if len(v) >= 23 and sum(x[1] for x in v) >= 0.98 * len(v) * 3600][-60:]
    if len(pkt) < MIN_DOGN:
        return {"feil": f"trenger minst {MIN_DOGN} hele døgn med måling (har {len(pkt)})"}
    mx, my = sum(p[0] for p in pkt) / len(pkt), sum(p[1] for p in pkt) / len(pkt)
    sxx = sum((p[0] - mx) ** 2 for p in pkt)
    stigning = -sum((p[0] - mx) * (p[1] - my) for p in pkt) / sxx if sxx else 0.0
    pumpe = bc["pumpe_w"] * 24 / 1000
    k_hoy = (my - pumpe) / (naa_temp - mx)
    k_lav = min(k_hoy, max(stigning, 0.4 * k_hoy))
    c = bc["liter"] / 1000 * KWH_PER_GRAD
    snitt_ute = mx  # timer etter værvarselet: snittet fra måleperioden
    timer = range(time_av(fra), time_av(til), 3600)
    spot = spot_per_time(db, time_av(fra), time_av(til))

    def spar(k: float) -> tuple[float, float, float]:
        """(kWh, kr, timer oppvarming etter hjemkomst) spart ved å senke, simulert time for time."""
        temp, kwh, kr = naa_temp, 0.0, 0.0
        for t in timer:
            u = ute.get(t, snitt_ute)
            tap = k / 24 * (temp - u)
            varme = 0.0 if temp - tap / c > senk_til else max(0.0, tap - (temp - senk_til) * c)
            temp += (varme - tap) / c
            d = k / 24 * (naa_temp - u) - varme
            kwh, kr = kwh + d, kr + d * _pris(cfg, t, spot.get(t))
        # Oppvarming etter hjemkomst, og tapet som er lavere mens den pågår
        t, n, u = time_av(til), 0, ute.get(time_av(til), snitt_ute)
        while temp < naa_temp - 0.05 and n < 200:
            tap, varme = k / 24 * (temp - u), bc["varme_w"] / 1000
            if (varme - tap) <= 0:
                n = 200
                break
            varme = min(varme, (naa_temp - temp) * c + tap)
            temp += (varme - tap) / c
            d = k / 24 * (naa_temp - u) - varme
            kwh, kr, t, n = kwh + d, kr + d * _pris(cfg, t), t + 3600, n + 1
        return kwh, kr, n

    lav, hoy = spar(k_lav), spar(k_hoy)
    kr_snitt = (lav[1] + hoy[1]) / 2
    kjent = [ute[t] for t in timer if t in ute]
    # Frost ved strømbrudd: tid til vannet når 0 °C i det kaldeste døgnet i perioden
    kaldest = min((sum(kjent[i:i + 24]) / 24 for i in range(0, max(1, len(kjent) - 23))), default=None) if len(kjent) >= 24 else None
    frys = lambda temp: round(24 * c / k_hoy * math.log((temp - kaldest) / -kaldest)) if kaldest is not None and kaldest < -1 else None
    return {"spart_kwh": [round(lav[0]), round(hoy[0])], "spart_kr": [round(lav[1]), round(hoy[1])],
            "oppvarming_timer": max(lav[2], hoy[2]), "dogn_kwh_naa": round(my, 1), "dogn": len(pkt),
            "vurdering": "nei" if kr_snitt < 50 else "litt" if kr_snitt < 150 else "ja",
            "kaldeste_dogn": round(kaldest, 1) if kaldest is not None else None,
            "frys_timer": {"naa": frys(naa_temp), "senket": frys(senk_til)} if kaldest is not None and kaldest < -1 else None,
            "varsel_dekker": round(len(kjent) / max(1, len(timer)), 2)}
