# pipeline-runner

Scheduled automation runner for my private textbook-translation pipeline.

**This repository contains only workflow definitions — no book content, no translations, no data.**

The workflows check out my **private** repository (`dryink965/textbook-translation-automation`, which holds all data) using a scoped access token, then run the scheduled jobs of the translation pipeline:

- `review-translation.yml` — every 2 hours: review the Chinese draft against the English source, item by item (one bounded revision + re-check per item).
- `feishu-inbox.yml` — hourly: pull PDFs that were sent to my Feishu bot, split them into volumes, and submit them to MinerU for parsing.

All results (parsed text, translations, PDFs) are pushed back to the **private** repository. Nothing is stored here, and the Actions logs do not contain book content.

## Why this repository is public

Public repositories get unmetered Actions minutes on standard runners, while private repositories have a monthly quota. The scheduled jobs are lightweight orchestration over private data, so hosting the schedules in a public runner keeps the private repository's quota available for its own release jobs.

Secrets stored here (as Actions secrets, never in code): a fine-grained PAT scoped to the private repository, Feishu app credentials, a MinerU API token, and a free-tier LLM API key.
