import html as html_lib
import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
import re
import smtplib

from app.services.email.base import EmailProvider

logger = logging.getLogger(__name__)


def html_to_text(html: str) -> str:
    """A plain-text version of an email. Mail with only an HTML body scores
    worse with spam filters, and some clients can't show HTML at all."""
    text = re.sub(r"(?is)<(style|script|head)\b.*?</\1>", "", html)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|h[1-6]|li|table)>", "\n", text)
    text = html_lib.unescape(re.sub(r"<[^>]+>", "", text))
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


class SMTPEmailProvider(EmailProvider):
    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        from_name: str,
        from_email: str,
        use_tls: bool = True,
    ):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.from_name = from_name
        self.from_email = from_email
        self.use_tls = use_tls

    async def send(self, to: str, subject: str, html: str) -> bool:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = formataddr((self.from_name, self.from_email))
        msg["To"] = to
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=self.from_email.rpartition("@")[2])
        # Plain first: clients show the last part they can render.
        msg.attach(MIMEText(html_to_text(html), "plain", "utf-8"))
        msg.attach(MIMEText(html, "html", "utf-8"))

        try:
            with smtplib.SMTP(self.host, self.port, timeout=15) as server:
                if self.use_tls:
                    server.starttls()
                server.login(self.user, self.password)
                server.sendmail(self.from_email, [to], msg.as_string())
            logger.info("email_sent", extra={"to": to, "subject": subject})
            return True
        except Exception:
            logger.exception("email_send_failed", extra={"to": to, "subject": subject})
            return False
