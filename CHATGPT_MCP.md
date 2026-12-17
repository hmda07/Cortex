# Ligar o Cortex ao ChatGPT

O Cortex expõe um servidor MCP remoto em `https://SEU-DOMINIO/mcp`. Publique-o com HTTPS válido: o ChatGPT não liga diretamente a servidores locais ou privados.

1. Entre no Cortex e abra **Ligar ao ChatGPT**.
2. Crie uma credencial, por exemplo `ChatGPT pessoal`, e copie o token apresentado uma única vez.
3. No ChatGPT, ative o modo de programador e crie uma app MCP personalizada.
4. Use `https://SEU-DOMINIO/mcp`, autenticação Bearer e o token criado no Cortex.
5. Escolha **Scan Tools**, crie a ligação e teste-a numa conversa nova.

O Cortex disponibiliza `cortex_recent_mail` (leitura) e `cortex_store_briefing` (guarda um briefing). Revogue o token no Cortex se a ligação deixar de ser confiável.

Para produção, defina também `RATELIMIT_STORAGE_URI` com um endereço Redis. Assim, os limites de tentativas permanecem ativos após reinícios e são partilhados por todos os processos do Cortex.
