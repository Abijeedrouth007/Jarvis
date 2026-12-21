# Jarvis Cloud Sandbox (0 GB Local Storage)

Run heavy upstream GitHub repos (`Aider` / `OpenHands`, `Letta`, `OmniParser`, and an isolated desktop sandbox) in **GitHub Codespaces** or any Docker Cloud VM behind one fail-closed HTTPS gateway — without downloading anything onto your local Windows `C:` drive.

## Quick Start (GitHub Codespaces — 3 Steps)

1. **Open your `Jarvis` repo in GitHub Codespaces** (uses `.devcontainer/devcontainer.json` with Docker-in-Docker).
2. **Set required secrets** inside the Codespace terminal (or GitHub Codespaces Secrets):
   ```bash
   export JARVIS_CLOUD_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
   export JARVIS_ALLOWED_GITHUB_REPO="<your-github-username>/Jarvis"
   export JARVIS_CLOUD_GITHUB_PAT="<fine-grained PAT scoped to Contents + PRs only>"
   ```
3. **Start the lean default stack (`gateway` + `coder` only):**
   ```bash
   cd cloud-sandbox
   docker compose up -d
   ```
   Optional heavy profiles (enable only when needed):
   - Brain (`letta-ai/letta`): `docker compose --profile brain up -d`
   - Vision GPU (`microsoft/OmniParser` — external GPU VM recommended): `docker compose --profile vision up -d`
   - Isolated Desktop (`sandbox-pc`): `docker compose --profile desktop up -d`
   - Security Red-Team Scan (`usestrix/strix`): `docker compose --profile security run --rm strix`

## Automated PR Security Gate (GitHub Actions + Strix)
`.github/workflows/strix-security-gate.yml` automatically runs on every PR into `main` (and via manual **Run workflow**):
1. Runs Jarvis `evals.py` (45/45) + full offline `unittest` suite.
2. Runs `usestrix/strix` (`--scope-mode diff --fail-on high`) when `GEMINI_API_KEY` or `LLM_API_KEY` is added under **GitHub Repo -> Settings -> Secrets and variables -> Actions**.

4. **Connect local Jarvis** by adding the forwarded Codespace HTTPS URL + token to your local `.env`:
   ```env
   JARVIS_CLOUD_URL=https://<your-codespace>-8080.app.github.dev
   JARVIS_CLOUD_TOKEN=<same >=32-char token>
   ```
   Test locally with `$0` `--text` mode: `cloud status`.
