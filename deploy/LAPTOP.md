# Running the public demo on a spare laptop

A spare laptop can host the demo for a week if it stays plugged in, awake and online.
Tailscale Funnel gives it a fixed public HTTPS address (`https://<name>.<tailnet>.ts.net`)
without a domain, a router change or a public IP, so it also works behind the
carrier-grade NAT most Indian home connections use.

## What the laptop needs

Measured on the full stack (see the numbers below):

| | Minimum (1 to 2 browser workers) | Recommended (2 to 3 workers) |
|---|---|---|
| CPU | 2 cores, 64-bit x86 | 4 cores or more |
| Memory | 4 GB plus 4 GB swap | 8 GB |
| Free disk | 25 GB | 40 GB, SSD |
| Network | Wi-Fi | Ethernet |

With 2 browser workers, the whole stack peaked at 1.4 GB of memory during a 100-page crawl
followed by a fix run (`docker stats`, sampled every 2 seconds). Each browser worker
peaked at 0.5 to 0.6 GB, the fix agent at 0.5 GB while it rebuilt and re-scanned the shop,
and Postgres, Redis, the API and Caddy together stayed under 0.2 GB. A busy worker or a
fix build uses about one CPU core, so with 2 cores, crawls and fixes still work but run
slower.

The disk holds the Docker images (4.7 GB), the build cache (about 5 GB) and the work
folder of fix runs; Ubuntu Server itself needs about 5 GB.

## 1. Install Ubuntu Server 24.04 LTS

Linux is more dependable than Windows for a week unattended: no forced update reboots,
no sleep settings to fight, and more memory left for the browsers. Install Ubuntu Server
24.04 LTS from a USB stick (this wipes the laptop), and tick "Install OpenSSH server".

Keep it awake with the lid closed, and never suspend:

```bash
sudo sed -i 's/^#\?HandleLidSwitch=.*/HandleLidSwitch=ignore/; s/^#\?HandleLidSwitchExternalPower=.*/HandleLidSwitchExternalPower=ignore/' /etc/systemd/logind.conf
sudo systemctl restart systemd-logind
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target
```

If the BIOS has "Power on after AC loss" (or "Restore on AC power loss"), turn it on. The
battery covers short power cuts; the router needs power too.

On a 4 GB machine, add swap:

```bash
sudo fallocate -l 4G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile
sudo swapon /swapfile && echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

## 2. Start A11yPilot

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && newgrp docker
git clone https://github.com/Zalverine/Zyrelyx.git && cd Zyrelyx
cp .env.example .env && nano .env            # set GEMINI_API_KEY
export SITE_ADDRESS=:80 CATALOG_SIZE=200
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.tunnel.yml \
  up -d --build --scale worker=4             # 4 on 4 cores and 16 GB; 2 on 8 GB; 1 on 4 GB
curl -s http://127.0.0.1:8088/api/health     # {"ok":true,"public_demo":true,...}
```

Every container restarts by itself after a crash or a reboot.

Home routers often show their admin page on the home's own public address to anyone inside,
and the scanner is inside. To refuse that address too, add it to `.env` and start the stack
again. If your provider changes it, update it:

```bash
echo "BLOCKED_ADDRESSES=$(curl -4s https://api.ipify.org)" >> .env
```

## 3. Publish it with Tailscale Funnel

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up                    # open the printed link and sign in (free Personal plan)
sudo tailscale set --hostname a11ypilot
sudo tailscale funnel --bg 8088      # approve the prompts: it turns on HTTPS and Funnel
tailscale funnel status              # shows https://a11ypilot.<tailnet>.ts.net
```

`--bg` keeps the Funnel on after reboots. If a Funnel already points at another local port
(for example 8080), set `TUNNEL_PORT=8080` when you start the stack instead of changing it. The address stays the same as long as the
machine name and the tailnet name stay the same, so rename the tailnet (Tailscale admin
console, DNS page) before you put the address on Devpost, not after.

Check it from a phone on mobile data, then warm the model cache: scan the sample shop
and run one fix. Later fixes of the sample shop reuse the cached model answers, so they
are fast and use no model quota.

## Why Funnel

| | Tailscale Funnel | ngrok free | Cloudflare quick tunnel |
|---|---|---|---|
| Address | fixed `*.ts.net` | fixed `*.ngrok-free.app` | new random address on every start |
| Limits | bandwidth limits, no figure published | 1 GB and 20,000 requests a month | 200 requests in flight |
| Visitors see | the app | a warning page first | the app |

The dashboard polls the API every few seconds while a scan or fix runs, so 20,000
requests a month would not last through judging. Sources: the
[Funnel docs](https://tailscale.com/kb/1223/funnel), the
[ngrok free plan limits](https://ngrok.com/docs/pricing-limits/free-plan-limits) and the
[Cloudflare quick tunnel docs](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)
(December 2026).

## Operating it

```bash
COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.tunnel.yml"
$COMPOSE ps                      # every service should be "Up"
$COMPOSE logs -f remediator      # the fix agents
git pull && SITE_ADDRESS=:80 $COMPOSE up -d --build --scale worker=4   # update
```
