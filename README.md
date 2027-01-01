# Lading

Smart styring av elbillading med Zaptec-lader, for husholdninger med effekttariff i nettleien.
Tjenesten kjører på en liten hjemmeserver. Den følger husets forbruk i sanntid med Tibber Pulse og styrer laderen
gjennom Zaptecs API, slik at bilen lader billigst mulig uten å løfte månedens kapasitetstrinn.

Prioriteringene er, i rekkefølge:

1. **Lav nettleie (energiledd):** lad på natt-/helgetariff.
2. **Lave effekttopper (kapasitetsledd):** hold timeforbruket under grensen for månedens trinn.
3. **Lav spotpris:** blant ellers like timer, velg de billigste.

> **Viktig:** Websiden har **ingen innlogging**. Alle som når den, kan starte og stoppe ladingen og endre
> innstillinger. Den lytter derfor bare på `127.0.0.1` og må **ikke** åpnes direkte mot internett.
> Se [Tilgang utenfra](#tilgang-utenfra-cloudflare-tunnel).

## Hva den gjør

**Websiden** er delt i faner: **Oversikt** (status, forbruk siste 48 timer og det som trenger oppmerksomhet), **Bil**
(ladestyring, bilen, laderen, kostnad), **Strøm** (regning, priser, døgnmakser), **Klima** (varmepumpe, ventilasjon,
luftfukting) og **Vann** (bereder, basseng). Under **Oppsett** (ikonet øverst til høyre) ligger strømavtale,
innlogginger og datakilder. En prikk på en fane betyr at noe der bør ses på.

**Logging (alltid)**
- Husets forbruk og fasestrøm hvert ~10. sekund fra Tibber Pulse (sanntids-API via websocket).
- Laderens status hvert minutt fra Zaptec: tilkoblet/lader/pause, effekt, strøm og målerstand.
- Spotpriser per time for prisområdet, med historikk bakover (fra hvakosterstrommen.no).
- Avregnede timeverdier fra Elvia (valgfritt), for å kontrollere og fylle hull i Pulse-dataene.

**Ladestyring** (`modus = "aktiv"`)
- **Plan i kWh:** behovet er bilens vanlige forbruk (snitt per døgn de siste 14 dagene, pluss 20 %), eller det som
  trengs fra batteriprosenten du legger inn. Behovet fylles i de gunstigste timene fra kl. 12 dagen før til avreise
  (standard 07:00): lav nettleie først, så lav spotpris. Hver time har plass til timetaket minus husets vanlige
  forbruk den klokketimen, så under et lavt trinn lader bilen med lav effekt over mange nattetimer, og bruker
  dagtimer bare når natta ikke rekker. Planen samler timene i høyst to blokker, fordi laderen tåler få stopp.
- **Kapasitetstrinn:** styringen sikter alltid på det laveste trinnet som fortsatt kan nås denne måneden. Et trinn
  gis opp når de tre høyeste døgntoppene (med husets vanlige døgntopp for dagene som gjenstår) passerer det, eller
  når huset alene vanligvis ligger over. Taket heves bare når du har sagt ja til å lade helt opp (se under).
- **Effektvakt:** i hver ladetime settes ladestrømmen slik at timeforbruket for hele huset holder seg under
  timetaket, med en liten margin. Blir det for lite plass igjen, pauses ladingen resten av timen.
- **Fasevakt:** strømmen senkes straks hvis en fase nærmer seg hovedsikringen.
- **Bilen full:** stopper bilen ladingen selv etter å ha ladet i denne tilkoblingen (i 10 minutter), eller
  trekker den under 0,5 kW i 30 minutter, regnes den som full. Da prøver ikke styringen å starte ladingen igjen
  i senere planlagte timer, og den pauser heller ikke bilen. Effektvakta begrenser fortsatt strømmen hvis bilen
  trekker noe, f.eks. til forvarming. Statusen nullstilles når bilen kobles fra, og «Lad nå», et eget
  antall timer eller batteriprosent overstyrer den.
- **Effektvarsel:** push-varsel mens timen pågår hvis forbruket *utenom* bilen ligger an til å øke
  kapasitetstrinnet. Varselet sier hvor mye som må skrus av, og hvor lenge (se [Varsler](#varsler)).
- **Langtur:** knappen på websiden lader til 100 % før neste avreise (gjerne med egen avreisetid), denne ene gangen.
  Planen starter ekstra tidlig, bilen avgjør selv når den er full, og du varsles hvis den ikke er koblet til 10 timer
  før avreise. Når bilen har kjørt, gjelder det vanlige målet igjen.
- **Avreisetid** settes på websiden, én for hverdager og én for helg og helligdager (også de bevegelige). 24. og
  31. desember regnes som vanlige dager. Er målet ikke nådd ved avreise, lades det videre så lenge bilen står i
  laderen, også på dagtariff, men aldri over effektvakta.
- **Reserve:** planen setter av en ekstra ladetime (to ved langtur), så målet nås også om strømmen må skrus ned
  (`reserve_timer`, `reserve_timer_langtur`).
- **Overstyring fra websiden:**
  - **Lad nå:** full effekt uten trinngrense, til bilen kobles fra.
  - **Ikke lad i natt.**
  - **Annet antall timer** i natt.
  - **Batteriprosent:** legg inn hva bilen viser og hvor høyt den skal lades (standard 80 %), så planlegges
    behovet i kWh. Siden viser anslått batterinivå underveis, ut fra det laderen har levert. Valget gjelder til
    avreise, eller til bilen kobles fra. Selve batteriprosenten huskes til bilen kobles fra, også i automatisk
    modus: står bilen i laderen etter avreise, lades den ikke igjen før anslaget er under målet. Rekker ikke bilen målet uten å heve kapasitetstrinnet, spør siden om den skal
    lades helt opp, med prisen for det. Er det ikke svart innen tre minutter, kommer spørsmålet som push-varsel
    (lenka åpner dialogen når `LADING_VARSEL_LENKE` er satt). Uten svar holdes trinnet.
  - **Automatisk:** tilbake til planen.
- **Sikkerhetsnett:**
  - Mangler data fra Pulse, lader den med forsiktig strøm.
  - Strømmen økes høyst hvert 15. minutt, som Zaptec anbefaler.
  - Feilende kommandoer gir varsel. Det samme gjør en bil som ikke starter igjen etter pause (se [Varsler](#varsler)).
  - Etter for mange stopp i én tilkobling lader den på minimum i stedet for å pause.

**Varmepumpe** (valgfritt, Mitsubishi med MELCloud Home)
- Romtemperatur, utetemperatur og status, hentet hvert minutt.
- Styring fra websiden: ønsket temperatur, modus, vifte og luftretning. Av/på krever bekreftelse, siden
  kompressoren ikke bør startes og stoppes ofte.
- Ukeprogrammet (f.eks. nattsenking) kan ses og endres på websiden. Det ligger i MELCloud og kjøres derfra.
- Strømforbruket per time vises som egen del i diagrammet over de siste 48 timene. Det trekkes fra «huset ellers».
- Innloggingen legges inn på websiden (se [Varmepumpe](#varmepumpe)).

**Temperatur og forbruk** (vedfyring krever varmepumpe i MELCloud Home)
- Utetemperatur per time fra Open-Meteo når `LADING_VAER_POSISJON` er satt: beste anslag for timer som har vært,
  og arkivet bakover til første forbruksdata. Ellers brukes varmepumpas utedel, som kan vise for varmt når pumpa
  ikke går (særlig hvis den står skjermet).
- Punktdiagram over døgnforbruk (uten elbil) mot utetemperatur. Dager med vedfyring vises for seg: de kjennes
  igjen på at det er minst 2 °C varmere inne enn pumpa er stilt på, mens det er kaldt ute.
- Graddager per måned (basis 17 °C), så du ser om en dyr måned skyldes kulde.
- Med `LADING_VAER_POSISJON` justeres månedsprognosen for værvarselet (Open-Meteo), men bare når forbruket
  faktisk henger sammen med temperaturen (r² ≥ 0,15).

**Strømregning og elbilkostnad**
- Regningen hittil i måneden og en prognose for hele måneden. Den er delt opp i strøm, Norgespris eller
  strømstønad, energiledd, kapasitetsledd og fastbeløp.
- Regning per måned bakover så langt det finnes data.
- Hva elbilen koster: per ladeøkt og per måned, og om ladingen har løftet måneden opp et kapasitetstrinn.
- Strømavtale (påslag, fastbeløp) og støtteordning (Norgespris, strømstønad eller ingen) kan endres per
  periode på websiden. Alt regnes om, også bakover i tid.

## Det du trenger

- **Zaptec-lader** (laget for Zaptec Go) og innloggingen fra Zaptec-appen. Kontoen må ha tilgang til installasjonen.
- **Tibber Pulse** på HAN-porten og et personlig token fra
  [developer.tibber.com](https://developer.tibber.com/settings/access-token). Tibber som strømleverandør er
  ikke nødvendig.
- **Elvia som nettselskap** for tariffen som følger med. Med et annet nettselskap må du legge inn deres
  tariff i `config.toml` (se [Innstillinger](#innstillinger)). Elvia-tokenet for timeverdier er valgfritt.
- **En Linux-maskin som alltid er på**, med Python 3.11 eller nyere. En Raspberry Pi holder. Tjenesten bruker
  ca. 35 MB minne.

## Oppsett

### 1. Installer

```sh
git clone <repo> ~/zaptec && cd ~/zaptec
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Legg inn tilganger

```sh
cp .env.example .env
chmod 600 .env
```

Fyll inn `ZAPTEC_USER`, `ZAPTEC_PASSWORD` og `TIBBER_TOKEN` i `.env`. Finn så ID-ene for hjemmet og laderen:

```sh
.venv/bin/python -m lading.finn
```

Kommandoen skriver ut ferdige linjer: `LADING_TIBBER_HOME_ID`, `LADING_ZAPTEC_INSTALLATION_ID` og
`LADING_ZAPTEC_CHARGER_ID`. Velg Tibber-hjemmet med «sanntid: ja» og lim linjene inn i `.env`.
Har du Elvia, legg også inn `ELVIA_METERVALUES_TOKEN`. Det opprettes på Elvia Min side → Tilganger.

Vil du ha push-varsler på mobilen, sett opp en ntfy-topic nå (se [Varsler](#varsler)).

Sjekk resten av `.env.example`: prisområde, hovedsikring, avreisetid og antall ladetimer.
Alle standardverdier står der, kommentert ut.

### 3. Start i prøvemodus

```sh
.venv/bin/python -m lading          # -v for mer logging
```

Åpne <http://127.0.0.1:8093/>. Med `modus = "dryrun"`, som er standard, logger styringen hva den *ville*
gjort under «Siste beslutninger», uten å sende noe til laderen. La den gå et døgn eller to og sjekk at planen og
strømgrensene virker fornuftige.

Legg samtidig inn strømavtalen og støtteordningen under **Strømavtale og støtte** nederst på siden.
Påslag og fastbeløp finner du på fakturaen fra strømleverandøren. Ta med tidligere avtaler hvis du vil ha
riktig regning bakover.

### 4. Kjør som tjeneste

Som brukertjeneste med systemd (`~/.config/systemd/user/lading.service`):

```ini
[Unit]
Description=Lading: styring av elbillading
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=%h/zaptec
ExecStart=%h/zaptec/.venv/bin/python -m lading
Restart=always
RestartSec=15

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now lading
loginctl enable-linger $USER       # så tjenesten kjører uten at du er logget inn
journalctl --user -u lading -f     # logg
```

### 5. Slå på aktiv styring

1. I Zaptec-appen: slå av **Eco-modus** og **planlagt lading**. Ellers styrer Zaptec ladingen samtidig, og API-et
   avviser endring av ladestrøm (feilkode 527).
2. Sett `LADING_STYRING_MODUS=aktiv` i `.env` og start tjenesten på nytt.
3. Følg med første natta. «Siste beslutninger» viser hver kommando og om den lyktes.

## Innstillinger

Innstillingene ligger tre steder. Den som står senere i lista, vinner:

| Hvor | Hva | Endres |
|---|---|---|
| `config.toml` (i git) | Standardverdier og tabeller: nettleiens tariffperioder og kapasitetstrinn | Rediger fila og start på nytt |
| `.env` (ikke i git) | Tilganger, ID-er og egne verdier. Enhver enkeltverdi i `config.toml` kan overstyres med `LADING_<SEKSJON>_<NØKKEL>` | Rediger fila og start på nytt |
| Websiden (lagres i databasen) | Strømavtale og støtteordning per periode | Med en gang, uten omstart |

`.env.example` viser alle verdiene som kan settes, med forklaring og standardverdi.

**Nettleie.** `config.toml` har Elvias standardtariff for husholdninger fra april 2025: energiledd dag/natt
og kapasitetstrinn, inkludert avgifter og mva. Når nettselskapet endrer prisene, legges en ny
`[[tariff.perioder]]` til med `fra`-dato. En periode uten `trinn` arver trinnene fra perioden før.
For et annet nettselskap erstattes periodene med deres tariff.

**Strømavtale og støtte** (websiden, Oppsett → «Strømavtale og støtte»):
- **Påslag** (øre/kWh) og **fastbeløp** (kr/mnd) med mva, slik de står på fakturaen. Hver rad gjelder fra
  og med datoen sin.
- **Norgespris:** fast pris per kWh. Staten dekker forskjellen når spotprisen er høyere, og du betaler
  forskjellen når den er lavere.
- **Strømstønad:** staten dekker en andel (90 %) av spotprisen over en terskel (eks. mva).
- **Ingen støtte**, f.eks. for næring eller fritidsbolig.
- Hvis ingenting er lagret på siden, brukes `[[regning.avtaler]]` og `[[regning.ordninger]]` fra `config.toml`.
  «Tilbakestill til config.toml» sletter det som er lagret på siden.

## Tilgang utenfra (Cloudflare Tunnel)

Tjenesten har ingen innlogging eller brukerstyring. Den har bare to enkle vern mot misbruk via nettleser:
- krav om en egen header, så *andre nettsider* ikke kan sende kommandoer,
- avvisning av ukjente vertsnavn, som verner mot DNS rebinding.

Ingen av dem beskytter mot direkte tilgang. Alle prosesser og brukere på maskinen kan bruke API-et fullt ut.
Den som når porten, kan blant annet:
- starte lading for fullt midt på dagen og løfte kapasitetstrinnet for hele måneden,
- stoppe ladingen før du skal kjøre,
- endre strømavtalen,
- se forbruksmønsteret ditt, som også viser når ingen er hjemme.

Derfor:
- La `LADING_WEB_HOST` stå på `127.0.0.1`.
- Ikke sett opp portviderekobling i ruteren.
- Ikke legg tjenesten bak en vanlig omvendt proxy uten innlogging.

**Anbefalt løsning: Cloudflare Tunnel med Cloudflare Access foran.** `cloudflared` på serveren kobler seg *ut* til
Cloudflare. Ingen porter åpnes inn, og Access krever innlogging (f.eks. engangskode på e-post) før noen
forespørsel slipper gjennom til tjenesten. Det er gratis for private brukere og krever et domene i Cloudflare.

1. Lag Access-applikasjonen **først**, så adressen aldri er åpen uten innlogging:
   - Zero Trust-dashbordet → Access → Applications → Add → *Self-hosted*.
   - Domene: f.eks. `lading.ditt-domene.no`.
   - Policy: *Allow*, regel *Emails* med din e-post (og andre i husstanden).
   - Øktvarighet etter smak, f.eks. 1 måned.
2. Installer `cloudflared` og lag tunnelen:

   ```sh
   cloudflared tunnel login
   cloudflared tunnel create lading
   ```

3. `~/.cloudflared/config.yml`:

   ```yaml
   tunnel: <tunnel-ID fra forrige steg>
   credentials-file: /home/<bruker>/.cloudflared/<tunnel-ID>.json
   ingress:
     - hostname: lading.ditt-domene.no
       service: http://127.0.0.1:8093
     - service: http_status:404
   ```

4. Koble adressen til tunnelen og start den som tjeneste:

   ```sh
   cloudflared tunnel route dns lading lading.ditt-domene.no
   sudo cloudflared service install
   ```

5. Test fra mobilnettet. Du skal få innloggingssiden til Access, ikke statussiden direkte.

Legg også adressen inn i `.env`, så tjenesten godtar den: `LADING_WEB_VERTER=lading.ditt-domene.no`.

Har du allerede en tunnel for andre tjenester, legger du bare til en ny `hostname` under `ingress`.
`/helse` kan unntas fra Access med en egen *Bypass*-policy på stien hvis ekstern overvåking trenger den.
Den viser bare `{"ok": true/false}`.

**Alternativer:**
- **Tailscale eller WireGuard:** siden er bare tilgjengelig for dine egne enheter, uten offentlig adresse.
- **SSH-tunnel ved behov:** `ssh -L 8093:127.0.0.1:8093 server`, og åpne så <http://127.0.0.1:8093/> lokalt.

## Varsler

Varsler sendes som push via [ntfy](https://ntfy.sh). Det er gratis og krever ingen konto.

1. Lag et langt, tilfeldig topic-navn. På ntfy.sh kan alle som kjenner navnet, lese varslene, så det må ikke
   kunne gjettes:

   ```sh
   python3 -c "import secrets; print('lading-' + secrets.token_hex(12))"
   ```

2. Installer ntfy-appen (Android/iOS) og abonner på topic-navnet på serveren `ntfy.sh`.
3. Legg adressen i `.env`:

   ```sh
   NTFY_URL=https://ntfy.sh/lading-…
   ```

4. Send et testvarsel, og start tjenesten på nytt så den tar i bruk adressen:

   ```sh
   .venv/bin/python -m lading.varsel
   systemctl --user restart lading
   ```

**Egen ntfy-server:** bruk dens adresse i `NTFY_URL`. Krever topicen innlogging, legges et tilgangstoken (`tk_…`)
i `NTFY_TOKEN`.

Hold gjerne varslene fra lading på en egen topic, skilt fra annen serverovervåking. Da blir det tydelig hva som
krever handling i huset. Uten `NTFY_URL` brukes kommandoen
`/usr/local/bin/varsle "Tittel" "Melding" [prioritet] [tagger]` hvis den finnes, ellers havner varslene bare i loggen.

| Varsel | Når |
|---|---|
| **Kutt ca. X kW de neste N min** (høy prioritet) | Timen ligger an til å øke kapasitetstrinnet, se under |
| OK, holdt / timen gikk over grensen | Etter en time det ble varslet for |
| Kommando feilet | En kommando til laderen ble avvist |
| Lading starter ikke | Tre forsøk på å gjenoppta uten at bilen lader |

**Effektvarsel.** Hvert 30. sekund regner tjenesten ut hvor mye denne klokketimen kan bli før snittet av
månedens tre høyeste døgnmakser går over trinnets grense. Den regner med de faktiske døgnmaksene så langt og et
anslag for resten av måneden. Prognosen antar at elbilen pauses, siden effektvakta tar seg av den, med mindre
«Lad nå» er på. Husets effekt er snittet av de siste fem minuttene, så vannkoker og induksjon ikke gir falsk alarm.
- **Push:** når prognosen er over grensen minus marginen, tidligst 5 minutter ut i timen (`LADING_VARSEL_EFFEKT_FRA_MIN`).
  Varselet sier hvor mange kW som må kuttes resten av timen, og hva det koster ellers.
- **Hvor ofte:** høyst ett varsel per time. Nytt varsel samme time bare hvis det må kuttes minst 1 kW mer.
- **Når det er for sent:** med mindre enn 3 minutter igjen, eller når kuttet er større enn forbruket, går det
  ikke push. Det vises bare på siden.
- **Forvarsel:** når timen går over trinnets øvre grense, men ikke øker trinnet, vises det bare på statussiden.
  Timen spiser da av marginen for resten av måneden.
- **Slå av:** `LADING_VARSEL_EFFEKT=false`. `LADING_VARSEL_LENKE` gir en adresse som åpnes når man trykker på varselet.

## Varmepumpe

Støtter luft-luft-varmepumper fra Mitsubishi som er koblet til **MELCloud Home**, appen fra 2024–25. Den eldre
MELCloud-appen er ikke støttet. Tjenesten bruker [aiomelcloudhome](https://github.com/erwindouna/aiomelcloudhome),
det samme biblioteket som Home Assistant bruker. Mitsubishi har ikke noe offisielt API, så dette kan slutte å
virke hvis de endrer noe. Lading og strømovervåking påvirkes ikke av det.

1. Åpne websiden, **Oppsett** og kortet **Tilkoblinger**.
2. Logg inn med e-post og passord fra MELCloud Home-appen og trykk **Koble til**.

Innloggingen testes mot MELCloud Home før den lagres i `.env`. Passordet sendes aldri tilbake fra API-et.
Feltene er merket slik at passordbehandleren på mobilen kan fylle dem ut, så du slipper å skrive passordet over
SSH eller lime det inn i en chat. Når siden bare er tilgjengelig lokalt og via Cloudflare Access, er det bare du
som kan legge inn eller endre innloggingen. Du kan også sette `MELCLOUD_USER` og `MELCLOUD_PASSWORD` i `.env`
og starte tjenesten på nytt.

**Ukeprogrammet** er det samme som i MELCloud Home-appen og kjøres av MELCloud, ikke av pumpen og ikke av
denne tjenesten. Er internett eller MELCloud nede, blir programendringen ikke utført, og pumpen fortsetter med
innstillingen den har. Hvert punkt setter temperatur og modus på valgte dager og klokkeslett.

**Strømforbruket** kommer fra pumpens innebygde energimåler, i hele 100 Wh per time. Pumpa laster ofte opp
mange timer for sent, så tjenesten henter de siste fire døgnene på nytt hvert 15. minutt. Historikken hentes
bakover så langt MELCloud Home har den (fra pumpa ble registrert der). Pumper uten energimåler kan styres, men
vises ikke i diagrammet.

## Luftfukter og luftavfukter (Smart Life / Tuya)

Mange luftfuktere og avfuktere (Wilfa, Jula/Anslut, Clas Ohlson m.fl.) er Tuya-apparater. Tjenesten styrer dem
**lokalt på hjemmenettet** med [tinytuya](https://github.com/jasonacox/tinytuya), uten sky. Kjente modeller:
Wilfa Haze HU-400BC (luftfukter) og Anslut avfukter 20 l. Andre Tuya-apparater vises med rådata, men kan ikke
styres. Datapunktene for modellene er hentet fra [tuya-local](https://github.com/make-all/tuya-local); flere
modeller kan legges til i `PROFILER` i `lading/tuya.py`.

Lokal styring krever en nøkkel per apparat, som bare finnes i Tuyas sky. Den hentes én gang:

1. Legg apparatene i appen **Smart Life**. Wilfas egen app (WiLife) gir ikke tilgang, så Wilfa-apparater må
   fjernes der og legges til på nytt i Smart Life.
2. Finn brukerkoden i Smart Life: **Meg → ⚙ → Konto og sikkerhet → Brukerkode**.
3. Lim den inn under **Oppsett → Tilkoblinger** på websiden og trykk **Vis QR-kode**.
4. Skann QR-koden med Smart Life (skanneren øverst til høyre) og godkjenn.

Tjenesten henter apparatlista og nøklene, logger ut av skyen igjen og leter etter apparatene på nettet (ca. 20 s).
Nøklene lagres i `.env` (`TUYA_NOKLER`), resten i databasen. Innloggingen bruker samme mekanisme og klient-ID
som Tuya-integrasjonen i Home Assistant. Pares et apparat på nytt, får det ny nøkkel; gjør da innloggingen om igjen.

Status hentes hvert 30. sekund. Bytter et apparat IP-adresse, finner tjenesten det igjen ved å lytte etter
kringkastingene apparatene sender (UDP 6666/6667 på hjemmenettet). Luftfuktighet og temperatur lagres som
timesnitt (`time_fukt`).

## Varmtvannsbereder og basseng (Shelly)

Står berederen eller bassenget/spaen bak et Shelly-rele med effektmåling (f.eks. Shelly 1PM Gen4 eller Pro 1PM,
Gen2 eller nyere), leser tjenesten effekt og energi lokalt hvert 10. sekund. Den lagrer energi og minutter i gang
per time (`time_shelly`), og når apparatet sist gikk. For berederen også når den sist var full, det vil si at releet
står på, men termostaten har slått av elementet. Bare berederens rele kan slås av tjenesten ([når berederen venter](#når-berederen-venter) og [feriemodus](#feriemodus)), aldri bassengets. Den sender varsel
hvis et rele går av eller en Shelly ikke har svart på 10 minutter, siden apparatet da står uten strøm.
For bassenget, der pumpa alltid går, varsles det også når releet er på, men pumpa har stått stille i 5 minutter
(f.eks. feilkode E02 på spaen), og når den går igjen.

1. Koble Shellyen til wifi (Shelly-appen, eller Google Home/Apple Home via Matter) og gi den fast IP i ruteren.
2. I Shellyen: sett at releet skal være **på** etter strømbrudd (`initial_state: on`), så berederen alltid varmer
   hvis Shellyen starter på nytt, og slå på innlogging med passord.
   Endringen tar først effekt etter en omstart av Shellyen.
3. Sett `LADING_BEREDER_ADRESSE` / `LADING_BASSENG_ADRESSE` og `SHELLY_PASSORD` (brukeren er `admin`, samme passord
   på alle) i `.env`, og start tjenesten på nytt.

## Andre biler i laderen

Laderen vet ikke hvilken bil den lader, men med OBD-modulen kjennes en fremmed bil igjen av seg selv. Melder ikke egen bil
at den får strøm etter innplugging, pauses laderen i drøyt ett minutt: egen bil våkner av det i løpet av sekunder, en
annen bil gjør det ikke, og ladingen fortsetter. Da får du et varsel, og kan rette valget på websiden (Bil).

- Bilen lades med en gang til den er full eller kobles fra, under effektvakta. «Lad nå» gir full effekt.
- Når den kobles fra, hentes laderens signerte målerstand fra Zaptec. Kostnaden regnes time for time med faktisk
  strømpris, støtteordning og energiledd, og kan skrives ut som kvittering. Løfter ladingen måneden til et høyere
  kapasitetstrinn, vises det for seg.
- Forbruket holdes utenfor egen bils kostnad, ladebehov og forbruk per km.
- Øktene hentes også bakover i tid, så en tidligere økt kan merkes som en annen bil i etterkant.

Uten OBD-modul velges bilen for hånd.

## Når berederen venter

Med `LADING_BEREDER_STYRING=aktiv` lar tjenesten berederen vente med å varme når det lønner seg:

- **Toppvakt:** ligger timen an til å passere grensen for kapasitetstrinnet, senkes først bilen, så slås berederen av ut
  timen, og bilen pauses bare hvis det fortsatt ikke er nok.
- **Dusj på ettermiddag og kveld:** brukes det mye varmtvann etter kl. 14 (`dusj_fra`) på en hverdag, varmes tanken opp
  igjen på natt-tariff. Bare når tanken var full på forhånd, så det er vann igjen til flere.
- **Bilen først:** rekker ikke bilen å bli klar til avreise når begge skal dele plassen under grensen, venter berederen
  til bilen er i rute. Tanken er da ikke nødvendigvis full om morgenen.

Når releet er av, kan ikke tjenesten se hvor mye vann som brukes. Den er derfor av i høyst 14 timer, Shellyen slår alltid
på igjen selv, og «Varm nå» på websiden (eller å slå den på i Google Home) gir varme til neste morgen. Alt logges i
`bereder_logg` og vises på kortet. `dryrun` logger bare hva den ville gjort.

## Feriemodus

På Oversikt kan dere legge inn når dere drar og er hjemme igjen. Da:

- **varmer berederen bare på natt- og helgetariff.** Tjenesten slår av Shelly-releet når dagtariffen starter, og gir
  samtidig Shellyen beskjed om å slå på igjen av seg selv (`toggle_after`), så det skjer også om tjenesten eller
  nettet er nede. Tanken varmes helt opp hver natt. Slår noen berederen på i mellomtiden, får den stå på til neste
  dag. Mangler Shellyen timeren, slås berederen på igjen med en gang. Bassengets rele slås aldri.
- **kan varmepumpa senkes** (valgfritt), med oppvarming før hjemkomst. Bare termostat og ukeprogram; ukeprogrammet
  slås på når dere er hjemme.
- **regnes det ut om bassenget bør skrus ned**, fra målt forbruk mot utetemperatur og værvarselet. Vannmengde og
  effekt settes under `[basseng]` i `config.toml`. Svaret er et spenn, siden målinger ved én vanntemperatur ikke
  viser nøyaktig hvor mye tapet faller når vannet blir kaldere.

## Ventilasjonsvifte (Flexit Roomie / Blauberg Vento)

Flexit Roomie Dual WiFi V2 er en Blauberg Vento Expert V.2 med annet merke, og kan leses lokalt over UDP (port 4000,
samme protokoll som Home Assistant-integrasjonene bruker). Ved master/slave er bare masteren på nettet. Tjenesten
leser status hvert minutt: modus (varmegjenvinning, ventilasjon, tilluft), styrke, viftens fuktsensor, turtall,
alarm og filterbytte. Den lagrer timesnitt (`time_vifte`) og varsler hvis viften slås av, stopper, gir alarm, ikke
svarer på 10 minutter eller trenger filterbytte.

Med `LADING_VIFTE_STYRING=aktiv` følger tjenesten rådet under (modus og styrke): først når rådet har holdt seg i
10 minutter, og høyst hver halvtime. Endrer noen viften i appen eller på panelet, holder styringen seg unna i
4 timer, og den rører den ikke når den er av eller under boost, natt- eller festmodus. Alle endringer logges i
`vifte_logg` og vises på kortet. `dryrun` logger bare hva den ville gjort. Rådet har slingringsmonn (tørt nok ved
55 %, og det gjelder til fukten når 60 %), så viften ikke skifter hver gang avfukteren slår seg av og på.

På kortet kan modus og styrke også velges **manuelt**, i et antall timer eller til automatikken slås på igjen.

Kortet gir også råd om drift for å holde fukten nede. Det sammenligner absolutt fuktighet inne (avfukteren i samme
rom, eller viftens sensor) med uteluften (Open-Meteo): tørr uteluft betyr at ventilasjon tørker, fuktig og mild
uteluft at avfukteren bør ta jobben.

1. Koble viften til wifi i Flexit Fans-appen og gi den fast IP i ruteren.
2. Sett `LADING_VIFTE_ADRESSE` og `LADING_VIFTE_ID` (16 tegn under frontpanelet) i `.env`. Passordet er 1111 fra
   fabrikk (`VIFTE_PASSORD` hvis det er endret). Appen kan ikke endre det, så viften bør stå på et nett du stoler på.

## Batteriprosent fra bilen (OBD2)

Med en OBD2-modul i bilen leses batteriprosenten automatisk, og planen lader til målet (standard 80 %) før avreise
i stedet for å gjette ut fra vanlig forbruk. Oppsettet i `bil/ampera-soc.yaml` er laget for **Opel Ampera-e /
Chevrolet Bolt EV** (PID 0x8334 på 0x7E4, som OVMS bruker) og en **Waveshare ESP32-S3-RS485-CAN** med ESPHome.
Andre biler trenger andre forespørsler, men tjenesten leser bare `sensor/Batteri` og `sensor/SoC alder` over HTTP.

- Modulen spør bare når bilen er våken (kjører eller lader), og sender ingenting når bussen er stille, så bilen
  vekkes ikke. Den trekker likevel litt strøm fra 12 V-batteriet hele tiden. Trekk den ut hvis bilen skal stå
  ubrukt lenge uten å lade.
- Kobling fra OBD-pluggen: pinne 16 (+12 V) til strøm +, 4 og 5 (jord) til strøm −, 6 til CAN H, 14 til CAN L.
  Ingen 120 Ω-terminering. Mål lederne med multimeter; fargene varierer.

1. Installer ESPHome (`pip install esphome` i et eget venv), kopier `bil/secrets.example.yaml` til
   `bil/secrets.yaml` og fyll inn passord.
2. `esphome compile bil/ampera-soc.yaml`, og flash `firmware.factory.bin` over USB-C på https://web.esphome.io.
   Sett WiFi der. Senere oppdateringer: `esphome upload bil/ampera-soc.yaml --device <adresse>`.
3. Gi modulen fast IP i ruteren, sett `LADING_BIL_ADRESSE` i `.env` og start tjenesten på nytt.

Hver ny måling legges inn som batteriprosent, som om den var skrevet inn på websiden. Siden viser «målt fra
bilen». Er bilen borte, beholdes siste måling.

**Forvarming:** står laderen på pause, får ikke bilen strøm fra nettet, og forvarmingen tar strømmen fra batteriet.
Melder modulen at bilen er i gang mens den står i laderen, gjenopptar styringen derfor ladingen med lav strøm
(`forvarm_strom`, standard 10 A, aldri over effektvakta), også når bilen er full eller utenfor ladetimene. Når bilen
slår seg av, pauses laderen igjen. Manuell pause gjelder likevel.

Modulen henter også batteritemperatur, batterispenning, kapasitet (Ah), ladestrøm og -spenning i bilen, og de
96 cellespenningene (hver halvtime når bilen er våken, men ikke i gang). Kilometerstand, utetemperatur og om bilen
er i gang leses rett fra trafikken på bussen. Ampera-e sender ikke kilometertelleren på bussen, så modulen summerer
kjørt avstand fra farten, og tjenesten kalibreres mot telleren i bilen (`POST /api/bil/km`). Verdiene lagres i `bil_logg` (høyst hvert 2. minutt) og vises på
kortet «Bilen». Med kilometerstanden regnes forbruk per måned i kWh per 100 km (fra stikkontakten, med ladetap)
og kr per km.

## API

| Sti | Innhold |
|---|---|
| `GET /` | Statusside |
| `GET /api/status` | Nå-tilstand: huset, laderen, denne timen, måneden, priser, styring og plan |
| `GET /api/regning` | Strømregning: hittil, prognose, per måned og elbilkostnad |
| `GET /api/innstillinger` | Strømavtale og støtteordning |
| `POST /api/innstillinger` | Lagre strømavtale og støtteordning, eller `{"tilbakestill": true}` |
| `POST /api/overstyring` | `{"type": "auto" \| "lad_naa" \| "pause" \| "timer" \| "batteri", "timer": N, "prosent": P, "maal": M}` |
| `POST /api/varmepumpe` | Styr varmepumpen, f.eks. `{"temperatur": 21.5}` eller `{"paa": false}` |
| `POST /api/varmepumpe/program` | Endre ukeprogrammet: lagre eller slette punkt, eller slå programmet av/på |
| `GET/POST /api/varmepumpe/innlogging` | Om innlogging til MELCloud Home er lagt inn, eller lagre/fjern den |
| `POST /api/tuya` | Styr luftfukter/avfukter, f.eks. `{"enhet": "<id>", "maal": 45}` |
| `GET/POST /api/tuya/innlogging` | Hvilke apparater som er koblet til, eller start innlogging med Smart Life / fjern |
| `GET /manifest.webmanifest`, `/sw.js` | Gjør siden installerbar som app (se under) |
| `GET /helse` | 200 når Tibber og Zaptec svarer, ellers 503 (for overvåking) |

POST krever `Content-Type: application/json` og headeren `X-Lading: 1`.
Forespørsler med andre vertsnavn enn `127.0.0.1`, `localhost`, `::1` og `LADING_WEB_VERTER` avvises med 421.
[API.md](API.md) beskriver alle felt og er skrevet slik at den kan gis til en KI-assistent på samme maskin.

## Som app på mobilen

Siden kan installeres som app (PWA) når den nås over https, f.eks. gjennom tunnelen over:
- **Android (Chrome):** menyen ⋮ → «Installer app» eller «Legg til på startskjermen».
- **iPhone (Safari):** del-knappen → «Legg til på Hjem-skjerm».

Appen åpnes i eget vindu uten adresselinje. Den henter alltid siden fra serveren. Er serveren utilgjengelig,
vises siste kopi uten data. Med Cloudflare Access sendes innloggingen med når manifestet hentes, og utløper den,
dukker innloggingssiden opp i appen.

## Data og backup

Alt lagres i SQLite-fila `data/lading.db` (WAL-modus):

| Tabell | Innhold |
|---|---|
| `maling` | Pulse-målinger hvert ~10. sekund |
| `time_hus` | Husets forbruk per time fra tre kilder: anslag, måleren og Elvia |
| `lader`, `time_lader`, `lader_maaler` | Laderens status, energi per time og laderens godkjente måler |
| `pris` | Spotpriser |
| `styring_logg` | Hver beslutning og kommando fra styringen |
| `innstilling` | Overstyring og strømavtale/støtte fra websiden |

Strømregningen lagres ikke. Den regnes ut fra tabellene og innstillingene hver gang.

Pulse-dataene kan ikke hentes på nytt, så ta backup. Bruk SQLite sin egen backup og ikke vanlig filkopi,
fordi databasen skrives til hele tiden:

```sh
sqlite3 data/lading.db ".backup '/sti/til/backup/lading-$(date +%F).db'"
```

Databasen vokser med ca. 9 000 rader i døgnet, noen hundre MB i året.

## Feilsøking

- **`journalctl --user -u lading`**, og «Datakilder» nederst på statussiden. Den viser siste kontakt og
  feil per kilde.
- **«Mangler i .env: …» ved oppstart:** en påkrevd verdi er tom. Se steg 2.
- **Kommando feilet med kode 527:** Eco-modus er på i Zaptec. Slå den av i appen.
- **Bilen starter ikke igjen etter pause:** noen biler går i dvale. Sjekk ladeinnstillingene i bilen og
  `LADING_STYRING_MAKS_STOPP`.
- **«Mangler ferske data fra Pulse»:** Pulse eller Tibber-API-et er nede. Styringen lader da med
  `TRYGG_STROM` til data kommer tilbake.

## Begrensninger

- Laderen får ikke batterinivå fra bilen. Uten OBD2-modul (se over) eller innlagt batteriprosent planlegges bilens
  vanlige forbruk de siste 14 dagene.
- Tariffen som følger med, er Elvias. Henting av timeverdier fra nettselskapet virker bare for Elvia.
- Én lader og én egen bil. Andre biler lades fullt, uten eget mål.
- Fasevakta ser på L1 og L3. Det er det måleren gir i IT-nett.
- Varmepumpe: bare luft-luft i MELCloud Home, og websiden viser den første enheten. Varmepumpen styres bare
  manuelt, ikke automatisk etter pris eller effekt.
- Luftfukter/avfukter: bare de kjente modellene kan styres, og strømforbruket deres måles ikke.

## Kode

```
lading/
  __main__.py   oppstart: starter alle oppgavene
  config.py     config.toml + .env + miljøvariabler
  tibber.py     Pulse i sanntid, timeforbruk
  zaptec.py     laderstatus og kommandoer
  priser.py     spotpriser og historikk
  elvia.py      timeverdier fra nettselskapet
  tariff.py     nettleie per dato
  status.py     data til statussiden, kapasitetstrinn
  plan.py       hvilke timer bilen skal lade
  styring.py    effektvakt, fasevakt, overstyring og utførelse
  effektvarsel.py  varsel når timen ligger an til å øke kapasitetstrinnet
  varmepumpe.py MELCloud Home: status, styring og strømforbruk per time
  tuya.py       luftfukter og avfukter lokalt (Tuya/Smart Life)
  shelly.py     bereder og basseng bak Shelly-releer (bare avlesing og varsel)
  bil.py        batteriprosent fra OBD2-modulen i bilen (bil/ampera-soc.yaml, ESPHome)
  gjest.py      andre biler i laderen: gjenkjenning, signert forbruk, kostnad og kvittering
  bereder.py    når berederen skal vente: effekttopper, dusjing på kvelden, bilen først
  ferie.py      feriemodus: bereder på nattariff, senket varmepumpe og bassengberegning
  vifte.py      ventilasjonsvifte (Flexit Roomie / Blauberg Vento) lokalt over UDP, varsler og fuktråd
  klima.py      utetemperatur, vedfyring, graddager, temperaturmodell og værvarsel
  varsel.py     push-varsler via ntfy (python -m lading.varsel sender et testvarsel)
  avtale.py     strømavtale og støtteordning
  regning.py    strømregning, prognose og historikk
  elbil.py      hva elbilen koster
  web.py        statusside og API
  finn.py       finner ID-ene til .env
  static/index.html
  static/manifest.webmanifest, sw.js, ikon-*.png   installerbar app (PWA)
```

## Lisens

Copyright © 2026 Andreas Noteng

Dette programmet er fri programvare: du kan distribuere det videre og/eller endre det under vilkårene i
GNU General Public License, slik den er publisert av Free Software Foundation, enten versjon 3 av lisensen
eller (etter ditt valg) en hvilken som helst senere versjon (`GPL-3.0-or-later`).

Programmet distribueres i håp om at det er nyttig, men UTEN NOEN GARANTI, heller ikke underforstått garanti
om SALGBARHET eller EGNETHET FOR ET BESTEMT FORMÅL. Se [LICENSE](LICENSE) for hele lisensteksten.
