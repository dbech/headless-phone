# headless-phone Documentation Site (`docs-site/`)

Static documentation site for [`dbech/headless-phone`](https://github.com/dbech/headless-phone), built with **Astro Starlight** and hosted on **Cloudflare Pages** at [`docs.headless-phone.funnyhat.club`](https://docs.headless-phone.funnyhat.club/).

## Local Development

```bash
cd docs-site
pnpm install
pnpm run dev      # Local dev server (http://localhost:4321)
```

## Verification & Build

```bash
cd docs-site
pnpm run check    # Astro + TypeScript diagnostics
pnpm run build    # Static build into dist/ + Pagefind index + internal link validation
pnpm run preview  # Serve built dist/ locally
```

## Deploying to Cloudflare Pages

Create a Cloudflare Pages project connected to `dbech/headless-phone` and bind the custom domain `docs.headless-phone.funnyhat.club`:

| Setting | Value |
|---|---|
| **Root directory** | `docs-site` |
| **Build command** | `pnpm run build` *(Cloudflare Pages automatically runs `pnpm install` when `pnpm-lock.yaml` is present)* |
| **Build output directory** | `dist` |
| **Environment variable `NODE_VERSION`** | `22.23.5` *(current 22.x security release; satisfies `astro@7.4.14`'s `>= 22.23.4` engine minimum)* |
| **Environment variable `PNPM_VERSION`** | `12.15.0` *(pins Pages v3 to match `packageManager` and the pnpm v12 lockfile format instead of Pages' default pnpm 10)* |
