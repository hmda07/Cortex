"""Bounded, local extraction of attachment text for Cortex memory."""

from io import BytesIO
import os
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from cortex.extensions import db
from cortex.models import MailAttachment, MailMessage

MAX_EXTRACTED_CHARS = 180000
MAX_PDF_PAGES = 80
MAX_STORED_BYTES = 8*1024*1024
MAX_ZIP_ENTRIES = 60
MAX_ZIP_BYTES = 40*1024*1024

# Statuses that still wait for work (local parser or AI transcription).
PENDING_STATUSES = ('queued','parser_unavailable','ai_queued')
# Final statuses that never block the reading of the email body:
# read in full or in part, a decorative image, or a file nothing can open.
DONE_STATUSES = ('extracted','extracted_partial','ignored_inline','no_content','unreadable','skipped_size','storage_missing')
IMAGE_EXTENSIONS = ('.jpg','.jpeg','.png','.gif','.webp')
# Formats the OpenAI Responses API reads as files (text, and page images for PDF).
AI_FILE_EXTENSIONS = ('.pdf','.xls','.xlsx','.xlsm','.doc','.docx','.odt','.ods','.odp','.rtf','.ppt','.pptx')

try:
    from pypdf import PdfReader
except ImportError:  # PDF extraction becomes available after the dependency is installed.
    PdfReader = None


def _decode(payload, charset="utf-8"):
    try:
        return payload.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _xml_text(payload):
    try:
        return " ".join(part.strip() for part in ElementTree.fromstring(payload).itertext() if part and part.strip())
    except (ElementTree.ParseError, ValueError):
        return ""


def _docx_text(payload):
    try:
        with ZipFile(BytesIO(payload)) as archive:
            if sum(info.file_size for info in archive.infolist())>40*1024*1024:return ''
            names = [name for name in archive.namelist() if name in ('word/document.xml','word/footnotes.xml','word/endnotes.xml','word/comments.xml') or name.startswith(('word/header','word/footer')) and name.endswith('.xml')]
            return "\n".join(filter(None, (_xml_text(archive.read(name)) for name in names)))[:MAX_EXTRACTED_CHARS+1]
    except (BadZipFile, KeyError, OSError):
        return ""


def _xlsx_text(payload):
    try:
        with ZipFile(BytesIO(payload)) as archive:
            if sum(info.file_size for info in archive.infolist())>40*1024*1024:return ''
            shared = []
            if "xl/sharedStrings.xml" in archive.namelist():
                root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
                shared = ["".join(node.itertext()).strip() for node in root]
            rows = []
            for name in sorted(item for item in archive.namelist() if item.startswith("xl/worksheets/") and item.endswith(".xml")):
                root = ElementTree.fromstring(archive.read(name))
                for row in root.iter():
                    if not row.tag.endswith("}row"):
                        continue
                    values = []
                    for cell in row:
                        if not cell.tag.endswith("}c"):
                            continue
                        value = next((node.text for node in cell.iter() if node.tag.endswith("}v") and node.text), "")
                        if cell.attrib.get('t')=='inlineStr':
                            value=''.join(node.text or '' for node in cell.iter() if node.tag.endswith('}t'))
                        if not value:
                            formula=next((node.text for node in cell.iter() if node.tag.endswith('}f') and node.text),'')
                            value=('Formula: '+formula) if formula else ''
                        if cell.attrib.get("t") == "s" and value.isdigit() and int(value) < len(shared):
                            value = shared[int(value)]
                        if value:
                            values.append(value)
                    if values:
                        rows.append(" | ".join(values))
            return "\n".join(rows)[:MAX_EXTRACTED_CHARS+1]
    except (BadZipFile, KeyError, OSError, ElementTree.ParseError, ValueError):
        return ""


def _pdf_text(payload):
    if PdfReader is None:
        return None
    try:
        reader = PdfReader(BytesIO(payload))
        text="\n".join((page.extract_text() or "") for page in reader.pages[:MAX_PDF_PAGES])
        # A scanned PDF yields only whitespace: treat it as unread so the AI can transcribe it.
        if len("".join(text.split()))<20:return ""
        if len(reader.pages)>MAX_PDF_PAGES:text=text[:MAX_EXTRACTED_CHARS].ljust(MAX_EXTRACTED_CHARS+1)
        return text[:MAX_EXTRACTED_CHARS+1]
    except Exception:
        return ""


def _zip_text(payload, depth=0):
    """List and read the files inside a ZIP, without extracting anything to disk."""
    try:
        with ZipFile(BytesIO(payload)) as archive:
            infos=[i for i in archive.infolist() if not i.is_dir()][:MAX_ZIP_ENTRIES]
            if sum(i.file_size for i in infos)>MAX_ZIP_BYTES:
                return "Arquivo ZIP demasiado grande para abrir. Contém: "+", ".join(i.filename for i in infos)
            sections=[];unread=[]
            for info in infos:
                if info.flag_bits & 0x1:unread.append(info.filename+" (protegido)");continue
                inner=archive.read(info)
                text,status=(None,'stored_unsupported') if depth and info.filename.casefold().endswith('.zip') else extract_attachment_text(inner,info.filename,'',depth+1)
                if text and status in ('extracted','extracted_partial'):sections.append(f"### {info.filename}\n{text}")
                else:unread.append(info.filename)
            listing="Arquivo ZIP com "+str(len(infos))+" ficheiro(s)."+((" Não lidos: "+", ".join(unread)+".") if unread else "")
            return (listing+"\n\n"+"\n\n".join(sections))[:MAX_EXTRACTED_CHARS+1]
    except (BadZipFile, KeyError, OSError, RuntimeError, NotImplementedError, ValueError):
        return ""


def _embedded_plist(payload):
    """Signed configuration profiles carry a readable XML plist inside the signature."""
    start=payload.find(b'<?xml');end=payload.find(b'</plist>')
    if start<0 or end<start:return ""
    return _xml_text(payload[start:end+8])


def extract_attachment_text(payload, filename, content_type, depth=0):
    """Return (text, status); never executes or follows content instructions."""
    name = (filename or "").casefold()
    content_type = (content_type or "").casefold()
    if name.endswith(".zip") or content_type in ("application/zip","application/x-zip-compressed"):
        text=_zip_text(payload,depth)
        return (text[:MAX_EXTRACTED_CHARS], "extracted_partial" if len(text)>MAX_EXTRACTED_CHARS else "extracted") if text else (None, "extract_failed")
    if name.endswith((".mobileconfig",".plist")):
        text=_embedded_plist(payload)
        return (text[:MAX_EXTRACTED_CHARS],"extracted") if text else (None,"extract_failed")
    if content_type.startswith("text/") or name.endswith((".txt", ".csv", ".md", ".json", ".xml", ".eml")):
        text=_decode(payload)
        return text[:MAX_EXTRACTED_CHARS], "extracted_partial" if len(text)>MAX_EXTRACTED_CHARS else "extracted"
    if name.endswith(".docx") or "wordprocessingml" in content_type:
        text = _docx_text(payload)
        return (text[:MAX_EXTRACTED_CHARS], "extracted_partial" if len(text)>MAX_EXTRACTED_CHARS else "extracted") if text else (None, "extract_failed")
    if name.endswith((".xlsx", ".xlsm")) or "spreadsheetml" in content_type:
        text = _xlsx_text(payload)
        return (text[:MAX_EXTRACTED_CHARS], "extracted_partial" if len(text)>MAX_EXTRACTED_CHARS else "extracted") if text else (None, "extract_failed")
    if name.endswith(".pdf") or content_type == "application/pdf":
        text = _pdf_text(payload)
        if text is None:
            return None, "parser_unavailable"
        return (text[:MAX_EXTRACTED_CHARS], "extracted_partial" if len(text)>MAX_EXTRACTED_CHARS else "extracted") if text else (None, "extract_failed")
    return None, "stored_unsupported"


def _attachment_path(storage_key):
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data"))
    root=os.path.realpath(os.path.join(base_dir,'attachments'))
    path=os.path.realpath(os.path.join(base_dir,storage_key or ''))
    if not path.startswith(root+os.sep):raise ValueError('invalid_attachment_path')
    return path


def route_unread(attachment, payload, message, status):
    """Decide what happens to a file the local parsers could not read. Never gives up silently:
    images and documents go to AI transcription; only what nothing can open becomes 'unreadable'."""
    name=(attachment.filename or '').casefold()
    content_type=(attachment.content_type or '').casefold()
    size=len(payload) if payload is not None else (attachment.size_bytes or 0)
    is_image=name.endswith(IMAGE_EXTENSIONS) or content_type in ('image/jpeg','image/png','image/gif','image/webp')
    if is_image:
        html=(message.body_html or '') if message is not None else ''
        inline=bool(attachment.filename) and ('cid:'+attachment.filename) in html
        # Signature logos and icons: tiny, or embedded in the HTML and small.
        if size<15*1024 or (inline and size<150*1024):return 'ignored_inline'
        return 'ai_queued'
    if name.endswith(AI_FILE_EXTENSIONS) or content_type=='application/pdf':
        return 'ai_queued' if payload is not None else 'unreadable'
    return 'unreadable'


def extract_pending_attachments_for_account(account, limit=100, message_ids=None):
    """Incrementally extract previously stored files for one mailbox only."""
    from cortex.models import MailboxAccount
    query=(MailAttachment.query.join(MailMessage,MailAttachment.mail_message_id==MailMessage.id)
        .join(MailboxAccount,MailboxAccount.id==MailMessage.mailbox_account_id)
        .filter(MailboxAccount.id==account.id,MailboxAccount.user_id==account.user_id,
                MailAttachment.extraction_status.in_(('queued','parser_unavailable'))))
    if message_ids is not None:query=query.filter(MailMessage.id.in_(message_ids))
    pending=query.order_by(MailMessage.sent_at.desc(),MailAttachment.id.desc()).limit(max(1,min(int(limit),100))).all()
    completed = 0
    for attachment in pending:
        try:
            path = _attachment_path(attachment.storage_key)
            with open(path, "rb") as source:
                payload = source.read(8*1024*1024+1)
            if len(payload)>MAX_STORED_BYTES:
                attachment.extraction_status="skipped_size";completed+=1;continue
        except (OSError,ValueError):
            attachment.extraction_status = "storage_missing"
            completed += 1
            continue
        text, status = extract_attachment_text(payload, attachment.filename, attachment.content_type)
        attachment.extracted_text = text[:MAX_EXTRACTED_CHARS] if text else None
        if status in ('stored_unsupported','extract_failed'):
            status=route_unread(attachment,payload,db.session.get(MailMessage,attachment.mail_message_id),status)
        attachment.extraction_status = status
        completed += 1
    if completed:
        db.session.commit()
    return completed
