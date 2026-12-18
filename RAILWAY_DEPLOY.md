# Deploying Rusti AI Calling Platform to Railway (24/7 Cloud Mode)

This guide deploys the independent **Backend**, **Frontend Dashboard**, and **PostgreSQL** services to Railway and connects them to your **existing Railway `rustiapp` marketplace** deployment.

---

## 1. Push Code & Create Services in Railway Project
1. Push `rusti-ai-calling` to a private GitHub repository (`.gitignore` excludes `.env`, `.env.local`, `.venv/`, `node_modules/`, `logs/`, and `*.db`).
2. Add a **PostgreSQL** database plugin to your Railway project (`${{Postgres.DATABASE_URL}}`).
3. Add **Backend Service** from that repo with **Root Directory** set to `backend` (uses `backend/Dockerfile` and `backend/railway.json`).
4. Add **Frontend Service** from the same repo with **Root Directory** set to `frontend` (uses `frontend/Dockerfile` and `frontend/railway.json`).
5. Generate public Railway domains for both Backend (`https://<calling-backend>.up.railway.app`) and Frontend (`https://<calling-dashboard>.up.railway.app`).

---

## 2. Backend Environment Variables (Railway)
Set these on the **Backend** service (never expose secrets to frontend):

- `APP_ENV=production`
- `DEBUG=false`
- `DATABASE_URL=${{Postgres.DATABASE_URL}}`
- `CORS_ORIGINS=https://<calling-dashboard>.up.railway.app`
- `SARVAM_API_KEY=<your-sarvam-key>`
- `LLM_PROVIDER=sarvam`
- `LLM_MODEL=sarvam-105b`
- `ADMIN_DASHBOARD_API_KEY=<your-35+-char-admin-key>`
- `TELER_PUBLIC_BASE_URL=https://<calling-backend>.up.railway.app`
- `FREJUN_API_KEY=<your-frejun-api-key>`
- `TELER_APP_ID=va_6A7EN0RM2N9VDVZVP18X2CSRV5`
- `TELER_FROM_NUMBER=<your-frejun-number-in-E164>`
- `TELER_WEBHOOK_SECRET=<your-frejun-webhook-secret>`
- `TELER_FLOW_TOKEN=<32+-char-static-token>`
- `TELER_OUTBOUND_FLOW_SECRET=<32+-char-hmac-secret>`
- `TELER_SANDBOX_ONLY=true` *(keep `true` for verified-number testing; set `false` only once your live FreJun production number is approved)*
- `TELER_SANDBOX_VERIFIED_TO_NUMBER=<verified-E164-number>`
- `RUSTI_MARKETPLACE_BASE_URL=https://<your-existing-rustiapp>.up.railway.app`
- `RUSTI_ASSISTANT_API_KEY=<matching-key-from-rustiapp-railway>`
- `CALLING_EVENT_API_KEY=<shared-event-api-key>`
- `CALLING_EVENT_HMAC_SECRET=<shared-event-hmac-secret>`
- `AUTO_CALL_ENABLED=true` *(when ready for automatic calls from app activity)*
- `SCHEDULER_ENABLED=true`

---

## 3. Frontend Environment Variables (Railway)
Set these on the **Frontend** service:

- `NEXT_PUBLIC_API_BASE_URL=https://<calling-backend>.up.railway.app`
- `API_BASE_URL=https://<calling-backend>.up.railway.app`
- *(Optional)* `ADMIN_DASHBOARD_API_KEY=<same-admin-key>` — or leave unset in frontend env and enter the key on the `/dashboard` sign-in screen.

---

## 4. Update FreJun Teler Voice App URLs
In **FreJun Console** (`va_6A7EN0RM2N9VDVZVP18X2CSRV5`):
- **Incoming Call URL:** `https://<calling-backend>.up.railway.app/api/telephony/teler/flow?flow_token=<TELER_FLOW_TOKEN>`
- **Call Status URL:** `https://<calling-backend>.up.railway.app/api/telephony/teler/status`

---

## 5. Wire Your Existing Railway `rustiapp` Service
On your **existing Railway `rustiapp`** service:
1. Ensure `/api/internal/assistant/*` is deployed with matching `RUSTI_ASSISTANT_API_KEY`.
2. Configure its event emitter to `POST https://<calling-backend>.up.railway.app/api/events` signed with `CALLING_EVENT_API_KEY` + `CALLING_EVENT_HMAC_SECRET` (`sha256=<HMAC(secret, ts + "." + rawBody)>`) whenever a consented user registers, searches, or interacts.
3. No APK rebuild is required — existing installed phones already talk to your Railway `rustiapp` backend.
