"""Ladeplan: hvilke timer bilen skal lade i vinduet fram til avreise.

Planen regnes i kWh: behovet (fra batteriprosent, eller bilens vanlige forbruk) fylles i de gunstigste timene,
der hver time har plass til taket minus husets vanlige forbruk. Lav effekt over mange nattetimer er derfor
naturlig. Timene rangeres etter nettleiens energiledd (pri 1) og deretter spotpris (pri 3, bra for nettet).
«Egendefinert antall timer» velger i stedet et fast antall timer. Effekten i hver time styres av vakta.

Avreisetiden er én for hverdager og én for helg og helligdager (også de bevegelige). Den står i config.toml, men kan
endres på websiden (innstilling «avreise»). En enkelt dato kan ha sin egen tid («avreise_unntak», brukt av langtur).
"""
import datetime as dt

from . import tariff
from .db import DB
from .regning import spot_per_time
from .tid import OSLO, helligdager, lokal


AVREISE, UNNTAK = "avreise", "avreise_unntak"


def _klokkeslett(v, navn: str) -> str:
    try:
        t = dt.time.fromisoformat(str(v))
    except ValueError:
        raise ValueError(f"{navn} må være et klokkeslett, f.eks. 07:00") from None
    return f"{t:%H:%M}"


def bruk_avreise(cfg: dict, db: DB):
    """Legg avreisetidene fra websiden inn i cfg (ved oppstart og etter endring)."""
    sc = cfg["styring"]
    if "_avreise_standard" not in sc:
        sc["_avreise_standard"] = {"hverdag": _klokkeslett(sc["avreise"], "avreise"),
                                   "helg": _klokkeslett(sc.get("avreise_helg") or sc["avreise"], "avreise_helg")}
    sc["_avreise"] = {**sc["_avreise_standard"], **(db.hent(AVREISE) or {})}
    sc["_avreise_unntak"] = db.hent(UNNTAK) or {}


def lagre_avreise(cfg: dict, db: DB, d: dict) -> dict:
    ny = {k: _klokkeslett(d[k], n) for k, n in (("hverdag", "Avreise på hverdager"), ("helg", "Avreise i helg")) if k in d}
    if not ny:
        raise ValueError("oppgi hverdag og/eller helg")
    db.lagre(AVREISE, {**(db.hent(AVREISE) or {}), **ny})
    bruk_avreise(cfg, db)
    return cfg["styring"]["_avreise"]


def sett_unntak(cfg: dict, db: DB, dato: dt.date, tid: str | None):
    """Egen avreisetid for én dato (None fjerner den). Gamle datoer ryddes bort."""
    u = {k: v for k, v in (db.hent(UNNTAK) or {}).items() if k >= (dt.date.today() - dt.timedelta(days=1)).isoformat()}
    u.pop(dato.isoformat(), None)
    if tid:
        u[dato.isoformat()] = _klokkeslett(tid, "Avreise")
    db.lagre(UNNTAK, u)
    bruk_avreise(cfg, db)


def avreise_for(cfg: dict, d: dt.date) -> dt.datetime:
    sc = cfg["styring"]
    tider = sc.get("_avreise") or {"hverdag": sc["avreise"], "helg": sc.get("avreise_helg") or sc["avreise"]}
    fri = d.weekday() >= 5 or d in helligdager(d.year)
    tid = sc.get("_avreise_unntak", {}).get(d.isoformat()) or tider["helg" if fri else "hverdag"]
    return dt.datetime.combine(d, dt.time.fromisoformat(tid), OSLO)


def vindu(cfg: dict, naa: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    """(start, avreise) for ladevinduet som pågår eller kommer: fra vindu_fra dagen før til avreise."""
    sc = cfg["styring"]
    avreise = next(a for a in (avreise_for(cfg, naa.date() + dt.timedelta(days=n)) for n in range(3)) if a > naa)
    start = dt.datetime.combine(avreise.date() - dt.timedelta(days=1), dt.time(sc["vindu_fra"]), OSLO)
    return start, avreise


def _blokker(timer: list[int]) -> int:
    timer = sorted(timer)
    return sum(1 for i, t in enumerate(timer) if i == 0 or t - timer[i - 1] > 3600)


def kapasitet(cfg: dict, t: int, tak: float | None, profil: dict, fart: float) -> float:
    """Forventet kWh bilen kan få i timen: taket minus husets vanlige forbruk, høyst vanlig ladefart.

    Under laveste ladestrøm pauses bilen, så da regnes timen som 0.
    """
    if tak is None:
        return fart
    sc = cfg["styring"]
    rom = min(fart, tak - profil.get(lokal(t).hour, 0.0))
    return round(rom, 2) if rom >= sc["min_strom"] * sc["volt"] / 1000 else 0.0


def lag(db: DB, cfg: dict, naa: dt.datetime, antall: int = 0, behov: int | None = None,
        kwh: float | None = None, tak: float | None = None, profil: dict | None = None, fart: float = 0.0,
        kwh_vindu: float | None = None, reserve_kwh: float = 0.0) -> dict:
    """Velger ladetimer i vinduet fram til avreise.

    - `kwh`: energien bilen trenger fra nå av. Timene fylles i prisrekkefølge til behovet er dekket, med
      forventet plass per time ut fra timetaket `tak` og husets vanlige forbruk `profil` (kWh per klokketime).
    - `reserve_kwh`: velg timer til så mye mer enn behovet. Ladingen starter da tidligere og er normalt ferdig i god
      tid, så målet nås også om strømmen må skrus ned underveis. Gjelder ikke for `rekker_ikke`.
    - `kwh_vindu`: som `kwh`, men for hele vinduet; det som allerede er ladet i vinduet trekkes fra.
    - ellers `antall` timer totalt (ladede timer teller med), eller `behov` timer fra nå av.
    """
    sc = cfg["styring"]
    start, avreise = vindu(cfg, naa)
    s_ts, a_ts = int(start.timestamp()), int(avreise.timestamp())
    naa_ts = naa.timestamp()
    denne = int(naa_ts) // 3600 * 3600
    spot = spot_per_time(db, s_ts, a_ts)
    kjent = list(spot.values())
    snitt = sum(kjent) / len(kjent) if kjent else None
    ladet = {r["time"]: r["kwh"] for r in db.alle("SELECT time, kwh FROM time_lader_egen WHERE time >= ? AND time < ?",
                                                  s_ts, a_ts)}
    if kwh_vindu is not None:
        kwh = max(0.0, kwh_vindu - sum(ladet.values()))

    timer = []
    for t in range(s_ts, a_ts, 3600):
        energiledd, lav = tariff.energiledd(cfg, lokal(t))
        x = {"start": t, "energiledd": energiledd, "lavtariff": lav, "spot": spot.get(t),
             "ladet_kwh": round(ladet.get(t, 0.0), 2), "forbi": t < denne, "valgt": False}
        if kwh is not None and not x["forbi"]:
            andel = max(0.0, min(t + 3600, a_ts) - max(t, naa_ts)) / 3600  # også når avreise er midt i en time
            x["plass_kwh"] = round(kapasitet(cfg, t, tak, profil or {}, fart) * andel, 2)
        timer.append(x)

    brukt = sum(1 for x in timer if x["forbi"] and x["ladet_kwh"] >= sc["ladetime_min_kwh"])
    kandidater = [x for x in timer if not x["forbi"]]
    nokkel = lambda x: (round(x["energiledd"], 4), x["spot"] if x["spot"] is not None else (snitt or 0.0), x["start"])
    pris = lambda x: nokkel(x)[0] * 1000 + nokkel(x)[1]

    if kwh is not None:
        maal_kwh = kwh + reserve_kwh if kwh > 0.05 else kwh
        valgt, sum_kwh = [], 0.0
        for x in sorted(kandidater, key=nokkel):
            if sum_kwh >= maal_kwh - 0.05:
                break
            if x["plass_kwh"] > 0:
                valgt.append(x)
                sum_kwh += x["plass_kwh"]
        # Mange separate blokker gir mange stopp: velg da den billigste sammenhengende rekka som dekker behovet.
        if valgt and _blokker([x["start"] for x in valgt]) > sc["maks_blokker"]:
            beste = None
            for i in range(len(kandidater)):
                tot, kost = 0.0, 0.0
                for j in range(i, len(kandidater)):
                    tot += kandidater[j]["plass_kwh"]
                    kost += pris(kandidater[j]) * kandidater[j]["plass_kwh"]
                    if tot >= maal_kwh - 0.05:
                        if beste is None or kost < beste[0]:
                            beste = (kost, [x for x in kandidater[i:j + 1] if x["plass_kwh"] > 0])
                        break
            if beste:
                valgt = beste[1]
        behov = len(valgt)
        antall = brukt + behov
        rekker_ikke = sum(x["plass_kwh"] for x in kandidater) < kwh - 0.05
    else:
        if behov is None:
            behov = max(0, antall - brukt)
        else:
            antall = brukt + behov
        valgt = sorted(kandidater, key=nokkel)[:behov]
        if behov and _blokker([x["start"] for x in valgt]) > sc["maks_blokker"] and len(kandidater) >= behov:
            kost = lambda rekke: sum(pris(x) for x in rekke)
            valgt = min((kandidater[i:i + behov] for i in range(len(kandidater) - behov + 1)), key=kost)
        rekker_ikke = behov > len(kandidater)
    for x in valgt:
        x["valgt"] = True
    return {"start": s_ts, "avreise": a_ts, "antall": antall, "brukt": brukt, "behov": behov,
            "behov_kwh": round(kwh, 1) if kwh is not None else None,
            "planlagt_kwh": round(sum(x.get("plass_kwh", 0.0) for x in valgt), 1) if kwh is not None else None,
            "ladet_kwh": round(sum(ladet.values()), 1),
            "timer": timer, "valgte": sorted(x["start"] for x in valgt),
            "mangler_spot": sum(1 for x in kandidater if x["spot"] is None), "rekker_ikke": rekker_ikke}
