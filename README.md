# Cortex

Assistente pessoal privado: lê as caixas de email por IMAP (só leitura), extrai anexos, prepara o briefing diário com a API da OpenAI e expõe um servidor MCP para o ChatGPT.

- **Produção:** https://fragoncar.com/cortex (cPanel + Passenger, Python 3.13)
- **Código no servidor:** `/home/fragonc2/cortex`
- **Base de dados:** SQLite em `data/cortex.db` (não está no repositório)
- **Segredos:** `.env` no servidor (não está no repositório)

## Estrutura

| Caminho | Conteúdo |
|---|---|
| `app.py`, `passenger_wsgi.py` | Arranque da app Flask |
| `cortex/` | Módulos da aplicação (rotas, IA, sincronização de email, briefings) |
| `templates/`, `static/` | Interface |
| `sync_mail.py`, `run_dayprep_scheduled.py`, `*_worker.py` | Tarefas cron e workers |

## Tarefas cron (cPanel)

- `*/10 * * * *` `sync_mail.py` (sincronização IMAP)
- `5,15,25,35,45,55 * * * *` `CORTEX_SEMANTIC_BACKFILL=1 sync_mail.py`
- `*/5 * * * 1-5` `run_dayprep_scheduled.py` (briefing 06:45–07:15, hora de Luanda)
- `*/5 * * * *` `assistant_probe_worker.py`
- `7,22,37,52 * * * *` `read_batch_worker.py` (leitura do histórico em lote, Batch API)

## Correio só para conhecimento

Na página **Regras** crias regras com remetentes (endereço ou `@dominio`) e frases do assunto.
Um email da caixa de entrada que cumpra a regra é marcado como lido no servidor, mas só depois
de o Cortex o ter lido para a memória. O briefing da manhã lista o que foi marcado nas últimas 24 h.

## Leitura semântica: custos

- Emails recentes (até 7 dias): leitura ao vivo em Flex, limitada pelo orçamento diário de fundo nas preferências.
- Histórico mais antigo: `read_batch_worker.py` envia lotes à Batch API (metade do preço) e grava as respostas
  na mesma cache; as memórias e assuntos são criados pelo mesmo código da leitura ao vivo.
- Variáveis no `.env` (opcionais):
  - `OPENAI_READING_MODEL` (padrão `gpt-6.1-terra`), `OPENAI_READING_TIER` (padrão `flex`);
  - `CORTEX_BATCH_DAILY_USD` (padrão `1`; `0` desliga os lotes), `CORTEX_BATCH_MAX_PARTS` (padrão `5000` por lote),
    `CORTEX_BATCH_MODEL` (padrão `gpt-6-luna`, o mais barato).

## Deploy

1. Fazer a alteração num ramo e abrir um pull request.
2. Depois de aprovado, copiar os ficheiros alterados para `/home/fragonc2/cortex`.
3. Reiniciar a app: atualizar `tmp/restart.txt`.
4. Confirmar `https://fragoncar.com/cortex/health` → `{"status":"ok"}`.

Ver também `DEPLOYMENT.md` e `CHATGPT_MCP.md`.

> A imagem `static/cortex-login-background.png` (1,4 MB) fica só no servidor.
