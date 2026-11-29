# MeshAuth with Docker – step by step

This guide runs MeshAuth as a Docker Compose service on a Linux machine that can reach the companion node over the network (or USB).

```
[companion node] ──TCP :5000──► [meshauth container] ──► ./data/admins.csv
                                                        └► ./data/path_cache.json
```

## 0. Requirements

- Docker and Docker Compose v2 (`docker compose version` must answer).
- A **companion node that nothing else is using**. A companion usually takes one TCP client at a time, so MeshDisc, the phone app or another MeshAuth process must not be connected to the same node.
- The machine's time zone doesn't matter. The container uses `TZ` (default `Europe/Copenhagen`), and that is the time `CHECK_WINDOW` follows.

Check that the node can be reached from the machine:

```bash
nc -vz 192.168.1.60 5000
```

## 1. Get the project

```bash
git clone https://github.com/Fywqdk/MeshAuth.git
cd MeshAuth
```

If you already have the folder, just go into it.

## 2. Configure `.env`

```bash
cp -n .env.example .env
nano .env
```

The important ones:

| Key | Set to |
|---|---|
| `MESH_CONNECTION` | `tcp` (or `serial`, see step 7) |
| `MESH_HOST` / `MESH_PORT` | the node's IP and port, usually `5000` |
| `CHECK_WINDOW` | when requests may be sent, e.g. `02:00-05:00` |
| `NODE_TIMEOUT_SECONDS` | the most time spent on one node (default 120) |

You don't need to touch `ADMINS_CSV` and `PATH_CACHE`. In the container they always point to `/data`, which is the `./data` folder here.

## 3. Put the admin list in `data/`

```bash
mkdir -p data
[ -f data/admins.csv ] || cp admins.example.csv data/admins.csv
```

The file needs at least the columns `public_key,admin_code,verified`. Whatever writes the file (e.g. your website) needs write access to `data/`.

## 4. Build and start

```bash
docker compose up -d --build
```

The container runs as your own user (UID/GID 1000 by default), so the files in `data/` stay yours. If you use another UID:

```bash
UID=$(id -u) GID=$(id -g) docker compose up -d --build
```

## 5. Check that it runs

```bash
docker compose ps
docker compose logs -f
```

You should see something like:

```
INFO meshauth.service: Checks run between 02:00 and 05:00; outside that the service only listens for adverts
INFO meshauth.service: Connected to companion 'MeshAuth'
```

Outside the check window the service sends nothing. It only listens for adverts and saves routes in `data/path_cache.json`.

## 5b. The web interface

Open `http://<machine IP>:8080/` in a browser. There you can:

- get codes for repeaters (you enter your name and optionally your companion ID; a node's code never changes, so asking again gives the same one),
- see all nodes with status and known route,
- see every repeater heard recently and get a code for it with one click,
- follow the service's log live.

Change the port with `WEB_PORT` in `.env`. There is **no login**, so the page should only be reachable from your own network. To put it on the internet, place it behind a reverse proxy with authentication (e.g. Pangolin with authentication turned on). The proxy target is plain `http://<machine IP>:8080`, not https.

## 6. Run commands by hand

The service does **not** need to be stopped. Commands are sent to the running service through `data/meshauth.sock`, and it runs them on its own connection while it keeps listening. Its log is shown in your terminal while the command runs.

```bash
docker compose run --rm meshauth status             # what the service is doing right now
docker compose run --rm meshauth listen 30          # show adverts for 30 minutes (Ctrl+C stops)
docker compose run --rm meshauth ask <public_key>   # get one repeater's owner info
docker compose run --rm meshauth check-now          # check all pending rows now
docker compose run --rm meshauth paths              # which rows have a known route
```

Only one owner request is sent at a time. If the nightly check is running, an `ask` waits until the current node is done. If the service isn't running, the commands connect to the node themselves.

Adverts can also be followed directly in the service log with `docker compose logs -f`.

## 7. USB instead of TCP (optional)

1. Find the device: `ls /dev/serial/by-id/`. Prefer the long `by-id` path; it doesn't change on reboot.
2. Set in `.env`: `MESH_CONNECTION=serial` and `MESH_SERIAL_PORT=/dev/ttyUSB0`.
3. Remove the `#` in front of `devices:` and `group_add:` in `docker-compose.yml`, and fix the device path.
4. `docker compose up -d`.

## 8. Updating

```bash
git pull
docker compose up -d --build
```

`data/` and `.env` are left alone by an update.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `Companion error: … Connection refused` | Wrong IP/port, or another client is connected to the node. |
| `Retrying in …s` again and again | The node can't be reached. Check with `nc -vz` from step 0. |
| `Permission denied: '/data/…'` | `data/` is owned by another user. Run `sudo chown -R $(id -u):$(id -g) data` or set `UID`/`GID` (step 4). |
| The check starts at the wrong time | Wrong `TZ`. Set `TZ=…` in the environment or in `docker-compose.yml`. |
| The page won't open | Check `docker compose ps` (the port should show as `0.0.0.0:8080->8080`) and your firewall. |
| The page works on the LAN but not through a proxy | Test from the proxy's machine (e.g. Newt): `curl http://<IP>:8080/api/overview`. The target must be `http`, and the IP must be the full LAN IP, not `localhost`. |
| Many `no_answer` | No route known yet (see `paths`), the repeater runs old firmware, or the route has changed. Let the service listen for a day. |

## Proxmox LXC without Docker

`deploy/install-lxc.sh` installs MeshAuth directly in a Debian 12/13 LXC as a systemd service. Inside the LXC, as root:

```bash
apt-get update && apt-get install -y curl
curl -fsSLo /root/install-lxc.sh https://raw.githubusercontent.com/Fywqdk/MeshAuth/main/deploy/install-lxc.sh
bash /root/install-lxc.sh
```

The script asks for the companion node's IP. Afterwards:

| What | Where |
|---|---|
| Web interface | `http://<LXC IP>:8080/` |
| Settings | `/etc/meshauth/meshauth.env`, then `systemctl restart meshauth` |
| Admin list | `/var/lib/meshauth/admins.csv` |
| Log | `journalctl -u meshauth -f` |
| Commands | `meshauth status`, `meshauth check-now`, `meshauth listen 10` … |

Run the script again to update. Settings and data are kept. See the comment at the top of the script for details.
