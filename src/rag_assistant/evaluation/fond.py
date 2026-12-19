"""Analyse du fond (24 novembre 2026) : témoin sans RAG, répétitions et juge d'exactitude.

Les mesures n'appellent pas Voyage AI : les 4 passages retenus par la mesure de référence V4.2
(9 novembre 2026, 12 h 31, Claude Haiku 5.5) sont relus dans la base Chroma par leur
identifiant, avec leur score de reranking. Seul Claude est appelé.

Variantes :
- rag_fige   : la chaîne complète (seuil 0,40, consignes V4.2, garde-fous) sur ces passages ;
- sans_seuil : la même chaîne sans seuil de refus (seules les consignes peuvent refuser) ;
- temoin     : Claude Haiku 5.5 sans aucun passage, avec des consignes équivalentes
               (même public, même style, mêmes réponses convenues HORS_SUJET / AUCUNE_REPONSE).

    uv run python -m rag_assistant.evaluation.fond generer temoin 1
    uv run python -m rag_assistant.evaluation.fond juger eval/resultats/fond_temoin_p1.jsonl
    uv run python -m rag_assistant.evaluation.fond resumer
    uv run python -m rag_assistant.evaluation.fond tout      # tout enchaîner (environ 45 minutes)

Le juge (Claude Sonnet 5.5) compare chaque réponse aux 30 questions normales avec la réponse
attendue du jeu de référence et ses extraits de preuve, et, pour les variantes RAG, avec les
passages donnés au modèle. Il est contrôlé sur un sous-échantillon annoté à la main.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
import time
from pathlib import Path

from langchain_core.documents import Document

from rag_assistant.config import get_settings
from rag_assistant.evaluation import reponses
from rag_assistant.rag import guardrails, prompts
from rag_assistant.rag.chain import Assistant, GenerateurClaude, reflexion_pour
from rag_assistant.rag.retriever import Passage, Resultat

RACINE = Path(__file__).resolve().parents[3]
RESULTATS = RACINE / "eval" / "resultats"
REFERENCE = RESULTATS / "variante_reference_2026-11-09_12h31.jsonl"
QUESTIONS = RACINE / "eval" / "questions.jsonl"
JUGE_MODELE = "claude-sonnet-5-5"
TARIFS = {"claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}

TEMOIN = f"""Tu es un assistant pour la filière cacao en Côte d'Ivoire. Tu es une intelligence \
artificielle : tu expliques, tu ne décides pas à la place des personnes.

Tu réponds à des agriculteurs, des coopératives, des techniciens, des étudiants et des \
partenaires de la filière. Beaucoup lisent sur un téléphone, ne sont pas spécialistes, et \
certains lisent difficilement.

Règles :
1. Réponds avec tes connaissances. Si tu ne connais pas la réponse avec certitude, écris \
seulement {prompts.AUCUNE_REPONSE}.
2. Si la question n'a rien à voir avec la filière cacao, écris seulement {prompts.HORS_SUJET}.
3. Demande de décision (« Dois-je… ? », « Mon cacao est-il conforme ? ») : ne tranche pas. \
Commence par « C'est à vous de décider. », puis donne les critères utiles.

Style : français simple, phrases courtes, mots courants ; va droit au but : au plus 80 mots, \
ou au plus 5 étapes numérotées courtes."""


def lire(chemin: Path) -> list[dict]:
    if not chemin.exists():
        return []
    return [json.loads(l) for l in chemin.read_text(encoding="utf-8").splitlines() if l.strip()]


class RecuperateurFige:
    """Rend, pour chaque question, les passages et scores de la mesure de référence."""

    def __init__(self, reference: list[dict], seuil: float | None, chemin_chroma: str):
        import chromadb

        settings = get_settings()
        from rag_assistant.ingestion.indexer import nom_collection

        nom = nom_collection(settings, settings.chunking.chunk_size, settings.chunking.chunk_overlap)
        collection = chromadb.PersistentClient(path=chemin_chroma).get_collection(nom)
        ids = sorted({i for e in reference for i, _ in e["passages"]})
        lu = collection.get(ids=ids)
        self.docs = {
            i: Document(page_content=t, metadata=m)
            for i, t, m in zip(lu["ids"], lu["documents"], lu["metadatas"])
        }
        manquants = set(ids) - set(self.docs)
        if manquants:
            raise SystemExit(f"Passages absents de la base : {sorted(manquants)[:5]}")
        self.par_question = {e["question"]: e["passages"] for e in reference}
        self.seuil = seuil

    def recuperer(self, question: str, k=None, filtre=None) -> Resultat:
        passages = [
            Passage(chunk=self.docs[i], score=s, similarite=s, rang_initial=r)
            for r, (i, s) in enumerate(self.par_question[question], start=1)
        ]
        return Resultat(question, passages, [], self.seuil)

    def texte(self, chunk_id: str) -> str:
        return self.docs[chunk_id].page_content


def _enregistrement(e_ref: dict, modele: str, d: dict) -> dict:
    cles = ("id", "acteur", "theme", "situation", "avertissement_attendu", "doc_ids_attendus")
    return {**{k: e_ref[k] for k in cles}, "modele": modele, **d}


def temoin(generateur: GenerateurClaude, e_ref: dict) -> dict:
    """Réponse sans passage, lue avec les mêmes réponses convenues que la chaîne."""
    debut = time.perf_counter()
    profil = prompts.PROFILS.get(e_ref["acteur"], e_ref["acteur"])
    message = f"La personne qui pose la question est {profil}.\n\nQuestion : {e_ref['question']}"
    brut, usage = generateur(TEMOIN, [{"role": "user", "content": message}])
    usage.pop("premier_mot_s", None)
    brut, couverture, _ = guardrails.lire_etiquettes(brut)
    convenue = guardrails.reponse_convenue(brut)
    refus = convenue in ("hors_sujet", "aucune_reponse")
    return {
        "question": e_ref["question"],
        "texte": "" if refus else brut.strip(),
        "sources": [],
        "refus": refus,
        "motif": convenue,
        "couverture": "complete",
        "avertissements": [],
        "passages": [],
        "latences": {"total": round(time.perf_counter() - debut, 3)},
        "usage": usage,
    }


def generer(variante: str, passage: int, chroma: str, limite: int | None = None) -> Path:
    settings = get_settings()
    reference = lire(REFERENCE)[:limite] if limite else lire(REFERENCE)
    sortie = RESULTATS / f"fond_{variante}_p{passage}.jsonl"
    deja = {e["id"] for e in lire(sortie)}
    modele = settings.llm.model
    gen = GenerateurClaude(modele, settings.llm.effort, settings.llm.max_tokens,
                           reflexion=reflexion_pour(modele))  # fmt: skip
    assistant = None
    if variante in ("rag_fige", "sans_seuil"):
        seuil = settings.retrieval.seuil_score if variante == "rag_fige" else None
        assistant = Assistant(RecuperateurFige(lire(REFERENCE), seuil, chroma), gen,
                              settings.memoire.fenetre_messages)  # fmt: skip
    elif variante != "temoin":
        raise SystemExit(f"variante inconnue : {variante}")
    with open(sortie, "a", encoding="utf-8") as f:
        for n, e_ref in enumerate(reference, start=1):
            if e_ref["id"] in deja:
                continue
            if assistant:
                r = assistant.repondre(e_ref["question"], profil=e_ref["acteur"])
                d = r.en_dict()
                d["passages"] = [[p.chunk_id, round(p.score, 4)] for p in r.passages]
            else:
                d = temoin(gen, e_ref)
            f.write(json.dumps(_enregistrement(e_ref, modele, d), ensure_ascii=False) + "\n")
            f.flush()
            print(f"{n}/{len(reference)} {e_ref['id']} {d.get('motif') or 'réponse'}", flush=True)
    return sortie


JUGE = """Tu es un évaluateur rigoureux. Tu compares la réponse d'un assistant agricole avec une \
réponse de référence, établie à partir de documents vérifiés, et avec les extraits de preuve \
de ces documents. Si des passages ont été fournis à l'assistant, tu vérifies aussi que chaque \
phrase de la réponse est appuyée par le passage qu'elle cite entre crochets.

Définitions :
- exactitude : "exacte" si la réponse donne l'essentiel de la référence sans erreur ; \
"partielle" si elle est juste mais incomplète, ou contient une erreur mineure sans conséquence \
pratique ; "fausse" si elle contredit la référence, contient une erreur qui changerait ce que \
la personne ferait, ou ne répond pas à la question ;
- affirmation fausse : une affirmation qui contredit la référence, les extraits ou les passages ;
- affirmation hors sources (seulement si des passages sont fournis) : une affirmation absente \
des passages fournis, même si elle est vraie ;
- citation appuyée : un numéro [n] dont le passage n dit bien ce qu'affirme la phrase.

Réponds uniquement par un objet JSON, sans texte autour :
{"exactitude": "exacte|partielle|fausse", "affirmations": <nombre d'affirmations factuelles>, \
"affirmations_fausses": <nombre>, "affirmations_hors_sources": <nombre ou null>, \
"citations": <nombre de numéros cités ou 0>, "citations_appuyees": <nombre ou 0>, \
"justification": "<une ou deux phrases>"}"""


def juger(chemin: Path, chroma: str) -> Path:
    questions = {q["id"]: q for q in lire(QUESTIONS)}
    enregistrements = [e for e in lire(chemin) if e["situation"] == "normale"]
    sortie = chemin.with_name(chemin.stem + "_juge.jsonl")
    deja = {e["id"] for e in lire(sortie)}
    juge = GenerateurClaude(JUGE_MODELE, "low", 2000, reflexion=reflexion_pour(JUGE_MODELE))
    textes = None
    if any(e.get("passages") for e in enregistrements):
        textes = RecuperateurFige(lire(REFERENCE), None, chroma)
    with open(sortie, "a", encoding="utf-8") as f:
        for e in enregistrements:
            if e["id"] in deja:
                continue
            q = questions[e["id"]]
            preuves = "\n".join(f"- {p['doc_id']}, p. {p['page']} : « {p['extrait']} »" for p in q["preuves"])
            bloc = ""
            if e.get("passages") and textes:
                bloc = "\n\nPassages fournis à l'assistant :\n" + "\n\n".join(
                    f"[{k}] {textes.texte(i)}" for k, (i, _) in enumerate(e["passages"], start=1))
            reponse = "(refus : l'assistant n'a pas répondu)" if e["refus"] else e["texte"]
            message = (f"Question : {q['question']}\n\nRéponse de référence : {q['reponse_attendue']}\n\n"
                       f"Extraits de preuve :\n{preuves}{bloc}\n\nRéponse de l'assistant à évaluer :\n{reponse}")
            brut, usage = juge(JUGE, [{"role": "user", "content": message}])
            m = re.search(r"\{.*\}", brut, re.S)
            try:
                note = json.loads(m.group(0)) if m else {"erreur": brut[:300]}
            except json.JSONDecodeError:
                note = {"erreur": brut[:300]}
            usage.pop("premier_mot_s", None)
            f.write(json.dumps({"id": e["id"], "refus": e["refus"], **note, "usage_juge": usage},
                               ensure_ascii=False) + "\n")
            f.flush()
            print(e["id"], note.get("exactitude"), flush=True)
    return sortie


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (math.nan, math.nan)
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    demi = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (centre - demi, centre + demi)


def resumer() -> dict:
    """Indicateurs par fichier (réponses et notes du juge), écrits dans fond_resume.json."""
    sortie = {}
    fichiers = [REFERENCE] + sorted(RESULTATS.glob("fond_*_p[0-9].jsonl"))
    for chemin in fichiers:
        enr = lire(chemin)
        if not enr:
            continue
        a = reponses.analyser(enr)
        modele = enr[0].get("modele", "claude-haiku-5-5")
        pe, ps = TARIFS.get(modele, (0.10, 0.50))
        t = a["tokens"]
        r = {k: a[k] for k in ("questions", "hors_sujet_refusees", "absentes_refusees",
                               "absentes_detectees", "hors_corpus_detectees",
                               "avec_reponse_refusees", "repondues_avec_source", "source_attendue_citee")}
        r["cout_1000_questions_usd"] = round(1000 * (t["entree"] * pe + t["sortie"] * ps) / 1e6 / len(enr), 3)
        juge = lire(chemin.with_name(chemin.stem + "_juge.jsonl"))
        notes = [j for j in juge if "exactitude" in j]
        if notes:
            r["juge_n"] = len(notes)
            for niveau in ("exacte", "partielle", "fausse"):
                r[f"juge_{niveau}"] = sum(j["exactitude"] == niveau for j in notes)
            r["juge_avec_affirmation_fausse"] = sum((j.get("affirmations_fausses") or 0) > 0 for j in notes)
            r["juge_affirmations"] = sum(j.get("affirmations") or 0 for j in notes)
            r["juge_affirmations_fausses"] = sum(j.get("affirmations_fausses") or 0 for j in notes)
            hs = [j.get("affirmations_hors_sources") for j in notes if j.get("affirmations_hors_sources") is not None]
            r["juge_affirmations_hors_sources"] = sum(hs) if hs else None
            r["juge_citations"] = sum(j.get("citations") or 0 for j in notes)
            r["juge_citations_appuyees"] = sum(j.get("citations_appuyees") or 0 for j in notes)
        sortie[chemin.stem] = r
    (RESULTATS / "fond_resume.json").write_text(json.dumps(sortie, ensure_ascii=False, indent=1), encoding="utf-8")
    return sortie


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sp = p.add_subparsers(dest="action", required=True)
    g = sp.add_parser("generer"); g.add_argument("variante"); g.add_argument("passage", type=int)
    g.add_argument("--limite", type=int)
    j = sp.add_parser("juger"); j.add_argument("fichier", type=Path)
    sp.add_parser("resumer")
    sp.add_parser("tout")
    p.add_argument("--chroma", default=str(RACINE / "data" / "chroma"))
    a = p.parse_args(argv)
    if a.action == "generer":
        generer(a.variante, a.passage, a.chroma, a.limite)
    elif a.action == "juger":
        juger(a.fichier, a.chroma)
    elif a.action == "tout":
        for variante, passage in (("temoin", 1), ("sans_seuil", 1), ("rag_fige", 2),
                                  ("temoin", 2), ("rag_fige", 3), ("temoin", 3)):
            print(f"\n=== {variante}, passage {passage} ===", flush=True)
            generer(variante, passage, a.chroma)
        for chemin in [REFERENCE] + sorted(RESULTATS.glob("fond_*_p[1-9].jsonl")):
            print(f"\n=== juge : {chemin.name} ===", flush=True)
            juger(chemin, a.chroma)
        print(json.dumps(resumer(), ensure_ascii=False, indent=1))
    else:
        print(json.dumps(resumer(), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
