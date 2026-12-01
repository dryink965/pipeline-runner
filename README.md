# Course notes pipeline runner

This repository is the public GitHub Actions intake and Stage-0 orchestration layer for the **course lecture-notes pipeline**. Lecture drafting, global integration, review, PDF generation, and website publication run only in `private-course-notes-agent`.

## Responsibilities

- `.github/workflows/feishu-inbox.yml` — course-only Feishu intake heartbeat. It accepts Bilibili links, lecture recordings, board-image batches, and explicitly identified course reference PDFs, then stores course materials in the private `course-notes-inbox` repository.
- `.github/workflows/course-notes-bilibili.yml` — acquires Bilibili/Feishu media, writes `lecture.yaml`, archives the source, and runs Stage 0 ingestion/transcription. When ASR completes, the private agent repository dispatches its single canonical lecture-generation workflow.
- `.github/workflows/course-textbook-parse.yml` — locally parses **course/semester reference books** with MinerU Basic. These parsed sources may be cited by lecture notes; this is not the removed general textbook-translation workflow.
- `scripts/feishu_course_intake.py` — parses incoming course requests, maintains the Feishu interaction state, archives course materials, and dispatches the course-notes workflow.
- `scripts/parse_course_textbooks.py` — local MinerU parser for the course reference library only.

## Separately retained manual compiler

`.github/workflows/build-pdf.yml` is still present as a manually dispatched compiler/publisher for a selected book already stored in the private textbook repository. It is not part of this repository's course-only Feishu intake lane. Its continued use is a separate architecture decision: it checks out `textbook-translation-automation/book-inbox`, writes validated PDF/build metadata back to that private branch, and attempts publication to the V3 translations area. Do not treat its presence as evidence that general textbook intake is integrated into the course runner; reassess this legacy compiler path before making it the default production route.

## Explicitly out of scope

The legacy general textbook-translation intake and production lane has been removed from this runner. This repository no longer checks out `textbook-translation-automation`, calls its `feishu_inbox.py`, submits ordinary textbook PDFs to the remote MinerU API, or commits translation-lane results. Any independent textbook-translation service must be operated by its own runner/repository.

## Course material intake

The Feishu course lane supports:

- Bilibili video URLs;
- audio/video lecture recordings;
- board-image batches associated with an existing classroom recording and lecture;
- course reference PDFs, including the one-shot `课程_` / `course_` marker flow and course/semester catalogue registration.

Recordings and Bilibili URLs collect course/lecture metadata and dispatch `course-notes-bilibili.yml`. Board images are archived under the matching lecture, but the current Stage-0 report explicitly marks image processing as deferred to M2; archiving does not yet mean that images are incorporated into generated notes. Course reference PDFs are retained immutably and parsed by the separate local MinerU workflow; selected textbook sections are consumed by the private lecture generator and are not translated as standalone textbooks.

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
