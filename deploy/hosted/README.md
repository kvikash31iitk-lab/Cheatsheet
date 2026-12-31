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

## Hosted video plan

[Video plan release and tests](video-plan/README.md) apply to the hosted distribution after the Gemini recovery patch. The release adds shared daily limits, a 30-minute video check and individually selectable Gemini and Groq keys for note generation.

## Wallet payments for videos

[Wallet release and tests](video-wallet/README.md) add confirmed spending from existing credit alongside free and personal-key generation on the invited beta. Public release remains on HOLD.

## Merchant information pages

[Hosted pages and verification](merchant-pages/README.md) cover pricing, digital delivery, policies and the private support inbox. Public release and payment collection remain on HOLD.

## Support email

[Contact form delivery](support-mail/README.md) adds Hostinger notifications for new support requests, with local receipt storage and retry checks.

## Paid credit refund policy and review

[Reviewer access and checks](razorpay-review/README.md) document the seven-day policy, temporary sign-in and fictional samples. Public registration and real top-ups stay on HOLD.

## Cheetsheet Pro

[Pro membership and verification](pro-membership/README.md) cover the 30-day plan, extra video minutes, free allowance, personal keys and updated sample invoice. Public release and real payment collection remain on HOLD.

## Public registration

[Google registration and verification](public-registration/README.md) opens account creation. Generation still requires an invitation and checkout remains closed.
