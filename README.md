# 🚜 Monitor de Mods FS22 + FS25 → Discord

Verifica o **KingMods** a cada 15 minutos (via GitHub Actions, custo zero), detecta novos mods de **Farming Simulator 22 e 25**, testa o link de download e posta um embed no canal certo do Discord.

```
.
├── main.py                          # o monitor (não precisa mexer para uso normal)
├── config.json                      # jogos, IDs dos canais (Comunidade Manzano) + regras  ← edite aqui
├── config.oficial.json              # (antigo, formato só-FS22 do servidor de teste — não é mais usado)
├── posted_mods.json                 # histórico (atualizado sozinho pelo Actions)
├── requirements.txt
└── .github/workflows/monitor_fs22.yml
```

---

## 1. Criar o bot no Discord Developer Portal

1. Acesse <https://discord.com/developers/applications> → **New Application** → dê um nome (ex.: `Monitor FS22`).
2. Menu **Bot**:
   - Clique em **Reset Token** → **Copy**. Esse é o seu `DISCORD_BOT_TOKEN`. **Não mostre para ninguém e não cole no código.**
   - Pode deixar todos os *Privileged Gateway Intents* **desligados** (o bot só envia mensagens pela API HTTP).
3. Menu **OAuth2 → URL Generator**:
   - *Scopes*: marque `bot`
   - *Bot Permissions*: `View Channels`, `Send Messages`, `Embed Links`
   - Abra a URL gerada no navegador e adicione o bot ao seu servidor.
4. Se algum canal for privado, dê ao bot (ou ao cargo dele) permissão de ver e enviar mensagens nesse canal.

## 2. Pegar os IDs dos canais

1. No Discord: **Configurações do usuário → Avançado → Modo desenvolvedor** (ligar).
2. Clique com o botão direito em cada canal → **Copiar ID do canal**.
3. Cole no `config.json`, em `"canais"`, substituindo cada `"COLE_O_ID_AQUI"`.

> Canal sem ID → os mods dessa categoria vão para `outros-mods-fs22` (e o log avisa).

### Estrutura do config.json (FS22 + FS25)

- `canal_staff`: ID do canal da staff (aviso de "sem mods novos" e alertas de erro).
- `jogos`: um bloco por jogo (`fs22`, `fs25`), cada um com suas páginas do KingMods, seus IDs de canal,
  `canal_padrao` (mods que não bateram em nenhuma regra) e `canal_packs`. Vazio = não posta, só registra no log.
- `roteamento`: regras compartilhadas. Se o jogo não tem o canal da regra, o bot tenta a próxima.
- Para adicionar outro jogo (ex.: FS19), copie um bloco de `jogos` e troque `id`, `nome`, URLs e IDs.
- Na 1ª execução de cada jogo, os mods atuais só são registrados (sem flood). O histórico guarda chaves como `fs25:85360`.

## 3. Configurar no GitHub

1. Crie um repositório e envie todos os arquivos (incluindo a pasta `.github`).
2. **Settings → Secrets and variables → Actions → New repository secret**
   - Name: `DISCORD_BOT_TOKEN`
   - Secret: o token copiado no passo 1
3. **Settings → Actions → General → Workflow permissions** → marque **Read and write permissions** → Save.
4. Aba **Actions** → *Monitor FS22* → **Run workflow**:
   - Primeiro rode com **“Só simular”** marcado: o log mostra o que seria enviado, sem postar.
   - Depois rode sem marcar. **A 1ª execução real só registra os mods atuais** (para não inundar o servidor com dezenas de posts antigos). A partir da próxima, cada mod novo é postado.

### ⚠️ Repositório público ou privado?
- **Público:** minutos de Actions ilimitados e grátis. O token continua seguro (Secrets nunca aparecem nos logs nem no código). **Recomendado.**
- **Privado:** o plano grátis tem 2.000 min/mês. Rodar a cada 15 min dá ~2.900 execuções/mês (cada uma conta como pelo menos 1 minuto), ou seja, **passa do limite**. Se precisar ser privado, troque o cron para `'*/30 * * * *'`.

> O GitHub pode atrasar execuções agendadas em horários de pico (é normal ver intervalos de 15 a 25 min). Em repositórios públicos, o agendamento é pausado após 60 dias sem atividade, mas os commits automáticos do `posted_mods.json` normalmente evitam isso.

## 3.1 Disparo externo (cron-job.org)

O agendador do GitHub (`schedule`) atrasa muito ou simplesmente não dispara em alguns repositórios. Por isso o disparo principal vem de fora:

1. GitHub → **Settings (da conta) → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**
   - *Repository access*: **Only select repositories** → `fs-mod-monitor`
   - *Permissions → Actions*: **Read and write** · Validade: 1 ano (anote para renovar)
2. Em <https://cron-job.org> → **Create cronjob**:
   - URL: `https://api.github.com/repos/Veronesiii/fs-mod-monitor/actions/workflows/monitor_fs22.yml/dispatches`
   - Schedule: a cada 15 minutos
   - *Advanced* → Method **POST**, body `{"ref":"main"}`, headers:
     - `Authorization: Bearer <token>`
     - `Accept: application/vnd.github+json`
     - `Content-Type: application/json`
   - Resposta esperada: **204**.
3. O cron do próprio workflow fica 1x por hora, só como reserva. O `concurrency` evita execuções em paralelo.

## 3.2 Aviso para a staff

Se o bot passar `intervalo_horas` (padrão 6 h) sem achar mod novo, ele manda uma mensagem curta e amigável no canal da staff dizendo que está tudo funcionando e que nada foi postado porque não saiu mod novo. O ID fica em `"canal_staff"` no `config.json` (`"aviso_staff": {"ativo": false}` desliga).

O `posted_mods.json` agora só é regravado (e commitado) quando algo muda, então o histórico de commits não enche mais a cada execução.

## 4. Como funciona o roteamento

O script lê a categoria do mod no site (ex.: `Harvesters › Cutters`) e percorre as regras de `"roteamento"` no `config.json` **de cima para baixo**. A primeira regra com uma palavra-chave que bater define o canal.

- A subcategoria é testada antes da categoria-mãe.
- Maiúsculas, acentos, hífens e plural são ignorados (`tractor` também pega `Tractors`).
- Mods da página de Packs (ou com “pack” na categoria) → `pack-de-mods`.
- Nada bateu → `canal_padrao` do jogo (FS22: `outros-mods-fs22`; FS25: não posta).

**Exemplo:** para mandar *Slurry Tanks* para fertilizantes, tire `"slurry"` da regra `implementos` e coloque na regra `tec-fertilizantes`.

## 5. Verificação do download

| Situação | O que aparece no card |
|---|---|
| `.zip` direto, íntegro, com `modDesc.xml` na raiz | ✅ pronto para o FS22 + tamanho em MB |
| `.zip` com `modDesc.xml` em subpasta | ⚠️ reempacote antes de usar |
| `.zip` sem `modDesc.xml` / corrompido | ❌ |
| Link fora do ar | ❌ Download offline (HTTP xxx) |
| ShareMods, ModsFire, MediaFire etc. ou página com contador/captcha | ⚠️ Hospedagem externa — verifique o .zip antes de extrair |
| `.zip` maior que `tamanho_max_verificacao_mb` | ✅ online, só o tamanho |

A lista de hosts externos fica em `"hosts_externos"` no `config.json`.

## 6. Se o site mudar (manutenção)

- Se o scraper parar de achar mods, o bot manda um **alerta no canal da staff** (no máximo 1 a cada 6 h) com link para o log.
- Verifique primeiro as URLs em `"paginas_monitoradas"` (abra no navegador e veja se ainda listam os mods mais novos).
- Se os links de mod mudarem de formato, ajuste `"padrao_link_mod"` (regex; o 1º grupo precisa ser o ID numérico).
- Teste local:
  ```bash
  pip install -r requirements.txt
  DRY_RUN=1 python main.py
  ```

## 7. Transferir o repositório para o colega

1. Repositório → **Settings → General →** role até **Danger Zone → Transfer ownership** → digite o usuário do colega.
2. Ele aceita pelo e-mail. **Atenção:** Secrets também são transferidos, mas confirme em *Settings → Secrets* se o `DISCORD_BOT_TOKEN` está lá. Se não estiver, recadastre.
3. Confira na aba **Actions** se os workflows estão habilitados (às vezes o GitHub pede para reativar após a transferência).
4. **Bot no Discord:** o bot continua no servidor. Para o colega também gerenciar o bot:
   - Developer Portal → **Teams → New Team** → convide o colega → mova a aplicação para o time (*General Information → Transfer App to Team*), **ou**
   - Simplesmente gere um token novo (*Reset Token*) quando ele assumir e atualize o Secret. O token antigo para de funcionar na hora.
5. Ele só precisa mexer no `config.json`; o `main.py` funciona sozinho.

## Problemas comuns

| Mensagem no log | Solução |
|---|---|
| `DISCORD_BOT_TOKEN não definida` | Secret não criado ou com nome diferente |
| `Discord recusou (401)` | Token errado/resetado → atualize o Secret |
| `Discord recusou (403)` | Bot sem permissão `Send Messages`/`Embed Links` naquele canal |
| `Canal ... não existe (404)` | ID errado no `config.json` ou bot não está no servidor |
| `HTTP 403` no KingMods repetidamente | Bloqueio anti-bot do site para IPs do GitHub. Costuma ser temporário. Se persistir, aumente o intervalo do cron |
| Push falhou no último passo | *Workflow permissions* não está em **Read and write** |
