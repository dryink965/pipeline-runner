# pipeline-runner

Automation runner for my private textbook-translation pipeline.

**This repository contains only workflow definitions — no book content, no translations, no data.**

The workflows check out my **private** repository (`dryink965/textbook-translation-automation`, which holds all data) using a scoped access token, then run the scheduled jobs of the translation pipeline:

- `feishu-inbox.yml` — the heartbeat (every ~15 minutes): pulls PDFs sent to my Feishu bot, submits them to MinerU for parsing, and kicks `review-translation.yml` / `translate-initial.yml` when they are idle.
- `review-translation.yml` — reviews the Chinese draft against the English source, item by item (one bounded revision + re-check per item). Auto-scans all books when no `book_id` is given.
- `translate-initial.yml` — automatic initial translation of newly parsed books with the free-tier Gemini lanes (multi-key rotation); the review pipeline then cross-checks with Zhipu first.

## Why a self-perpetuating heartbeat instead of cron

GitHub Actions `schedule` (cron) frequently does not fire at all for brand-new repositories (a known platform issue: workflows stay `active`, manual dispatches work, zero scheduled runs). The heartbeat is a self-perpetuating chain instead: every run dispatches its successor at start, then paces itself to the next 15-minute mark before doing any work. Stopping the loop = disabling the workflow in the Actions UI (or dispatching with `rearm=false`).

All results (parsed text, translations, PDFs) are pushed back to the **private** repository. Nothing is stored here, and the Actions logs do not contain book content.

## Why this repository is public

Public repositories get unmetered Actions minutes on standard runners, while private repositories have a monthly quota. The jobs are lightweight orchestration over private data, so hosting them in a public runner keeps the private repository's quota available for its own release jobs.

Secrets stored here (as Actions secrets, never in code): a fine-grained PAT scoped to the private repository, Feishu app credentials, a MinerU API token, and free-tier LLM API keys (Gemini + Zhipu).
