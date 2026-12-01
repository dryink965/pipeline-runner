# Course notes pipeline runner

This repository is the public GitHub Actions orchestration layer for the **course lecture-notes pipeline**. It does not contain lecture content, source recordings, transcripts, generated notes, PDFs, or credentials.

## Responsibilities

- `.github/workflows/feishu-inbox.yml` — course-only Feishu intake heartbeat. It accepts Bilibili links, lecture recordings, board-image batches, and explicitly identified course reference PDFs, then stores course materials in the private `course-notes-inbox` repository.
- `.github/workflows/course-notes-bilibili.yml` — executes the course-notes production pipeline: source acquisition, Stage 0 ingestion/transcription, lecture drafting and global integration, review, deterministic XeLaTeX PDF generation, and optional site publishing.
- `.github/workflows/course-textbook-parse.yml` — locally parses **course/semester reference books** with MinerU Basic. These parsed sources may be cited by lecture notes; this is not the removed general textbook-translation workflow.
- `scripts/feishu_course_intake.py` — parses incoming course requests, maintains the Feishu interaction state, archives course materials, and dispatches the course-notes workflow.
- `scripts/parse_course_textbooks.py` — local MinerU parser for the course reference library only.

## Explicitly out of scope

The legacy general textbook-translation intake and production lane has been removed from this runner. This repository no longer checks out `textbook-translation-automation`, calls its `feishu_inbox.py`, submits ordinary textbook PDFs to the remote MinerU API, or commits translation-lane results. Any independent textbook-translation service must be operated by its own runner/repository.

## Course material intake

The Feishu course lane supports:

- Bilibili video URLs;
- audio/video lecture recordings;
- board-image batches associated with an existing classroom recording and lecture;
- course reference PDFs, including the one-shot `课程_` / `course_` marker flow and course/semester catalogue registration.

Recordings and Bilibili URLs collect course/lecture metadata and dispatch `course-notes-bilibili.yml`. Board images are archived under the matching lecture and become available to the course pipeline. Course reference PDFs are retained immutably and parsed by the separate local MinerU workflow; they are not automatically translated.

## Required GitHub Actions secrets

- `RUNNER_PAT` — dispatches the next heartbeat and course workflows; scoped to this repository's Actions permissions.
- `FEISHU_APP_ID` and `FEISHU_APP_SECRET` — Feishu bot authentication.
- `INBOX_TOKEN` — read/write access to the private `course-notes-inbox` repository.
- `AGENT_TOKEN` — read/write access to `private-course-notes-agent` for the course production workflow.
- `SITE_TOKEN` — access required by the optional course-notes site publishing step.

Secrets are injected only by GitHub Actions and must never be committed or printed.

## Heartbeat

The intake workflow uses a self-perpetuating `workflow_dispatch` chain rather than cron. Each run dispatches its successor before processing and paces itself to approximately 15 minutes from its creation time. Stop the chain with `rearm=false` or disable the workflow in GitHub Actions.

## Validation

Run the unit tests with:

```bash
python -m unittest discover -s tests -v
```

The workflow static-check job validates Python compilation, tests, and YAML structure on pull requests.
