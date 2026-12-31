# Deploy THOR online - the simple way

One command made this folder: `odin deploy online THOR`
Inside: your AI (ai.odin - knowledge + adapter, no keys, no base
weights), a Dockerfile and start.py. On the server Odin imports the
AI, downloads llama.cpp + the model (Qwen3 4B, about
8 GB RAM wanted) by itself, then serves the API on $PORT with an
API key required. Health check: GET /health answers immediately
while the model downloads in the background; GET /ready turns 200
only when the AI can answer (asks before that get a clean 503).

## Automated (default)
`odin deploy online THOR` then pick a host: Odin checks your
GitHub account, reuses this folder's existing origin repo when there
is one (otherwise creates <ai>.odin.build) and pushes to it (chunked parts automatically when ai.odin is over 95 MB - plain git, no Git LFS, because Railway/Docker builds do not fetch LFS objects and would ship a pointer; a repo-create failure falls
back to pushing to the existing origin), deploys via the provider API/CLI when
credentials exist (otherwise opens the exact prefilled page),
generates ODIN_API_KEY, polls /health, and updates your Vercel
frontend env + redeploys with `--frontend <folder>`. Finish a
browser deploy with `--url https://your-service-url`.

## Pick ONE host manually (2-3 clicks each)

### Render - https://dashboard.render.com/blueprints
1. Push this folder to a GitHub repo (one repo, nothing else needed).
2. Open Render -> New -> Blueprint -> pick that repo. render.yaml does the rest.
3. When it is live, copy the service URL and ODIN_API_KEY from the Environment tab.

### Railway - https://railway.app/new
1. Push this folder to a GitHub repo.
2. Open Railway -> New Project -> Deploy from GitHub repo -> pick it. The Dockerfile does the rest.
3. In Variables add ODIN_API_KEY (any long secret). Attach a Volume mounted at /data (10 GB+; resize any small old volume). Copy the public URL from Settings -> Networking.

### Fly.io - https://fly.io/dashboard
1. Install flyctl once from fly.io, then in this folder run: fly launch --no-deploy
2. Run: fly secrets set ODIN_API_KEY=<your long secret>   then: fly deploy
3. Your URL is https://<app-name>.fly.dev - check /health.

### VPS / Docker
1. Copy this folder to your server, put your long secret in .env (copy .env.example).
2. Run one command: docker compose up -d --build
3. Point your domain / reverse proxy at port 8765 for HTTPS. Check /health.

## Connect your frontend (Vercel / any site)
Vercel -> Project -> Settings -> Environment Variables, add:
    ODIN_API_URL=https://your-odin-server-url
    ODIN_API_KEY=<the same key as on the server>
Redeploy the frontend. The key stays server-side (your /api route
proxies to Odin) - never put it in browser code. Your PC can then be
closed; THOR answers from the server.

## Test it
    curl https://your-odin-server-url/health
Ask from your app: POST /ask {"question": "...", "history": [...]}
with header Authorization: Bearer <ODIN_API_KEY>. OpenAI-style tools:
base URL https://your-odin-server-url/v1, model = odin.

## Honest sizing
Qwen3 4B wants about 8 GB RAM online. Free 512 MB
tiers will fail or crawl - physics, not a bug. Free hackathon demo:
`odin share THOR --public` from your PC. First boot downloads the
model once (a few minutes) in the background - /health is live from
the first seconds, so the host health check cannot time out on it;
watch progress in the deploy logs or GET /health (state/percent).
The persistent volume keeps the model for later boots: attach it at
mount path /data (Railway: service -> Settings -> Volumes; 10 GB+
recommended - the model alone is a few GB). ODIN_HOME=/data/.odin.
"No space left on device" / state disk-full in /health means that
volume is missing or too small: resize it and redeploy, the download
resumes. A large ai.odin ships as ai.odin.part001... chunked parts
and start.py reassembles + sha256-verifies the real file on boot.
