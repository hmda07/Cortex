"""Read the old email backlog through the OpenAI Batch API.

Live reading (sync_mail.py) keeps handling recent mail in Flex. This module
sends older queued parts in bulk to the Batch API, which costs the same 50% of
the standard rate as Flex but has no per-run time limit and no 429 queueing.

Flow, run by read_batch_worker.py every 15 minutes:
1. collect: poll the active batch; when it ends, validate every answer with the
   same rules as live reading and store it in CortexReadCache.
2. apply: feed those emails through the normal reader in cache-only mode, so
   memories and follow-ups are created exactly as for live reading.
3. submit: while fewer than CORTEX_BATCH_PARALLEL batches are in flight (default 3),
   send the next batch within the daily cap.

A part sent in a batch is marked 'batched' and the live reader skips it, so a
part is never paid twice. Parts of a failed or expired batch go back to the queue.
"""
from datetime import datetime, time as dtime, timedelta, timezone
import json
import logging
import os
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from sqlalchemy import case, or_

from cortex.extensions import db
from cortex.models import MailboxAccount, MailMessage
from cortex.day_models import DayApiUsage
from cortex.day_services import estimate_cost, local_day, utcnow, ZONE
from cortex.read_pipeline import (CortexReadBatch, CortexReadCache, CortexReadPart, CortexReading,
                                  _legacy_body, _read_message, _read_request, _refresh_state, _result_from_raw, _units)

log = logging.getLogger("cortex.read_batch")
API = "https://api.openai.com/v1"
ACTIVE_STATES = ("submitting", "submitted")
TERMINAL_PROVIDER = {"completed", "failed", "expired", "cancelled"}
# Typical memory-read size measured on this installation: about 3.8K input and 0.8K output tokens.
EXPECTED_OUTPUT_TOKENS = 900


def daily_cap_usd():
    try:
        return max(0.0, float(os.environ.get("CORTEX_BATCH_DAILY_USD", "1")))
    except ValueError:
        return 0.0


def max_parts():
    try:
        return max(1, min(50000, int(os.environ.get("CORTEX_BATCH_MAX_PARTS", "5000"))))
    except ValueError:
        return 5000


def max_parallel():
    """Batches allowed in flight at once. One batch per run is submitted, so this only keeps the cap busy."""
    try:
        return max(1, min(10, int(os.environ.get("CORTEX_BATCH_PARALLEL", "3"))))
    except ValueError:
        return 3


def batch_model():
    # The old backlog is read with the cheapest model (about 10x cheaper than live reading).
    return os.environ.get("CORTEX_BATCH_MODEL", "").strip() or "gpt-6-luna"


def _openai(method, path, payload=None, raw=None, content_type=None, timeout=120):
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("api_key_missing")
    data = raw if raw is not None else (json.dumps(payload).encode("utf-8") if payload is not None else None)
    headers = {"Authorization": f"Bearer {key}"}
    if data is not None:
        headers["Content-Type"] = content_type or "application/json"
    try:
        with urlopen(Request(API + path, data=data, headers=headers, method=method), timeout=timeout) as response:
            body = response.read()
    except HTTPError as exc:
        code = f"http_{exc.code}"
        try:
            detail = json.loads(exc.read()).get("error", {})
            code = detail.get("code") or detail.get("type") or code
        except Exception:
            pass
        raise RuntimeError(str(code)[:80]) from exc
    except (URLError, TimeoutError) as exc:
        raise RuntimeError("connection_or_timeout") from exc
    return body


def _upload_jsonl(lines):
    boundary = "cortex" + uuid.uuid4().hex
    content = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines).encode("utf-8")
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"purpose\"\r\n\r\nbatch\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"cortex-read.jsonl\"\r\n"
            "Content-Type: application/jsonl\r\n\r\n").encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    result = json.loads(_openai("POST", "/files", raw=body, content_type=f"multipart/form-data; boundary={boundary}", timeout=300))
    return result["id"]


def _day_start():
    return datetime.combine(local_day(), dtime(), ZONE).astimezone(timezone.utc)


def spent_today_usd(user_id):
    rows = CortexReadBatch.query.filter(CortexReadBatch.user_id == user_id, CortexReadBatch.created_at >= _day_start()).all()
    return sum((r.actual_usd if r.actual_usd is not None else (r.estimated_usd or 0)) for r in rows
               if r.state not in ("failed", "cancelled") or r.actual_usd)


def _part_estimate(model, request):
    incoming = len(json.dumps(request, ensure_ascii=False).encode("utf-8")) // 3 + 300
    return estimate_cost(model, {"input_tokens": incoming, "output_tokens": EXPECTED_OUTPUT_TOKENS}, "batch")


def _release(batch, reason):
    """Put every part still waiting on this batch back in the live queue.

    Those parts were never answered (so never charged): their attempt is given back,
    otherwise a provider-side failure would end up marking healthy emails as blocked."""
    ids = json.loads(batch.message_ids or "[]")
    for chunk in range(0, len(ids), 500):
        part_ids = ids[chunk:chunk + 500]
        CortexReadPart.query.filter(CortexReadPart.user_id == batch.user_id, CortexReadPart.message_id.in_(part_ids),
                                    CortexReadPart.state == "batched").update({"state": "queued", "error_code": reason[:80],
                                    "attempts": case((CortexReadPart.attempts > 0, CortexReadPart.attempts - 1), else_=0)}, synchronize_session=False)
        CortexReading.query.filter(CortexReading.user_id == batch.user_id, CortexReading.message_id.in_(part_ids),
                                   CortexReading.error_code == "batch_pending").update({"error_code": None}, synchronize_session=False)
    db.session.commit()


def submit_batch(user_id, max_seconds=100):
    """Select old queued parts and send them as one Batch API job. Returns the batch row or None."""
    from cortex.learning_controls import _lock, learning_status
    from cortex.model_safety import safe_payload
    from cortex.attachment_text import extract_pending_attachments_for_account
    from cortex.cases import case_candidates
    cap = daily_cap_usd()
    if not cap:
        return None
    in_flight = CortexReadBatch.query.filter(CortexReadBatch.user_id == user_id,
                                             CortexReadBatch.state.in_(ACTIVE_STATES + ("collected",))).count()
    if in_flight >= max_parallel():
        return None
    recent_failure = CortexReadBatch.query.filter(CortexReadBatch.user_id == user_id, CortexReadBatch.state.in_(("failed", "cancelled")),
                                                  CortexReadBatch.updated_at >= utcnow() - timedelta(hours=6)).first()
    if recent_failure:
        return None  # Do not hammer the provider after a rejected batch; retry in a few hours.
    status = learning_status(user_id)
    if status["reason"] == "learning_credit_paused":
        log.info("Batch submit skipped for owner id=%s: credit paused.", user_id)
        return None
    remaining = cap - spent_today_usd(user_id)
    model = batch_model()
    if estimate_cost(model, {"input_tokens": 1, "output_tokens": 1}, "batch") is None:
        log.warning("Batch submit skipped: no verified batch price for model %s.", model)
        return None
    deadline = time.monotonic() + max_seconds
    lines, messages, parts_out, estimate = [], [], [], 0.0
    with _lock("reader-" + str(int(user_id))):
        accounts = {a.id: a for a in MailboxAccount.query.filter_by(user_id=user_id, is_active=True).all()}
        if not accounts:
            return None
        old = utcnow() - timedelta(days=7)
        rows = (db.session.query(CortexReading, MailMessage).join(MailMessage, MailMessage.id == CortexReading.message_id)
                .filter(CortexReading.user_id == user_id, CortexReading.account_id.in_(accounts),
                        CortexReading.state.in_(["queued", "partial"]), CortexReading.error_code.is_(None),
                        MailMessage.sent_at < old)
                .order_by(MailMessage.sent_at.desc(), MailMessage.id.desc()).limit(max_parts()).all())
        for record, message in rows:
            if time.monotonic() >= deadline or len(lines) >= max_parts():
                break
            account = accounts[record.account_id]
            extract_pending_attachments_for_account(account, limit=100, message_ids=[message.id])
            candidates = case_candidates(user_id, message)
            units, parts = _refresh_state(record, message, account)
            wanted = []
            for unit, part in zip(units, parts):
                _legacy_body(message, account, part, unit)
                if part.state != "queued" or part.attempts >= 3 or not unit[2].strip():
                    continue
                if CortexReadCache.query.filter_by(user_id=user_id, account_id=account.id, digest=unit[3]).first():
                    continue
                request = safe_payload(_read_request(message, account, unit, candidates))
                request["model"] = model
                cost = _part_estimate(model, request)
                if cost is None:
                    continue
                wanted.append((part, request, cost))
            db.session.commit()
            if not wanted:
                # Only cached or empty parts left: apply them now, no API call needed.
                _read_message(record, account, deadline, cache_only=True)
                continue
            batch_cost = sum(c for _, _, c in wanted)
            if lines and (estimate + batch_cost > remaining or len(lines) + len(wanted) > max_parts()):
                break
            if batch_cost > remaining:
                break
            estimate += batch_cost
            messages.append(message.id)
            for part, request, _ in wanted:
                lines.append({"custom_id": f"part-{part.id}", "method": "POST", "url": "/v1/responses", "body": request})
                parts_out.append(part)
            record.error_code = "batch_pending"
        if not lines:
            db.session.commit()
            return None
        batch = CortexReadBatch(user_id=user_id, model=model, state="submitting", part_count=len(lines),
                                message_ids=json.dumps(messages), estimated_usd=round(estimate, 4))
        db.session.add(batch)
        for part in parts_out:
            part.state = "batched"; part.attempts += 1; part.error_code = None
        db.session.commit()
    try:
        batch.input_file_id = _upload_jsonl(lines)
        created = json.loads(_openai("POST", "/batches", {"input_file_id": batch.input_file_id, "endpoint": "/v1/responses",
                                                         "completion_window": "24h", "metadata": {"cortex_batch": str(batch.id)}}))
        batch.provider_id = created["id"]; batch.state = "submitted"; batch.updated_at = utcnow()
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        batch = db.session.get(CortexReadBatch, batch.id)
        batch.state = "failed"; batch.error_code = str(exc)[:80]; batch.updated_at = utcnow()
        db.session.commit()
        _release(batch, "batch_submit_failed")
        log.warning("Batch submit failed for owner id=%s: %s", user_id, batch.error_code)
        return None
    log.info("Batch %s submitted: %s parts from %s emails, estimate $%.2f, model %s.",
             batch.provider_id, batch.part_count, len(messages), estimate, model)
    return batch


def _unit_for(part):
    message = db.session.get(MailMessage, part.message_id)
    account = db.session.get(MailboxAccount, part.account_id)
    if not message or not account:
        return None
    for unit in _units(message, account):
        if unit[0] == part.part_key and unit[3] == part.digest:
            return unit
    return None


def _store_line(batch, line, usage_total):
    custom = str(line.get("custom_id") or "")
    if not custom.startswith("part-"):
        return
    part = db.session.get(CortexReadPart, int(custom[5:]))
    if not part or part.user_id != batch.user_id or part.state != "batched":
        return
    response = line.get("response") or {}
    body = response.get("body") or {}
    usage = body.get("usage") or {}
    for key in ("input_tokens", "output_tokens"):
        usage_total[key] += int(usage.get(key, 0) or 0)
    usage_total["cached_tokens"] += int((usage.get("input_tokens_details") or {}).get("cached_tokens", 0) or 0)
    if line.get("error") or response.get("status_code") != 200:
        part.state = "queued"; part.error_code = "batch_item_failed"
        return
    unit = _unit_for(part)
    if unit is None:
        part.state = "queued"; part.error_code = "batch_source_changed"
        return
    try:
        from cortex.model_safety import text_response_only
        text_response_only(body)
        if body.get("status") not in (None, "completed"):
            raise RuntimeError("api_incomplete_response")
        raw = "\n".join(p["text"] for item in body.get("output") or [] for p in item.get("content") or []
                        if p.get("type") == "output_text" and p.get("text"))
        result = _result_from_raw(raw, unit[2])
    except Exception as exc:
        part.state = "uncertain"
        part.error_code = str(exc)[:80] if str(exc) in ("invalid_read_result", "api_incomplete_response", "model_action_blocked") else "invalid_read_result"
        return
    if not CortexReadCache.query.filter_by(user_id=part.user_id, account_id=part.account_id, digest=part.digest).first():
        db.session.add(CortexReadCache(user_id=part.user_id, account_id=part.account_id, digest=part.digest,
                                       result_json=json.dumps(result, ensure_ascii=False)))
    # Back in the queue with a cached answer: the cache-only pass applies it at no cost.
    part.state = "queued"; part.error_code = None


def _download_lines(file_id):
    content = _openai("GET", f"/files/{file_id}/content", timeout=300).decode("utf-8")
    for raw in content.splitlines():
        if raw.strip():
            yield json.loads(raw)


def collect(batch):
    """Poll one submitted batch; store its answers when the provider has finished."""
    info = json.loads(_openai("GET", f"/batches/{batch.provider_id}"))
    status = info.get("status")
    batch.updated_at = utcnow()
    if status not in TERMINAL_PROVIDER:
        db.session.commit()
        return False
    batch.output_file_id = info.get("output_file_id"); batch.error_file_id = info.get("error_file_id")
    usage = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
    for file_id in (batch.output_file_id, batch.error_file_id):
        if not file_id:
            continue
        for index, line in enumerate(_download_lines(file_id)):
            _store_line(batch, line, usage)
            if index % 200 == 199:
                db.session.commit()
    cost = estimate_cost(batch.model, usage, "batch")
    batch.actual_usd = cost
    db.session.add(DayApiUsage(user_id=batch.user_id, purpose="memory_batch", model=batch.model[:100], status="success",
                               input_tokens=usage["input_tokens"], cached_tokens=usage["cached_tokens"],
                               output_tokens=usage["output_tokens"], estimated_usd=cost))
    batch.state = "collected" if status == "completed" else status
    if status != "completed":
        batch.error_code = "batch_" + status
    db.session.commit()
    _release(batch, "batch_" + status if status != "completed" else "batch_item_missing")
    log.info("Batch %s %s: %s in / %s out tokens, $%s.", batch.provider_id, status, usage["input_tokens"],
             usage["output_tokens"], "?" if cost is None else f"{cost:.2f}")
    return True


def apply(batch, deadline):
    """Create memories and follow-ups from the stored answers, resuming where the last run stopped."""
    from cortex.learning_controls import _lock
    ids = json.loads(batch.message_ids or "[]")
    accounts = {a.id: a for a in MailboxAccount.query.filter_by(user_id=batch.user_id).all()}
    created = 0
    with _lock("reader-" + str(int(batch.user_id))):
        while batch.applied_upto < len(ids) and time.monotonic() < deadline:
            record = db.session.get(CortexReading, (batch.user_id, ids[batch.applied_upto]))
            if record and record.account_id in accounts:
                if record.error_code == "batch_pending":
                    record.error_code = None
                created += _read_message(record, accounts[record.account_id], deadline, cache_only=True)
            batch.applied_upto += 1; batch.updated_at = utcnow()
            db.session.commit()
        if batch.applied_upto >= len(ids) and batch.state in ("collected", "expired", "failed", "cancelled"):
            batch.state = "applied" if batch.state == "collected" else batch.state
            db.session.commit()
    return created


def run_owner(user_id, max_seconds=240):
    """One worker pass for one owner: collect, apply, then submit the next batch."""
    deadline = time.monotonic() + max_seconds
    created = 0
    for batch in CortexReadBatch.query.filter(CortexReadBatch.user_id == user_id, CortexReadBatch.state == "submitted").all():
        try:
            collect(batch)
        except RuntimeError as exc:
            db.session.rollback()
            log.warning("Batch %s poll failed: %s", batch.provider_id, exc)
    pending = CortexReadBatch.query.filter(CortexReadBatch.user_id == user_id,
                                           CortexReadBatch.state.in_(["collected", "expired", "failed", "cancelled"]),
                                           CortexReadBatch.provider_id.isnot(None)).all()
    for batch in pending:
        if batch.applied_upto < len(json.loads(batch.message_ids or "[]")):
            created += apply(batch, deadline)
        elif batch.state == "collected":
            batch.state = "applied"; db.session.commit()
    if time.monotonic() < deadline - 30:
        submit_batch(user_id, max_seconds=max(10, int(deadline - time.monotonic()) - 20))
    return created
