"""
Cardápio Digital Hamburgueria — servidor Flask (padrão Bar do Zé adaptado)

- Interface preto e dourado aprovada: /cardapio, caixa POS /caixa, /estoque,
  /entregador com mapa e código de entrega de 4 dígitos, notinha térmica,
  Meus pedidos, aberto/fechado e telefone obrigatório.
- Estoque em unidades com entrada por caixa/fardo, mínimo/meta/fornecedor,
  lista de compra, reserva enquanto aguarda pagamento, baixa uma vez só na
  venda paga e devolução ao cancelar antes de entregar.
- Pagamento separado nos Ajustes do caixa: bloco verde Pix direto na conta
  do dono (QR/copia e cola BR Code, confirmação anti-calote com código) e
  bloco azul Mercado Pago só cartão (Checkout Pro, taxa incluída no valor
  do cliente — gross-up — e dono recebendo cheio). Pix/cartão/dinheiro
  presenciais no caixa/retirada/entrega continuam.
- Nota de entrada no estoque: upload XML NF-e/PDF DANFE com conferência,
  soma/custo, registro da compra e pedido de foto de quem ficou sem imagem.
- Login do dono/caixa (senha criada no primeiro acesso, hash PBKDF2, sessão
  em cookie) protege caixa/estoque/APIs do dono; cardápio do cliente aberto
  e entregador continua com o código do pedido.
- Com MONGO_URI válido: MongoDB (produção). Sem ele (ou se o Mongo não
  responder na subida): MODO DEMONSTRAÇÃO — o resto fica em memória, mas
  o registro do dono e o cadastro da empresa ficam salvos num arquivo
  local do servidor pra não voltar ao primeiro acesso a cada reinício;
  se o Mongo voltar, o sistema reconecta sozinho e leva esse registro
  pra ele. Sem split/marketplace fee.
- Notificações push (Web Push) pro dono/caixa: pedido novo e pagamento
  Mercado Pago aprovado. Chaves VAPID só por ambiente (VAPID_PUBLIC_KEY,
  VAPID_PRIVATE_KEY, VAPID_SUBJECT); sem elas o botão avisa e nada quebra.
"""
import base64
import difflib
import hashlib
import hmac
import io
import json
import math
import os
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
import zlib
import urllib.error
import urllib.parse
import urllib.request
import secrets
import uuid
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import (Flask, Response, jsonify, make_response, redirect,
                   render_template, request)

load_dotenv()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # nota XML/PDF até 5 MB; foto segue limitada a 1,5 MB na leitura

MONGO_URI = os.environ.get("MONGO_URI", "").strip()
MONGO_DB = os.environ.get("MONGO_DB", "cardapio_digital").strip() or "cardapio_digital"

STATUS_VALIDOS = ["novo", "preparando", "pronto", "entregue", "finalizado", "cancelado"]
TIPOS_VALIDOS = ["balcao", "retirada", "entrega"]
PAGAMENTOS_VALIDOS = ["pix", "cartao", "dinheiro", "mercadopago"]
ENTREGA_STATUS = ["aguardando", "aceito", "saiu_para_entrega", "entregue", "cancelado"]


def parse_valor(valor):
    """Aceita 25, 25.5, "25,50" e "R$ 1.234,56" -> float."""
    if valor is None or valor == "":
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = str(valor).strip().replace("R$", "").replace(" ", "")
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    return float(texto)


def parse_bool(valor, padrao=True):
    if valor is None:
        return padrao
    if isinstance(valor, bool):
        return valor
    return str(valor).strip().lower() in ("1", "true", "sim", "on", "ativo")


# --------------------------------------------------------------------------
# Camada de dados: MongoDB de verdade ou memória (demonstração)
#
# Registro do dono + cadastro da empresa (20/12/2026): era isso que
# "voltava" a cada recarregar/reiniciar. Sem MONGO_URI válido e
# acessível o sistema caía em memória e o primeiro acesso reaparecia;
# e se o Mongo demorasse mais de 2,5s pra responder na subida (Atlas
# frio, por exemplo), caía em memória em silêncio e nunca tentava de
# novo naquela instância. Correção, sem mexer no resto:
#   1. timeout de conexão maior (10s) e reconexão automática (no
#      máximo 1 tentativa a cada 30s) ao ler/gravar dono/empresa;
#   2. enquanto estiver sem Mongo, dono (só hash da senha e das
#      sessões) e empresa ficam num arquivo local do servidor
#      (dados-dono-empresa.json, fora do zip, permissão 600), então
#      reiniciar não apaga o registro;
#   3. quando o Mongo volta, se ele ainda não tem dono/empresa, o
#      registro local é levado pra ele (nada é apagado).
# Em produção o certo continua sendo MONGO_URI válido: hospedagem com
# disco temporário (ex.: Render sem disco persistente) pode apagar o
# arquivo local num novo deploy — o Mongo é quem guarda de verdade.
# --------------------------------------------------------------------------
_ARQUIVO_REGISTRO_LOCAL = os.environ.get(
    "CARDAPIO_DADOS_LOCAIS", "").strip() or os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "dados-dono-empresa.json")


class Store:
    def __init__(self):
        self.modo = "demonstracao"
        self.db = None
        self.erro_mongo = None
        self.erro_registro_local = None
        self._ultima_tentativa_mongo = 0.0
        self._produtos = []   # memória
        self._pedidos = []    # memória
        self._entregadores = []  # memória
        self._config_mp = None   # memória (config do Mercado Pago)
        self._config_pix = None  # memória (Pix direto, separado do MP)
        self._config_loja = None  # abertura/fechamento + cadastro empresa
        self._auth = None         # senha (hash)/sessões do dono
        self._compras_estoque = {}  # idempotência da entrada da lista
        self._notas_entrada = {}    # notas de compra importadas (memória)
        self._push_assinaturas = {}  # Web Push do dono (memória)
        self._contador_pedido = 0
        self._carregar_registro_local()
        if MONGO_URI and not self._conectar_mongo():
            # Não derruba o app: segue com o registro local e tenta
            # reconectar sozinho ao ler/gravar dono/empresa.
            pass

    # ---- conexão/reconexão com o MongoDB ----
    def _conectar_mongo(self):
        self._ultima_tentativa_mongo = time.time()
        try:
            from pymongo import MongoClient
            from bson import ObjectId  # noqa: F401

            client = MongoClient(MONGO_URI,
                                 serverSelectionTimeoutMS=10000,
                                 connectTimeoutMS=10000)
            client.admin.command("ping")
            self.db = client[MONGO_DB]
            self.modo = "mongodb"
            self.erro_mongo = None
            try:
                self.db.compras_estoque.create_index("chave", unique=True)
                self.db.notas_entrada.create_index(
                    "chave_registro", unique=True)
                self.db.push_assinaturas.create_index(
                    "endpoint", unique=True)
            except Exception:
                pass
            self._levar_registro_local_pro_mongo()
            return True
        except Exception as exc:  # banco fora do ar etc.: não derruba o app
            self.erro_mongo = str(exc)
            self.db = None
            self.modo = "demonstracao"
            return False

    def _garantir_mongo(self):
        """Se há MONGO_URI mas a subida falhou, tenta de novo (1x/30s)
        antes de ler/gravar dono/empresa — em vez de ficar em memória
        pra sempre naquela instância."""
        if self.db is not None or not MONGO_URI:
            return
        if time.time() - self._ultima_tentativa_mongo < 30:
            return
        self._conectar_mongo()

    def _levar_registro_local_pro_mongo(self):
        """Mongo voltou e ainda não tem dono/empresa, mas o arquivo
        local tem: leva pra ele. Se o Mongo já tem, ele manda e nada
        local sobrescreve nem apaga dado do banco."""
        try:
            if (self._auth or {}).get("senha_hash") and not (
                    self.db.config.find_one({"_id": "auth_dono"}) or {}
            ).get("senha_hash"):
                self.db.config.update_one(
                    {"_id": "auth_dono"}, {"$set": dict(self._auth)},
                    upsert=True)
            if self._config_loja and not self.db.config.find_one(
                    {"_id": "loja"}):
                self.db.config.update_one(
                    {"_id": "loja"}, {"$set": dict(self._config_loja)},
                    upsert=True)
        except Exception:
            pass  # registro local continua valendo; tenta no próximo uso

    # ---- registro local (dono + empresa) enquanto não há Mongo ----
    def _carregar_registro_local(self):
        try:
            with open(_ARQUIVO_REGISTRO_LOCAL, encoding="utf-8") as arq:
                dados = json.load(arq)
            if isinstance(dados, dict):
                if isinstance(dados.get("auth"), dict):
                    self._auth = dados["auth"]
                if isinstance(dados.get("config_loja"), dict):
                    self._config_loja = dados["config_loja"]
        except FileNotFoundError:
            pass  # banco/arquivo vazio = primeiro acesso, como deve ser
        except Exception as exc:
            self.erro_registro_local = str(exc)

    def _salvar_registro_local(self):
        """Grava dono+empresa no arquivo local (escrita atômica).
        Só hash da senha/sessões e cadastro da empresa — nenhum token
        de pagamento entra aqui. Falhar não derruba o app, mas fica
        registrado pra tela avisar em vez de fingir que salvou."""
        try:
            dados = {"auth": self._auth or {},
                     "config_loja": self._config_loja or {}}
            temporario = _ARQUIVO_REGISTRO_LOCAL + ".tmp"
            with open(temporario, "w", encoding="utf-8") as arq:
                json.dump(dados, arq, ensure_ascii=False)
            try:
                os.chmod(temporario, 0o600)
            except Exception:
                pass
            os.replace(temporario, _ARQUIVO_REGISTRO_LOCAL)
            self.erro_registro_local = None
            return True
        except Exception as exc:
            self.erro_registro_local = str(exc)
            return False

    def aviso_persistencia(self):
        """Aviso claro pra tela de registro/login, ou None se está tudo
        guardado no Mongo."""
        if self.modo == "mongodb":
            return None
        if self.erro_registro_local:
            return ("⚠️ Não consegui salvar o registro neste servidor "
                    "(disco somente leitura?). Configure um MONGO_URI "
                    "válido na hospedagem, senão o registro some ao "
                    "reiniciar.")
        if MONGO_URI:
            return ("⚠️ O MongoDB configurado não respondeu agora. O "
                    "registro fica salvo neste servidor e vai pro banco "
                    "assim que ele voltar — confira o MONGO_URI e o "
                    "acesso de rede do banco na hospedagem.")
        return ("ℹ️ Sem MongoDB (MONGO_URI): o registro do dono e a "
                "empresa ficam salvos neste servidor. Em produção, "
                "configure o MONGO_URI pra guardar no banco de verdade.")

    # ---- produtos ----
    def listar_produtos(self):
        if self.db is not None:
            return [self._doc(p) for p in self.db.produtos.find().sort([("categoria", 1), ("nome", 1)])]
        return sorted((dict(p) for p in self._produtos), key=lambda p: (p["categoria"], p["nome"]))

    def obter_produto(self, produto_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                doc = self.db.produtos.find_one({"_id": ObjectId(produto_id)})
            except InvalidId:
                doc = self.db.produtos.find_one({"_id": produto_id})
            return self._doc(doc) if doc else None
        return next((dict(p) for p in self._produtos if p["id"] == produto_id), None)

    def produto_por_nome(self, nome):
        nome_norm = (nome or "").strip().lower()
        for p in self.listar_produtos():
            if p["nome"].strip().lower() == nome_norm:
                return p
        return None

    def criar_produto(self, dados):
        agora = datetime.now(timezone.utc).isoformat()
        produto = {
            "nome": dados["nome"].strip(),
            "categoria": (dados.get("categoria") or "Geral").strip(),
            "descricao": (dados.get("descricao") or "").strip(),
            "preco": round(parse_valor(dados.get("preco")), 2),
            "custo": round(parse_valor(dados.get("custo")), 2),
            "quantidade": int(dados.get("quantidade") or 0),
            "estoque_minimo": int(dados.get("estoque_minimo") or 0),
            "estoque_meta": int(dados.get("estoque_meta") or 0),
            "fornecedor": str(dados.get("fornecedor") or "").strip()[:80],
            "fornecedor_whatsapp": re.sub(r"\D", "", str(
                dados.get("fornecedor_whatsapp") or ""))[:13],
            "unidades_por_caixa": max(1, int(
                dados.get("unidades_por_caixa") or 1)),
            "embalagem": str(dados.get("embalagem")
                             or "Unidade avulsa (sem caixa)").strip()[:80],
            "controla_estoque": parse_bool(
                dados.get("controla_estoque",
                          dados.get("controlar_estoque")), True),
            "ativo": parse_bool(dados.get("ativo"), True),
            "codigo": str(dados.get("codigo") or "").strip()[:40],
            "ean": re.sub(r"\D", "", str(dados.get("ean") or ""))[:14],
            "ncm": re.sub(r"\D", "", str(dados.get("ncm") or ""))[:8],
            "imagem_base64": dados.get("imagem_base64"),
            "imagem_tipo": dados.get("imagem_tipo"),
            "criado_em": agora,
            "atualizado_em": agora,
        }
        if self.db is not None:
            res = self.db.produtos.insert_one(produto)
            produto["id"] = str(res.inserted_id)
        else:
            produto["id"] = uuid.uuid4().hex[:12]
            self._produtos.append(produto)
        return produto

    def atualizar_produto(self, produto_id, campos):
        if "controlar_estoque" in campos and "controla_estoque" not in campos:
            campos["controla_estoque"] = campos.pop("controlar_estoque")
        permitidos = {"nome", "categoria", "descricao", "preco", "custo",
                      "quantidade", "estoque_minimo", "estoque_meta",
                      "fornecedor", "fornecedor_whatsapp",
                      "unidades_por_caixa", "embalagem",
                      "controla_estoque", "ativo", "imagem_base64",
                      "imagem_tipo", "codigo", "ean", "ncm"}
        campos = {k: v for k, v in campos.items() if k in permitidos}
        for k in ("preco", "custo"):
            if k in campos:
                campos[k] = round(parse_valor(campos[k]), 2)
        for k in ("controla_estoque", "ativo"):
            if k in campos:
                campos[k] = parse_bool(campos[k], True)
        campos["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        for k in ("quantidade", "estoque_minimo", "estoque_meta"):
            if k in campos:
                campos[k] = max(0, int(campos[k]))
        if "unidades_por_caixa" in campos:
            campos["unidades_por_caixa"] = max(
                1, int(campos["unidades_por_caixa"]))
        if "fornecedor" in campos:
            campos["fornecedor"] = str(campos["fornecedor"] or "").strip()[:80]
        if "fornecedor_whatsapp" in campos:
            campos["fornecedor_whatsapp"] = re.sub(
                r"\D", "", str(campos["fornecedor_whatsapp"] or ""))[:13]
        if "embalagem" in campos:
            campos["embalagem"] = str(campos["embalagem"] or "").strip()[:80]
        if "codigo" in campos:
            campos["codigo"] = str(campos["codigo"] or "").strip()[:40]
        if "ean" in campos:
            campos["ean"] = re.sub(r"\D", "", str(campos["ean"] or ""))[:14]
        if "ncm" in campos:
            campos["ncm"] = re.sub(r"\D", "", str(campos["ncm"] or ""))[:8]
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                oid = ObjectId(produto_id)
            except InvalidId:
                oid = produto_id
            self.db.produtos.update_one({"_id": oid}, {"$set": campos})
        else:
            for p in self._produtos:
                if p["id"] == produto_id:
                    p.update(campos)
        return self.obter_produto(produto_id)

    def excluir_produto(self, produto_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                oid = ObjectId(produto_id)
            except InvalidId:
                oid = produto_id
            return self.db.produtos.delete_one({"_id": oid}).deleted_count > 0
        antes = len(self._produtos)
        self._produtos = [p for p in self._produtos if p["id"] != produto_id]
        return len(self._produtos) < antes

    def ajustar_estoque(self, produto_id, nova_quantidade):
        return self.atualizar_produto(produto_id, {"quantidade": int(nova_quantidade)})

    # ---- pedidos ----
    def proximo_numero_pedido(self):
        if self.db is not None:
            doc = self.db.contadores.find_one_and_update(
                {"_id": "pedido"}, {"$inc": {"seq": 1}},
                upsert=True, return_document=True,
            )
            return int(doc["seq"])
        self._contador_pedido += 1
        return self._contador_pedido

    def criar_pedido(self, pedido):
        pedido["numero"] = self.proximo_numero_pedido()
        pedido["criado_em"] = datetime.now(timezone.utc).isoformat()
        pedido["atualizado_em"] = pedido["criado_em"]
        if self.db is not None:
            res = self.db.pedidos.insert_one(dict(pedido))
            pedido["id"] = str(res.inserted_id)
        else:
            pedido["id"] = uuid.uuid4().hex[:12]
            self._pedidos.append(pedido)
        return pedido

    def listar_pedidos(self, status=None):
        if self.db is not None:
            filtro = {"status": status} if status else {}
            docs = self.db.pedidos.find(filtro).sort("numero", -1)
            return [self._doc(d) for d in docs]
        pedidos = [dict(p) for p in self._pedidos]
        if status:
            pedidos = [p for p in pedidos if p["status"] == status]
        return sorted(pedidos, key=lambda p: p["numero"], reverse=True)

    def obter_pedido(self, pedido_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                doc = self.db.pedidos.find_one({"_id": ObjectId(pedido_id)})
            except InvalidId:
                doc = None
            return self._doc(doc) if doc else None
        return next((dict(p) for p in self._pedidos if p["id"] == pedido_id), None)

    def obter_pedido_por_numero(self, numero):
        try:
            numero = int(numero)
        except (TypeError, ValueError):
            return None
        if self.db is not None:
            doc = self.db.pedidos.find_one({"numero": numero})
            return self._doc(doc) if doc else None
        return next((dict(p) for p in self._pedidos if p.get("numero") == numero), None)

    def atualizar_pedido(self, pedido_id, campos):
        campos = dict(campos)
        campos["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                oid = ObjectId(pedido_id)
            except InvalidId:
                return None
            self.db.pedidos.update_one({"_id": oid}, {"$set": campos})
        else:
            for ped in self._pedidos:
                if ped["id"] == pedido_id:
                    ped.update(campos)
        return self.obter_pedido(pedido_id)

    def atualizar_status_pedido(self, pedido_id, status):
        if self.db is not None:
            from bson import ObjectId

            self.db.pedidos.update_one(
                {"_id": ObjectId(pedido_id)},
                {"$set": {"status": status,
                          "atualizado_em": datetime.now(timezone.utc).isoformat()}},
            )
        else:
            for p in self._pedidos:
                if p["id"] == pedido_id:
                    p["status"] = status
                    p["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        return self.obter_pedido(pedido_id)

    # ---- entregadores (cadastro + foto) ----
    # A foto fica guardada no banco como base64 pequeno (o navegador já
    # redimensiona para ~512px antes de enviar) e é servida em
    # /api/entregadores/<id>/foto. Assim não depende de pasta de uploads
    # nem some num deploy novo, e o zip vai sem foto de ninguém.
    def listar_entregadores(self):
        if self.db is not None:
            return [self._doc(e) for e in self.db.entregadores.find().sort("nome", 1)]
        return sorted((dict(e) for e in self._entregadores), key=lambda e: e["nome"])

    def obter_entregador(self, entregador_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                doc = self.db.entregadores.find_one({"_id": ObjectId(entregador_id)})
            except InvalidId:
                doc = None
            return self._doc(doc) if doc else None
        return next((dict(e) for e in self._entregadores
                     if e["id"] == entregador_id), None)

    def criar_entregador(self, dados):
        agora = datetime.now(timezone.utc).isoformat()
        entregador = {
            "nome": dados["nome"].strip(),
            "telefone": (dados.get("telefone") or "").strip(),
            "veiculo": (dados.get("veiculo") or "").strip(),
            "placa": (dados.get("placa") or "").strip().upper(),
            "foto_base64": dados.get("foto_base64"),
            "foto_tipo": dados.get("foto_tipo"),
            "ativo": True,
            "criado_em": agora,
            "atualizado_em": agora,
        }
        if self.db is not None:
            res = self.db.entregadores.insert_one(dict(entregador))
            entregador["id"] = str(res.inserted_id)
        else:
            entregador["id"] = uuid.uuid4().hex[:12]
            self._entregadores.append(entregador)
        return entregador

    def atualizar_entregador(self, entregador_id, campos):
        permitidos = {"nome", "telefone", "veiculo", "placa",
                      "foto_base64", "foto_tipo", "ativo"}
        campos = {k: v for k, v in campos.items() if k in permitidos}
        if "placa" in campos and campos["placa"]:
            campos["placa"] = str(campos["placa"]).strip().upper()
        campos["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                oid = ObjectId(entregador_id)
            except InvalidId:
                return None
            self.db.entregadores.update_one({"_id": oid}, {"$set": campos})
        else:
            for e in self._entregadores:
                if e["id"] == entregador_id:
                    e.update(campos)
        return self.obter_entregador(entregador_id)

    # ---- configuração do Mercado Pago (coleção config) ----
    # O Access Token fica SÓ no servidor: nunca volta para o navegador
    # (a tela do caixa recebe só a versão mascarada) e nunca vai para
    # o cardápio/cliente, log ou zip. É credencial sensível: proteja a
    # rede/login do caixa (ainda não há login no sistema).
    def obter_config_mp(self):
        if self.db is not None:
            doc = self.db.config.find_one({"_id": "mercadopago"})
            if doc:
                doc = dict(doc); doc.pop("_id", None); return doc
            return None
        return dict(self._config_mp) if self._config_mp else None

    def salvar_config_mp(self, config):
        config = dict(config)
        config["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            self.db.config.update_one({"_id": "mercadopago"},
                                      {"$set": config}, upsert=True)
        else:
            self._config_mp = config
        return self.obter_config_mp()

    # ---- abertura/fechamento da loja (coleção config) ----
    def obter_config_loja(self):
        self._garantir_mongo()
        if self.db is not None:
            doc = self.db.config.find_one({"_id": "loja"})
            if doc:
                doc = dict(doc); doc.pop("_id", None); return doc
            return None
        return dict(self._config_loja) if self._config_loja else None

    def salvar_config_loja(self, config):
        config = dict(config)
        config["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        self._garantir_mongo()
        if self.db is not None:
            self.db.config.update_one({"_id": "loja"},
                                      {"$set": config}, upsert=True)
        else:
            self._config_loja = config
            self._salvar_registro_local()
        return self.obter_config_loja()

    # ---- Pix direto (documento separado: salvar MP não apaga Pix) ----
    def obter_config_pix(self):
        if self.db is not None:
            doc = self.db.config.find_one({"_id": "pix_direto"})
            if doc:
                doc = dict(doc); doc.pop("_id", None); return doc
            return None
        return dict(self._config_pix) if self._config_pix else None

    def salvar_config_pix(self, config):
        config = dict(config)
        config["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            self.db.config.update_one({"_id": "pix_direto"},
                                      {"$set": config}, upsert=True)
        else:
            self._config_pix = config
        return self.obter_config_pix()

    # ---- senha/sessões do dono (documento separado da config) ----
    def obter_auth(self):
        self._garantir_mongo()
        if self.db is not None:
            doc = self.db.config.find_one({"_id": "auth_dono"}, {"_id": 0})
            return doc or {}
        return dict(self._auth or {})

    def salvar_auth(self, auth):
        self._garantir_mongo()
        if self.db is not None:
            self.db.config.update_one({"_id": "auth_dono"},
                                      {"$set": auth}, upsert=True)
        else:
            self._auth = dict(auth)
            self._salvar_registro_local()
        return self.obter_auth()

    # ---- entrada da lista de compra (idempotente) ----
    def registrar_compra_estoque(self, chave, registro):
        if self.db is not None:
            try:
                self.db.compras_estoque.insert_one({"chave": chave, **registro})
                return True
            except Exception as exc:
                if exc.__class__.__name__ == "DuplicateKeyError":
                    return False
                raise
        if chave in self._compras_estoque:
            return False
        self._compras_estoque[chave] = registro
        return True

    # ---- notas fiscais de entrada (compra) importadas no estoque ----
    def buscar_nota_entrada(self, chave_registro):
        if self.db is not None:
            doc = self.db.notas_entrada.find_one(
                {"chave_registro": chave_registro}, {"arquivo_base64": 0})
            return self._doc(doc) if doc else None
        nota = self._notas_entrada.get(chave_registro)
        if not nota:
            return None
        return {k: v for k, v in nota.items() if k != "arquivo_base64"}

    def registrar_nota_entrada(self, registro):
        if self.db is not None:
            try:
                res = self.db.notas_entrada.insert_one(dict(registro))
                registro["id"] = str(res.inserted_id)
                return True
            except Exception as exc:
                if exc.__class__.__name__ == "DuplicateKeyError":
                    return False
                raise
        if registro["chave_registro"] in self._notas_entrada:
            return False
        self._notas_entrada[registro["chave_registro"]] = dict(registro)
        return True

    def listar_notas_entrada(self, limite=20):
        if self.db is not None:
            docs = self.db.notas_entrada.find(
                {}, {"arquivo_base64": 0}).sort("criado_em", -1).limit(limite)
            return [self._doc(d) for d in docs]
        notas = sorted(self._notas_entrada.values(),
                       key=lambda n: n.get("criado_em") or "", reverse=True)
        return [{k: v for k, v in n.items() if k != "arquivo_base64"}
                for n in notas[:limite]]

    def obter_nota_entrada(self, nota_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                doc = self.db.notas_entrada.find_one({"_id": ObjectId(nota_id)})
            except InvalidId:
                doc = self.db.notas_entrada.find_one(
                    {"chave_registro": nota_id})
            return self._doc(doc) if doc else None
        for nota in self._notas_entrada.values():
            if nota.get("id") == nota_id or \
                    nota.get("chave_registro") == nota_id:
                return dict(nota)
        return None

    # ---- assinaturas Web Push do dono (uma por aparelho/navegador) ----
    def salvar_push_assinatura(self, assinatura):
        """Upsert pelo endpoint: reativar no mesmo aparelho não duplica."""
        registro = dict(assinatura)
        if self.db is not None:
            self.db.push_assinaturas.update_one(
                {"endpoint": registro["endpoint"]},
                {"$set": registro}, upsert=True)
        else:
            self._push_assinaturas[registro["endpoint"]] = registro
        return registro

    def listar_push_assinaturas(self):
        if self.db is not None:
            return [self._doc(d) for d in self.db.push_assinaturas.find()]
        return [dict(a) for a in self._push_assinaturas.values()]

    def remover_push_assinatura(self, endpoint):
        if self.db is not None:
            return self.db.push_assinaturas.delete_one(
                {"endpoint": endpoint}).deleted_count > 0
        return self._push_assinaturas.pop(endpoint, None) is not None

    @staticmethod
    def _doc(doc):
        if doc is None:
            return None
        doc = dict(doc)
        doc["id"] = str(doc.pop("_id"))
        return doc


store = Store()


def erro(mensagem, codigo=400):
    return jsonify({"ok": False, "erro": mensagem}), codigo


@app.errorhandler(413)
def arquivo_grande_demais(_exc):
    return erro("Arquivo muito grande. A nota (XML ou PDF) pode ter "
                "no máximo 5 MB e a foto do produto 1,5 MB.", 413)



def dinheiro(valor):
    return round(float(valor or 0) + 1e-9, 2)


def agora_iso():
    return datetime.now(timezone.utc).isoformat()


CODIGO_PAGAMENTO_ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def gerar_codigo_pagamento():
    """Código anti-calote do Pix (diferente do código de entrega)."""
    while True:
        codigo = "".join(secrets.choice(CODIGO_PAGAMENTO_ALFABETO)
                         for _ in range(6))
        if not any(p.get("codigo_pagamento") == codigo
                   for p in store.listar_pedidos()):
            return codigo


def nome_loja():
    cfg = store.obter_config_mp() or {}
    return (cfg.get("nome_loja") or "").strip() or "Hamburgueria"


# --------------------------------------------------------------------------
# Notificações push (Web Push) pro dono/caixa
# Chaves VAPID SÓ por ambiente: VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY e
# VAPID_SUBJECT (mailto:voce@exemplo.com ou https://seu-dominio).
# Sem as chaves: o botão no caixa avisa que falta configurar, nenhum
# pedido/pagamento quebra. A chave privada nunca vai pro código/zip.
# --------------------------------------------------------------------------
def _vapid_config():
    publica = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    privada = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    subject = os.environ.get("VAPID_SUBJECT", "").strip()
    problema = None
    if not publica or not privada or not subject:
        problema = ("Falta configurar as notificações no servidor "
                    "(variáveis VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY e "
                    "VAPID_SUBJECT na hospedagem).")
    elif not subject.startswith(("mailto:", "https://")):
        problema = ("VAPID_SUBJECT precisa começar com mailto: ou "
                    "https:// (ex.: mailto:voce@exemplo.com).")
    else:
        try:
            bruto = base64.urlsafe_b64decode(
                publica + "=" * (-len(publica) % 4))
            if len(bruto) != 65 or bruto[0] != 0x04:
                raise ValueError("tamanho")
        except Exception:
            problema = ("VAPID_PUBLIC_KEY inválida no servidor. Gere o "
                        "par de chaves de novo (ver .env.example).")
    return {"publica": publica, "privada": privada, "subject": subject,
            "configurado": problema is None, "problema": problema}


def _webpush_send(assinatura, payload_json, privada, subject):
    """Envio de verdade (pywebpush). Separado p/ teste poder simular."""
    from pywebpush import webpush
    return webpush(
        subscription_info={"endpoint": assinatura["endpoint"],
                           "keys": assinatura.get("keys") or {}},
        data=payload_json,
        vapid_private_key=privada,
        vapid_claims={"sub": subject},
        ttl=3600, timeout=10)


def _push_status_http(exc):
    resposta = getattr(exc, "response", None)
    return getattr(resposta, "status_code", None)


def enviar_push_dono(titulo, corpo, url="/caixa", tag="hamburgueria"):
    """Manda p/ todos os aparelhos do dono. Nunca levanta exceção:
    push falhar não pode quebrar pedido nem webhook. Assinatura
    expirada/revogada (404/410) é apagada do banco."""
    cfg = _vapid_config()
    if not cfg["configurado"]:
        return {"ok": False, "configurado": False, "enviados": 0,
                "removidas": 0, "erro": cfg["problema"]}
    try:
        assinaturas = store.listar_push_assinaturas()
    except Exception as exc:
        return {"ok": False, "configurado": True, "enviados": 0,
                "removidas": 0, "erro": f"Banco indisponível: {exc}"}
    payload = json.dumps({"title": titulo, "body": corpo,
                          "url": url, "tag": tag}, ensure_ascii=False)
    enviados = removidas = 0
    erros = []
    for assinatura in assinaturas:
        try:
            _webpush_send(assinatura, payload, cfg["privada"],
                          cfg["subject"])
            enviados += 1
        except ImportError:
            return {"ok": False, "configurado": True, "enviados": 0,
                    "removidas": 0,
                    "erro": "Biblioteca pywebpush não instalada no "
                            "servidor (pip install -r requirements.txt)."}
        except Exception as exc:
            if _push_status_http(exc) in (404, 410):
                try:
                    if store.remover_push_assinatura(
                            assinatura["endpoint"]):
                        removidas += 1
                except Exception:
                    pass
            else:
                erros.append(str(exc)[:200])
    return {"ok": not erros, "configurado": True, "enviados": enviados,
            "removidas": removidas,
            "erro": "; ".join(erros) if erros else None}


def notificar_push_dono(titulo, corpo, url="/caixa", tag="hamburgueria"):
    """Dispara em thread: pedido/webhook respondem sem esperar o push."""
    def _rodar():
        try:
            enviar_push_dono(titulo, corpo, url=url, tag=tag)
        except Exception:
            pass
    threading.Thread(target=_rodar, daemon=True).start()


def _push_resumo_pedido(pedido):
    valor = dinheiro(pedido.get("total"))
    valor_txt = f"R$ {valor:,.2f}".replace(",", "X").replace(
        ".", ",").replace("X", ".")
    tipo = pedido.get("tipo")
    if tipo == "entrega":
        onde = "Entrega"
    elif pedido.get("mesa"):
        onde = f"Mesa {pedido['mesa']}"
    elif tipo == "retirada":
        onde = "Retirada"
    else:
        onde = "Balcão"
    cliente = (pedido.get("cliente") or "").strip()
    return valor_txt + " · " + onde + (f" · {cliente}" if cliente else "")


# Presets de embalagem (editáveis por produto no estoque).
PRESETS_EMBALAGEM = [
    {"chave": "refri_lata", "rotulo": "Lata — caixa com 12", "unidades_por_caixa": 12},
    {"chave": "garrafa_600", "rotulo": "Garrafa 600 ml — fardo/engradado com 12", "unidades_por_caixa": 12},
    {"chave": "refri_2l", "rotulo": "Garrafa 2 L — fardo com 6", "unidades_por_caixa": 6},
    {"chave": "agua", "rotulo": "Água — fardo com 12", "unidades_por_caixa": 12},
    {"chave": "pao", "rotulo": "Pão — pacote com 12", "unidades_por_caixa": 12},
    {"chave": "caixa_24", "rotulo": "Caixa com 24", "unidades_por_caixa": 24},
    {"chave": "unidade", "rotulo": "Unidade avulsa (sem caixa)", "unidades_por_caixa": 1},
]


def normalizar_estoque_produto(produto):
    """Produto antigo ganha os campos novos sem perder foto/custo/lucro."""
    p = dict(produto or {})
    p.setdefault("estoque_meta", 0)
    p.setdefault("fornecedor", "")
    p.setdefault("fornecedor_whatsapp", "")
    p.setdefault("unidades_por_caixa", 1)
    p.setdefault("embalagem", "Unidade avulsa (sem caixa)")
    if "controla_estoque" not in p and "controlar_estoque" in p:
        p["controla_estoque"] = p["controlar_estoque"]
    p.setdefault("controla_estoque", True)
    for campo in ("quantidade", "estoque_minimo", "estoque_meta"):
        try:
            p[campo] = max(0, int(p.get(campo) or 0))
        except (TypeError, ValueError):
            p[campo] = 0
    try:
        p["unidades_por_caixa"] = max(1, int(p.get("unidades_por_caixa") or 1))
    except (TypeError, ValueError):
        p["unidades_por_caixa"] = 1
    p["fornecedor"] = str(p.get("fornecedor") or "").strip()[:80]
    p["fornecedor_whatsapp"] = re.sub(
        r"\D", "", str(p.get("fornecedor_whatsapp") or ""))[:13]
    p["controla_estoque"] = parse_bool(p.get("controla_estoque"), True)
    p["controlar_estoque"] = p["controla_estoque"]
    return p


# --------------------------------------------------------------------------
# Login do dono/caixa: hash PBKDF2 + sessão em cookie (padrão Bar do Zé)
# Esqueci a senha: defina DONO_SENHA_REDEFINIR com uma senha nova e
# reinicie — ela vira a senha e derruba as sessões. Depois troque nos
# Ajustes e APAGUE a variável. Ver README.
# --------------------------------------------------------------------------
SENHA_DONO_MIN = 6
SESSAO_DONO_DIAS = 30
COOKIE_DONO = "hamburgueria_dono"
_tentativas_login = {}
_login_lock = threading.Lock()


def _hash_senha(senha):
    sal = secrets.token_bytes(16)
    iteracoes = 200_000
    derivado = hashlib.pbkdf2_hmac("sha256", senha.encode(), sal, iteracoes)
    return "pbkdf2${}${}${}".format(
        iteracoes, base64.b64encode(sal).decode(),
        base64.b64encode(derivado).decode())


def _conferir_senha(senha, guardado):
    try:
        _, iteracoes, sal_b64, hash_b64 = str(guardado).split("$")
        derivado = hashlib.pbkdf2_hmac(
            "sha256", str(senha).encode(),
            base64.b64decode(sal_b64), int(iteracoes))
        return hmac.compare_digest(
            base64.b64encode(derivado).decode(), hash_b64)
    except Exception:
        return False


def tem_senha_dono():
    return bool((store.obter_auth() or {}).get("senha_hash"))


def _hash_token_sessao(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


def _sessoes_vivas(auth):
    limite = time.time()
    return {h: exp for h, exp in (auth.get("sessoes") or {}).items()
            if float(exp or 0) > limite}


def definir_senha_dono(senha, manter_token=None):
    auth = store.obter_auth()
    auth["senha_hash"] = _hash_senha(senha)
    auth["senha_atualizada_em"] = agora_iso()
    if manter_token:
        manter = _hash_token_sessao(manter_token)
        auth["sessoes"] = {h: e for h, e in _sessoes_vivas(auth).items()
                           if h == manter}
    else:
        auth["sessoes"] = {}
    store.salvar_auth(auth)


def criar_sessao_dono():
    token = secrets.token_urlsafe(32)
    auth = store.obter_auth()
    sessoes = _sessoes_vivas(auth)
    sessoes[_hash_token_sessao(token)] = (
        time.time() + SESSAO_DONO_DIAS * 24 * 3600)
    auth["sessoes"] = sessoes
    store.salvar_auth(auth)
    return token


def sessao_dono_valida():
    token = request.cookies.get(COOKIE_DONO)
    if not token or not tem_senha_dono():
        return False
    auth = store.obter_auth()
    return bool(_sessoes_vivas(auth).get(_hash_token_sessao(token)))


def encerrar_sessao_dono():
    token = request.cookies.get(COOKIE_DONO)
    if token:
        auth = store.obter_auth()
        sessoes = _sessoes_vivas(auth)
        sessoes.pop(_hash_token_sessao(token), None)
        auth["sessoes"] = sessoes
        store.salvar_auth(auth)


def _resposta_com_cookie_sessao(resposta, token):
    seguro = bool(request.is_secure or request.headers.get(
        "X-Forwarded-Proto", "").lower() == "https")
    resposta.set_cookie(COOKIE_DONO, token,
                        max_age=SESSAO_DONO_DIAS * 24 * 3600,
                        httponly=True, samesite="Lax", secure=seguro,
                        path="/")
    return resposta


def _validar_nova_senha(senha, confirmar):
    senha = str(senha or "")
    if len(senha) < SENHA_DONO_MIN:
        return f"A senha precisa ter pelo menos {SENHA_DONO_MIN} caracteres."
    if confirmar is not None and senha != str(confirmar or ""):
        return "A confirmação não bate com a senha. Digite de novo."
    return None


_senha_redefinir = os.environ.get("DONO_SENHA_REDEFINIR", "").strip()
if len(_senha_redefinir) >= SENHA_DONO_MIN:
    definir_senha_dono(_senha_redefinir)
    print("Senha do dono redefinida pela variável DONO_SENHA_REDEFINIR. "
          "Entre, troque a senha nos Ajustes e apague a variável.")


@app.before_request
def proteger_caixa_e_apis_do_dono():
    """Caixa/estoque/admin exigem login (401 sem vazar dado nas APIs).

    Abertos de propósito: cardápio do cliente, pedido do próprio cliente,
    Pix/QR do próprio pedido, checkout, webhook, loja aberta/fechada,
    produtos públicos e todo o fluxo do entregador (código do pedido).
    """
    caminho, metodo = request.path, request.method
    if caminho in ("/api/dono/sessao", "/api/dono/login",
                   "/api/dono/criar-senha", "/api/dono/logout"):
        return None
    # Cadastro da empresa é no primeiro acesso, junto de criar a senha:
    # sem senha ainda, a consulta CNPJ funciona; depois, só caixa logado.
    if caminho.startswith("/api/consulta-cnpj/") and not tem_senha_dono():
        return None
    protegida = False
    if caminho.startswith(("/api/dono/", "/api/caixa/", "/api/config/",
                           "/api/impressao/", "/api/consulta-cnpj/")):
        protegida = True
    elif caminho == "/api/pedidos" and metodo == "GET":
        protegida = True
    elif caminho == "/api/produtos" and metodo in ("GET", "POST"):
        protegida = True
    elif re.fullmatch(r"/api/produtos/[^/]+", caminho) and metodo in (
            "PUT", "PATCH", "DELETE"):
        protegida = True
    elif re.fullmatch(r"/api/produtos/[^/]+/(estoque|imagem)", caminho) \
            and metodo in ("POST", "PUT"):
        protegida = True
    elif re.fullmatch(
            r"/api/pedidos/[^/]+/(status|confirmar-pagamento)", caminho):
        protegida = True
    elif "/impressao/" in caminho:
        protegida = True
    if protegida and not sessao_dono_valida():
        return jsonify({"ok": False, "login_necessario": True,
                        "erro": "Faça login no caixa."}), 401
    if caminho.startswith(("/caixa/", "/dono/")) \
            and not sessao_dono_valida():
        return redirect("/caixa")
    return None


# --------------------------------------------------------------------------
# Pix BR Code (copia e cola) — padrão Banco Central, com CRC16
# --------------------------------------------------------------------------
def _sem_acento(texto, limite):
    texto = unicodedata.normalize("NFKD", str(texto or ""))
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = re.sub(r"[^A-Za-z0-9 ]", "", texto).strip().upper()
    return (texto or "RECEBEDOR")[:limite]


def _tlv(campo, valor):
    return f"{campo}{len(valor):02d}{valor}"


def _crc16(payload):
    crc = 0xFFFF
    for byte in payload.encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return f"{crc:04X}"


def gerar_pix_copia_e_cola(chave, nome, cidade, valor, txid):
    chave = str(chave).strip()
    txid = re.sub(r"[^A-Za-z0-9]", "", str(txid or ""))[:25] or "PEDIDO"
    conta = _tlv("00", "br.gov.bcb.pix") + _tlv("01", chave)
    payload = (
        _tlv("00", "01") + _tlv("26", conta) + _tlv("52", "0000")
        + _tlv("53", "986") + _tlv("54", f"{float(valor):.2f}")
        + _tlv("58", "BR") + _tlv("59", _sem_acento(nome, 25))
        + _tlv("60", _sem_acento(cidade, 15))
        + _tlv("62", _tlv("05", txid)) + "6304")
    return payload + _crc16(payload)


def _qr_png(texto):
    import qrcode
    img = qrcode.make(texto, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# --------------------------------------------------------------------------
# Taxa do cartão incluída (gross-up): cliente paga a taxa, dono recebe cheio
# --------------------------------------------------------------------------
def taxa_cartao_percent(cfg, cartao_tipo, parcelas=1):
    if cartao_tipo == "debito":
        return float(cfg.get("taxa_debito_percent") or 0)
    base = float(cfg.get("taxa_credito_1x_percent") or 0)
    extra = float(cfg.get("taxa_credito_parcela_extra_percent") or 0)
    return base + extra * max(0, int(parcelas or 1) - 1)


def total_com_taxa(valor_pedido, taxa_percent):
    taxa = float(taxa_percent or 0)
    if taxa <= 0:
        return dinheiro(valor_pedido)
    if taxa >= 100:
        raise ValueError("Taxa do cartão inválida (100% ou mais).")
    bruto = float(valor_pedido) / (1 - taxa / 100.0)
    return math.ceil(bruto * 100 - 1e-9) / 100.0


# --------------------------------------------------------------------------
# Estoque: disponível = unidades − reservado aguardando pagamento
# --------------------------------------------------------------------------
PAGAMENTO_AGUARDANDO = ("aguardando", "aguardando_pix", "pendente",
                        "recusado")


def _pedido_reserva_estoque(pedido):
    """Pedido novo aguardando pagamento reserva; pago já baixou; cancelado
    libera. Pedido antigo (sem a marca) já tinha baixado na criação."""
    if pedido.get("status") == "cancelado":
        return False
    if "estoque_baixado" not in pedido:
        return False
    if pedido.get("estoque_baixado"):
        return False
    return pedido.get("pagamento_status") in PAGAMENTO_AGUARDANDO \
        or pedido.get("pagamento_status") is None


def estoque_reservado(produto_id, pedidos=None):
    pedidos = pedidos if pedidos is not None else store.listar_pedidos()
    total = 0
    for pedido in pedidos:
        if _pedido_reserva_estoque(pedido):
            for item in pedido.get("itens") or []:
                if str(item.get("produto_id") or "") == str(produto_id):
                    total += int(item.get("quantidade") or 0)
    return total


def estoque_disponivel(produto, pedidos=None):
    p = normalizar_estoque_produto(produto)
    if not p["controla_estoque"]:
        return None
    return p["quantidade"] - estoque_reservado(p["id"], pedidos)


def baixar_estoque_pedido(pedido):
    """Baixa uma vez só, quando o pagamento é confirmado."""
    if pedido.get("estoque_baixado"):
        return False
    # Pedido antigo sem a marca: já baixou na criação (não baixa de novo).
    if "estoque_baixado" not in pedido:
        pedido["estoque_baixado"] = True
        return False
    for item in pedido.get("itens") or []:
        if not item.get("produto_id"):
            continue
        produto = store.obter_produto(str(item["produto_id"]))
        if produto and normalizar_estoque_produto(produto)["controla_estoque"]:
            store.ajustar_estoque(
                produto["id"],
                int(produto.get("quantidade") or 0)
                - int(item.get("quantidade") or 0))
    pedido["estoque_baixado"] = True
    pedido["estoque_devolvido"] = False
    return True


def devolver_estoque_pedido(pedido):
    """Cancelou antes de entregar: devolve se já tinha baixado; se só
    estava reservado, cancelar já libera a reserva (nada a somar)."""
    if pedido.get("status") in ("entregue", "finalizado") \
            or (pedido.get("entrega_status") == "entregue"):
        return False
    baixado = pedido.get("estoque_baixado")
    if baixado is None:
        baixado = True  # pedido antigo: baixou na criação
    if not baixado or pedido.get("estoque_devolvido"):
        return False
    for item in pedido.get("itens") or []:
        if not item.get("produto_id"):
            continue
        produto = store.obter_produto(str(item["produto_id"]))
        if produto and normalizar_estoque_produto(produto)["controla_estoque"]:
            store.ajustar_estoque(
                produto["id"],
                int(produto.get("quantidade") or 0)
                + int(item.get("quantidade") or 0))
    pedido["estoque_devolvido"] = True
    return True


def confirmar_pagamento_pedido(pedido, confirmado_por):
    """Marca PAGO, baixa o estoque uma vez e devolve os campos p/ salvar."""
    baixar_estoque_pedido(pedido)
    pagamento = dict(pedido.get("pagamento") or {})
    pagamento["status"] = "confirmado"
    pagamento["confirmado_em"] = pagamento.get("confirmado_em") or agora_iso()
    pagamento["confirmado_por"] = confirmado_por
    return {
        "pagamento_status": "aprovado",
        "pagamento": pagamento,
        "pagamento_confirmado_em": pagamento["confirmado_em"],
        "estoque_baixado": True,
        "estoque_devolvido": bool(pedido.get("estoque_devolvido")),
    }


# --------------------------------------------------------------------------
# Páginas
# --------------------------------------------------------------------------
@app.route("/")
def index():
    return redirect("/cardapio")


@app.route("/cardapio")
def cardapio():
    return render_template("cardapio.html")


def _tela_login_dono(destino):
    """Tela de registro/login do dono, sempre fresca (sem cache do
    navegador servindo a tela velha de primeiro acesso ao recarregar):
    já existe dono -> login; banco/arquivo vazio -> criar registro
    (com a opção 'Já tenho registro' na mesma tela)."""
    resposta = make_response(render_template(
        "login_dono.html", tem_senha=tem_senha_dono(), destino=destino,
        aviso_persistencia=store.aviso_persistencia()))
    resposta.headers["Cache-Control"] = "no-store"
    return resposta


@app.route("/caixa")
def caixa():
    if not sessao_dono_valida():
        return _tela_login_dono("/caixa")
    return render_template("caixa.html", aba="pedidos")


@app.route("/dono")
@app.route("/admin")
def dono():
    return redirect("/caixa")


@app.route("/api/dono/sessao")
def api_dono_sessao():
    return jsonify({"ok": True, "tem_senha": tem_senha_dono(),
                    "logado": sessao_dono_valida()})


@app.route("/api/dono/criar-senha", methods=["POST"])
def api_dono_criar_senha():
    if tem_senha_dono():
        return erro("A senha do dono já foi criada. Faça login.", 409)
    dados = request.get_json(silent=True) or {}
    problema = _validar_nova_senha(dados.get("senha"), dados.get("confirmar"))
    if problema:
        return erro(problema)
    # Cadastro da empresa (primeiro acesso): só salva aqui, ao confirmar
    # a criação da senha. Buscar o CNPJ não salva nada; erro da ReceitaWS
    # não trava a senha (dá pra preencher à mão ou deixar em branco).
    cadastro = dados.get("cadastro") if isinstance(
        dados.get("cadastro"), dict) else {}
    cfg_loja = None
    if _cadastro_tem_dado(cadastro):
        cfg_loja = _config_loja()
        problema_cadastro = _aplicar_cadastro_loja(cfg_loja, cadastro)
        if problema_cadastro:
            return erro(problema_cadastro + " Corrija ou apague o CNPJ "
                        "pra criar a senha sem o cadastro.")
    definir_senha_dono(str(dados["senha"]))
    if cfg_loja is not None:
        cfg_loja["alterado_em"] = datetime.now(timezone.utc).isoformat()
        cfg_loja["alterado_por"] = "primeiro-acesso"
        store.salvar_config_loja(cfg_loja)
    # Confere relendo: só diz "criado" se o registro ficou guardado
    # (Mongo ou arquivo local). Se não guardou, avisa claro em vez de
    # voltar ao primeiro acesso no próximo recarregar sem explicação.
    if not tem_senha_dono():
        return erro("Não consegui guardar o registro do dono neste "
                    "servidor. Configure um MONGO_URI válido na "
                    "hospedagem e tente de novo.", 500)
    token = criar_sessao_dono()
    resposta = make_response(jsonify(
        {"ok": True, "mensagem": "Senha criada! Bem-vindo ao caixa. 🍔"}))
    return _resposta_com_cookie_sessao(resposta, token)


@app.route("/api/dono/login", methods=["POST"])
def api_dono_login():
    if not tem_senha_dono():
        return erro("Ainda não há senha: crie a senha do dono primeiro.", 409)
    ip = request.remote_addr or "?"
    agora_epoch = time.time()
    with _login_lock:
        falhas = [t for t in _tentativas_login.get(ip, [])
                  if agora_epoch - t < 600]
        _tentativas_login[ip] = falhas
    if len(falhas) >= 10:
        return erro("Muitas tentativas erradas. Espere 10 minutos e "
                    "tente de novo.", 429)
    dados = request.get_json(silent=True) or {}
    guardado = (store.obter_auth() or {}).get("senha_hash")
    if not _conferir_senha(dados.get("senha") or "", guardado):
        with _login_lock:
            _tentativas_login.setdefault(ip, []).append(agora_epoch)
        return erro("Senha errada. Confira e tente de novo.", 401)
    with _login_lock:
        _tentativas_login.pop(ip, None)
    token = criar_sessao_dono()
    resposta = make_response(jsonify({"ok": True, "mensagem": "Login feito! 🍔"}))
    return _resposta_com_cookie_sessao(resposta, token)


@app.route("/api/dono/logout", methods=["POST"])
def api_dono_logout():
    encerrar_sessao_dono()
    resposta = make_response(jsonify(
        {"ok": True, "mensagem": "Você saiu. Até logo!"}))
    resposta.delete_cookie(COOKIE_DONO, path="/")
    return resposta


@app.route("/api/dono/trocar-senha", methods=["POST"])
def api_dono_trocar_senha():
    dados = request.get_json(silent=True) or {}
    guardado = (store.obter_auth() or {}).get("senha_hash")
    if not _conferir_senha(dados.get("senha_atual") or "", guardado):
        return erro("A senha atual não bate. Confira e tente de novo.", 401)
    problema = _validar_nova_senha(dados.get("nova_senha"),
                                   dados.get("confirmar"))
    if problema:
        return erro(problema)
    definir_senha_dono(str(dados["nova_senha"]),
                       manter_token=request.cookies.get(COOKIE_DONO))
    return jsonify({"ok": True,
                    "mensagem": "Senha trocada! As outras sessões abertas "
                                "foram encerradas."})


@app.route("/sw.js")
def service_worker():
    """Service worker na raiz: escopo "/" (o do /static/ não serviria)."""
    from flask import send_from_directory
    resposta = make_response(send_from_directory(
        app.static_folder, "sw.js", mimetype="application/javascript"))
    resposta.headers["Service-Worker-Allowed"] = "/"
    resposta.headers["Cache-Control"] = "no-cache"
    return resposta


@app.route("/manifest.webmanifest")
def manifest_pwa():
    from flask import send_from_directory
    resposta = make_response(send_from_directory(
        app.static_folder, "manifest.webmanifest",
        mimetype="application/manifest+json"))
    resposta.headers["Cache-Control"] = "no-cache"
    return resposta


@app.route("/api/dono/push/config", methods=["GET"])
def api_push_config():
    cfg = _vapid_config()
    return jsonify({"ok": True, "configurado": cfg["configurado"],
                    "public_key": cfg["publica"] if cfg["configurado"]
                    else None,
                    "aviso": cfg["problema"],
                    "aparelhos": len(store.listar_push_assinaturas())})


@app.route("/api/dono/push/assinatura", methods=["POST"])
def api_push_assinar():
    cfg = _vapid_config()
    if not cfg["configurado"]:
        return erro(cfg["problema"], 409)
    dados = request.get_json(silent=True) or {}
    assinatura = dados.get("subscription") or dados
    endpoint = str(assinatura.get("endpoint") or "").strip()
    chaves = assinatura.get("keys") or {}
    if not endpoint.startswith("https://") \
            or not str(chaves.get("p256dh") or "").strip() \
            or not str(chaves.get("auth") or "").strip():
        return erro("Assinatura de notificação inválida. "
                    "Tente ativar de novo neste aparelho.")
    agora = agora_iso()
    store.salvar_push_assinatura({
        "endpoint": endpoint,
        "keys": {"p256dh": str(chaves["p256dh"]).strip(),
                 "auth": str(chaves["auth"]).strip()},
        "dono": "dono", "loja": nome_loja(),
        "user_agent": (request.headers.get("User-Agent") or "")[:300],
        "atualizado_em": agora,
    })
    return jsonify({"ok": True,
                    "mensagem": "Notificações ativadas neste aparelho! 🔔",
                    "aparelhos": len(store.listar_push_assinaturas())})


@app.route("/api/dono/push/assinatura", methods=["DELETE"])
def api_push_desativar():
    dados = request.get_json(silent=True) or {}
    endpoint = str(dados.get("endpoint") or "").strip()
    if not endpoint:
        return erro("Informe o aparelho (endpoint) pra desativar.")
    removida = store.remover_push_assinatura(endpoint)
    return jsonify({"ok": True, "removida": removida,
                    "mensagem": "Notificações desativadas neste aparelho.",
                    "aparelhos": len(store.listar_push_assinaturas())})


@app.route("/api/dono/push/teste", methods=["POST"])
def api_push_teste():
    resultado = enviar_push_dono(
        "🔔 Teste de notificação",
        "Se chegou, o push do caixa está funcionando.",
        url="/caixa", tag="hamburgueria-teste")
    if not resultado["configurado"]:
        return erro(resultado["erro"], 409)
    if resultado["enviados"] == 0 and not resultado["erro"]:
        return erro("Nenhum aparelho ativou as notificações ainda. "
                    "Clique em Ativar notificações no caixa.", 409)
    if resultado["erro"]:
        return erro("Falha ao enviar o teste: " + resultado["erro"], 502)
    return jsonify({"ok": True, **resultado})


@app.route("/pedido/<pedido_id>")
def tela_pedido_cliente(pedido_id):
    """Tela grande do cliente para apresentar (AGUARDANDO PIX / PAGO)."""
    return render_template("pedido.html", pedido_id=pedido_id)


@app.route("/entregador")
def entregador():
    return render_template("entregador.html")


@app.route("/estoque")
def estoque():
    if not sessao_dono_valida():
        return _tela_login_dono("/estoque")
    return render_template("caixa.html", aba="estoque")


# --------------------------------------------------------------------------
# API — status
# --------------------------------------------------------------------------
@app.route("/api/status")
def api_status():
    return jsonify({
        "ok": True,
        "modo": store.modo,
        "demonstracao": store.modo == "demonstracao",
        "aviso": ("MODO DEMONSTRAÇÃO em memória: sem MongoDB configurado/acessível, "
                  "os dados não persistem ao reiniciar."
                  if store.modo == "demonstracao" else None),
        "banco": MONGO_DB if store.modo == "mongodb" else None,
        "erro_mongo": store.erro_mongo,
        "produtos": len(store.listar_produtos()),
        "pedidos": len(store.listar_pedidos()),
        "entregadores": len(store.listar_entregadores()),
        "impressao_pendentes": len(_fila_impressao()),
        "loja": _visao_loja(),
        "pix_direto_configurado": _pix_configurado(),
        "mercadopago_configurado": _mp_configurado(),
    })



# --------------------------------------------------------------------------
# Abertura/fechamento da loja (manual, pelo caixa) + telefone do cliente
# --------------------------------------------------------------------------
LOJA_PADRAO = {
    "aberta": True,
    "mensagem_fechado": "Estamos fechados no momento. Volte no nosso horário de funcionamento!",
    "horario_texto": "",
    "alterado_em": None,
    "alterado_por": "",
    # Cadastro da loja (preenchido pelo CNPJ via ReceitaWS, editável à mão)
    "nome_loja": "", "endereco": "", "telefone": "", "email": "",
    "cnpj": "", "razao_social": "", "nome_fantasia": "",
    "uf": "", "municipio": "", "situacao_cadastral": "",
    "simples_optante": None, "simei_optante": None,
    "atividade_principal": None, "cnpj_ultima_atualizacao": "",
}
# Campos do cadastro guardados junto da config da loja (sem tela duplicada:
# razão/fantasia/situação/Simples/MEI/atividade só aparecem no resuminho).
CAMPOS_CADASTRO_LOJA = (
    "nome_loja", "endereco", "telefone", "email", "cnpj", "razao_social",
    "nome_fantasia", "uf", "municipio", "situacao_cadastral",
    "simples_optante", "simei_optante", "atividade_principal",
    "cnpj_ultima_atualizacao")


def _cadastro_tem_dado(cadastro):
    return any(valor is not None and valor != "" and valor != {}
               for valor in (cadastro or {}).values())


def _aplicar_cadastro_loja(cfg, cadastro):
    """Aplica os campos do cadastro em cfg (editável, manual manda).
    Devolve a mensagem de erro ou None. Só mexe nos campos enviados."""
    for campo in CAMPOS_CADASTRO_LOJA:
        if campo not in cadastro:
            continue
        valor = cadastro.get(campo)
        if campo in ("simples_optante", "simei_optante"):
            cfg[campo] = None if valor is None else parse_bool(valor, False)
        elif campo == "atividade_principal":
            if isinstance(valor, dict):
                cfg[campo] = {"code": str(valor.get("code") or "")[:20],
                              "text": str(valor.get("text") or "")[:200]}
            elif valor:
                cfg[campo] = {"code": "", "text": str(valor)[:200]}
            else:
                cfg[campo] = None
        elif campo == "cnpj":
            digitos = re.sub(r"\D", "", str(valor or ""))
            if digitos and not _cnpj_valido(digitos):
                return ("CNPJ inválido: confira os 14 dígitos "
                        "(com ou sem pontuação).")
            cfg[campo] = digitos
        elif campo == "uf":
            cfg[campo] = str(valor or "").strip().upper()[:2]
        else:
            cfg[campo] = str(valor or "").strip()[:240]
    return None


def _config_loja():
    cfg = dict(LOJA_PADRAO)
    cfg.update(store.obter_config_loja() or {})
    cfg["aberta"] = parse_bool(cfg.get("aberta"), True)
    return cfg


def _visao_loja(cfg=None, completa=False):
    """Pública (cardápio): só aberta/mensagem/horário. Completa (caixa
    logado, /api/config/loja): inclui o cadastro/CNPJ da loja."""
    cfg = cfg or _config_loja()
    visao = {"aberta": bool(cfg.get("aberta", True)),
            "mensagem_fechado": cfg.get("mensagem_fechado") or LOJA_PADRAO["mensagem_fechado"],
            "horario_texto": cfg.get("horario_texto") or "",
            "alterado_em": cfg.get("alterado_em") or cfg.get("atualizado_em"),
            "alterado_por": cfg.get("alterado_por") or ""}
    if completa:
        visao["cadastro"] = {campo: cfg.get(campo, LOJA_PADRAO.get(campo))
                             for campo in CAMPOS_CADASTRO_LOJA}
    return visao


@app.route("/api/loja", methods=["GET"])
@app.route("/api/config/loja", methods=["GET"])
def api_loja_obter():
    """Estado da loja p/ cardápio e caixa. O cadastro (CNPJ etc.) só sai
    na rota protegida /api/config/loja, nunca na pública /api/loja."""
    completa = request.path == "/api/config/loja"
    return jsonify({"ok": True, "loja": _visao_loja(completa=completa)})


@app.route("/api/config/loja", methods=["POST", "PUT"])
def api_loja_salvar():
    """Caixa abre/fecha a loja, edita mensagem/horário e salva o cadastro
    (CNPJ). Só mexe nos campos enviados: abrir/fechar não apaga o
    cadastro e salvar o cadastro não abre/fecha a loja."""
    dados = request.get_json(silent=True) or {}
    cfg = _config_loja()
    if "aberta" in dados:
        cfg["aberta"] = parse_bool(dados.get("aberta"), True)
    if "mensagem_fechado" in dados:
        cfg["mensagem_fechado"] = str(dados.get("mensagem_fechado") or "").strip()[:240] \
            or LOJA_PADRAO["mensagem_fechado"]
    if "horario_texto" in dados:
        cfg["horario_texto"] = str(dados.get("horario_texto") or "").strip()[:120]
    # Cadastro pode vir solto ou dentro de "cadastro".
    cadastro = dados.get("cadastro") if isinstance(
        dados.get("cadastro"), dict) else dados
    if any(campo in cadastro for campo in CAMPOS_CADASTRO_LOJA):
        problema_cadastro = _aplicar_cadastro_loja(cfg, cadastro)
        if problema_cadastro:
            return erro(problema_cadastro)
    cfg["alterado_em"] = datetime.now(timezone.utc).isoformat()
    cfg["alterado_por"] = str(dados.get("alterado_por") or "caixa").strip()[:60] or "caixa"
    salva = store.salvar_config_loja(cfg)
    return jsonify({"ok": True, "loja": _visao_loja(salva, completa=True)})


# --------------------------------------------------------------------------
# Consulta CNPJ (ReceitaWS): preenche o cadastro da loja sozinho.
# - Sem RECEITAWS_TOKEN no ambiente: API pública (sem autenticação, só
#   cache, até 3 consultas/minuto).
# - Com RECEITAWS_TOKEN (só variável de ambiente do servidor, NUNCA no
#   código/zip/tela): API comercial /days/30 (defasagem máx. 30 dias).
# Cache em memória de 24h por CNPJ. Erro nunca trava o cadastro manual.
# --------------------------------------------------------------------------
RECEITAWS_API = "https://receitaws.com.br/v1/cnpj"
_cache_cnpj = {}
_cache_cnpj_lock = threading.Lock()
CACHE_CNPJ_SEGUNDOS = 24 * 3600


def _cnpj_valido(digitos):
    """14 dígitos + dígito verificador (aceita já só dígitos)."""
    if len(digitos) != 14 or len(set(digitos)) == 1:
        return False
    for tamanho, pesos in ((12, (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)),
                           (13, (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2))):
        soma = sum(int(digitos[i]) * pesos[i] for i in range(tamanho))
        resto = soma % 11
        esperado = 0 if resto < 2 else 11 - resto
        if int(digitos[tamanho]) != esperado:
            return False
    return True


def _receitaws_http(cnpj):
    """Chamada à ReceitaWS (isolada p/ testar com mock).

    Retorna (status_http, json). Token só do ambiente; nunca em log/tela."""
    token = os.environ.get("RECEITAWS_TOKEN", "").strip()
    url = f"{RECEITAWS_API}/{cnpj}/days/30" if token else f"{RECEITAWS_API}/{cnpj}"
    headers = {"Accept": "application/json",
               "User-Agent": "CardapioDigital-Hamburgueria/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        except Exception:
            return exc.code, {}


def _normalizar_empresa_cnpj(cnpj, dados):
    atividade = dados.get("atividade_principal") or []
    principal = atividade[0] if atividade and isinstance(atividade[0], dict) else {}
    endereco = ", ".join(str(parte).strip() for parte in (
        dados.get("logradouro"),
        dados.get("numero"),
        dados.get("complemento"),
        dados.get("bairro"),
        ("CEP " + str(dados.get("cep")).strip()) if dados.get("cep") else "",
    ) if parte and str(parte).strip())
    simples = dados.get("simples") or {}
    simei = dados.get("simei") or {}
    return {
        "cnpj": cnpj,
        "razao_social": str(dados.get("nome") or "").strip(),
        "nome_fantasia": str(dados.get("fantasia") or "").strip(),
        "nome_loja": str(dados.get("fantasia") or dados.get("nome") or "").strip(),
        "endereco": endereco,
        "municipio": str(dados.get("municipio") or "").strip(),
        "uf": str(dados.get("uf") or "").strip().upper()[:2],
        "telefone": str(dados.get("telefone") or "").strip(),
        "email": str(dados.get("email") or "").strip(),
        "situacao_cadastral": str(dados.get("situacao") or "").strip(),
        "simples_optante": (bool(simples.get("optante"))
                            if isinstance(simples, dict) and "optante" in simples else None),
        "simei_optante": (bool(simei.get("optante"))
                          if isinstance(simei, dict) and "optante" in simei else None),
        "atividade_principal": ({"code": str(principal.get("code") or ""),
                                 "text": str(principal.get("text") or "")}
                                if principal else None),
        "cnpj_ultima_atualizacao": str(dados.get("ultima_atualizacao") or "").strip(),
    }


@app.route("/api/consulta-cnpj/<path:cnpj>", methods=["GET"])  # path: aceita CNPJ pontuado com barra
def api_consulta_cnpj(cnpj):
    """Consulta CNPJ p/ preencher o cadastro da empresa.

    No primeiro acesso (ainda sem senha do dono) ou com o caixa logado.

    Não salva nada: devolve os dados p/ a tela preencher; salvar continua
    manual e o que for editado à mão depois é o que vale."""
    digitos = re.sub(r"\D", "", str(cnpj or ""))
    if not _cnpj_valido(digitos):
        return erro("CNPJ inválido: confira os 14 dígitos "
                    "(pode digitar com ou sem pontuação).")
    agora = time.time()
    with _cache_cnpj_lock:
        guardado = _cache_cnpj.get(digitos)
        if guardado and agora - guardado[0] < CACHE_CNPJ_SEGUNDOS:
            return jsonify({"ok": True, "empresa": guardado[1],
                            "cache": True})
    try:
        status, dados = _receitaws_http(digitos)
    except (TimeoutError, urllib.error.URLError) as exc:
        if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
            return erro("A consulta do CNPJ demorou demais (timeout). "
                        "Tente de novo ou preencha à mão.", 504)
        return erro("Não consegui falar com a ReceitaWS agora "
                    "(API fora do ar ou sem internet no servidor). "
                    "Tente de novo ou preencha à mão.", 502)
    except Exception:
        return erro("Não consegui consultar o CNPJ agora. "
                    "Tente de novo ou preencha à mão.", 502)
    if status == 429:
        return erro("Limite de consultas atingido (a API pública permite "
                    "até 3 por minuto). Espere um minuto e tente de novo, "
                    "ou preencha à mão.", 429)
    if status == 402:
        return erro("Sem cota na ReceitaWS (erro 402): a cota do token "
                    "acabou. Confira o plano ou preencha à mão.", 402)
    if status == 504:
        return erro("A ReceitaWS demorou demais para responder (timeout "
                    "504). Tente de novo ou preencha à mão.", 504)
    if status in (401, 403):
        return erro("A ReceitaWS recusou o token do servidor. Confira a "
                    "variável RECEITAWS_TOKEN na hospedagem ou preencha "
                    "à mão.", 502)
    if status != 200 or str(dados.get("status") or "").upper() == "ERROR":
        return erro("CNPJ não encontrado na ReceitaWS (na API pública só "
                    "aparece quem já está no cache dela). Confira o "
                    "número ou preencha à mão.", 404)
    empresa = _normalizar_empresa_cnpj(digitos, dados)
    with _cache_cnpj_lock:
        _cache_cnpj[digitos] = (agora, empresa)
    return jsonify({"ok": True, "empresa": empresa, "cache": False})


def normalizar_telefone(valor):
    """Valida telefone BR simples e devolve formatado, ou None.

    Aceita com/sem máscara e com/sem +55. Exige DDD + 8 dígitos (fixo)
    ou DDD + 9 dígitos começando com 9 (celular/WhatsApp)."""
    digitos = "".join(c for c in str(valor or "") if c.isdigit())
    if len(digitos) in (12, 13) and digitos.startswith("55"):
        digitos = digitos[2:]
    if len(digitos) not in (10, 11):
        return None
    ddd, numero = digitos[:2], digitos[2:]
    if not (11 <= int(ddd) <= 99):
        return None
    if len(numero) == 9 and not numero.startswith("9"):
        return None
    if len(numero) == 8:
        return f"({ddd}) {numero[:4]}-{numero[4:]}"
    return f"({ddd}) {numero[:5]}-{numero[5:]}"


# --------------------------------------------------------------------------
# Pagamento separado (padrão Bar do Zé):
#  💚 Pix direto na conta do dono (documento próprio, sem taxa, anti-calote)
#  💙 Mercado Pago só cartão (Checkout Pro, taxa incluída — gross-up)
# Salvar um bloco NÃO apaga o outro. Sem split/marketplace fee.
# --------------------------------------------------------------------------
PIX_PADRAO = {"chave": "", "nome": "", "cidade": ""}


def _config_pix():
    cfg = dict(PIX_PADRAO)
    salva = store.obter_config_pix() or {}
    for k in PIX_PADRAO:
        if salva.get(k):
            cfg[k] = str(salva[k]).strip()
    return cfg


def _pix_configurado(cfg=None):
    cfg = cfg or _config_pix()
    return bool((cfg.get("chave") or "").strip())


def _visao_config_pix(cfg):
    return {**cfg, "configurado": _pix_configurado(cfg)}


@app.route("/api/config/pix", methods=["GET"])
def api_config_pix_obter():
    return jsonify({"ok": True, "config": _visao_config_pix(_config_pix()),
                    "modo_servidor": store.modo})


@app.route("/api/config/pix", methods=["POST", "PUT"])
def api_config_pix_salvar():
    dados = request.get_json(silent=True) or {}
    cfg = _config_pix()
    for campo in PIX_PADRAO:
        if campo in dados:
            cfg[campo] = str(dados.get(campo) or "").strip()
    if cfg["chave"] and not cfg["nome"]:
        return erro("Informe o nome do recebedor do Pix (igual está no banco).")
    if cfg["chave"] and not cfg["cidade"]:
        return erro("Informe a cidade do recebedor do Pix.")
    salva = store.salvar_config_pix(cfg)
    return jsonify({"ok": True, "config": _visao_config_pix(_config_pix()),
                    "atualizado_em": (salva or {}).get("atualizado_em")})


MP_API = "https://api.mercadopago.com"
MP_PADRAO = {
    "ativo": False, "access_token": "", "public_key": "", "nome_loja": "",
    "url_publica": "", "modo": "teste",
    # MP é só cartão: Pix é direto (bloco verde), boleto fora do padrão.
    "metodos": {"pix": False, "credito": True, "debito": True,
                "boleto": False},
    "parcelas_max": 12, "parcelado_sem_juros": False,
    # Taxas estimadas da operadora (%): conferir na conta do dono.
    "taxa_debito_percent": 1.99,
    "taxa_credito_1x_percent": 4.99,
    "taxa_credito_parcela_extra_percent": 1.50,
}


def _config_mp():
    cfg = dict(MP_PADRAO)
    cfg["metodos"] = dict(MP_PADRAO["metodos"])
    salva = store.obter_config_mp() or {}
    for k, v in salva.items():
        if k == "metodos" and isinstance(v, dict):
            cfg["metodos"].update({m: bool(v.get(m, cfg["metodos"][m]))
                                   for m in cfg["metodos"]})
        elif k in cfg:
            cfg[k] = v
    cfg["parcelas_max"] = max(1, min(12, int(cfg.get("parcelas_max") or 12)))
    cfg["metodos"]["pix"] = False
    cfg["metodos"]["boleto"] = False
    for campo in ("taxa_debito_percent", "taxa_credito_1x_percent",
                  "taxa_credito_parcela_extra_percent"):
        try:
            cfg[campo] = float(cfg.get(campo) or 0)
        except (TypeError, ValueError):
            cfg[campo] = 0.0
    return cfg


def _mp_configurado(cfg=None):
    cfg = cfg or _config_mp()
    return bool(cfg.get("ativo") and (cfg.get("access_token") or "").strip())


def _mascarar_token(token):
    token = (token or "").strip()
    if not token:
        return ""
    return "••••" + token[-4:] if len(token) > 4 else "••••"


def _visao_config_mp(cfg):
    """Para a tela do caixa: token NUNCA volta inteiro, só mascarado."""
    return {
        "ativo": bool(cfg.get("ativo")),
        "configurado": _mp_configurado(cfg),
        "access_token_mascarado": _mascarar_token(cfg.get("access_token")),
        "tem_access_token": bool((cfg.get("access_token") or "").strip()),
        "public_key": cfg.get("public_key") or "",
        "nome_loja": cfg.get("nome_loja") or "",
        "url_publica": cfg.get("url_publica") or "",
        "modo": cfg.get("modo") or "teste",
        "metodos": cfg["metodos"],
        "parcelas_max": cfg["parcelas_max"],
        "parcelado_sem_juros": bool(cfg.get("parcelado_sem_juros")),
        "taxa_debito_percent": cfg.get("taxa_debito_percent"),
        "taxa_credito_1x_percent": cfg.get("taxa_credito_1x_percent"),
        "taxa_credito_parcela_extra_percent": cfg.get(
            "taxa_credito_parcela_extra_percent"),
        "webhook_url": ((cfg.get("url_publica") or "").rstrip("/")
                        + "/webhook/mercadopago"
                        if cfg.get("url_publica") else ""),
        "retorno_url": ((cfg.get("url_publica") or "").rstrip("/")
                        + "/pagamento/retorno/sucesso"
                        if cfg.get("url_publica") else ""),
    }


def _mp_http(metodo, caminho, token, corpo=None):
    """Chamada à API do Mercado Pago (isolada para poder testar com mock).

    Retorna (status_http, json). Nunca registra o token em log."""
    dados = json.dumps(corpo).encode() if corpo is not None else None
    req = urllib.request.Request(
        MP_API + caminho, data=dados, method=metodo,
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        except Exception:
            return exc.code, {}


def _tipos_excluidos(cfg, cartao_tipo=None):
    """MP só cartão: Pix/boleto sempre fora; fora também o outro cartão."""
    m = cfg["metodos"]
    excluidos = [{"id": "bank_transfer"}, {"id": "ticket"}]
    if cartao_tipo == "credito" or not m.get("credito"):
        if cartao_tipo != "credito":
            excluidos.append({"id": "credit_card"})
    if cartao_tipo == "debito" or not m.get("debito"):
        if cartao_tipo != "debito":
            excluidos.append({"id": "debit_card"})
    if cartao_tipo == "credito":
        excluidos.append({"id": "debit_card"})
    if cartao_tipo == "debito":
        excluidos.append({"id": "credit_card"})
    # sem duplicar
    vistos, limpos = set(), []
    for e in excluidos:
        if e["id"] not in vistos:
            vistos.add(e["id"]); limpos.append(e)
    return limpos


def _montar_preferencia_mp(pedido, cfg, base_url):
    """Checkout com o total JÁ com a taxa incluída (dono recebe cheio)."""
    pagamento = pedido.get("pagamento") or {}
    cartao_tipo = pagamento.get("cartao_tipo") or "credito"
    parcelas = int(pagamento.get("parcelas") or 1)
    if cartao_tipo == "debito":
        parcelas = 1
    total_cliente = dinheiro(pagamento.get("total_cliente")
                             or pedido.get("total") or 0)
    base = (cfg.get("url_publica") or base_url or "").rstrip("/")
    titulo = f"Pedido #{pedido.get('numero')} — {nome_loja()}"[:120]
    pref = {
        "items": [{"title": titulo, "quantity": 1,
                   "unit_price": total_cliente, "currency_id": "BRL"}],
        "external_reference": str(pedido["id"]),
        "payment_methods": {
            "excluded_payment_types": _tipos_excluidos(cfg, cartao_tipo),
            "installments": parcelas,
            "default_installments": parcelas,
        },
        "back_urls": {
            "success": f"{base}/pagamento/retorno/sucesso?pedido={pedido['id']}",
            "pending": f"{base}/pagamento/retorno/pendente?pedido={pedido['id']}",
            "failure": f"{base}/pagamento/retorno/falha?pedido={pedido['id']}",
        },
        "metadata": {"pedido_numero": pedido.get("numero"),
                     "valor_pedido_sem_taxa": pedido.get("total"),
                     "taxa_valor": pagamento.get("taxa_valor")},
    }
    digitos = re.sub(r"\D", "", str(pedido.get("telefone") or ""))
    if digitos.startswith("55") and len(digitos) > 11:
        digitos = digitos[2:]
    if len(digitos) >= 10:
        nome = str(pedido.get("cliente") or "").strip()
        partes = nome.split(" ", 1)
        pref["payer"] = {
            "name": partes[0] if partes else "",
            "surname": partes[1] if len(partes) > 1 else "",
            "phone": {"area_code": digitos[:2], "number": digitos[2:]},
        }
    if (cfg.get("nome_loja") or "").strip():
        pref["statement_descriptor"] = cfg["nome_loja"].strip()[:22]
    if base.startswith("https://"):
        pref["auto_return"] = "approved"
        pref["notification_url"] = f"{base}/webhook/mercadopago"
    return pref


def _criar_checkout_mp(pedido, cfg, base_url):
    """Cria a preferência e devolve (init_point, preference_id)."""
    status, resp = _mp_http("POST", "/checkout/preferences",
                            cfg["access_token"].strip(),
                            _montar_preferencia_mp(pedido, cfg, base_url))
    init_point = resp.get("init_point") or resp.get("sandbox_init_point")
    if status not in (200, 201) or not init_point:
        raise RuntimeError(
            "O Mercado Pago recusou a criação do checkout "
            f"(HTTP {status}). Confira Access Token, métodos e parcelas "
            "na aba Pagamentos do caixa.")
    return init_point, resp.get("id")


@app.route("/api/config/mercadopago", methods=["GET"])
def api_config_mp_obter():
    return jsonify({"ok": True, "config": _visao_config_mp(_config_mp()),
                    "modo_servidor": store.modo})


@app.route("/api/config/mercadopago", methods=["POST", "PUT"])
def api_config_mp_salvar():
    dados = request.get_json(silent=True) or {}
    cfg = _config_mp()
    if "ativo" in dados:
        cfg["ativo"] = parse_bool(dados.get("ativo"), False)
    token = (dados.get("access_token") or "").strip()
    # Campo vazio/mascarado = manter o token já salvo (ele nunca volta p/ tela)
    if dados.get("remover_token"):
        cfg["access_token"] = ""
    elif token and "•" not in token:
        cfg["access_token"] = token
    for campo in ("public_key", "nome_loja", "url_publica"):
        if campo in dados:
            cfg[campo] = str(dados.get(campo) or "").strip()
    cfg["url_publica"] = cfg["url_publica"].rstrip("/")
    if dados.get("modo") in ("teste", "producao"):
        cfg["modo"] = dados["modo"]
    if isinstance(dados.get("metodos"), dict):
        for m in ("credito", "debito"):
            if m in dados["metodos"]:
                cfg["metodos"][m] = parse_bool(dados["metodos"][m], False)
    cfg["metodos"]["pix"] = False
    cfg["metodos"]["boleto"] = False
    for campo in ("taxa_debito_percent", "taxa_credito_1x_percent",
                  "taxa_credito_parcela_extra_percent"):
        if campo in dados:
            try:
                valor = parse_valor(dados[campo])
            except (TypeError, ValueError):
                return erro("Taxa inválida: informe a porcentagem, ex.: 4,99.")
            if valor < 0 or valor >= 50:
                return erro("Taxa precisa ficar entre 0% e 50%.")
            cfg[campo] = valor
    if "parcelas_max" in dados:
        try:
            cfg["parcelas_max"] = max(1, min(12, int(dados["parcelas_max"])))
        except (TypeError, ValueError):
            return erro("Parcelas máximas: informe um número de 1 a 12.")
    if "parcelado_sem_juros" in dados:
        cfg["parcelado_sem_juros"] = parse_bool(
            dados.get("parcelado_sem_juros"), False)
    if cfg["ativo"] and not cfg["access_token"]:
        return erro("Para ativar o Mercado Pago, informe o Access Token "
                    "da conta do lojista.")
    if cfg["ativo"] and not (cfg["metodos"].get("credito")
                             or cfg["metodos"].get("debito")):
        return erro("Ative crédito e/ou débito no Mercado Pago "
                    "(Pix é direto, no bloco verde).")
    salva = store.salvar_config_mp(cfg)
    return jsonify({"ok": True, "config": _visao_config_mp(_config_mp()),
                    "atualizado_em": (salva or {}).get("atualizado_em")})


@app.route("/api/config/mercadopago/testar", methods=["POST"])
def api_config_mp_testar():
    """Valida a credencial sem criar cobrança (GET /users/me)."""
    dados = request.get_json(silent=True) or {}
    token = (dados.get("access_token") or "").strip()
    if not token or "•" in token:
        token = (_config_mp().get("access_token") or "").strip()
    if not token:
        return erro("Sem Access Token para testar: cole o token do "
                    "Mercado Pago Developers e salve/teste de novo.")
    if len(token) < 20 or " " in token:
        return erro("Access Token com formato estranho: confira se copiou "
                    "inteiro, sem espaços.")
    try:
        status, resp = _mp_http("GET", "/users/me", token)
    except Exception:
        return erro("Não consegui falar com o Mercado Pago agora "
                    "(sem internet no servidor?). Tente de novo.", 502)
    if status != 200:
        return erro(f"O Mercado Pago recusou essa credencial (HTTP {status}). "
                    "Confira se é o Access Token da aplicação certa "
                    "(teste ou produção).", 400)
    return jsonify({"ok": True,
                    "mensagem": "Credencial aceita pelo Mercado Pago"
                                + (f" — conta: {resp.get('nickname')}"
                                   if resp.get("nickname") else "") + ".",
                    "conta": resp.get("nickname"),
                    "site_id": resp.get("site_id")})


@app.route("/api/cardapio/pagamentos", methods=["GET"])
def api_cardapio_pagamentos():
    """O que o cardápio pode mostrar ao cliente (sem nenhum token)."""
    cfg = _config_mp()
    pix = _config_pix()
    return jsonify({"ok": True,
                    "pix_direto": {"ativo": _pix_configurado(pix),
                                   "nome": pix.get("nome") or "",
                                   "cidade": pix.get("cidade") or ""},
                    "mercadopago": {
        "ativo": _mp_configurado(cfg),
        "metodos": cfg["metodos"],
        "parcelas_max": cfg["parcelas_max"],
        "parcelado_sem_juros": bool(cfg.get("parcelado_sem_juros")),
        "nome_loja": cfg.get("nome_loja") or "",
        "public_key": cfg.get("public_key") or "",
        "taxa_debito_percent": cfg.get("taxa_debito_percent"),
        "taxa_credito_1x_percent": cfg.get("taxa_credito_1x_percent"),
        "taxa_credito_parcela_extra_percent": cfg.get(
            "taxa_credito_parcela_extra_percent"),
    }})


@app.route("/pagamento/retorno/<resultado>")
def pagamento_retorno(resultado):
    if resultado not in ("sucesso", "pendente", "falha"):
        resultado = "pendente"
    pedido_id = (request.args.get("pedido")
                 or request.args.get("external_reference") or "")
    return render_template("pagamento_retorno.html", resultado=resultado,
                           pedido_id=pedido_id)


@app.route("/api/pedidos/<pedido_id>/mercadopago/checkout", methods=["POST"])
def api_checkout_mp(pedido_id):
    """(Re)gera o link de checkout de um pedido aguardando pagamento."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    cfg = _config_mp()
    if not _mp_configurado(cfg):
        return erro("Mercado Pago não está ativado/configurado no caixa.", 409)
    if pedido.get("pagamento_status") == "aprovado":
        return erro("Este pedido já está pago.", 409)
    if pedido.get("status") == "cancelado":
        return erro("Este pedido foi cancelado.", 409)
    try:
        init_point, pref_id = _criar_checkout_mp(pedido, cfg, request.url_root)
    except Exception as exc:
        return erro(str(exc), 502)
    mp = dict(pedido.get("pagamento_mp") or {})
    mp.update({"preference_id": pref_id, "checkout_url": init_point})
    atualizado = store.atualizar_pedido(pedido_id, {
        "pagamento_status": "aguardando", "pagamento_mp": mp})
    return jsonify({"ok": True, "checkout_url": init_point,
                    "pedido": atualizado})


_MP_STATUS = {"approved": "aprovado", "pending": "pendente",
              "in_process": "pendente", "in_mediation": "pendente",
              "authorized": "pendente", "rejected": "recusado",
              "cancelled": "cancelado", "refunded": "cancelado",
              "charged_back": "cancelado"}


@app.route("/webhook/mercadopago", methods=["POST"])
def webhook_mercadopago():
    """Notificação do Mercado Pago: NUNCA confia só no corpo — consulta
    o pagamento na API e casa pelo external_reference (= id do pedido)."""
    dados = request.get_json(silent=True) or {}
    pagamento_id = ((dados.get("data") or {}).get("id")
                    or dados.get("id")
                    or request.args.get("data.id")
                    or request.args.get("id"))
    tipo = dados.get("type") or dados.get("topic") or request.args.get("type")
    if not pagamento_id or (tipo and tipo not in ("payment", "pagamento")):
        return jsonify({"ok": True, "ignorado": True}), 200
    cfg = _config_mp()
    if not (cfg.get("access_token") or "").strip():
        return jsonify({"ok": True, "ignorado": "sem token configurado"}), 200
    try:
        status_http, pag = _mp_http("GET", f"/v1/payments/{pagamento_id}",
                                    cfg["access_token"].strip())
    except Exception:
        return jsonify({"ok": False, "erro": "consulta falhou"}), 502
    if status_http != 200:
        return jsonify({"ok": True, "ignorado": f"pagamento HTTP {status_http}"}), 200
    pedido = store.obter_pedido(str(pag.get("external_reference") or ""))
    if not pedido:
        return jsonify({"ok": True, "ignorado": "pedido não encontrado"}), 200
    novo = _MP_STATUS.get(str(pag.get("status") or ""), "pendente")
    mp = dict(pedido.get("pagamento_mp") or {})
    mp.update({
        "payment_id": str(pag.get("id") or pagamento_id),
        "status_mp": pag.get("status"),
        "metodo": pag.get("payment_method_id"),
        "tipo_metodo": pag.get("payment_type_id"),
        "parcelas": pag.get("installments"),
        "valor": pag.get("transaction_amount"),
        "atualizado_em": datetime.now(timezone.utc).isoformat(),
    })
    campos = {"pagamento_status": novo, "pagamento_mp": mp}
    if novo == "aprovado":
        campos.update(confirmar_pagamento_pedido(pedido, "webhook_mercadopago"))
        campos["pagamento_mp"] = mp
    elif novo == "cancelado" and pedido.get("status") not in (
            "entregue", "finalizado"):
        devolver_estoque_pedido(pedido)
        campos["estoque_devolvido"] = bool(pedido.get("estoque_devolvido"))
        pagamento = dict(pedido.get("pagamento") or {})
        pagamento["status"] = "cancelado"
        campos["pagamento"] = pagamento
    store.atualizar_pedido(pedido["id"], campos)
    if novo == "aprovado" and pedido.get("pagamento_status") != "aprovado":
        notificar_push_dono(
            f"✅ Pagamento aprovado #{pedido.get('numero')}",
            _push_resumo_pedido(pedido),
            url="/caixa", tag=f"pagamento-{pedido.get('numero')}")
    return jsonify({"ok": True, "pedido_numero": pedido.get("numero"),
                    "pagamento_status": novo}), 200


# --------------------------------------------------------------------------
# API — produtos / estoque
# Custo/lucro são internos: só aparecem na visão do estoque/caixa
# (/api/produtos). A visão pública do cardápio (/api/cardapio/produtos)
# nunca traz custo, lucro nem a imagem em base64.
# --------------------------------------------------------------------------
def _imagem_url(produto):
    if not produto or not produto.get("imagem_base64"):
        return None
    versao = str(produto.get("atualizado_em") or "").replace(":", "").replace("-", "")
    return f"/api/produtos/{produto['id']}/imagem?v={versao}"


def _calculos(produto):
    preco = round(parse_valor(produto.get("preco")), 2)
    custo = round(parse_valor(produto.get("custo")), 2)
    qtd = int(produto.get("quantidade") or 0)
    lucro_un = round(preco - custo, 2)
    return {
        # quanto tem que pagar na compra dessa quantidade
        "pagar_compra": round(custo * qtd, 2),
        "lucro_unidade": lucro_un,
        "margem_percentual": round(lucro_un / preco * 100, 2) if preco else 0.0,
        "markup_percentual": round(lucro_un / custo * 100, 2) if custo else 0.0,
        "valor_estoque_custo": round(custo * qtd, 2),
        "valor_estoque_venda": round(preco * qtd, 2),
        "lucro_potencial": round(lucro_un * qtd, 2),
    }


def _visao_estoque(produto, pedidos=None):
    base = normalizar_estoque_produto(produto)
    p = {k: v for k, v in base.items() if k != "imagem_base64"}
    p.setdefault("descricao", "")
    p["custo"] = round(parse_valor(p.get("custo")), 2)
    p.setdefault("ativo", True)
    for campo in ("codigo", "ean", "ncm"):
        p[campo] = str(p.get(campo) or "")
    p["imagem_url"] = _imagem_url(produto) or "/static/img/capa.jpg"
    p["tem_imagem"] = bool(produto.get("imagem_base64"))
    disponivel = estoque_disponivel(base, pedidos)
    p["estoque_disponivel"] = disponivel
    p["estoque_reservado"] = (estoque_reservado(base["id"], pedidos)
                              if disponivel is not None else 0)
    p["esgotado"] = disponivel is not None and disponivel <= 0
    p["estoque_baixo"] = bool(
        disponivel is not None and not p["esgotado"]
        and disponivel <= p["estoque_minimo"])
    p["estoque_meta_efetiva"] = meta_estoque(base)
    p["caixas_aproximadas"] = (
        round(p["quantidade"] / p["unidades_por_caixa"], 1)
        if p["unidades_por_caixa"] > 1 else None)
    p["calculos"] = _calculos(base)
    return p


def _visao_publica(produto, pedidos=None):
    base = normalizar_estoque_produto(produto)
    disponivel = estoque_disponivel(base, pedidos)
    return {
        "id": produto["id"],
        "nome": produto.get("nome") or "",
        "categoria": produto.get("categoria") or "Geral",
        "descricao": produto.get("descricao") or "",
        "preco": round(parse_valor(produto.get("preco")), 2),
        "quantidade": base["quantidade"],
        "estoque_disponivel": disponivel,
        "controla_estoque": base["controla_estoque"],
        "controlar_estoque": base["controla_estoque"],
        "esgotado": bool(disponivel is not None and disponivel <= 0),
        "ativo": parse_bool(produto.get("ativo"), True),
        # None = sem foto cadastrada: o cardápio mantém a foto que já tem
        # (itens antigos) ou usa a imagem padrão (produto novo).
        "imagem_url": _imagem_url(produto),
    }


def _dados_produto():
    if request.files or request.form:
        campos = ("nome", "categoria", "descricao", "preco", "custo",
                   "quantidade", "estoque_minimo", "estoque_meta",
                   "fornecedor", "fornecedor_whatsapp",
                   "unidades_por_caixa", "embalagem",
                   "controla_estoque", "controlar_estoque", "ativo",
                   "codigo", "ean", "ncm")
        return {k: request.form.get(k) for k in campos
                if request.form.get(k) is not None}
    return request.get_json(silent=True) or {}


@app.route("/api/produtos", methods=["GET"])
def api_listar_produtos():
    pedidos = store.listar_pedidos()
    produtos = [_visao_estoque(p, pedidos) for p in store.listar_produtos()]
    resumo = {
        "total_investido": round(sum(p["calculos"]["valor_estoque_custo"]
                                      for p in produtos), 2),
        "valor_total_venda": round(sum(p["calculos"]["valor_estoque_venda"]
                                        for p in produtos), 2),
        "lucro_potencial_total": round(sum(p["calculos"]["lucro_potencial"]
                                            for p in produtos), 2),
    }
    alertas = [p for p in produtos if p["esgotado"] or p["estoque_baixo"]]
    return jsonify({"ok": True, "modo": store.modo,
                    "produtos": produtos, "resumo": resumo,
                    "alertas": alertas, "presets": PRESETS_EMBALAGEM})


@app.route("/api/cardapio/produtos", methods=["GET"])
def api_cardapio_produtos():
    """Produtos para o cardápio do cliente (sem custo/lucro)."""
    pedidos = store.listar_pedidos()
    return jsonify({"ok": True, "produtos": [
        _visao_publica(p, pedidos) for p in store.listar_produtos()]})


@app.route("/api/produtos", methods=["POST"])
def api_criar_produto():
    dados = _dados_produto()
    if not (dados.get("nome") or "").strip():
        return erro("Informe o nome do produto.")
    if store.produto_por_nome(dados["nome"]):
        return erro("Já existe um produto com esse nome no estoque. "
                    "Edite o existente para atualizar preço, foto e custo.", 409)
    try:
        imagem_base64, imagem_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    if imagem_base64:
        dados["imagem_base64"] = imagem_base64
        dados["imagem_tipo"] = imagem_tipo
    try:
        produto = store.criar_produto(dados)
    except (TypeError, ValueError):
        return erro("Preço/custo/quantidade inválidos.")
    return jsonify({"ok": True, "produto": _visao_estoque(produto)}), 201


@app.route("/api/produtos/<produto_id>", methods=["PUT", "PATCH"])
def api_editar_produto(produto_id):
    if not store.obter_produto(produto_id):
        return erro("Produto não encontrado.", 404)
    dados = _dados_produto()
    outro = store.produto_por_nome(dados.get("nome") or "")
    if outro and outro["id"] != produto_id:
        return erro("Já existe outro produto com esse nome no estoque.", 409)
    try:
        imagem_base64, imagem_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    if imagem_base64:
        dados["imagem_base64"] = imagem_base64
        dados["imagem_tipo"] = imagem_tipo
    try:
        produto = store.atualizar_produto(produto_id, dados)
    except (TypeError, ValueError):
        return erro("Preço/custo/quantidade inválidos.")
    return jsonify({"ok": True, "produto": _visao_estoque(produto)})


@app.route("/api/produtos/<produto_id>/imagem", methods=["GET", "POST", "PUT"])
def api_imagem_produto(produto_id):
    produto = store.obter_produto(produto_id)
    if not produto:
        return erro("Produto não encontrado.", 404)
    if request.method in ("POST", "PUT"):
        try:
            imagem_base64, imagem_tipo = _ler_foto_enviada()
        except ValueError as exc:
            return erro(str(exc))
        if not imagem_base64:
            return erro("Envie a imagem do produto (jpg, png ou webp).")
        atualizado = store.atualizar_produto(produto_id, {
            "imagem_base64": imagem_base64, "imagem_tipo": imagem_tipo})
        return jsonify({"ok": True, "produto": _visao_estoque(atualizado)})
    if not produto.get("imagem_base64"):
        return redirect("/static/img/capa.jpg")
    return Response(base64.b64decode(produto["imagem_base64"]),
                    mimetype=produto.get("imagem_tipo") or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.route("/api/produtos/<produto_id>", methods=["DELETE"])
def api_excluir_produto(produto_id):
    if not store.excluir_produto(produto_id):
        return erro("Produto não encontrado.", 404)
    return jsonify({"ok": True})


@app.route("/api/produtos/<produto_id>/estoque", methods=["POST"])
@app.route("/api/dono/produtos/<produto_id>/estoque", methods=["POST"])
def api_ajustar_estoque(produto_id):
    """Movimentação igual boteco + compatível com o caixa antigo.

    tipo=caixa: quantidade de caixas × unidades_por_caixa (configurável);
    tipo=unidades: soma/subtrai unidades; tipo=ajuste: fixa a contagem.
    Legado: acao=entrada|saida|ajuste com quantidade em unidades.
    """
    produto = store.obter_produto(produto_id)
    if not produto:
        return erro("Produto não encontrado.", 404)
    produto = normalizar_estoque_produto(produto)
    dados = request.get_json(silent=True) or {}
    try:
        qtd = int(dados.get("quantidade"))
    except (TypeError, ValueError):
        return erro("Informe a quantidade (número inteiro).")
    campos = {}
    if dados.get("unidades_por_caixa") is not None:
        try:
            campos["unidades_por_caixa"] = max(
                1, int(dados["unidades_por_caixa"]))
        except (TypeError, ValueError):
            return erro("Unidades por caixa inválidas.")
        produto["unidades_por_caixa"] = campos["unidades_por_caixa"]
    if dados.get("embalagem"):
        campos["embalagem"] = str(dados["embalagem"])[:80]
    tipo = str(dados.get("tipo") or "").lower()
    acao = str(dados.get("acao") or "").lower()
    antes = produto["quantidade"]
    if tipo == "caixa" or acao == "caixa":
        if qtd <= 0:
            return erro("Informe quantas caixas entraram (1, 2, 3...).")
        nova = antes + qtd * produto["unidades_por_caixa"]
        movimento = (f"entraram {qtd} caixa(s) de "
                     f"{produto['unidades_por_caixa']} = "
                     f"+{qtd * produto['unidades_por_caixa']} unidades")
    elif tipo == "unidades" or acao in ("entrada", "saida"):
        delta = qtd if tipo == "unidades" or acao == "entrada" else -qtd
        if delta == 0:
            return erro("Informe quantas unidades entraram ou saíram.")
        nova = antes + delta
        movimento = f"{delta:+d} unidade(s)"
    elif tipo == "ajuste" or acao == "ajuste":
        nova = qtd
        movimento = f"contagem ajustada para {qtd} unidades"
    else:
        return erro("Movimentação inválida: use caixa, unidades ou ajuste.")
    if nova < 0:
        return erro(f"Estoque não pode ficar negativo: {produto['nome']} tem "
                    f"{antes} unidade(s).", 409)
    campos["quantidade"] = nova
    campos["controla_estoque"] = True
    atualizado = store.atualizar_produto(produto_id, campos)
    visao = _visao_estoque(atualizado)
    return jsonify({"ok": True, "produto": visao, "antes": antes,
                    "movimento": movimento,
                    "mensagem": f"{produto['nome']}: {movimento}. "
                                f"Estoque agora: {nova} unidades."})


# --------------------------------------------------------------------------
# API — pedidos
# --------------------------------------------------------------------------
def _normalizar_itens(itens_brutos):
    itens = []
    for bruto in itens_brutos or []:
        nome = (bruto.get("nome") or "").strip()
        if not nome:
            raise ValueError("Cada item precisa de nome.")
        quantidade = int(bruto.get("quantidade") or 1)
        if quantidade < 1:
            raise ValueError(f"Quantidade inválida para {nome}.")
        preco = round(float(bruto.get("preco") or 0), 2)
        adicionais = []
        for ad in bruto.get("adicionais") or []:
            if isinstance(ad, str):
                adicionais.append({"nome": ad, "preco": 0.0})
            else:
                adicionais.append({
                    "nome": (ad.get("nome") or "").strip(),
                    "preco": round(float(ad.get("preco") or 0), 2),
                })
        unitario = preco + sum(a["preco"] for a in adicionais)
        itens.append({
            "produto_id": bruto.get("produto_id"),
            "nome": nome,
            "quantidade": quantidade,
            "preco": preco,
            "adicionais": adicionais,
            "observacao": (bruto.get("observacao") or "").strip(),
            "subtotal": round(unitario * quantidade, 2),
        })
    return itens


@app.route("/api/pedidos", methods=["POST"])
def api_criar_pedido():
    dados = request.get_json(silent=True) or {}
    loja = _config_loja()
    if not loja.get("aberta", True):
        msg = loja.get("mensagem_fechado") or LOJA_PADRAO["mensagem_fechado"]
        horario = (loja.get("horario_texto") or "").strip()
        return erro(f"Loja fechada no momento. {msg}"
                    + (f" Horário: {horario}." if horario else ""), 409)
    # Telefone do cliente é obrigatório nos pedidos novos (contato do
    # caixa/entregador). Pedidos antigos sem telefone só são exibidos,
    # nunca revalidados.
    telefone = normalizar_telefone(dados.get("telefone")
                                   or dados.get("cliente_telefone"))
    if not telefone:
        return erro("Informe um telefone/WhatsApp válido com DDD, "
                    "ex.: (16) 99175-9685.")
    tipo = (dados.get("tipo") or "").lower()
    if tipo not in TIPOS_VALIDOS:
        return erro("Tipo de pedido inválido: use balcao, retirada ou entrega.")
    pagamento = dados.get("pagamento") or {}
    if isinstance(pagamento, str):
        pagamento = {"forma": pagamento}
    forma = (pagamento.get("forma") or "").lower()
    if forma not in PAGAMENTOS_VALIDOS:
        return erro("Forma de pagamento inválida: use pix, cartao, dinheiro "
                    "ou mercadopago.")
    cfg_mp = _config_mp()
    cfg_pix = _config_pix()
    # Pix direto só quando o dono configurou a chave (bloco verde);
    # sem chave, Pix continua presencial no caixa/retirada/entrega.
    pix_direto = forma == "pix" and _pix_configurado(cfg_pix) \
        and pagamento.get("modo") != "presencial"
    cartao_tipo = str(pagamento.get("cartao_tipo") or "credito").lower()
    if cartao_tipo not in ("credito", "debito"):
        cartao_tipo = "credito"
    try:
        parcelas = int(pagamento.get("parcelas") or 1)
    except (TypeError, ValueError):
        parcelas = 1
    parcelas = max(1, min(int(cfg_mp.get("parcelas_max") or 12), parcelas))
    if cartao_tipo == "debito":
        parcelas = 1
    if forma == "mercadopago":
        if not _mp_configurado(cfg_mp):
            return erro("Mercado Pago não está ativado/configurado no caixa. "
                        "Escolha Pix, cartão ou dinheiro.", 409)
        if not cfg_mp["metodos"].get(cartao_tipo):
            return erro("Esse cartão está desligado no Mercado Pago. "
                        "Escolha outra forma de pagamento.", 409)
    try:
        itens = _normalizar_itens(dados.get("itens"))
    except (TypeError, ValueError) as exc:
        return erro(str(exc))
    if not itens:
        return erro("O pedido precisa de pelo menos um item.")
    if tipo == "entrega" and not (dados.get("endereco") or {}):
        return erro("Pedido de entrega precisa do endereço (com CEP).")

    # Estoque + preço atual do servidor (produto cadastrado manda no preço;
    # item só do cardápio estático usa o preço enviado, sem controle).
    pedidos_existentes = store.listar_pedidos()
    necessarios = {}
    for item in itens:
        produto = None
        if item.get("produto_id"):
            produto = store.obter_produto(str(item["produto_id"]))
        if produto is None:
            produto = store.produto_por_nome(item["nome"])
        if produto:
            if not parse_bool(produto.get("ativo"), True):
                return erro(f"{produto['nome']} saiu do cardápio. "
                            "Atualize a página e tente de novo.", 409)
            item["produto_id"] = produto["id"]
            item["nome"] = produto.get("nome") or item["nome"]
            item["preco"] = dinheiro(produto.get("preco"))
            unitario = item["preco"] + sum(
                float(a.get("preco") or 0) for a in item["adicionais"])
            item["subtotal"] = dinheiro(unitario * item["quantidade"])
            if normalizar_estoque_produto(produto)["controla_estoque"]:
                atual = necessarios.get(produto["id"], (produto, 0))[1]
                necessarios[produto["id"]] = (
                    produto, atual + item["quantidade"])
    for produto, qtd in necessarios.values():
        disponivel = estoque_disponivel(produto, pedidos_existentes)
        if disponivel is not None and disponivel < qtd:
            if disponivel <= 0:
                return erro(f"{produto['nome']} esgotou. "
                            "Escolha outro item.", 409)
            return erro(
                f"Só restam {disponivel} unidade(s) de {produto['nome']} "
                f"(o resto está reservado aguardando pagamento) e o "
                f"pedido pede {qtd}.", 409)

    total = dinheiro(sum(i["subtotal"] for i in itens))
    taxa_percent = taxa_cartao_percent(cfg_mp, cartao_tipo, parcelas) \
        if forma == "mercadopago" else 0.0
    try:
        total_cliente = total_com_taxa(total, taxa_percent)
    except ValueError as exc:
        return erro(str(exc))
    codigo_pagamento = gerar_codigo_pagamento() if pix_direto else None
    pedido = {
        "itens": itens,
        "tipo": tipo,
        "cliente": (dados.get("cliente") or dados.get("nome") or "").strip(),
        "telefone": telefone,
        "mesa": str(dados.get("mesa") or "").strip(),
        "endereco": dados.get("endereco") or {},
        "pagamento": {
            "forma": forma,
            "modo": "direto" if pix_direto else "presencial"
                    if forma != "mercadopago" else "online",
            "troco_para": pagamento.get("troco_para"),
            "cartao_tipo": cartao_tipo if forma == "mercadopago" else None,
            "parcelas": parcelas if forma == "mercadopago" else 1,
            "taxa_percent": taxa_percent,
            "taxa_valor": dinheiro(total_cliente - total),
            "total_cliente": total_cliente,
            "status": "aguardando",
            "pix_copia_e_cola": None,
        },
        "total": total,  # valor que o dono recebe (sem a taxa do cartão)
        "total_cliente": total_cliente,
        "status": "novo",
        # Todo pedido nasce aguardando pagamento: reserva o estoque e só
        # baixa quando o caixa/webhook confirma (uma vez só).
        "pagamento_status": "aguardando_pix" if pix_direto else "aguardando",
        "codigo_pagamento": codigo_pagamento,
        "estoque_baixado": False,
        "estoque_devolvido": False,
        "pagamento_mp": ({"preference_id": None, "checkout_url": None,
                          "payment_id": None, "metodo": None,
                          "tipo_metodo": None, "parcelas": None}
                         if forma == "mercadopago" else None),
        # Entrega: código que SÓ o cliente sabe (mostra/fala ao entregador,
        # que digita para confirmar). Balcão/retirada não têm código.
        "codigo_confirmacao": (f"{secrets.randbelow(10000):04d}"
                               if tipo == "entrega" else None),
        "entrega_status": "aguardando" if tipo == "entrega" else None,
        "entregador": {"id": None, "nome": "", "foto_url": None,
                       "veiculo": "", "placa": "",
                       "aceito_em": None, "saiu_em": None,
                       "entregue_em": None, "localizacao": None},
        "acoes_entregador": [],
        # Fila de impressão da notinha: todo pedido nasce pendente, mesmo
        # com o caixa fechado. Ao abrir, o caixa vê a fila e imprime.
        "impressao": {"status": "pendente", "impresso_em": None, "vezes": 0},
    }
    criado = store.criar_pedido(pedido)
    notificar_push_dono(
        f"🍔 Pedido novo #{criado.get('numero')}",
        _push_resumo_pedido(criado),
        url="/caixa", tag=f"pedido-{criado.get('numero')}")

    if pix_direto:
        copia = gerar_pix_copia_e_cola(
            cfg_pix["chave"], cfg_pix.get("nome") or nome_loja(),
            cfg_pix.get("cidade") or "BRASIL", total,
            f"HAMB{criado['numero']}")
        pag = dict(criado.get("pagamento") or {})
        pag["pix_copia_e_cola"] = copia
        criado = store.atualizar_pedido(
            criado["id"], {"pagamento": pag}) or criado
        return jsonify({"ok": True, "pedido": criado, "pix": {
            "copia_e_cola": copia, "valor": total,
            "qr_url": f"/api/pedidos/{criado['id']}/pix-qr.png",
            "codigo_pagamento": codigo_pagamento,
            "instrucao": "Pague no app do seu banco e mostre o código ao "
                         "caixa. Ele confirma depois de ver o dinheiro "
                         "na conta dele.",
        }}), 201

    if forma == "mercadopago":
        try:
            init_point, pref_id = _criar_checkout_mp(
                criado, cfg_mp, request.url_root)
        except Exception as exc:
            # Pedido fica aguardando pagamento; cliente pode tentar de novo
            # pelo botão "Pagar agora" em Meus pedidos (sem duplicar pedido).
            return jsonify({"ok": True, "pedido": criado,
                            "checkout_url": None,
                            "checkout_erro": str(exc)}), 201
        mp = dict(criado.get("pagamento_mp") or {})
        mp.update({"preference_id": pref_id, "checkout_url": init_point})
        criado = store.atualizar_pedido(
            criado["id"], {"pagamento_mp": mp}) or criado
        return jsonify({"ok": True, "pedido": criado,
                        "checkout_url": init_point}), 201

    return jsonify({"ok": True, "pedido": criado}), 201


@app.route("/api/pedidos", methods=["GET"])
def api_listar_pedidos():
    status = request.args.get("status")
    if status and status not in STATUS_VALIDOS:
        return erro(f"Status inválido: use {', '.join(STATUS_VALIDOS)}.")
    return jsonify({"ok": True, "modo": store.modo,
                    "pedidos": store.listar_pedidos(status)})


@app.route("/api/pedidos/<pedido_id>", methods=["GET"])
def api_obter_pedido(pedido_id):
    """Consulta do cliente ao PRÓPRIO pedido (acompanhamento no cardápio).

    Retorna só o necessário para acompanhar: número, status, itens, total,
    tipo, pagamento e horários. Não expõe endereço/cliente nem a lista
    inteira de pedidos (essa é do caixa)."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    pag = dict(pedido.get("pagamento") or {})
    return jsonify({"ok": True, "pedido": {
        "id": pedido["id"],
        "numero": pedido.get("numero"),
        "status": pedido.get("status"),
        "cliente": pedido.get("cliente") or "",
        "mesa": pedido.get("mesa") or "",
        "itens": pedido.get("itens", []),
        "total": pedido.get("total"),
        "total_cliente": pag.get("total_cliente") or pedido.get("total"),
        "tipo": pedido.get("tipo"),
        "pagamento": pag,
        "pagamento_status": pedido.get("pagamento_status"),
        "codigo_pagamento": pedido.get("codigo_pagamento"),
        "pix_qr_url": (f"/api/pedidos/{pedido['id']}/pix-qr.png"
                       if pag.get("pix_copia_e_cola") else None),
        "pagamento_mp": {k: (pedido.get("pagamento_mp") or {}).get(k)
                         for k in ("metodo", "tipo_metodo", "parcelas",
                                   "status_mp")},
        "criado_em": pedido.get("criado_em"),
        "atualizado_em": pedido.get("atualizado_em") or pedido.get("criado_em"),
        # Acompanhamento da entrega (só o dono do id salvo no aparelho vê
        # o código; a tela do entregador nunca recebe este campo):
        "codigo_confirmacao": pedido.get("codigo_confirmacao"),
        "entrega_status": pedido.get("entrega_status"),
        "entregador_nome": (pedido.get("entregador") or {}).get("nome") or "",
        "entregador_foto_url": (pedido.get("entregador") or {}).get("foto_url"),
        "entregador_localizacao": (pedido.get("entregador") or {}).get("localizacao"),
        "entrega_aceito_em": (pedido.get("entregador") or {}).get("aceito_em"),
        "entrega_saiu_em": (pedido.get("entregador") or {}).get("saiu_em"),
        "entrega_entregue_em": (pedido.get("entregador") or {}).get("entregue_em"),
    }})


@app.route("/api/pedidos/<pedido_id>/pix-qr.png")
def api_pix_qr(pedido_id):
    pedido = store.obter_pedido(pedido_id)
    copia = ((pedido or {}).get("pagamento") or {}).get("pix_copia_e_cola")
    if not copia:
        return erro("QR do Pix não encontrado para este pedido.", 404)
    try:
        return Response(_qr_png(copia), mimetype="image/png")
    except ImportError:
        return erro("Pacote qrcode não instalado no servidor "
                    "(pip install -r requirements.txt). "
                    "Use o Pix copia e cola.", 501)


@app.route("/api/pedidos/<pedido_id>/confirmar-pagamento",
           methods=["POST"])
def api_confirmar_pagamento(pedido_id):
    """Caixa confirma o pagamento (baixa o estoque uma vez só).

    Pix direto = anti-calote: exige o código DESTE pedido + viu na conta.
    Presencial/MP manual: confirma que recebeu/viu no aplicativo.
    """
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    if pedido.get("status") == "cancelado":
        return erro("Este pedido foi cancelado.", 409)
    if pedido.get("pagamento_status") == "aprovado":
        return jsonify({"ok": True, "pedido": pedido,
                        "mensagem": "Este pedido já estava PAGO."})
    dados = request.get_json(silent=True) or {}
    pag = pedido.get("pagamento") or {}
    if pag.get("forma") == "pix" and pag.get("modo") == "direto":
        codigo = str(dados.get("codigo_pagamento")
                     or dados.get("codigo_confirmacao") or "").strip().upper()
        if not pedido.get("codigo_pagamento") \
                or codigo != str(pedido["codigo_pagamento"]).upper():
            return erro("Código de confirmação não bate com este pedido. "
                        "Confira o valor e o nome no seu banco e o código "
                        "na tela do cliente. Print não é pagamento.", 400)
        if not parse_bool(dados.get("viu_na_conta"), False):
            return erro("Só confirme depois de ver o dinheiro na sua conta.",
                        400)
        por = "caixa_pix_direto"
    elif pag.get("forma") == "mercadopago":
        por = "caixa_mercadopago"
    else:
        por = "caixa_presencial"
    campos = confirmar_pagamento_pedido(pedido, por)
    atualizado = store.atualizar_pedido(pedido_id, campos)
    return jsonify({"ok": True, "pedido": atualizado,
                    "mensagem": "🟢 PAGO confirmado! Estoque baixado."})


@app.route("/api/pedidos/<pedido_id>/status", methods=["PATCH", "PUT", "POST"])
def api_status_pedido(pedido_id):
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    dados = request.get_json(silent=True) or {}
    novo_status = (dados.get("status") or "").lower()
    if novo_status not in STATUS_VALIDOS:
        return erro(f"Status inválido: use {', '.join(STATUS_VALIDOS)}.")
    if novo_status == "cancelado" and pedido.get("status") in (
            "entregue", "finalizado"):
        return erro("Pedido já entregue/finalizado não pode ser cancelado "
                    "(o estoque não volta).", 409)
    campos = {"status": novo_status}
    if novo_status == "cancelado" and pedido.get("status") != "cancelado":
        # Devolve se já baixou; se só reservou, cancelar libera a reserva.
        devolver_estoque_pedido(pedido)
        campos["estoque_devolvido"] = bool(pedido.get("estoque_devolvido"))
        pag = dict(pedido.get("pagamento") or {})
        if pedido.get("pagamento_status") != "aprovado":
            pag["status"] = "cancelado"
            campos["pagamento"] = pag
            campos["pagamento_status"] = "cancelado"
        if pedido.get("tipo") == "entrega":
            campos["entrega_status"] = "cancelado"
    atualizado = store.atualizar_pedido(pedido_id, campos)
    return jsonify({"ok": True, "pedido": atualizado})


# --------------------------------------------------------------------------
# API — entregador
# O entregador digita o NÚMERO do pedido (ex.: 12) ou o id. A resposta
# NUNCA traz codigo_confirmacao: quem sabe o código é o cliente, que
# mostra/fala na entrega; o entregador digita para confirmar.
# --------------------------------------------------------------------------
def _pedido_entregador(codigo):
    codigo = str(codigo or "").strip().lstrip("#")
    pedido = store.obter_pedido_por_numero(codigo) if codigo.isdigit() else None
    return pedido or store.obter_pedido(codigo)


def _visao_entregador(pedido):
    return {
        "id": pedido["id"],
        "numero": pedido.get("numero"),
        "status": pedido.get("status"),
        "entrega_status": pedido.get("entrega_status"),
        "tipo": pedido.get("tipo"),
        "cliente": pedido.get("cliente"),
        "telefone": pedido.get("telefone") or "",
        "endereco": pedido.get("endereco") or {},
        "itens": pedido.get("itens", []),
        "total": pedido.get("total"),
        "pagamento": {k: (pedido.get("pagamento") or {}).get(k)
                      for k in ("forma", "modo", "troco_para",
                                "total_cliente")},
        "pagamento_status": pedido.get("pagamento_status"),
        "entregador": pedido.get("entregador") or {},
        "acoes_entregador": pedido.get("acoes_entregador") or [],
        "criado_em": pedido.get("criado_em"),
        "atualizado_em": pedido.get("atualizado_em"),
    }


def _registrar_acao(pedido, acao, entregador):
    agora = datetime.now(timezone.utc).isoformat()
    acoes = list(pedido.get("acoes_entregador") or [])
    acoes.append({"acao": acao, "em": agora,
                  "entregador": (entregador or {}).get("nome") or ""})
    return agora, acoes


@app.route("/api/entregador/pedidos", methods=["GET"])
def api_entregador_lista():
    """Pedidos de entrega aguardando/em andamento (sem código de confirmação)."""
    pedidos = [p for p in store.listar_pedidos()
               if p.get("tipo") == "entrega"
               and p.get("status") not in ("cancelado", "finalizado", "entregue")
               and p.get("entrega_status") in ("aguardando", "aceito", "saiu_para_entrega")]
    return jsonify({"ok": True, "pedidos": [_visao_entregador(p) for p in pedidos]})


@app.route("/api/entregador/pedidos/<codigo>", methods=["GET"])
def api_entregador_buscar(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("tipo") != "entrega":
        return erro("Este pedido não é de entrega (é balcão/retirada).", 400)
    return jsonify({"ok": True, "pedido": _visao_entregador(pedido)})


@app.route("/api/entregador/pedidos/<codigo>/aceitar", methods=["POST"])
def api_entregador_aceitar(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("tipo") != "entrega":
        return erro("Este pedido não é de entrega.", 400)
    if pedido.get("status") == "cancelado" or pedido.get("entrega_status") == "cancelado":
        return erro("Este pedido foi cancelado.", 409)
    if pedido.get("entrega_status") not in ("aguardando", None):
        return erro("Este pedido já está com um entregador.", 409)
    dados = request.get_json(silent=True) or {}
    entregador = dict(pedido.get("entregador") or {})
    entregador["nome"] = (dados.get("nome") or entregador.get("nome") or "").strip()
    if dados.get("entregador_id"):
        cadastro = store.obter_entregador(str(dados["entregador_id"]))
        if not cadastro:
            return erro("Entregador não encontrado. Faça o cadastro de novo "
                        "na tela do entregador.", 404)
        entregador.update({
            "id": cadastro["id"], "nome": cadastro["nome"],
            "foto_url": _foto_url(cadastro),
            "veiculo": cadastro.get("veiculo") or "",
            "placa": cadastro.get("placa") or "",
        })
    agora, acoes = _registrar_acao(pedido, "aceitou", entregador)
    entregador["aceito_em"] = agora
    atualizado = store.atualizar_pedido(pedido["id"], {
        "entrega_status": "aceito", "entregador": entregador,
        "acoes_entregador": acoes})
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})


@app.route("/api/entregador/pedidos/<codigo>/sair", methods=["POST"])
def api_entregador_sair(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("entrega_status") != "aceito":
        return erro("Primeiro pegue/aceite o pedido, depois marque que saiu.", 409)
    entregador = dict(pedido.get("entregador") or {})
    agora, acoes = _registrar_acao(pedido, "saiu_para_entrega", entregador)
    entregador["saiu_em"] = agora
    campos = {"entrega_status": "saiu_para_entrega", "entregador": entregador,
              "acoes_entregador": acoes}
    if pedido.get("status") in ("novo", "preparando"):
        campos["status"] = "pronto"
    atualizado = store.atualizar_pedido(pedido["id"], campos)
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})


@app.route("/api/entregador/pedidos/<codigo>/localizacao", methods=["POST"])
def api_entregador_localizacao(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    if pedido.get("entrega_status") not in ("aceito", "saiu_para_entrega"):
        return erro("Localização só durante a entrega (pedido aceito/a caminho).", 409)
    dados = request.get_json(silent=True) or {}
    try:
        lat = float(dados["lat"]); lng = float(dados["lng"])
    except (KeyError, TypeError, ValueError):
        return erro("Informe lat e lng válidos.")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return erro("Coordenadas fora do intervalo válido.")
    entregador = dict(pedido.get("entregador") or {})
    entregador["localizacao"] = {
        "lat": lat, "lng": lng,
        "precisao": dados.get("precisao"),
        "atualizado_em": datetime.now(timezone.utc).isoformat(),
    }
    atualizado = store.atualizar_pedido(pedido["id"], {"entregador": entregador})
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})


@app.route("/api/entregador/pedidos/<codigo>/confirmar-entrega", methods=["POST"])
def api_entregador_confirmar(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("entrega_status") == "entregue":
        return erro("Esta entrega já foi confirmada.", 409)
    if pedido.get("entrega_status") != "saiu_para_entrega":
        return erro("Marque que saiu para entrega antes de confirmar.", 409)
    dados = request.get_json(silent=True) or {}
    informado = str(dados.get("codigo_confirmacao") or "").strip()
    if not informado or informado != str(pedido.get("codigo_confirmacao") or ""):
        return erro("Código de confirmação incorreto. Peça o código ao cliente "
                    "e digite de novo.", 403)
    entregador = dict(pedido.get("entregador") or {})
    agora, acoes = _registrar_acao(pedido, "entregou", entregador)
    entregador["entregue_em"] = agora
    atualizado = store.atualizar_pedido(pedido["id"], {
        "entrega_status": "entregue", "status": "finalizado",
        "entregador": entregador, "acoes_entregador": acoes})
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})



# --------------------------------------------------------------------------
# API — cadastro do entregador (nome, telefone, veículo/placa e foto)
# --------------------------------------------------------------------------
def _foto_url(entregador):
    if not entregador or not entregador.get("foto_base64"):
        return None
    versao = str(entregador.get("atualizado_em") or "").replace(":", "").replace("-", "")
    return f"/api/entregadores/{entregador['id']}/foto?v={versao}"


def _visao_entregador_cadastro(e):
    """Cadastro sem a foto em base64 (a foto vai pela URL própria)."""
    return {
        "id": e["id"], "nome": e.get("nome") or "",
        "telefone": e.get("telefone") or "",
        "veiculo": e.get("veiculo") or "", "placa": e.get("placa") or "",
        "foto_url": _foto_url(e), "ativo": e.get("ativo", True),
        "criado_em": e.get("criado_em"), "atualizado_em": e.get("atualizado_em"),
    }


def _ler_foto_enviada():
    """Foto vinda como arquivo (multipart) ou base64/data URI (JSON).

    Retorna (base64, tipo) ou (None, None) se não veio foto.
    Levanta ValueError com mensagem amigável se a foto for inválida.
    A tela já redimensiona para ~512px; aqui só validamos tipo/tamanho.
    """
    bruto = None
    arquivo = None
    if request.files:
        arquivo = request.files.get("foto") or request.files.get("imagem")
    if arquivo is not None and arquivo.filename:
        bruto = arquivo.read()
    else:
        dados = request.get_json(silent=True) or {}
        texto = (dados.get("foto_base64") or dados.get("imagem_base64")
                 or dados.get("foto") or dados.get("imagem") or "")
        if texto:
            if "," in texto and texto.strip().startswith("data:"):
                texto = texto.split(",", 1)[1]
            try:
                bruto = base64.b64decode(texto, validate=True)
            except Exception:
                raise ValueError("Foto inválida: envie uma imagem jpg, png ou webp.")
    if not bruto:
        return None, None
    if len(bruto) > 1536 * 1024:
        raise ValueError("Foto muito grande (máx. 1,5 MB). Tire outra ou "
                         "escolha uma imagem menor.")
    if bruto[:3] == b"\xff\xd8\xff":
        tipo = "image/jpeg"
    elif bruto[:8] == b"\x89PNG\r\n\x1a\n":
        tipo = "image/png"
    elif bruto[:4] == b"RIFF" and bruto[8:12] == b"WEBP":
        tipo = "image/webp"
    else:
        raise ValueError("Foto inválida: envie uma imagem jpg, png ou webp.")
    return base64.b64encode(bruto).decode("ascii"), tipo


def _dados_cadastro():
    if request.files or (request.form and request.form.get("nome")):
        return {k: request.form.get(k, "") for k in
                ("nome", "telefone", "veiculo", "placa")}
    dados = request.get_json(silent=True) or {}
    return {k: dados.get(k, "") for k in ("nome", "telefone", "veiculo", "placa")}


@app.route("/api/entregadores", methods=["GET"])
def api_listar_entregadores():
    return jsonify({"ok": True, "entregadores": [
        _visao_entregador_cadastro(e) for e in store.listar_entregadores()]})


@app.route("/api/entregadores", methods=["POST"])
def api_criar_entregador():
    dados = _dados_cadastro()
    if not (dados.get("nome") or "").strip():
        return erro("Informe o nome do entregador.")
    try:
        foto_base64, foto_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    dados["foto_base64"] = foto_base64
    dados["foto_tipo"] = foto_tipo
    criado = store.criar_entregador(dados)
    return jsonify({"ok": True,
                    "entregador": _visao_entregador_cadastro(criado)}), 201


@app.route("/api/entregadores/<entregador_id>", methods=["GET"])
def api_obter_entregador(entregador_id):
    e = store.obter_entregador(entregador_id)
    if not e:
        return erro("Entregador não encontrado.", 404)
    return jsonify({"ok": True, "entregador": _visao_entregador_cadastro(e)})


@app.route("/api/entregadores/<entregador_id>", methods=["PUT", "PATCH"])
def api_editar_entregador(entregador_id):
    if not store.obter_entregador(entregador_id):
        return erro("Entregador não encontrado.", 404)
    dados = {k: v for k, v in _dados_cadastro().items() if str(v).strip()}
    if "nome" in dados and not dados["nome"].strip():
        return erro("Informe o nome do entregador.")
    try:
        foto_base64, foto_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    if foto_base64:
        dados["foto_base64"] = foto_base64
        dados["foto_tipo"] = foto_tipo
    atualizado = store.atualizar_entregador(entregador_id, dados)
    return jsonify({"ok": True,
                    "entregador": _visao_entregador_cadastro(atualizado)})


@app.route("/api/entregadores/<entregador_id>/foto", methods=["GET", "POST", "PUT"])
def api_foto_entregador(entregador_id):
    e = store.obter_entregador(entregador_id)
    if not e:
        return erro("Entregador não encontrado.", 404)
    if request.method in ("POST", "PUT"):
        try:
            foto_base64, foto_tipo = _ler_foto_enviada()
        except ValueError as exc:
            return erro(str(exc))
        if not foto_base64:
            return erro("Envie a foto (arquivo jpg, png ou webp).")
        atualizado = store.atualizar_entregador(
            entregador_id, {"foto_base64": foto_base64, "foto_tipo": foto_tipo})
        return jsonify({"ok": True,
                        "entregador": _visao_entregador_cadastro(atualizado)})
    if not e.get("foto_base64"):
        return erro("Este entregador ainda não tem foto.", 404)
    return Response(base64.b64decode(e["foto_base64"]),
                    mimetype=e.get("foto_tipo") or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


# --------------------------------------------------------------------------
# API — fila de impressão das notinhas (caixa)
# Todo pedido nasce "pendente". O caixa imprime (automático ou pela fila)
# e marca como impresso; a fila fica no servidor, então recarregar o
# caixa ou fechar/abrir não perde nenhuma notinha.
# --------------------------------------------------------------------------
def _impressao(pedido):
    imp = pedido.get("impressao") or {}
    return {"status": imp.get("status") or "pendente",
            "impresso_em": imp.get("impresso_em"),
            "vezes": int(imp.get("vezes") or 0)}


def _fila_impressao():
    pendentes = [p for p in store.listar_pedidos()
                 if _impressao(p)["status"] == "pendente"
                 and p.get("status") != "cancelado"]
    return sorted(pendentes, key=lambda p: p.get("numero") or 0)


@app.route("/api/impressao/fila", methods=["GET"])
def api_fila_impressao():
    fila = _fila_impressao()
    return jsonify({"ok": True, "pendentes": len(fila), "pedidos": fila})


@app.route("/api/pedidos/<pedido_id>/impressao/marcar-impresso",
           methods=["POST"])
def api_marcar_impresso(pedido_id):
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    imp = _impressao(pedido)
    imp["status"] = "impresso"
    imp["impresso_em"] = datetime.now(timezone.utc).isoformat()
    imp["vezes"] += 1
    atualizado = store.atualizar_pedido(pedido_id, {"impressao": imp})
    return jsonify({"ok": True, "pedido": atualizado})


@app.route("/api/pedidos/<pedido_id>/impressao/marcar-pendente",
           methods=["POST"])
def api_marcar_pendente(pedido_id):
    """Devolve a notinha para a fila (ex.: impressora sem papel)."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    imp = _impressao(pedido)
    imp["status"] = "pendente"
    atualizado = store.atualizar_pedido(pedido_id, {"impressao": imp})
    return jsonify({"ok": True, "pedido": atualizado})


def _notinha_texto(p):
    linhas = ["=" * 40, "CARDAPIO DIGITAL", f"PEDIDO #{p.get('numero')}",
              (p.get("criado_em") or "")[:16].replace("T", " "),
              f"Tipo: {p.get('tipo') or ''}"]
    if p.get("cliente"):
        linhas.append(f"Cliente: {p['cliente']}")
    if p.get("telefone"):
        linhas.append(f"Telefone: {p['telefone']}")
    if p.get("mesa"):
        linhas.append(f"Mesa: {p['mesa']}")
    end = p.get("endereco") or {}
    if end:
        linhas.append("Endereco: " + ", ".join(str(x) for x in [
            end.get("rua") or end.get("logradouro"), end.get("numero"),
            end.get("complemento"), end.get("bairro"), end.get("cidade"),
            end.get("uf"), ("CEP " + str(end["cep"])) if end.get("cep") else "",
        ] if x))
    linhas.append("-" * 40)
    for item in p.get("itens", []):
        linhas.append(f"{item.get('quantidade')}x {item.get('nome')}  "
                      f"R$ {float(item.get('subtotal') or 0):.2f}".replace(".", ","))
        for ad in item.get("adicionais") or []:
            linhas.append(f"   + {ad.get('nome')}")
        if item.get("observacao"):
            linhas.append(f"   Obs.: {item['observacao']}")
    linhas.append("-" * 40)
    linhas.append(f"TOTAL: R$ {float(p.get('total') or 0):.2f}".replace(".", ","))
    pag = p.get("pagamento") or {}
    linhas.append(f"Pagamento: {pag.get('forma') or ''}")
    if pag.get("forma") == "mercadopago":
        mp = p.get("pagamento_mp") or {}
        linhas.append(f"Mercado Pago: {p.get('pagamento_status') or 'aguardando'}"
                      + (f" ({mp.get('metodo')}" if mp.get("metodo") else "")
                      + (f", {mp.get('parcelas')}x" if mp.get("parcelas") else "")
                      + (")" if mp.get("metodo") else ""))
    selo = "PAGO" if p.get("pagamento_status") == "aprovado" else \
        "AGUARDANDO PIX" if p.get("pagamento_status") == "aguardando_pix" \
        else "AGUARDANDO PAGAMENTO"
    linhas.append(f"Selo: {selo}")
    if pag.get("total_cliente") and float(pag["total_cliente"]) != float(p.get("total") or 0):
        linhas.append("Cliente pagou (c/ taxa): R$ "
                      f"{float(pag['total_cliente']):.2f}".replace(".", ","))
    if p.get("codigo_pagamento"):
        linhas.append(f"Codigo Pix (anti-calote): {p['codigo_pagamento']}")
    if pag.get("troco_para"):
        linhas.append(f"Troco para: R$ {float(pag['troco_para']):.2f}".replace(".", ","))
    if p.get("codigo_confirmacao"):
        linhas.append(f"Codigo de confirmacao: {p['codigo_confirmacao']}")
    nome_ent = (p.get("entregador") or {}).get("nome")
    if nome_ent:
        linhas.append(f"Entregador: {nome_ent}")
    linhas.append("=" * 40)
    return "\n".join(linhas)


@app.route("/api/impressao/fila/arquivo", methods=["GET"])
def api_arquivo_fila():
    """Baixa todas as notinhas pendentes num .txt para imprimir depois.

    Baixar NÃO marca como impresso: a fila continua até imprimir de verdade.
    """
    fila = _fila_impressao()
    texto = "\n\n\n".join(_notinha_texto(p) for p in fila) or \
        "Nenhuma notinha pendente na fila.\n"
    return Response(texto + "\n", mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             "attachment; filename=notinhas-pendentes.txt"})




# --------------------------------------------------------------------------
# Nota fiscal de entrada (compra) no estoque: XML da NF-e ou PDF do DANFE.
# Fluxo: /ler só lê e devolve pra conferência (nada grava); /confirmar soma
# no estoque, atualiza custo, guarda o registro + arquivo (base64 no Mongo,
# mesmo padrão das fotos de produto — este sistema não usa Cloudinary) e
# devolve quem ficou sem imagem pra pedir a foto (pode pular).
# Mesma chave/arquivo não entra duas vezes sem aviso + confirmação.
# Rotas em /api/dono/... = só dono logado (before_request já protege).
# --------------------------------------------------------------------------
NOTA_MAX_BYTES = 5 * 1024 * 1024
_notas_pendentes = {}          # token -> arquivo lido aguardando conferência
_notas_pendentes_lock = threading.Lock()


def _local(tag):
    return str(tag).rsplit("}", 1)[-1]


def _filho(elem, nome):
    if elem is None:
        return None
    for filho in elem:
        if _local(filho.tag) == nome:
            return filho
    return None


def _texto(elem, nome, padrao=""):
    filho = _filho(elem, nome)
    if filho is None or filho.text is None:
        return padrao
    return filho.text.strip()


def _num_xml(valor):
    try:
        return float(str(valor or "0").replace(",", "."))
    except ValueError:
        return 0.0


def _ler_xml_nfe(bruto):
    """XML da NF-e (com ou sem nfeProc). Levanta ValueError se não for NF-e."""
    try:
        raiz = ET.fromstring(bruto)
    except ET.ParseError:
        raise ValueError("Arquivo XML inválido: não consegui ler esse XML. "
                         "Envie o XML da NF-e que o fornecedor mandou.")
    inf = None
    for elem in raiz.iter():
        if _local(elem.tag) == "infNFe":
            inf = elem
            break
    if inf is None:
        raise ValueError("Esse XML não é de uma NF-e (não achei os dados da "
                         "nota). Envie o XML da nota de compra do fornecedor.")
    chave = re.sub(r"\D", "", inf.get("Id") or "")
    ide, emit = _filho(inf, "ide"), _filho(inf, "emit")
    total_elem = _filho(_filho(inf, "total"), "ICMSTot")
    data = _texto(ide, "dhEmi") or _texto(ide, "dEmi")
    itens = []
    for det in inf:
        if _local(det.tag) != "det":
            continue
        prod = _filho(det, "prod")
        if prod is None:
            continue
        ean = re.sub(r"\D", "", _texto(prod, "cEAN")
                     or _texto(prod, "cEANTrib"))
        if ean.strip("0") == "":
            ean = ""
        qtd = _num_xml(_texto(prod, "qCom"))
        custo = _num_xml(_texto(prod, "vUnCom"))
        total_item = _num_xml(_texto(prod, "vProd"))
        if not custo and qtd:
            custo = round(total_item / qtd, 4)
        itens.append({
            "nome": _texto(prod, "xProd"),
            "codigo": _texto(prod, "cProd")[:40],
            "ean": ean[:14],
            "ncm": re.sub(r"\D", "", _texto(prod, "NCM"))[:8],
            "unidade": _texto(prod, "uCom")[:10],
            "quantidade": qtd,
            "custo": round(custo, 4),
            "total": round(total_item, 2),
        })
    if not itens:
        raise ValueError("A NF-e não tem itens de produto pra dar entrada.")
    return {
        "origem": "xml", "precisa_conferencia": False,
        "fornecedor": _texto(emit, "xNome"),
        "fornecedor_cnpj": re.sub(r"\D", "", _texto(emit, "CNPJ")),
        "chave": chave if len(chave) == 44 else "",
        "numero": _texto(ide, "nNF"),
        "data": data[:10],
        "total": round(_num_xml(_texto(total_elem, "vNF")), 2),
        "itens": itens, "avisos": [],
    }


def _extrair_texto_pdf_stdlib(bruto):
    """Extração simples sem biblioteca: streams FlateDecode + Tj/TJ.

    Serve de reserva se o pypdf não estiver instalado. DANFE com fonte
    subset/ToUnicode pode sair embaralhado — por isso PDF sempre pede
    conferência na tela.
    """
    textos = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", bruto, re.S):
        dados = m.group(1).strip(b"\r\n")
        try:
            dados = zlib.decompress(dados)
        except Exception:
            pass
        for lit in re.finditer(rb"\((?:\\.|[^\\()])*\)\s*(?:Tj|'|\")", dados):
            s = lit.group(0)
            s = s[1:s.rfind(b")")]
            s = (s.replace(b"\\(", b"(").replace(b"\\)", b")")
                  .replace(b"\\\\", b"\\"))
            textos.append(s.decode("cp1252", "ignore"))
        for arr in re.finditer(rb"\[(.*?)\]\s*TJ", dados, re.S):
            partes = re.findall(rb"\((?:\\.|[^\\()])*\)", arr.group(1))
            textos.append("".join(
                p[1:-1].decode("cp1252", "ignore") for p in partes))
        textos.append("\n")
    return "\n".join(textos)


def _extrair_texto_pdf(bruto):
    try:
        from pypdf import PdfReader
        leitor = PdfReader(io.BytesIO(bruto))
        if leitor.is_encrypted:
            try:
                leitor.decrypt("")
            except Exception:
                raise ValueError("Esse PDF está protegido por senha. "
                                 "Envie o DANFE sem senha ou o XML da NF-e.")
        return "\n".join((pagina.extract_text() or "")
                         for pagina in leitor.pages)
    except ImportError:
        return _extrair_texto_pdf_stdlib(bruto)
    except ValueError:
        raise
    except Exception:
        return _extrair_texto_pdf_stdlib(bruto)


def _num_br(valor):
    try:
        return float(str(valor).replace(".", "").replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


_RE_ITEM_DANFE = re.compile(
    r"(?P<antes>.+?)\b(?P<ncm>\d{8})\b\s+\d{3}\s+\d{4}\s+"
    r"(?P<un>[A-Za-z]{1,6})\s+(?P<qtd>[\d.]+,\d+)\s+"
    r"(?P<vu>[\d.]+,\d+)\s+(?P<vt>[\d.]+,\d{2})")
_RE_ITEM_DANFE_CURTO = re.compile(
    r"(?P<antes>.+?)\b(?P<ncm>\d{8})\b\s+"
    r"(?P<un>[A-Za-z]{1,6})\s+(?P<qtd>[\d.]+,\d+)\s+"
    r"(?P<vu>[\d.]+,\d+)\s+(?P<vt>[\d.]+,\d{2})")


def _itens_do_texto_danfe(texto):
    itens, vistos = [], set()
    linhas = [re.sub(r"\s+", " ", linha).strip()
              for linha in texto.splitlines()]
    candidatos = [linha for linha in linhas if linha]
    for candidato in candidatos:
        for regex in (_RE_ITEM_DANFE, _RE_ITEM_DANFE_CURTO):
            for m in regex.finditer(candidato):
                antes = m.group("antes").strip(" -|")[-90:]
                # corta lixo de colunas anteriores (valores/datas) do nome
                antes = re.split(r"\d{2}/\d{2}/\d{4}|\d+,\d{2}\s+", antes)[-1]
                partes = antes.split(None, 1)
                codigo = partes[0] if partes else ""
                nome = partes[1].strip() if len(partes) > 1 else antes
                if len(nome) < 3 or not re.search(r"[A-Za-zÀ-ÿ]", nome):
                    continue
                chave_item = (nome.lower(), m.group("qtd"), m.group("vt"))
                if chave_item in vistos:
                    continue
                vistos.add(chave_item)
                itens.append({
                    "nome": nome[:120], "codigo": codigo[:40], "ean": "",
                    "ncm": m.group("ncm"), "unidade": m.group("un").upper(),
                    "quantidade": _num_br(m.group("qtd")),
                    "custo": round(_num_br(m.group("vu")), 4),
                    "total": round(_num_br(m.group("vt")), 2),
                })
            if itens:
                break
    if not itens:
        # item quebrado em várias linhas: tenta no texto corrido
        corrido = re.sub(r"\s+", " ", texto)
        for regex in (_RE_ITEM_DANFE, _RE_ITEM_DANFE_CURTO):
            for m in regex.finditer(corrido):
                antes = m.group("antes").strip(" -|")[-90:]
                antes = re.split(r"\d{2}/\d{2}/\d{4}|\d+,\d{2}\s+", antes)[-1]
                partes = antes.split(None, 1)
                nome = partes[1].strip() if len(partes) > 1 else antes
                if len(nome) < 3 or not re.search(r"[A-Za-zÀ-ÿ]", nome):
                    continue
                itens.append({
                    "nome": nome[:120],
                    "codigo": (partes[0] if partes else "")[:40], "ean": "",
                    "ncm": m.group("ncm"), "unidade": m.group("un").upper(),
                    "quantidade": _num_br(m.group("qtd")),
                    "custo": round(_num_br(m.group("vu")), 4),
                    "total": round(_num_br(m.group("vt")), 2),
                })
            if itens:
                break
    return itens


def _ler_pdf_danfe(bruto):
    """PDF do DANFE: leitura por texto, sempre precisa conferência."""
    texto = _extrair_texto_pdf(bruto)
    if len(re.sub(r"\s", "", texto)) < 40:
        raise ValueError("Não consegui ler texto nesse PDF (pode ser foto/"
                         "scan do DANFE). Envie o XML da NF-e ou o PDF "
                         "original que o fornecedor mandou.")
    plano = re.sub(r"\s+", " ", texto)
    chave = ""
    m = re.search(r"(?:\d{4}[ ]?){10}\d{4}", plano)
    if m:
        digitos = re.sub(r"\D", "", m.group(0))
        if len(digitos) == 44:
            chave = digitos
    cnpjs = re.findall(r"\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}", plano)
    numero = ""
    m = re.search(r"N[ºo°.]?\s*[:.]?\s*(\d{1,9})\s*(?:S[ÉE]RIE|SERIE)",
                  plano, re.I) or re.search(
        r"NF-?e\s*N[ºo°.]?\s*[:.]?\s*(\d{1,9})", plano, re.I)
    if m:
        numero = m.group(1)
    data = ""
    m = re.search(r"EMISS[ÃA]O[^\d]{0,30}(\d{2}/\d{2}/\d{4})", plano, re.I) \
        or re.search(r"(\d{2}/\d{2}/\d{4})", plano)
    if m:
        dia, mes, ano = m.group(1).split("/")
        data = f"{ano}-{mes}-{dia}"
    total = 0.0
    m = re.search(r"VALOR TOTAL DA NOTA[^\d]{0,40}([\d.]+,\d{2})", plano, re.I)
    if m:
        total = _num_br(m.group(1))
    # fornecedor: linha "de nome" mais provável no topo do DANFE
    fornecedor = ""
    lixo = ("DANFE", "DOCUMENTO AUXILIAR", "NOTA FISCAL", "IDENTIFICA",
             "CHAVE DE ACESSO", "NATUREZA", "PROTOCOLO", "DESTINAT",
             "RECEBEMOS", "EMITENTE")
    for linha in texto.splitlines()[:25]:
        limpa = re.sub(r"\s+", " ", linha).strip()
        if (len(limpa) >= 6 and re.search(r"[A-Za-zÀ-ÿ]{4,}", limpa)
                and not any(p in limpa.upper() for p in lixo)
                and not re.search(r"\d{2}\.\d{3}\.\d{3}/", limpa)
                and limpa.count(" ") >= 1):
            fornecedor = limpa[:80]
            break
    itens = _itens_do_texto_danfe(texto)
    avisos = ["Leitura de PDF (DANFE): confira fornecedor, quantidades e "
              "custos item a item antes de confirmar — o PDF não é tão "
              "confiável quanto o XML."]
    if not itens:
        avisos.append("Não consegui reconhecer os itens nesse PDF. "
                      "Adicione os itens à mão na conferência abaixo ou "
                      "envie o XML da NF-e.")
    if not total and itens:
        total = round(sum(i["total"] for i in itens), 2)
    return {
        "origem": "pdf", "precisa_conferencia": True,
        "fornecedor": fornecedor,
        "fornecedor_cnpj": re.sub(r"\D", "", cnpjs[0]) if cnpjs else "",
        "chave": chave, "numero": numero, "data": data,
        "total": round(total, 2), "itens": itens, "avisos": avisos,
    }


def _nome_norm(nome):
    texto = unicodedata.normalize("NFKD", str(nome or "").lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", texto).strip()


def _sugerir_produto(item, produtos):
    """Casa por EAN, código, nome igual ou nome parecido (só sugestão)."""
    ean = re.sub(r"\D", "", str(item.get("ean") or ""))
    codigo = str(item.get("codigo") or "").strip().lower()
    nome = _nome_norm(item.get("nome"))
    for p in produtos:
        if ean and re.sub(r"\D", "", str(p.get("ean") or "")) == ean:
            return p, "mesmo código de barras (EAN)"
    for p in produtos:
        if codigo and str(p.get("codigo") or "").strip().lower() == codigo:
            return p, "mesmo código do fornecedor"
    for p in produtos:
        if nome and _nome_norm(p.get("nome")) == nome:
            return p, "mesmo nome"
    melhor, nota = None, 0.0
    for p in produtos:
        semelhanca = difflib.SequenceMatcher(
            None, nome, _nome_norm(p.get("nome"))).ratio()
        if semelhanca > nota:
            melhor, nota = p, semelhanca
    if melhor is not None and nota >= 0.72:
        return melhor, f"nome parecido ({int(nota * 100)}%) — confira"
    return None, ""


def _chave_registro_nota(nota, sha256_arquivo):
    chave = re.sub(r"\D", "", str(nota.get("chave") or ""))
    return chave if len(chave) == 44 else f"arquivo:{sha256_arquivo}"


@app.route("/api/dono/nota-entrada/ler", methods=["POST"])
def api_nota_entrada_ler():
    """Lê XML/PDF e devolve pra conferência. Não grava nada no estoque."""
    arquivo = request.files.get("arquivo") or request.files.get("nota")
    if arquivo is None or not arquivo.filename:
        return erro("Envie o arquivo da nota: XML da NF-e ou PDF do DANFE.")
    bruto = arquivo.read()
    if not bruto:
        return erro("O arquivo veio vazio. Envie de novo o XML ou PDF da nota.")
    if len(bruto) > NOTA_MAX_BYTES:
        return erro("Arquivo muito grande (máx. 5 MB). Envie o XML da NF-e "
                    "ou um PDF menor do DANFE.", 413)
    nome_arquivo = os.path.basename(arquivo.filename)[:120]
    try:
        if bruto.lstrip()[:1] == b"<":
            nota, tipo = _ler_xml_nfe(bruto), "xml"
        elif bruto[:4] == b"%PDF":
            nota, tipo = _ler_pdf_danfe(bruto), "pdf"
        else:
            return erro("Arquivo inválido: envie o XML da NF-e ou o PDF "
                        "do DANFE da nota de compra.")
    except ValueError as exc:
        return erro(str(exc))
    sha = hashlib.sha256(bruto).hexdigest()
    token = uuid.uuid4().hex
    agora = time.time()
    with _notas_pendentes_lock:
        for velho in [t for t, v in _notas_pendentes.items()
                      if agora - v["criado_em"] > 1800]:
            _notas_pendentes.pop(velho, None)
        while len(_notas_pendentes) >= 20:
            _notas_pendentes.pop(next(iter(_notas_pendentes)), None)
        _notas_pendentes[token] = {
            "bruto": bruto, "nome": nome_arquivo, "tipo": tipo,
            "sha256": sha, "nota": nota, "criado_em": agora}
    produtos = store.listar_produtos()
    for item in nota["itens"]:
        produto, motivo = _sugerir_produto(item, produtos)
        item["sugestao_produto_id"] = produto["id"] if produto else ""
        item["sugestao_motivo"] = motivo
    ja = store.buscar_nota_entrada(_chave_registro_nota(nota, sha))
    return jsonify({
        "ok": True, "token": token, "nota": nota,
        "ja_importada": bool(ja),
        "ja_importada_em": (ja or {}).get("criado_em") or "",
        "produtos": [{
            "id": p["id"], "nome": p.get("nome") or "",
            "preco": round(parse_valor(p.get("preco")), 2),
            "custo": round(parse_valor(p.get("custo")), 2),
            "quantidade": int(p.get("quantidade") or 0),
            "tem_imagem": bool(p.get("imagem_base64")),
        } for p in produtos],
    })


@app.route("/api/dono/nota-entrada/confirmar", methods=["POST"])
def api_nota_entrada_confirmar():
    """Confirma a conferência: soma estoque, atualiza custo, guarda a nota."""
    dados = request.get_json(silent=True) or {}
    token = str(dados.get("token") or "")
    with _notas_pendentes_lock:
        pendente = _notas_pendentes.get(token)
    if not pendente:
        return erro("Essa leitura expirou ou já foi confirmada. "
                    "Envie o arquivo da nota de novo.", 410)
    nota_lida = pendente["nota"]
    nota = {
        "origem": nota_lida["origem"],
        "fornecedor": str(dados.get("fornecedor")
                          or nota_lida.get("fornecedor") or "").strip()[:80],
        "fornecedor_cnpj": re.sub(r"\D", "", str(
            dados.get("fornecedor_cnpj")
            or nota_lida.get("fornecedor_cnpj") or ""))[:14],
        "chave": re.sub(r"\D", "", str(
            dados.get("chave") or nota_lida.get("chave") or "")),
        "numero": str(dados.get("numero")
                      or nota_lida.get("numero") or "").strip()[:20],
        "data": str(dados.get("data") or nota_lida.get("data") or "")[:10],
        "total": round(parse_valor(dados.get("total")
                                   if dados.get("total") is not None
                                   else nota_lida.get("total")), 2),
    }
    if nota["chave"] and len(nota["chave"]) != 44:
        return erro("A chave da NF-e precisa ter 44 dígitos — confira ou "
                    "apague o campo pra importar sem chave.")
    chave_registro = _chave_registro_nota(nota, pendente["sha256"])
    ja = store.buscar_nota_entrada(chave_registro)
    if ja and not parse_bool(dados.get("confirmar_duplicada"), False):
        return jsonify({
            "ok": False, "duplicada": True,
            "erro": "⚠️ Essa nota já foi importada antes"
                    + (f" (em {str(ja.get('criado_em') or '')[:10]})"
                       if ja.get("criado_em") else "")
                    + ". Importar de novo soma tudo outra vez no estoque.",
        }), 409
    # ---- valida tudo antes de gravar qualquer item ----
    itens = [i for i in (dados.get("itens") or [])
             if parse_bool(i.get("incluir", True), True)]
    if not itens:
        return erro("Nenhum item marcado pra entrar. Marque pelo menos um.")
    if len(itens) > 200:
        return erro("Nota com itens demais (máx. 200 por importação).")
    planejados, nomes_novos = [], set()
    for item in itens:
        nome = str(item.get("nome") or "").strip()
        if not nome:
            return erro("Um item ficou sem nome. Confira a lista.")
        try:
            qtd_bruta = parse_valor(item.get("quantidade"))
            custo = parse_valor(item.get("custo"))
            preco_venda = (parse_valor(item.get("preco_venda"))
                           if str(item.get("preco_venda") or "").strip()
                           else None)
        except (TypeError, ValueError):
            return erro(f"Quantidade/custo/preço inválidos em “{nome}”.")
        quantidade = int(qtd_bruta + 0.5)
        if quantidade < 1:
            return erro(f"Quantidade de “{nome}” precisa ser pelo menos 1 "
                        "unidade (o estoque conta unidades inteiras).")
        if custo < 0 or (preco_venda is not None and preco_venda < 0):
            return erro(f"Custo/preço não pode ser negativo em “{nome}”.")
        produto_id = str(item.get("produto_id") or "").strip()
        produto = store.obter_produto(produto_id) if produto_id else None
        if produto_id and not produto:
            return erro(f"O produto escolhido pra “{nome}” não existe mais. "
                        "Confira o destino do item.", 404)
        if not produto:
            if _nome_norm(nome) in nomes_novos:
                return erro(f"“{nome}” aparece duas vezes como produto novo. "
                            "Junte as quantidades num item só.")
            nomes_novos.add(_nome_norm(nome))
            existente = store.produto_por_nome(nome)
            if existente:
                # reimportação: item criado na 1ª vez já existe e o
                # código/EAN bate -> casa sozinho em vez de travar
                codigo_item = str(item.get("codigo") or "").strip().lower()
                ean_item = re.sub(r"\D", "", str(item.get("ean") or ""))
                if (codigo_item and codigo_item == str(
                        existente.get("codigo") or "").strip().lower()) or \
                        (ean_item and ean_item == re.sub(
                            r"\D", "", str(existente.get("ean") or ""))):
                    produto = existente
                else:
                    return erro(f"Já existe “{existente['nome']}” no estoque. "
                                "Escolha esse produto como destino do item "
                                "em vez de criar novo.", 409)
        planejados.append({
            "produto": produto, "nome": nome[:120],
            "codigo": str(item.get("codigo") or "").strip()[:40],
            "ean": re.sub(r"\D", "", str(item.get("ean") or ""))[:14],
            "ncm": re.sub(r"\D", "", str(item.get("ncm") or ""))[:8],
            "unidade": str(item.get("unidade") or "").strip()[:10],
            "quantidade": quantidade, "custo": round(custo, 2),
            "preco_venda": (round(preco_venda, 2)
                            if preco_venda is not None else None),
            "categoria": str(item.get("categoria") or "Geral").strip()[:40]
                         or "Geral",
        })
    # ---- aplica: soma quantidade, atualiza custo (e preço se informado) ----
    aplicados, sem_imagem = [], []
    for plano in planejados:
        if plano["produto"]:
            atual = store.obter_produto(plano["produto"]["id"]) \
                or plano["produto"]
            campos = {
                "quantidade": int(atual.get("quantidade") or 0)
                              + plano["quantidade"],
                "custo": plano["custo"], "controla_estoque": True,
            }
            if plano["preco_venda"] is not None:
                campos["preco"] = plano["preco_venda"]
            if nota["fornecedor"]:
                campos["fornecedor"] = nota["fornecedor"]
            for campo in ("codigo", "ean", "ncm"):
                if plano[campo]:
                    campos[campo] = plano[campo]
            produto = store.atualizar_produto(atual["id"], campos)
            novo = False
        else:
            preco = plano["preco_venda"] or 0.0
            produto = store.criar_produto({
                "nome": plano["nome"], "categoria": plano["categoria"],
                "descricao": "", "preco": preco, "custo": plano["custo"],
                "quantidade": plano["quantidade"],
                "fornecedor": nota["fornecedor"],
                "codigo": plano["codigo"], "ean": plano["ean"],
                "ncm": plano["ncm"], "controla_estoque": True,
                # sem preço de venda não invento margem: nasce fora do
                # cardápio até o dono informar o preço
                "ativo": preco > 0,
            })
            novo = True
        aplicados.append({
            "produto_id": produto["id"], "nome": produto["nome"],
            "novo": novo, "quantidade_entrada": plano["quantidade"],
            "estoque_agora": int(produto.get("quantidade") or 0),
            "custo": plano["custo"], "unidade": plano["unidade"],
            "codigo": plano["codigo"], "ean": plano["ean"],
            "ncm": plano["ncm"],
        })
        if not produto.get("imagem_base64"):
            sem_imagem.append({"id": produto["id"], "nome": produto["nome"]})
    registro = {
        "id": uuid.uuid4().hex[:12],
        "chave_registro": chave_registro if not ja
                          else f"{chave_registro}:reimportada:{uuid.uuid4().hex[:8]}",
        "chave_nota": nota["chave"], "numero": nota["numero"],
        "fornecedor": nota["fornecedor"],
        "fornecedor_cnpj": nota["fornecedor_cnpj"],
        "data_emissao": nota["data"], "total": nota["total"],
        "origem": nota["origem"], "reimportada": bool(ja),
        "arquivo_nome": pendente["nome"], "arquivo_tipo": pendente["tipo"],
        "arquivo_sha256": pendente["sha256"],
        "arquivo_base64": base64.b64encode(pendente["bruto"]).decode("ascii"),
        "itens": aplicados, "criado_em": agora_iso(),
    }
    store.registrar_nota_entrada(registro)
    with _notas_pendentes_lock:
        _notas_pendentes.pop(token, None)
    total_unidades = sum(a["quantidade_entrada"] for a in aplicados)
    return jsonify({
        "ok": True, "aplicados": aplicados, "sem_imagem": sem_imagem,
        "nota": {k: registro[k] for k in (
            "id", "chave_nota", "numero", "fornecedor", "data_emissao",
            "total", "origem")},
        "mensagem": f"✅ Nota importada: {len(aplicados)} produto(s), "
                    f"{total_unidades} unidades somadas no estoque.",
    })


@app.route("/api/dono/notas-entrada", methods=["GET"])
def api_notas_entrada_listar():
    notas = []
    for nota in store.listar_notas_entrada():
        notas.append({
            "id": nota.get("id") or nota.get("chave_registro"),
            "fornecedor": nota.get("fornecedor") or "",
            "numero": nota.get("numero") or "",
            "chave_nota": nota.get("chave_nota") or "",
            "data_emissao": nota.get("data_emissao") or "",
            "total": nota.get("total") or 0,
            "origem": nota.get("origem") or "",
            "arquivo_nome": nota.get("arquivo_nome") or "",
            "itens": len(nota.get("itens") or []),
            "criado_em": nota.get("criado_em") or "",
        })
    return jsonify({"ok": True, "notas": notas})


@app.route("/api/dono/notas-entrada/<nota_id>/arquivo", methods=["GET"])
def api_nota_entrada_arquivo(nota_id):
    nota = store.obter_nota_entrada(nota_id)
    if not nota or not nota.get("arquivo_base64"):
        return erro("Arquivo dessa nota não encontrado.", 404)
    tipo = "application/pdf" if nota.get("arquivo_tipo") == "pdf" \
        else "application/xml"
    nome = re.sub(r"[^\w.\- ]", "_", nota.get("arquivo_nome") or "nota")
    return Response(base64.b64decode(nota["arquivo_base64"]), mimetype=tipo,
                    headers={"Content-Disposition":
                             f'attachment; filename="{nome}"'})


# --------------------------------------------------------------------------
# Lista de compra pro fornecedor: zerado/abaixo do mínimo, em caixas
# --------------------------------------------------------------------------
def meta_estoque(produto):
    p = normalizar_estoque_produto(produto)
    if p["estoque_meta"] > p["estoque_minimo"]:
        return p["estoque_meta"]
    return p["estoque_minimo"] + p["unidades_por_caixa"]


def _chave_fornecedor(nome):
    texto = unicodedata.normalize("NFKD", str(nome or "").strip().lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", texto)


def item_lista_compra(produto, pedidos):
    p = normalizar_estoque_produto(produto)
    if not p["controla_estoque"]:
        return None
    disponivel = estoque_disponivel(p, pedidos)
    if disponivel is None or disponivel > p["estoque_minimo"]:
        return None
    meta = meta_estoque(p)
    falta = max(1, meta - disponivel)
    caixas = math.ceil(falta / p["unidades_por_caixa"])
    return {
        "produto_id": p["id"], "nome": p["nome"],
        "categoria": p.get("categoria") or "",
        "imagem_url": _imagem_url(p) or "/static/img/capa.jpg",
        "embalagem": p["embalagem"],
        "estoque": p["quantidade"], "estoque_disponivel": disponivel,
        "estoque_minimo": p["estoque_minimo"], "estoque_meta": meta,
        "meta_automatica": not (p["estoque_meta"] > p["estoque_minimo"]),
        "falta_unidades": falta,
        "unidades_por_caixa": p["unidades_por_caixa"],
        "caixas_sugeridas": caixas,
        "unidades_sugeridas": caixas * p["unidades_por_caixa"],
        "situacao": "zerado" if disponivel <= 0 else "baixo",
        "fornecedor": p["fornecedor"],
        "fornecedor_whatsapp": p["fornecedor_whatsapp"],
        "custo": dinheiro(p.get("custo")),
    }


def _link_whatsapp(numero, texto):
    digitos = re.sub(r"\D", "", str(numero or ""))
    if len(digitos) in (10, 11):
        digitos = "55" + digitos
    if len(digitos) not in (12, 13):
        return ""
    return "https://wa.me/" + digitos + "?text=" + urllib.parse.quote(texto)


def texto_lista_compra(grupo):
    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y")
    linhas = [f"🛒 Lista de compra — {nome_loja()} ({hoje})",
              f"Fornecedor: {grupo['fornecedor']}", ""]
    for item in grupo["itens"]:
        linhas.append(
            f"• {item['caixas_sugeridas']} caixa(s) de {item['nome']} "
            f"({item['unidades_por_caixa']} un. por caixa = "
            f"{item['unidades_sugeridas']} un.)")
    linhas += ["", "Pode separar pra mim, por favor? Obrigado!"]
    return "\n".join(linhas)


def gerar_lista_compra(fornecedor_filtro=None):
    pedidos = store.listar_pedidos()
    grupos = {}
    for produto in store.listar_produtos():
        item = item_lista_compra(produto, pedidos)
        if not item:
            continue
        nome_forn = item["fornecedor"] or "Sem fornecedor"
        chave = _chave_fornecedor(nome_forn)
        if fornecedor_filtro and chave != _chave_fornecedor(fornecedor_filtro):
            continue
        grupo = grupos.setdefault(chave, {
            "fornecedor": nome_forn, "chave": chave,
            "whatsapp": "", "itens": []})
        if not grupo["whatsapp"] and item["fornecedor_whatsapp"]:
            grupo["whatsapp"] = item["fornecedor_whatsapp"]
        grupo["itens"].append(item)
    lista_grupos = sorted(grupos.values(), key=lambda g: (
        g["fornecedor"] == "Sem fornecedor", g["fornecedor"].lower()))
    for grupo in lista_grupos:
        grupo["itens"].sort(key=lambda i: (i["categoria"], i["nome"].lower()))
        grupo["total_caixas"] = sum(i["caixas_sugeridas"]
                                    for i in grupo["itens"])
        grupo["total_unidades"] = sum(i["unidades_sugeridas"]
                                      for i in grupo["itens"])
        grupo["texto"] = texto_lista_compra(grupo)
        grupo["whatsapp_link"] = _link_whatsapp(grupo["whatsapp"],
                                                grupo["texto"])
    return {
        "nome_loja": nome_loja(),
        "data": datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y"),
        "grupos": lista_grupos,
        "total_itens": sum(len(g["itens"]) for g in lista_grupos),
        "total_caixas": sum(g["total_caixas"] for g in lista_grupos),
        "fornecedores": sorted({
            (normalizar_estoque_produto(p)["fornecedor"] or "Sem fornecedor")
            for p in store.listar_produtos()
            if normalizar_estoque_produto(p)["controla_estoque"]}),
    }


@app.route("/api/caixa/lista-compra")
@app.route("/api/dono/lista-compra")
def api_lista_compra():
    return jsonify({"ok": True,
                    **gerar_lista_compra(request.args.get("fornecedor"))})


@app.route("/caixa/lista-compra")
@app.route("/dono/lista-compra")
def tela_lista_compra():
    lista = gerar_lista_compra(request.args.get("fornecedor"))
    return render_template("lista_compra.html", lista=lista)


@app.route("/caixa/lista-compra.txt")
@app.route("/dono/lista-compra.txt")
def lista_compra_texto():
    lista = gerar_lista_compra(request.args.get("fornecedor"))
    texto = ("\n\n".join(g["texto"] for g in lista["grupos"])
             if lista["grupos"] else
             f"Lista de compra — {lista['nome_loja']} ({lista['data']})\n\n"
             "Nada pra comprar agora. Estoque acima do mínimo. 🍔")
    return Response(texto + "\n", mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             'attachment; filename="lista-de-compra.txt"'})


@app.route("/caixa/lista-compra.pdf")
@app.route("/dono/lista-compra.pdf")
def lista_compra_pdf():
    lista = gerar_lista_compra(request.args.get("fornecedor"))
    linhas = [f"Lista de compra - {lista['nome_loja']} ({lista['data']})", ""]
    if not lista["grupos"]:
        linhas.append("Nada pra comprar agora. Estoque acima do minimo.")
    for grupo in lista["grupos"]:
        linhas.append(f"Fornecedor: {grupo['fornecedor']}"
                      + (f" - WhatsApp {grupo['whatsapp']}"
                         if grupo["whatsapp"] else ""))
        for item in grupo["itens"]:
            linhas.append(
                f"- {item['caixas_sugeridas']} caixa(s) de {item['nome']} "
                f"({item['unidades_por_caixa']} un. por caixa = "
                f"{item['unidades_sugeridas']} un.) - tem "
                f"{item['estoque_disponivel']}, meta {item['estoque_meta']}")
        linhas.append(f"  Total: {grupo['total_caixas']} caixa(s), "
                      f"{grupo['total_unidades']} unidades")
        linhas.append("")
    return Response(gerar_pdf_texto(linhas), mimetype="application/pdf",
                    headers={"Content-Disposition":
                             'attachment; filename="lista-de-compra.pdf"'})


@app.route("/api/caixa/lista-compra/entrada", methods=["POST"])
@app.route("/api/dono/lista-compra/entrada", methods=["POST"])
def api_lista_compra_entrada():
    """Chegou a compra: entrada em caixas de uma vez, sem duplicar."""
    dados = request.get_json(silent=True) or {}
    chave = str(dados.get("chave_idempotencia") or "").strip()
    if len(chave) < 8:
        return erro("Faltou a chave da entrada. Gere a lista de novo.")
    itens = dados.get("itens") or []
    if not itens:
        return erro("Nenhum item na lista pra dar entrada.")
    planejados = []
    for item in itens:
        produto = store.obter_produto(str(item.get("produto_id") or ""))
        if not produto:
            return erro("Um produto da lista não existe mais. "
                        "Gere a lista de novo.", 404)
        produto = normalizar_estoque_produto(produto)
        try:
            caixas = int(item.get("caixas"))
        except (TypeError, ValueError):
            return erro(f"Caixas inválidas para {produto['nome']}.")
        if caixas < 0 or caixas > 999:
            return erro(f"Caixas inválidas para {produto['nome']}.")
        if caixas:
            planejados.append((produto, caixas))
    if not planejados:
        return erro("Informe pelo menos 1 caixa em algum item.")
    registro = {"criado_em": agora_iso(), "itens": [
        {"produto_id": p["id"], "nome": p["nome"], "caixas": c,
         "unidades": c * p["unidades_por_caixa"]} for p, c in planejados]}
    if not store.registrar_compra_estoque(chave, registro):
        return jsonify({"ok": True, "ja_processado": True,
                        "mensagem": "Essa entrada já tinha sido feita. "
                                    "Não somei de novo.",
                        "lista": gerar_lista_compra()})
    atualizados = []
    for produto, caixas in planejados:
        nova = produto["quantidade"] + caixas * produto["unidades_por_caixa"]
        store.atualizar_produto(produto["id"], {
            "quantidade": nova, "controla_estoque": True})
        atualizados.append({
            "produto_id": produto["id"], "nome": produto["nome"],
            "caixas": caixas,
            "unidades": caixas * produto["unidades_por_caixa"],
            "estoque_agora": nova})
    total_unidades = sum(a["unidades"] for a in atualizados)
    return jsonify({"ok": True, "ja_processado": False,
                    "atualizados": atualizados,
                    "mensagem": f"✅ Entrada feita: {len(atualizados)} "
                                f"produto(s), {total_unidades} unidades "
                                "somadas no estoque.",
                    "lista": gerar_lista_compra()})


# --------------------------------------------------------------------------
# Relatório de vendas pra imprimir (A4 no navegador ou PDF no servidor)
# Só venda PAGA entra no total; canceladas separadas.
# --------------------------------------------------------------------------
def _data_local(iso):
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")) \
            .astimezone(ZoneInfo("America/Sao_Paulo")).date()
    except Exception:
        return None


def _periodo_vendas(args):
    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).date()

    def _parse(valor, padrao):
        try:
            return date.fromisoformat(str(valor))
        except (TypeError, ValueError):
            return padrao
    inicio = _parse(args.get("inicio"), hoje)
    fim = _parse(args.get("fim"), inicio)
    if fim < inicio:
        inicio, fim = fim, inicio
    return inicio, fim


def _forma_venda(pedido):
    pag = pedido.get("pagamento") or {}
    forma = pag.get("forma") or ""
    if forma == "pix":
        return "pix"
    if forma == "dinheiro":
        return "dinheiro"
    if forma in ("cartao", "mercadopago"):
        return "cartao"
    return forma or "outros"


def relatorio_vendas(inicio, fim):
    pagas, canceladas = [], []
    for p in store.listar_pedidos():
        pag = p.get("pagamento") or {}
        confirmado = pag.get("confirmado_em") \
            or p.get("pagamento_confirmado_em")
        data_pago = _data_local(confirmado or p.get("criado_em"))
        if p.get("status") != "cancelado" \
                and p.get("pagamento_status") == "aprovado" \
                and data_pago and inicio <= data_pago <= fim:
            pagas.append(p)
        elif p.get("status") == "cancelado":
            data_canc = _data_local(p.get("atualizado_em")
                                    or p.get("criado_em"))
            if data_canc and inicio <= data_canc <= fim:
                canceladas.append(p)
    pagas.sort(key=lambda p: (p.get("pagamento") or {}).get("confirmado_em")
               or p.get("criado_em") or "")
    canceladas.sort(key=lambda p: p.get("criado_em") or "")

    def soma(lista, forma=None):
        return dinheiro(sum(float(p.get("total") or 0) for p in lista
                            if forma is None or _forma_venda(p) == forma))
    return {
        "inicio": inicio.isoformat(), "fim": fim.isoformat(),
        "nome_loja": nome_loja(),
        "vendas": pagas, "canceladas": canceladas,
        "totais": {
            "pix": soma(pagas, "pix"),
            "cartao": soma(pagas, "cartao"),
            "dinheiro": soma(pagas, "dinheiro"),
            "geral": soma(pagas),
            "taxas_cartao": dinheiro(sum(
                float((p.get("pagamento") or {}).get("taxa_valor") or 0)
                for p in pagas)),
            "quantidade": len(pagas),
            "canceladas": len(canceladas),
            "valor_cancelado": soma(canceladas),
        },
    }


def _linha_venda(p):
    pag = p.get("pagamento") or {}
    forma = {"pix": "Pix", "cartao": "Cartão", "dinheiro": "Dinheiro",
             "mercadopago": "Cartão MP"}.get(pag.get("forma"),
                                             pag.get("forma") or "")
    if pag.get("forma") == "mercadopago":
        forma = "Crédito MP" if pag.get("cartao_tipo") == "credito" \
            else "Débito MP"
        if pag.get("parcelas") and int(pag["parcelas"]) > 1:
            forma += f" {pag['parcelas']}x"
    quando = pag.get("confirmado_em") or p.get("criado_em") or ""
    try:
        quando_txt = datetime.fromisoformat(
            str(quando).replace("Z", "+00:00")).astimezone(
            ZoneInfo("America/Sao_Paulo")).strftime("%d/%m %H:%M")
    except Exception:
        quando_txt = ""
    itens = ", ".join(f"{i['quantidade']}x {i['nome']}"
                      for i in p.get("itens") or [])
    return {"numero": p.get("numero"), "quando": quando_txt,
            "cliente": p.get("cliente") or "",
            "mesa": p.get("mesa") or "", "tipo": p.get("tipo") or "",
            "itens": itens, "forma": forma,
            "recebido": dinheiro(p.get("total")),
            "taxa": dinheiro(pag.get("taxa_valor")),
            "cliente_pagou": dinheiro(pag.get("total_cliente")
                                      or p.get("total")),
            "status": p.get("status")}


@app.route("/api/caixa/vendas")
@app.route("/api/dono/vendas")
def api_vendas():
    inicio, fim = _periodo_vendas(request.args)
    rel = relatorio_vendas(inicio, fim)
    return jsonify({"ok": True, "inicio": rel["inicio"], "fim": rel["fim"],
                    "nome_loja": rel["nome_loja"],
                    "vendas": [_linha_venda(p) for p in rel["vendas"]],
                    "canceladas": [_linha_venda(p)
                                   for p in rel["canceladas"]],
                    "totais": rel["totais"]})


@app.route("/caixa/vendas")
@app.route("/dono/vendas")
def tela_vendas():
    inicio, fim = _periodo_vendas(request.args)
    rel = relatorio_vendas(inicio, fim)
    return render_template(
        "vendas.html", rel=rel,
        vendas=[_linha_venda(p) for p in rel["vendas"]],
        canceladas=[_linha_venda(p) for p in rel["canceladas"]])


def _pdf_texto(texto):
    return (str(texto).encode("latin-1", "replace")
            .decode("latin-1").replace("\\", "\\\\")
            .replace("(", "\\(").replace(")", "\\)"))


def gerar_pdf_texto(linhas):
    """PDF simples A4, sem pacote extra: linhas de texto paginadas."""
    quebradas = []
    for linha in linhas:
        while len(linha) > 105:
            corte = linha.rfind(" ", 0, 105)
            corte = corte if corte > 40 else 105
            quebradas.append(linha[:corte])
            linha = "   " + linha[corte:].strip()
        quebradas.append(linha)
    paginas = [quebradas[i:i + 48]
               for i in range(0, len(quebradas), 48)] or [[]]
    objetos = []

    def obj(corpo):
        objetos.append(corpo if isinstance(corpo, bytes)
                       else corpo.encode("latin-1", "replace"))
        return len(objetos)
    fonte = obj("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    conteudos = []
    for pagina in paginas:
        comandos = ["BT /F1 13 Tf 40 800 Td 15 TL"]
        for i, linha in enumerate(pagina):
            if i:
                comandos.append("T*")
            comandos.append(f"({_pdf_texto(linha)}) Tj")
        comandos.append("ET")
        fluxo = "\n".join(comandos).encode("latin-1", "replace")
        conteudos.append(obj(b"<< /Length " + str(len(fluxo)).encode()
                             + b" >>\nstream\n" + fluxo + b"\nendstream"))
    total_objetos = 2 + len(paginas) * 2 + 1
    id_paginas = total_objetos
    ids = []
    for conteudo in conteudos:
        ids.append(obj(f"<< /Type /Page /Parent {id_paginas} 0 R "
                       f"/MediaBox [0 0 595 842] /Contents {conteudo} 0 R "
                       f"/Resources << /Font << /F1 {fonte} 0 R >> >> >>"))
    obj(f"<< /Type /Pages /Kids [{' '.join(f'{i} 0 R' for i in ids)}] "
        f"/Count {len(ids)} >>")
    catalogo = obj(f"<< /Type /Catalog /Pages {id_paginas} 0 R >>")
    saida = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, corpo in enumerate(objetos, 1):
        offsets.append(len(saida))
        saida += f"{i} 0 obj\n".encode() + corpo + b"\nendobj\n"
    xref = len(saida)
    saida += f"xref\n0 {len(objetos) + 1}\n".encode()
    saida += b"0000000000 65535 f \n"
    for off in offsets:
        saida += f"{off:010d} 00000 n \n".encode()
    saida += (f"trailer\n<< /Size {len(objetos) + 1} /Root {catalogo} 0 R >>"
              f"\nstartxref\n{xref}\n%%EOF").encode()
    return bytes(saida)


def gerar_pdf_vendas(rel):
    def brl(v):
        return "R$ " + f"{float(v):.2f}".replace(".", ",")
    linhas = [f"Vendas - {rel['nome_loja']}",
              f"Periodo: {rel['inicio']} a {rel['fim']}", ""]
    for p in rel["vendas"]:
        l = _linha_venda(p)
        linhas.append(f"#{l['numero']} {l['quando']} {l['cliente']}"
                      f"{' - ' + l['mesa'] if l['mesa'] else ''} - {l['forma']}"
                      f" - recebido {brl(l['recebido'])}"
                      + (f" (taxa {brl(l['taxa'])}, cliente pagou "
                         f"{brl(l['cliente_pagou'])})" if l["taxa"] else "")
                      + f" - {l['status']}")
        linhas.append(f"   {l['itens']}")
    t = rel["totais"]
    linhas += ["", f"Total Pix: {brl(t['pix'])}",
               f"Total cartao (recebido): {brl(t['cartao'])}",
               f"Total dinheiro: {brl(t['dinheiro'])}",
               f"Taxas do cartao pagas pelos clientes: {brl(t['taxas_cartao'])}",
               f"TOTAL RECEBIDO: {brl(t['geral'])} em {t['quantidade']} venda(s)",
               "", f"Canceladas (fora do total): {t['canceladas']} "
                   f"({brl(t['valor_cancelado'])})"]
    for p in rel["canceladas"]:
        l = _linha_venda(p)
        linhas.append(f"#{l['numero']} {l['quando']} {l['cliente']} - "
                      f"{l['forma']} - {brl(l['recebido'])} - cancelado")
    return gerar_pdf_texto(linhas)


@app.route("/caixa/vendas.pdf")
@app.route("/dono/vendas.pdf")
def vendas_pdf():
    inicio, fim = _periodo_vendas(request.args)
    rel = relatorio_vendas(inicio, fim)
    nome = f"vendas-{rel['inicio']}-a-{rel['fim']}.pdf"
    return Response(gerar_pdf_vendas(rel), mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="{nome}"'})



# --------------------------------------------------------------------------
# Integração iFood (discreta: aba iFood no painel do dono, /dono/ifood).
# Credenciais só por ambiente; sem elas o resto funciona normalmente.
# --------------------------------------------------------------------------
try:
    from ifood_integracao import registrar_ifood as _registrar_ifood
    _registrar_ifood(app, store, sessao_dono_valida,
                     push_fn=notificar_push_dono, tema={'fundo':'#0d0d0d','card':'#1e1e1e','borda':'#3a3527','texto':'#f5f1e6'},
                     voltar_url="/caixa", nome_loja="Hamburgueria")
except Exception as _erro_ifood:  # integração nunca derruba o cardápio
    print("Integração iFood não carregou:", _erro_ifood)



# ---------- venda/ativacao: 7 dias gratis + compra + anti-abuso ----------
def _lic_col(nome):
    try:
        store.garantir_conexao()
        return store.db[nome] if store.db is not None else None
    except Exception:
        return None
def _lic_ip():
    return (request.headers.get("X-Forwarded-For","").split(",")[0].strip()
            or request.remote_addr or "")
def _lic_hash(v):
    return hashlib.sha256(str(v or "").strip().lower().encode()).hexdigest()
def _licenca_atual():
    col=_lic_col("licenca")
    return col.find_one({"_id":"licenca"}) if col is not None else None
def _licenca_expirada():
    lic=_licenca_atual()
    return bool(lic and not lic.get("paga") and lic.get("valida_ate") is not None
                and time.time()>float(lic["valida_ate"]))

@app.before_request
def _licenca_bloqueio_caixa():
    if request.path in ("/caixa","/dono","/admin","/estoque") and _licenca_expirada():
        return Response("""<!DOCTYPE html><html lang=pt-BR><head><meta charset=UTF-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Teste encerrado</title></head>
<body style="font-family:system-ui;padding:24px;text-align:center">
<h1>Seu teste grátis de 7 dias acabou</h1>
<p>Para continuar usando o caixa, compre a ativação:</p>
<p><a href="/ativacao" style="font-size:20px;font-weight:800">Comprar ativação →</a></p>
</body></html>""", mimetype="text/html")

@app.route("/api/ativacao/gratis", methods=["POST"])
def api_ativacao_gratis_cardapio():
    dados=request.get_json(force=True,silent=True) or {}
    registro=str(dados.get("registro") or dados.get("whatsapp") or "").strip()
    aparelho=str(dados.get("device_id") or "").strip()
    if not registro:
        return jsonify({"ok":False,"erro":"Informe seu WhatsApp."}),400
    col=_lic_col("testes_gratis"); lic=_lic_col("licenca")
    if col is None or lic is None:
        return jsonify({"ok":False,"erro":"Banco indisponível agora."}),503
    ip=_lic_ip()
    ja=col.find_one({"$or":[{"ip":ip},{"registro_hash":_lic_hash(registro)}]
                     +([{"aparelho":aparelho}] if aparelho else [])})
    if ja:
        return jsonify({"ok":False,"free_acabou":True,
            "erro":"Seu uso grátis acabou. Para continuar, compre a ativação.",
            "comprar":"/ativacao"}),403
    chave="FREE-"+secrets.token_hex(8).upper(); valida_ate=time.time()+7*24*3600
    col.insert_one({"ip":ip,"aparelho":aparelho,"registro_hash":_lic_hash(registro),
                    "chave":chave,"criado_em":time.time(),"valida_ate":valida_ate})
    lic.update_one({"_id":"licenca"},{"$set":{"chave":chave,"tipo":"gratis7d",
        "paga":False,"valida_ate":valida_ate}},upsert=True)
    pac=_lic_col("pacotes")
    if pac is not None:
        pac.update_many({"ativacao_temporaria":True,"valida_ate":{"$lt":time.time()}},
            {"$set":{"status_pacote":"vencido_gratis","ativacao_temporaria":False}})
        pac.insert_one({"chave_ativacao":chave,"ativacao_temporaria":True,
            "tipo_ativacao":"gratis7d","status_pacote":"temporario_gratis",
            "registro":registro,"ip":ip,"aparelho":aparelho,
            "registro_hash":_lic_hash(registro),"criado_em":time.time(),
            "valida_ate":valida_ate})
    return jsonify({"ok":True,"chave":chave,"valida_ate":valida_ate,"dias":7})

@app.route("/api/ativacao/comprar", methods=["POST"])
def api_ativacao_comprar_cardapio():
    token=os.environ.get("ACCESS_TOKEN_LOJA","").strip()
    dados0=request.get_json(force=True,silent=True) or {}
    forma=dados0.get("forma") or "pix"
    preco=float(os.environ.get("PRECO_ATIVACAO_CARTAO" if forma=="cartao" else "PRECO_ATIVACAO","350" if forma=="cartao" else "250") or (350 if forma=="cartao" else 250))
    if not token:
        return jsonify({"ok":False,"erro":"Pagamento ainda não configurado (ACCESS_TOKEN_LOJA)."}),503
    dados=request.get_json(force=True,silent=True) or {}
    chave="ATIV-"+secrets.token_hex(8).upper()
    base=request.host_url.rstrip("/")
    pref={"items":[{"title":"Ativação cardápio digital","quantity":1,
                     "unit_price":preco,"currency_id":"BRL"}],
          "external_reference":chave,
          "back_urls":{"success":base+"/ativacao/sucesso?chave="+chave,
                       "failure":base+"/ativacao","pending":base+"/ativacao"},
          "auto_return":"approved"}
    req=urllib.request.Request("https://api.mercadopago.com/checkout/preferences",
        data=json.dumps(pref).encode(),method="POST",
        headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req,timeout=20) as r:
            resp=json.loads(r.read())
    except Exception as e:
        return jsonify({"ok":False,"erro":"Mercado Pago recusou: "+str(e)[:200]}),502
    col=_lic_col("ativacoes")
    if col is not None:
        col.insert_one({"chave":chave,"status":"pendente","preco":preco,
                        "criado_em":time.time()})
    return jsonify({"ok":True,"chave":chave,"link":resp.get("init_point")})

@app.route("/ativacao/sucesso")
def ativacao_sucesso_cardapio():
    chave=str(request.args.get("chave") or "").strip().upper()
    col=_lic_col("ativacoes"); lic=_lic_col("licenca")
    # confirma no Mercado Pago pelo external_reference antes de liberar
    token=os.environ.get("ACCESS_TOKEN_LOJA","").strip(); aprovado=False
    if token and chave:
        try:
            req=urllib.request.Request(
              "https://api.mercadopago.com/v1/payments/search?external_reference="+chave,
              headers={"Authorization":"Bearer "+token})
            with urllib.request.urlopen(req,timeout=20) as r:
                for pg in json.loads(r.read()).get("results",[]):
                    if pg.get("status")=="approved": aprovado=True
        except Exception:
            pass
    if aprovado and lic is not None:
        lic.update_one({"_id":"licenca"},{"$set":{"chave":chave,"tipo":"paga",
            "paga":True,"valida_ate":None}},upsert=True)
        if col is not None: col.update_one({"chave":chave},{"$set":{"status":"approved"}})
        return Response("<h1>✅ Ativação confirmada!</h1><p>Uso liberado sem prazo. <a href='/caixa'>Abrir o caixa</a></p>",mimetype="text/html")
    return Response("<h1>Pagamento ainda não confirmado</h1><p>Se já pagou, recarregue em instantes. <a href='/ativacao'>Voltar</a></p>",mimetype="text/html")

@app.route("/ativacao")
def ativacao_cardapio():
    return Response("""<!DOCTYPE html><html lang=pt-BR><head><meta charset=UTF-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Comprar ativação — Cardápio Digital</title>
<style>*{box-sizing:border-box}body{margin:0;background:#050208;color:#fff;font-family:system-ui;background-image:radial-gradient(600px 300px at 85% -5%,#7c1d9e55,transparent),radial-gradient(500px 260px at 0% 30%,#1d3a9e44,transparent)}
.wrap{max-width:760px;margin:0 auto;padding:34px 18px 44px}.topo h1{font-size:38px;line-height:1.05;margin:0;text-transform:uppercase}.rosa{color:#ff2ea6}.laranja{color:#ff7a1a}
.topo p{color:#cfc7e8;line-height:1.55}.planos{display:flex;gap:18px;margin-top:22px;overflow-x:auto;scroll-snap-type:x mandatory;padding:20px 4px 22px}
.plano{flex:0 0 86%;scroll-snap-align:center;background:#101014;border-radius:18px;padding:22px;border:1.5px solid}
.pix{border-color:#00e5a0;box-shadow:0 0 22px #00e5a055}.cartao{border-color:#ff7a1a;box-shadow:0 0 22px #ff7a1a55}
.plano h2{margin:0;letter-spacing:2px}.preco{font-size:44px;font-weight:900;margin:12px 0}.pix .preco{color:#00e5a0}.cartao .preco{color:#ff7a1a}
ul{line-height:1.9;color:#e6e1f5;padding-left:20px}button{width:100%;padding:17px;border:0;border-radius:14px;font-size:17px;font-weight:900;cursor:pointer}
.pix button{background:#00e5a0;color:#04150a}.cartao button{background:#ff7a1a;color:#1a0d00}
.gratis{width:100%;background:#22c55e;color:#04150a;margin:18px 0;box-shadow:0 0 18px #22c55e66}
input{width:100%;background:#0a0616;border:1px solid #3a2a5e;color:#fff;border-radius:12px;padding:15px;font-size:16px}
#msg{color:#ffb3b3;line-height:1.5}</style></head><body><div class=wrap>
<div class=topo><h1>Cardápio <span class=rosa>Digital</span><br><span class=laranja>completo</span></h1>
<p>Teste <b>7 dias grátis</b> ou compre a ativação sem prazo, chave na hora.</p></div>
<input id=reg placeholder="Seu WhatsApp">
<button class=gratis id=bf>🎁 Uso grátis 7 dias</button>
<div class=planos>
<div class="plano pix"><h2>⚡ PIX</h2><div class=preco>R$ 250,00</div><ul><li>✔ Ativação sem prazo</li><li>✔ Chave na hora</li><li>✔ Pagamento único</li></ul><button id=bp>COMPRAR AGORA</button></div>
<div class="plano cartao"><h2>💳 CARTÃO</h2><div class=preco>R$ 350,00</div><ul><li>✔ Em até 12x</li><li>✔ Ativação sem prazo</li><li>✔ Chave na hora</li></ul><button id=bc>COMPRAR AGORA</button></div>
</div><p id=msg></p><div id="portfolio" style="display:flex;gap:14px;align-items:center;background:linear-gradient(90deg,#150a24,#0a0616);border:1.5px solid #7c1d9e;border-radius:22px;padding:16px;margin-top:26px;box-shadow:0 0 22px #7c1d9e55">
<img id="ghFoto" src="https://github.com/ferraribilly.png" style="width:72px;height:72px;border-radius:50%;border:3px solid #ff2ea6">
<div style="flex:1;text-align:left">
<div id="ghNome" style="font-weight:900;font-size:18px">William Henrique</div>
<div style="color:#b9a8e8;font-size:14px">@ferraribilly · desenvolvedor do sistema</div>
<div id="ghInfo" style="color:#d8d2ea;font-size:14px;margin-top:4px"></div>
<a href="https://github.com/ferraribilly" target="_blank" style="color:#22c55e;font-weight:800;font-size:14px">Ver portfólio no GitHub →</a>
</div></div>
</div><script>
let dev=localStorage.getItem("aparelho_id");if(!dev){dev=Math.random().toString(36).slice(2)+Date.now();localStorage.setItem("aparelho_id",dev)}
const msg=document.getElementById("msg");
document.getElementById("bf").onclick=async()=>{const r=await(await fetch("/api/ativacao/gratis",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({registro:document.getElementById("reg").value,device_id:dev})})).json();
msg.textContent=r.ok?("Teste ativado por 7 dias! Chave: "+r.chave):(r.erro||"Erro.")};
async function comprar(forma){const r=await(await fetch("/api/ativacao/comprar",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({forma:forma})})).json();
if(r.ok&&r.link)location.href=r.link;else msg.textContent=r.erro||"Erro."}
document.getElementById("bp").onclick=()=>comprar("pix");
document.getElementById("bc").onclick=()=>comprar("cartao");
fetch("https://api.github.com/users/ferraribilly").then(r=>r.json()).then(u=>{
if(u.avatar_url)document.getElementById("ghFoto").src=u.avatar_url;
if(u.name)document.getElementById("ghNome").textContent=u.name;
document.getElementById("ghInfo").textContent=(u.public_repos||0)+" projetos públicos"+(u.location?" · "+u.location:"")+(u.bio?" · "+u.bio:"");
}).catch(()=>{});
</script></body></html>""",mimetype="text/html")

if __name__ == "__main__":
    porta = int(os.environ.get("PORT", "5000"))
    print(f"Cardápio Digital rodando: cardápio em http://127.0.0.1:{porta}/cardapio "
          f"| caixa em http://127.0.0.1:{porta}/caixa "
          f"| entregador em http://127.0.0.1:{porta}/entregador (modo: {store.modo})")
    if store.modo == "demonstracao":
        print("AVISO: MODO DEMONSTRAÇÃO em memória — configure MONGO_URI no .env "
              "para usar o MongoDB de verdade.")
    app.run(host="0.0.0.0", port=porta, debug=False)
