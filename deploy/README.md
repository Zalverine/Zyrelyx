# Deploying A11yPilot

One server with Docker runs the whole stack. Caddy serves HTTPS on port 443 and gets its
own Let's Encrypt certificate; nothing else is reachable from outside. The production
override turns on the public-demo limits:

- anyone can scan public sites, and the bundled sample shop at `http://sample-site:4173/`;
- fixes run only on the bundled sample shop (and repositories listed in `DEMO_REPOS`),
  because installing and building a repository runs its code;
- scans are capped at 100 pages, with at most 20 unfinished in total and 2 per visitor;
- pull requests are off.

To run it on a spare laptop at home instead, with a fixed public address through
Tailscale Funnel, see [LAPTOP.md](LAPTOP.md).

## Size

2 vCPUs and 8 GB of memory run 3 browser workers and the fix agent. On Azure that is
`Standard_B2as_v2`, about $36 a month in Central India, which the Azure for Students credit
covers.

## Azure for Students

1. Sign up at <https://azure.microsoft.com/free/students> with your college email. No card
   is needed; the subscription gets $100 of credit for 12 months.
2. Create the VM. In the portal: Ubuntu Server 24.04 LTS, size `Standard_B2as_v2`, region
   Central India, SSH key login, inbound ports 22, 80 and 443, a 64 GB disk, and a DNS name
   label on the public IP. Or with the Azure CLI:

   ```bash
   az login
   az group create -n a11ypilot -l centralindia
   az vm create -g a11ypilot -n a11ypilot --image Ubuntu2404 --size Standard_B2as_v2 \
     --admin-username azureuser --generate-ssh-keys --os-disk-size-gb 64 \
     --public-ip-address-dns-name <label>
   az vm open-port -g a11ypilot -n a11ypilot --port 80,443 --priority 900
   ```

   The site's address is then `<label>.centralindia.cloudapp.azure.com`.
3. On the server (`ssh azureuser@<label>.centralindia.cloudapp.azure.com`):

   ```bash
   curl -fsSL https://get.docker.com | sudo sh
   sudo usermod -aG docker $USER && newgrp docker
   git clone https://github.com/Zalverine/Zyrelyx.git && cd Zyrelyx
   cp .env.example .env && nano .env        # set GEMINI_API_KEY
   export SITE_ADDRESS=<label>.centralindia.cloudapp.azure.com CATALOG_SIZE=200
   docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build --scale worker=3
   ```

4. Open `https://<label>.centralindia.cloudapp.azure.com`. The first request can take a
   few seconds while Caddy gets the certificate.
5. Run one scan of the sample shop and one fix. Model answers are cached in Postgres, so
   every later fix of the sample shop reuses them: it is fast and uses no model quota.

## Any other server

The same commands work on any Linux machine with Docker Compose 2.24 or newer, as long
as ports 80 and 443 reach it and `SITE_ADDRESS` is a DNS name that points at it. Without
a domain, `<public-ip>.sslip.io` works. To show the broken sample shop on a second name,
set `SAMPLE_SITE_ADDRESS` (for example `shop.<public-ip>.sslip.io`).

## Operating it

```bash
COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml"
$COMPOSE ps                                   # health of every service
$COMPOSE logs -f remediator                   # the fix agents
git pull && $COMPOSE up -d --build --scale worker=3   # update
```

Every service restarts after a crash or a reboot. Queued page jobs survive a Redis
restart (append-only file), and a page whose worker dies is picked up again by another
worker within about a minute.
