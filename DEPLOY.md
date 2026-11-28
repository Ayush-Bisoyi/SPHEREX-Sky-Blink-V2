# Deploying Sky Blink online (one public link)

Plan: **your code on GitHub (or GitLab) → Render builds the `Dockerfile` → one public HTTPS link** that serves the pages and the API together.

**Checked in a test environment:** the server starts as a real process with the `PORT` setting a host provides, `/health`, the pages and the API answer, the container health-check command returns 200, and the automated tests pass.
**Not checked there:** the Docker image build itself and the Render deploy (they need your accounts). Read the build log if either step fails.

## 1. Save the demo data (on your computer, while IRSA is working)

```bash
python app.py check      # which services can you reach?
python app.py            # saves the five presets into the cache/ folder
```

Commit the `cache/` folder. It lets the five presets work even when IRSA is down. You can deploy without it: everything then loads live from IRSA.

## 2. Put the project on GitHub

Create an empty repository on github.com, then in the project folder:

```bash
git init
git add .
git commit -m "Sky Blink"
git branch -M main
git remote add origin https://github.com/<your-username>/<your-repo>.git
git push -u origin main
```

`.gitignore` already excludes `venv/` and the local database, and keeps `cache/`.

## 3. Create the web service on Render

1. Sign up at https://render.com and connect your GitHub account.
2. Click **New +**, then **Blueprint**, pick your repository, and click **Apply**. Render reads `render.yaml`: a Docker web service on the free plan with `/health` as the health check.
   *(Without the Blueprint: New + → Web Service → your repo → Runtime: Docker → Instance type: Free → Health Check Path: `/health`, and add the two environment variables from `render.yaml`.)*
3. Wait for the first build (several minutes). When it says **Live**, open the address at the top of the service page, which looks like `https://sky-blink-xxxx.onrender.com`.

## 4. Test it

- `https://<your-address>/health` should show `{"ok":true}`.
- Open the Home page, scroll through it, then click a star and wait for the frames.
- `https://<your-address>/api/status` shows the database and the state of each upstream service.

Then share the link.

## 5. Keep it ready for judging

- On the free plan the service **goes to sleep after about 15 minutes without visitors**, and the next visit takes roughly 30 to 60 seconds to wake it. Open the link a few minutes before you present.
- To avoid sleeping, use the paid **Starter** plan, or ping `/health` every 10 to 14 minutes with a free uptime monitor (this uses your free monthly instance hours).
- For instant, IRSA-independent presets, add the environment variable `SKYBLINK_OFFLINE=1` in Render (needs the committed `cache/`).

## What to expect on the free plan

- **512 MB of memory and a shared CPU.** First loads are slower than on your computer. Keep the field of view at 12′ or less; 20 to 30′ fields can run out of memory. (`render.yaml` already limits how many datasets are kept in memory.)
- **The disk is temporary.** Saved views, votes, watches and the search history reset whenever the service restarts or redeploys. For durable data, create a Postgres database and set `DATABASE_URL` (the test suite passes on PostgreSQL 16).
- **Plans change.** These limits come from Render's documentation and community guides; confirm them on Render's pricing page.
- **It is public.** Anyone with the link can use it. Heavy endpoints are limited to 40 requests a minute per visitor.
- **HTTPS is automatic.** Fonts and the Aladin map still load from the internet.

## Durable data: connect a Postgres database

Reports, proof images, saved views, votes and watches live in the database. On Render's free plan the built-in SQLite file is wiped on every restart, so for a site people will use, create a free Postgres database (Neon, Supabase, or Render's own), copy its connection string, and add it in Render under **Environment** as `DATABASE_URL` (for example `postgresql://user:password@host/dbname`). The tables are created automatically on the first start. Redeploy and the data survives restarts. Optionally set `SKYBLINK_ADMIN_TOKEN` (any long random text) to be able to remove abusive reports.

## Updating

Push to `main`. Render redeploys automatically.

## Other hosts

- **Google Cloud Run:** `gcloud run deploy sky-blink --source . --allow-unauthenticated` (needs a billing account).
- **Railway or Fly.io:** both deploy from the `Dockerfile`.
- **Any server with Docker:** `docker build -t skyblink .` then `docker run -p 80:8000 -v skyblink-data:/data skyblink`.
- **Vercel (optional):** it can serve only the static pages. Put your Render address into `vercel.json` in place of `YOUR-BACKEND-HOST` and deploy the repository root. The GitLab pipeline has this as a manual step.

## GitLab instead of GitHub

Render also connects to GitLab. `.gitlab-ci.yml` runs lint and tests on every push and builds the container image; the Vercel step is manual and optional.

## If something goes wrong

| Symptom | Likely cause and fix |
|---|---|
| Build fails | Read the build log on Render. Check that `Dockerfile`, `requirements.txt` and `requirements-pg.txt` are in the repository root |
| Deploy never becomes Live | The health check needs `/health` to answer. The app listens on the port Render provides, so check the logs for a crash on startup |
| Restarts while loading a big field | Out of memory: use a smaller field, or upgrade the plan |
| First visit hangs for a minute | The free service was asleep |
| "IRSA did not respond" | IRSA is temporarily down. Presets use the saved copies if `cache/` was committed |
