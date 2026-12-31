# Public account registration during the private beta

This hosted update follows [Cheetsheet Pro](../pro-membership/README.md). The application and the payment gates stay on HOLD.

Anyone with a verified Google identity can register at /register. Sign-in creates or reuses an account. A person without an invitation sees confirmation and can sign out. These sessions have no beta permission. Generations, uploads, the library, wallet, admin tools and private APIs continue to require an invitation. Reviewer access remains separate.

Only the trusted Google callback can register an account. The web service checks the verified identity and the API binds the email to one Google subject. Suspensions and conflicts still block registration. Registration grants no referral reward, Pro entitlement or administrator status. A new invitation requires a new sign-in.

## Deployment

- Apply registration.patch to the matching hosted version. Check the before and after file hashes in manifest.json. Include the changed paths in the hosted checksums. There is no new database schema.
- Keep the existing beta invitations and all release flags. Set PUBLIC_REGISTRATION=1 on the web build, web service and API service. Keep FREE_BETA=1, DESKTOP_MODE=0 and production billing held. Install the registration.conf drop-in for the web and API services only. Keep the internal identity endpoint inaccessible from the public internet.
- Preserve the current files, previous build, database and configuration. Build separately, check the idle queue and run preflight before switching the API and website. Confirm the configuration passes, live gates are on HOLD, the reviewer area remains isolated and checkout stays closed.
- To close registration again, withdraw the registration drop-ins, reload the service manager and restart the API and website. Restore the prior site build and public copy together so it no longer advertises registration. Retain registered accounts and the original invitation list. No automated notification or invitation is sent.

## Tests

Use the isolated hosted checkout and test prerequisites from the Pro release. Copy the Python test files in qa into tests. Run python -B -m tests.test_video_plan and node tests/check_registration.cjs from the hosted root. The callback tests use synthetic profile data. The integration suite uses a temporary SQLite database.

Build the local website with PUBLIC_REGISTRATION=1 and the Pro local test settings. Run python tests/check_info.py and python tests/check_review.py one at a time. Verify the public Google redirect and callback configuration independently. A real Google sign-in is needed to verify external consent and account creation end to end.
