import imaplib
import os


host = os.environ["IMAP_HOST"]
port = int(os.environ.get("IMAP_PORT", "993"))
username = os.environ["IMAP_USERNAME"]
password = os.environ["IMAP_PASSWORD"]

with imaplib.IMAP4_SSL(host, port) as client:
    client.login(username, password)
    status, _ = client.select("INBOX", readonly=True)
    if status != "OK":
        raise RuntimeError("Não foi possível abrir INBOX em modo só de leitura.")
    status, payload = client.status("INBOX", "(MESSAGES UIDNEXT UIDVALIDITY)")
    if status != "OK":
        raise RuntimeError("Não foi possível obter o estado da INBOX.")
    print(payload[0].decode("ascii", "replace"))
