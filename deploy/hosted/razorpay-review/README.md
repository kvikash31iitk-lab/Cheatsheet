# Refunds and reviewer access

This hosted release follows [support mail](../support-mail/README.md). Public sign-up and payment collection stay on HOLD. No payment gateway is active. The site describes a future seven-day window for refunding unused purchased credit. Duplicate payments and missing credit are reviewed separately. The existing automatic reversal for a failed or cancelled job is unchanged.

## Install and test

1. Compare the hosted tree with the before hashes in `manifest.json`. From that tree, check and apply `review.patch` with `git apply --check` and `git apply`. Check every after hash. Include the two binary sample files under `web/reviewer-assets` in the deployment manifest. Keep these files outside the public directory.
2. In a disposable copy, build the Next app under `web` with `APP_ENV=production`, `DESKTOP_MODE=0`, `FREE_BETA=1` and `INTERNAL_API_BASE=http://127.0.0.1:37639`. From the parent of `web`, run `python /path/to/check_review.py` with Playwright and Chromium installed. Optionally set `TEST_CHROMIUM` to the browser executable. Ports 37638 and 37639 must be free. Test credentials and prices are local. The test covers the private login, quote, responsive layouts, downloads, expired and revoked access, rate limiting and application gates.
3. The patch already contains both PDFs. For edits, run `make_samples.py` from the hosted web directory on Windows with ReportLab, pypdf, Arial, Georgia and the existing wordmark. Verify both PDFs and refresh the patch and manifest after edits. The buyer and top-up are fictional. This sample does not establish tax treatment or represent a real payment.
4. Build separately for production. Back up source, checksums and the web build. Preserve the invite list, payment flags, proxy host and trusted X-Real-IP handling. Use one Next.js server process. Its session and rate-limit maps reset on restart. A multi-process deployment would need shared state.

## Grant and revoke a review

- With the secure configuration parent already in place, run `issue_review.py` as the VPS administrator once. It creates a new private directory, refuses to overwrite existing credentials and issues a 30-day sample login. Never commit the generated directory or paste its contents into logs or tickets.
- Install the supplied `review.conf` as a drop-in for the hosted web service. The web service receives a password verifier through systemd. Only the administrator should read the separate handoff file. Reload systemd and restart the web service. Keep the web process behind the TLS proxy.
- Use the private test account fields in the merchant dashboard to share credentials when requested. The sign-in path is `/review` and is linked from `/login`. Explain that the reviewer can compare current prices and inspect fictional samples. There is no checkout, account creation or access to application records. The session lasts at most 30 minutes. Account expiry is checked on every download.
- Verify that anonymous downloads fail. Sign in, compare both PDF hashes against the manifest, check restricted pages still redirect to login and sign out. Confirm downloads fail again. Run the hosted preflight and confirm PASS and HOLD.
- To withdraw access early, remove only this drop-in, reload systemd and restart the web service. Verify that the review page says access is closed. To rotate, securely retire the old private directory and issue a new one, then reinstall the drop-in and restart. Revoke access when the review finishes.
- To roll back the release, withdraw access and restore the saved web source, checksums and build together. Leave support records, invitation settings and wallet data untouched.
