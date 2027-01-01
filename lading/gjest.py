"""Andre biler i laderen (gjestebil): kjenne dem igjen, lade dem riktig og regne ut nøyaktig hva ladingen kostet.

Gjenkjenning: laderen vet ikke hvilken bil den lader. Men vår egen bil våkner i løpet av sekunder når laderen stopper
eller starter igjen midt i en økt, og da svarer OBD-modulen med ferske målinger. Rett etter innplugging er det ikke til å
stole på: bilen er gjerne alt våken etter kjøreturen, og kan sovne uten å ha meldt at den lader. Derfor testes det: melder
ikke bilen at den får strøm, pauses laderen kort når bilen er stille. Våkner den, er det vår, ellers er det en annen bil,
og ladingen fortsetter. Uten OBD-modul, eller når det blir feil, velges bilen på websiden.

En gjestebil lades med en gang til den er full eller kobles fra, uansett vår egen bils batterinivå og plan, men under
effektvakta. «Lad nå» gir full effekt.

Energi: Zaptec lagrer hver økt med signert målerstand (OCMF) ved start, hver hele time og slutt. Den hentes når bilen
kobles fra og er fasit. Så lenge økta pågår, brukes laderens effekt. Kostnaden er den faktiske: spot + påslag, etter
Norgespris/strømstønad, + nettleiens energiledd for timene det ble ladet. Et høyere kapasitetstrinn vises for seg.
"""
import asyncio
import datetime as dt
import html
import json
import logging
import time

import aiohttp

from . import regning, status, tariff, varsel
from .db import DB
from .tid import lokal, maanedstart, time_av
from .tilstand import Tilstand
from .zaptec import Zaptec, _signerte_avlesninger

log = logging.getLogger("lading.gjest")
NOKKEL, NAVN = "laderbil", "gjest_navn"
VENT_SEK = 180       # så lenge får vår egen bil på seg til å våkne etter en start eller stopp
FOR_SEK = 100        # laderen leses hvert minutt, så hendelsen kan ha skjedd litt før vi så den
HOLD_SEK = 420       # nyss tilkoblet og ukjent bil: la planen vente så lenge, til vi vet hvem det er
TEST_FRA_SEK = 60    # test tidligst så lenge etter innplugging …
STILLE_FOER_SEK = 50  # … og når bilen vår har vært stille så lenge, så en ny måling må komme av testen
TEST_SVAR_SEK = 75   # bilen våkner normalt i løpet av 10 s etter stoppet
HENT_SEK = 6 * 3600
STILLE_SEK = 86400   # har ikke OBD-modulen svart på så lenge, kan den ikke brukes til å kjenne igjen bilen


class Bilvalg:
    """Hvem som står i laderen: «egen», «gjest» eller None (ikke avgjort)."""

    def __init__(self, cfg: dict, db: DB, tilstand: Tilstand):
        self.db, self.tilstand = db, tilstand
        self.har_modul = bool((cfg.get("bil") or {}).get("adresse", "").strip())
        self.st: dict | None = db.hent(NOKKEL)   # {okt, hvem, kilde, sikker, hendelse: {ts, start}, laderpaa}
        self.sist_regnet = 0.0

    def _lagre(self):
        self.db.lagre(NOKKEL, self.st)

    @property
    def hvem(self) -> str | None:
        return (self.st or {}).get("hvem")

    def holder(self, naa: float) -> bool:
        return bool(self.st) and self.st["hvem"] is None and naa - self.st["okt"] < HOLD_SEK

    def _sett(self, hvem: str, kilde: str, sikker: bool = True):
        self.st.update(hvem=hvem, kilde=kilde, sikker=sikker, test=None)
        self._lagre()
        if hvem == "gjest":
            start_okt(self.db, self.st["okt"])
        else:
            self.db.x("UPDATE ladeokt SET gjest = 0, navn = NULL WHERE slutt IS NULL AND ABS(start - ?) < 240", self.st["okt"])
            regn_timer(self.db)
        log.info("i laderen: %s (%s%s)", hvem, kilde, "" if sikker else ", usikker")

    def skal_teste(self, naa: float) -> bool:
        """Nå er det riktig å pause laderen kort for å se om bilen vår våkner."""
        b, l = self.tilstand.bil or {}, self.tilstand.lader or {}
        return bool(self.har_modul and self.holder(naa) and not self.st.get("test") and naa - self.st["okt"] >= TEST_FRA_SEK
                    and l.get("modus") == 3 and (l.get("effekt_w") or 0) > 1000 and b.get("via") == "lokalt"
                    and naa - b.get("mottatt", 0) < 60 and naa - b.get("ts", naa) >= STILLE_FOER_SEK)

    def test_startet(self, naa: float):
        self.st["test"] = naa
        self._lagre()

    def tester(self, naa: float) -> bool:
        return bool(self.st and self.st.get("test") and self.hvem is None and naa - self.st["test"] < 240)

    def velg(self, hvem: str):
        if hvem not in ("egen", "gjest"):
            raise ValueError("hvem må være egen eller gjest")
        if not self.st:
            raise ValueError("det står ingen bil i laderen")
        self._sett(hvem, "manuelt")

    async def oppdater(self, naa: float) -> str | None:
        l = self.tilstand.lader or {}
        if l.get("ts") is None or naa - l["ts"] > 300 or l.get("modus") not in (1, 2, 3, 5):
            return self.hvem
        paa = l["modus"] == 3
        if l["modus"] == 1:
            if self.st:
                if self.st["hvem"] == "gjest":
                    self.db.x("UPDATE ladeokt SET slutt = ? WHERE slutt IS NULL AND ABS(start - ?) < 240", l["ts"], self.st["okt"])
                    regn_timer(self.db)
                self.st = None
                self._lagre()
            return None
        if not self.st:
            # Finn når den ble koblet til, også når tjenesten starter midt i en økt.
            r = self.db.en("SELECT MIN(ts) t FROM lader WHERE ts > COALESCE((SELECT MAX(ts) FROM lader WHERE modus = 1), 0)")
            okt = (r and r["t"]) or l["ts"]
            gammel = naa - okt > 2 * HOLD_SEK
            self.st = {"okt": okt, "hvem": "egen" if gammel or not self.har_modul else None, "kilde": "antatt", "sikker": False,
                       "hendelse": None if gammel else {"ts": l["ts"], "start": paa}, "paa": paa}
            self._lagre()
        elif paa != self.st["paa"]:
            self.st.update(paa=paa, hendelse={"ts": l["ts"], "start": paa})
            self._lagre()
        await self._vurder(naa, l)
        if self.hvem == "gjest" and naa - self.sist_regnet > 60:
            self.sist_regnet = naa
            regn_timer(self.db)
        return self.hvem

    async def _vurder(self, naa: float, l: dict):
        h, b = self.st.get("hendelse"), self.tilstand.bil or {}
        if not self.har_modul or self.st["kilde"] == "manuelt":
            return
        maalt, leverer = b.get("ts", 0), l["modus"] == 3 and (l.get("effekt_w") or 0) > 1000
        if leverer and (b.get("lade_v") or 0) > 100 and maalt >= self.st["okt"] - 20 and naa - maalt < 120:  # sikkert vår
            self.st["hendelse"] = None
            if self.hvem != "egen" or not self.st["sikker"]:
                self._sett("egen", "bilen melder at den lader")
            return
        if not h:
            return
        test = self.st.get("test")
        if test and self.hvem is None:
            if h["start"] or h["ts"] < test or naa - h["ts"] < TEST_SVAR_SEK:
                return  # vent på at laderen har stoppet, og på at bilen får svart
            self.st["hendelse"] = None
            if maalt >= test - 5:
                self._sett("egen", f"bilen vår våknet {max(0, maalt - test):.0f} s etter at laderen stoppet")
            else:
                await self._gjest("bilen vår våknet ikke da laderen stoppet", True)
            return
        faar_ikke = h["start"] and leverer and maalt >= h["ts"] + 75 and (b.get("lade_v") or 0) < 50
        if self.hvem is None and faar_ikke:
            self.st["hendelse"] = None
            await self._gjest("bilen vår er våken, men får ikke strøm", True)
            return
        if naa - h["ts"] < VENT_SEK:
            return
        vaaken = maalt >= h["ts"] - FOR_SEK
        hjemme = b.get("via") == "lokalt" and naa - b.get("mottatt", 0) < 120
        if self.hvem is None and hjemme and leverer and self.holder(naa):
            return  # testen avgjør
        self.st["hendelse"] = None
        self._lagre()
        if faar_ikke or not vaaken:
            if self.hvem == "gjest" or (self.hvem == "egen" and self.st["sikker"] and not hjemme):
                return  # modulen svarer ikke akkurat nå: ikke bytt mening
            if naa - b.get("mottatt", b.get("ts", 0)) > STILLE_SEK:
                if self.hvem is None:
                    self._sett("egen", "antatt, OBD-modulen svarer ikke", False)
                    await varsel.send("Hvilken bil står i laderen?", "OBD-modulen har ikke svart på over et døgn, så jeg regner med at "
                                      "det er deres egen bil. Er det en annen, velg det under Bil.", "default", "electric_plug", lenke_til="#bil")
                return
            await self._gjest("bilen vår får ikke strøm" if faar_ikke else "bilen vår våknet ikke", hjemme)
        elif self.hvem != "gjest":
            self._sett("egen", "bilen vår er våken", self.hvem == "egen")

    async def _gjest(self, kilde: str, sikker: bool):
        self._sett("gjest", kilde, sikker)
        await varsel.send("En annen bil står i laderen", f"{navn(self.db)} lades til den er full eller kobles fra, og får egen "
                          "kvittering. Er det deres egen bil, rett det under Bil.", "default", "electric_plug", lenke_til="#bil")


# --- ladeøkter ---
def navn(db: DB) -> str:
    return db.hent(NAVN) or "Annen bil"


def start_okt(db: DB, ts: float):
    r = db.en("SELECT id FROM ladeokt WHERE ABS(start - ?) < 240 ORDER BY ABS(start - ?) LIMIT 1", ts, ts)
    if r:
        db.x("UPDATE ladeokt SET gjest = 1, navn = COALESCE(navn, ?) WHERE id = ?", navn(db), r["id"])
    else:
        db.x("INSERT INTO ladeokt (start, gjest, navn) VALUES (?, 1, ?)", ts, navn(db))
    regn_timer(db)


def merk(db: DB, okt_id: int, gjest: bool, nytt_navn: str | None):
    if not db.en("SELECT 1 FROM ladeokt WHERE id = ?", okt_id):
        raise ValueError("fant ikke ladeøkta")
    n = str(nytt_navn or "").strip()[:60]
    if n:
        db.lagre(NAVN, n)
    db.x("UPDATE ladeokt SET gjest = ?, navn = ? WHERE id = ?", int(gjest), n or navn(db), okt_id)
    regn_timer(db)


def _biter(db: DB, fra: float, til: float) -> list[tuple[float, float]]:
    """(tidspunkt, kWh) mellom hver avlesning av laderens effekt, delt ved timeskifte."""
    ut, f = [], None
    for r in db.alle("SELECT ts, effekt_w w FROM lader WHERE ts BETWEEN ? AND ? ORDER BY ts", int(fra) - 90, int(til) + 90):
        if f and r["ts"] - f["ts"] < 300:
            t, snitt = f["ts"], (f["w"] + r["w"]) / 2
            while t < r["ts"]:
                s = min(r["ts"], time_av(t) + 3600)
                ut.append(((t + s) / 2, snitt * (s - t) / 3.6e6))
                t = s
        f = r
    return ut


def timer(db: DB, o: dict) -> dict[int, float]:
    """kWh per klokketime i økta. Med signerte avlesninger er summen lik målerens; effekten fordeler bare mellom timene."""
    biter = _biter(db, o["start"], o["slutt"] or time.time())
    ut: dict[int, float] = {}
    if not o["avlesninger"]:
        for t, k in biter:
            if k > 0:
                ut[time_av(t)] = ut.get(time_av(t), 0.0) + k
        return ut
    a = json.loads(o["avlesninger"])
    for (t0, k0), (t1, k1) in zip(a, a[1:]):
        dk = k1 - k0
        if dk <= 0:
            continue
        inni = [(time_av(t), k) for t, k in biter if t0 <= t < t1 and k > 0]
        sum_k = sum(k for _, k in inni)
        if sum_k <= 0:  # mangler effektmålinger: fordel jevnt
            t, inni = t0, []
            while t < t1:
                s = min(t1, time_av(t) + 3600)
                inni.append((time_av(t), s - t))
                t = s
            sum_k = t1 - t0
        for h, k in inni:
            ut[h] = ut.get(h, 0.0) + dk * k / sum_k
    return ut


def regn_timer(db: DB):
    """time_gjest: gjestebilenes kWh per time, som trekkes fra vår egen bils forbruk (visningen time_lader_egen)."""
    rader = [(h, o["id"], k) for o in db.alle("SELECT * FROM ladeokt WHERE gjest = 1") for h, k in timer(db, o).items()]
    db.x("DELETE FROM time_gjest")
    for r in rader:
        db.x("INSERT INTO time_gjest VALUES (?, ?, ?)", *r)


def kostnad(db: DB, cfg: dict, o: dict) -> dict:
    """Nøyaktig kostnad for økta, time for time."""
    tt = sorted(timer(db, o).items())
    spot = regning.spot_per_time(db, tt[0][0], tt[-1][0] + 3600) if tt else {}
    tot, rader = regning.Sum(), []
    for t, k in tt:
        s = regning.Sum()
        s.legg_til(cfg, t, k, spot.get(t), hel_time=False)
        tot.legg_til(cfg, t, k, spot.get(t), hel_time=False)
        rader.append({"time": t, "kwh": round(k, 3), "strom_kr": s.kraft - s.stotte, "nettleie_kr": s.energiledd,
                      "kr": s.kraft - s.stotte + s.energiledd})
    a = json.loads(o["avlesninger"]) if o["avlesninger"] else None
    kwh = round(a[-1][1] - a[0][1], 3) if a else round(tot.kwh, 2)
    ut = {"id": o["id"], "navn": o["navn"], "gjest": bool(o["gjest"]), "start": o["start"], "slutt": o["slutt"], "signert": bool(a),
          "maaler": [a[0][1], a[-1][1]] if a else None, "kwh": kwh, "strom_kr": round(tot.kraft - tot.stotte, 2),
          "nettleie_kr": round(tot.energiledd, 2), "kr": round(round(tot.kraft - tot.stotte, 2) + round(tot.energiledd, 2), 2), "timer": rader,
          "kapasitet": None}
    if o["gjest"] and tt:
        ut["kapasitet"] = _kapasitet(db, cfg, lokal(tt[-1][0]).date().replace(day=1), dict(tt))
    return ut


def _kapasitet(db: DB, cfg: dict, mnd: dt.date, okt: dict[int, float]) -> dict | None:
    """Løfter økta måneden til et høyere kapasitetstrinn (slik det ligger an nå)?"""
    serie = status.timeserie(db, maanedstart(mnd), maanedstart(regning.neste_maaned(mnd)))
    uten = {t: {**v, "hus": max(0.0, v["hus"] - okt.get(t, 0.0))} if v.get("hus") is not None else v for t, v in serie.items()}
    trinn = tariff.for_dato(cfg, mnd)["trinn"]
    med_tr, uten_tr = (status.trinn_for(status.topp3_snitt([v["kwh"] for v in status.dognmaks(s).values()]), trinn) for s in (serie, uten))
    kr = med_tr["kr"] - uten_tr["kr"]
    return {"maaned": mnd.isoformat()[:7], "fra": uten_tr["nr"], "til": med_tr["nr"], "kr": kr} if kr > 0 else None


def liste(db: DB, cfg: dict) -> dict:
    gj = [kostnad(db, cfg, o) for o in db.alle("SELECT * FROM ladeokt WHERE gjest = 1 ORDER BY start DESC LIMIT 100")]
    andre = [{"id": o["id"], "start": o["start"], "slutt": o["slutt"], "kwh": o["kwh"]}
             for o in db.alle("SELECT * FROM ladeokt WHERE gjest = 0 AND kwh >= 0.1 ORDER BY start DESC LIMIT 12")]
    return {"navn": navn(db), "gjester": gj, "egne": andre}


# --- henting fra Zaptec ---
async def hent_okter(z: Zaptec, db: DB, cfg: dict) -> list[int]:
    """Lagre øktene fra Zaptecs ladehistorikk. Gir id-ene til gjesteøkter som nettopp fikk signert målerstand."""
    d = await z.get(f"/api/chargehistory?ChargerId={cfg['zaptec']['charger_id']}&PageSize=50&DetailLevel=1")
    ts = lambda s: dt.datetime.fromisoformat(s).replace(tzinfo=dt.timezone.utc).timestamp()
    nye = []
    for x in d.get("Data", []):
        a = sorted(_signerte_avlesninger(x.get("SignedSession")))
        if len(a) < 2:
            continue
        start, slutt = ts(x["StartDateTime"]), ts(x["EndDateTime"])
        r = db.en("SELECT * FROM ladeokt WHERE ABS(start - ?) < 240 ORDER BY ABS(start - ?) LIMIT 1", start, start)
        v = (start, slutt, round(a[-1][1] - a[0][1], 3), json.dumps(a))
        if r and not r["avlesninger"]:
            db.x("UPDATE ladeokt SET start = ?, slutt = ?, kwh = ?, avlesninger = ? WHERE id = ?", *v, r["id"])
            if r["gjest"]:
                nye.append(r["id"])
        elif not r:
            db.x("INSERT INTO ladeokt (start, slutt, kwh, avlesninger, gjest) VALUES (?, ?, ?, ?, 0)", *v)
    if nye:
        regn_timer(db)
    return nye


async def kjor(cfg: dict, db: DB, tilstand: Tilstand, http: aiohttp.ClientSession):
    z = Zaptec(http, cfg["hemmelig"]["ZAPTEC_USER"], cfg["hemmelig"]["ZAPTEC_PASSWORD"])
    sist, tilkoblet, proev_til = 0.0, None, 0.0
    await asyncio.sleep(45)  # ikke logg inn hos Zaptec samtidig med de andre oppgavene (gir HTTP 503)
    while True:
        try:
            naa, m = time.time(), (tilstand.lader or {}).get("modus")
            if m in (1, 2, 3, 5):
                if tilkoblet and m == 1:
                    proev_til = naa + 3600  # Zaptec bruker litt tid på å gjøre økta ferdig
                tilkoblet = m != 1
            mangler = db.en("SELECT 1 FROM ladeokt WHERE slutt IS NOT NULL AND avlesninger IS NULL")
            if naa - sist > (120 if mangler or naa < proev_til else HENT_SEK):
                sist = naa
                for i in await hent_okter(z, db, cfg):
                    k = kostnad(db, cfg, db.en("SELECT * FROM ladeokt WHERE id = ?", i))
                    if k["kwh"] >= 0.1:
                        await varsel.send(f"{k['navn']}: lading ferdig", f"{_tall(k['kwh'], 3)} kWh, {_tall(k['kr'], 2)} kr. "
                                          "Kvitteringen ligger under Bil.", "default", "receipt", lenke_til="#bil")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("ladehistorikk: %s", e)
        await asyncio.sleep(30)


# --- kvittering ---
def _tall(x: float, d: int) -> str:
    return f"{x:,.{d}f}".replace(",", " ").replace(".", ",")


def kvittering(db: DB, cfg: dict, okt_id: int) -> str | None:
    o = db.en("SELECT * FROM ladeokt WHERE id = ? AND gjest = 1", okt_id)
    if not o:
        return None
    k = kostnad(db, cfg, o)
    tid = lambda t: f"{lokal(t):%d.%m.%Y kl. %H:%M}"
    ordninger = []  # økta kan gå over i en ny periode, f.eks. ved årsskiftet
    for t in k["timer"] or [{"time": o["start"]}]:
        x = regning.ordning(cfg, lokal(t["time"]).date())
        if x not in ordninger:
            ordninger.append(x)
    ordtekst = " og ".join(f"Norgespris på {_tall(x['pris'] * 100, 2).rstrip('0').rstrip(',')} øre/kWh" if x["ordning"] == "norgespris"
                           else "strømstønad" if x["ordning"] == "stromstotte" else "spotpris uten støtte" for x in ordninger)
    rad = lambda *c: "<tr>" + "".join(f"<td{' class=n' if i else ''}>{x}</td>" for i, x in enumerate(c)) + "</tr>"
    timer_ = "".join(rad(f"{lokal(t['time']):%d.%m. kl. %H}–{(lokal(t['time'] + 3600)):%H}", _tall(t["kwh"], 3), _tall(t["strom_kr"], 2),
                         _tall(t["nettleie_kr"], 2), _tall(t["kr"], 2)) for t in k["timer"] if t["kwh"] >= 0.0005)
    info = [("Bil", html.escape(k["navn"] or "")), ("Koblet til", tid(k["start"])),
            ("Koblet fra", tid(k["slutt"]) if k["slutt"] else "pågår")]
    if k["maaler"]:
        info += [("Målerstand start", f"{_tall(k['maaler'][0], 3)} kWh"), ("Målerstand slutt", f"{_tall(k['maaler'][1], 3)} kWh")]
    merk_ = ("Forbruket er laderens signerte målerstand (Zaptec)." if k["signert"] else
             "<b>Foreløpig:</b> laderens signerte målerstand kommer noen minutter etter at bilen er koblet fra.")
    strom = f"spotpris med mva og påslag, etter {ordtekst}" + (f" (ny sats fra {lokal(dt.datetime.fromisoformat(ordninger[1]['fra']).timestamp()):%d.%m.%Y})"
                                                              if len(ordninger) > 1 else "")
    return f"""<!doctype html><html lang="nb"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kvittering lading {lokal(k['start']):%Y-%m-%d}</title><style>
body{{font:15px/1.5 system-ui,sans-serif;color:#111;background:#fff;max-width:640px;margin:0 auto;padding:24px 16px}}
h1{{font-size:22px;margin:0 0 12px}} table{{border-collapse:collapse;width:100%;margin:14px 0}} td,th{{text-align:left;padding:5px 8px 5px 0;border-bottom:1px solid #ddd}}
.n{{text-align:right;font-variant-numeric:tabular-nums}} .sum td{{font-weight:700;border-top:2px solid #111;border-bottom:0}}
.stor{{font-size:28px;font-weight:700}} p{{color:#444;font-size:13px}} button{{font:inherit;padding:8px 14px}} @media print{{button{{display:none}}}}</style>
<h1>Kvittering for elbillading</h1><div class="stor">{_tall(k['kwh'], 3)} kWh · {_tall(k['kr'], 2)} kr</div>
<table>{''.join(f'<tr><td>{a}</td><td class=n>{b}</td></tr>' for a, b in info)}</table>
<table><tr><th>Time</th><th class=n>kWh</th><th class=n>Strøm kr</th><th class=n>Nettleie kr</th><th class=n>Sum kr</th></tr>{timer_}
<tr class="sum"><td>Sum</td><td class=n>{_tall(k['kwh'], 3)}</td><td class=n>{_tall(k['strom_kr'], 2)}</td><td class=n>{_tall(k['nettleie_kr'], 2)}</td><td class=n>{_tall(k['kr'], 2)}</td></tr></table>
<p>{merk_} Strøm er {strom}. Nettleie er energileddet for timene det ble ladet. Alle beløp er med mva og avgifter. Faste beløp i nettleien er ikke med.</p>
<button onclick="print()">Skriv ut eller lagre som PDF</button></html>"""
