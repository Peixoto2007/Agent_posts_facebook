# Colocar a Vitrine Diária no ar com Render (grátis, sem cartão)

Leva uns 30 minutos. O Supabase já precisa estar pronto: tabelas criadas, bucket `midias`,
usuário de login criado e cadastro público desligado.

**Como fica no ar:**
- **Render**: roda o painel (o mesmo `Dockerfile`), com HTTPS e endereço `https://...onrender.com`.
- **Supabase**: guarda banco, fotos e login.
- **GitHub Actions**: acessa o painel 1 vez por dia. Isso acorda o Render e evita que o Supabase grátis pause.
- Cada `git push` publica a versão nova sozinho.

**O que você precisa ter em mãos** (não cole no chat):

| Valor | Onde pegar |
|---|---|
| Project URL do Supabase | Supabase > Project Settings > Data API |
| Secret key (`sb_secret_...`) | Supabase > Project Settings > API Keys |
| Publishable key (`sb_publishable_...`) | Supabase > Project Settings > API Keys |
| E-mail do usuário de login | O que você criou em Supabase > Authentication > Users |
| ID do App e Chave Secreta da Meta | developers.facebook.com > seu app > Configurações do app > Básico |
| Chave do Gemini | A mesma que está no seu `.env` (`GOOGLE_API_KEY`) |

---

## 1. Mandar os arquivos novos para o GitHub

```bash
cd ~/adk-workspace/my_first_agent
git add render.yaml .github/workflows/despertador.yml DEPLOY-RENDER.md .dockerignore facebook_conexao.py
git status
```

Na lista verde **não podem aparecer** `.env`, `resumo.txt` nem `.conexao_facebook.json`.

```bash
git commit -m "Deploy no Render e despertador diário"
git push
```

**O que deve aparecer:** uma linha terminando em `main -> main`.

## 2. Criar a conta no Render

1. Abra https://render.com e clique em **Get Started**.
2. Entre com **GitHub**. É o jeito mais fácil, porque o Render já enxerga os seus repositórios.
3. Se o repositório for privado, o GitHub pergunta quais repositórios liberar. Marque `my_first_agent`.

## 3. Criar o serviço pelo Blueprint

1. No painel do Render, clique em **New +** e depois em **Blueprint**.
2. Escolha o repositório `my_first_agent`. O Render encontra o `render.yaml` sozinho.
3. Ele mostra o serviço `vitrine-diaria` e pede os valores marcados como secretos:

| Campo | O que colocar |
|---|---|
| `SUPABASE_URL` | `https://xxxx.supabase.co` (sem barra no final) |
| `SUPABASE_SERVICE_KEY` | a Secret key (`sb_secret_...`) |
| `SUPABASE_ANON_KEY` | a Publishable key (`sb_publishable_...`) |
| `PAINEL_EMAILS` | o e-mail do usuário de login |
| `FACEBOOK_APP_ID` | o ID do App da Meta |
| `FACEBOOK_APP_SECRET` | a Chave Secreta do App |
| `GOOGLE_API_KEY` | a chave do Gemini |

4. Clique em **Apply**.

**O que deve acontecer:** o build começa e leva de 5 a 10 minutos na primeira vez. Acompanhe em **Logs**.
No final deve aparecer `Painel rodando em http://0.0.0.0:10000` e o status **Live** em verde.

`PAINEL_SEGREDO_SESSAO` não aparece na lista porque o Render gera esse valor sozinho.

## 4. Pegar o endereço do painel

No topo da página do serviço aparece o endereço, algo como:

```
https://vitrine-diaria.onrender.com
```

Se o nome já estiver em uso, o Render acrescenta letras no final (`vitrine-diaria-abcd.onrender.com`).
Use **exatamente** o endereço que aparecer para você nos passos seguintes.

Abra esse endereço: deve aparecer a tela **Entrar no painel**. Entre com o seu usuário.

## 5. Avisar a Meta do endereço novo

Em developers.facebook.com, abra o seu app:

1. **Facebook Login > Configurações > URIs de redirecionamento do OAuth válidos**: adicione
   `https://SEU-ENDERECO.onrender.com/conectar/facebook/retorno` e salve.
   Pode manter também o do `localhost`, para continuar testando no PC.
2. **Configurações do app > Básico > Domínios do app**: adicione `SEU-ENDERECO.onrender.com` e salve.

Enquanto o app estiver em **modo de desenvolvimento**, só quem tem função no app (você e os testadores)
consegue conectar. Para clientes de fora, o app precisa passar pela análise da Meta (App Review),
e para isso a Meta pede uma página de política de privacidade.

Depois, no painel: **Conectar com o Facebook**, escolha a Página e autorize.

## 6. Ligar o despertador diário

1. No GitHub, abra o repositório e vá em **Settings > Secrets and variables > Actions**.
2. Clique na aba **Variables** e depois em **New repository variable**.
3. Nome: `VITRINE_URL`. Valor: `https://SEU-ENDERECO.onrender.com` (sem barra no final). Salve.
4. Teste agora: aba **Actions > Despertador > Run workflow > Run workflow**.

**O que deve aparecer:** depois de 1 ou 2 minutos, um ✓ verde. No log aparece `{"ok": true}`.

Daí em diante ele roda sozinho todo dia às 9h, horário de Brasília.

O GitHub desliga agendamentos de repositórios **públicos** que ficam 60 dias sem nenhum commit.
Se você parar de mexer no projeto por muito tempo, entre em **Actions** e reative o Despertador.

## 7. Testar de ponta a ponta

1. Abra o painel e faça login.
2. Confira se a Página aparece como conectada, com a bolinha verde.
3. Envie 1 foto pelo passo 1.
4. Na foto, toque em **Escrever com IA** e agende para daqui a 15 minutos.
5. Confira o post no Planejador do Meta Business Suite.

## 8. Atualizar depois

Mudou o código? Só isto:

```bash
git add ARQUIVOS-QUE-MUDARAM
git commit -m "o que mudou"
git push
```

O Render publica a versão nova em poucos minutos (veja em **Events**).

---

## Problemas comuns

| O que aparece | Causa provável | Como resolver |
|---|---|---|
| O painel demora ~1 minuto para abrir | O Render grátis dorme depois de 15 min sem uso | É normal. Os posts agendados saem no horário mesmo assim, porque quem publica é o Facebook. |
| Logs com `Ran out of memory` ou o serviço reiniciando sem parar | O plano grátis tem 512 MB e o painel carrega bibliotecas pesadas | Me mande o log: dá para deixar o carregamento mais leve. |
| Logs com `o painel exige login, mas faltam as variáveis` e o serviço não sobe | Algum campo do passo 3 ficou vazio | Render > serviço > **Environment**, preencha e clique em **Save, rebuild and deploy**. |
| "E-mail ou senha incorretos" | Usuário não criado no Supabase ou e-mail fora de `PAINEL_EMAILS` | Confira os dois. Em `PAINEL_EMAILS`, vários e-mails são separados por vírgula. |
| Facebook mostra "URL bloqueada" | O endereço do passo 5 não bate com o do Render | Copie de novo o endereço exato do Render, com `/conectar/facebook/retorno` no final. |
| "O Supabase recusou o pedido (401)" | Chave do Supabase trocada ou com espaço sobrando | Cole de novo `SUPABASE_SERVICE_KEY` no **Environment**. |
| Foto não sobe | Arquivo acima de 50 MB, ou formato diferente de jpg, png, mp4 ou mov | Reduza o tamanho ou converta. |
| O Despertador falha no GitHub | `VITRINE_URL` vazia ou com barra no final | Confira a variável do passo 6. |

## Rodar no seu PC continua igual

- Sem `ARMAZENAMENTO` no `.env`: usa MySQL e a pasta `midias`, sem login.
- Com `ARMAZENAMENTO=supabase` e as mesmas chaves no `.env`: usa o mesmo Supabase do Render, com login.
