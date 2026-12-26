"""Integração iFood (Merchant API) para os cardápios do Ferrari.

Segue o guia salvo em workspace/ifood/guia-completo.md (referência oficial
developer.ifood.com.br). Regras de ouro:
- IFOOD_CLIENT_ID / IFOOD_CLIENT_SECRET só por variável de ambiente.
- accessToken/refreshToken/authorizationCodeVerifier só no servidor
  (banco ou memória do processo), nunca na tela, log, zip ou Git.
- Sem credencial ou sem homologação de um módulo, a tela avisa e o resto
  do cardápio continua funcionando.
- Importação de produtos sempre com conferência do dono; pedido baixa
  estoque uma vez só (por externalCode), cancelamento devolve.
"""
import base64
import json
import logging
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

from flask import jsonify, redirect, render_template, request, Response

BASE_PADRAO = "https://merchant-api.ifood.com.br"


def _agora():
    return datetime.now(timezone.utc)


def _iso(dt=None):
    return (dt or _agora()).isoformat()


def _norm(texto):
    t = unicodedata.normalize("NFKD", str(texto or "").strip().lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", t)


def _num(valor, padrao=0.0):
    try:
        if isinstance(valor, dict):
            valor = valor.get("value", valor.get("amount", padrao))
        return float(str(valor).replace(",", "."))
    except (TypeError, ValueError):
        return float(padrao)


def _inteiro(valor, padrao=0):
    try:
        return int(float(str(valor).replace(",", ".")))
    except (TypeError, ValueError):
        return int(padrao)


class IfErro(Exception):
    def __init__(self, status, mensagem, payload=None):
        super().__init__(mensagem)
        self.status = status
        self.mensagem = mensagem
        self.payload = payload


def _detalhe_erro(payload):
    """Extrai motivo do iFood, inclusive {"error":{"code","message"}}."""
    if not isinstance(payload, dict):
        return "", ""
    erro = payload.get("error")
    if isinstance(erro, dict):
        return (str(erro.get("code") or "")[:80],
                str(erro.get("message") or erro.get("description") or "")[:300])
    for chave in ("message", "error_description", "detail", "title", "error"):
        if payload.get(chave):
            return str(payload.get("code") or "")[:80], str(payload[chave])[:300]
    return str(payload.get("code") or "")[:80], ""


def _mensagem_erro(status, payload, modulo="iFood"):
    codigo, detalhe = _detalhe_erro(payload)
    texto = f"{codigo} {detalhe}".lower()
    # Traduções claras dos motivos mais comuns de autenticação/código.
    if any(x in texto for x in ("bad credentials", "invalid_client",
                                "invalid client", "client not found",
                                "unauthorized_client")):
        return ("O iFood recusou as credenciais da aplicação. Confira "
                "IFOOD_CLIENT_ID e IFOOD_CLIENT_SECRET no Render "
                "(Environment), sem espaço no começo/fim, e se a aplicação "
                "é do tipo distribuída. Depois gere um códigozinho novo."
                + (f" Motivo do iFood: {detalhe}" if detalhe else ""))
    if any(x in texto for x in ("expired", "expirado", "expiration")):
        return ("O código expirou. Gere um códigozinho novo, autorize no "
                "Portal do Parceiro e cole o código de autorização em até "
                "5 minutos."
                + (f" Motivo do iFood: {detalhe}" if detalhe else ""))
    if any(x in texto for x in ("already used", "already been used",
                                "já utilizado", "ja utilizado", "reused")):
        return ("Esse código já foi usado. Gere um códigozinho novo e "
                "autorize de novo no Portal do Parceiro."
                + (f" Motivo do iFood: {detalhe}" if detalhe else ""))
    if any(x in texto for x in ("authorizationcodeverifier", "verifier",
                                "authorization code", "authorizationcode",
                                "invalid_grant", "invalid code")):
        return ("O código de autorização não confere, expirou ou já foi "
                "usado. Gere um códigozinho novo, autorize no Portal do "
                "Parceiro e cole o código novo em até 5 minutos."
                + (f" Motivo do iFood: {detalhe}" if detalhe else ""))
    if status in (401, 403):
        base = (f"Módulo {modulo} sem acesso/homologação para esta loja "
                "ou token vencido. Confira a homologação da aplicação "
                "no iFood Developer e reconecte a loja se precisar.")
    elif status == 404:
        base = (f"Módulo {modulo} não encontrado para esta loja "
                "(pode não estar liberado/homologado).")
    elif status == 429:
        base = "Limite de chamadas do iFood atingido. Tente de novo em instantes."
    elif status == 422:
        base = "O iFood recusou por regra de negócio."
    elif status == 400:
        base = ("O iFood recusou a solicitação (400). Confira as "
                "credenciais da aplicação e gere um códigozinho novo.")
    else:
        base = f"O iFood respondeu erro {status}."
    return base + (f" Motivo do iFood: {detalhe}" if detalhe else "")


class _Memoria:
    """Guarda config/pedidos/eventos no Mongo do cardápio ou em memória."""

    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        if getattr(store, "db", None) is None:
            if not hasattr(store, "_ifood_memoria"):
                store._ifood_memoria = {"config": {}, "pedidos": {},
                                        "eventos": {}}
            self.mem = store._ifood_memoria
        else:
            self.mem = None
            try:
                store.db.ifood_pedidos.create_index("orderId", unique=True)
                store.db.ifood_eventos.create_index("eventId", unique=True)
            except Exception:
                pass

    # config -------------------------------------------------------------
    def config(self):
        if self.mem is not None:
            return dict(self.mem["config"])
        doc = self.store.db.ifood_config.find_one({"_id": "ifood"}) or {}
        doc.pop("_id", None)
        return doc

    def salvar_config(self, cfg):
        with self.lock:
            if self.mem is not None:
                self.mem["config"] = dict(cfg)
            else:
                self.store.db.ifood_config.replace_one(
                    {"_id": "ifood"}, dict(cfg, _id="ifood"), upsert=True)

    def atualizar_config(self, campos):
        with self.lock:
            cfg = self.config()
            cfg.update(campos)
            self.salvar_config(cfg)
            return cfg

    # pedidos ------------------------------------------------------------
    def pedido(self, order_id):
        if self.mem is not None:
            p = self.mem["pedidos"].get(order_id)
            return json.loads(json.dumps(p)) if p else None
        doc = self.store.db.ifood_pedidos.find_one({"orderId": order_id})
        if doc:
            doc.pop("_id", None)
        return doc

    def salvar_pedido(self, pedido):
        with self.lock:
            if self.mem is not None:
                self.mem["pedidos"][pedido["orderId"]] = json.loads(
                    json.dumps(pedido))
            else:
                self.store.db.ifood_pedidos.update_one(
                    {"orderId": pedido["orderId"]},
                    {"$set": pedido}, upsert=True)
        return pedido

    def listar_pedidos(self, limite=100):
        if self.mem is not None:
            lista = list(self.mem["pedidos"].values())
        else:
            lista = []
            for doc in self.store.db.ifood_pedidos.find().sort(
                    "atualizado_em", -1).limit(limite):
                doc.pop("_id", None)
                lista.append(doc)
        lista.sort(key=lambda p: p.get("atualizado_em") or "", reverse=True)
        return lista[:limite]

    def reivindicar(self, order_id, flag):
        """Marca flag uma vez só (baixa/devolução de estoque, push)."""
        with self.lock:
            atual = self.pedido(order_id)
            if not atual:
                return False
            if atual.get(flag):
                return False
            if self.mem is not None:
                self.mem["pedidos"][order_id][flag] = True
                return True
            res = self.store.db.ifood_pedidos.update_one(
                {"orderId": order_id, flag: {"$ne": True}},
                {"$set": {flag: True}})
            return bool(res.modified_count)

    # eventos ------------------------------------------------------------
    def evento_processado(self, event_id):
        if self.mem is not None:
            return event_id in self.mem["eventos"]
        return bool(self.store.db.ifood_eventos.find_one(
            {"eventId": event_id}))

    def marcar_evento(self, event_id, order_id=""):
        with self.lock:
            if self.mem is not None:
                self.mem["eventos"][event_id] = _iso()
            else:
                self.store.db.ifood_eventos.update_one(
                    {"eventId": event_id},
                    {"$set": {"eventId": event_id, "orderId": order_id,
                              "processado_em": _iso()}}, upsert=True)


class IfCliente:
    def __init__(self, memoria):
        self.mem = memoria
        self.base = (os.environ.get("IFOOD_API_BASE") or BASE_PADRAO).rstrip("/")
        self.lock = threading.RLock()

    @property
    def client_id(self):
        return (os.environ.get("IFOOD_CLIENT_ID") or "").strip()

    @property
    def client_secret(self):
        return (os.environ.get("IFOOD_CLIENT_SECRET") or "").strip()

    @property
    def configurado(self):
        return bool(self.client_id and self.client_secret)

    @property
    def faltando(self):
        faltam = []
        if not self.client_id:
            faltam.append("IFOOD_CLIENT_ID")
        if not self.client_secret:
            faltam.append("IFOOD_CLIENT_SECRET")
        return faltam

    @property
    def aviso_configuracao(self):
        if not self.faltando:
            return None
        return ("Falta configurar " + " e ".join(self.faltando) +
                " no servidor (Render > Environment) e fazer redeploy. "
                "O resto do cardápio funciona normalmente sem o iFood.")

    def _http(self, metodo, caminho, corpo=None, form=None, params=None,
              headers=None, token=None):
        url = self.base + caminho
        if params:
            limpos = {k: v for k, v in params.items()
                      if v is not None and v != ""}
            if limpos:
                url += "?" + urllib.parse.urlencode(limpos)
        dados = None
        cab = {"Accept": "application/json",
               "User-Agent": "WFSVP-Cardapio-iFood/1.0"}
        if form is not None:
            dados = urllib.parse.urlencode(form).encode()
            cab["Content-Type"] = "application/x-www-form-urlencoded"
        elif corpo is not None:
            dados = json.dumps(corpo).encode()
            cab["Content-Type"] = "application/json"
        if token:
            cab["Authorization"] = "Bearer " + token
        if headers:
            cab.update(headers)
        req = urllib.request.Request(url, data=dados, headers=cab,
                                     method=metodo)
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                bruto = resp.read()
                tipo = resp.headers.get_content_type()
                if tipo == "application/json" or bruto[:1] in (b"{", b"["):
                    return resp.status, (json.loads(bruto) if bruto else {})
                return resp.status, bruto
        except urllib.error.HTTPError as exc:
            bruto = exc.read() if hasattr(exc, "read") else b""
            try:
                payload = json.loads(bruto) if bruto else {}
            except Exception:
                payload = {"message": bruto.decode("utf-8", "ignore")[:300]}
            codigo_erro, detalhe_erro = _detalhe_erro(payload)
            logging.getLogger("ifood").warning(
                "iFood %s %s -> HTTP %s codigo=%s motivo=%s",
                metodo, caminho, exc.code, codigo_erro or "-",
                detalhe_erro or "-")
            raise IfErro(exc.code, _mensagem_erro(exc.code, payload), payload)
        except Exception as exc:
            raise IfErro(0, f"Sem conexão com o iFood agora ({exc}). "
                            "Tente de novo em instantes.")

    def token_valido(self, forcar_refresh=False):
        cfg = self.mem.config()
        token = cfg.get("accessToken") or ""
        expira = cfg.get("token_expira_em") or 0
        if token and not forcar_refresh and time.time() < expira - 120:
            return token
        refresh = cfg.get("refreshToken") or ""
        if not refresh:
            if token and not forcar_refresh:
                return token
            raise IfErro(401, "Loja iFood não conectada ou autorização "
                              "vencida. Conecte de novo pelo códigozinho.")
        with self.lock:
            cfg = self.mem.config()
            if (cfg.get("accessToken") and not forcar_refresh
                    and time.time() < (cfg.get("token_expira_em") or 0) - 120):
                return cfg["accessToken"]
            _, dados = self._http(
                "POST", "/authentication/v1.0/oauth/token",
                form={"grantType": "refresh_token",
                      "clientId": self.client_id,
                      "clientSecret": self.client_secret,
                      "refreshToken": cfg.get("refreshToken") or refresh})
            self._guardar_token(dados)
            return dados.get("accessToken") or ""

    def _guardar_token(self, dados):
        expira_em = time.time() + _inteiro(dados.get("expiresIn"), 10800)
        campos = {"accessToken": dados.get("accessToken") or "",
                  "token_expira_em": expira_em}
        if dados.get("refreshToken"):
            campos["refreshToken"] = dados["refreshToken"]
        self.mem.atualizar_config(campos)

    def chamar(self, metodo, caminho, corpo=None, params=None, headers=None,
               modulo="iFood"):
        if not self.configurado:
            raise IfErro(0, self.aviso_configuracao)
        cfg = self.mem.config()
        if not cfg.get("accessToken") and not cfg.get("refreshToken"):
            raise IfErro(401, "Loja iFood ainda não conectada. Use o "
                              "códigozinho na aba Conectar.")
        try:
            token = self.token_valido()
            return self._http(metodo, caminho, corpo=corpo, params=params,
                              headers=headers, token=token)[1]
        except IfErro as exc:
            if exc.status == 401 and cfg.get("refreshToken"):
                token = self.token_valido(forcar_refresh=True)
                return self._http(metodo, caminho, corpo=corpo,
                                  params=params, headers=headers,
                                  token=token)[1]
            exc.mensagem = _mensagem_erro(exc.status, exc.payload, modulo) \
                if exc.status else exc.mensagem
            raise

    def merchant_id(self):
        mid = (self.mem.config().get("merchantId") or "").strip()
        if not mid:
            raise IfErro(401, "Loja iFood ainda não conectada (sem loja "
                              "vinculada). Conecte pelo códigozinho.")
        return mid


# ---------------------------------------------------------------------------
# Produtos do cardápio (formatos diferentes nos 4 sistemas)
# ---------------------------------------------------------------------------
def _estoque_do_produto(produto):
    if "quantidade" in produto:
        return _inteiro(produto.get("quantidade"))
    return _inteiro(produto.get("estoque"))


def _codigo_do_produto(produto):
    return str(produto.get("codigo") or produto.get("codigo_fornecedor")
               or (produto.get("ifood") or {}).get("externalCode") or "")


def _casar_produto(store, item_id="", external_code="", nome=""):
    produtos = store.listar_produtos()
    for p in produtos:
        if item_id and (p.get("ifood") or {}).get("itemId") == item_id:
            return p
    if external_code:
        for p in produtos:
            if _codigo_do_produto(p) == str(external_code):
                return p
            if str(p.get("id")) == str(external_code):
                return p
    if nome:
        alvo = _norm(nome)
        for p in produtos:
            if _norm(p.get("nome")) == alvo:
                return p
    return None


def _gravar_extra_produto(store, produto_id, extra):
    """Grava campos ifood/adicionais sem mexer no resto do produto."""
    try:
        if getattr(store, "db", None) is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                filtro = {"_id": ObjectId(produto_id)}
            except InvalidId:
                filtro = {"id": produto_id}
            store.db.produtos.update_one(filtro, {"$set": extra})
        else:
            for p in getattr(store, "_produtos", []):
                if str(p.get("id")) == str(produto_id):
                    p.update(extra)
    except Exception:
        pass


def _baixar_foto(url):
    """Baixa a foto do produto (só https, até 2 MB). (base64, tipo) ou None."""
    if not url or not str(url).startswith("https://"):
        return None
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "WFSVP-Cardapio-iFood/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            tipo = resp.headers.get_content_type() or ""
            if not tipo.startswith("image/"):
                return None
            bruto = resp.read(2 * 1024 * 1024 + 1)
            if len(bruto) > 2 * 1024 * 1024:
                return None
            return base64.b64encode(bruto).decode(), tipo
    except Exception:
        return None


def _url_foto(image_path):
    caminho = str(image_path or "").strip()
    if not caminho:
        return ""
    if caminho.startswith("http://") or caminho.startswith("https://"):
        return caminho
    # imagePath do catálogo é caminho relativo na hospedagem de imagens
    # do iFood; se não baixar, a foto fica pendente e o dono sobe depois.
    return ("https://static-images.ifood.com.br/image/upload/"
            "t_medium/pratos/" + caminho.lstrip("/"))


def _preco_de(obj):
    if not isinstance(obj, dict):
        return _num(obj)
    for chave in ("price", "unitPrice", "originalPrice", "value"):
        if chave in obj:
            return _num(obj[chave])
    return 0.0


def _normalizar_item_catalogo(bruto, categoria):
    item = bruto.get("item") if isinstance(bruto.get("item"), dict) else bruto
    produtos = bruto.get("products") or item.get("products") or []
    produto = item.get("product") if isinstance(item.get("product"), dict) else {}
    if not produto and produtos:
        produto = next((p for p in produtos
                        if p.get("id") == item.get("productId")),
                       produtos[0])
    grupos = []
    for grupo in (bruto.get("optionGroups") or item.get("optionGroups")
                  or []):
        opcoes = []
        for opcao in grupo.get("options") or []:
            prod_op = opcao.get("product") or {}
            opcoes.append({
                "nome": prod_op.get("name") or opcao.get("name") or "",
                "preco": round(_preco_de(opcao), 2),
                "externalCode": str(opcao.get("externalCode")
                                    or prod_op.get("externalCode") or ""),
                "status": opcao.get("status") or "",
            })
        grupos.append({
            "nome": grupo.get("name") or "Adicionais",
            "minimo": _inteiro(grupo.get("min", grupo.get("minimum", 0))),
            "maximo": _inteiro(grupo.get("max", grupo.get("maximum", 0))),
            "opcoes": opcoes,
        })
    image_path = produto.get("imagePath") or item.get("imagePath") or ""
    return {
        "itemId": str(item.get("id") or ""),
        "productId": str(produto.get("id") or item.get("productId") or ""),
        "externalCode": str(item.get("externalCode")
                            or produto.get("externalCode") or ""),
        "categoria": categoria,
        "nome": produto.get("name") or item.get("name") or "",
        "descricao": produto.get("description") or item.get("description") or "",
        "preco_ifood": round(_preco_de(item) or _preco_de(produto), 2),
        "status": item.get("status") or "",
        "imagePath": image_path,
        "imagem_url": _url_foto(image_path),
        "adicionais": grupos,
    }


def _salvar_produto_importado(store, dados, existente):
    """Cria/atualiza produto+estoque no formato de cada cardápio."""
    modo = dados.get("estoque_modo") or "definir"
    qtd = max(0, _inteiro(dados.get("quantidade")))
    if existente and modo == "manter":
        quantidade = _estoque_do_produto(existente)
    elif existente and modo == "somar":
        quantidade = _estoque_do_produto(existente) + qtd
    else:
        quantidade = qtd
    foto = _baixar_foto(dados.get("imagem_url"))
    foto_pendente = bool(dados.get("imagem_url")) and not foto \
        and not (existente or {}).get("imagem_base64") \
        and not (existente or {}).get("imagem")
    extra = {
        "ifood": {"itemId": dados.get("itemId") or "",
                  "productId": dados.get("productId") or "",
                  "externalCode": dados.get("externalCode") or "",
                  "imagePath": dados.get("imagePath") or "",
                  "importado_em": _iso()},
        "adicionais": dados.get("adicionais") or [],
    }
    if hasattr(store, "criar_produto"):
        campos = {
            "nome": dados["nome"], "categoria": dados.get("categoria") or "Geral",
            "descricao": dados.get("descricao") or "",
            "preco": round(_num(dados.get("preco")), 2),
            "custo": round(_num(dados.get("custo")), 2),
            "quantidade": quantidade, "controla_estoque": True,
            "controlar_estoque": True,
            "ativo": dados.get("ativo", True),
            "codigo": dados.get("externalCode") or "",
            "codigo_fornecedor": dados.get("externalCode") or "",
        }
        if foto:
            campos["imagem_base64"], campos["imagem_tipo"] = foto
        if existente:
            produto = store.atualizar_produto(existente["id"], campos)
        else:
            produto = store.criar_produto(campos)
    else:  # Bar do Zé: salvar_produto com dict completo
        produto = dict(existente or {})
        produto.update({
            "id": produto.get("id") or uuid.uuid4().hex[:12],
            "nome": dados["nome"],
            "categoria": dados.get("categoria") or produto.get("categoria")
            or "Petiscos",
            "descricao": dados.get("descricao") or "",
            "preco": round(_num(dados.get("preco")), 2),
            "custo": round(_num(dados.get("custo")), 2),
            "estoque": quantidade, "controlar_estoque": True,
            "ativo": dados.get("ativo", True),
            "codigo": dados.get("externalCode") or "",
            "ordem": produto.get("ordem", len(store.listar_produtos())),
            "criado_em": produto.get("criado_em") or _iso(),
        })
        produto.setdefault("alcoolico", False)
        produto.setdefault("estoque_minimo", 6)
        produto.setdefault("estoque_meta", 0)
        if foto:
            produto["imagem"] = f"data:{foto[1]};base64,{foto[0]}"
        elif dados.get("imagem_url") and not produto.get("imagem"):
            produto["imagem"] = dados["imagem_url"]
        produto = store.salvar_produto(produto)
    _gravar_extra_produto(store, produto["id"], extra)
    return produto, foto_pendente


def _mexer_estoque(store, produto, delta):
    """delta negativo baixa, positivo devolve. Retorna (antes, depois)."""
    antes = _estoque_do_produto(produto)
    depois = max(0, antes + delta)
    if hasattr(store, "atualizar_produto"):
        store.atualizar_produto(produto["id"], {"quantidade": depois})
    else:
        copia = dict(produto)
        copia["estoque"] = depois
        store.salvar_produto(copia)
    return antes, depois


def _itens_do_pedido(detalhe):
    """[(externalCode, nome, quantidade)] incluindo adicionais com código."""
    itens = []
    for item in detalhe.get("items") or []:
        qtd = max(1, _inteiro(item.get("quantity"), 1))
        itens.append((str(item.get("externalCode") or ""),
                      item.get("name") or "", qtd))
        for opcao in item.get("options") or []:
            codigo = str(opcao.get("externalCode") or "")
            if codigo:
                itens.append((codigo, opcao.get("name") or "",
                              qtd * max(1, _inteiro(
                                  opcao.get("quantity"), 1))))
    return itens


def _resumo_pedido(detalhe, status_evento=""):
    cliente = detalhe.get("customer") or {}
    total = detalhe.get("total") or {}
    entrega = detalhe.get("delivery") or {}
    endereco = entrega.get("deliveryAddress") or {}
    itens = []
    for item in detalhe.get("items") or []:
        itens.append({
            "nome": item.get("name") or "",
            "quantidade": _inteiro(item.get("quantity"), 1),
            "preco": round(_preco_de(item), 2),
            "externalCode": str(item.get("externalCode") or ""),
            "observacao": item.get("observations") or "",
            "adicionais": [{"nome": o.get("name") or "",
                            "quantidade": _inteiro(o.get("quantity"), 1),
                            "preco": round(_preco_de(o), 2)}
                           for o in item.get("options") or []],
        })
    detalhe_limpo = json.loads(json.dumps(detalhe, default=str))
    if isinstance(detalhe_limpo.get("customer"), dict):
        detalhe_limpo["customer"].pop("documentNumber", None)
    return {
        "orderId": str(detalhe.get("id") or ""),
        "displayId": detalhe.get("displayId") or detalhe.get("shortId") or "",
        "status": status_evento or detalhe.get("status") or "",
        "salesChannel": detalhe.get("salesChannel") or "",
        "criado_em": detalhe.get("createdAt") or _iso(),
        "cliente": cliente.get("name") or "",
        "telefone": ((cliente.get("phone") or {}).get("number")
                     if isinstance(cliente.get("phone"), dict)
                     else cliente.get("phone") or ""),
        "endereco": ", ".join(str(endereco.get(k)) for k in
                              ("streetName", "streetNumber", "neighborhood",
                               "city") if endereco.get(k)),
        "total": round(_num(total.get("orderAmount", total.get("subTotal", 0))), 2),
        "itens": itens,
        "detalhe": detalhe_limpo,
        "atualizado_em": _iso(),
    }


# ---------------------------------------------------------------------------
# Registro das rotas /api/dono/ifood/... (login do dono já protege) e da
# página discreta /dono/ifood no painel do dono.
# ---------------------------------------------------------------------------
def registrar_ifood(app, store, sessao_valida, push_fn=None,
                    tema=None, voltar_url="/caixa", nome_loja="Cardápio"):
    memoria = _Memoria(store)
    cliente = IfCliente(memoria)
    tema = tema or {}

    def erro(exc):
        status = exc.status if isinstance(exc, IfErro) else 500
        mensagem = exc.mensagem if isinstance(exc, IfErro) else str(exc)
        # Log só com rota/status/motivo traduzido; nunca segredo/token/código.
        logging.getLogger("ifood").warning(
            "iFood rota %s -> %s: %s", request.path, status, mensagem)
        codigo = status if 400 <= status <= 599 else 502
        return jsonify({"ok": False, "erro": mensagem,
                        "motivo": mensagem,
                        "indisponivel": status in (401, 403, 404)}), codigo

    def corpo():
        return request.get_json(silent=True) or {}

    def status_publico():
        cfg = memoria.config()
        pendente = cfg.get("pendente") or {}
        return {
            "ok": True,
            "configurado": cliente.configurado,
            "conectado": bool(cfg.get("merchantId")
                              and (cfg.get("accessToken")
                                   or cfg.get("refreshToken"))),
            "aguardando_loja": bool(cfg.get("aguardando_loja")),
            "lojas": cfg.get("lojas_pendentes") or [],
            "merchantId": cfg.get("merchantId") or "",
            "merchantNome": cfg.get("merchantNome") or "",
            "conectado_em": cfg.get("conectado_em") or "",
            "ultimo_polling": cfg.get("ultimo_polling") or "",
            "ultimo_erro": cfg.get("ultimo_erro") or "",
            "codigo_pendente": pendente.get("userCode") or "",
            "link_pendente": pendente.get("verificationUrlComplete")
            or pendente.get("verificationUrl") or "",
            "aviso_configuracao": cliente.aviso_configuracao,
        }

    # -- página ------------------------------------------------------------
    @app.route("/dono/ifood")
    def ifood_pagina():
        if not sessao_valida():
            return redirect(voltar_url)
        return render_template(
            "ifood.html", tema=tema, voltar_url=voltar_url,
            nome_loja=nome_loja)

    @app.route("/api/dono/ifood/status")
    def ifood_status():
        return jsonify(status_publico())

    # -- conectar loja (códigozinho) ---------------------------------------
    @app.route("/api/dono/ifood/conectar/codigo", methods=["POST"])
    def ifood_gerar_codigo():
        if not cliente.configurado:
            return erro(IfErro(0, status_publico()["aviso_configuracao"]))
        try:
            _, dados = cliente._http(
                "POST", "/authentication/v1.0/oauth/userCode",
                # Doc oficial: userCode leva SÓ clientId. Mandar
                # clientSecret aqui faz o iFood responder 400.
                form={"clientId": cliente.client_id})
        except IfErro as exc:
            return erro(exc)
        memoria.atualizar_config({"pendente": {
            "userCode": dados.get("userCode") or "",
            "verifier": dados.get("authorizationCodeVerifier") or "",
            "verificationUrl": dados.get("verificationUrl") or "",
            "verificationUrlComplete":
                dados.get("verificationUrlComplete") or "",
            "criado_em": _iso(),
            "expira_em": time.time() + _inteiro(dados.get("expiresIn"), 600),
        }})
        return jsonify({
            "ok": True, "userCode": dados.get("userCode") or "",
            "verificationUrl": dados.get("verificationUrl") or "",
            "verificationUrlComplete":
                dados.get("verificationUrlComplete") or "",
            "mensagem": "Abra o link, autorize no Portal do Parceiro "
                        "(o código vale poucos minutos) e cole aqui o "
                        "código de autorização que o portal devolver."})

    def _vincular_loja(merchant_id, nome=""):
        memoria.atualizar_config({
            "merchantId": merchant_id, "merchantNome": nome,
            "conectado_em": _iso(), "aguardando_loja": False,
            "lojas_pendentes": [], "pendente": {}, "ultimo_erro": ""})

    @app.route("/api/dono/ifood/conectar/confirmar", methods=["POST"])
    def ifood_confirmar_codigo():
        if not cliente.configurado:
            return erro(IfErro(0, cliente.aviso_configuracao))
        codigo = str(corpo().get("authorizationCode") or "").strip()
        pendente = memoria.config().get("pendente") or {}
        if pendente.get("expira_em") and time.time() > pendente["expira_em"]:
            memoria.atualizar_config({"pendente": {}})
            return jsonify({"ok": False, "erro": "O códigozinho expirou "
                            "(vale 10 minutos). Gere um códigozinho novo, "
                            "autorize no Portal do Parceiro e cole o código "
                            "de autorização em até 5 minutos.",
                            "motivo": "códigozinho expirado"}), 400
        if not codigo:
            return jsonify({"ok": False, "erro": "Cole o código de "
                            "autorização que o Portal do Parceiro "
                            "devolveu."}), 400
        if not pendente.get("verifier"):
            return jsonify({"ok": False, "erro": "Gere o códigozinho "
                            "primeiro (ele expira em poucos minutos)."}), 400
        try:
            _, dados = cliente._http(
                "POST", "/authentication/v1.0/oauth/token",
                form={"grantType": "authorization_code",
                      "clientId": cliente.client_id,
                      "clientSecret": cliente.client_secret,
                      "authorizationCode": codigo,
                      "authorizationCodeVerifier": pendente["verifier"]})
            cliente._guardar_token(dados)
            lojas = cliente.chamar("GET", "/merchant/v1.0/merchants",
                                   modulo="Merchant")
        except IfErro as exc:
            return erro(exc)
        lojas = lojas if isinstance(lojas, list) else lojas.get("merchants") or []
        resumo = [{"id": str(l.get("id") or ""), "nome": l.get("name") or ""}
                  for l in lojas if l.get("id")]
        if len(resumo) == 1:
            _vincular_loja(resumo[0]["id"], resumo[0]["nome"])
            return jsonify({"ok": True, "conectado": True,
                            "loja": resumo[0],
                            "mensagem": "Loja iFood conectada!"})
        memoria.atualizar_config({"aguardando_loja": True,
                                  "lojas_pendentes": resumo,
                                  "pendente": {}})
        return jsonify({"ok": True, "conectado": False, "lojas": resumo,
                        "mensagem": "Autorizado! Escolha qual loja é "
                                    "deste cardápio."})

    @app.route("/api/dono/ifood/conectar/loja", methods=["POST"])
    def ifood_escolher_loja():
        merchant_id = str(corpo().get("merchantId") or "").strip()
        lojas = memoria.config().get("lojas_pendentes") or []
        escolhida = next((l for l in lojas if l["id"] == merchant_id), None)
        if not escolhida:
            return jsonify({"ok": False, "erro": "Loja não está na lista "
                            "autorizada. Conecte de novo."}), 400
        _vincular_loja(escolhida["id"], escolhida["nome"])
        return jsonify({"ok": True, "conectado": True, "loja": escolhida})

    @app.route("/api/dono/ifood/desconectar", methods=["POST"])
    def ifood_desconectar():
        memoria.salvar_config({})
        return jsonify({"ok": True,
                        "mensagem": "Loja iFood desconectada deste cardápio."})

    # -- catálogo: trazer produtos com conferência --------------------------
    @app.route("/api/dono/ifood/catalogo/preview")
    def ifood_catalogo_preview():
        try:
            mid = cliente.merchant_id()
            base = f"/catalog/v2.0/merchants/{mid}"
            catalogos = cliente.chamar("GET", base + "/catalogs",
                                       modulo="Catalog")
            catalogos = catalogos if isinstance(catalogos, list) else []
            catalogo = next(
                (c for c in catalogos
                 if str(c.get("context") or "").upper() == "DEFAULT"),
                catalogos[0] if catalogos else None)
            if not catalogo:
                return jsonify({"ok": True, "itens": [],
                                "mensagem": "Nenhum catálogo encontrado "
                                            "nesta loja do iFood."})
            categorias = cliente.chamar(
                "GET", f"{base}/catalogs/{catalogo['id']}/categories",
                modulo="Catalog")
            itens = []
            for categoria in categorias or []:
                nome_cat = categoria.get("name") or "Geral"
                brutos = categoria.get("items")
                if brutos is None:
                    brutos = cliente.chamar(
                        "GET", f"{base}/categories/{categoria['id']}/items",
                        modulo="Catalog")
                for bruto in brutos or []:
                    item = _normalizar_item_catalogo(bruto, nome_cat)
                    if not item["nome"] and item["itemId"]:
                        try:
                            completo = cliente.chamar(
                                "GET", f"{base}/items/{item['itemId']}/flat",
                                modulo="Catalog")
                            item = _normalizar_item_catalogo(completo,
                                                             nome_cat)
                        except IfErro:
                            pass
                    existente = _casar_produto(
                        store, item["itemId"], item["externalCode"],
                        item["nome"])
                    item["existente_id"] = existente["id"] if existente else ""
                    item["existente_nome"] = existente["nome"] if existente else ""
                    item["estoque_atual"] = (_estoque_do_produto(existente)
                                             if existente else 0)
                    item["preco_atual"] = (existente.get("preco")
                                           if existente else None)
                    itens.append(item)
            return jsonify({"ok": True, "catalogo": catalogo.get("id"),
                            "itens": itens})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/catalogo/importar", methods=["POST"])
    def ifood_catalogo_importar():
        criados = atualizados = fotos_pendentes = 0
        erros = []
        for dados in corpo().get("itens") or []:
            if not dados.get("incluir", True):
                continue
            nome = str(dados.get("nome") or "").strip()
            if not nome or _num(dados.get("preco")) <= 0:
                erros.append(f"{nome or 'Item sem nome'}: nome/preço inválido.")
                continue
            dados["nome"] = nome
            existente = None
            if dados.get("existente_id"):
                existente = store.obter_produto(dados["existente_id"])
            if not existente:
                existente = _casar_produto(
                    store, dados.get("itemId"), dados.get("externalCode"),
                    nome)
            try:
                _, pendente = _salvar_produto_importado(store, dados,
                                                       existente)
                if existente:
                    atualizados += 1
                else:
                    criados += 1
                fotos_pendentes += 1 if pendente else 0
            except Exception as exc:
                erros.append(f"{nome}: {exc}")
        return jsonify({"ok": not erros, "criados": criados,
                        "atualizados": atualizados,
                        "fotos_pendentes": fotos_pendentes, "erros": erros,
                        "mensagem": f"Importação concluída: {criados} "
                                    f"criado(s), {atualizados} atualizado(s)."
                                    + (f" {fotos_pendentes} foto(s) não "
                                       "baixaram — suba no Estoque."
                                       if fotos_pendentes else "")})

    @app.route("/api/dono/ifood/catalogo/acao", methods=["POST"])
    def ifood_catalogo_acao():
        """Ações avançadas do Catalog (preço/status/estoque vendável etc.)."""
        dados = corpo()
        acao = dados.get("acao") or ""
        try:
            mid = cliente.merchant_id()
            base = f"/catalog/v2.0/merchants/{mid}"
            rotas = {
                "versao": ("GET", base + "/catalog/version"),
                "vendaveis": ("GET", base + f"/catalogs/{dados.get('catalogId')}/sellableItems"),
                "bloqueados": ("GET", base + f"/catalogs/{dados.get('catalogId')}/unsellableItems"),
                "changelog": ("GET", base + f"/catalogs/{dados.get('catalogId')}/changelog"),
                "criar_categoria": ("POST", base + "/categories"),
                "salvar_item": ("PUT", base + "/items"),
                "preco_item": ("PATCH", base + "/items/price"),
                "status_item": ("PATCH", base + "/items/status"),
                "codigo_item": ("PATCH", base + "/items/externalCode"),
                "preco_adicional": ("PATCH", base + "/options/price"),
                "status_adicional": ("PATCH", base + "/options/status"),
                "codigo_adicional": ("PATCH", base + "/options/externalCode"),
                "estoque_vendavel": ("POST", base + "/inventory"),
                "remover_estoque_vendavel": ("POST", base + "/inventory/batchDelete"),
                "upload_foto": ("POST", base + "/image/upload"),
                "produtos": ("GET", base + "/products"),
            }
            if acao == "estoque_vendavel_consultar":
                resultado = cliente.chamar(
                    "GET", base + f"/inventory/{dados.get('productId')}",
                    modulo="Catalog")
            elif acao == "lote":
                resultado = cliente.chamar(
                    "GET", base + f"/batch/{dados.get('batchId')}",
                    modulo="Catalog")
            elif acao in rotas:
                metodo, caminho = rotas[acao]
                resultado = cliente.chamar(
                    metodo, caminho,
                    corpo=dados.get("dados") if metodo != "GET" else None,
                    modulo="Catalog")
            else:
                return jsonify({"ok": False, "erro": "Ação de catálogo "
                                "desconhecida."}), 400
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    # -- pedidos iFood -------------------------------------------------------
    def _aplicar_estoque_pedido(pedido):
        order_id = pedido["orderId"]
        status = str(pedido.get("status") or "").upper()
        if status in ("CONFIRMED", "CFM", "PREPARATION_STARTED",
                      "READY_TO_PICKUP", "RTP", "DISPATCHED", "DSP",
                      "CONCLUDED", "CON"):
            if memoria.reivindicar(order_id, "estoque_baixado"):
                movimentos = []
                for codigo, nome, qtd in _itens_do_pedido(
                        pedido.get("detalhe") or {}):
                    produto = _casar_produto(store, "", codigo, nome)
                    if not produto:
                        movimentos.append({"nome": nome, "quantidade": qtd,
                                           "erro": "produto não casado"})
                        continue
                    antes, depois = _mexer_estoque(store, produto, -qtd)
                    movimentos.append({"produto_id": produto["id"],
                                       "nome": produto["nome"],
                                       "quantidade": qtd, "antes": antes,
                                       "depois": depois})
                atual = memoria.pedido(order_id) or pedido
                atual["movimentos_estoque"] = movimentos
                memoria.salvar_pedido(atual)
        elif status in ("CANCELLED", "CAN"):
            atual = memoria.pedido(order_id) or pedido
            if atual.get("estoque_baixado") and memoria.reivindicar(
                    order_id, "estoque_devolvido"):
                for mov in atual.get("movimentos_estoque") or []:
                    if mov.get("produto_id"):
                        produto = store.obter_produto(mov["produto_id"])
                        if produto:
                            _mexer_estoque(store, produto,
                                           _inteiro(mov.get("quantidade")))

    def _processar_evento(evento):
        order_id = str(evento.get("orderId") or "")
        if not order_id:
            return True
        detalhe = cliente.chamar("GET", f"/order/v1.0/orders/{order_id}",
                                 modulo="Order")
        status = evento.get("fullCode") or evento.get("code") or ""
        anterior = memoria.pedido(order_id) or {}
        pedido = _resumo_pedido(detalhe, status)
        for flag in ("estoque_baixado", "estoque_devolvido",
                     "push_enviado", "movimentos_estoque"):
            if anterior.get(flag):
                pedido[flag] = anterior[flag]
        memoria.salvar_pedido(pedido)
        if status in ("PLACED", "PLC") and push_fn and memoria.reivindicar(
                order_id, "push_enviado"):
            try:
                push_fn("Pedido novo no iFood",
                        f"Pedido {pedido.get('displayId') or ''} · "
                        f"{pedido.get('cliente') or 'cliente'} · "
                        f"R$ {pedido.get('total', 0):.2f}".replace(".", ","),
                        url="/dono/ifood", tag=f"ifood-{order_id}")
            except Exception:
                pass
        _aplicar_estoque_pedido(memoria.pedido(order_id) or pedido)
        return True

    def sincronizar_pedidos():
        mid = cliente.merchant_id()
        eventos = cliente.chamar(
            "GET", "/events/v1.0/events:polling",
            headers={"x-polling-merchants": mid}, modulo="Events")
        eventos = eventos if isinstance(eventos, list) else []
        ack, processados, falhas = [], 0, []
        for evento in eventos:
            event_id = str(evento.get("id") or "")
            if event_id and memoria.evento_processado(event_id):
                ack.append({"id": event_id})
                continue
            try:
                _processar_evento(evento)
                processados += 1
                if event_id:
                    ack.append({"id": event_id})
            except IfErro as exc:
                # Detalhe ainda indisponível (404): não dá ACK, o evento
                # volta no próximo polling (guia: tentar de novo).
                falhas.append(exc.mensagem)
        if ack:
            cliente.chamar("POST", "/events/v1.0/events/acknowledgment",
                           corpo=ack, modulo="Events")
            for item in ack:
                memoria.marcar_evento(item["id"])
        memoria.atualizar_config({"ultimo_polling": _iso(),
                                  "ultimo_erro": falhas[0] if falhas else ""})
        return {"eventos": len(eventos), "processados": processados,
                "falhas": falhas}

    @app.route("/api/dono/ifood/pedidos")
    def ifood_pedidos():
        pedidos = [{k: v for k, v in p.items() if k != "detalhe"}
                   for p in memoria.listar_pedidos()]
        return jsonify({"ok": True, "pedidos": pedidos,
                        "status": status_publico()})

    @app.route("/api/dono/ifood/pedidos/sincronizar", methods=["POST"])
    def ifood_pedidos_sincronizar():
        try:
            resultado = sincronizar_pedidos()
            return jsonify({"ok": True, **resultado})
        except IfErro as exc:
            memoria.atualizar_config({"ultimo_erro": exc.mensagem})
            return erro(exc)

    @app.route("/api/dono/ifood/pedidos/<order_id>")
    def ifood_pedido_detalhe(order_id):
        try:
            detalhe = cliente.chamar(
                "GET", f"/order/v1.0/orders/{order_id}", modulo="Order")
            anterior = memoria.pedido(order_id) or {}
            pedido = _resumo_pedido(detalhe, anterior.get("status") or "")
            for flag in ("estoque_baixado", "estoque_devolvido",
                         "push_enviado", "movimentos_estoque"):
                if anterior.get(flag):
                    pedido[flag] = anterior[flag]
            memoria.salvar_pedido(pedido)
            return jsonify({"ok": True, "pedido": pedido})
        except IfErro as exc:
            local = memoria.pedido(order_id)
            if local:
                return jsonify({"ok": True, "pedido": local,
                                "aviso": exc.mensagem})
            return erro(exc)

    @app.route("/api/dono/ifood/pedidos/<order_id>/acao", methods=["POST"])
    def ifood_pedido_acao(order_id):
        dados = corpo()
        acao = dados.get("acao") or ""
        rotas = {"confirmar": "confirm", "preparando": "startPreparation",
                 "pronto": "readyToPickup", "despachar": "dispatch"}
        try:
            if acao in rotas:
                cliente.chamar(
                    "POST", f"/order/v1.0/orders/{order_id}/{rotas[acao]}",
                    corpo={}, modulo="Order")
                novo_status = {"confirmar": "CONFIRMED",
                               "preparando": "PREPARATION_STARTED",
                               "pronto": "READY_TO_PICKUP",
                               "despachar": "DISPATCHED"}[acao]
            elif acao == "cancelar":
                codigo = str(dados.get("motivo_codigo") or "").strip()
                if not codigo:
                    return jsonify({"ok": False, "erro": "Escolha o motivo "
                                    "do cancelamento."}), 400
                cliente.chamar(
                    "POST",
                    f"/order/v1.0/orders/{order_id}/requestCancellation",
                    corpo={"cancellationCode": codigo,
                           "reason": str(dados.get("motivo_texto") or "")},
                    modulo="Order")
                novo_status = "CANCELLATION_REQUESTED"
            elif acao == "validar_codigo_retirada":
                resultado = cliente.chamar(
                    "POST",
                    f"/order/v1.0/orders/{order_id}/validatePickupCode",
                    corpo={"code": str(dados.get("codigo") or "")},
                    modulo="Order")
                return jsonify({"ok": True, "resultado": resultado})
            else:
                return jsonify({"ok": False, "erro": "Ação de pedido "
                                "desconhecida."}), 400
            # Atualiza detalhe/status e baixa estoque uma vez só.
            try:
                detalhe = cliente.chamar(
                    "GET", f"/order/v1.0/orders/{order_id}", modulo="Order")
                anterior = memoria.pedido(order_id) or {}
                pedido = _resumo_pedido(detalhe, novo_status)
                for flag in ("estoque_baixado", "estoque_devolvido",
                             "push_enviado", "movimentos_estoque"):
                    if anterior.get(flag):
                        pedido[flag] = anterior[flag]
                memoria.salvar_pedido(pedido)
                _aplicar_estoque_pedido(memoria.pedido(order_id) or pedido)
            except IfErro:
                atual = memoria.pedido(order_id)
                if atual:
                    atual["status"] = novo_status
                    atual["atualizado_em"] = _iso()
                    memoria.salvar_pedido(atual)
                    _aplicar_estoque_pedido(atual)
            return jsonify({"ok": True, "status": novo_status,
                            "mensagem": "Ação enviada ao iFood."})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/pedidos/<order_id>/motivos-cancelamento")
    def ifood_motivos_cancelamento(order_id):
        try:
            motivos = cliente.chamar(
                "GET", f"/order/v1.0/orders/{order_id}/cancellationReasons",
                modulo="Order")
            return jsonify({"ok": True, "motivos": motivos})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/pedidos/<order_id>/rastreio")
    def ifood_pedido_rastreio(order_id):
        try:
            resultado = cliente.chamar(
                "GET", f"/order/v1.0/orders/{order_id}/tracking",
                modulo="Order")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    # -- loja / merchant ------------------------------------------------------
    @app.route("/api/dono/ifood/loja")
    def ifood_loja():
        try:
            mid = cliente.merchant_id()
        except IfErro as exc:
            return erro(exc)
        base = f"/merchant/v1.0/merchants/{mid}"
        partes = {"detalhe": base, "status": base + "/status",
                  "pausas": base + "/interruptions",
                  "horarios": base + "/opening-hours",
                  "tempo_preparo": base + "/myPreparationTime"}
        resultado, avisos = {}, {}
        for nome, caminho in partes.items():
            try:
                resultado[nome] = cliente.chamar("GET", caminho,
                                                 modulo="Merchant")
            except IfErro as exc:
                avisos[nome] = exc.mensagem
        return jsonify({"ok": True, "loja": resultado, "avisos": avisos})

    @app.route("/api/dono/ifood/loja/pausa", methods=["POST"])
    def ifood_loja_pausa():
        dados = corpo()
        try:
            mid = cliente.merchant_id()
            resultado = cliente.chamar(
                "POST", f"/merchant/v1.0/merchants/{mid}/interruptions",
                corpo={"description": str(dados.get("descricao") or "Pausa"),
                       "start": dados.get("inicio"), "end": dados.get("fim")},
                modulo="Merchant")
            return jsonify({"ok": True, "resultado": resultado,
                            "mensagem": "Pausa criada no iFood."})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/loja/pausa/<pausa_id>", methods=["DELETE"])
    def ifood_loja_pausa_remover(pausa_id):
        try:
            mid = cliente.merchant_id()
            cliente.chamar(
                "DELETE",
                f"/merchant/v1.0/merchants/{mid}/interruptions/{pausa_id}",
                modulo="Merchant")
            return jsonify({"ok": True, "mensagem": "Pausa removida."})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/loja/horarios", methods=["PUT"])
    def ifood_loja_horarios():
        try:
            mid = cliente.merchant_id()
            resultado = cliente.chamar(
                "PUT", f"/merchant/v1.0/merchants/{mid}/opening-hours",
                corpo=corpo().get("dados"), modulo="Merchant")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/loja/tempo-preparo",
               methods=["POST", "PUT", "DELETE"])
    def ifood_loja_tempo_preparo():
        try:
            mid = cliente.merchant_id()
            resultado = cliente.chamar(
                request.method,
                f"/merchant/v1.0/merchants/{mid}/myPreparationTime",
                corpo=corpo().get("dados") if request.method != "DELETE"
                else None, modulo="Merchant")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/loja/checkin-qrcode", methods=["POST"])
    def ifood_loja_checkin():
        try:
            token = cliente.token_valido()
            status, dados = cliente._http(
                "POST", "/merchant/v1.0/merchants/checkin-qrcode",
                corpo=corpo().get("dados") or {}, token=token)
            if isinstance(dados, bytes):
                return Response(dados, mimetype="application/pdf")
            return jsonify({"ok": True, "resultado": dados})
        except IfErro as exc:
            return erro(exc)

    # -- financeiro / conciliação ---------------------------------------------
    @app.route("/api/dono/ifood/financeiro")
    def ifood_financeiro():
        tipo = request.args.get("tipo") or "vendas"
        inicio = request.args.get("inicio") or (
            _agora() - timedelta(days=7)).strftime("%Y-%m-%d")
        fim = request.args.get("fim") or _agora().strftime("%Y-%m-%d")
        try:
            mid = cliente.merchant_id()
            if tipo == "vendas":
                resultado = cliente.chamar(
                    "GET", "/financial/v3/sales",
                    params={"merchantId": mid, "beginSalesDate": inicio,
                            "endSalesDate": fim, "page": 0},
                    modulo="Financial")
            elif tipo == "repasse":
                resultado = cliente.chamar(
                    "GET", "/financial/v3/settlements",
                    params={"merchantId": mid, "beginDate": inicio,
                            "endDate": fim}, modulo="Financial")
            else:
                permitidos = {"pagamentos": "payments",
                              "detalhe_pagamento": "paymentDetails",
                              "ocorrencias": "occurrences",
                              "cancelamentos": "cancellations",
                              "recebiveis": "receivableRecords",
                              "ajustes_venda": "salesAdjustments",
                              "beneficios": "salesBenefits",
                              "ajustes_beneficios": "adjustmentsBenefits",
                              "taxas_manutencao": "maintenanceFees",
                              "imposto_renda": "incomeTaxes"}
                if tipo not in permitidos:
                    return jsonify({"ok": False, "erro": "Tipo financeiro "
                                    "desconhecido."}), 400
                resultado = cliente.chamar(
                    "GET",
                    f"/financial/v2.0/merchants/{mid}/{permitidos[tipo]}",
                    params={"beginDate": inicio, "endDate": fim,
                            "beginOrderDate": inicio, "endOrderDate": fim},
                    modulo="Financial")
            return jsonify({"ok": True, "tipo": tipo, "inicio": inicio,
                            "fim": fim, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/financeiro/conciliacao", methods=["POST"])
    def ifood_conciliacao_pedir():
        try:
            mid = cliente.merchant_id()
            dados = corpo()
            dados.setdefault("merchantId", mid)
            resultado = cliente.chamar(
                "POST", "/financial/v3/reconciliation-on-demand",
                corpo=dados, modulo="Financial")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/financeiro/conciliacao/<request_id>")
    def ifood_conciliacao_status(request_id):
        try:
            resultado = cliente.chamar(
                "GET", f"/financial/v3/reconciliation-on-demand/{request_id}",
                modulo="Financial")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    # -- avaliações -------------------------------------------------------------
    @app.route("/api/dono/ifood/avaliacoes")
    def ifood_avaliacoes():
        try:
            mid = cliente.merchant_id()
            lista = cliente.chamar(
                "GET", f"/review/v2.0/merchants/{mid}/reviews",
                params={"page": request.args.get("page", 1),
                        "pageSize": request.args.get("pageSize", 20),
                        "addCount": "true"}, modulo="Review")
            resumo = None
            try:
                resumo = cliente.chamar(
                    "GET", f"/review/v2.0/merchants/{mid}/summary",
                    modulo="Review")
            except IfErro:
                pass
            return jsonify({"ok": True, "avaliacoes": lista,
                            "resumo": resumo})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/avaliacoes/<review_id>/responder",
               methods=["POST"])
    def ifood_avaliacao_responder(review_id):
        texto = str(corpo().get("texto") or "").strip()
        if not 10 <= len(texto) <= 300:
            return jsonify({"ok": False, "erro": "A resposta precisa ter "
                            "de 10 a 300 caracteres."}), 400
        try:
            mid = cliente.merchant_id()
            resultado = cliente.chamar(
                "POST",
                f"/review/v2.0/merchants/{mid}/reviews/{review_id}/answers",
                corpo={"text": texto}, modulo="Review")
            return jsonify({"ok": True, "resultado": resultado,
                            "mensagem": "Resposta enviada ao iFood."})
        except IfErro as exc:
            return erro(exc)

    # -- promoções ---------------------------------------------------------------
    @app.route("/api/dono/ifood/promocoes", methods=["GET", "POST"])
    def ifood_promocoes():
        try:
            mid = cliente.merchant_id()
            if request.method == "POST":
                resultado = cliente.chamar(
                    "POST", f"/promotion/v2.0/merchants/{mid}/promotions",
                    corpo=corpo().get("dados"), modulo="Promotion")
            else:
                resultado = cliente.chamar(
                    "GET", f"/promotion/v2.0/merchants/{mid}/promotions",
                    modulo="Promotion")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/promocoes/<promotion_id>",
               methods=["GET", "PATCH"])
    def ifood_promocao_detalhe(promotion_id):
        try:
            mid = cliente.merchant_id()
            resultado = cliente.chamar(
                request.method,
                f"/promotion/v2.0/merchants/{mid}/promotions/{promotion_id}",
                corpo=corpo().get("dados") if request.method == "PATCH"
                else None, modulo="Promotion")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/promocoes/<promotion_id>/<parte>")
    def ifood_promocao_parte(promotion_id, parte):
        if parte not in ("items", "orders"):
            return jsonify({"ok": False, "erro": "Parte desconhecida."}), 400
        try:
            mid = cliente.merchant_id()
            resultado = cliente.chamar(
                "GET",
                f"/promotion/v2.0/merchants/{mid}/promotions/"
                f"{promotion_id}/{parte}", modulo="Promotion")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/promocoes/importar", methods=["POST"])
    def ifood_promocoes_importar():
        try:
            resultado = cliente.chamar(
                "POST", "/promotion/v2.0/promotions/imports",
                corpo=corpo().get("dados"), modulo="Promotion")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    # -- analytics -----------------------------------------------------------------
    @app.route("/api/dono/ifood/analytics")
    def ifood_analytics():
        inicio = request.args.get("inicio") or (
            _agora() - timedelta(days=7)).strftime("%Y-%m-%d")
        fim = request.args.get("fim") or (
            _agora() - timedelta(days=1)).strftime("%Y-%m-%d")
        try:
            mid = cliente.merchant_id()
            resultado = cliente.chamar(
                "POST", f"/analytics/v1.0/merchants/{mid}/orders/kpis",
                corpo={
                    "filter": {"referenceDate": {
                        "gte": inicio + " 00:00:00",
                        "lte": fim + " 23:59:59"}},
                    "agg": {
                        "metrics": {"gmv": ["sum", "avg"],
                                    "gmvWithoutDelivery": ["sum"],
                                    "netDeliveryFee": ["sum"]},
                        "terms": {"orderStatus": ["count"],
                                  "salesChannel": ["count"]},
                        "groupBy": {"fields": ["dayOfWeek"]}},
                    "page": 1, "size": 50},
                modulo="Analytics")
            return jsonify({"ok": True, "inicio": inicio, "fim": fim,
                            "resultado": resultado,
                            "aviso": "Analytics é D-1: mostra até ontem."})
        except IfErro as exc:
            return erro(exc)

    # -- entrega iFood (shipping), logística, picking, item mercado ----------------
    @app.route("/api/dono/ifood/entrega/acao", methods=["POST"])
    def ifood_entrega_acao():
        dados = corpo()
        acao = dados.get("acao") or ""
        order_id = str(dados.get("orderId") or "")
        try:
            mid = cliente.merchant_id()
            if acao == "disponibilidade_pedido":
                resultado = cliente.chamar(
                    "GET",
                    f"/shipping/v1.0/orders/{order_id}/deliveryAvailabilities",
                    modulo="Shipping")
            elif acao == "disponibilidade_endereco":
                resultado = cliente.chamar(
                    "GET",
                    f"/shipping/v1.0/merchants/{mid}/deliveryAvailabilities",
                    params=dados.get("params") or {}, modulo="Shipping")
            elif acao == "criar":
                resultado = cliente.chamar(
                    "POST", f"/shipping/v1.0/merchants/{mid}/orders",
                    corpo=dados.get("dados"), modulo="Shipping")
            elif acao == "pedir_entregador":
                resultado = cliente.chamar(
                    "POST", f"/shipping/v1.0/orders/{order_id}/requestDriver",
                    corpo=dados.get("dados") or {}, modulo="Shipping")
            elif acao == "cancelar_pedido_entregador":
                resultado = cliente.chamar(
                    "POST",
                    f"/shipping/v1.0/orders/{order_id}/cancelRequestDriver",
                    corpo={}, modulo="Shipping")
            elif acao == "cancelar_entrega":
                resultado = cliente.chamar(
                    "POST", f"/shipping/v1.0/orders/{order_id}/cancel",
                    corpo=dados.get("dados") or {}, modulo="Shipping")
            else:
                return jsonify({"ok": False, "erro": "Ação de entrega "
                                "desconhecida."}), 400
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/logistica/<order_id>/<acao>",
               methods=["GET", "POST"])
    def ifood_logistica(order_id, acao):
        permitidas = {"detalhe": ("GET", ""), "assignDriver": ("POST", "assignDriver"),
                      "goingToOrigin": ("POST", "goingToOrigin"),
                      "arrivedAtOrigin": ("POST", "arrivedAtOrigin"),
                      "dispatch": ("POST", "dispatch"),
                      "arrivedAtDestination": ("POST", "arrivedAtDestination"),
                      "verifyDeliveryCode": ("POST", "verifyDeliveryCode")}
        if acao not in permitidas:
            return jsonify({"ok": False, "erro": "Ação de logística "
                            "desconhecida."}), 400
        metodo, sufixo = permitidas[acao]
        try:
            resultado = cliente.chamar(
                metodo,
                f"/logistics/v1.0/orders/{order_id}"
                + ("/" + sufixo if sufixo else ""),
                corpo=corpo().get("dados") or {} if metodo == "POST" else None,
                modulo="Logistics")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/picking/<order_id>/<acao>",
               methods=["POST", "PATCH", "DELETE"])
    def ifood_picking(order_id, acao):
        dados = corpo()
        rotas = {"iniciar": ("POST", "startSeparation"),
                 "finalizar": ("POST", "endSeparation"),
                 "adicionar": ("POST", "items"),
                 "modificar": ("PATCH", f"items/{dados.get('uniqueId')}"),
                 "substituir": ("POST", f"items/{dados.get('uniqueId')}/replace"),
                 "remover": ("DELETE", f"items/{dados.get('uniqueId')}")}
        if acao not in rotas:
            return jsonify({"ok": False, "erro": "Ação de picking "
                            "desconhecida."}), 400
        metodo, sufixo = rotas[acao]
        try:
            resultado = cliente.chamar(
                metodo, f"/picking/v1.0/orders/{order_id}/{sufixo}",
                corpo=dados.get("dados") or {} if metodo != "DELETE" else None,
                modulo="Picking")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    @app.route("/api/dono/ifood/item-mercado", methods=["POST", "PATCH"])
    def ifood_item_mercado():
        try:
            mid = cliente.merchant_id()
            reset = "true" if request.args.get("reset") == "true" else "false"
            resultado = cliente.chamar(
                request.method,
                f"/item/v1.0/ingestion/{mid}",
                corpo=corpo().get("dados"),
                params={"reset": reset} if request.method == "POST" else None,
                modulo="Item (mercado)")
            return jsonify({"ok": True, "resultado": resultado})
        except IfErro as exc:
            return erro(exc)

    # -- polling de eventos a cada 30s (mantém a loja online no iFood) ------------
    intervalo = _inteiro(os.environ.get("IFOOD_POLLING_SEGUNDOS"), 30)
    if intervalo > 0 and not getattr(app, "_ifood_polling_iniciado", False):
        app._ifood_polling_iniciado = True

        def _loop_polling():
            time.sleep(5)
            while True:
                try:
                    cfg = memoria.config()
                    if cliente.configurado and cfg.get("merchantId"):
                        sincronizar_pedidos()
                except Exception as exc:  # nunca derruba o cardápio
                    try:
                        memoria.atualizar_config(
                            {"ultimo_erro": str(getattr(exc, "mensagem", exc))[:300]})
                    except Exception:
                        pass
                time.sleep(max(10, intervalo))

        threading.Thread(target=_loop_polling, daemon=True,
                         name="ifood-polling").start()

    return {"cliente": cliente, "memoria": memoria,
            "sincronizar_pedidos": sincronizar_pedidos}
