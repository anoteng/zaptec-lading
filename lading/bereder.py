"""Når varmtvannsberederen skal vente med å varme. Selve releet slås i shelly.py, alltid med timer i Shellyen.

Grunner, og hvor lenge den er av:
- ferie:    på dagtariff mens huset er tomt (ferie.py).
- topp:     timen ville ellers passert timetaket (kapasitetstrinnet styringen sikter på): av ut timen. Rekkefølgen er
            senk bilen → kutt berederen → pause bilen.
- dusj:     noen har brukt mye varmtvann på ettermiddagen eller kvelden på en hverdag: vent til natt-tariffen. Bare når
            tanken var full før tappingen, så det er vann igjen til flere.
- bil:      bilen lader og har for dårlig tid til avreise: berederen venter til bilen er i rute, senest til avreise.

Når releet er av, vet vi ikke hvor mye vann som brukes. Derfor er den aldri av mer enn MAKS_AV_T (unntatt ferie), og
slår noen den på (Google Home, «Varm nå» på websiden), får den stå på til neste morgen.

[bereder] styring = av / dryrun (logger hva den ville gjort) / aktiv. Feriemodus virker uansett.
"""
import datetime as dt

from . import ferie, tariff
from .db import DB
from .tid import OSLO, lokal, time_av
from .tilstand import Tilstand

BEREDER_KW = 1.9
AKTIV_W = 1000           # elementet er på
DUSJ_KWH = 0.9           # mer sammenhengende varming enn dette er tapping; ren ettervarming er ca. 0,6 kWh
FULL_FOER_T = 8          # tanken må ha vært full så kort tid før tappingen
DUSJ_MIN_SEK = 1800      # ikke vent hvis natt-tariffen starter så snart
TOPP_FRA_MIN, TOPP_REST_MIN, TOPP_VEDVARER = 5, 3, 60
TOPP_SNITT_SEK = 180
BIL_LEDIG_KWH, BIL_OK_KWH = 5.0, 8.0  # mindre ledig plass enn dette før avreise: bilen først, til den har dette
MAKS_AV_T = 14
HVIL_T = 4               # etter så lang tid av får den varme i fred så lenge
MORGEN_KL = 5            # manuelt på gjelder til dette klokkeslettet

TEKST = {"ferie": "feriemodus, varmer på natt-tariff", "topp": "holder timen under effektgrensen",
         "dusj": "varmer opp igjen på natt-tariff", "bil": "bilen må bli klar først"}


def neste_lav(cfg: dict, ts: float) -> float:
    t = time_av(ts) + 3600
    while not tariff.energiledd(cfg, lokal(t))[1]:
        t += 3600
    return t


def neste_morgen(ts: float) -> float:
    d = lokal(ts)
    m = dt.datetime.combine(d.date(), dt.time(MORGEN_KL), OSLO)
    return (m if m > d else dt.datetime.combine(d.date() + dt.timedelta(days=1), dt.time(MORGEN_KL), OSLO)).timestamp()


class Vurdering:
    """Husker det som trengs mellom avlesningene: sammenhengende varming, toppen som varer, og om bilen går foran."""

    def __init__(self, cfg: dict, db: DB, tilstand: Tilstand):
        self.cfg, self.db, self.tilstand = cfg, db, tilstand
        self.bc = cfg["bereder"]
        self.okt: dict | None = None      # {fra, sist, kwh, full}: varmingen som pågår
        self.topp_fra: float | None = None
        self.topp_time: int | None = None
        self.dusj_til = 0.0
        self.bil = False

    def maalt(self, ts: float, w: float, kwh: float, sist_aktiv: float, sist_full: float):
        """Kalles for hver avlesning, før sist_aktiv oppdateres."""
        if w >= AKTIV_W:
            if not self.okt or ts - self.okt["sist"] > 300:
                self.okt = {"fra": ts, "sist": ts, "kwh": 0.0, "full": sist_full >= sist_aktiv and ts - sist_full < FULL_FOER_T * 3600}
            self.okt["kwh"] += kwh
            self.okt["sist"] = ts

    def _topp(self, ts: float, w: float) -> float | None:
        denne, h, st = time_av(ts), self.tilstand.hus, self.tilstand.styring or {}
        if self.topp_time == denne:
            return denne + 3600
        tak, lader = (st.get("tak") or {}).get("kwh"), self.tilstand.lader or {}
        rest = denne + 3600 - ts
        if tak is None or w < AKTIV_W or not h or ts - h["mottatt"] > 60 or h.get("time_kwh") is None \
                or time_av(h["ts"]) != denne or ts - denne < TOPP_FRA_MIN * 60 or rest < TOPP_REST_MIN * 60:
            self.topp_fra = None
            return None
        r = self.db.en("SELECT AVG(effekt_w) e FROM maling WHERE ts >= ?", int(ts - TOPP_SNITT_SEK))
        lader_kw = (lader.get("effekt_w") or 0.0) / 1000
        hus_kw = max(0.0, min(x for x in (r and r["e"], h["effekt_w"]) if x is not None) / 1000 - lader_kw)
        sc = self.cfg["styring"]
        if (st.get("overstyring") or {}).get("type") == "lad_naa":
            bil_kw = lader_kw
        else:
            bil_kw = sc["min_strom"] * sc["volt"] / 1000 if st.get("onsket") and not st.get("ferdig") and lader.get("modus") in (2, 3, 5) else 0.0
        if h["time_kwh"] + (hus_kw + bil_kw) * rest / 3600 <= tak:
            self.topp_fra = None
            return None
        self.topp_fra = self.topp_fra or ts
        if ts - self.topp_fra < TOPP_VEDVARER:
            return None
        self.topp_time, self.topp_fra = denne, None
        return denne + 3600

    def _dusj(self, ts: float, w: float) -> float | None:
        if ts < self.dusj_til:
            return self.dusj_til
        o = self.okt
        if not o or w < AKTIV_W or o["kwh"] < DUSJ_KWH or not o["full"] or lokal(ts).hour < self.bc["dusj_fra"] \
                or tariff.energiledd(self.cfg, lokal(ts))[1]:
            return None
        til = neste_lav(self.cfg, ts)
        if til - ts < DUSJ_MIN_SEK:
            return None
        self.dusj_til = til
        return til

    def _bil(self, ts: float, w: float) -> float | None:
        st, lader, h = self.tilstand.styring or {}, self.tilstand.lader or {}, self.tilstand.hus
        p, tak, trenger = st.get("plan") or {}, (st.get("tak") or {}).get("kwh"), st.get("trenger_kwh")
        if ts - st.get("ts", 0) > 180 or lader.get("modus") not in (2, 3, 5) or st.get("ferdig") or not st.get("onsket") \
                or not trenger or trenger < 1 or tak is None or not h or st.get("etterslep") or p.get("avreise", 0) <= ts:
            self.bil = False
            return None
        fart = p.get("fart") or 6.0
        ledig = sum(x.get("plass_kwh") or 0.0 for x in p["timer"] if not x["forbi"]) - trenger
        # Er det plass til begge under taket, hjelper det ikke bilen at berederen venter.
        annet = max(0.0, h["effekt_w"] / 1000 - (lader.get("effekt_w") or 0.0) / 1000 - w / 1000)
        trangt = tak - annet - BEREDER_KW < fart
        self.bil = trangt and ledig < (BIL_OK_KWH if self.bil else BIL_LEDIG_KWH)
        return p["avreise"] if self.bil else None

    def onske(self, ts: float, w: float) -> tuple[float, str] | None:
        """(av til, grunn) når berederen bør være av nå, ellers None."""
        f = ferie.aktiv(self.db, ts)
        til = ferie.av_til(self.cfg, f, ts) if f else None
        if til:
            return til, "ferie"
        if self.bc["styring"] not in ("aktiv", "dryrun"):
            return None
        kand = [(t, g) for t, g in ((self._topp(ts, w), "topp"), (self._bil(ts, w), "bil"), (self._dusj(ts, w), "dusj")) if t]
        return max(kand) if kand else None
