"""One-off setup (17/12/2026), agreed with the owner: "crédito temporário" read rule,
phishing to spam, and the nightly HTML cleanup rule.

Idempotent: re-running changes nothing. Output in tmp/setup-rules-dec17b.json.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "tmp" / "setup-rules-dec17b.json"
SOURCE = "Pedido do utilizador no Claude, 17/12/2026."

# key, name, senders, subjects, mode, only quimicoil accounts
INFO_RULES = [
    ("info-read:credito-temporario", "Pedidos de crédito temporário (para o comercial)",
     ["on@quimicoil.com"], ["crédito temporário"], "read", True),
    ("info-read:phishing-aliicoind", "Phishing: pedidos de cotação falsos (aliicoind.com)",
     ["@aliicoind.com"], [], "junk", False),
    ("info-read:phishing-izvod-swift", "Phishing: \"Izvod SWIFT\"",
     [], ["izvod"], "junk", False),
]


def main():
    if OUT.exists():
        return
    from app import application
    from cortex.extensions import db
    from cortex.models import AuditEvent, MailboxAccount
    from cortex.receipt_rules import CortexRule, RuleRevision
    from cortex import html_cleanup, info_read
    done = []
    with application.app_context():
        owners = {a.user_id for a in MailboxAccount.query.filter_by(is_active=True).all()}
        for owner in owners:
            accounts = MailboxAccount.query.filter_by(user_id=owner, is_active=True).all()
            quimicoil = [a.id for a in accounts if a.email_address.casefold().endswith("@quimicoil.com")]
            every = [a.id for a in accounts]
            for key, name, senders, subjects, mode, only_quimicoil in INFO_RULES:
                ids = quimicoil if only_quimicoil else every
                if not ids or CortexRule.query.filter_by(user_id=owner, key=key).first():
                    continue
                config = dict(senders=senders, subjects=subjects, account_ids=ids, mode=mode,
                              _catalog=dict(theme=info_read.THEME, status="defined", order=0, source=SOURCE,
                                            check="Conferir a lista de emails tratados nesta página e o resumo no briefing da manhã."))
                add(db, CortexRule, RuleRevision, owner, key, info_read.KIND, name, info_read._summary(config), config)
                done.append(f"{key} for owner {owner}")
            if not CortexRule.query.filter_by(user_id=owner, key=html_cleanup.KEY).first():
                config = dict(html_cleanup.DEFAULTS, _catalog=dict(theme=html_cleanup.THEME, status="defined", order=0, source=SOURCE,
                              check="Conferir o registo de execuções nesta página e a linha de limpeza no briefing da manhã."))
                add(db, CortexRule, RuleRevision, owner, html_cleanup.KEY, html_cleanup.KIND,
                    "Limpeza noturna do HTML dos emails já lidos", html_cleanup.summary(config), config)
                done.append(f"{html_cleanup.KEY} for owner {owner}")
            db.session.add(AuditEvent(user_id=owner, event_type="rules_setup_dec17b"))
        db.session.commit()
    OUT.write_text(json.dumps(dict(status="done", changes=done), ensure_ascii=False, indent=1))


def add(db, CortexRule, RuleRevision, owner, key, kind, name, summary, config):
    rule = CortexRule(user_id=owner, key=key, kind=kind, name=name, summary=summary,
                      config_json=json.dumps(config, ensure_ascii=False, sort_keys=True), enabled=True)
    db.session.add(rule)
    db.session.flush()
    db.session.add(RuleRevision(user_id=owner, rule_id=rule.id, version=1, snapshot_json=json.dumps(
        dict(name=name, summary=summary, config=config, enabled=True, kind=kind), ensure_ascii=False)))


if __name__ == "__main__":
    main()
