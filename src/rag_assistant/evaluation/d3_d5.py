"""Décisions D3 (modèle de vectorisation) et D5 (découpage) mesurées par la recherche.

Ajouté le 24 novembre 2026, après l'analyse du fond du mémoire : D3 et D5 avaient été
départagées sans mesure de la recherche. Ce module indexe le corpus avec un autre réglage,
dans une collection Chroma séparée (la collection de l'application n'est pas touchée), puis
mesure le rappel@4 et le MRR sur les 269 questions avec réponse, avec rerank-2.5.

    uv run python -m rag_assistant.evaluation.d3_d5 decoupage    # 500/50 et 1000/150
    uv run python -m rag_assistant.evaluation.d3_d5 embeddings   # voyage-4-lite, 2000/200

Coût : environ 1 million de tokens de vectorisation par indexation et 2 millions de tokens de
reranking par mesure (tarifs Voyage AI : quelques centimes de dollar au total).
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import replace

from rag_assistant import config

MODULES = ("rag_assistant.config", "rag_assistant.ingestion.pipeline",
           "rag_assistant.ingestion.indexer", "rag_assistant.rag.retriever",
           "rag_assistant.evaluation.recherche")  # fmt: skip


def avec_modele(modele: str) -> None:
    """Toutes les fonctions get_settings() rendent les réglages avec ce modèle de vectorisation."""
    base = config.get_settings()
    nouveaux = replace(base, embeddings=replace(base.embeddings, model=modele))
    for nom in MODULES:
        module = importlib.import_module(nom)
        if hasattr(module, "get_settings"):
            module.get_settings = lambda: nouveaux


def mesurer(taille: int, chevauchement: int) -> None:
    from rag_assistant.evaluation import recherche
    from rag_assistant.ingestion import pipeline

    reglage = ["--taille", str(taille), "--chevauchement", str(chevauchement)]
    print(f"\n=== Indexation {taille}/{chevauchement} ===", flush=True)
    pipeline.main(reglage)
    print(f"\n=== Mesure de la recherche {taille}/{chevauchement} ===", flush=True)
    recherche.main(reglage + ["--rerankers", "rerank-2.5"])


def main(argv: list[str] | None = None) -> int:
    quoi = (argv or sys.argv[1:] or ["aide"])[0]
    if quoi == "decoupage":
        for taille, chevauchement in ((1000, 150), (500, 50)):
            mesurer(taille, chevauchement)
    elif quoi == "embeddings":
        avec_modele("voyage-4-lite")
        mesurer(2000, 200)
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
