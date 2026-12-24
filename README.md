# Niche Article Factory (free, 24/7)

This repository automatically writes SEO articles and publishes a static website using only free tools:
**GitHub Actions + GitHub Pages + the free Google Gemini API**. It keeps running even when your PC is off.

## How to add your niches

Edit `niches.txt` — one niche / micro-niche / nano-niche per line, e.g.:

```
outdoor grilling > pellet smoker > beginner pellets
home coffee > pour over > budget grinders
```

You can edit it directly on github.com (pencil icon), even from your phone. Commit the change and the next scheduled run picks it up.

## Run it right now

**Actions** tab → **Write Articles** → **Run workflow** → **Run workflow**.

## Settings (optional)

In **Settings → Secrets and variables → Actions**:
- **Secrets:** `GEMINI_API_KEY` — your free key from https://aistudio.google.com (required).
- **Variables** (optional):
  - `ARTICLES_PER_RUN` — how many articles to write per run (default `3`, max `10`). Keep it small to stay inside the Gemini free-tier daily limits.
  - `GEMINI_MODEL` — override the model name if needed.

## Schedule

The default is once a day at 06:00 UTC, set in `.github/workflows/daily-articles.yml` (`cron: "0 6 * * *"`).

## Files

- `niches.txt` — your list of niches (the only file you normally edit)
- `generate.py` — finds long-tail keywords/questions, writes articles, rebuilds the site
- `published.json` — tracks which keywords have already been used
- `articles/` — the generated article pages
- `index.html`, `style.css`, `sitemap.xml` — the website
