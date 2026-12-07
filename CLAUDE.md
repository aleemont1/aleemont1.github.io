# CLAUDE.md · aleemont.dev

Portfolio of Alessandro Monticelli, built from this public repo. This file is the stable context for whoever works here, people or Claude: keep it short and true. The README has the full guide.

Talk to Alessandro in Italian; keep docs, code and comments in this repo in English.

## How it works

- `site/content.toml` holds every string in English and Italian. The build fails if a translation is missing, and every fact must be traceable to a source (see the comment at the top of the file).
- `src/build.py` renders `site/templates/` (Jinja) into a static site: `/` in English, `/it/` in Italian, `/work/<slug>/` for case studies.
- `src/activity.py` draws the GitHub contribution heatmap; `src/news.py` collects press coverage for the Aurora Rocketry page (cached, refreshed monthly).
- `src/feed.py` reads the latest posts from https://blog.aleemont.dev/rss.xml at build time. It sends a descriptive User-Agent because Cloudflare answers 403 to generic clients. The home page also refreshes the list in the browser, which works because the blog sends CORS headers for its feeds.
- GitHub Actions (`.github/workflows/pages.yml`) runs tests and a full build on every PR, deploys to GitHub Pages on every push to `main`, and rebuilds every hour.

## Commands

```sh
pip install -r requirements.txt
python -m unittest discover -s tests -t .
python -m src.build --out _site --offline \
  --activity-json tests/fixtures/contributions.json --feed-xml tests/fixtures/rss.xml \
  --news-xml tests/fixtures/news.xml
python -m http.server -d _site 8000
```

## Rules

- `main` deploys straight to aleemont.dev: work on a branch and merge the PR once CI is green.
- Both languages change together.
- There are no analytics, cookies or third-party scripts; fonts and icons are self-hosted. Adding any of them is a privacy decision to discuss first.
- The CVs stay out of search engines (`src/seo.py`).

## Backlog and the blog

The backlog for both sites is in the issues of the private repo `aleemont1/blog`, label `portfolio`. The blog's feed format is defined there in `build.mjs`: if it changes, update `src/feed.py` and its fixtures.
