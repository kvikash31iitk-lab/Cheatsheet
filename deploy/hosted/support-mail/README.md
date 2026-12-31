# Contact form delivery

This release follows [merchant pages](../merchant-pages/README.md) on the hosted distribution. The public form still stores a private JSON receipt before showing the visitor the reference. The new worker sends a copy to contact@cheetsheet.tech through Hostinger. The visitor's address is unverified and used for Reply-To only. No visitor receives an automated message. Keep the invitation gate and payment configuration unchanged.

## Deploy the notifier

1. Use the existing private form spool at `/var/lib/cheetsheet-support` owned by the site user with mode 0700. Review any backlog before first enablement. The worker processes all valid receipts without a delivery record.
2. Place the mailbox credential in `/etc/cheatsheet/support-mail/smtp` using a root-owned 0700 directory and 0600 file. The systemd service receives it through LoadCredential. Never put mailbox credentials in the website, repository or logs.
3. On Linux run `python3 -B -m unittest test_notify` from this directory. The tests use synthetic files and mocked mail transports. Install `notify.py` under `/usr/local/lib/cheetsheet-support-mail/` and the two unit files under `/etc/systemd/system/`, all root-owned and mode 0644. Validate both units with systemd-analyze verify. Reload units, start the service once and enable the timer with `systemctl enable --now cheetsheet-support-mail.timer`.
4. Check each before hash in manifest.json against a clean, staged hosted copy. Use `git -c core.autocrlf=false apply --check --whitespace=nowarn /path/to/contact.patch`, then apply without --check. Confirm after hashes and refresh CHECKSUMS. Build the web service and retain rollback copies. The patch adds the support address and discloses email delivery on the privacy page.
5. Verify the public site, run the hosted preflight and confirm that live gates remain HOLD. Submit a test with a unique marker and compare its reference with the actual inbox message. The submit confirmation proves storage only.

## Operations

- The timer runs about every 30 seconds. Delivery status is kept separately in `/var/lib/cheetsheet-mail-delivery/receipts.sqlite3`. Keep this file when upgrading to avoid resending old mail. Watch the service journal for failed attempts. After an ambiguous result, the worker checks the exact Message-ID in the inbox before retrying. SMTP cannot guarantee exactly-once delivery.
- If the password changes, securely update the service credential at the same time. New invocations pick it up. Review service availability before the mailbox plan expires. If mail is unavailable, the local form spool remains accessible to the operator.
- To pause, stop and disable the timer. Preserve the receipt database and support files. Roll back the two page files, checksums and web build together if necessary. Consider mailbox copies as well as spool files when handling deletion requests.
