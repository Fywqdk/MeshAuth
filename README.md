# MeshAuth – verify MeshCore repeater owners

Proves that someone controls a MeshCore repeater. A person gets a unique code from the built-in web page (or your own website), puts it in their repeater's *owner info*, and this service asks the repeater for its owner info at night. If the code is there, the row is marked `verified=true`.

```
admins.csv ──► for each pending row: owner request (direct route) ──► repeater
     ▲                                                                   │
     └──── verified=true  ◄── code found in "<name>\n<owner info>" ◄─────┘
```

## How it works (and why)

- **Only repeaters answer.** The owner request (anonymous request type `0x02`) is handled by the repeater firmware only, not by room servers or companions.
- **The request must arrive direct, not flooded.** The firmware drops a flooded owner request without a word. So the service needs a route (the chain of repeaters) to each node.
- **Routes come from adverts.** Every repeater floods an advert now and then. Each repeater it passes adds its hash to the packet's path, so the advert tells us the route back. The service listens to the companion's RX log all day and saves the newest route per repeater in `path_cache.json`. It sends nothing while doing this.
- **At night it asks.** Inside `CHECK_WINDOW` it goes through the pending rows one at a time, `REQUEST_SPACING_SECONDS` apart. Per node it tries, in order: the route from its own advert log, the companion's own table of recently heard adverts, a path already stored on the contact, and zero hop (direct neighbour). It stops at the first answer, after at most `MAX_ATTEMPTS_PER_NODE` requests. Each wait for an answer is capped at `MAX_REPLY_TIMEOUT_SECONDS`, and after `NODE_TIMEOUT_SECONDS` in total it gives up on the node (`no_answer`) and moves on.
- **The answer cannot be faked.** The reply is encrypted with the shared secret of the repeater's key and the companion's key, so only the real repeater can produce one. The code is only checked against the public key on its own row, so copying someone's code onto another node gets you nothing.
- **The companion is left as it was.** If the repeater is not a contact, a temporary contact is added and then removed (`REMOVE_ADDED_CONTACTS`). If it is a contact, its stored path is put back afterwards.

## Web interface

The service serves a small page on `http://<host>:8080/` (`WEB_PORT`):

- **Get a code:** paste the repeater's public key, your name and optionally your companion ID (used as a user id) to get a 5-character code (letters and digits, without look-alikes like 0/O and 1/I/L), plus the exact `set owner.info …` command. One code per node, and it never changes: asking again shows the same code. The first person to ask is stored as the owner.
- **Nodes:** every row in the CSV with status, owner, last check and whether a route is known. Codes are never shown in the list.
- **Heard repeaters:** every repeater heard within `PATH_MAX_AGE_DAYS`, nearest first, with route, path-hash size and status. **Get code** fills its public key into the form, so owners don't have to dig the 64-character key out of the app.
- **Live log:** the service's log, including adverts as they are heard.

There is no login. Keep it on the LAN, or put it behind a reverse proxy with authentication (e.g. Pangolin, Authelia, Caddy with basic auth) before it faces the internet. The proxy target is plain `http://<host>:8080`.

## The CSV

```csv
public_key,admin_code,verified
1f2e3d4c…(64 hex),K7RTQ,false
```

| column | who writes it | meaning |
|---|---|---|
| `public_key` | website | the repeater's full public key (64 hex characters) |
| `admin_code` | website | the code the owner puts in owner info |
| `verified` | service | `true` once the code has been seen. Never set back to `false`, so the owner may remove the code afterwards. |
| `node_name` | service | the name the repeater reported |
| `last_checked` | service | time of the last attempt |
| `last_result` | service | `verified`, `code_missing` (answered, but the code isn't there), `no_answer` or `error: …` |
| `verified_at` | service | when the code was first seen |
| `claimed_by`, `claimed_id`, `claimed_at` | web page | the owner's name, their companion ID (optional user id: the companion's public key or its first 8+ hex characters) and when the code was made |

Any other columns (e-mail, user ID, …) are kept as they are. Comma, semicolon and tab are all accepted as separators. The code is matched case-insensitively, spaces inside it are ignored, and it must stand as a word of its own (not glued to other letters or digits), so a short code can't match by accident. Owner info holds at most 119 characters. The web page makes 5-character codes; that is plenty, since a code only proves something for the one node it belongs to. A node's code never changes once made: asking again shows the same code. Only someone with admin access to the node can put it in owner info, so showing it again gives nothing away. Anything else in owner info (location, antenna height, …) is ignored.

The file is written atomically and re-read before each update, under an `flock` on `admins.csv.lock`. If the website writes to the same file, it should take the same lock. If the site grows, swap `registry.py` for a database. The rest of the service only uses `load()` and `update()`.

## For the node owner

Log in to the repeater as admin (app or serial console) and run:

```
set owner.info <your name> K7RTQ
```

Other text in owner info (location, antenna height, …) may stay. The code just has to be there as a word of its own. Once verified, you may remove it again.

## Setup

```bash
git clone https://github.com/Fywqdk/MeshAuth.git && cd MeshAuth
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env              # set MESH_HOST (or MESH_CONNECTION=serial)
mkdir -p data && cp admins.example.csv data/admins.csv
```

**Use a separate companion node.** A companion over TCP usually accepts one client at a time, so this service cannot share a node with MeshDisc or the phone app.

## Commands

```bash
python -m meshauth run              # the service: listen all the time, check inside CHECK_WINDOW
python -m meshauth status           # what the running service is doing
python -m meshauth check-now        # check all pending rows now
python -m meshauth ask <public_key> # print one repeater's owner info (CSV untouched)
python -m meshauth listen 60        # show repeater adverts as they are heard, for 60 minutes
python -m meshauth paths            # show which rows have a known route
```

The service logs every repeater advert that gives a new route (logger `meshauth.adverts`; echoes of the same advert only at `LOG_LEVEL=DEBUG`).

**The service never has to be stopped.** It listens on a Unix socket (`CONTROL_SOCKET`, by default `meshauth.sock` next to the CSV). `check-now`, `ask` and `listen` send their job there, and the service runs it on its own connection while it keeps listening. Its log is streamed back to your terminal. A lock keeps only one owner request on air at a time: an `ask` during the night's check waits for the current node to finish. If no service is running, the commands connect to the companion themselves.

On a fresh install the service knows no routes yet. Let it run at least a day before the first night, or run `listen` for a while. Repeaters often advertise only every few hours.

### With Docker Compose

```bash
docker compose up -d --build
docker compose logs -f
```

The CSV and the route cache live in `./data`. See [DOCKER.md](DOCKER.md) for a step-by-step guide.

### In a Debian LXC (Proxmox)

`deploy/install-lxc.sh` does everything in the next section in one go on Debian 12/13: packages, user, venv, settings in `/etc/meshauth/meshauth.env`, data in `/var/lib/meshauth`, a `meshauth` CLI wrapper and the systemd unit. Run it again to update.

Inside the container, as root:

```bash
apt-get update && apt-get install -y curl
curl -fsSLo /root/install-lxc.sh https://raw.githubusercontent.com/Fywqdk/MeshAuth/main/deploy/install-lxc.sh
bash /root/install-lxc.sh            # asks for the companion's IP; or: MESH_HOST=192.168.1.60 bash /root/install-lxc.sh
```

Afterwards: web page on port 8080, settings in `/etc/meshauth/meshauth.env` (then `systemctl restart meshauth`), log with `journalctl -u meshauth -f`, and commands as `meshauth status`, `meshauth check-now` and so on.

### As a systemd service

```bash
sudo useradd --system --home-dir /opt/meshauth --shell /usr/sbin/nologin meshauth
# copy the project to /opt/meshauth, create .venv and data/ there, fill in .env, chown -R meshauth: /opt/meshauth
sudo install -m 644 deploy/meshauth.service /etc/systemd/system/
sudo systemctl enable --now meshauth
journalctl -u meshauth -f
```

## Tests

```bash
pip install pytest && python -m pytest
```

## Limits

- Multi-hop routes rest on the firmware's path encoding (checked against MeshCore source as of Nov 2026). Verified on air with 2-byte path hashes over routes of up to 2 hops; 2-byte is the recommended setting in Denmark and what most of the Danish mesh runs. 1- and 3-byte hashes and routes of 3+ hops are not tested on air yet.
- Repeaters rate-limit anonymous requests. That is one more reason the service asks each node at most a few times a night.
- If a repeater's route changes between its last advert and the night, the request fails and is tried again the next night.

## License

[MIT](LICENSE)
