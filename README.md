# Recipe to HA

Type a RecipeTin Eats recipe name, pick the right match, untick what you already
have, and the rest goes onto your Home Assistant shopping list.

Nothing is added until you press **Add ticked to shopping list**.

## How it works

1. **Find**: type a name ("chicken chasseur"). It searches RecipeTin Eats with the
   site's own search and shows the top matches. Pasting a recipetineats.com link
   skips straight to step 2.
2. **Review**: ingredients are shown in the recipe's own sections, with quantities.
   - Lines that appear twice (salt, butter) are merged and their amounts summed
     when the units match (2 × 30 g butter becomes "Unsalted butter (60 g)").
   - Things already on your HA shopping list start **unticked** ("already on your list").
   - Pantry staples start **unticked** ("you usually have this"). Salt, pepper and
     water are staples to begin with. Tick **Remember unticked items as pantry
     staples** when you submit to teach it what you keep at home.
   - Every line is editable, so you can change "Garlic cloves (3)" to "Garlic" before it goes.
3. **Add**: only ticked lines are sent, one item each, with `todo.add_item`.

It reads the WP Recipe Maker recipe card (amount, unit, name, notes and section
headings are separate fields there) and falls back to the page's schema.org
Recipe data if the card isn't found. Only recipetineats.com pages are fetched.

## Install as a Home Assistant add-on (recommended)

This puts **Recipes** in Home Assistant's sidebar. It works at home and over
Nabu Casa, uses HA's own login, and needs no token.

1. In Home Assistant: **Settings → Apps → Install app**, then the top-right
   menu → **Repositories**. (On older versions: Settings → Add-ons → Add-on Store.)
2. Add `https://github.com/JoshuaKilazoglou/recipe-to-ha` and press **Add**.
3. Find **Recipe to Shopping List** in the store, press **Install**, then **Start**.
   Turn on **Show in sidebar**.
4. If your list isn't `todo.shopping_list`, change **todo_entity** on the
   **Configuration** tab and restart the add-on.

Updates: bump `version` in `recipe_to_ha/config.yaml` and push. HA then offers the
update, and you install it with one click.

## Run it on its own (container or LXC)


You need: somewhere on your network to run a small container (your Proxmox box,
an LXC with Docker, or any machine with Python 3.9+), and your HA to-do entity
(the built-in Shopping List is `todo.shopping_list`; a Local To-do list works too).

### 1. Make a Home Assistant token

In Home Assistant: your profile (bottom left) → **Security** tab → **Long-lived
access tokens** → **Create token**. Name it `recipe-to-ha` and copy it. You'll
paste it into a file on your own server in the next step, nowhere else.

### 2. Configure

```bash
cp .env.example .env
nano .env        # set HA_URL, HA_TOKEN, and HA_TODO_ENTITY if not todo.shopping_list
```

To find your entity: **Settings → Devices & services → Entities**, search "todo".

### 3. Check it can read recipes (adds nothing)

```bash
python3 app.py check chicken chasseur
```

This prints the top matches and the list it would build for the first one.

### 3b. Check it can reach Home Assistant (adds nothing)

```bash
set -a; . ./.env; set +a; python3 app.py check-ha
```

This tests the address, the token and the to-do entity, and says which one is
wrong. A `homeassistant.local` address often doesn't resolve inside an LXC: use
HA's IP address in `HA_URL` instead.

### 4. Run it

With Docker:

```bash
docker compose up -d --build
```

Or straight from Python:

```bash
set -a; . ./.env; set +a; python3 app.py
```

Open `http://<server-ip>:8099` on your phone. Add it to your home screen
(Safari: Share → Add to Home Screen; Chrome: ⋮ → Add to Home screen).

### 5. Optional: show it inside Home Assistant

Add a **Webpage** card to a dashboard with URL `http://<server-ip>:8099`, or give it
its own sidebar entry: **Settings → Dashboards → Add dashboard → Webpage**.

If you open HA over `https` (Nabu Casa or a reverse proxy), the browser blocks an `http` page inside it, so
put this behind the same proxy with `https` too, or just use the home-screen link.

## Proxmox LXC without Docker

The app only needs Python, so a plain Debian container is enough.

1. Proxmox web UI: **local** storage → **CT Templates** → **Templates** → download `debian-12-standard` (or 13).
2. **Create CT**: hostname `recipe-to-ha`, unprivileged, that template, 4 GB disk, 1 core, 512 MB RAM, network DHCP on `vmbr0`. Start it, and set **Options → Start at boot** to Yes.
3. Copy the archive in via the Proxmox host (Debian blocks root password logins over SSH inside the container):
   ```powershell
   scp .\recipe-to-ha.tar.gz root@<proxmox-ip>:/root/
   ```
   then in the Proxmox host's shell:
   ```bash
   pct push <ctid> /root/recipe-to-ha.tar.gz /opt/recipe-to-ha.tar.gz
   ```
4. In the container's console:
   ```bash
   apt update && apt install -y python3
   cd /opt && tar xzf recipe-to-ha.tar.gz && cd recipe-to-ha
   cp .env.example .env && chmod 600 .env && nano .env
   python3 app.py check chicken chasseur
   ```
5. Run it as a service:
   ```bash
   cat > /etc/systemd/system/recipe-to-ha.service <<'UNIT'
   [Unit]
   Description=Recipe to HA
   After=network-online.target
   Wants=network-online.target

   [Service]
   WorkingDirectory=/opt/recipe-to-ha
   EnvironmentFile=/opt/recipe-to-ha/.env
   ExecStart=/usr/bin/python3 app.py
   Restart=always

   [Install]
   WantedBy=multi-user.target
   UNIT
   systemctl enable --now recipe-to-ha
   ```
6. Find the container's IP with `ip -4 a`, then open `http://<ct-ip>:8099`.
   Logs: `journalctl -u recipe-to-ha -f`.

## Updating from GitHub

Install from the repo once instead of copying the archive (step 3 above):

```bash
apt install -y git
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519   # then add ~/.ssh/id_ed25519.pub
cat ~/.ssh/id_ed25519.pub                         # to the repo: Settings > Deploy keys (read-only)
git clone git@github.com:<you>/recipe-to-ha.git /opt/recipe-to-ha
```

Keep your `.env` and `data/` in `/opt/recipe-to-ha`; git ignores both. After that,
every update is:

```bash
/opt/recipe-to-ha/update.sh
```

## Security

The page has no login, so keep it on your LAN or Tailscale. Don't port-forward it.
The token stays in `.env` on your server and is only sent to your HA.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Uses saved sample pages and a stand-in Home Assistant, so it needs no network.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `HA_URL` | (required) | e.g. `http://homeassistant.local:8123` |
| `HA_TOKEN` | (required) | long-lived access token |
| `HA_TODO_ENTITY` | `todo.shopping_list` | list to add to |
| `INCLUDE_QTY` | `1` | `0` adds names only |
| `PORT` | `8099` | |
| `DATA_DIR` | `./data` | where `pantry.json` (your staples) lives |

Edit `data/pantry.json` by hand to remove a staple.

## Ideas for later

- iOS Shortcut / Android share target: share a RecipeTin Eats page from the
  browser straight into the review screen (`/search?q=<url>`).
- Other recipe sites: most use the same recipe card plugin or schema.org data.
