"""SQLite-lagring. Alle tider er epoch-sekunder (UTC)."""
import json
import sqlite3
from pathlib import Path

SKJEMA = """
CREATE TABLE IF NOT EXISTS maling (          -- Tibber Pulse, hvert ~10. s
  ts INTEGER PRIMARY KEY, effekt_w REAL, time_kwh REAL, maaler_kwh REAL,
  i1 REAL, i3 REAL, u1 REAL, u2 REAL, u3 REAL);
CREATE TABLE IF NOT EXISTS maalerstand (     -- endringer i HAN-målerens telleverk (kommer ca. hver time)
  ts INTEGER PRIMARY KEY, kwh REAL);
CREATE TABLE IF NOT EXISTS time_hus (        -- husets forbruk per klokketime fra tre kilder
  time INTEGER PRIMARY KEY, estimat REAL, maaler REAL, elvia REAL, elvia_verifisert INTEGER);
CREATE TABLE IF NOT EXISTS lader (           -- Zaptec-status, hvert minutt
  ts INTEGER PRIMARY KEY, online INTEGER, modus INTEGER, effekt_w REAL, okt_kwh REAL,
  strom_satt REAL, i1 REAL, i2 REAL, i3 REAL, final_stop INTEGER);
CREATE TABLE IF NOT EXISTS time_lader (      -- laderens energi per klokketime (integrert effekt)
  time INTEGER PRIMARY KEY, kwh REAL);
CREATE TABLE IF NOT EXISTS time_vp (         -- varmepumpens forbruk per klokketime fra MELCloud Home (100 Wh-oppløsning)
  time INTEGER, enhet TEXT, kwh REAL, PRIMARY KEY (time, enhet));
CREATE TABLE IF NOT EXISTS time_klima (      -- timesnitt av ute-, inne- og ønsket temperatur fra varmepumpa
  time INTEGER PRIMARY KEY, ute REAL, inne REAL, satt REAL);
CREATE TABLE IF NOT EXISTS time_fukt (      -- timesnitt fra luftfukter/avfukter (Tuya, lokalt); paa = andel av målingene enheten var på
  time INTEGER, enhet TEXT, fukt REAL, temp REAL, paa REAL, n INTEGER, PRIMARY KEY (time, enhet));
CREATE TABLE IF NOT EXISTS time_shelly (    -- Shelly-releer (bereder, basseng): energi, sekunder i gang / releet på, høyeste effekt
  time INTEGER, enhet TEXT, kwh REAL, aktiv_sek REAL, rele_sek REAL, maks_w REAL, PRIMARY KEY (time, enhet));
CREATE TABLE IF NOT EXISTS bil_logg (       -- OBD-modulen i bilen, høyst hvert 2. minutt mens bilen er våken (siste verdier)
  ts INTEGER PRIMARY KEY, soc REAL, km REAL, batteritemp REAL, utetemp REAL, hv_v REAL, lade_a REAL, lade_v REAL,
  kapasitet REAL, celle_min REAL, celle_maks REAL, celle_snitt REAL, i_gang INTEGER);
CREATE TABLE IF NOT EXISTS time_vifte (      -- ventilasjonsviften: timesnitt av fukt (viften og rommet), hastighet, andel i gang
  time INTEGER PRIMARY KEY, fukt REAL, fukt_rom REAL, hastighet REAL, i_gang REAL, n INTEGER);
CREATE TABLE IF NOT EXISTS vifte_logg (       -- styringen av ventilasjonsviften: hva den endret (eller ville endret) og hvorfor
  ts REAL, handling TEXT, fra TEXT, til TEXT, grunn TEXT, utfort INTEGER);
CREATE TABLE IF NOT EXISTS bereder_logg (     -- når og hvorfor berederen ble slått av og på (bereder.py)
  ts REAL, handling TEXT, til REAL, grunn TEXT);
CREATE TABLE IF NOT EXISTS ladeokt (         -- ladeøkter fra Zaptec med signerte avlesninger [[ts, kWh], …]; gjest = en annen bil
  id INTEGER PRIMARY KEY, start REAL, slutt REAL, kwh REAL, avlesninger TEXT, gjest INTEGER DEFAULT 0, navn TEXT);
CREATE TABLE IF NOT EXISTS time_gjest (      -- andre bilers del av time_lader (gjest.py)
  time INTEGER, okt INTEGER, kwh REAL, PRIMARY KEY (time, okt));
CREATE VIEW IF NOT EXISTS time_lader_egen AS -- laderens energi til vår egen bil
  SELECT l.time, MAX(0, l.kwh - COALESCE((SELECT SUM(g.kwh) FROM time_gjest g WHERE g.time = l.time), 0)) kwh FROM time_lader l;
CREATE TABLE IF NOT EXISTS time_vaer (       -- utetemperatur per time som har vært (Open-Meteo: analyse/arkiv)
  time INTEGER PRIMARY KEY, ute REAL);
CREATE TABLE IF NOT EXISTS vaer_varsel (     -- værvarsel per time (Open-Meteo), siste henting
  time INTEGER PRIMARY KEY, ute REAL, hentet INTEGER);
CREATE TABLE IF NOT EXISTS lader_maaler (    -- laderens signerte MID-måler
  ts INTEGER PRIMARY KEY, kwh REAL);
CREATE TABLE IF NOT EXISTS pris (            -- spotpris eks. mva
  start INTEGER PRIMARY KEY, slutt INTEGER, nok_kwh REAL);
CREATE TABLE IF NOT EXISTS innstilling (     -- små verdier som skal overleve omstart (JSON)
  nokkel TEXT PRIMARY KEY, verdi TEXT);
CREATE TABLE IF NOT EXISTS styring_logg (    -- styringens beslutninger og kommandoer
  ts REAL, handling TEXT, detaljer TEXT, utfort INTEGER, feil TEXT);
CREATE INDEX IF NOT EXISTS styring_logg_ts ON styring_logg(ts);
"""


class DB:
    def __init__(self, sti: str):
        Path(sti).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(sti, isolation_level=None, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA synchronous=NORMAL")
        self.c.executescript(SKJEMA)

    def x(self, sql: str, *args):
        return self.c.execute(sql, args)

    def alle(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.c.execute(sql, args).fetchall()

    def en(self, sql: str, *args):
        return self.c.execute(sql, args).fetchone()

    # --- hus ---
    def lagre_maling(self, ts, effekt, time_kwh, maaler, i1, i3, u1, u2, u3):
        self.x("INSERT OR REPLACE INTO maling VALUES (?,?,?,?,?,?,?,?,?)",
               ts, effekt, time_kwh, maaler, i1, i3, u1, u2, u3)

    def sett_time_hus(self, time: int, felt: str, kwh: float, verifisert: int | None = None):
        assert felt in ("estimat", "maaler", "elvia")
        self.x(f"INSERT INTO time_hus(time, {felt}) VALUES (?, ?) "
               f"ON CONFLICT(time) DO UPDATE SET {felt} = excluded.{felt}", time, kwh)
        if verifisert is not None:
            self.x("UPDATE time_hus SET elvia_verifisert = ? WHERE time = ?", verifisert, time)

    # --- innstillinger ---
    def hent(self, nokkel: str, standard=None):
        r = self.en("SELECT verdi FROM innstilling WHERE nokkel = ?", nokkel)
        return json.loads(r["verdi"]) if r else standard

    def lagre(self, nokkel: str, verdi):
        if verdi is None:
            self.x("DELETE FROM innstilling WHERE nokkel = ?", nokkel)
        else:
            self.x("INSERT OR REPLACE INTO innstilling VALUES (?, ?)", nokkel, json.dumps(verdi))

    # --- lader ---
    def legg_til_lader_kwh(self, time: int, kwh: float):
        self.x("INSERT INTO time_lader VALUES (?, ?) ON CONFLICT(time) DO UPDATE SET kwh = kwh + excluded.kwh",
               time, kwh)
