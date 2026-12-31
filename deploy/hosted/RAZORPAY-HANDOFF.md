# Cheetsheet Pro payment gateway handoff

**Public release stays on HOLD.** Registration is open. Generation, uploads and private libraries require an invitation. Pro checkout and wallet top-ups remain closed. This checklist does not change deployment settings.

## Start from the hosted version

The baseline is [PR #7](https://github.com/kvikash31iitk-lab/Cheatsheet/pull/7) on main, commit `79bc618`. Check for newer commits before starting. The hosted distribution uses [ordered patches](README.md) on a matching hosted source tree. Keep the desktop application separate. Check the manifest hashes before applying any patch. Skip changes that are already present.

- [Registration](public-registration/README.md) supersedes earlier instructions about closing account creation. A new account does not grant beta access.
- [Pro](pro-membership/README.md) supersedes the old top-up offer and sample invoice. The one-time ₹100 plan covers 1,000 additional video minutes for 30 days without automatic renewal. A completely unused term qualifies for a full refund request within seven days of payment.
- Invited users keep three free generations per day for videos up to 30 minutes and can use a personal Gemini or Groq key. Existing wallet balances remain usable with confirmation.

## First decision before website review

Check the applicable Razorpay merchant category. For **Individual / Unregistered**, [personal address verification](https://razorpay.com/docs/payments/business-types-kyc-documents/) and the [customer-facing website review](https://razorpay.com/docs/payments/dashboard/account-settings/business-website-details/) are separate steps. The [virtual office guide](https://razorpay.com/rize/blogs/virtual-office-company-registration-india) covers business registration. It does not confirm payment gateway acceptance for this category.

Keep the address decision open pending written clarification. Ask whether a documented office shared with other businesses is acceptable, whether regular use of the premises is required, which evidence is accepted, and which address appears on customer receipts. Check the actual business location against applicable disclosure requirements separately. Do not assume a mailing service qualifies.

## Before submission

1. Confirm the legal business name, publishable business address, dedicated support phone, hours and grievance contact with the merchant. Keep personal KYC documents, account details, credentials and private correspondence out of Git.
2. Check the public contact and policy pages against those approved details. Review pricing, digital delivery, refunds and the Pro invoice for consistency. Preserve the existing support form and email delivery.
3. Verify [reviewer access](razorpay-review/README.md) in a private session. Confirm the expiry, sample notes and Pro invoice. Describe the demo as read-only. Verify signed-out users cannot download samples. Share test credentials only through an approved private channel.
4. Run the [registration and hosted integration checks](public-registration/README.md) on a disposable hosted copy. Verify a new account has no generation permissions, invited users retain their plan options, registration is open and checkout is closed. Check that production preflight still reports `HOLD`.
5. Keep website submission, test integration and production activation separate. Use test mode for any approved integration work. Verify payment signatures, duplicate event handling, one-time activation and refunds before considering live payments.
