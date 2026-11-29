# MeshAuth i Docker – trin for trin

Guiden kører MeshAuth som en Docker Compose-tjeneste på en Linux-maskine, der kan nå companion-noden over netværket (eller USB).

```
[companion-node] ──TCP :5000──► [meshauth-container] ──► ./data/admins.csv
                                                        └► ./data/path_cache.json
```

## 0. Forudsætninger

- Docker og Docker Compose v2 (`docker compose version` skal svare).
- En **companion-node, som ingen andre bruger samtidig**. En companion tager typisk kun én TCP-klient ad gangen, så MeshDisc, telefon-appen eller en anden MeshAuth-proces må ikke være forbundet til den samme node.
- Maskinens tidszone er ligegyldig. Containeren bruger `TZ` (standard `Europe/Copenhagen`), og det er den tid, `CHECK_WINDOW` følger.

Tjek, at noden kan nås fra maskinen:

```bash
nc -vz 192.168.1.60 5000
```

## 1. Hent projektet

```bash
git clone https://github.com/Fywqdk/MeshAuth.git
cd MeshAuth
```

Har du allerede mappen, så gå bare ind i den.

## 2. Konfigurér `.env`

```bash
cp -n .env.example .env
nano .env
```

Det vigtigste:

| Nøgle | Sæt til |
|---|---|
| `MESH_CONNECTION` | `tcp` (eller `serial`, se trin 7) |
| `MESH_HOST` / `MESH_PORT` | nodens IP og port, typisk `5000` |
| `CHECK_WINDOW` | hvornår der må spørges, fx `02:00-05:00` |
| `NODE_TIMEOUT_SECONDS` | hvor længe der højst bruges på én node (standard 120) |

`ADMINS_CSV` og `PATH_CACHE` behøver du ikke røre. I containeren peger de altid på `/data`, som er mappen `./data` her.

## 3. Læg admin-listen i `data/`

```bash
mkdir -p data
[ -f data/admins.csv ] || cp admins.example.csv data/admins.csv
```

Filen skal mindst have kolonnerne `public_key,admin_code,verified`. Den, der skriver filen (fx websitet), skal have skriveadgang til `data/`.

## 4. Byg og start

```bash
docker compose up -d --build
```

Containeren kører som din egen bruger (UID/GID 1000 som standard), så filerne i `data/` forbliver dine. Bruger du en anden UID:

```bash
UID=$(id -u) GID=$(id -g) docker compose up -d --build
```

## 5. Tjek at den kører

```bash
docker compose ps
docker compose logs -f
```

Du skal se noget i stil med:

```
INFO meshauth.service: Checks run between 02:00 and 05:00; outside that the service only listens for adverts
INFO meshauth.service: Connected to companion 'MeshAuth'
```

Uden for tidsvinduet sender tjenesten intet. Den lytter kun efter adverts og gemmer ruter i `data/path_cache.json`.

## 5b. Webinterfacet

Åbn `http://<maskinens IP>:8080/` i en browser. Her kan du:

- lave koder til repeatere (man skriver sit navn og evt. sit companion ID; en nodes kode ændres aldrig, så spørger man igen, får man den samme),
- se alle noder med status og kendt rute,
- følge tjenestens log live.

Porten ændres med `WEB_PORT` i `.env`. Der er **ingen login**, så siden skal kun kunne nås fra dit eget netværk. Skal den ud på internettet, så sæt den bag en reverse proxy med login (fx Pangolin med godkendelse slået til). Proxyens target er almindelig `http://<maskinens IP>:8080`, ikke https.

## 6. Kør kommandoerne manuelt

Tjenesten skal **ikke** stoppes. Kommandoerne sendes til den kørende tjeneste via `data/meshauth.sock`, og den udfører dem på sin egen forbindelse, mens den lytter videre. Dens log vises i din terminal, mens kommandoen kører.

```bash
docker compose run --rm meshauth status             # hvad laver tjenesten lige nu
docker compose run --rm meshauth listen 30          # vis adverts i 30 minutter (Ctrl+C stopper)
docker compose run --rm meshauth ask <public_key>   # hent én repeaters owner info
docker compose run --rm meshauth check-now          # tjek alle ventende rækker nu
docker compose run --rm meshauth paths              # hvilke rækker har en kendt rute
```

Der sendes kun én owner-forespørgsel ad gangen. Kører natten tjek, venter en `ask`, til den aktuelle node er færdig. Kører tjenesten ikke, forbinder kommandoerne selv til noden.

Adverts kan også følges direkte i tjenestens log med `docker compose logs -f`.

## 7. USB i stedet for TCP (valgfrit)

1. Find enheden: `ls /dev/serial/by-id/`. Brug gerne den lange `by-id`-sti, den ændrer sig ikke ved genstart.
2. Sæt i `.env`: `MESH_CONNECTION=serial` og `MESH_SERIAL_PORT=/dev/ttyUSB0`.
3. Fjern `#` foran `devices:` og `group_add:` i `docker-compose.yml`, og ret enhedsstien.
4. `docker compose up -d`.

## 8. Opdatering

```bash
git pull                       # hvis projektet ligger i git
docker compose up -d --build
```

`data/` og `.env` røres ikke ved en opdatering.

## Fejlfinding

| Symptom | Årsag / løsning |
|---|---|
| `Companion error: … Connection refused` | Forkert IP/port, eller en anden klient er forbundet til noden. |
| `Retrying in …s` igen og igen | Noden er ikke tilgængelig. Tjek med `nc -vz` fra trin 0. |
| `Permission denied: '/data/…'` | `data/` ejes af en anden bruger. Kør `sudo chown -R $(id -u):$(id -g) data` eller sæt `UID`/`GID` (trin 4). |
| Tjekket starter på et forkert tidspunkt | Forkert `TZ`. Sæt `TZ=…` i miljøet eller i `docker-compose.yml`. |
| Siden kan ikke åbnes | Tjek `docker compose ps` (porten skal stå som `0.0.0.0:8080->8080`) og din firewall. |
| Siden virker på LAN, men ikke via proxy | Tjek fra proxyens maskine (fx Newt): `curl http://<IP>:8080/api/overview`. Target skal være `http`, og IP'en skal være den fulde LAN-IP, ikke `localhost`. |
| Mange `no_answer` | Ingen rute kendt endnu (se `paths`), repeateren er på gammel firmware, eller ruten har ændret sig. Lad tjenesten lytte et døgn. |

## Proxmox LXC uden Docker

`deploy/install-lxc.sh` installerer MeshAuth direkte i en Debian 12/13-LXC som en systemd-tjeneste. Fra Proxmox-værten:

Inde i LXC'en, som root:

```bash
apt-get update && apt-get install -y curl
curl -fsSLo /root/install-lxc.sh https://raw.githubusercontent.com/Fywqdk/MeshAuth/main/deploy/install-lxc.sh
bash /root/install-lxc.sh
```

Scriptet spørger efter companion-nodens IP. Bagefter:

| Hvad | Hvor |
|---|---|
| Webinterface | `http://<LXC'ens IP>:8080/` |
| Indstillinger | `/etc/meshauth/meshauth.env`, derefter `systemctl restart meshauth` |
| Admin-listen | `/var/lib/meshauth/admins.csv` |
| Log | `journalctl -u meshauth -f` |
| Kommandoer | `meshauth status`, `meshauth check-now`, `meshauth listen 10` … |

Kør scriptet igen for at opdatere. Indstillinger og data bevares. Se kommentaren øverst i scriptet for detaljer.
