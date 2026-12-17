import imaplib
import os

def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise RuntimeError("Credential encryption dependency is not installed") from exc
    key = os.environ.get("CREDENTIAL_ENCRYPTION_KEY")
    if not key:
        raise RuntimeError("Credential encryption is not configured")
    return Fernet(key.encode("ascii"))


def encrypt_password(password):
    return _fernet().encrypt(password.encode("utf-8")).decode("ascii")


def account_password(account):
    if account.password_ciphertext:
        try:
            return _fernet().decrypt(account.password_ciphertext.encode("ascii")).decode("utf-8")
        except Exception as exc:
            raise RuntimeError("Stored mailbox credential cannot be read") from exc
    if account.password_env:
        return os.environ[account.password_env]
    raise RuntimeError("Mailbox credential is missing")


def discover_imap(email_address, password, preferred_host=""):
    """Try the common secure IMAP hosts for a domain without exposing login errors."""
    domain = email_address.rsplit("@", 1)[-1].lower()
    candidates = [preferred_host.strip(), f"mail.{domain}", f"imap.{domain}"]
    tried = set()
    for host in candidates:
        if not host or host in tried:
            continue
        tried.add(host)
        try:
            with imaplib.IMAP4_SSL(host, 993, timeout=12) as client:
                client.login(email_address, password)
                if client.select("INBOX", readonly=True)[0] == "OK":
                    return host, 993
        except Exception:
            continue
    return None
