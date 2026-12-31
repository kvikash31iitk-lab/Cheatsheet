# Video generation with wallet credit

This release adds spending from an existing wallet to both single-video forms on the hosted Cheetsheet beta. Public release stays on HOLD. The invitation list, payment gateway, wallet top-ups and cloud backup settings stay unchanged.

## Rules for invited users

- The account has three free generations per day, shared across the existing formats and reset at midnight in India. A video up to and including 1,800 seconds qualifies. A pending free job reserves one slot. Cancellation and terminal failure return it.
- For a longer video or an extra generation, users can choose their own Gemini or Groq key, or confirm the wallet total. A personal key uses neither free allowance nor wallet credit. Provider usage limits and charges may still apply.
- Wallet pricing covers the entire video. At the current rates each started half hour costs ₹1 for notes or ₹2 for a book. For example, a 31-minute video costs ₹2 or ₹4. The preview quotes the price before submission. A user with enough credit must confirm it for that video and format.
- The worker checks the fetched duration, price, balance and free eligibility before charging. An unknown duration, a changed price or insufficient credit stops the payment. A retry reuses the debit. Cancellation or permanent failure returns the charge. The job page shows the result and the wallet lists transactions.
- No automatic switch to a paid method occurs. The beta can spend existing credit only.

## Hosted release procedure

Use a clean copy of the hosted distribution with the video queue, personal-key plan and office PDF fixes already present. The desktop root lacks the hosted worker. Match each file to the before hashes in `manifest.json` and keep original line endings. The SHA-256 of `choices.patch` is `8a2fbd16ad6cd2f1de34ab11fa18bc9bdc71a88a5557187159d6a56499cb2369`.

From the staged hosted root, set `RELEASE` to the absolute path of this release directory and run the following.

```sh
git -c core.autocrlf=false apply --check --whitespace=nowarn "$RELEASE/choices.patch"
git -c core.autocrlf=false apply --whitespace=nowarn "$RELEASE/choices.patch"
```

Verify all after hashes and regenerate the hosted distribution's CHECKSUMS before deployment. If the after hashes already match, skip patching.

1. In a disposable checkout with the hosted Python and web dependencies installed, place the three files from `qa/` in `tests/`. Run `python -B -m tests.test_video_plan` from the hosted root. This suite uses temporary SQLite, test balances, mocked provider calls and real PDF rendering.
2. Run `python tests/wallet_ui_check.py` with Playwright and Chromium available. Optionally point `TEST_CHROMIUM` at a local executable. This launches a loopback development server and tests both forms against mocked responses on mobile and desktop. Use a separate copy for the production build. In `web`, run `node_modules/.bin/tsc --noEmit --incremental false` and `npm run build`.
3. Preserve the invite-only configuration, including `FREE_BETA=1`, `DESKTOP_MODE=0`, `VIDEO_BILLING=free` and identical invitation lists. Keep `VIDEO_FREE_PLAN=1`, `ALLOW_GEMINI_BYOK=1`, `ALLOW_GROQ_BYOK=1` and the existing encrypted personal-key configuration on API and worker. Add `VIDEO_WALLET=1` on both. Keep gateway credentials and personal keys out of the release.
4. Drain pending jobs, back up the database, source and web build, then stop admissions and the old worker. Deploy the matched source and web build. Start the API first to add nullable integer `video_tasks.wallet_quote_paise`, followed by the updated worker and web service.
5. Run `python scripts/phase1_preflight.py`. Expect configuration PASS and live gates HOLD. Verify `/api/public/pricing`, the invited account's `/api/me`, wallet history, anonymous sign-in redirects, both preview lengths and worker readiness. Compare the ledger and free allowance before and after previewing.

## Integration and rollback

For both `/api/generate` and `/api/new/generate`, omit paid options for a free job. A personal job uses `X-Video-Key`, `personal_provider` and `personal_consent`. A wallet job requires `wallet_quote_paise` from the preview, `wallet_consent=true` and a unique `Idempotency-Key` reused on transport retry. Keep the two options mutually exclusive. Never log personal keys.

For rollback, stop new admissions. Drain or cancel outstanding wallet and personal jobs with the matching worker and reconcile refunds first. Restore the prior sources, checksums and web build, and remove the new wallet switches from both services. Keep the nullable column and current ledger. Start the previous services and repeat access, health and HOLD checks.
