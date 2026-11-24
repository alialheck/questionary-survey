# Deploying to Northflank (free) with MongoDB and OpenRouter

This guide puts the Livelihood Survey Toolkit online for free:

- **Northflank Sandbox** runs the app: one container with the FastAPI
  backend, which also serves the pages.
- **A MongoDB addon on Northflank** keeps the data.
- **A free OpenRouter model** does the AI work.

Nothing here costs money if you follow it as written. Read **Before you start**
first. Two facts there change what you might expect.

---

## Before you start

### What the app keeps, and where

| What | Locally (your PC) | In the cloud |
|---|---|---|
| Accounts, access requests, sign-ins, password resets | `backend/data/auth/users.sqlite3` | MongoDB collections `users`, `sessions`, `password_resets`, `counters` |
| Scoring page: saved Excel + typed scores (the starting set, plus each user's own changes) | `backend/data/scoring_reference/` | MongoDB collection `scoring` |
| Question bank | Bundled Excel + a cache rebuilt on start | Same (inside the image) |
| Uploaded files (Immediate Generating, Scoring responses) | Never saved | Never saved |

- **Before this change the app did not use MongoDB at all.** MongoDB is now
  used only when `MONGODB_URI` is set. Without it, everything stays in SQLite
  and files exactly as before.
- **The cloud container's disk is wiped on every redeploy.** That is why the
  cloud uses MongoDB.

### Gemma 3 is not free on OpenRouter any more

OpenRouter's model list (checked November 2026) shows Gemma 3 4B, 12B and 27B
as **paid only**. The free Gemma models are:

- `google/gemma-4-26b-a4b-it:free` (the default here: fast)
- `google/gemma-4-31b-it:free`

The app only allows models whose id ends in `:free`, and it never tries a
second model. Every request also tells OpenRouter the maximum price is 0. If
you ever set a paid model, the app refuses to call it.

The app uses this same free Gemma 4 model when you run it on your own PC too,
so the same OpenRouter key goes in your local `backend/.env`. A local Ollama
model is still possible with `AI_PROVIDER=ollama`, but it isn't needed.

### Free limits you will live with

- **Northflank Sandbox:** 2 services, 2 jobs and 1 database, up to about $20 a
  month of resources, no card needed. This app uses 1 service and 1 database.
  Pick the smallest resource plans.
- **OpenRouter free models:** about 20 requests a minute and 50 requests a day
  per account (1,000 a day only after buying $10 of credit; this guide does not
  do that).
  - The app stops itself at **15 a minute and 45 a day**, so people see a clear
    "try again later" message instead of errors.
  - Translating a typical form takes 1 to 3 requests, and "Separate forms with
    AI" takes 1.
  - The counts are kept in memory and reset when the app restarts.

### What you need

- **A GitHub (or GitLab/Bitbucket) account**, for a **private** repository.
- **A Northflank account:** <https://app.northflank.com/signup>
- **An OpenRouter account:** <https://openrouter.ai>
- **For copying your existing data (step 7):**
  - Python with `pip install -r backend/requirements.txt`
  - Node.js, for the Northflank CLI (`npm i -g @northflank/cli`)

---

## Step 1 - Put the code in a private Git repository

The project folder is not a Git repository yet.

1. Open a terminal in the project folder (the one with `Dockerfile`).
2. Check that nothing secret or personal will be committed. `.gitignore`
   already leaves out:
   - `backend/.env`, which holds your Kobo token
   - `backend/data/auth/`: accounts, password hashes, sign-ins
   - `backend/data/scoring_reference/`: saved scores
   - the SQLite caches and Excel temporary files
3. Run:
   ```
   git init
   git add .
   git status
   ```
   Read the `git status` list. **None** of these may appear:
   - `.env`
   - `users.sqlite3`
   - anything under `backend/data/auth/` or `backend/data/scoring_reference/`

   If one does, stop and fix `.gitignore` before committing.
4. Commit and push to a new **private** repository:
   ```
   git commit -m "Prepare for Northflank deployment"
   git branch -M main
   git remote add origin https://github.com/<you>/<repo>.git
   git push -u origin main
   ```

**Keep the repository private.** The code holds the *development* admin
password hash (only used locally, never in production), and the bundled Excel
files are the organisation's question bank.

---

## Step 2 - Create the OpenRouter key (free only)

1. Sign in at <https://openrouter.ai>, then open **Settings → Keys →
   Create key**. Name it `amel-northflank`.
2. Set the key's **credit limit to 0** (`$0`). Even if a setting were wrong,
   this key could then never spend money.
3. **Do not add credits.** Free models work without any.
4. **Privacy:** open **Settings → Privacy**.
   - Some free providers log or train on prompts, and free models may only be
     available if you allow that.
   - What the app sends is the **question text and section titles** of the
     forms you translate or separate. It never sends respondents' answers,
     names or uploaded response files.
   - Decide whether that's acceptable for your forms before enabling it.
5. Copy the key (it starts with `sk-or-`). You'll paste it into Northflank in
   step 5. **Don't** put it in any file in the repository.

---

## Step 3 - Create the Northflank project

1. Sign in to Northflank and choose the free **Sandbox** plan (no card).
2. Click **Create new → Project**.
   - Name: `amel-survey`
   - Region: the closest to your users (for Lebanon, a European region)
   - Use **Northflank's cloud**, not "bring your own cloud".

---

## Step 4 - Create the MongoDB database (addon)

In the project, click **Create new → Addon → MongoDB**:

| Setting | Value |
|---|---|
| Name | `amel-mongo` |
| Version | the default (latest) |
| TLS | **On** |
| Publicly accessible | **Off**. Step 7 shows how to reach it privately. |
| Database name (advanced) | `amel_survey`. It can't be changed later. |
| Resources | the smallest Sandbox option, with the smallest storage |

Create it and wait until it shows as running. This takes a few minutes.

---

## Step 5 - Secrets and settings (a secret group)

Secrets go only into Northflank, never into Git.

1. In the project, click **Create new → Secret group**, name it `amel-runtime`,
   and choose type **Runtime**.
2. **Link the database.**
   - Under linked addons, add `amel-mongo`.
   - Pick its full connection string, **`mongoSrv`** (the normal one, not the
     `…_ADMIN` one).
   - Give it the alias **`MONGODB_URI`**.
3. **Add these variables.** Mark the secret ones as secret.

   | Key | Value | Secret? |
   |---|---|---|
   | `APP_ENV` | `production` | |
   | `MONGODB_DB` | `amel_survey` (the database name from step 4) | |
   | `AI_PROVIDER` | `openrouter` | |
   | `OPENROUTER_API_KEY` | the key from step 2 | **yes** |
   | `OPENROUTER_MODEL` | `google/gemma-4-26b-a4b-it:free` | |
   | `ADMIN_USERNAME` | `ali al heck` | |
   | `ADMIN_PASSWORD` | the admin password (at least 8 characters). Only used on the first start, to create the admin; remove it afterwards. | **yes** |
   | `KOBO_LINK_KEY` | a long random secret that encrypts the KoboToolbox keys people save: `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Keep it: if it changes, everyone links their account again. | **yes** |
   | `KOBO_SERVER` | `https://eu.kobotoolbox.org` | |
   | `COOKIE_SECURE` | `true` | |
   | `APP_PUBLIC_URL` | fill in after step 6, e.g. `https://app--amel-survey--xxxx.code.run` | |

   - **Admin password without the plain text:** instead of `ADMIN_PASSWORD`,
     you can run `python -m scripts.hash_password` in `backend/` and store the
     printed Argon2id hash (`$argon2id$...`) as `ADMIN_PASSWORD_HASH`.
   - **These must be runtime variables.** A secret group of type *Build* (or
     variables added as *build arguments*) never reaches the running app.
   - **Optional limits:** these have safe defaults. See the
     **Settings reference** at the end of this guide.
4. Under **Restrict to specific services**, choose the service you create in
   step 6, or come back and do this after creating it.

---

## Step 6 - Create the service (build + run)

Click **Create new → Service → Combined service** (it builds from Git and runs
the result):

| Setting | Value |
|---|---|
| Name | `app` |
| Repository | your private repo from step 1. Connect your Git account if asked. |
| Branch | `main` |
| Build type | **Dockerfile** |
| Dockerfile location | `/Dockerfile` |
| Build context | `/` |
| Resources | the smallest Sandbox plan, **1 instance**. The AI counters are per process, so don't scale to more than 1. |
| Ports | `8000`, protocol **HTTP**, **Publicly expose** on. Northflank gives the HTTPS address. |
| Environment | inherits `amel-runtime` (step 5) |

**Health checks** (in the service's Health checks section):

| Type | Protocol | Port | Path | Initial delay | Interval | Timeout | Failure threshold |
|---|---|---|---|---|---|---|---|
| Liveness | HTTP | 8000 | `/health` | 30 s | 30 s | 5 s | 3 |
| Readiness | HTTP | 8000 | `/health/ready` | 20 s | 15 s | 5 s | 3 |

- `/health` only says the app answers.
- `/health/ready` also checks that MongoDB is reachable. It never shows a
  password or key.

**Creating the service starts the first build and deploy.** If you want your
existing data in place before anyone signs in, do step 7 first and create the
service afterwards.

---

## Step 7 - Copy your existing data into MongoDB

This copies your local accounts (with their current passwords), pending
requests, sign-ins, password resets, and the Scoring page's saved Excel and
typed scores. It **never deletes anything**, locally or in MongoDB, and running
it twice changes nothing the second time.

- **Do this before the service's first start** (step 6). Your current admin
  password then carries over.
- **If the app has already started**, it has created its own admin from
  `ADMIN_USERNAME` / `ADMIN_PASSWORD`. The copy keeps that one and copies
  everyone else.

1. **Back up first.** Copy these two folders somewhere safe:
   - `backend/data/auth`
   - `backend/data/scoring_reference`
2. **Reach the database from your PC privately** with the Northflank CLI:
   ```
   npm i -g @northflank/cli
   northflank login
   northflank forward addon --projectId amel-survey --addonId amel-mongo
   ```
   - `northflank login` asks for an API token. Create one under **Account
     settings → API → Tokens**.
   - Use the project and addon **ids** Northflank shows. They're usually the
     names in lowercase; run `northflank forward addon` with no options to pick
     them from a list.
   - Keep the `forward` terminal open while you migrate.
   - On Windows, run that terminal as Administrator. With admin rights the CLI
     can map the addon's own host name to your PC.
3. **Get the connection string.**
   - Open the addon's **Connection details** and copy `mongoSrv` (the normal
     one, not `_ADMIN`).
   - If the forward could not map the host name (no admin rights), replace the
     host and port in the string with the address the CLI printed, and add
     `&tlsAllowInvalidHostnames=true` to the end.
4. **Dry run.** In a new terminal in `backend/`, set the connection string for
   this terminal only:
   ```
   # PowerShell
   $env:MONGODB_URI = "<the connection string>"
   $env:MONGODB_DB = "amel_survey"
   python -m scripts.migrate_to_mongo --dry-run
   ```
   It lists what it would copy and writes nothing.
5. **Copy:**
   ```
   python -m scripts.migrate_to_mongo
   ```
   Typical output:
   ```
   Database: amel_survey
     users: 3 copied, 0 already there or not needed
     sessions: 2 copied, ...
     password_resets: 0 copied, ...
     scoring: 2 copied, ...
   ```
   Any line starting with `PROBLEM:` names a record it didn't copy, because
   that username already exists in MongoDB with a different id. Nothing is
   overwritten.
6. **Clean up.** Close this terminal (the connection string lived only in it)
   and stop the `forward` command with Ctrl+C.

**If the CLI won't work for you:** while creating the addon, or in its
settings, temporarily turn on **Publicly accessible** (this needs TLS). Use
the *external* `mongoSrv` from Connection details for steps 4 and 5. Then turn
public access **off** again right after.

---

## Step 8 - Deploy and check

Only when you're ready, create (or redeploy) the service from step 6. Watch the
build and then the runtime logs.

1. **Logs should show** `Uvicorn running on http://0.0.0.0:8000`.
   - `Can't start: There is no admin account yet: set ADMIN_PASSWORD ...`
     means the database has no admin and the app can't see `ADMIN_PASSWORD`
     (step 5) - see Troubleshooting.
   - `Created the admin account 'ali al heck'` means the first start worked.
   - A warning about `MONGODB_URI` means the addon link or alias is wrong.
2. **Open** `https://<your address>/health`. It should show `{"status":"ok"}`.
3. **Open** `https://<your address>/health/ready`. It should show
   `"storage":"mongodb"` and `"ai":{"provider":"openrouter","model":"google/gemma-4-26b-a4b-it:free","configured":true}`.
4. **Open** `https://<your address>/`. You land on the sign-in page. Sign in as
   the admin and check:
   - The profile menu → **Access requests** shows the people you migrated.
   - **Scoring** shows your saved Excel and typed answers.
   - **Immediate Generating**: upload a small file, pick **AR**, and the
     questions get translated.
5. **Copy the address** into `APP_PUBLIC_URL` in the secret group. Northflank
   restarts the service.

### After the first deploy

- **Change the admin password** in the app (profile → Change password).
- **Remove the `ADMIN_PASSWORD` secret.** The admin now exists in MongoDB, so
  the app starts without it, and a restart never overwrites the admin. The
  log reminds you while it's still set.
- **Updating the app:** push to `main` and Northflank rebuilds and redeploys.
  The data in MongoDB stays.

---

## Settings reference

All settings are environment variables. `backend/.env.example` lists them with
comments. A blank value means "use the default".

| Variable | Default | Meaning |
|---|---|---|
| `APP_ENV` | `development` (image: `production`) | `production` turns the API docs off and refuses unsafe cookie/CORS settings. |
| `MONGODB_URI` | empty | **Secret.** MongoDB connection string. Empty means SQLite and files. |
| `MONGODB_DB` | `amel_survey` | Database name |
| `ADMIN_USERNAME` | `admin` | Admin created when there is no admin yet |
| `ADMIN_PASSWORD` / `ADMIN_PASSWORD_HASH` | none | **Secret.** Needed only while the database has no admin (first start); never overwrites an existing admin. There is no default password. |
| `SESSION_DAYS` | `7` | How long a sign-in lasts |
| `COOKIE_SECURE` | `auto` | Sign-in cookie only over HTTPS. Use `true` in the cloud. |
| `CORS_ALLOW_ORIGINS` | empty | Other sites allowed to call the API. Leave empty. |
| `AI_PROVIDER` | `openrouter` | `openrouter` (Gemma 4, free) or `ollama` (a local model, optional) |
| `OLLAMA_URL`, `OLLAMA_MODEL` | `http://localhost:11434`, `gemma3` | Only with `AI_PROVIDER=ollama` |
| `OPENROUTER_API_KEY` | empty | **Secret** |
| `OPENROUTER_MODEL` | `google/gemma-4-26b-a4b-it:free` | Must end in `:free` |
| `OPENROUTER_FALLBACK_MODELS` | `google/gemma-4-31b-it:free,nvidia/nemotron-3.5-super-vl:free,baidu/ernie-5.5-flash-preview:free` | Free models asked in order when the main one is busy upstream or withdrawn. Each must end in `:free`; empty = main model only |
| `APP_PUBLIC_URL` | empty | Sent to OpenRouter as the referring site |
| `AI_TIMEOUT_SECONDS` | 90 (OpenRouter) / 300 (Ollama) | Wait for an AI answer |
| `AI_MAX_REQUESTS_PER_MINUTE` | 15 (OpenRouter) / 0 = no limit | The app's own AI budget |
| `AI_MAX_REQUESTS_PER_DAY` | 45 (OpenRouter) / 0 | Same, per day |
| `AI_USER_REQUESTS_PER_MINUTE` | 6 | AI actions one person can start per minute |
| `AI_TRANSLATE_BATCH` | 30 (OpenRouter) / 10 | Questions per translation request |
| `MAX_UPLOAD_MB` | 15 | Biggest upload accepted |
| `MAX_UPLOAD_FILES` | 10 | Most files in one upload |
| `KOBO_SERVER` | `https://eu.kobotoolbox.org` | KoboToolbox server |
| `KOBO_LINK_KEY` | empty | **Secret.** Encrypts the KoboToolbox API keys people save (at least 32 characters). Required in the cloud to link accounts and submit forms. |
| `KOBO_TOKEN` | empty | **Secret, optional.** Only for scripts; the website submits with each person's own key |

## Security notes

- **Secrets:**
  - Only the Northflank secret group holds secrets.
  - `.env` files are kept out of Git (`.gitignore`) and out of the image
    (`.dockerignore`).
  - `/health/ready` never shows a secret, and error messages never include the
    connection string or keys.
- **Passwords:**
  - Passwords are stored as salted PBKDF2 hashes, and sign-in cookies as
    SHA-256 hashes, in SQLite and MongoDB alike.
  - The cookie is HttpOnly, SameSite=Lax, and HTTPS-only in the cloud.
- **Sign-in protection:**
  - 8 wrong passwords in 15 minutes lock that address **and** that username
    for 15 minutes. Behind a proxy, addresses can be faked; usernames can't.
- **Who can reach what:**
  - Every page and API needs a signed-in, approved account, except the
    sign-in page, health checks and sign-in calls.
  - No other website can call the API (no CORS).
  - API docs are off in production.
  - The app sends security headers: `nosniff`, `DENY` framing,
    `Referrer-Policy`, and HSTS on HTTPS.
- **Input checks:**
  - Uploads are limited in size and number.
  - Translation requests are limited in length and count.
  - AI calls have timeouts and per-person and overall limits.
- **The AI and your data:** only question text and section titles are sent to
  OpenRouter, never respondents' answers or uploaded response files. See
  step 2 about free providers' logging.

## Running locally

```
cd backend
copy .env.example .env      # then fill in OPENROUTER_API_KEY, KOBO_TOKEN
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

- **Locally:** with `MONGODB_URI` empty, the app keeps its data in SQLite and
  files as before. The AI is Gemma 4 on OpenRouter, so put your
  `OPENROUTER_API_KEY` in `backend/.env` (never commit it).
- **The container on your PC:** `docker compose up --build` runs it with
  local storage and Gemma 4 on OpenRouter.

**Tests:**
```
cd backend
pip install -r requirements.txt -r requirements-dev.txt
python -m unittest discover -s tests -t .
```

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Build fails on `pip install` | Network hiccup. Redeploy, or check the build log for the failing package. |
| `Can't start: There is no admin account yet: set ADMIN_PASSWORD...` | The app can't see `ADMIN_PASSWORD`. Check: (1) the key is spelled exactly `ADMIN_PASSWORD` and the value isn't empty; (2) it's a **runtime** variable (secret group type *Runtime*, not *Build*); (3) the secret group is linked to **this service** under *Restrict to specific services* (or not restricted). Redeploy after fixing. |
| `Can't start: ADMIN_PASSWORD needs at least 8 characters` | Use a longer password. |
| `Request blocked: it didn't come from this site's pages` | A change was sent from another site (CSRF protection). If you use a custom domain, set `APP_PUBLIC_URL` to it. |
| `/health/ready` gives 503 with `ServerSelectionTimeoutError` | The app can't reach MongoDB. Check the addon is running, and that `MONGODB_URI` is linked to the **service** and is the `mongoSrv` value. |
| Sign-in works but you're signed out on every page | The cookie is HTTPS-only but the page is HTTP. Use the `https://` address. |
| "Today's free AI requests are used up" | The daily free quota is spent. It resets within 24 hours. Translation keeps whatever it finished. |
| "The free AI servers (...) are busy for everyone" | The free pools of the model and every fallback are full (Google's Gemma 4 pool often is). Wait a minute, or add another `:free` model to `OPENROUTER_FALLBACK_MODELS`. |
| "OpenRouter has no free model ..." | That `:free` model was withdrawn. Pick another `:free` model on openrouter.ai and update `OPENROUTER_MODEL`. |
| "OpenRouter asked for credits" | Usually the privacy setting (step 2) blocks free providers, or the account balance is negative. Nothing is charged. |
| Migration says `PROBLEM: user ... clashes` | That username already exists in MongoDB with another id. Nothing was overwritten. Decide which one to keep before doing anything by hand. |

## Rolling back

- **The app:** in Northflank, redeploy an earlier build from the service's
  build list.
- **The data:** the migration never deleted anything locally, so your
  `backend/data` folders are still the original. Your backup from step 7 is a
  second copy.
- **Going back to local-only:** remove `MONGODB_URI`. The app falls back to
  SQLite and files, but anything created in the cloud stays only in MongoDB.
