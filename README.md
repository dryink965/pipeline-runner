# Pipeline runner

This public repository hosts GitHub Actions runners for two separate private workflows: course-material intake and textbook intake/build. Private source files, original PDFs, MinerU outputs, translation Markdown, and manifests remain in their respective private repositories.

## Responsibilities

- `.github/workflows/feishu-inbox.yml` — course-only Feishu intake heartbeat for Bilibili links, lecture recordings, board images, and explicitly identified course reference PDFs. Course materials are stored in the private `course-notes-inbox` repository.
- `.github/workflows/feishu-textbook-inbox.yml` — textbook Feishu intake on a self-perpetuating 10-minute heartbeat (workflow_dispatch rearm loop; GitHub schedule events stopped firing for this repository). It checks out `textbook-translation-automation/book-inbox` with `RUNNER_PAT`, runs the private repository's `scripts/feishu_inbox.py`, and commits parsed outputs plus intake state back to that private branch. Original PDFs are archived as private GitHub Release assets; the public runner log suppresses filenames, message IDs, MinerU output, and extracted content.
- `.github/workflows/build-pdf.yml` — manually dispatched PDF compiler/publisher. It builds from the private textbook repository, writes the validated PDF and build metadata back to `book-inbox`, and publishes the configured translation package to the V3 site.
- `.github/workflows/course-notes-bilibili.yml` — acquires Bilibili/Feishu media, writes `lecture.yaml`, archives the source, and runs Stage 0 ingestion/transcription.
- `.github/workflows/course-textbook-parse.yml` — locally parses course/semester reference books with MinerU Basic. This is separate from the general textbook translation pipeline.
- `scripts/feishu_course_intake.py` and `scripts/parse_course_textbooks.py` — course-only intake and reference-book parsing scripts.

## Privacy and execution boundaries

The runner repository contains workflow definitions, not textbook data. The textbook intake workflow executes the scripts checked out from the private textbook repository; it does not copy those scripts or the private book into this public repository. The compiler likewise reads from the private repository and pushes its output back there. GitHub Secrets provide access tokens and Feishu credentials; no secret values or book content should be printed in public logs.

The course Feishu lane and textbook Feishu lane are separate workflows with separate private destinations and state.

## Course material intake

The Feishu course lane supports:

- Bilibili video URLs;
- audio/video lecture recordings;
- board-image batches associated with an existing classroom recording and lecture;
- course reference PDFs, via the one-shot `课程_` / `course_` text marker flow (filename prefixes intentionally not recognized) and course/semester catalogue registration.

Recordings and Bilibili URLs collect course/lecture metadata and dispatch `course-notes-bilibili.yml`. Board images are archived under the matching lecture, but the current Stage-0 report explicitly marks image processing as deferred to M2; archiving does not yet mean that images are incorporated into generated notes. Course reference PDFs are retained immutably and parsed by the separate local MinerU workflow; selected textbook sections are consumed by the private lecture generator and are not translated as standalone textbooks.

## Required GitHub Actions secrets

- `RUNNER_PAT` — read/write access to the private textbook repository (including private Releases), plus dispatch access for runner workflows.
- `FEISHU_APP_ID` and `FEISHU_APP_SECRET` — Feishu bot authentication.
- `MINERU_API_TOKEN` — remote MinerU parsing for newly received general textbooks.
- `INBOX_TOKEN` — read/write access to the private `course-notes-inbox` repository.
- `AGENT_TOKEN` — read/write access to `private-course-notes-agent` for the course production workflow.
- `SITE_REPO_TOKEN` — access to `course-notes-site-v3` for textbook translation publication.
- `SITE_TOKEN` — access required by the optional course-notes site publishing step.

Secrets are injected only by GitHub Actions and must never be committed or printed.

## Polling schedules

- Course intake: `.github/workflows/feishu-inbox.yml` uses its self-perpetuating 15-minute heartbeat. Stop it with `rearm=false` or disable that workflow.
- Textbook intake: `.github/workflows/feishu-textbook-inbox.yml` uses a self-perpetuating 10-minute heartbeat (each run dispatches its successor first; stop with `rearm=false` or disable the workflow). It safely skips work until `RUNNER_PAT`, Feishu credentials, and `MINERU_API_TOKEN` are configured.

## Validation

Run the unit tests with:

```bash
python -m unittest discover -s tests -v
```

The workflow static-check job validates Python compilation, tests, and YAML structure on pull requests.

