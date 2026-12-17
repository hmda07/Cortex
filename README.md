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
- `3,18,33,48 * * * *` `cortex_maintenance_worker.py` (anexos lidos pela IA, pessoas e empresas; registo em `data/maintenance.log`)

## Correio só para conhecimento

Na página **Regras** crias regras com remetentes (endereço ou `@dominio`) e frases do assunto.
Um email da caixa de entrada que cumpra a regra é marcado como lido no servidor, mas só depois
de o Cortex o ter lido para a memória. O briefing da manhã lista o que foi marcado nas últimas 24 h.

A mesma regra pode, em vez disso, **mover para spam** (phishing e lixo): o email vai para a pasta de spam
da conta, sem ser lido para a memória. Não é apagado e recupera-se na pasta de spam.

## Limpeza noturna do HTML

A regra "Limpeza noturna do HTML dos emails já lidos" retira a cópia HTML dos emails com mais de 30 dias que
o Cortex já leu, guardando o texto visível (o mesmo que a leitura usou, por isso nada é lido duas vezes).
Não toca em emails usados por regras de negócio, recibos, avisos de ON, levantamentos ou casos.
Cron: `30 2 * * * .../python /home/fragonc2/cortex/html_cleanup_worker.py` (registo em `data/html-cleanup.log`).
O espaço libertado é reutilizado pela base de dados; o ficheiro só encolhe depois de um `VACUUM`.

## Leitura semântica: custos

- Emails recentes (até 7 dias): leitura ao vivo em Flex, limitada pelo orçamento diário de fundo nas preferências.
- Histórico mais antigo: `read_batch_worker.py` envia lotes à Batch API (metade do preço) e grava as respostas
  na mesma cache; as memórias e assuntos são criados pelo mesmo código da leitura ao vivo.
- Variáveis no `.env` (opcionais):
  - `OPENAI_READING_MODEL` (padrão `gpt-6.1-terra`), `OPENAI_READING_TIER` (padrão `flex`);
  - `CORTEX_BATCH_DAILY_USD` (padrão `1`; `0` desliga os lotes), `CORTEX_BATCH_MAX_PARTS` (padrão `5000` por lote),
    `CORTEX_BATCH_MODEL` (padrão `gpt-6-luna`, o mais barato), `CORTEX_BATCH_PARALLEL` (padrão `3` lotes em curso
    ao mesmo tempo; o worker envia no máximo um lote novo por execução).

## Modelo do briefing

Briefing, focos e assistente usam `gpt-6.2-sol` (variável `OPENAI_MODEL` no `.env` para mudar). Se o fornecedor
responder que o modelo não existe, o Cortex repete o pedido com `gpt-5.6-sol`. O custo de cada pedido fica
registado em Dados e consumo.

## Anexos: ler o máximo possível

- Localmente: texto, csv, docx, xlsx, PDF com texto, **ZIP** (lê os ficheiros de dentro) e perfis `.mobileconfig`.
- Pela IA (`input_image` / `input_file` da Responses API, em Flex): fotografias e digitalizações (jpg, png, gif, webp),
  PDF digitalizados e formatos antigos (xls, doc, ppt, rtf, odt). O texto devolvido passa a ser lido para a memória
  como qualquer documento. Até 3 tentativas; erros temporários (429) não contam.
- Imagens de assinatura (pequenas ou embutidas no HTML) ficam `ignored_inline`; logótipos sem informação `no_content`.
- O que nada consegue abrir (rar, vídeo, ficheiros acima de 20 MB) fica `unreadable` e **já não bloqueia** a leitura do email.
- Variáveis: `CORTEX_ATTACHMENT_AI_DAILY_USD` (padrão `0.75`; `0` desliga), `CORTEX_ATTACHMENT_AI_MODEL`
  (padrão `gpt-6.1-terra`), `CORTEX_ATTACHMENT_AI_TIER` (padrão `flex`).

## Pessoas e empresas

A página **Pessoas e empresas** reúne, por pessoa (endereço de email) e por empresa (domínio), os emails trocados,
as memórias e os assuntos em aberto. Correio gratuito (gmail, hotmail…) não cria empresa; colegas dos teus domínios
aparecem como internos; remetentes automáticos (noreply, API) não criam pessoa. Para quem tem pelo menos 3 memórias
a IA escreve uma ficha curta, renovada no máximo uma vez por semana quando há memórias novas
(`CORTEX_ENTITY_PROFILE_DAILY_USD`, padrão `0.30`). Memórias iguais (mesmo título e mesma afirmação) são
arquivadas, guardando qual ficou; restauram-se no arquivo da Memória.

## Resumo semanal

À segunda-feira o briefing da manhã inclui "Cortex — resumo da semana": gasto em IA por tipo, emails lidos e por ler,
anexos lidos pela IA e regras com falhas.

## Deploy

1. Fazer a alteração num ramo e abrir um pull request.
2. Depois de aprovado, copiar os ficheiros alterados para `/home/fragonc2/cortex`.
3. Reiniciar a app: atualizar `tmp/restart.txt`.
4. Confirmar `https://fragoncar.com/cortex/health` → `{"status":"ok"}`.

Ver também `DEPLOYMENT.md` e `CHATGPT_MCP.md`.

> A imagem `static/cortex-login-background.png` (1,4 MB) fica só no servidor.
