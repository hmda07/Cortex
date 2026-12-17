# Publicar o Cortex

## Antes de publicar

1. Aponte um domínio ou subdomínio exclusivo para o Cortex e ative HTTPS.
2. Crie um ambiente Python suportado pelo alojamento e instale `pip install -r requirements.txt`.
3. Defina as variáveis de `.env.example` no painel do alojamento; não guarde segredos no repositório.
4. Para gerar a chave de credenciais, execute no servidor:

   `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`

5. Configure Redis e use o respetivo URL em `RATELIMIT_STORAGE_URI`.

`OPENAI_MODEL` pode ser atualizado no painel do alojamento sem alterar o código. Mantenha `OPENAI_API_KEY` apenas no ambiente do servidor.

## cPanel/Passenger

1. Carregue o projeto para a pasta da aplicação Python.
2. Defina `CORTEX_VENV_PATH` com o caminho absoluto do ambiente Python selecionado no cPanel.
3. Escolha `passenger_wsgi.py` como ponto de arranque.
4. Reinicie a aplicação no cPanel e abra `/health`. A resposta deve ser `{"status":"ok"}`.
5. Abra uma única vez `/setup/SEU_SETUP_TOKEN` para criar o administrador. Depois disso, esta rota deixa de estar disponível.

## Ligar ao ChatGPT

Depois de confirmar o HTTPS e o login, siga `CHATGPT_MCP.md`: o URL da app no ChatGPT será `https://SEU-DOMINIO/mcp`.

## Verificação pós-publicação

- Entre com a conta de administrador.
- Adicione uma conta IMAP de teste e confirme que sincroniza em modo de leitura.
- Crie uma credencial em **Ligar ao ChatGPT** e faça Scan Tools no ChatGPT.
- Revogue o token de teste e confirme que pedidos seguintes recebem `401`.
