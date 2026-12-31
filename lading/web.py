"""Webgrensesnitt: statusside, JSON-API og overstyring av ladingen."""
import hmac
import logging
import time
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from . import avtale, bil, elbil, ferie, gjest, plan, regning, shelly, status, styring, tuya, varmepumpe, vifte
from .db import DB
from .tilstand import Tilstand

log = logging.getLogger("lading.web")
STATISK = Path(__file__).parent / "static"


LOKALE = {"127.0.0.1", "localhost", "::1"}


def tillatte_verter(cfg: dict) -> set[str]:
    wc = cfg["web"]
    verter = set(LOKALE) | {v.strip().lower() for v in str(wc.get("verter", "")).split(",") if v.strip()}
    if wc["host"] not in ("0.0.0.0", "::", ""):
        verter.add(wc["host"].lower())
    return verter


def lag_app(cfg: dict, db: DB, tilstand: Tilstand) -> web.Application:
    verter, avvist = tillatte_verter(cfg), set()

    @web.middleware
    async def vertsjekk(req: web.Request, handler):
        # Uten innlogging må vi i det minste avvise ukjente vertsnavn: ellers kan en ondsinnet nettside
        # bruke DNS rebinding til å nå 127.0.0.1 fra en nettleser på samme maskin.
        try:
            vert = (urlsplit("//" + (req.host or "")).hostname or "").lower()
        except ValueError:
            vert = ""
        if vert not in verter:
            if vert not in avvist and len(avvist) < 100:
                avvist.add(vert)
                log.warning("avviste forespørsel med ukjent vertsnavn %r (legg det i LADING_WEB_VERTER hvis det er ønsket)", vert)
            return web.json_response({"feil": "ukjent vertsnavn"}, status=421)
        return await handler(req)

    async def forside(_):
        return web.FileResponse(STATISK / "index.html", headers={"Cache-Control": "no-cache"})

    # Filer for installerbar app (PWA). Bare disse serveres fra static/.
    APPFILER = {"manifest.webmanifest": "application/manifest+json", "sw.js": "text/javascript",
                "ikon-192.png": "image/png", "ikon-512.png": "image/png", "ikon-maskerbar-512.png": "image/png",
                "apple-touch-icon.png": "image/png"}

    async def appfil(req: web.Request):
        navn = req.path.lstrip("/")
        if navn not in APPFILER:
            raise web.HTTPNotFound()
        hoder = {"Content-Type": APPFILER[navn], "Cache-Control": "no-cache" if navn in ("sw.js", "manifest.webmanifest")
                 else "public, max-age=604800"}
        return web.FileResponse(STATISK / navn, headers=hoder)

    async def api_status(_):
        data = status.bygg(db, cfg, tilstand)
        data["styring"] = {**(tilstand.styring or {}), "modus": cfg["styring"]["modus"],
                           "maal_prosent": cfg["styring"]["maal_prosent"], "logg": styring.logg(db)}
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    def ikke_csrf(req: web.Request) -> bool:
        # Krev egen header og JSON: hindrer at andre nettsider kan poste hit via nettleseren (CSRF).
        return req.headers.get("X-Lading") == "1" and req.content_type == "application/json"

    async def api_overstyring(req: web.Request):
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            o = styring.sett_overstyring(db, cfg, d.get("type"), d.get("timer"), d.get("prosent"), d.get("maal"),
                                         d.get("hev"))
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        log.info("overstyring: %s", o or "auto")
        tilstand.styr_naa.set()
        return web.json_response({"overstyring": o})

    async def api_langtur(req: web.Request):
        """{"aktiv": true, "avreise": "05:30" (valgfri)} eller {"aktiv": false}."""
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict) or not isinstance(d.get("aktiv"), bool):
                raise ValueError("aktiv må være true eller false")
            l = styring.sett_langtur(db, cfg, d["aktiv"], d.get("avreise") or None)
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        log.info("langtur: %s", l or "av")
        tilstand.styr_naa.set()
        return web.json_response({"langtur": l})

    async def api_avreise(req: web.Request):
        """{"hverdag": "07:00", "helg": "09:00"} (én eller begge)."""
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict):
                raise ValueError("forventet et JSON-objekt")
            ut = plan.lagre_avreise(cfg, db, d)
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        log.info("avreisetider: %s", ut)
        tilstand.styr_naa.set()
        return web.json_response({"avreise": ut})

    async def api_laderbil(req: web.Request):
        """{"hvem": "egen"/"gjest", "navn": …}: hvilken bil som står i laderen nå."""
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict) or tilstand.styrer is None:
                raise ValueError("styringen er av" if tilstand.styrer is None else "forventet et JSON-objekt")
            if str(d.get("navn") or "").strip():
                db.lagre(gjest.NAVN, str(d["navn"]).strip()[:60])
            tilstand.styrer.bilvalg.velg(d.get("hvem"))
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        tilstand.styr_naa.set()
        return web.json_response({"ok": True})

    async def api_ladeokt(req: web.Request):
        """{"id": n, "gjest": true/false, "navn": …}: merk en ladeøkt som en annen bil, eller angre."""
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict) or not isinstance(d.get("id"), int) or not isinstance(d.get("gjest"), bool):
                raise ValueError("oppgi id og gjest (true/false)")
            gjest.merk(db, d["id"], d["gjest"], d.get("navn"))
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        return web.json_response(gjest.liste(db, cfg))

    async def api_ladeokter(_):
        return web.json_response(gjest.liste(db, cfg), headers={"Cache-Control": "no-store"})

    async def kvittering(req: web.Request):
        side = gjest.kvittering(db, cfg, int(req.match_info["id"]))
        if side is None:
            raise web.HTTPNotFound()
        return web.Response(text=side, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def api_bereder(req: web.Request):
        """{"varm_naa": true}: på nå og i fred til neste morgen. {"varm_naa": false}: tilbake til automatikken."""
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict) or not isinstance(d.get("varm_naa"), bool):
                raise ValueError("varm_naa må være true eller false")
            if "bereder" not in shelly.aktive:
                raise ValueError("berederen er ikke satt opp")
            shelly.aktive["bereder"].varm_naa(d["varm_naa"])
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        return web.json_response({"ok": True})

    async def api_ferie(req: web.Request):
        """{"fra", "til", "bereder", "vp"} (se ferie.start), eller {"avslutt": true}."""
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict):
                raise ValueError("forventet et JSON-objekt")
            f = ferie.avslutt(db) if d.get("avslutt") is True else ferie.start(db, d)
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        return web.json_response({"ferie": f})

    async def api_ferie_beregning(req: web.Request):
        """?fra=&til= (epoch) &temp= &senk= : hva feriemodus sparer på berederen, og om bassenget bør skrus ned."""
        try:
            q = {k: float(req.query[k]) for k in ("fra", "til", "temp", "senk") if req.query.get(k)}
            fra, til = q.get("fra", time.time()), q["til"]
            if not 3600 <= til - fra <= ferie.MAKS_DAGER * 86400:
                raise ValueError("ugyldig periode")
            ut = {"bereder": ferie.bereder(db, cfg, fra, til)}
            if tilstand.basseng:
                ut["basseng"] = ferie.basseng(db, cfg, fra, til, q.get("temp", 38), q.get("senk", 20))
        except KeyError:
            return web.json_response({"feil": "til mangler"}, status=400)
        except ValueError as e:
            return web.json_response({"feil": str(e)}, status=400)
        return web.json_response(ut, headers={"Cache-Control": "no-store"})

    async def api_regning(_):
        data = {**regning.bygg(db, cfg, tilstand), "elbil": {**elbil.bygg(db, cfg, tilstand), "forbruk": bil.forbruk(db, cfg)},
                **{e: elbil.shelly(db, cfg, e) for e in ("bereder", "basseng")}, "varmepumpe": elbil.varmepumpe(db, cfg)}
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def api_innstillinger(_):
        return web.json_response(avtale.hent(cfg), headers={"Cache-Control": "no-store"})

    async def api_innstillinger_lagre(req: web.Request):
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if isinstance(d, dict) and d.get("tilbakestill"):
                ut = avtale.tilbakestill(cfg, db)
            else:
                ut = avtale.lagre(cfg, db, d)
        except (ValueError, TypeError, KeyError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        regning.nullstill()
        log.info("strømavtale/støtte lagret fra websiden (%s)", ut["kilde"])
        return web.json_response(ut)

    async def api_vp_innlogging(_):
        return web.json_response(varmepumpe.innlogging(cfg), headers={"Cache-Control": "no-store"})

    async def api_vp_innlogging_lagre(req: web.Request):
        # Passordet sendes hit fra skjemaet på websiden, lagres i .env og gis aldri tilbake.
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict):
                raise ValueError("forventet et JSON-objekt")
            if d.get("fjern"):
                ut = varmepumpe.fjern_innlogging(cfg)
            else:
                ut = await varmepumpe.lagre_innlogging(cfg, str(d.get("bruker") or ""), str(d.get("passord") or ""))
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        return web.json_response(ut, headers={"Cache-Control": "no-store"})

    async def api_vp_styr(req: web.Request):
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict):
                raise ValueError("forventet et JSON-objekt")
            enhet = d.pop("enhet", None)
            ut = await varmepumpe.styr(enhet, d)
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        except RuntimeError as e:
            return web.json_response({"feil": str(e)}, status=502)
        return web.json_response(ut)

    async def api_vp_program(req: web.Request):
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict):
                raise ValueError("forventet et JSON-objekt")
            ut = await varmepumpe.program(d.pop("enhet", None), d)
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        except RuntimeError as e:
            return web.json_response({"feil": str(e)}, status=502)
        return web.json_response(ut)

    async def api_vp_planlagt(req: web.Request):
        """{"ts": epoch, "styr": {...}, "program": {"handling": "aktiv", "aktiv": true}} eller {"avlys": id}."""
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict):
                raise ValueError("forventet et JSON-objekt")
            if "avlys" in d:
                if not varmepumpe.avlys(db, str(d["avlys"])):
                    raise ValueError("fant ikke den planlagte endringen")
            else:
                varmepumpe.planlegg(db, d.get("ts"), d.get("styr"), d.get("program"), d.get("enhet"))
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        return web.json_response({"planlagt": varmepumpe.planlagte(db)})

    async def api_bil_push(req: web.Request):
        """Data som OBD-modulen sender selv når den er på et annet nett enn hjemme (f.eks. mobilens hotspot).
        Krever Authorization: Bearer <BIL_TOKEN>. Body: {"prosent", "soc_alder", og sensorene i bil.SENSORER}."""
        token = cfg["hemmelig"].get("BIL_TOKEN", "")
        gitt = req.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not token or not hmac.compare_digest(gitt.encode(), token.encode()):
            return web.json_response({"feil": "ugyldig token"}, status=401)
        try:
            d = await req.json()
            if not isinstance(d, dict):
                raise ValueError("forventet et JSON-objekt")
            tall = lambda x: None if x is None or isinstance(x, bool) else float(x)
            v = {k: tall(d.get(k)) for k in (*bil.SENSORER, "fart")}
            ok = bil.behandle(db, cfg, tilstand, tall(d.get("prosent")), tall(d.get("soc_alder")), v, time.time(), "push")
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        return web.json_response({"ok": ok})

    async def api_vifte(req: web.Request):
        """{"modus", "hastighet", "timer": tall eller null (til videre)}, eller {"auto": true}."""
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict):
                raise ValueError("forventet et JSON-objekt")
            await vifte.velg(d)
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        except Exception as e:
            return web.json_response({"feil": str(e) or "viften svarte ikke"}, status=502)
        return web.json_response(tilstand.vifte)

    async def api_bil_km(req: web.Request):
        """{"km": N}: kilometerstanden bilen viser nå (kalibrerer den kjørte avstanden fra OBD-modulen)."""
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            ut = bil.kalibrer(db, d.get("km") if isinstance(d, dict) else None)
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        return web.json_response(ut)

    async def api_tuya_innlogging(_):
        try:
            ut = await tuya.sjekk_innlogging()
        except ValueError as e:
            return web.json_response({"feil": str(e)}, status=503)
        return web.json_response(ut, headers={"Cache-Control": "no-store"})

    async def api_tuya_innlogging_start(req: web.Request):
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict):
                raise ValueError("forventet et JSON-objekt")
            ut = tuya.fjern() if d.get("fjern") else await tuya.start_innlogging(str(d.get("brukerkode") or ""))
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        except RuntimeError as e:
            return web.json_response({"feil": str(e)}, status=502)
        return web.json_response(ut, headers={"Cache-Control": "no-store"})

    async def api_tuya_styr(req: web.Request):
        if not ikke_csrf(req):
            return web.json_response({"feil": "mangler X-Lading-header"}, status=403)
        try:
            d = await req.json()
            if not isinstance(d, dict):
                raise ValueError("forventet et JSON-objekt")
            ut = await tuya.styr(d.pop("enhet", None), d)
        except (ValueError, TypeError) as e:
            return web.json_response({"feil": str(e)}, status=400)
        except RuntimeError as e:
            return web.json_response({"feil": str(e)}, status=502)
        return web.json_response(ut)

    async def helse(_):
        k = tilstand.kilder
        ok = all(v.feil is None and v.sist_ok for v in (k["tibber"], k["zaptec"]))
        return web.json_response({"ok": ok}, status=200 if ok else 503)

    app = web.Application(middlewares=[vertsjekk])
    app.router.add_get("/", forside)
    for navn in APPFILER:
        app.router.add_get("/" + navn, appfil)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/api/regning", api_regning)
    app.router.add_post("/api/overstyring", api_overstyring)
    app.router.add_post("/api/langtur", api_langtur)
    app.router.add_post("/api/avreise", api_avreise)
    app.router.add_post("/api/ferie", api_ferie)
    app.router.add_post("/api/bereder", api_bereder)
    app.router.add_post("/api/laderbil", api_laderbil)
    app.router.add_post("/api/ladeokt", api_ladeokt)
    app.router.add_get("/api/ladeokter", api_ladeokter)
    app.router.add_get(r"/kvittering/{id:\d+}", kvittering)
    app.router.add_get("/api/ferie/beregning", api_ferie_beregning)
    app.router.add_get("/api/innstillinger", api_innstillinger)
    app.router.add_post("/api/innstillinger", api_innstillinger_lagre)
    app.router.add_get("/api/varmepumpe/innlogging", api_vp_innlogging)
    app.router.add_post("/api/varmepumpe/innlogging", api_vp_innlogging_lagre)
    app.router.add_post("/api/varmepumpe", api_vp_styr)
    app.router.add_post("/api/varmepumpe/planlagt", api_vp_planlagt)
    app.router.add_post("/api/bil/km", api_bil_km)
    app.router.add_post("/api/vifte", api_vifte)
    app.router.add_post("/api/bil/push", api_bil_push)
    app.router.add_post("/api/varmepumpe/program", api_vp_program)
    app.router.add_get("/api/tuya/innlogging", api_tuya_innlogging)
    app.router.add_post("/api/tuya/innlogging", api_tuya_innlogging_start)
    app.router.add_post("/api/tuya", api_tuya_styr)
    app.router.add_get("/helse", helse)
    return app


async def kjor(cfg: dict, db: DB, tilstand: Tilstand):
    runner = web.AppRunner(lag_app(cfg, db, tilstand), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, cfg["web"]["host"], cfg["web"]["port"])
    await site.start()
    log.info("web på http://%s:%s", cfg["web"]["host"], cfg["web"]["port"])
