import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
import notify


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.sent = Mock()
        self.lookup = Mock(return_value=False)
        self.record = dict(reference="CS-0000000000000001", subject="Notes or delivery",
                           email="student+test@example.org", created="2026-12-31T10:00:00.000Z",
                           message="Check my PDF ₹2\nBcc: independent@example.org")
        self.write()

    def write(self):
        (self.root / "CS-0000000000000001.json").write_text(json.dumps(self.record))

    def run_delivery(self, t=100):
        return notify.dispatch(self.db, self.root, "test", t, self.sent, self.lookup)

    def test_delivery_once(self):
        self.assertEqual(self.run_delivery(), (1,0))
        self.assertEqual(self.run_delivery(2000), (0,0))
        self.sent.assert_called_once()
        msg = self.sent.call_args.args[0]
        self.assertEqual(str(msg["To"]), notify.BOX)
        self.assertIsNone(msg["Bcc"])
        self.assertEqual(str(msg["Reply-To"]), self.record["email"])
        self.assertIn("₹2", msg.get_content())
        with patch.object(notify.smtplib, "SMTP_SSL") as smtp:
            client = smtp.return_value.__enter__.return_value
            client.send_message.return_value = {}
            notify.deliver(msg, "test")
            client.send_message.assert_called_once_with(msg,from_addr=notify.BOX,to_addrs=[notify.BOX])

    def test_retry_after_error(self):
        self.sent.side_effect=[TimeoutError(),None]
        self.assertEqual(self.run_delivery(), (0,1))
        self.assertEqual(self.run_delivery(140), (0,0))
        self.assertEqual(self.run_delivery(161), (1,0))
        self.assertEqual(self.run_delivery(300), (0,0))
        self.assertEqual(self.sent.call_count,2)

    def test_interrupted_after_send(self):
        self.sent.side_effect=TimeoutError()
        self.assertEqual(self.run_delivery(), (0,1))
        self.lookup.return_value=True
        self.assertEqual(self.run_delivery(161), (1,0))
        self.sent.assert_called_once()

    def test_reject_headers(self):
        self.record["email"] += "\r\nCc: another@example.org"
        self.write()
        self.assertEqual(self.run_delivery(), (0,1))
        self.sent.assert_not_called()

    def test_mismatched_file(self):
        self.record["reference"]="CS-0000000000000002"
        self.write()
        self.assertEqual(self.run_delivery(), (0,1))
        self.sent.assert_not_called()


if __name__=="__main__":
    unittest.main()
