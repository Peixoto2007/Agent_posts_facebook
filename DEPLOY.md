# Deploy da Vitrine Diária (Cloud Run + Supabase)

Guia passo a passo. Rode **um bloco por vez** e confira o "o que deve aparecer" antes de seguir.
Todos os comandos são para o terminal do Linux, **dentro da pasta `my_first_agent`** (a raiz do repositório).

## 0. Variáveis (preencha uma vez)

Edite os valores e cole no terminal. Se fechar o terminal, cole este bloco de novo antes de continuar.

```bash
export PROJECT_ID="seu-projeto-123"        # ID do projeto no Google Cloud (passo 3)
export REGIAO="us-central1"
export SERVICO="vitrine-diaria"
export CONTA_SERVICO="vitrine-run@${PROJECT_ID}.iam.gserviceaccount.com"
cd ~/caminho/para/my_first_agent           # ajuste para a sua pasta
```

O que deve aparecer: nada (sem erro). Confira com `echo $PROJECT_ID $REGIAO $SERVICO`.

---

## 1. Visão geral

- **Cloud Run** roda o painel (`painel.py`) num container, com HTTPS pronto.
- **Supabase** guarda o banco (tabelas `midias` e `configuracoes`), as fotos (bucket `midias`) e o login do painel.
- **Secret Manager** guarda as chaves secretas; elas nunca ficam no código nem na imagem.
- **Cloud Scheduler** acessa o painel 1x por dia para manter o Supabase ativo (projetos grátis do Supabase pausam após 1 semana sem uso).

---

## 2. Supabase

### 2.1 Criar o projeto

1. Entre em https://supabase.com/dashboard e clique em **New project**.
2. Nome: `vitrine-diaria`. Região: **South America (São Paulo)**.
3. Crie uma senha forte para o banco e guarde no seu gerenciador de senhas (o painel não usa essa senha, mas você pode precisar dela).

O que deve aparecer: o projeto "Setting up..." e, depois de 1–2 minutos, a tela inicial do projeto.

### 2.2 Criar as tabelas e o bucket

1. Menu lateral: **SQL Editor** > **New query**.
2. Abra o arquivo `supabase/schema.sql` deste repositório, copie tudo, cole e clique em **Run**.

O que deve aparecer: `Success. No rows returned`.
Confira em **Table Editor** (tabelas `midias` e `configuracoes`, com o selo "RLS enabled") e em **Storage** (bucket `midias`, marcado como privado).
Pode rodar o arquivo de novo quando quiser: ele não apaga nem duplica nada.

### 2.3 Pegar as chaves

**Project Settings** > **API** (ou **API Keys**). Anote, num lugar seguro e temporário:

| O que | Vai para | Secreto? |
|---|---|---|
| Project URL (`https://xxxx.supabase.co`) | variável `SUPABASE_URL` | não |
| `anon` / `public` key | segredo `SUPABASE_ANON_KEY` | sim (guardamos como segredo mesmo assim) |
| `service_role` key | segredo `SUPABASE_SERVICE_KEY` | **SIM, muito**: dá acesso total ao banco |

Nunca coloque a `service_role` no navegador, no git ou em mensagem.

### 2.4 Criar o usuário de login do painel

**Authentication** > **Users** > **Add user** > **Create new user**:
- E-mail e senha da pessoa que vai usar o painel.
- Marque **Auto Confirm User**.

O que deve aparecer: o usuário na lista, com "Confirmed".
Esse e-mail também precisa estar na variável `PAINEL_EMAILS` (passo 6).

### 2.5 Desligar o cadastro público

**Authentication** > **Sign In / Providers** > desligue **Allow new users to sign up** > **Save**.

Assim, ninguém cria conta sozinho; só você, pelo passo 2.4.

---

## 3. Google Cloud

### 3.1 Instalar e entrar no gcloud

Se ainda não tem o gcloud, instale pelo guia oficial: https://cloud.google.com/sdk/docs/install (seção Linux). Depois:

```bash
gcloud init
```

O que deve aparecer: o navegador abre para você entrar com a conta Google; depois o terminal pergunta qual projeto usar.
Escolha um projeto existente ou **Create a new project** (o ID que você escolher é o seu `PROJECT_ID`; atualize o bloco do passo 0).

```bash
gcloud config set project $PROJECT_ID
gcloud config get-value project
```

O que deve aparecer: o seu `PROJECT_ID`.

### 3.2 Vincular o faturamento

Abra https://console.cloud.google.com/billing/linkedaccount e vincule uma conta de faturamento ao projeto.

- É **obrigatório** para usar Cloud Run, mesmo ficando no nível gratuito.
- O uso pequeno deste painel fica dentro da cota grátis mensal. No passo 11.4 você cria um alerta de orçamento para ser avisado se algo sair do esperado.

O que deve aparecer: o projeto listado com uma conta de faturamento.

### 3.3 Habilitar as APIs

```bash
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  cloudscheduler.googleapis.com
```

O que deve aparecer: `Operation "operations/..." finished successfully.` (pode demorar 1–2 minutos).

---

## 4. Segredos no Secret Manager

São **5 segredos**, com exatamente estes nomes:
`SUPABASE_SERVICE_KEY`, `SUPABASE_ANON_KEY`, `FACEBOOK_APP_SECRET`, `GOOGLE_API_KEY`, `PAINEL_SEGREDO_SESSAO`.

O nível grátis cobre 6 versões de segredo ativas por mês: com 5 sobra 1 para uma troca de chave. Não crie segredos extras.

**Importante:** nunca digite a chave direto no comando (ela fica salva no histórico do terminal, `~/.bash_history`).
Use `read -rs`, que lê sem mostrar na tela e sem ir para o histórico.

### 4.1 Segredos que você copia de algum site

Para cada um dos 4 abaixo, rode o bloco, **cole a chave e aperte Enter** (não aparece nada enquanto você cola; é normal):

```bash
read -rs VALOR && printf '%s' "$VALOR" | gcloud secrets create SUPABASE_SERVICE_KEY --data-file=- ; unset VALOR
```

```bash
read -rs VALOR && printf '%s' "$VALOR" | gcloud secrets create SUPABASE_ANON_KEY --data-file=- ; unset VALOR
```

```bash
read -rs VALOR && printf '%s' "$VALOR" | gcloud secrets create FACEBOOK_APP_SECRET --data-file=- ; unset VALOR
```

```bash
read -rs VALOR && printf '%s' "$VALOR" | gcloud secrets create GOOGLE_API_KEY --data-file=- ; unset VALOR
```

De onde vem cada um:
- `SUPABASE_SERVICE_KEY` e `SUPABASE_ANON_KEY`: passo 2.3.
- `FACEBOOK_APP_SECRET`: developers.facebook.com > seu app > **Configurações do app** > **Básico** > Chave secreta do app.
- `GOOGLE_API_KEY`: a chave do Gemini (Google AI Studio > Get API key).

O que deve aparecer em cada um: `Created version [1] of the secret [NOME].`

### 4.2 Segredo da sessão do painel (gerado na hora)

```bash
VALOR=$(python3 -c "import secrets;print(secrets.token_urlsafe(48))") && printf '%s' "$VALOR" | gcloud secrets create PAINEL_SEGREDO_SESSAO --data-file=- ; unset VALOR
```

O que deve aparecer: `Created version [1] of the secret [PAINEL_SEGREDO_SESSAO].`

### 4.3 Conferir

```bash
gcloud secrets list
```

O que deve aparecer: os 5 nomes acima.

> Para trocar uma chave depois: `read -rs VALOR && printf '%s' "$VALOR" | gcloud secrets versions add NOME --data-file=- ; unset VALOR`.
> O Cloud Run só lê a versão nova num novo deploy (passo 10). Depois de testar que funcionou, destrua a versão antiga para não acumular versões (versão desativada ainda conta; só a destruída deixa de contar): `gcloud secrets versions destroy 1 --secret=NOME` (troque `1` pelo número da versão antiga). **Isso não tem volta**, por isso só faça depois do teste.

---

## 5. Conta de serviço dedicada

O painel roda com uma conta própria (`vitrine-run`) que só tem permissão de ler os segredos.

```bash
gcloud iam service-accounts create vitrine-run --display-name "Vitrine Diaria (Cloud Run)"
```

O que deve aparecer: `Created service account [vitrine-run].`

```bash
gcloud projects add-iam-policy-binding $PROJECT_ID \
  --member "serviceAccount:$CONTA_SERVICO" \
  --role roles/secretmanager.secretAccessor
```

O que deve aparecer: `Updated IAM policy for project [...]` e uma lista de `bindings`. Se perguntar sobre "condition", escolha `None`.

---

## 6. Deploy

### 6.1 Primeiro deploy

Troque os valores marcados com `<...>` antes de rodar:
- `<SUPABASE_URL>`: Project URL do passo 2.3.
- `<FACEBOOK_APP_ID>`: ID do app (developers.facebook.com > seu app > Configurações do app > Básico).
- `<PAINEL_EMAILS>`: e-mails que podem entrar no painel. Para mais de um, use `;` no lugar da vírgula **só neste comando** (veja a observação abaixo).

```bash
gcloud run deploy $SERVICO \
  --source . \
  --region $REGIAO \
  --allow-unauthenticated \
  --max-instances 1 \
  --min-instances 0 \
  --memory 1Gi \
  --cpu 1 \
  --timeout 600 \
  --concurrency 20 \
  --service-account $CONTA_SERVICO \
  --set-env-vars "ARMAZENAMENTO=supabase,FUSO_HORARIO=America/Sao_Paulo,SUPABASE_URL=<SUPABASE_URL>,SUPABASE_BUCKET=midias,FACEBOOK_APP_ID=<FACEBOOK_APP_ID>,PAINEL_EMAILS=<PAINEL_EMAILS>,GEMINI_MODEL=gemini-3.8-flash" \
  --set-secrets "SUPABASE_SERVICE_KEY=SUPABASE_SERVICE_KEY:latest,SUPABASE_ANON_KEY=SUPABASE_ANON_KEY:latest,FACEBOOK_APP_SECRET=FACEBOOK_APP_SECRET:latest,GOOGLE_API_KEY=GOOGLE_API_KEY:latest,PAINEL_SEGREDO_SESSAO=PAINEL_SEGREDO_SESSAO:latest"
```

**Vários e-mails:** o `--set-env-vars` usa vírgula para separar variáveis. Se `PAINEL_EMAILS` tiver mais de um e-mail, troque o começo da lista por `^;^` e separe as variáveis com `;`:

```bash
  --set-env-vars "^;^ARMAZENAMENTO=supabase;FUSO_HORARIO=America/Sao_Paulo;SUPABASE_URL=<SUPABASE_URL>;SUPABASE_BUCKET=midias;FACEBOOK_APP_ID=<FACEBOOK_APP_ID>;PAINEL_EMAILS=a@exemplo.com,b@exemplo.com;GEMINI_MODEL=gemini-3.8-flash" \
```

O que deve aparecer:
- Na primeira vez, a pergunta para criar o repositório `cloud-run-source-deploy` no Artifact Registry: responda `Y`.
- `Building using Dockerfile...`, depois `Deploying...` (a primeira vez demora uns 5–10 minutos por causa do `google-adk`).
- No fim: `Service [vitrine-diaria] revision [...] has been deployed and is serving 100 percent of traffic.` e `Service URL: https://vitrine-diaria-....run.app`.

Por que essas opções:
- `--max-instances 1`: o estado do login com o Facebook (a etapa entre sair para o Facebook e voltar) fica na memória do processo. Com mais de uma instância, a volta do Facebook pode cair em outra cópia e falhar.
- `--allow-unauthenticated`: o Google não pede login para abrir a URL, porque **o próprio painel** tem login (Supabase Auth + `PAINEL_EMAILS`). Sem isso, nem a tela de login abriria.
- `--min-instances 0`: quando ninguém usa, desliga e não gasta (por isso o 1º acesso do dia é mais lento).

### 6.2 Pegar a URL e configurar o retorno do Facebook

```bash
export URL_SERVICO=$(gcloud run services describe $SERVICO --region $REGIAO --format='value(status.url)')
echo $URL_SERVICO
```

O que deve aparecer: `https://vitrine-diaria-xxxxxxxxxx-uc.a.run.app` (o seu endereço). Guarde-o.

```bash
gcloud run services update $SERVICO \
  --region $REGIAO \
  --update-env-vars FACEBOOK_REDIRECT_URI=$URL_SERVICO/conectar/facebook/retorno
```

O que deve aparecer: `Service [vitrine-diaria] revision [...] has been deployed and is serving 100 percent of traffic.`

### 6.3 Teste rápido

```bash
curl -i $URL_SERVICO/saude
```

O que deve aparecer: `HTTP/2 200` no começo da resposta.

---

## 7. Meta (Facebook)

Em https://developers.facebook.com > **Meus apps** > seu app:

1. **Facebook Login** (ou "Login do Facebook para Empresas") > **Configurações** > **URIs de redirecionamento do OAuth válidos**: adicione exatamente o valor de `echo $URL_SERVICO/conectar/facebook/retorno` e **Salvar alterações**.
   Tem que ser idêntico: `https`, sem barra no final, mesmo caminho.
2. **Configurações do app** > **Básico**:
   - **Domínios do app**: o domínio do serviço, por exemplo `vitrine-diaria-xxxxxxxxxx-uc.a.run.app` (sem `https://`).
   - **URL da Política de Privacidade**: um endereço público com a sua política de privacidade (obrigatório para tirar o app do modo de desenvolvimento).
   - **Salvar alterações**.

Fora do modo de desenvolvimento, o Facebook só aceita endereços **HTTPS**. O Cloud Run já entrega HTTPS, então não precisa fazer nada além disso.

---

## 8. Despertador (manter o Supabase ativo)

```bash
gcloud scheduler jobs create http vitrine-despertador \
  --location $REGIAO \
  --schedule "0 9 * * *" \
  --time-zone America/Sao_Paulo \
  --uri "$URL_SERVICO/saude" \
  --http-method GET
```

O que deve aparecer: um resumo do job com `state: ENABLED`.

Testar agora, sem esperar as 9h:

```bash
gcloud scheduler jobs run vitrine-despertador --location $REGIAO
```

O que deve aparecer: nada (sem erro). No console, **Cloud Scheduler** mostra "Último resultado: Sucesso" depois de alguns segundos.

O Cloud Scheduler tem 3 jobs grátis por conta; este usa 1.

---

## 9. Testar tudo

1. Abra a URL do serviço no navegador (`echo $URL_SERVICO`).
2. Faça login com o usuário criado no passo 2.4.
3. Conecte o Facebook e escolha a Página.
4. Envie 1 foto.
5. Agende para daqui a 15 minutos.
6. Confira no **Meta Business Suite** > **Planejador** se a publicação aparece agendada no horário certo.

Se algo falhar, veja os logs:

```bash
gcloud run services logs read $SERVICO --region $REGIAO --limit 50
```

---

## 10. Atualizar depois de mudar o código

Dentro da pasta `my_first_agent` (com as variáveis do passo 0 carregadas):

```bash
gcloud run deploy $SERVICO --source . --region $REGIAO
```

Esse comando curto **mantém** as variáveis, segredos, conta de serviço e limites já configurados. Só use o comando completo do passo 6.1 se quiser mudar algum desses valores (e lembre que `--set-env-vars` substitui todas as variáveis: inclua `FACEBOOK_REDIRECT_URI` junto, ou rode o passo 6.2 de novo).

O que deve aparecer: a mesma mensagem de `has been deployed and is serving 100 percent of traffic`.

---

## 11. Limites e custos

### 11.1 Cloud Run
Tem uma cota grátis mensal de uso. Com `--min-instances 0` e `--max-instances 1`, o painel só consome enquanto alguém usa ou enquanto uma publicação é processada.

### 11.2 Supabase (plano grátis)
- 500 MB de banco.
- 1 GB de arquivos no Storage.
- 50 MB por arquivo (o bucket já está configurado com esse limite).
- Pausa após 7 dias sem uso: resolvido pelo despertador do passo 8.

### 11.3 Artifact Registry (imagens)
A imagem fica guardada no Artifact Registry, que tem 0,5 GB grátis. A imagem com `google-adk` pode passar disso e custar centavos por mês. Cada deploy cria uma imagem nova, então apague as antigas de vez em quando.

Listar as imagens:

```bash
gcloud artifacts docker images list $REGIAO-docker.pkg.dev/$PROJECT_ID/cloud-run-source-deploy --include-tags
```

O que deve aparecer: uma linha por imagem, com `DIGEST` (`sha256:...`), `TAGS` e data. A que está no ar é a mais recente (tag `latest`).

Apagar uma imagem antiga (troque `sha256:...` pelo DIGEST de uma imagem **antiga**, nunca a mais recente):

```bash
gcloud artifacts docker images delete \
  $REGIAO-docker.pkg.dev/$PROJECT_ID/cloud-run-source-deploy/$SERVICO@sha256:... \
  --delete-tags
```

O que deve aparecer: uma confirmação; responda `Y`.

### 11.4 Alerta de orçamento
No console do Google Cloud: **Billing** (Faturamento) > **Budgets & alerts** (Orçamentos e alertas) > **Create budget**:
- Projeto: o seu.
- Valor: **R$ 5**.
- Mantenha os alertas padrão (50%, 90%, 100%) com aviso por e-mail.

O alerta só avisa; ele não desliga nada sozinho.

---

## 12. Problemas comuns

| Sintoma | Causa provável | Como resolver |
|---|---|---|
| Facebook mostra **"URL bloqueada"** ao conectar | O `FACEBOOK_REDIRECT_URI` não é idêntico ao cadastrado na Meta | Compare `echo $URL_SERVICO/conectar/facebook/retorno` com o passo 7.1 (https, sem barra no fim). Se a URL mudou, refaça os passos 6.2 e 7. |
| **401** ao fazer login no painel | Usuário não existe/não confirmado no Supabase, ou e-mail fora de `PAINEL_EMAILS` | Confira o passo 2.4 (Auto Confirm) e o valor de `PAINEL_EMAILS` (passo 6.1). Para mudar só essa variável: `gcloud run services update $SERVICO --region $REGIAO --update-env-vars PAINEL_EMAILS=seu@email.com` |
| Mensagem **"Supabase não configurado"** | Faltou `SUPABASE_URL` ou o segredo `SUPABASE_SERVICE_KEY` | `gcloud run services describe $SERVICO --region $REGIAO` e confira as variáveis e segredos; refaça o passo 6.1 se faltar algo. |
| Erro de permissão ao ler segredo (`Permission denied on secret`) no deploy | A conta `vitrine-run` não tem acesso | Refaça o passo 5. |
| Painel **lento no primeiro acesso** (10–30 s) | "Cold start": a instância estava desligada (`--min-instances 0`) | Normal. As próximas páginas ficam rápidas. |
| Erro ao enviar foto/vídeo grande | Arquivo acima de **50 MB** (limite do Supabase grátis) | Reduza o arquivo antes de enviar. |
| Deploy falha no build | Erro no código ou no `requirements.txt` | Veja o link "Logs are available at..." que aparece no terminal. |
| Deploy falha logo no início com erro de **permissão do build** (algo como `does not have permission` ou `missing permission`, citando `...-compute@developer.gserviceaccount.com`) | Projetos novos não dão ao build a permissão de que o `--source` precisa | Dê ao build a função de construtor e rode o deploy de novo: `gcloud projects add-iam-policy-binding $PROJECT_ID --member "serviceAccount:$(gcloud projects describe $PROJECT_ID --format='value(projectNumber)')-compute@developer.gserviceaccount.com" --role roles/run.builder` |

---

## 13. Rodar localmente (continua igual)

- **Padrão (`ARMAZENAMENTO=local`)**: usa o MySQL e a pasta `midias/`, como antes:
  ```bash
  python painel.py
  ```
- **Testar contra o Supabase no seu PC**: coloque no `.env` (que nunca vai para o git nem para a imagem) as mesmas variáveis do deploy:
  ```
  ARMAZENAMENTO=supabase
  FUSO_HORARIO=America/Sao_Paulo
  SUPABASE_URL=https://xxxx.supabase.co
  SUPABASE_BUCKET=midias
  SUPABASE_SERVICE_KEY=...
  SUPABASE_ANON_KEY=...
  PAINEL_SEGREDO_SESSAO=...
  PAINEL_EMAILS=seu@email.com
  FACEBOOK_APP_ID=...
  FACEBOOK_APP_SECRET=...
  FACEBOOK_REDIRECT_URI=http://localhost:8080/conectar/facebook/retorno
  GOOGLE_API_KEY=...
  GEMINI_MODEL=gemini-3.8-flash
  ```
  Para o login do Facebook funcionar localmente, cadastre também essa URL `http://localhost:...` na Meta (passo 7.1); com o app em modo de desenvolvimento a Meta aceita `localhost`.
