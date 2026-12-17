"""One-off setup (17/12/2026), agreed with the owner: ON limit and first info-read rules.

Idempotent: re-running changes nothing. Output in tmp/setup-read-rules.json.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "tmp" / "setup-read-rules.json"

RULES = [
    ("info-read:encomendas-ecl", "Encomendas do sistema (ECL)", ["noreply@quimicoil.com"], ["ecl 20"]),
    ("info-read:comp-plasticos", "COMP – plásticos", ["plasticos@quimicoil.com"], ["comp 20"]),
    ("info-read:acessos-clientes", "Acessos de clientes (motorista e viatura)",
     ["comercial01@quimicoil.com", "comercial03@quimicoil.com", "comercial.industria@quimicoil.com"], ["acesso"]),
]
ON_LIMIT_AKZ_MINOR = 500000 * 100


def main():
    if OUT.exists():
        return
    from app import application
    from cortex.extensions import db
    from cortex.models import MailboxAccount, AuditEvent
    from cortex.receipt_rules import CortexRule, RuleRevision
    from cortex.info_read import KIND, THEME, _summary
    done = []
    with application.app_context():
        for rule in CortexRule.query.filter_by(kind="on_notice_read").all():
            config = json.loads(rule.config_json or "{}")
            if config.get("maximum_akz_minor") != ON_LIMIT_AKZ_MINOR:
                config["maximum_akz_minor"] = ON_LIMIT_AKZ_MINOR
                rule.config_json = json.dumps(config, ensure_ascii=False, sort_keys=True)
                rule.summary = rule.summary.rstrip() + "\nSó marca como lidos os avisos com total abaixo de 500 000 AKZ; os restantes ficam por ler."
                rule.version += 1
                db.session.add(RuleRevision(user_id=rule.user_id, rule_id=rule.id, version=rule.version, snapshot_json=json.dumps(
                    dict(name=rule.name, summary=rule.summary, config=config, enabled=rule.enabled, kind=rule.kind), ensure_ascii=False)))
                done.append(f"on_notice_read {rule.id}: limit 500000 AKZ")
        owners = {a.user_id for a in MailboxAccount.query.filter_by(is_active=True).all()}
        for owner in owners:
            quimicoil = [a.id for a in MailboxAccount.query.filter_by(user_id=owner, is_active=True).all()
                         if a.email_address.casefold().endswith("@quimicoil.com")]
            if not quimicoil:
                continue
            for key, name, senders, subjects in RULES:
                if CortexRule.query.filter_by(user_id=owner, key=key).first():
                    continue
                config = dict(senders=senders, subjects=subjects, account_ids=quimicoil,
                              _catalog=dict(theme=THEME, status="defined", order=0,
                                            source="Pedido do utilizador no Claude, 17/12/2026.",
                                            check="Conferir a lista de emails marcados nesta página e o resumo no briefing da manhã."))
                rule = CortexRule(user_id=owner, key=key, kind=KIND, name=name, summary=_summary(config),
                                  config_json=json.dumps(config, ensure_ascii=False, sort_keys=True), enabled=True)
                db.session.add(rule)
                db.session.flush()
                db.session.add(RuleRevision(user_id=owner, rule_id=rule.id, version=1, snapshot_json=json.dumps(
                    dict(name=name, summary=rule.summary, config=config, enabled=True, kind=KIND), ensure_ascii=False)))
                done.append(f"{key} for owner {owner}")
            db.session.add(AuditEvent(user_id=owner, event_type="info_read_rules_setup"))
        db.session.commit()
    OUT.write_text(json.dumps(dict(status="done", changes=done), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
