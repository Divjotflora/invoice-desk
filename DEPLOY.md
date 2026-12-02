# Deploying to Render (free, about 15 minutes, once)

Render's free web service runs the Dockerfile as-is and needs no card. Free services sleep after
15 minutes without visits and take about a minute to wake (see "Before the demo" below).

## 1. Put the code on GitHub
1. Go to https://github.com/new and create a repository named `invoice-desk`. Make it **Public** and
   don't add a README.
2. On the empty repo page, click **uploading an existing file**.
3. Unzip `invoice-desk.zip`. Open the `invoice-desk` folder and drag **everything inside it** onto the
   page: `backend/`, `frontend/`, `scripts/`, `Dockerfile`, `requirements.txt`, the `.md` files,
   `.dockerignore` and `.gitignore`. On a Mac, press Cmd+Shift+. in Finder to show the hidden dot-files.
4. Click **Commit changes**. Check that `Dockerfile` sits at the top level of the repo, not inside a folder.

(Or with git: `git init && git add . && git commit -m "Invoice Desk" && git remote add origin https://github.com/<you>/invoice-desk.git && git push -u origin main`.)

## 2. Create the Render service
1. Sign up at https://render.com with **GitHub** (no card needed).
2. Click **New → Web Service**, then pick the `invoice-desk` repo (grant Render access to it if asked).
3. Settings:
   - **Language / Runtime:** Docker (detected from the Dockerfile)
   - **Region:** Singapore (closest to India)
   - **Instance type:** **Free**
4. Under **Environment Variables**, add `GEMINI_API_KEY` = your key.
5. Click **Deploy Web Service**. The first build takes ~5–8 minutes. When the log shows
   `Uvicorn running on http://0.0.0.0:...` and the status turns **Live**, your URL is
   `https://invoice-desk-xxxx.onrender.com`.

## 3. Check it
- The top-right pill says **Gemini extraction**. Click it, then **Test connection** → *Connected — gemini-…*
- Run the happy path. "Extract invoice fields" should say **Gemini (…)**.

## Before the demo / while they're reviewing
- **Cold start:** after 15 idle minutes the first visit shows Render's loading page for ~1 minute.
  Open the link a couple of minutes before the interview. In the submission email, mention that the
  first load may take up to a minute.
- **Optional, during review week:** keep it warm with a free uptime pinger (e.g. cron-job.org or
  UptimeRobot) hitting `https://<your-app>.onrender.com/api/health` every 10 minutes. One always-on
  service fits inside Render's 750 free hours a month.
- **Storage resets** on restart or redeploy. The demo history is re-created automatically. Click the pill
  → **Reset demo data** for a clean dashboard before recording or demoing.
- Running the same invoice twice is caught as a duplicate (correct behaviour). Reset between rehearsals.
- Every push to GitHub redeploys automatically.
