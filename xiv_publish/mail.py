"""Sending mail: the transport, and nothing else.

The service that shows a paper is not the thing that sends mail about it.  This
module is here, in the tool, because sending is an outward-facing act with
credentials and a deliverability story attached: the message has to leave through
the host SPF authorises and the host that holds the DKIM key, or it is not
delivered at all.  A preview server that shows PDFs should not have to know that.

Configuration comes from the environment and nothing else; there are no defaults
for the password or the certificate, because a fallback there would be a way to
send mail that looks fine and lands in a spam folder.
"""
from __future__ import annotations

import base64
import email.utils
import os
import secrets
import smtplib
import socket
import ssl
import datetime


class MailError(RuntimeError):
    """Sending failed, or was never configured.  The message says which."""


DEFAULTS = {
    "SMTP_HOST": "mailx.thebird.nl",
    "SMTP_PORT": "587",
    "SMTP_USER": "xivpub",
    "SMTP_HELO": "preview.biohackrxiv.org",
}


def config():
    """Connection settings: only the harmless ones have defaults."""
    values = {key: os.environ.get(key, default) for key, default in DEFAULTS.items()}
    values["SMTP_PASSWORD"] = os.environ.get("SMTP_PASSWORD", "")
    values["SMTP_CA"] = os.environ.get("SMTP_CA", "")
    values["SMTP_FROM"] = os.environ.get("SMTP_FROM", "bhxiv@thebird.nl")
    values["SMTP_PORT"] = int(values["SMTP_PORT"])
    return values


def problems():
    """What is missing, in the operator's terms, or an empty list."""
    values = config()
    found = []
    if not values["SMTP_PASSWORD"]:
        found.append("SMTP_PASSWORD is not set")
    if not values["SMTP_CA"]:
        found.append("SMTP_CA is not set (the certificate to verify the mail server against)")
    elif not os.path.exists(values["SMTP_CA"]):
        found.append(f"SMTP_CA={values['SMTP_CA']} does not exist")
    return found


def encode_header(text):
    """RFC 2047 for subjects: paper titles carry accents and typographic dashes."""
    value = " ".join(str(text).split())
    if value.isascii():
        return value
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return f"=?UTF-8?B?{encoded}?="


def encode_body(text):
    """Base64, so the message is 7-bit clean end to end.

    No relay in the path then has to advertise 8BITMIME for a UTF-8 abstract to
    survive, and no relay gets to re-wrap the lines either.
    """
    raw = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
    encoded = base64.b64encode(raw).decode("ascii")
    return "\r\n".join(encoded[i:i + 76] for i in range(0, len(encoded), 76))


def build_message(subject, body, *, to, sender=None, message_id_domain="thebird.nl"):
    values = config()
    sender = sender or values["SMTP_FROM"]
    recipients = [to] if isinstance(to, str) else list(to)
    headers = [
        f"From: BioHackrXiv <{sender}>",
        f"Reply-To: {sender}",
        f"To: {', '.join(recipients)}",
        f"Subject: {encode_header(subject)}",
        "Date: " + datetime.datetime.now(datetime.timezone.utc)
                             .strftime("%a, %d %b %Y %H:%M:%S +0000"),
        f"Message-ID: <{secrets.token_hex(12)}.notice@{message_id_domain}>",
        "MIME-Version: 1.0",
        "Content-Type: text/plain; charset=utf-8",
        "Content-Transfer-Encoding: base64",
        # Machine generated, and worth saying so: it keeps vacation responders and
        # mail loops out of a mailbox nobody reads interactively.
        "Auto-Submitted: auto-generated",
        "",
        encode_body(body),
    ]
    return "\r\n".join(headers) + "\r\n", sender, recipients


def send(subject, body, *, to, sender=None):
    """Submit one message through the configured relay and return what was sent.

    STARTTLS is verified against SMTP_CA and the hostname is checked as well, so
    the pin is a pin and not decoration; AUTH happens only after TLS is up.
    """
    missing = problems()
    if missing:
        raise MailError("mail is not configured: " + "; ".join(missing))

    values = config()
    payload, sender, recipients = build_message(subject, body, to=to, sender=sender)

    context = ssl.create_default_context(cafile=values["SMTP_CA"])
    try:
        # `local_hostname` is not a detail: without it smtplib calls socket.getfqdn()
        # in its constructor, and in a container that lookup took 8-12 seconds (its
        # resolver tries unreachable IPv6 nameservers before falling back).  It is also
        # the HELO we want to send, so passing it makes the greeting deterministic and
        # cheap.
        relay = smtplib.SMTP(values["SMTP_HOST"], values["SMTP_PORT"], timeout=60,
                             local_hostname=values["SMTP_HELO"])
        try:
            relay.ehlo(values["SMTP_HELO"])
            relay.starttls(context=context)
            relay.ehlo(values["SMTP_HELO"])
            relay.login(values["SMTP_USER"], values["SMTP_PASSWORD"])
            relay.sendmail(sender, recipients, payload)
        finally:
            try:
                relay.quit()
            except (smtplib.SMTPException, OSError):
                pass
    except smtplib.SMTPAuthenticationError as error:
        raise MailError(f"the mail server refused the credentials: {error}") from error
    except smtplib.SMTPRecipientsRefused as error:
        raise MailError(f"the mail server refused the recipient(s): {error}") from error
    except (smtplib.SMTPException, ssl.SSLError, socket.error, OSError) as error:
        # The server's own words are the useful part: 451 means "queued, try
        # later" and 535 means "wrong password", and an operator can tell those
        # apart where a bare "failed" says nothing.
        raise MailError(f"{type(error).__name__}: {error}") from error

    return {
        "to": recipients,
        "from": sender,
        "subject": subject,
        "sent_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }
