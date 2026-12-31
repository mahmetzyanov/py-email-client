import base64
import unittest
from email.message import EmailMessage
from email.mime.message import MIMEMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from parser_loader import load_parser_module


mail_parser = load_parser_module()


def encoded_word(text, charset):
    data = base64.b64encode(text.encode(charset)).decode("ascii")
    return "=?{}?B?{}?=".format(charset, data)


def make_message(text, subtype="plain", charset="utf-8"):
    message = EmailMessage()
    message["Subject"] = "Test"
    message.set_content(text, subtype=subtype, charset=charset)
    return message


class DecodeHeaderTests(unittest.TestCase):
    def test_decodes_common_charsets(self):
        cases = (
            ("Привет, мир", "utf-8"),
            ("Привет, мир", "windows-1251"),
            ("Привет, мир", "koi8-r"),
            ("Cafe latte", "utf-8"),
        )
        for text, charset in cases:
            with self.subTest(charset=charset):
                self.assertEqual(
                    mail_parser.decode_mime_header(
                        encoded_word(text, charset)
                    ),
                    text,
                )

    def test_unknown_charset_uses_fallbacks(self):
        # The label is bogus, but the payload is valid UTF-8 (or cp1251).
        utf8 = base64.b64encode("Привет".encode("utf-8")).decode("ascii")
        cp1251 = base64.b64encode("Привет".encode("windows-1251")).decode(
            "ascii"
        )
        self.assertEqual(
            mail_parser.decode_mime_header("=?x-unknown?B?{}?=".format(utf8)),
            "Привет",
        )
        self.assertEqual(
            mail_parser.decode_mime_header("=?x-unknown?B?{}?=".format(cp1251)),
            "Привет",
        )

    def test_missing_plain_and_malformed_values_do_not_raise(self):
        self.assertEqual(mail_parser.decode_mime_header(None), "")
        self.assertEqual(mail_parser.decode_mime_header(""), "")
        self.assertEqual(
            mail_parser.decode_mime_header("Просто текст"), "Просто текст"
        )
        for value in (
            "=?utf-8?Q?broken?=",
            "=?utf-8?B?!!!not-base64!!!?=",
            "=?no-such-charset?Z?abc?=",
            "=?utf-8?",
        ):
            with self.subTest(value=value):
                self.assertIsInstance(mail_parser.decode_mime_header(value), str)


class SanitizeTests(unittest.TestCase):
    def test_strips_ansi_and_control_characters(self):
        raw = (
            "Hello\x1b[31m red\x1b[0m!"
            "\x1b]0;window title\x07"
            "\x9b2JX"
            "\x07\x00\x7f\u202e\u200b"
            "\n\tEnd\r\nNext\rOld"
        )
        self.assertEqual(
            mail_parser.sanitize_terminal_text(raw),
            "Hello red!X\n\tEnd\nNext\nOld",
        )

    def test_keeps_unicode_printable_text(self):
        text = "Привет, мир! Кириллица и emoji: 😀"
        self.assertEqual(mail_parser.sanitize_terminal_text(text), text)

    def test_clean_inline_text_collapses_whitespace(self):
        raw = "  Hello\x1b[0m\n\t world  "
        self.assertEqual(mail_parser.clean_inline_text(raw), "Hello world")
        self.assertEqual(mail_parser.clean_inline_text(None), "")

    def test_ansi_osc_terminated_by_st(self):
        self.assertEqual(
            mail_parser.sanitize_terminal_text("a\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\b"),
            "alinkb",
        )

    def test_ansi_two_and_three_byte_escapes(self):
        self.assertEqual(
            mail_parser.sanitize_terminal_text(
                "A\x1b(Bold\x1bcReset\x1bD"
            ),
            "AoldReset",
        )


class HeaderParsingTests(unittest.TestCase):
    def test_decodes_and_sanitizes_headers(self):
        from_value = "{} <ivan@example.com>".format(
            encoded_word("Иван Иванов", "utf-8")
        )
        subject_value = encoded_word("Привет", "windows-1251")
        raw = (
            "From: {}\r\n"
            "To: bob@example.com\r\n"
            "Subject: {}\r\n"
            "Date: Wed, 31 Dec 2026 10:00:00 +0500\r\n"
            "\r\n"
        ).format(from_value, subject_value).encode("ascii")
        fields = mail_parser.parse_headers(raw)
        self.assertEqual(fields["sender"], "Иван Иванов <ivan@example.com>")
        self.assertEqual(fields["recipient"], "bob@example.com")
        self.assertEqual(fields["subject"], "Привет")
        self.assertEqual(fields["date_str"], "Wed, 31 Dec 2026 10:00:00 +0500")

    def test_missing_or_broken_headers_return_blanks(self):
        self.assertEqual(
            mail_parser.parse_headers(b""),
            {"sender": "", "recipient": "", "subject": "", "date_str": ""},
        )
        self.assertEqual(
            mail_parser.parse_headers(None),
            {"sender": "", "recipient": "", "subject": "", "date_str": ""},
        )
        fields = mail_parser.parse_headers(
            b"Subject: Hello \x1b[31mRed\x1b[0m\x07\r\n\r\n"
        )
        self.assertEqual(fields["subject"], "Hello Red")
        self.assertEqual(fields["sender"], "")


class ExtractBodyTests(unittest.TestCase):
    def test_plain_is_preferred_over_html(self):
        message = EmailMessage()
        message.set_content("Plain text wins")
        message.add_alternative(
            "<html><body><p>HTML text should lose</p></body></html>",
            subtype="html",
        )
        body, attachments = mail_parser.extract_body(message.as_bytes())
        self.assertEqual(body, "Plain text wins")
        self.assertFalse(attachments)

    def test_html_fallback_strips_scripts_and_styles(self):
        html = (
            "<html><head><style>STYLE_SHOULD_NOT_APPEAR</style>"
            "<script>SCRIPT_SHOULD_NOT_APPEAR</script></head>"
            "<body><p>Hello <b>world</b></p>"
            "<div>Second<br>line</div>"
            "<ul><li>One</li><li>Two</li></ul>"
            "<table><tr><td>Cell A</td><td>Cell B</td></tr></table>"
            '<p><a href="https://example.com/page">Example</a></p>'
            "</body></html>"
        )
        body, attachments = mail_parser.extract_body(
            make_message(html, subtype="html").as_bytes()
        )
        self.assertFalse(attachments)
        self.assertIn("Hello world", body)
        self.assertIn("Second\nline", body)
        self.assertIn("One\n\nTwo", body)
        self.assertIn("Cell A", body)
        self.assertIn("Cell B", body)
        self.assertIn("Example [https://example.com/page]", body)
        self.assertNotIn("SCRIPT_SHOULD_NOT_APPEAR", body)
        self.assertNotIn("STYLE_SHOULD_NOT_APPEAR", body)

    def test_html_links_and_entities(self):
        html = (
            '<p>Tom &amp; Jerry: '
            '<a href="https://example.com/a?x=1&amp;y=2">'
            "https://example.com/a?x=1&amp;y=2</a>, "
            '<a href="mailto:test@example.com">mail</a>, '
            '<a href="javascript:alert(1)">bad link</a></p>'
        )
        body, _ = mail_parser.extract_body(
            make_message(html, subtype="html").as_bytes()
        )
        self.assertIn("Tom & Jerry", body)
        self.assertIn("mail [mailto:test@example.com]", body)
        self.assertIn("bad link", body)
        self.assertNotIn("javascript:", body)
        # Anchor text already contains the URL: do not print it twice.
        self.assertEqual(
            body.count("https://example.com/a?x=1&y=2"), 1
        )

    def test_empty_plain_alternative_falls_back_to_html(self):
        message = MIMEMultipart("alternative")
        message.attach(MIMEText("", "plain", "utf-8"))
        message.attach(MIMEText("<p>Only HTML remains</p>", "html", "utf-8"))
        body, attachments = mail_parser.extract_body(message.as_bytes())
        self.assertEqual(body, "Only HTML remains")
        self.assertFalse(attachments)

    def test_bad_declared_charset_uses_fallback(self):
        raw = (
            b"Subject: charset test\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"Content-Transfer-Encoding: 8bit\r\n"
            b"\r\n"
            + "Привет".encode("windows-1251")
        )
        body, _ = mail_parser.extract_body(raw)
        self.assertEqual(body, "Привет")

    def test_unknown_charset_and_bad_base64_are_safe(self):
        payload = base64.b64encode("Привет".encode("windows-1251")).decode(
            "ascii"
        )
        raw = (
            "Subject: charset test\r\n"
            "MIME-Version: 1.0\r\n"
            "Content-Type: text/plain; charset=x-completely-unknown\r\n"
            "Content-Transfer-Encoding: base64\r\n"
            "\r\n"
            "{}\r\n"
        ).format(payload).encode("ascii")
        body, _ = mail_parser.extract_body(raw)
        self.assertEqual(body, "Привет")

        broken = (
            b"Subject: broken base64\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            b"!!!this-is-not-valid-base64!!!\r\n"
        )
        body, _ = mail_parser.extract_body(broken)
        self.assertIsInstance(body, str)
        self.assertTrue(body)

    def test_empty_and_malformed_messages_never_raise(self):
        cases = (
            None,
            b"",
            b"Subject: only headers\r\n\r\n",
            b"Subject: only headers\r\n",
            b"Subject: blank\r\n\r\n   \r\n\t\r\n",
            b"\x00\x01\x02\xff\xfe\xfd",
            b"not a mime message at all",
        )
        for raw in cases:
            with self.subTest(raw=raw):
                body, attachments = mail_parser.extract_body(raw)
                self.assertIsInstance(body, str)
                self.assertTrue(body)
                self.assertIsInstance(attachments, bool)

        self.assertEqual(mail_parser.extract_body(b"")[0], mail_parser.EMPTY_BODY)
        self.assertEqual(
            mail_parser.extract_body(b"Subject: x\r\n\r\n")[0],
            mail_parser.EMPTY_BODY,
        )

    def test_unclosed_script_and_malformed_html_are_safe(self):
        html = "<p>Hello <b>world</p></b><script>evil_forever"
        body, _ = mail_parser.extract_body(
            make_message(html, subtype="html").as_bytes()
        )
        self.assertIn("Hello world", body)
        self.assertNotIn("evil_forever", body)

    def test_terminal_control_sequences_are_removed_from_body(self):
        raw = (
            b"Subject: controls\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"Content-Transfer-Encoding: 8bit\r\n"
            b"\r\n"
            b"Safe\x1b[2J text\x07 here"
        )
        body, _ = mail_parser.extract_body(raw)
        self.assertEqual(body, "Safe text here")
        self.assertNotIn("\x1b", body)
        self.assertNotIn("\x07", body)


class AttachmentTests(unittest.TestCase):
    def test_attachment_with_filename_is_detected_not_shown(self):
        message = EmailMessage()
        message.set_content("See attached")
        message.add_attachment(
            b"binary data",
            maintype="application",
            subtype="octet-stream",
            filename="report.bin",
        )
        body, attachments = mail_parser.extract_body(message.as_bytes())
        self.assertEqual(body, "See attached")
        self.assertTrue(attachments)

    def test_text_attachment_is_not_used_as_body(self):
        message = EmailMessage()
        message.set_content("See attached HTML")
        message.add_attachment(
            "<b>ATTACHMENT-BODY-SHOULD-NOT-APPEAR</b>",
            subtype="html",
            filename="attachment.html",
        )
        body, attachments = mail_parser.extract_body(message.as_bytes())
        self.assertEqual(body, "See attached HTML")
        self.assertTrue(attachments)
        self.assertNotIn("ATTACHMENT-BODY-SHOULD-NOT-APPEAR", body)

    def test_attachment_only_message_has_placeholder(self):
        message = MIMEMultipart("mixed")
        part = MIMEText("<p>ATTACHMENT-ONLY</p>", "html", "utf-8")
        part.add_header(
            "Content-Disposition", "attachment", filename="only.html"
        )
        message.attach(part)
        body, attachments = mail_parser.extract_body(message.as_bytes())
        self.assertEqual(body, mail_parser.EMPTY_BODY)
        self.assertTrue(attachments)

    def test_attached_rfc822_message_is_not_unwrapped_into_body(self):
        outer = MIMEMultipart("mixed")
        outer.attach(MIMEText("Outer body", "plain", "utf-8"))
        inner = EmailMessage()
        inner["Subject"] = "Inner message"
        inner.set_content("INNER-SECRET-BODY")
        attached_message = MIMEMessage(inner)
        attached_message.add_header(
            "Content-Disposition", "attachment", filename="inner.eml"
        )
        outer.attach(attached_message)
        body, attachments = mail_parser.extract_body(outer.as_bytes())
        self.assertEqual(body, "Outer body")
        self.assertTrue(attachments)
        self.assertNotIn("INNER-SECRET-BODY", body)


if __name__ == "__main__":
    unittest.main()
