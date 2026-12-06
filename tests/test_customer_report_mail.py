from contextlib import nullcontext
from email import policy
from email.parser import BytesParser
import unittest
from unittest.mock import Mock, patch

import customer_report_mail as report_mail
from info_mail import InfoMailError, MailboxSettings


class ReportMailTests(unittest.TestCase):
    def setUp(self):
        self.settings = MailboxSettings("info@example.org", report_mail.mail.MAIL_HOST, 993, "SSL/TLS", "INBOX", "Sent")
        self.client = Mock()
        mailbox = patch.object(report_mail.info_mail, "_open_mailbox", return_value=nullcontext(self.client))
        mailbox.start()
        self.addCleanup(mailbox.stop)
        self.pdf = b"%PDF-1.4\ncustomer report"
        self.client.append.return_value = ("OK", [])

    def message(self, recipient=""):
        return report_mail.mail.pdf_message(self.settings.email_address, recipient, "Timmar", "Hej!", "Timmar å.pdf", self.pdf)

    def test_suggestions_use_only_recent_recipient_headers(self):
        self.client.select.return_value = ("OK", [b"302"])
        self.client.fetch.return_value = ("OK", [
            (b"153", b"To: Prior <alex@example.org>\r\n"), b")",
            (b"302", b"To: Alex <alex@example.org>\r\nCc: Anna <a@example.org>\r\nFrom: other@example.org\r\n")
        ])
        self.assertEqual(report_mail.recent_recipients(self.settings, "test"),
                         [("Alex", "alex@example.org"), ("Anna", "a@example.org")])
        self.client.select.assert_called_once_with('"Sent"', readonly=True)
        self.client.fetch.assert_called_once_with("153:302", "(BODY.PEEK[HEADER.FIELDS (TO CC)])")

    def test_webmail_draft_contains_preview_pdf_without_sending(self):
        self.client.list.return_value = ("OK", [b'(\\HasNoChildren) "." "Drafts"',
                                                 b'(\\Drafts) "." "INBOX.Utkast"'])
        with patch.object(report_mail.mail, "deliver_message") as delivery:
            folder = report_mail.submit(self.settings, "test", self.message(), draft=True)
        self.assertEqual(folder, "INBOX.Utkast")
        dest, flags, _, data = self.client.append.call_args.args
        self.assertEqual((dest, flags), (b'"INBOX.Utkast"', r"(\Draft \Seen)"))
        message = BytesParser(policy=policy.default).parsebytes(data)
        self.assertIsNone(message["To"])
        part, = message.iter_attachments()
        self.assertEqual((part.get_filename(), part.get_payload(decode=True)), ("Timmar å.pdf", self.pdf))
        delivery.assert_not_called()

    def test_unknown_folder_does_not_append_and_interrupted_append_does_not_retry(self):
        self.client.list.return_value = ("OK", [b'(\\Sent) "/" Sent'])
        with self.assertRaisesRegex(ValueError, "папку"):
            report_mail.submit(self.settings, "test", self.message(), draft=True)
        self.client.append.assert_not_called()
        self.client.list.return_value = ("OK", [b'() "/" Drafts'])
        self.client.append.side_effect = InfoMailError("closed")
        with self.assertRaisesRegex(ValueError, "Перед повтором"):
            report_mail.submit(self.settings, "test", self.message(), draft=True)
        self.client.append.assert_called_once()

    def test_direct_delivery_distinguishes_sent_copy_failure(self):
        self.client.append.return_value = ("NO", [])
        msg = self.message("client@example.org")
        with patch.object(report_mail.mail, "deliver_message", return_value=("sent", "")) as delivery:
            result = report_mail.submit(self.settings, "test", msg, draft=False)
        delivery.assert_called_once_with(msg, "test", "info@example.org", "client@example.org")
        self.assertIn("Loopia приняла письмо", result)
        self.assertEqual(self.client.append.call_args.args[0], '"Sent"')
