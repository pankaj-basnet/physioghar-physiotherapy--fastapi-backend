from email import message_from_string
from unittest.mock import patch

from app.services.email.smtp import SMTPEmailProvider, html_to_text


def test_html_to_text_keeps_the_code_and_drops_markup():
    html = "<html><head><style>p{color:red}</style></head><body><p>Your code</p><div>123456</div></body></html>"
    assert html_to_text(html) == "Your code\n123456"


async def test_send_builds_a_text_and_html_message():
    provider = SMTPEmailProvider("smtp.test", 587, "u", "p", "Sahayatri Physio", "from@example.com")

    with patch("app.services.email.smtp.smtplib.SMTP") as smtp:
        assert await provider.send("to@example.com", "Hi", "<p>Your code</p><p>123456</p>")

    raw = smtp.return_value.__enter__.return_value.sendmail.call_args.args[2]
    msg = message_from_string(raw)
    assert msg["From"] == "Sahayatri Physio <from@example.com>"
    assert msg["Date"]
    assert msg["Message-ID"].endswith("@example.com>")
    types = [p.get_content_type() for p in msg.get_payload()]
    assert types == ["text/plain", "text/html"]
    assert "123456" in msg.get_payload()[0].get_payload(decode=True).decode()
