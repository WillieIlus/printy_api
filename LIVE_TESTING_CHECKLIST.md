# Making printy.ke testable — live API checklist

Target topology (matches the defaults in `config/settings.py` and the frontend
spec in `printy_remake/deploy/digitalocean-app.yaml`):

- Frontend: static site on DigitalOcean App Platform (`printy-ui`), domain
  `printy.ke` / `www.printy.ke`, built from `WillieIlus/printy_remake` `main`
  with `NUXT_PUBLIC_API_BASE=https://api.printy.ke/api` (BUILD_TIME).
- Backend: this repo on a droplet, `https://api.printy.ke`, gunicorn (threaded,
  SSE-safe) behind nginx, PostgreSQL + Redis on the same host.

`printy.ke` ↔ `api.printy.ke` are the same site (shared registrable domain), so
the default `SameSite=Lax` auth cookies are sent on the cross-origin API calls —
no extra cookie config is needed for this topology. Only set
`AUTH_COOKIE_SAMESITE=None` if the frontend is ever hosted on a different domain.

## 1. DNS

At the DNS provider for `printy.ke`:

| Record | Name | Value |
| --- | --- | --- |
| A | `api.printy.ke` | droplet IPv4 |
| (optional) AAAA | `api.printy.ke` | droplet IPv6 |

`printy.ke` / `www.printy.ke` stay pointed at the DO App (managed there).

## 2. Server prep (once)

```bash
ssh root@<droplet>
apt update && apt install -y python3-venv python3-pip postgresql redis-server nginx certbot python3-certbot-nginx

sudo -u postgres psql -c "CREATE USER printy_prod WITH PASSWORD '<db-password>';"
sudo -u postgres psql -c "CREATE DATABASE printy_prod OWNER printy_prod;"

adduser --disabled-password printy
su - printy
mkdir -p ~/apps && cd ~/apps
git clone https://github.com/WillieIlus/printy_api.git printy_api
cd printy_api
python3 -m venv env
env/bin/pip install -r requirements.txt
```

## 3. `.env`

```bash
cd ~/apps/printy_api
cp .env.example .env
chmod 600 .env
```

Fill in (see `docs/env_vars.md` for every key):

- `SECRET_KEY` — `python -c "import secrets; print(secrets.token_urlsafe(64))"`
- `DB_NAME=printy_prod DB_USER=printy_prod DB_PASSWORD=<db-password> DB_HOST=127.0.0.1 DB_PORT=5432`
- `REDIS_URL=redis://127.0.0.1:6379/1`
- `ALLOWED_HOSTS=api.printy.ke` (default template also lists apex hosts — fine)
- `MPESA_ENV=sandbox` + your **sandbox** Daraja key/secret/shortcode/passkey
  (174379 + the public sandbox passkey work for testing), and
  `MPESA_CALLBACK_SECRET=<generate token_urlsafe(48)>`.
- **Testable-now defaults** (swap before real customers):
  - `APP_ENV=local` + `EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend`
    → emails print to `journalctl -u gunicorn` (activation/verification links are
    readable in the log) instead of failing startup with placeholder SMTP.
  - `ACCOUNT_EMAIL_VERIFICATION=optional` → a fresh sign-up can sign in at once.
  - `PHONE_OTP_ENABLED=false` → phone numbers are verified with
    `env/bin/python manage.py verify_profile_phone <email>` (free); flip to
    `true` + `MESSAGE_PROVIDER=africastalking` when SMS spend is approved.
  - `MESSAGE_PROVIDER=stub` until Africa's Talking credentials exist.
- After TLS (step 5) keep `SECURE_SSL_REDIRECT=true` (template default).

## 4. systemd

Install `deploy/systemd/gunicorn.service` as `/etc/systemd/system/gunicorn.service`
(adjust `User=`, `WorkingDirectory=`, `ExecStart=` to the paths above), then:

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now gunicorn
```

## 5. nginx + TLS

Create `/etc/nginx/sites-available/api.printy.ke` from
`deploy/nginx.api.example.conf` (`server_name api.printy.ke`), and add the SSE
location from the `.env.example` comment:

```nginx
location /api/me/events/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_buffering off;
    proxy_read_timeout 3600s;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

```bash
sudo ln -sf /etc/nginx/sites-available/api.printy.ke /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d api.printy.ke
```

## 6. First boot + test data

```bash
su - printy && cd ~/apps/printy_api && source env/bin/activate
python manage.py migrate
python manage.py configure_site
python manage.py collectstatic --noinput
python manage.py check --deploy          # must pass with errors=0
python manage.py create_printy_manager_user       # pin PRINTY_MANAGER_USER_ID in .env
python manage.py create_printy_house_broker_user  # pin PRINTY_HOUSE_BROKER_USER_ID in .env
sudo systemctl restart gunicorn
```

Optional demo data for realistic testing (idempotent script; the same dataset
used for local demos — test accounts listed in `printy_nuxt/docs/local-demo/README.md`,
e.g. buyer `mwangaza@printy.ke` / `PrintyBuyer2026!`):

```bash
cp <printy_remake>/printy_nuxt/docs/local-demo/seed_demo.py .
python manage.py shell -c "exec(open('seed_demo.py').read())"
python manage.py createsuperuser        # for https://api.printy.ke/admin/
```

## 7. Deploy after every change

```bash
./deploy_printy.sh   # symlinked from scripts/deploy.sh — see runbook
```

## 8. Frontend (DigitalOcean App Platform)

Apply/update the `printy-ui` App Spec from
`printy_remake/deploy/digitalocean-app.yaml`: GitHub repo
`WillieIlus/printy_remake`, branch `main`, static site, build
`yarn install --frozen-lockfile && yarn build`, output `.output/public`,
`NUXT_PUBLIC_API_BASE=https://api.printy.ke/api` (BUILD_TIME),
domains `printy.ke` + `www.printy.ke`. DO rebuilds on every push.

> The UI must be built from a commit that includes the CSRF-cookie fix
> (`useApi` now reads `__Secure-printy-csrf`) — otherwise every browser POST
> from printy.ke gets 403. Fixed on the `deploy/printy-ke-live`-era commits of
> printy_remake; verify by signing in from the live site.

## 9. 10-minute smoke test

1. `curl -s https://api.printy.ke/api/public/stats/` → 200 JSON.
2. Open `https://printy.ke` → calculator renders preview without console errors.
3. Sign in as the demo buyer → Job Tickets list loads.
4. Settings → upload avatar (PNG ≤5 MB) → appears; profile PATCH succeeds.
5. Sign in as demo manager → open a pending request → pricing → send to client.
6. `https://api.printy.ke/admin/` → superuser logs in.

## 10. Common failures

- **CORS errors in the browser** → `CORS_ALLOWED_ORIGINS` must include the exact
  frontend origin; the preflight must answer
  `access-control-allow-credentials: true`.
- **403 on every POST** → the frontend is not sending `X-CSRFToken` from the
  `__Secure-printy-csrf` cookie (stale UI build) — redeploy the frontend.
- **Cookies never set** → anything other than HTTPS on either host; check
  `SECURE_SSL_REDIRECT`, certbot renewal, and that `AUTH_COOKIE_SECURE=true`.
- **429s during testing** → shared throttles now live in Redis; raise the
  `THROTTLE_RATE_*` envs temporarily rather than disabling Redis.
- **M-Pesa callback 403** → `MPESA_CALLBACK_SECRET` missing from the registered
  URL, or source IP not in `MPESA_CALLBACK_ALLOWED_IPS` (see
  `docs/DARAJA_PRODUCTION_CHECKLIST.md`).
- **Emails "not arriving"** → you are on the console backend (see log); switch
  `EMAIL_BACKEND` + set `APP_ENV=production` when SMTP is ready.