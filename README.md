# Cardápio Digital — Hamburgueria (preto e dourado)

Sistema completo da hamburgueria, no mesmo padrão do Bar do Zé, adaptado:
cardápio do cliente, caixa PDV, estoque, entregador, Pix direto, cartão
Mercado Pago, lista de compra, imprimir vendas e login do dono.

## Telas

| Endereço | Quem usa | O que é |
|---|---|---|
| `/cardapio` | Cliente | Cardápio preto e dourado aprovado: busca, categorias em pílulas, adicionais, balcão/retirada/entrega, telefone obrigatório, Meus pedidos |
| `/caixa` | Dono (login) | Caixa POS: pedidos Novos/Preparando/Prontos, abrir/fechar loja, notinhas, imprimir vendas |
| `/estoque` | Dono (login) | Estoque (mesma tela do caixa, aba Estoque) |
| `/entregador` | Entregador | Cadastro com foto, pegar pedido pelo número, mapa, confirmar entrega com o código de 4 dígitos do cliente |
| `/pedido/<id>` | Cliente | Tela grande pra apresentar: 🟡 AGUARDANDO PIX / 🟢 PAGO, código, QR do Pix |
| `/caixa/lista-compra` | Dono (login) | Lista de compra A4 pra imprimir (tem também `.pdf` e `.txt`) |
| `/caixa/vendas` | Dono (login) | Vendas do dia/período A4 (tem também `.pdf`) |

## Como rodar

```bash
pip install -r requirements.txt
cp .env.example .env   # preencha o MONGO_URI se tiver MongoDB
python seed.py         # cadastra os 20 lanches/bebidas no estoque (uma vez)
python app.py          # http://127.0.0.1:5000/cardapio
```

- **Com `MONGO_URI`** no `.env`: usa MongoDB de verdade (produtos, pedidos,
  configurações, senha do dono). É o modo de produção. Se o Mongo não
  responder na subida, o sistema tenta reconectar sozinho ao usar o
  registro do dono/empresa (não fica em memória pra sempre).
- **Sem `MONGO_URI`**: sobe em **modo demonstração** — produtos/pedidos
  ficam em memória e somem ao reiniciar, **mas o registro do dono e o
  cadastro da empresa ficam salvos** no arquivo local
  `dados-dono-empresa.json` do servidor (não vai no zip), pra não voltar
  ao primeiro acesso a cada reinício. Quando o Mongo voltar, esse
  registro é levado pra ele. Atenção: hospedagem com disco temporário
  (ex.: Render sem disco persistente) pode apagar o arquivo num novo
  deploy — em produção, `MONGO_URI` válido é quem guarda de verdade.
  Confira em `/api/status`: o certo é `"modo": "mongodb"`.
- Porta: variável `PORT` (padrão 5000).

## Primeiro acesso: senha do dono 🔒

1. Abra `/caixa` **logo depois de instalar, antes de divulgar o endereço**:
   quem abrir primeiro cria a senha do dono (mínimo 6 caracteres).
   Na mesma tela de registro dá pra alternar **Criar registro** /
   **Já tenho registro**: quem já fez o registro entra pelo login
   (senha do dono), sem cadastrar de novo. Depois que o registro
   existe, recarregar/reiniciar mostra direto a tela de login.
2. A senha fica guardada só com hash seguro (PBKDF2); a sessão fica em
   cookie neste aparelho por 30 dias. Botão **Sair** no topo do caixa.
3. Trocar a senha: aba **⚙️ Ajustes → 🔒 Senha do dono** (derruba os outros
   aparelhos logados).
4. **Esqueceu a senha?** Defina a variável de ambiente
   `DONO_SENHA_REDEFINIR` com uma senha nova (no `.env` ou na hospedagem),
   reinicie o serviço e entre com ela. Depois troque a senha nos Ajustes e
   **apague a variável**.
5. Sem login, caixa/estoque e as APIs do dono respondem **401 sem vazar
   dado**. O cardápio do cliente fica aberto e o entregador continua com o
   código do pedido, sem travar o fluxo dele.

## Estoque 📦

- Controle em **unidades**, com foto, custo, lucro e margem (só internos —
  o cliente nunca vê custo/lucro).
- **Entrada por caixa/fardo**: na aba **📦 Estoque** (mesma interface do Bar do Zé — cartões grandes, “Quantas caixas entraram?” + “Unidades por caixa”), botão “📦 Entrar caixa(s)” — 2 caixas de 12
  viram 24 unidades. As **unidades por caixa são configuráveis** por
  produto (confira na embalagem do fornecedor). Também tem entrada/saída
  manual em unidades e correção de contagem.
- **Mínimo** com alerta de estoque baixo, **meta** de abastecimento
  (0 = automático: mínimo + 1 caixa) e **fornecedor** + WhatsApp dele.
- **Zerou = Esgotado** no cardápio e não vende.
- Pedido novo **reserva** o estoque enquanto aguarda pagamento (não vende
  duas vezes a mesma unidade). A **baixa é automática, uma vez só, quando
  o pagamento é confirmado**. Cancelar **antes de entregar** devolve o
  estoque (ou libera a reserva, se ainda não tinha pago).

## Nota de entrada no estoque 🧾

Na aba **📦 Estoque**, botão **“🧾 Enviar nota de entrada (XML ou PDF)”**:
envie o **XML da NF-e** ou o **PDF do DANFE** da compra (máx. 5 MB, só dono
logado). O sistema lê fornecedor, chave, número, data, total e os itens
(nome, código/EAN, NCM, quantidade, unidade, custo) e abre a **tela de
conferência** — nada entra sem você confirmar. Na conferência dá pra editar
quantidade/custo, escolher se cada item **casa com um produto existente**
(sugestão por EAN, código ou nome parecido) ou **cria produto novo**, e
informar o **preço de venda** (o sistema não inventa margem; produto novo
sem preço nasce fora do cardápio até você informar). Ao confirmar, soma a
quantidade, atualiza o custo e guarda o **registro da compra com o arquivo**
(no Mongo, mesmo padrão das fotos de produto). A **mesma nota não entra duas vezes** sem aviso e confirmação.
Produto que ficar **sem foto**: o sistema pede a imagem de cada um logo em
seguida (salva igual à foto de produto), com **Pular** pra fazer depois.

- **XML é o caminho confiável.** O **PDF do DANFE** é leitura de texto
  (biblioteca `pypdf`, já no `requirements.txt`) e sempre pede conferência
  item a item: layout de DANFE varia por emissor, item pode vir quebrado ou
  faltando (dá pra adicionar à mão na conferência) e PDF que é foto/scan
  não tem texto pra ler — nesses casos peça o XML ao fornecedor.
- A quantidade entra em **unidades inteiras** (o estoque conta unidades);
  confira itens vendidos por caixa/kg e ajuste na conferência.

## Lista de compra do fornecedor 🛒

Na aba Estoque, botão **“🛒 Lista de compra”**: tudo que zerou ou baixou
do mínimo, com sugestão **em caixas** até a meta, **agrupado por
fornecedor**. Dá pra **copiar**, mandar no **WhatsApp** do fornecedor,
**imprimir** (A4), baixar **PDF** ou **texto**. Quando a compra chegar,
confira as caixas de cada item e aperte **“✅ Chegou a compra: dar
entrada no estoque”** — entra tudo de uma vez e apertar duas vezes **não duplica**.

## Cadastro da loja pelo CNPJ 🏪

No **primeiro acesso**, na mesma tela de **criar a senha do dono** (não é
nos Ajustes): digite o CNPJ da empresa, aperte **🔎 Buscar** e nome,
endereço, cidade/UF, telefone e e-mail preenchem sozinhos pela
**ReceitaWS**. Confira/ajuste à mão e aperte **✅ Salvar cadastro e criar
senha** — buscar não salva nada, o cadastro só salva junto da criação da
senha e o editado à mão é o que vale. Se a consulta falhar, preencha à mão
ou deixe em branco: a senha cria do mesmo jeito. Junto do cadastro ficam
guardados razão social, nome fantasia, situação, Simples/MEI e atividade
principal (aparecem no resuminho da tela).

- **Sem token**: API pública da ReceitaWS (grátis, só cache, até 3
  consultas/minuto) — CNPJ fora do cache dela não aparece; preencha à mão.
- **Com token**: defina `RECEITAWS_TOKEN` **só na variável de ambiente**
  da hospedagem (ex.: Render → Environment) ou no `.env` local — **nunca**
  no código, no zip ou na tela. Aí a consulta usa a API comercial
  (defasagem máxima de 30 dias).
- A consulta fica em cache no servidor por 24h por CNPJ e só funciona no
  primeiro acesso (antes da senha existir) ou com o caixa logado.

## Pagamento: dois blocos separados 💚💙

Na aba **⚙️ Ajustes** do caixa (mesma tela do Bar do Zé: Pix verde, Mercado Pago azul, senha do dono). Salvar um bloco **não apaga** o outro.
Pix/cartão/dinheiro **presenciais** (no caixa, retirada ou entrega)
continuam funcionando como sempre.

### 💚 Pix direto na conta do dono (bloco verde)

- Cadastre **chave, nome e cidade** do recebedor. Sem taxa, sem
  intermediário: o cliente recebe **QR Code + copia e cola (BR Code)** no
  valor certinho do pedido.
- O pedido fica com selo **🟡 AGUARDANDO PIX — NÃO ENTREGAR**. Pix direto
  **não confirma sozinho**: confira o dinheiro no aplicativo do seu banco,
  peça o **código de 6 caracteres** da tela do cliente, digite no card do
  pedido, marque “Vi esse dinheiro na minha conta” e aperte
  **“🟢 Recebi o Pix”**. Código errado é recusado. **Print não é pagamento.**
- Confirmado, o selo vira **🟢 PAGO**, a tela do cliente fica verde e o
  estoque baixa.
- Sem chave cadastrada, o Pix do cardápio volta a ser o presencial de antes.

### 💙 Cartão pelo Mercado Pago (bloco azulzão)

- Só **cartão de crédito/débito** no Checkout Pro (Pix é o bloco verde).
  Ative, cole o **Access Token** (fica só no servidor, na tela aparece
  mascarado), teste a credencial e ajuste **parcelas e taxas**
  (débito, crédito à vista e extra por parcela).
- A **taxa da operadora entra no valor que o cliente paga** (gross-up):
  pedido de R$ 100 com taxa de 4,99% → cliente paga R$ 105,26 e você
  recebe os R$ 100 cheios. O cliente vê a taxa antes de finalizar.
  ⚠️ Confira as taxas na sua conta do Mercado Pago — se a taxa real for
  maior que a configurada, a diferença sai do seu bolso.
- **Webhook e retorno** têm campo com botão **Copiar** pra colar no painel
  do Mercado Pago. Com **URL pública HTTPS**, o webhook confirma o cartão
  sozinho; sem ela, confira no aplicativo do Mercado Pago e confirme no
  card do pedido (“✅ Vi no Mercado Pago: cartão pago”).

## Pedidos, caixa e entregador

- Cliente escolhe **balcão, retirada ou entrega** nos botões do carrinho,
  com **telefone/WhatsApp obrigatório** (com DDD) e endereço por CEP na
  entrega. Loja fechada no caixa bloqueia pedido novo na hora.
- Caixa POS com colunas Novos/Preparando/Prontos (celular: coluna única),
  resumo do dia (**recebido hoje = só venda paga**), abrir/fechar loja e
  **fila de notinhas térmicas** (58/80 mm, imprimir automático ou depois,
  arquivo da fila) — a fila fica no servidor, não se perde.
- Entregador cadastra-se com foto, pega o pedido pelo número, o cliente
  acompanha no **mapa** e a entrega só confirma com o **código de 4
  dígitos** do cliente. Status sincronizado caixa/entregador/cliente.
  (GPS do entregador precisa de HTTPS ou do próprio aparelho.)

## Meus pedidos (histórico no aparelho) 🧾

- Fica no **celular do cliente** (`localStorage`, últimos **50** pedidos):
  número, itens, tipo, pagamento, total e status **atualizando sozinho**
  enquanto aguarda pagamento/preparo/entrega, com QR/copia e cola do Pix
  e selo AGUARDANDO/PAGO.
- **🔁 Pedir de novo** monta o carrinho com **preço e estoque de hoje**
  (item esgotado não entra e avisa). **🗑️ Limpar histórico** apaga só a
  lista daquele aparelho. Pedido antigo **não consulta o banco** — é o
  registro guardado no aparelho.

## Imprimir vendas 🧾

Na aba Pedidos do caixa, **“Imprimir vendas”**: escolha o período (sem
mexer, é hoje) e imprima em **A4** ou baixe o **PDF gerado no servidor**.
Pix, cartão e dinheiro **separados**, **só venda paga entra no total**,
taxas do cartão mostradas e **canceladas separadas**, fora do total.
A notinha térmica de cada pedido continua como antes.

## Produção (checklist honesto)

- [ ] `MONGO_URI` de produção no `.env` (senão é demonstração em memória).
- [ ] Hospedagem com **URL pública HTTPS** (webhook do Mercado Pago, GPS
      do entregador e cookie seguro do login).
- [ ] Criar a senha do dono no primeiro acesso, antes de divulgar o link.
- [ ] Cadastrar a chave Pix do dono e conferir nome/cidade no banco.
- [ ] Credencial do Mercado Pago do dono + conferir as taxas reais na
      conta + uma compra pequena de teste (Pix e cartão) antes de vender.
- [ ] Informar custo/fornecedor/unidades por caixa dos produtos no estoque.

## Estrutura

```
app.py                  servidor Flask (todas as rotas e regras)
seed.py                 cadastra os itens iniciais no estoque
templates/cardapio.html cardápio do cliente (preto e dourado)
templates/caixa.html    caixa POS + estoque + pagamentos/ajustes
templates/entregador.html tela do entregador
templates/login_dono.html login/criar senha do dono
templates/pedido.html   tela do cliente pra apresentar (PAGO/AGUARDANDO)
templates/lista_compra.html / vendas.html  folhas A4 pra imprimir
static/img/             fotos dos lanches e bebidas
requirements.txt        Flask, pymongo, dotenv, qrcode, Pillow
.env.example            modelo de configuração (sem senha nenhuma)
```

Nenhuma senha, credencial ou `.env` vai no zip — só o `.env.example`.

## Notificações push pro dono 🔔

Aviso no aparelho do dono quando entra **pedido novo** e quando um
pagamento **Mercado Pago é aprovado** (webhook). Tocar na notificação
abre o `/caixa`. Confirmação manual de pagamento no caixa não gera
push (foi o próprio dono que confirmou).

**Configurar (uma vez):**

1. Gere o par de chaves VAPID com o comando que está no `.env.example`
   (precisa do `pip install -r requirements.txt` feito).
2. Na hospedagem (Render → Environment), crie as variáveis
   `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` e `VAPID_SUBJECT`
   (`mailto:seu-email@exemplo.com`) e reinicie o serviço.
   A chave privada é segredo: só no ambiente, nunca no código/zip.
3. Abra o `/caixa` logado em cada aparelho e clique em
   **🔔 Ativar notificações** no topo. Clique de novo pra desativar
   naquele aparelho. A assinatura fica guardada no banco
   (coleção `push_assinaturas`), uma por aparelho; assinatura
   expirada/revogada é apagada sozinha no envio.
4. Pra testar sem pedido: `POST /api/dono/push/teste` logado no caixa.

**Limites honestos:**

- Precisa de **HTTPS** (o Render já entrega). Em `http://` comum o
  navegador bloqueia; só `localhost` funciona pra teste.
- A permissão é **por aparelho e por navegador**: ativou no celular,
  o computador continua sem aviso até ativar nele também.
- **iPhone:** só funciona com o caixa **instalado na tela inicial**
  (Safari → Compartilhar → Adicionar à Tela de Início, iOS 16.4+) e
  ativando por esse ícone. Na aba do Safari não chega.
- Som e vibração quem manda é o aparelho/navegador (modo silencioso,
  não perturbe e economia de bateria podem segurar o aviso).
- Sem as variáveis VAPID, o botão avisa que falta configurar e o
  resto do sistema funciona igual. Se trocar o par de chaves, cada
  aparelho desativa e ativa de novo.

## Integração iFood

Aba discreta **iFood** no painel do dono (`/dono/ifood`), sem mudar as
telas existentes:

- **Conectar**: códigozinho de vínculo (o dono autoriza no Portal do
  Parceiro, sem entregar senha), escolha da loja, refresh automático do
  token e desconectar. `IFOOD_CLIENT_ID`/`IFOOD_CLIENT_SECRET` só por
  variável de ambiente; tokens só no servidor/banco.
- **Produtos**: traz catálogo/categorias/foto/preço/adicionais com
  conferência editável (estoque, custo, preço de venda, marcar/desmarcar,
  casar com produto existente) e cria/atualiza produto + estoque sem
  duplicar. Catálogo avançado: preço/status/código PDV, quantidade
  máxima vendável, itens vendáveis/bloqueados, versão.
- **Pedidos**: eventos a cada 30s com ACK depois de processar, detalhe,
  confirmar/preparando/pronto/despachar/cancelar com motivo, rastreio,
  baixa de estoque uma vez só por código PDV, devolução no cancelamento
  e push pro dono em pedido novo.
- **Loja**: status, pausas, horários, tempo de preparo, QR de check-in.
- **Financeiro**: vendas, repasse, pagamentos, ocorrências, recebíveis,
  benefícios e arquivo de conciliação do mês.
- **Avaliações** (listar/resumo/responder), **Promoções**, **Analytics**
  D-1, **entregador iFood** (Shipping), **logística** do entregador
  próprio, **picking** e **item de mercado** (só com módulo liberado).

Sem credencial ou sem homologação de um módulo, a tela mostra aviso
claro e o resto do cardápio continua funcionando. Produção exige
homologação da aplicação em cada módulo no iFood Developer.
