# headless-phone Repository Worker (Cloudflare R2 + Analytics Engine)

Lightweight Cloudflare Worker fronting the `headless-phone-repo` R2 bucket at `https://repo.headless-phone.funnyhat.club` for both Debian APT (`/apt`) and Arch Linux ARM Pacman (`/pacman`), with zero-PII download telemetry via Cloudflare Workers Analytics Engine.

## Setup (One-Time)

1. **Create the R2 bucket** in Cloudflare Dashboard (or Wrangler):
   ```bash
   npx wrangler r2 bucket create headless-phone-repo
   ```
2. **Enable the custom domain route** in `wrangler.toml`:
   Uncomment the `[[routes]]` block for `repo.headless-phone.funnyhat.club` (Cloudflare automatically creates the DNS record and TLS cert).
3. **Deploy the Worker** (this also auto-creates the `headless_phone_repo_usage` Analytics Engine dataset on first request):
   ```bash
   cd repo-worker && pnpm install && pnpm run deploy
   ```
4. **Configure GitHub Actions repository secrets & variables**:
   - Secrets: `APT_GPG_PRIVATE_KEY`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`
   - Optional variables: `R2_BUCKET` (default `headless-phone-repo`), `APT_REPO_URL` (default `https://repo.headless-phone.funnyhat.club/apt`)
5. **Bootstrap the initial APT repo** once via GitHub Actions → `APT Repository (arm64 / Cloudflare R2)` → `workflow_dispatch` with `bootstrap: true`.

## Querying Usage Metrics

Zero IP addresses or user identifiers are stored. Query aggregate download counts by repository (`apt` / `pacman`), package, version, device (`raven`, `rango`, `flame`, `pdx223`), and edge cache efficiency:

```bash
export CLOUDFLARE_ACCOUNT_ID="..."
export CLOUDFLARE_API_TOKEN="..."   # Account Analytics: Read
python3 apt/repo_usage.py --days 30
```
