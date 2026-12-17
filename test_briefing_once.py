"""One explicitly requested briefing test; never repeat the same run identifier."""
import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    if any(char in args.recipient for char in ",;\r\n") or args.recipient.count("@") != 1:
        raise SystemExit("Exactly one recipient is required.")
    if not args.run_id.replace("-", "").isalnum():
        raise SystemExit("Invalid run identifier.")
    data = Path(__file__).resolve().parent / "data"
    data.mkdir(exist_ok=True)
    marker = data / f"briefing-test-{args.run_id}.started"
    result = data / f"briefing-test-{args.run_id}.result"
    try:
        with marker.open("x", encoding="utf-8") as handle:
            handle.write(datetime.now(timezone.utc).isoformat())
    except FileExistsError:
        raise SystemExit("This test was already started; refusing to repeat it.")

    def record(status):
        line = f"{datetime.now(timezone.utc).isoformat()} {status}"
        print(line, flush=True)
        with result.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    record("TEST_STARTED")
    os.environ["CORTEX_BRIEFING_TO"] = args.recipient
    os.environ["CORTEX_BRIEFING_KIND"] = "daily"
    os.environ["CORTEX_SEMANTIC_BACKFILL"] = "0"
    try:
        from app import application
        from cortex.models import MailboxAccount, User
        import sync_mail
        with application.app_context():
            users = User.query.all()
            if len(users) != 1:
                raise RuntimeError("The test requires exactly one Cortex user.")
            if not MailboxAccount.query.filter_by(user_id=users[0].id, is_active=True).first():
                raise RuntimeError("No active mailbox is available for the test.")
        code = sync_mail.main()
        record(f"TEST_COMPLETED smtp_accepted=1 sync_exit={code}")
        return code
    except Exception as exc:
        current = exc
        while current is not None:
            if isinstance(current, HTTPError):
                category = "unknown"
                try:
                    payload = json.loads(current.read())
                    value = payload.get("error", {}).get("code")
                    if value in {"insufficient_quota", "rate_limit_exceeded", "billing_hard_limit_reached", "invalid_api_key", "model_not_found"}:
                        category = value
                except Exception:
                    pass
                record(f"API_ERROR status={current.code} category={category}")
                break
            current = current.__cause__
        record(f"TEST_FAILED type={type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
