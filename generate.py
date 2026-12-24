#!/usr/bin/env python3
"""Generate SEO articles WITH IMAGES and a static website from niches.txt.

Runs locally or in GitHub Actions. Uses only the Python standard library.
Text: free Google Gemini API (GEMINI_API_KEY).
Images: free Pollinations "Free API Classic" route (no key, no account, 1 image / 45s per IP).

Usage:
  python generate.py             # generate new articles (scheduled in GitHub Actions)
  python generate.py --backfill  # add images to existing articles in articles/

Optional env vars:
  ARTICLES_PER_RUN   (default 3)
  IMAGES_PER_ARTICLE (default 4, max 4)
  GEMINI_MODEL       (default: tries a list of free Flash models in order)
"""

import base64
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ARTICLES_DIR = ROOT / "articles"
IMAGES_DIR = ROOT / "images"
STATE_FILE = ROOT / "published.json"
NICHES_FILE = ROOT / "niches.txt"
SITE_NAME = "ToolBench"
SITE_TAGLINE = "Practical software guides for local businesses."


def nav_links(prefix=""):
    return (
        f"<nav class='site-nav'>"
        f"<a href='{prefix}about.html'>About</a>"
        f"<a href='{prefix}contact.html'>Contact</a>"
        f"<a href='{prefix}privacy.html'>Privacy Policy</a>"
        f"<a href='{prefix}terms.html'>Terms</a>"
        f"</nav>"
    )

DEFAULT_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
]

API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
IMAGE_URL = "https://image.pollinations.ai/prompt/"
IMAGE_INTERVAL = 45.0  # Free API Classic allows 1 fresh image per 45 seconds per IP.
LAST_IMAGE_TIME = 0.0


def log(msg):
    print(msg, flush=True)


def read_niches():
    if not NICHES_FILE.exists():
        return []
    niches = []
    for raw in NICHES_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            niches.append(line)
    return niches


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {"used_keywords": [], "articles": [], "next_niche": 0}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def extract_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for pattern in (r"\[.*\]", r"\{.*\}"):
        match = re.search(pattern, text, flags=re.S)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                continue
    return None


def call_gemini(prompt, api_key, models, max_output_tokens=4096):
    last_error = None
    for model in models:
        body = json.dumps({
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.7,
                "maxOutputTokens": max_output_tokens,
            },
        }).encode("utf-8")
        req = urllib.request.Request(
            API_URL.format(model=model),
            data=body,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = "".join(
                part.get("text", "")
                for candidate in data.get("candidates", [])
                for part in candidate.get("content", {}).get("parts", [])
            )
            if not text.strip():
                last_error = f"{model}: empty response"
                continue
            log(f"  model: {model}")
            return text
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            last_error = f"{model}: HTTP {exc.code} {detail}"
            log(f"  {last_error}")
            if exc.code in (401, 403):
                break  # bad key or blocked; no point trying other models
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"{model}: {exc}"
            log(f"  {last_error}")
    raise RuntimeError(f"Gemini request failed: {last_error}")


def keyword_prompt(niche):
    return (
        "You are an SEO keyword researcher. "
        f"Niche / micro-niche / nano-niche: {niche}\n\n"
        "Generate 12 specific, low-competition long-tail keywords and question-style "
        "search queries people actually type about this exact niche (e.g. 'how to...', "
        "'best ... for beginners', 'why does ...', '... vs ...', '... under $50'). "
        "Make them varied and genuinely useful, not generic.\n"
        'Return ONLY a JSON array of strings, e.g. ["keyword one", "keyword two"].'
    )


def article_prompt(niche, keyword, images_per_article):
    return (
        "You are an expert SEO writer. Write a complete, genuinely helpful, original article.\n"
        f"Niche: {niche}\n"
        f"Target keyword / question: {keyword}\n\n"
        "Requirements:\n"
        "- 900 to 1400 words, practical and specific, no fluff or filler intros.\n"
        "- Answer the target question clearly near the beginning.\n"
        "- Use semantic HTML for the body: <p>, <h2>, <h3>, <ul>, <li>, <strong>. No <h1>, "
        "no <script>, no inline styles, no external links, no <img> tags.\n"
        "- Include at least 4 <h2> sections and a short conclusion.\n"
        "- Include 3 FAQ items as a separate 'faq' array in the JSON.\n"
        f"- Include exactly {images_per_article} image ideas as an 'images' array in the JSON. "
        "Each item must have: 'alt' (short descriptive alt text), 'caption' (one short sentence), "
        "'prompt' (a vivid, specific visual description for a realistic editorial photograph "
        "illustrating that part of the article; natural lighting, sharp detail, no words, "
        "no text, no logos, no watermarks, no people's faces close-up). "
        "The first image is the hero/featured photo, the others illustrate later sections.\n"
        "- Return ONLY valid JSON with exactly these keys:\n"
        '  {"title": string, "meta_description": string (150-160 chars), '
        '"body_html": string, "faq": [{"q": string, "a": string}], '
        '"images": [{"alt": string, "caption": string, "prompt": string}]}'
    )


def sanitize_html(value):
    value = re.sub(r"(?is)<script\b.*?</script>", "", value or "")
    value = re.sub(r"(?is)<style\b.*?</style>", "", value)
    value = re.sub(r"(?is)<iframe\b.*?</iframe>", "", value)
    value = re.sub(r"(?is)<img\b[^>]*>", "", value)
    value = re.sub(r"(?i)\s+on\w+\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)", "", value)
    value = re.sub(r"(?i)javascript:", "", value)
    return value


def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    slug = slug[:60].strip("-") or "article"
    suffix = hashlib.sha1(text.lower().encode("utf-8")).hexdigest()[:6]
    return f"{slug}-{suffix}"


def normalize(text):
    return re.sub(r"\s+", " ", text.strip().lower())


def wait_for_image_slot():
    global LAST_IMAGE_TIME
    wait = IMAGE_INTERVAL - (time.monotonic() - LAST_IMAGE_TIME)
    if wait > 0:
        log(f"  image rate limit: waiting {wait:.0f}s")
        time.sleep(wait)
    LAST_IMAGE_TIME = time.monotonic()


def download_image(prompt, out_path, seed, width=768, height=512):
    """Fetch one free image from Pollinations classic route. Returns True on success."""
    global LAST_IMAGE_TIME
    url = (
        IMAGE_URL
        + urllib.parse.quote(prompt[:900], safe="")
        + f"?width={width}&height={height}&seed={seed}&nologo=true"
    )
    for attempt in range(1, 4):
        wait_for_image_slot()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ArticleFactory/1.0"})
            with urllib.request.urlopen(req, timeout=150) as resp:
                content_type = resp.headers.get("Content-Type", "")
                data = resp.read()
            if content_type.startswith("image/") and len(data) > 2000:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(data)
                log(f"  saved {out_path.name} ({len(data) // 1024} KB)")
                return True
            log(f"  image attempt {attempt}: unexpected response ({content_type}, {len(data)} bytes)")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
            retry_after = 45.0
            try:
                retry_after = float(exc.headers.get("retry-after") or 45.0)
            except ValueError:
                pass
            log(f"  image attempt {attempt}: HTTP {exc.code} {detail}")
            if exc.code == 402:  # FREE_LIMIT -> wait the required interval
                time.sleep(min(90.0, retry_after + 1.0))
                LAST_IMAGE_TIME = time.monotonic()
                continue
            if exc.code in (401, 403):
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            log(f"  image attempt {attempt}: {exc}")
        time.sleep(3)
    log(f"  skipped image {out_path.name}")
    return False


def make_image_specs(title, niche, headings, count):
    """Fallback image prompts when the AI did not return an 'images' array."""
    topic = title or niche or "the topic"
    clean_headings = [re.sub(r"<[^>]+>", "", h).strip() for h in headings]
    specs = [{
        "alt": f"Featured illustration for {topic}",
        "caption": f"A visual overview of {topic}.",
        "prompt": (
            f"Editorial lifestyle photograph illustrating: {topic}. "
            "Natural daylight, realistic detail, shallow depth of field, "
            "no text, no letters, no logos, no watermark."
        ),
    }]
    for i in range(1, count):
        heading = clean_headings[min(i - 1, len(clean_headings) - 1)] if clean_headings else topic
        specs.append({
            "alt": f"{heading} — visual guide",
            "caption": f"Practical detail related to {heading}.",
            "prompt": (
                f"Realistic editorial photograph showing {heading} in the context of {topic}. "
                "Clean composition, natural lighting, sharp focus, "
                "no text, no letters, no logos, no watermark."
            ),
        })
    return specs[:count]


def render_figure(src, alt, caption, featured=False):
    cls = ' class="featured"' if featured else ""
    alt_attr = html.escape(alt or "", quote=True)
    cap = html.escape(caption or "", quote=True)
    return (
        f"<figure{cls}><img src=\"{html.escape(src, quote=True)}\" alt=\"{alt_attr}\" "
        f"loading=\"lazy\"><figcaption>{cap}</figcaption></figure>"
    )


def insert_inline_images(body_html, figures, prefix="../"):
    """Spread figures across the <h2> sections of body_html."""
    if not figures:
        return body_html
    chunks = re.split(r"(?=<h2\b)", body_html)
    intro = chunks[0]
    sections = chunks[1:]
    if not sections:
        return body_html + "".join(figures)
    placed = []
    count = len(figures)
    for i, fig in enumerate(figures):
        idx = min(len(sections) - 1, int((i + 1) * len(sections) / (count + 1)))
        placed.append((idx, fig))
    by_idx = {}
    for idx, fig in placed:
        by_idx.setdefault(idx, []).append(fig)
    out = [intro]
    for idx, section in enumerate(sections):
        out.append(section)
        for fig in by_idx.get(idx, []):
            out.append(fig)
    return "".join(out)


def render_article(title, meta_description, keyword, niche, body_html, faq,
                   date, figure_specs=None, prefix="../"):
    figure_specs = figure_specs or []
    featured_html = ""
    inline_html = []
    for i, spec in enumerate(figure_specs):
        src_prefix = "images/" if prefix == "" else prefix + "images/"
        fig = render_figure(
            f"{src_prefix}{html.escape(spec['file'], quote=True)}",
            spec.get("alt", ""),
            spec.get("caption", ""),
            featured=(i == 0),
        )
        if i == 0:
            featured_html = fig
        else:
            inline_html.append(fig)

    body = insert_inline_images(sanitize_html(body_html), inline_html, prefix=prefix)

    faq_html = ""
    if faq:
        items = "".join(
            f"<details><summary>{html.escape(str(item.get('q', '')))}</summary>"
            f"<p>{html.escape(str(item.get('a', '')))}</p></details>"
            for item in faq
            if isinstance(item, dict)
        )
        faq_html = f"<section class='faq'><h2>Frequently asked questions</h2>{items}</section>"

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)} | {SITE_NAME}</title>
  <meta name="description" content="{html.escape(meta_description)}">
  <link rel="stylesheet" href="{prefix}style.css">
</head>
<body>
  <header class="site-header">
    <a class="brand" href="{prefix}index.html">{SITE_NAME}</a>
    {nav_links(prefix)}
    <a class="back" href="{prefix}index.html">&#8592; All guides</a>
  </header>
  <main class="article">
    <div class="eyebrow">{html.escape(niche)}</div>
    <h1>{html.escape(title)}</h1>
    <p class="meta">Published {html.escape(date)}</p>
    {featured_html}
    <div class="body">{body}</div>
    {faq_html}
  </main>
  <footer class="site-footer"><a href="{prefix}index.html">Back to homepage</a></footer>
</body>
</html>
"""


def render_index(articles, niches, date):
    grouped = {}
    for art in articles:
        grouped.setdefault(art["niche"], []).append(art)

    if grouped:
        sections = []
        for niche in sorted(grouped):
            cards = ""
            for a in grouped[niche]:
                img = (
                    f"<img class='thumb' src='{html.escape(a['image'], quote=True)}' alt=''>"
                    if a.get("image") else ""
                )
                cards += (
                    f"<li>{img}<div><a href='{html.escape(a['file'])}'>"
                    f"{html.escape(a['title'])}</a>"
                    f"<span class='meta'>{html.escape(a['date'])}</span></div></li>"
                )
            sections.append(f"<section><h2>{html.escape(niche)}</h2><ul class='cards'>{cards}</ul></section>")
        content = "\n".join(sections)
    else:
        content = "<p>No articles yet. The first scheduled run will create them automatically.</p>"

    niche_list = "".join(f"<li>{html.escape(n)}</li>" for n in niches)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{SITE_NAME} — {html.escape(SITE_TAGLINE)}</title>
  <meta name="description" content="{html.escape(SITE_TAGLINE)}">
  <link rel="stylesheet" href="style.css">
</head>
<body>
  <header class="site-header">
    <a class="brand" href="index.html">{SITE_NAME}</a>
    {nav_links()}
    <span class="updated">Updated {html.escape(date)}</span>
  </header>
  <main>
    <section class="hero">
      <h1>{SITE_NAME}</h1>
      <p>{html.escape(SITE_TAGLINE)} Clear comparisons, real costs, and step-by-step answers for salon owners, cafes, contractors, studios, and other local businesses.</p>
    </section>
    <section class="topics">
      <h2>Topics covered</h2>
      <ul>{niche_list or '<li>Add niches to niches.txt to get started.</li>'}</ul>
    </section>
    {content}
  </main>
  <footer class="site-footer">Generated automatically &middot; {html.escape(date)}</footer>
</body>
</html>
"""


def site_base_url():
    explicit = os.environ.get("SITE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit + "/"
    cname_file = ROOT / "CNAME"
    if cname_file.exists():
        try:
            lines = [line.strip().lower() for line in cname_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            if lines and "." in lines[0] and " " not in lines[0]:
                return f"https://{lines[0]}/"
        except OSError:
            pass
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner}.github.io/{name}/"
    return ""


def render_sitemap(articles, date):
    base = site_base_url()
    urls = [("index.html", articles[0]["date"] if articles else date)]
    urls += [(a["file"], a["date"]) for a in articles]
    entries = "".join(
        f"  <url><loc>{html.escape(base + path)}</loc>"
        f"<lastmod>{html.escape(d)}</lastmod></url>\n"
        for path, d in urls
    )
    return '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + entries + "</urlset>\n"


def image_count():
    try:
        return max(1, min(4, int(os.environ.get("IMAGES_PER_ARTICLE", "4"))))
    except ValueError:
        return 4


def fetch_images(specs, stem, date):
    """Download image files and return figure specs with file names."""
    # Use a stable seed from the filename so re-runs produce identical images.
    seed_base = int(hashlib.sha1(stem.encode("utf-8")).hexdigest()[:8], 16) % 1000000
    figure_specs = []
    for i, spec in enumerate(specs):
        if not isinstance(spec, dict):
            continue
        prompt = str(spec.get("prompt", "")).strip()
        if len(prompt) < 10:
            continue
        name = f"{stem}-{i + 1}.jpg"
        out = IMAGES_DIR / name
        width, height = (768, 432) if i == 0 else (768, 512)
        if out.exists() and out.stat().st_size > 2000:
            log(f"  reusing {name}")
        else:
            if not download_image(prompt, out, seed_base + i * 17, width, height):
                continue
        figure_specs.append({
            "file": name,
            "alt": str(spec.get("alt", "")),
            "caption": str(spec.get("caption", "")),
        })
    return figure_specs


def generate_new_articles():
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        log("ERROR: GEMINI_API_KEY is not set. Add it in GitHub > Settings > Secrets and variables > Actions.")
        sys.exit(1)

    try:
        per_run = max(1, min(10, int(os.environ.get("ARTICLES_PER_RUN", "3"))))
    except ValueError:
        per_run = 3
    want_images = image_count()

    configured = [m.strip() for m in os.environ.get("GEMINI_MODEL", "").split(",") if m.strip()]
    models = configured or DEFAULT_MODELS

    niches = read_niches()
    if not niches:
        log("No niches found in niches.txt. Add one niche per line and run again.")
        return

    state = load_state()
    used = {normalize(k) for k in state.get("used_keywords", [])}
    articles = state.get("articles", [])
    next_niche = int(state.get("next_niche", 0)) % len(niches)
    today = dt.date.today().isoformat()
    ARTICLES_DIR.mkdir(parents=True, exist_ok=True)
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)

    created = 0
    attempts = 0
    max_attempts = min(per_run * 6, 30)

    while created < per_run and attempts < max_attempts:
        attempts += 1
        niche = niches[next_niche % len(niches)]
        next_niche = (next_niche + 1) % len(niches)
        log(f"Finding keywords for: {niche}")

        try:
            keywords_raw = call_gemini(keyword_prompt(niche), api_key, models, max_output_tokens=1500)
        except RuntimeError as exc:
            log(f"ERROR: {exc}")
            break
        keywords = extract_json(keywords_raw)
        if not isinstance(keywords, list):
            log("  Could not parse keyword list; skipping this niche.")
            continue

        candidates = [str(k).strip() for k in keywords if isinstance(k, str) and len(str(k).strip()) > 8]
        unused = [k for k in candidates if normalize(k) not in used]
        if not unused:
            log("  All suggested keywords already used; trying next niche.")
            continue

        keyword = unused[0]
        log(f"Writing article: {keyword}")

        try:
            article_raw = call_gemini(article_prompt(niche, keyword, want_images), api_key, models, max_output_tokens=5200)
        except RuntimeError as exc:
            log(f"ERROR: {exc}")
            break
        data = extract_json(article_raw)
        if not isinstance(data, dict) or not data.get("title") or not data.get("body_html"):
            log("  Could not parse article JSON; skipping.")
            continue

        title = str(data["title"]).strip()
        meta = str(data.get("meta_description", title)).strip()
        slug = slugify(keyword)
        rel_path = f"articles/{slug}.html"
        headings = re.findall(r"(?is)<h2\b[^>]*>(.*?)</h2>", str(data["body_html"]))
        specs = data.get("images")
        if not isinstance(specs, list) or len(specs) < want_images:
            specs = make_image_specs(title, niche, headings, want_images)
        log(f"Generating up to {want_images} images for: {title}")
        figure_specs = fetch_images(specs, slug, today)

        (ROOT / rel_path).write_text(
            render_article(title, meta, keyword, niche, str(data["body_html"]),
                           data.get("faq", []), today, figure_specs),
            encoding="utf-8",
        )

        used.add(normalize(keyword))
        articles.append({
            "niche": niche,
            "keyword": keyword,
            "title": title,
            "file": rel_path,
            "date": today,
            "image": f"images/{figure_specs[0]['file']}" if figure_specs else "",
        })
        created += 1
        log(f"  Saved {rel_path} with {len(figure_specs)} image(s)")

    state = {"used_keywords": sorted(used), "articles": articles, "next_niche": next_niche}
    save_state(state)
    (ROOT / "index.html").write_text(render_index(articles, niches, today), encoding="utf-8")
    (ROOT / "sitemap.xml").write_text(render_sitemap(articles, today), encoding="utf-8")
    log(f"Done. Created {created} article(s); {len(articles)} total. Homepage and sitemap updated.")


def backfill_images():
    """Add images to articles that were generated before the image upgrade."""
    want_images = image_count()
    state = load_state()
    today = dt.date.today().isoformat()
    ARTICLES_DIR.mkdir(parents=True, exist_ok=True)
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)

    files = sorted(ARTICLES_DIR.glob("*.html"))
    if not files:
        log("No articles found in articles/.")
        return

    by_file = {a["file"]: a for a in state.get("articles", [])}
    for path in files:
        rel_path = f"articles/{path.name}"
        raw = path.read_text(encoding="utf-8")
        if "<figure" in raw:
            log(f"Already has images: {rel_path}")
            continue
        title_m = re.search(r"(?is)<h1[^>]*>(.*?)</h1>", raw)
        eyebrow_m = re.search(r"(?is)<div class=\"eyebrow\">(.*?)</div>", raw)
        body_m = re.search(r"(?is)(<div class=\"body\">)(.*?)(</div>)", raw)
        if not body_m:
            log(f"Skipping {rel_path}: body div not found")
            continue
        title = html.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip() if title_m else path.stem
        niche = html.unescape(re.sub(r"<[^>]+>", "", eyebrow_m.group(1))).strip() if eyebrow_m else ""
        body = body_m.group(2)
        headings = re.findall(r"(?is)<h2\b[^>]*>(.*?)</h2>", body)
        specs = make_image_specs(title, niche, headings, want_images)
        stem = path.stem
        log(f"Adding images to: {title}")
        figure_specs = fetch_images(specs, stem, today)
        if not figure_specs:
            log("  No images downloaded; article left unchanged.")
            continue
        inline_figs = [
            render_figure("../images/" + f["file"], f["alt"], f["caption"])
            for f in figure_specs[1:]
        ]
        new_body = insert_inline_images(body, inline_figs)
        featured = render_figure("../images/" + figure_specs[0]["file"],
                                 figure_specs[0]["alt"], figure_specs[0]["caption"], featured=True)
        updated = raw.replace(body_m.group(0), body_m.group(1) + new_body + body_m.group(3), 1)
        meta_m = re.search(r"(?is)(<p class=\"meta\">.*?</p>)", updated)
        if meta_m:
            updated = updated.replace(meta_m.group(0), meta_m.group(0) + "\n    " + featured, 1)
        else:
            updated = updated.replace("<h1>", featured + "\n    <h1>", 1)
        path.write_text(updated, encoding="utf-8")
        if rel_path in by_file:
            by_file[rel_path]["image"] = f"images/{figure_specs[0]['file']}"
        log(f"  Updated {rel_path} with {len(figure_specs)} image(s)")

    articles = state.get("articles", [])
    state["articles"] = [by_file.get(a["file"], a) for a in articles]
    save_state(state)
    (ROOT / "index.html").write_text(render_index(state["articles"], read_niches(), today), encoding="utf-8")
    (ROOT / "sitemap.xml").write_text(render_sitemap(state["articles"], today), encoding="utf-8")
    log("Backfill complete. Homepage and sitemap updated.")


if __name__ == "__main__":
    if "--backfill" in sys.argv:
        backfill_images()
    else:
        generate_new_articles()
