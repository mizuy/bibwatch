---
name: bibwatch-run
description: >-
  Run bibwatch poll/ingest/RSS publish on bibwatch-data. Use with the daily Claude
  scheduled task or manual ingest of new literature feeds.
---

# Bibwatch run

Daily scheduled runs: see `AUTOMATION.md` (Claude scheduled task in the bibwatch project, `bibwatch` cloud environment).

## Prerequisites

1. cwd or `BIBWATCH_DATA` points at **bibwatch-data** (private repo)
2. `watches/*.yaml` configured
3. Optional `feeds.yaml` — named RSS files (default: `all.xml` + `priority.xml`)
4. Optional `journals.yaml` / `journals/*.yaml` — listed journals go to `priority.xml` and sort first in `all.xml`
5. Secrets: optional `BIBWATCH_DISCORD_WEBHOOK` for Discord posts. The feed token comes from `BIBWATCH_FEED_TOKEN`, else `state/feed-token`, else the single folder under `bibwatch-feed/docs/feeds/`
6. Public feed checkout via `BIBWATCH_FEED` or `--feed-root` (sibling `bibwatch-feed` if present)

## Steps

1. `uv run bibwatch doctor` — fix blockers if any
2. `uv run bibwatch run --site-base https://<user>.github.io/bibwatch-feed`
3. `uv run bibwatch translate list --json` — abstracts still missing Japanese
4. **Translate those abstracts yourself** (Japanese, medical tone). Do **not** translate titles. Do **not** call DeepL.
5. Write a YAML file and apply:

   ```bash
   uv run bibwatch translate apply /tmp/translations.yaml
   uv run bibwatch publish --site-base https://<user>.github.io/bibwatch-feed
   uv run bibwatch notify   # Discord (BIBWATCH_DISCORD_WEBHOOK); skips quietly if unset
   ```

   YAML shape:

   ```yaml
   translations:
     - id: doi:10.example/x
       ja: |
         日本語の要旨。
   ```

   Then the daily backlog pick (one important unchecked paper from the past year). mizuy asked for this every day, so do it in the daily run even if the scheduled prompt does not list it, and even when there are no new papers:

   ```bash
   uv run bibwatch backlog next          # JSON: id, title, abstract, needs_translation
   # if needs_translation: write the Japanese abstract to /tmp/backlog_ja.txt, then
   uv run bibwatch backlog translate <id> --ja-file /tmp/backlog_ja.txt
   uv run bibwatch backlog post          # Discord; stays pending if the webhook is unset
   ```

6. If data `docs/` or `state/` changed: commit and push **bibwatch-data** `main`  
   message: `feed: YYYY-MM-DD (N new)`
7. If public `docs/feeds/` changed: commit and push **bibwatch-feed** `main` (same message). Pages is `main` / `/docs`.
8. If nothing changed: do not commit.
9. If `git push origin main` is rejected: open a PR with that title and say so.
10. Report: new paper count, how many abstracts were translated, how many were posted to Discord, the backlog pick title (do **not** log the full secret feed URL)

## Do not

- Change watch definitions unless asked
- Translate paper titles (abstract only)
- Use DeepL or any external translation API
- Expose watch theme names in commit messages or RSS categories
- Print or commit the Discord webhook URL
- Create a new feed token (never run `bibwatch init` on the real data repo)
