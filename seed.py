"""
Popula o estoque inicial com os lanches e bebidas do Cardápio Hamburgueria.

Uso:  python seed.py            (quantidade inicial padrão: 20 por item)
      python seed.py 50         (quantidade inicial: 50 por item)

Não apaga nem sobrescreve nada: só insere os itens que ainda não existem
(comparando pelo nome). Rode de novo sem medo. Produtos já existentes no
banco ganham custo/descrição/imagem/ativo com valores padrão (custo 0)
sem quebrar nada — é só editar na tela de estoque.
Com MONGO_URI no .env grava no MongoDB; sem ele, roda em memória e avisa
(serve só para conferir a lista — nada fica salvo).
"""
import sys

from app import store

# (nome, categoria, preço) — mesmos itens e preços do cardápio
ITENS = [
    ("Hambúrguer Clássico", "Tradicionais", 24.90),
    ("X-Bacon", "Tradicionais", 27.90),
    ("X-Duplo", "Tradicionais", 32.90),
    ("X-Tudo", "Tradicionais", 36.90),
    ("Cheddar Bacon", "Especiais", 29.90),
    ("Barbecue", "Especiais", 31.90),
    ("Mexicano", "Especiais", 32.90),
    ("Costela", "Especiais", 34.90),
    ("Frango Supremo", "Artesanais", 26.90),
    ("Vegetariano", "Artesanais", 24.90),
    ("Monster Burger", "Monstruosos", 42.90),
    ("Monster Bacon", "Monstruosos", 46.90),
    ("Refrigerante Lata", "Bebidas", 6.00),
    ("Refrigerante 600ml", "Bebidas", 9.00),
    ("Refrigerante 2 Litros", "Bebidas", 14.00),
    ("Suco Natural", "Bebidas", 12.00),
    ("Água Mineral", "Bebidas", 4.00),
    ("Água com Gás", "Bebidas", 5.00),
    ("Chá Gelado", "Bebidas", 8.00),
    ("Milkshake", "Bebidas", 18.00),
]


def main():
    quantidade = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    if store.modo == "demonstracao":
        print("AVISO: sem MongoDB (MONGO_URI) — rodando em memória, nada será salvo.")
        print("Configure o .env e rode de novo para gravar de verdade.\n")
    criados = pulados = 0
    for nome, categoria, preco in ITENS:
        if store.produto_por_nome(nome):
            pulados += 1
            continue
        # Embalagem/fornecedor de exemplo (editáveis no estoque): bebida
        # vem em caixa/fardo; lanche, unidade avulsa.
        if "2 Litros" in nome:
            por_caixa, embalagem = 6, "Garrafa 2 L — fardo com 6"
        elif categoria == "Bebidas":
            por_caixa, embalagem = 12, "Lata — caixa com 12"
        else:
            por_caixa, embalagem = 1, "Unidade avulsa (sem caixa)"
        store.criar_produto({
            "nome": nome, "categoria": categoria, "preco": preco,
            # custo nasce zerado/editável: informe o custo de compra na
            # tela de estoque para o cálculo de lucro funcionar.
            "custo": 0, "descricao": "", "ativo": True,
            "quantidade": quantidade, "estoque_minimo": 5,
            "estoque_meta": 0, "unidades_por_caixa": por_caixa,
            "embalagem": embalagem,
            "fornecedor": ("Distribuidora de bebidas"
                           if categoria == "Bebidas" else ""),
            "controla_estoque": True,
        })
        criados += 1
        print(f"  + {nome} ({categoria}) R$ {preco:.2f} — estoque {quantidade}")
    print(f"\nPronto: {criados} produto(s) criado(s), {pulados} já existia(m). "
          f"Modo: {store.modo}.")


if __name__ == "__main__":
    main()
