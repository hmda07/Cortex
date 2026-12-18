"""One-off setup for the attachments / people-and-companies release (17/12/2026), agreed with the owner.

1. Fills in the cost of past successful briefing/focus/assistant calls that were logged
   before their model was in the price table (standard tier, the tier those calls use).
2. Clears stale pause codes left on queued readings (they only mislead the counters).
3. Unblocks readings: failed/uncertain parts get one fresh start, and every blocked
   reading is re-evaluated with the new rules (finished attachments no longer block).
4. Archives memories identical in title and statement to an older one (reversible).
5. Builds the first slice of the people/company index.

Idempotent and guarded: writes "running" first, then the result, to tmp/setup-pr6.json.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "tmp" / "setup-pr6.json"


def main():
    if OUT.exists():
        return
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text("running")
    from sqlalchemy import func
    from app import application
    from cortex.extensions import db
    from cortex.models import MailboxAccount, MailMessage
    from cortex.day_models import DayApiUsage
    from cortex.day_services import estimate_cost
    from cortex.learning_controls import PAUSE_CODES
    from cortex.read_pipeline import CortexReading, CortexReadPart, TRANSIENT_CODES, _refresh_state
    from cortex import people
    report = {}
    with application.app_context():
        # 1. Costs of standard-tier calls logged before the price table knew their model.
        fixed = 0
        for row in DayApiUsage.query.filter(DayApiUsage.status == "success", DayApiUsage.estimated_usd.is_(None),
                                            DayApiUsage.purpose.notin_(("memory", "followups", "memory_batch"))).all():
            cost = estimate_cost(row.model, {"input_tokens": row.input_tokens, "output_tokens": row.output_tokens,
                                             "input_tokens_details": {"cached_tokens": row.cached_tokens}}, None)
            if cost is not None:
                row.estimated_usd = cost; fixed += 1
        db.session.commit()
        report["costs_filled"] = fixed

        owners = sorted({a.user_id for a in MailboxAccount.query.filter_by(is_active=True).all()})
        for owner in owners:
            mine = {}
            mine["before"] = dict(db.session.query(CortexReading.state, func.count()).filter(CortexReading.user_id == owner)
                                  .group_by(CortexReading.state).all())
            # 2. Stale pause codes.
            mine["stale_codes_cleared"] = (CortexReading.query.filter(CortexReading.user_id == owner,
                                           CortexReading.state.in_(("queued", "partial")),
                                           CortexReading.error_code.in_(tuple(PAUSE_CODES | TRANSIENT_CODES)))
                                           .update({"error_code": None}, synchronize_session=False))
            db.session.commit()
            # 3. Unblock.
            blocked_ids = [r.message_id for r in CortexReading.query.filter_by(user_id=owner, state="blocked").all()]
            reset = 0
            for chunk in range(0, len(blocked_ids), 500):
                ids = blocked_ids[chunk:chunk + 500]
                reset += (CortexReadPart.query.filter(CortexReadPart.user_id == owner, CortexReadPart.message_id.in_(ids),
                                                      CortexReadPart.state.in_(("failed", "uncertain", "queued")),
                                                      (CortexReadPart.state != "queued") | (CortexReadPart.attempts >= 3))
                          .update({"state": "queued", "attempts": 0, "error_code": None}, synchronize_session=False))
            db.session.commit()
            mine["parts_restarted"] = reset
            accounts = {a.id: a for a in MailboxAccount.query.filter_by(user_id=owner, is_active=True).all()}
            refreshed = 0
            for record in CortexReading.query.filter_by(user_id=owner, state="blocked").all():
                message = db.session.get(MailMessage, record.message_id)
                account = accounts.get(record.account_id)
                if message is None or account is None:
                    continue
                record.error_code = None
                _refresh_state(record, message, account); refreshed += 1
                if refreshed % 100 == 0:
                    db.session.commit()
            db.session.commit()
            mine["blocked_reevaluated"] = refreshed
            # 4. Duplicate memories.
            mine["duplicate_memories_archived"] = people.archive_duplicate_memories(owner)
            # 5. First slice of the index (the 15-minute worker continues it).
            mine["messages_indexed"] = people.index_messages(owner, limit=6000, max_seconds=60)
            mine["memories_linked"] = people.index_memories(owner, limit=4000)
            mine["after"] = dict(db.session.query(CortexReading.state, func.count()).filter(CortexReading.user_id == owner)
                                 .group_by(CortexReading.state).all())
            mine["blocked_codes_after"] = dict(db.session.query(CortexReading.error_code, func.count())
                                               .filter(CortexReading.user_id == owner, CortexReading.state == "blocked")
                                               .group_by(CortexReading.error_code).all())
            report[str(owner)] = mine
    OUT.write_text(json.dumps(report, ensure_ascii=False, default=str, indent=1))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # Keep the reason for the operator; the guard file stops retries.
        OUT.write_text(json.dumps({"error": type(exc).__name__, "detail": str(exc)[:500]}))
        raise
