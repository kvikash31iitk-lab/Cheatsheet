# Cheetsheet hosted video plan

This change targets the deployed beta source with `api/video_queue.py` and `api/video_worker.py`. GitHub main at `3f46099` and the older desktop app lack this queue. Applying this patch directly to either would miss the worker that enforces the limit.

## What changes

- At most three free generations per invited account per IST calendar day, across all existing shared generation formats including books, documents and articles. The 30-minute ceiling applies only to videos. These settings supersede per-format and unlimited beta allowances while the feature is on. Existing account checks, hourly caps and source restrictions still apply.
- A pending job reserves one slot. Errors and cancellations release it. Successful jobs and pending retries stay on the day of submission. Personal jobs use no free slots or wallet balance. A user can also explicitly choose a personal key for shorter videos.
- Both video workflows offer Gemini Flash Lite and Groq GPT-OSS 120B independently. Each requires explicit consent. The personal key applies to note authoring only. Source retrieval, transcription and rendering remain on Cheetsheet. Long transcripts can require multiple calls and can exceed a provider’s free quota. Groq processes smaller sections and spaces calls one minute apart.
- Preview checks the matching YouTube player's length and falls back to downloader metadata. Set the API's `YTDLP_PROXY_URL` to the existing YouTube relay, as on the worker. An unknown duration cannot authorize free generation. The worker independently checks the video before ingestion and again before authoring.

## Release controls

The two personal-key options are off by default. The implementation alone does not establish provider approval. Google restricts credential sharing and consumer use, excludes apps likely to be accessed by minors, and requires paid service in the EEA, Switzerland and UK. A checkbox by itself does not establish eligibility. Groq permits authorized users and app integrations subject to its agreement and acceptable use policy. Do not rotate, pool or share keys between customers. Confirm the audience, regional eligibility, consent and data handling before activating an option.

Read [Gemini terms](https://ai.google.dev/gemini-api/terms), [Google API credentials](https://developers.google.com/terms#b_confidential_matters), [Groq agreement](https://console.groq.com/docs/legal/services-agreement) and [Groq acceptable use](https://console.groq.com/docs/legal/ai-policy).

## Deployment notes

1. Start with a private staging copy of the hosted code. The patch preserves the mixed line endings on the VPS. Verify the file hashes against `manifest.json`. Run `git apply --check cheetsheet-video-plan.patch` and then `git apply cheetsheet-video-plan.patch`. The ZIP contains the equivalent changed files for review. It contains no runtime configuration or user data.
2. Install updated Python dependencies. Run `python -m tests.test_video_plan` from the project root, then `npm ci` and `npm run build` under `web`. The standalone suite uses an isolated SQLite database and mocked providers.
3. Use the same configuration in the API and worker. Keep the existing `FREE_BETA=1` and worker `REQUIRE_HOSTED_AI=1`. Set `VIDEO_FREE_PLAN=1` for the shared allowance. Enable each approved option independently with `ALLOW_GROQ_BYOK=1` or `ALLOW_GEMINI_BYOK=1`. Supply one randomly generated Fernet key to both units with `LoadCredential=video-key:/etc/cheatsheet/video-key` from a root-only file. A local process outside systemd can use `VIDEO_KEY_ENCRYPTION_KEY`. Never put that value in the web client, repository or logs. Invalid or absent encryption configuration hides both personal options.
4. Require HTTPS. Redact `X-Video-Key` and middleware copies from all request tracing, error reports and reverse proxy logs. Do not cache these requests. The server accepts the key in that header only. Encrypted records bind the job, account and provider. The worker deletes the active ciphertext on completion, cancellation or terminal failure. Credentials expire after six hours, with periodic cleanup by the worker. Account for database backup retention separately.
5. Drain old workers before rollout. Back up the database and code. Start the updated API first to add the three nullable video task columns, then the matching worker and web build. Ensure no old workers can accept personal jobs. Verify both providers with consenting test accounts before public use. Test wrong keys, retries and cancellation without logging any key.
6. To roll back, stop admissions and drain or cancel personal jobs before restoring the previous worker. Disable the switches on both services. Existing nullable columns can remain. A worker without the new routing logic must never process a pending personal job.
