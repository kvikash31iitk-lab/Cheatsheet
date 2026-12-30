# Gemini overload recovery

The application in this repository retries busy Gemini requests in `bot/author.py`
and resumes saved sections in `api/main.py`. It needs no patch step.

The separate hosted distribution uses `api/video_queue.py` to schedule retries.
`gemini-overload-recovery.patch` records the corresponding changes deployed to
that distribution. It includes the queue changes and belongs only on a matching
hosted source tree that predates the fix.

Before building an older hosted release, run `git apply --check <path-to-patch>`
in its source tree. If the check succeeds, use `git apply <path-to-patch>` and
include the three changed Python files in the release. If the reverse check
(`git apply --reverse --check <path-to-patch>`) succeeds, the fix is already
present. If neither check succeeds, reconcile the changes against that version
before deploying.
