# WhatsApp AI Receptionist (self-hosted)

One small service that runs the WhatsApp assistant for many businesses (clinics, restaurants,
hotels). No WATI / respond.io / n8n: WhatsApp Cloud API directly from Meta, your own server,
your own database. You pay only Meta's per-message fees and the AI API usage.

```
Customer WhatsApp ──► Meta Cloud API ──► https://wa.fitconsultglobal.com/webhook ──► this service
                                                                         ├─ emergency check (no AI)
                                                                         ├─ AI (Claude / OpenAI-compatible) + tools
                                                                         │    get_free_slots / create_booking /
                                                                         │    list_my_bookings / cancel_booking /
                                                                         │    alert_staff
                                                                         ├─ Postgres (bookings, chats)
                                                                         └─ alerts + reminders back via WhatsApp
```

## What it does

- Answers questions from the business's own info only (tenant YAML). Refuses off-topic chat
  (this keeps you inside Meta's rules against general-purpose chatbots).
- Books, lists and cancels appointments. **Free times come from code, not from the AI**:
  opening hours, slot length, capacity per slot, closed dates, max days ahead.
- Clinics: strict "no medical advice" rules in the prompt, plus **emergency keywords** that
  send a fixed reply (112) and alert staff instantly - the AI never sees those messages.
- **The bot runs every chat itself - nobody has to be waiting.** When something needs a person
  (complaint, insurance question, "I want to talk to someone"), the bot sends staff an **FYI alert**,
  tells the customer the team will contact them, and **keeps chatting** (bookings, other questions).
  If the AI API has a hiccup it retries once; it never switches itself off.
- Staff *can* jump in if they want, and the bot steps aside only while they type:
  1. **WhatsApp Business app (coexistence)** - staff answer in the app; the bot sees it
     (`smb_message_echoes`) and stays quiet in that chat.
  2. **Commands from their own phone** to the business number:
     `/r 233241112222 Hello, this is reception` · `/bot 233241112222` · `/today`

  After `STAFF_TAKEOVER_MINUTES` (default 30) without staff messages the bot resumes by itself.
  Set it to `0` if the bot should never pause at all.
- Reminders before appointments (free text inside the 24h window, otherwise an approved template).
- Voice notes/photos get a polite "please type" reply.
- Privacy policy at `/privacy` (needed to publish the Meta app), built from the live config;
  chats and past bookings are deleted automatically after `RETENTION_DAYS` (default 365).
- Admin: `GET /admin/<tenant>/bookings.csv` and `GET /admin/<tenant>/stats` (for the monthly client report).
- One business = one YAML file in `tenants/`. Add a client without touching code.

## 1. Try it locally first (no Meta account needed)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt pytest
python -m pytest -q                      # 30 tests

export LLM_API_KEY=sk-...                # Anthropic key (or LLM_PROVIDER=openai + key)
python scripts/chat.py st-marys          # chat with the demo clinic in your terminal
python scripts/chat.py st-marys --as 233200000000   # be the staff member: /today, /r, /bot
```

Use this to tune the YAML (FAQ, prices, tone) before anything goes on WhatsApp.

## 2. Server (Hetzner) - same setup as selbst-dashboard

How it works: every push to `main` → GitHub Actions runs the tests (SQLite + Postgres) → builds the
Docker image → pushes it to `ghcr.io/aaronier/wa-receptionist` (`latest` + `sha-<short>`).
The server only pulls the image. The repo checkout in `/opt/wa-receptionist` provides
`docker-compose.yml`, the deploy scripts and the tenant YAML files; secrets live in `.env`.

| | |
|---|---|
| App | `127.0.0.1:3020` (localhost only), Nginx proxies HTTPS |
| Domain | `wa.fitconsultglobal.com` (A record at Hostinger → Hetzner IP) |
| Database | Postgres 17, internal Docker network, no published port |
| Backups | `/var/backups/wa-receptionist` (7 daily / 4 weekly), cron 03:37 |

### First install

```bash
# DNS first: Hostinger → fitconsultglobal.com → A record  wa  →  <Hetzner IP>

ssh root@<hetzner>
cd /opt && git clone git@github.com:Aaronier/wa-receptionist.git   # same deploy key/SSH setup as selbst-dashboard
cd /opt/wa-receptionist
ss -tlnp | grep 3020 || echo "port 3020 free"

cp .env.example .env && chmod 600 .env
nano .env        # POSTGRES_PASSWORD, WA_VERIFY_TOKEN, ADMIN_KEY: openssl rand -hex 24
                 # WA_APP_SECRET, WA_TOKEN_ST_MARYS, LLM_API_KEY: from Meta / Anthropic

# GHCR login is already there from selbst-dashboard (private image). If not:
#   echo <PAT with read:packages> | docker login ghcr.io -u Aaronier --password-stdin
docker compose pull && docker compose up -d
curl -s http://127.0.0.1:3020/health      # {"ok":true,"tenants":1}

# Nginx + HTTPS
cp deploy/nginx/wa.fitconsultglobal.com /etc/nginx/sites-available/
ln -s /etc/nginx/sites-available/wa.fitconsultglobal.com /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx
certbot --nginx -d wa.fitconsultglobal.com
curl -s https://wa.fitconsultglobal.com/health

# Backups
cp deploy/wa-backup.cron /etc/cron.d/wa-backup
./deploy/backup.sh && ./deploy/restore-test.sh
```

### Updates

```bash
/opt/wa-receptionist/deploy/update.sh    # git pull → backup → image pull → restart → health check
```
Rollback: set `APP_TAG=sha-<short>` in `.env` and run it again.

**Meta app must be published (Live)**: in Development mode Meta only sends dashboard test
webhooks, real incoming messages never arrive.
Changed only a tenant YAML (pushed to GitHub)? `update.sh` pulls it and restarts the app too.

Changed `.env`? Restart with `docker compose up -d --force-recreate app` (a plain `up -d`
may keep the old container with the old values).

Logs: `docker compose logs -f app`

## 3. Meta / WhatsApp setup

1. **developers.facebook.com** → My Apps → Create app → type *Business* → add the **WhatsApp** product.
2. **App secret**: App settings → Basic → copy into `WA_APP_SECRET`.
3. **Webhook**: WhatsApp → Configuration →
   - Callback URL: `https://wa.fitconsultglobal.com/webhook`
   - Verify token: the value of `WA_VERIFY_TOKEN`
   - Subscribe to the field **messages** (and **smb_message_echoes** if you use coexistence).
4. **Demo (free, today):** WhatsApp → API Setup gives you a **test number**. Copy its
   *Phone number ID* into `tenants/st-marys-clinic.yaml`, add your own phone (and the client's) as
   allowed recipients (max 5), and put the temporary token into `WA_TOKEN_ST_MARYS`.
   The temporary token expires after ~24h - fine for recording the demo.
5. **Real clients:**
   - Business Settings → System users → create one (Admin) → generate a **permanent token** with
     `whatsapp_business_messaging` and `whatsapp_business_management` → `.env`.
   - Add the business's own phone number (or onboard their existing WhatsApp Business app number
     with **coexistence** via Embedded Signup - that needs you set up as a Meta *Tech Provider*;
     worth doing once you have 2-3 paying clients).
   - Complete **Business verification** and switch the app to **Live** (needs a privacy-policy URL).
6. **Templates** (WhatsApp Manager → Message templates, category *Utility*), then enable them in the YAML:
   - `staff_alert` - body: `New alert: {{1}}`
   - `appointment_reminder` - body: `Hello {{1}}, this is a reminder of your {{2}} on {{3}}. Reply here if you need to cancel.`

   Without `staff_alert`, alerts only reach staff who messaged the business number in the last 24h.
   Simple trick for the pilot: staff send "hi" to the business number each morning.

## 4. Adding a new client

1. `cp tenants/st-marys-clinic.yaml tenants/<client>.yaml` and edit: `id`, `name`,
   `business_type`, `phone_number_id`, `token_env`, staff numbers, hours, services, prices, FAQ.
   Restaurants/hotels: `business_type: restaurant|hotel`, `emergency.enabled: false`,
   services such as `table` (capacity = tables per slot) or `room-viewing`.
2. Commit + push. On the server add the token to `.env` under the `token_env` name.
3. `deploy/update.sh` → test with `scripts/chat.py <client>` and on WhatsApp.

## 5. Costs you still pay

- **Meta**: per delivered message, by category and the customer's country. Since 1 Oct 2026,
  service replies are billed too, after 1,000 free service messages per number per month.
  Check the current rate card for Ghana and put it into your monthly price.
- **AI**: a cheap model (e.g. Claude Haiku) costs a fraction of a cent per reply at this message length.
- **Server**: one small Hetzner VM can carry many tenants.

## 6. Before a real clinic goes live

- The clinic (data controller) must be registered with Ghana's Data Protection Commission; check
  whether you/your client need to register as a processor. Health data is sensitive data under Act 843.
- Patient data is stored on your server (in the EU if Hetzner Germany/Finland) - get local advice
  on cross-border transfer and put it in your contract with the clinic.
- Replace every DEMO price and FAQ line. Test the emergency keywords with the clinic staff and add
  their own words (including Twi phrases they actually hear).
- Monthly: export `/admin/<tenant>/stats` for the client report.

## Project layout

```
app/
  main.py        webhook, admin endpoints, app factory
  agent.py       receptionist logic, prompt, tools, staff commands
  bookings.py    slots, booking, cancelling (all date logic)
  llm.py         Anthropic + OpenAI-compatible adapters (tool loop)
  whatsapp.py    webhook parsing, signature check, sending
  reminders.py   reminder job
  tenants.py     YAML config model
  db.py          tables (Postgres / SQLite)
tenants/         one YAML per business
scripts/chat.py  terminal simulator
tests/           pytest suite (fake LLM + fake WhatsApp)
deploy/          nginx site, update/backup/restore scripts, cron
.github/         CI: tests + image build to GHCR
```

Runs as **one** uvicorn worker on purpose (booking lock + reminder thread). That is plenty for
dozens of small businesses.
