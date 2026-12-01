#!/usr/bin/env python3
"""Feishu course lane: Bilibili links and recordings -> course-notes pipeline.

Runs as the course-only intake handler from feishu-inbox.yml. It claims:
  - text messages containing Bilibili links (www.bilibili.com / b23.tv)
  - audio/video file messages (mp3/m4a/aac/wav/flac/ogg/opus/mp4/mov/mkv/webm)
  - image messages, assigned to a course/lecture and stored under inbox/.../board/
  - course reference PDFs prefixed with 课程_ or course_, archived immutably under books/<book-id>/ and indexed by course + semester

This runner does not perform general textbook translation. Course reference PDFs
are retained and parsed locally as source material that lecture notes may cite.

Interaction protocol:
  - recordings/Bilibili: course + lecture, then one lecture title
  - board images: send one or more image messages, answer course + lecture once,
    keep sending images, then send “结束板书上传” to close the batch.
  Board images never ask for per-image or per-lecture titles; the existing
  lecture.yaml is the source of lecture metadata.

State lives in the PRIVATE course-notes-inbox repo:
  incoming/feishu_course_state.json   (Contents API, commit message [skip ci])
Dispatch target: dryink965/pipeline-runner course-notes-bilibili.yml.

Privacy: no lecture content and no titles are printed to the (public) runner
logs; only state transitions. Everything the user sees happens in Feishu.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse
