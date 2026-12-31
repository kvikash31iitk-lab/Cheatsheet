# Cheetsheet Pro on the hosted private beta

This update follows [the reviewer login](../razorpay-review/README.md). It changes the hosted Python service, worker and Next.js site. The desktop application stays independent. Keep public registration and live payment collection on HOLD.

## Product

- A single payment of ₹100 covers 30 days from activation. The term includes 1,000 additional video minutes. The plan does not renew automatically. Unused minutes expire.
- Three free generations per day remain shared across formats and reset at midnight IST. Eligible videos up to and including 30 minutes use an available free slot before Pro. Personal Gemini and Groq keys still work independently of free or Pro usage. Pro and personal-key videos have a three-hour ceiling.
- Each Pro submission reserves the confirmed number of minutes, rounding up once per video. The worker verifies the complete video length before generation. A mismatch releases the reservation. The same job retains its reservation across retries. A cancellation or terminal failure restores minutes to the original term. Successful jobs consume the reservation once.
- A full refund can be requested within seven days of payment for an entirely unused term. Investigate payment and delivery errors separately. Support receives these enquiries through the existing contact system. The form label maps to the existing mail subject so older receipts remain compatible.
- Existing wallet credit remains usable with explicit confirmation and its original pricing. Top-ups stay closed. There is no balance conversion. The account link still uses the protected /wallet path.

## Installation

1. Compare the starting tree against the before hashes in manifest.json and confirm the API, worker and site have matching invite restrictions. Check disk space, make a private backup of the database and preserve the release including the web build.
2. Check and apply pro.patch at the matching hosted source root with git apply. Compare the after hashes, including the private sample invoice. Refresh the hosted CHECKSUMS. No customer information or secrets belong in this package.
3. Build the hosted website with the existing production dependencies, private beta settings and internal pricing API. The service user needs access to the same reviewer verifier as before. Keep the original support inbox, notifier and invite configuration.
4. Run preflight, confirm the queues are idle and stop the web, API and worker services for the coordinated update. Start the API first. SQLAlchemy creates pro_memberships and pro_uses at startup. This change adds two tables and leaves the previous columns untouched. Start the worker and web service after API readiness.
5. Check pricing, both generation forms, the private account page, PDFs, anonymous restrictions and sign-out. Check balances and invites are unchanged, the worker is healthy, Pro checkout reports closed and the release gates report HOLD. Roll back the application and the web build together if a check fails. Preserve the database, membership history and wallet records.

## Verification

Copy qa into tests in a disposable hosted tree. Run python -B -m tests.test_video_plan there. It uses only a temporary SQLite database, synthetic users and payment responses, mocked AI calls and real PDF rendering. Run python tests/wallet_ui_check.py from the same directory for both generation forms. It starts a loopback development server with a separate build directory.

For the public and reviewer tests, build a separate local Next.js production copy under web with FREE_BETA=1, APP_ENV=production, DESKTOP_MODE=0 and INTERNAL_API_BASE=http://127.0.0.1:37639. From its parent run python tests/check_review.py and python tests/check_info.py in sequence. The scripts require Playwright, Chromium and Node. TEST_CHROMIUM may point to a local browser. Both suites use isolated temporary records and loopback pricing. Run make_samples.py from the hosted web directory on Windows with ReportLab, pypdf, Arial and Georgia to regenerate the illustrative files.

## Checkout boundary

The new endpoints accept only an explicitly configured test checkout in an isolated development or test installation. Set PRO_CHECKOUT=test with test credentials supplied privately, APP_ENV=development or test, FREE_BETA=1, VIDEO_FREE_PLAN=1 and DESKTOP_MODE=0. Keep real users and production provider resources out of this environment. There is no live checkout switch in this release.

The API determines the INR amount and stores a user-bound order. It verifies the payment signature and fetches the matching captured payment before opening a term. Replaying a valid confirmation cannot add a second term. A new term requires expiry or full use with no pending reservations. The reviewer demo cannot create orders or jobs.

Before enabling real payments in a future release, confirm merchant approval, test Razorpay with issued test credentials and complete payment and refund reconciliation including missed callbacks. Do not represent the simulated tests as real transactions.
