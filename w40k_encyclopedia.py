"""Diagnóstico semântico dos links ``{g|Encyclopedia:...}``.

Ferramenta SOMENTE DE DIAGNÓSTICO (não bloqueia release, não grava
project.json nem masters). Lê o input EN, o glossário e as duas trilhas
(Preservada e Completa) e aponta, com UUID + contexto:

  - ``link_trocado``: o texto exibido pertence ao rótulo/abreviação canônica
    de OUTRA chave acompanhada (característica <-> carreira / bônus / teste
    de resistência). Ex.: CareerOverseerGlossary exibindo ``TGH`` e
    WarhammerToughness exibindo ``Supervisor``; ``CareerOverseerGlossary``
    exibindo ``FEL``.
  - ``abreviatura_incorreta``: abreviação em caixa alta que não é a canônica
    da chave (ex.: ``PB`` em WarhammerBallisticSkill, ``FOR`` em
    WarhammerStrength, ``HA``/``PH`` em WarhammerWeaponSkill).
  - ``variante``: forma próxima da canônica (plural irregular já aceito,
    preposição, sinônimo parcial, forma truncada). Ex.: ``Perícia Balística``
    para Habilidade Balística, ``Vontade`` para Força de Vontade,
    ``Tático Mestre`` para Mestre Tático.
  - ``glossary_mismatch``: texto exibido diverge do termo canônico do
    glossário sem ser variante próxima (ex.: ``Carisma`` para Fellowship,
    ``Resiliência`` para Toughness, termo EN na trilha Completa).

Para evitar falsos positivos:
  - só avalia chaves conhecidas de características, perícias, carreiras e mecânicas;
  - links narrativos (ex.: EN ``{g|Encyclopedia:WarhammerFellowship}fellowship``
    em minúscula, usado como substantivo comum) não são cobrados quando o
    texto PT é apenas uma tradução narrativa;
  - aceita plurais e as siglas originais da ficha do jogo;
  - nomes EN de carreiras são aceitos na trilha Preservada (preservação por
    projeto) e cobrados na Completa;
  - ``ResistanceTest`` aceita o display curto ``resistência`` (usado em
    "teste de {g|...}resistência{/g}") sem confundir com Toughness.

Uso headless:
  py -3 w40k_encyclopedia.py --project D:\\Translator40k\\RogueTrader
  py -3 w40k_encyclopedia.py --project D:\\Translator40k\\DarkHeresy --json
  py -3 w40k_encyclopedia.py --project ... --track preserved --limit 20
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import w40k_project as wp

GROUP_NAMES_PT = {
    "stat": "Características", "career": "Arquétipos",
    "skill": "Perícias", "mechanic": "Mecânicas",
}

REASONS = (
    "link_trocado",
    "abreviatura_incorreta",
    "variante",
    "glossary_mismatch",
)
REASON_NAMES_PT = {
    "link_trocado": "Link trocado",
    "abreviatura_incorreta": "Abreviatura incorreta",
    "variante": "Variante",
    "glossary_mismatch": "Divergência do glossário",
}

# Siglas da ficha original, sem traduções alternativas.
STAT_DEFS: Dict[str, Dict[str, Any]] = {
    "WarhammerWeaponSkill": {
        "term": "Weapon Skill", "pt": "Habilidade com Armas",
        "abbr": ("WS",),
    },
    "WarhammerBallisticSkill": {
        "term": "Ballistic Skill", "pt": "Habilidade Balística",
        "abbr": ("BS",),
    },
    "WarhammerStrength": {
        "term": "Strength", "pt": "Força", "abbr": ("STR",),
    },
    "WarhammerToughness": {
        "term": "Toughness", "pt": "Resistência", "abbr": ("TGH",),
    },
    "WarhammerAgility": {
        "term": "Agility", "pt": "Agilidade", "abbr": ("AGI",),
    },
    "WarhammerIntelligence": {
        "term": "Intelligence", "pt": "Inteligência", "abbr": ("INT",),
    },
    "WarhammerPerception": {
        "term": "Perception", "pt": "Percepção", "abbr": ("PER",),
    },
    "WarhammerWillpower": {
        "term": "Willpower", "pt": "Força de Vontade",
        "abbr": ("WP",),
        # variante consagrada nos masters: entra no índice de troca para que
        # um link de Bonus/ResistanceTest exibindo "Vontade" seja detectado.
        "aliases": ("Vontade",),
    },
    "WarhammerFellowship": {
        "term": "Fellowship", "pt": "Aptidão Social", "abbr": ("FEL",),
    },
}

CAREER_DEFS: Dict[str, Dict[str, Any]] = {
    "CareerAdeptGlossary": {"term": "Operative", "pt": "Operativo"},
    "CareerAssassinGlossary": {"term": "Assassin", "pt": "Assassino"},
    "CareerBladedancerGlossary": {"term": "Bladedancer", "pt": "Dançarino de Lâminas"},
    "CareerExecutionerGlossary": {"term": "Executioner", "pt": "Carrasco"},
    "CareerFighterGlossary": {"term": "Warrior", "pt": "Guerreiro"},
    "CareerHunterGlossary": {"term": "Bounty Hunter", "pt": "Caçador de Recompensas"},
    "CareerLeaderGlossary": {"term": "Officer", "pt": "Oficial"},
    "CareerMarksmanGlossary": {"term": "Soldier", "pt": "Soldado"},
    "CareerOverseerGlossary": {"term": "Overseer", "pt": "Supervisor"},
    "CareerStrategistGlossary": {"term": "Grand Strategist", "pt": "Grande Estrategista"},
    "CareerTacticianGlossary": {"term": "Master Tactician", "pt": "Mestre Tático"},
    "CareerVanguardGlossary": {"term": "Vanguard", "pt": "Vanguarda"},
    "CareerVeteranGlossary": {"term": "Arch-Militant", "pt": "Arqui-Militante"},
    "CareerZealotGlossary": {"term": "Zealot", "pt": "Zelota"},
    "CareerTiersGlossary": {"term": "Exemplar", "pt": "Exemplar"},
}

SKILL_DEFS = {
    "SkillAthletics": ("Athletics", "Atletismo"),
    "SkillAwareness": ("Awareness", "Alerta"),
    "SkillCarouse": ("Carouse", "Farra"),
    "SkillCoercion": ("Coercion", "Coerção"),
    "SkillCommerce": ("Commerce", "Comércio"),
    "SkillDemolition": ("Demolition", "Demolição"),
    "SkillLogic": ("Logic", "Lógica"),
    "SkillLoreImperium": ("Lore (Imperium)", "Conhecimento (Império)"),
    "SkillLoreWarp": ("Lore (Warp)", "Conhecimento (Disformidade)"),
    "SkillLoreXenos": ("Lore (Xenos)", "Conhecimento (Xenos)"),
    "SkillMedicae": ("Medicae", "Medicae"),
    "SkillPersuasion": ("Persuasion", "Persuasão"),
    "SkillTechUse": ("Tech-Use", "Uso Tecnológico"),
}

# Exceções de localização por trilha. As demais carreiras continuam aceitando
# o nome PT na Preservada (ex.: Supervisor e Oficial).
PRESERVED_LABELS = {
    "SkillLoreImperium": "Conhecimento (Imperium)",
    "Deflection": "Deflection",
    "CareerAdeptGlossary": "Operative",
    "CareerBladedancerGlossary": "Bladedancer",
    "CareerHunterGlossary": "Bounty Hunter",
    "CareerTacticianGlossary": "Master Tactician",
}

MECHANIC_DEFS: Dict[str, Dict[str, Any]] = {
    "Career": {"term": "archetype", "pt": "arquétipo"},
    "Skills": {"term": "skill", "pt": "perícia"},
    "SkillTestsGlossary": {"term": "skill test", "pt": "teste de perícia"},
    "Test": {"term": "test", "pt": "teste"},
    "CharacterLevel": {"term": "character level", "pt": "nível de personagem",
                       "pt_accept": ("nível do personagem",)},
    "DesperateMeasure": {"term": "desperate measure", "pt": "medida desesperada"},
    "HeroicAct": {"term": "heroic act", "pt": "ato heroico"},
    "MovementPoints": {"term": "movement point", "pt": "ponto de movimento",
                       "en_accept": ("MP",), "pt_accept": ("PM",)},
    "ActionPoints": {"term": "action point", "pt": "ponto de ação",
                     "en_accept": ("AP",), "pt_accept": ("PA",)},
    "DodgeGlossary": {"term": "Dodge", "pt": "Esquiva",
                      "en_accept": ("dodged", "dodging"),
                      "pt_accept": ("esquivar", "esquivar-se", "se esquivar", "se esquiva",
                                    "esquivado", "esquivada", "esquivam", "esquive",
                                    "esquivará", "esquivando-se")},
    "DodgeReduction": {"term": "dodge reduction", "pt": "redução de esquiva"},
    "Resolve": {"term": "Resolve", "pt": "Determinação"},
    "Deflection": {"term": "Deflection", "pt": "Deflexão"},
    "WarhammerArmourGlossary": {"term": "armour", "pt": "armadura"},
    "ArmourPenetration": {"term": "armour penetration", "pt": "penetração de armadura"},
    "Parry": {"term": "parry", "pt": "aparo", "en_accept": ("parries", "parried"),
              "pt_accept": ("apara", "aparar", "aparado", "aparada")},
    "ParryReduction": {"term": "parry reduction", "pt": "redução de aparo"},
    "HitPoints": {"term": "wound", "pt": "ferimento"},
    "TemporaryWounds": {"term": "temporary wound", "pt": "ferimento temporário"},
    "MaxWounds": {"term": "maximum wound", "pt": "ferimento máximo"},
    "PsyRating": {"term": "psy rating", "pt": "nível psíquico"},
    "MomentumWithDetailsGlossary": {"term": "Momentum", "pt": "Ímpeto"},
    "Round": {"term": "round", "pt": "rodada"},
    "Turn": {"term": "turn", "pt": "turno"},
    "ExtraTurn": {"term": "extra turn", "pt": "turno extra"},
    "Penalty": {"term": "penalty", "pt": "penalidade", "en_accept": ("penalties",)},
    "Characteristic": {"term": "characteristic", "pt": "característica"},
    "Bonus": {
        "term": "bonus", "pt": "bônus",
        "en_accept": ("bonus", "bonuses"),
        "pt_accept": ("bônus", "bonus"),
    },
    "ResistanceTest": {
        "term": "resistance test", "pt": "teste de resistência",
        "en_accept": ("resistance", "resistance test", "resistance tests"),
        # "resistência" é o display curto legítimo em "teste de ... resistência".
        "pt_accept": (
            "teste de resistência", "testes de resistência",
            "resistência", "resistencia", "prova de resistência",
        ),
    },
}

LINK_RE = re.compile(r"\{g\|Encyclopedia:([^{}|]+)\}([^{}]*)\{/g\}")
_MARKUP_RE = re.compile(r"<[^>]*>")
_WORD_RE = re.compile(r"[0-9A-Za-zÀ-ÿ]+")
_STOPWORDS = {
    "de", "da", "do", "das", "dos", "em", "com", "para", "por", "e",
    "a", "o", "as", "os", "of", "the", "and", "to", "on", "in",
}


# ─────────────────────────────────────────────────────────────────────────────
# Normalização / plurais
# ─────────────────────────────────────────────────────────────────────────────

def _strip_markup(text: str) -> str:
    return _MARKUP_RE.sub("", text or "").strip()


def _fold(text: str) -> str:
    """minúsculas + sem acento (comparação canônica)."""
    norm = unicodedata.normalize("NFKD", text)
    no_accents = "".join(c for c in norm if not unicodedata.combining(c))
    return no_accents.casefold().strip()


def _tokens(text: str) -> List[str]:
    # hífen cola a palavra (Arqui-Militante == Arquimilitante)
    cleaned = _strip_markup(text).replace("-", "").replace("–", "").replace("—", "")
    return [t for t in (_fold(w) for w in _WORD_RE.findall(cleaned)) if t]


def _token_plural_eq(display_tok: str, canonical_tok: str) -> bool:
    if display_tok == canonical_tok:
        return True
    forms = {canonical_tok + "s", canonical_tok + "es"}
    if canonical_tok.endswith("l"):
        forms.add(canonical_tok[:-1] + "is")
    if canonical_tok.endswith(("r", "z", "n")):
        forms.add(canonical_tok + "es")
    if canonical_tok.endswith("m"):
        forms.add(canonical_tok[:-1] + "ns")
    if canonical_tok.endswith("ao"):
        forms.add(canonical_tok[:-2] + "oes")
    return display_tok in forms


def _label_matches(display: str, canonical: str) -> bool:
    """Igualdade canônica tolerando plural em qualquer palavra."""
    dt, ct = _tokens(display), _tokens(canonical)
    if not dt or not ct or len(dt) != len(ct):
        return False
    return all(_token_plural_eq(d, c) for d, c in zip(dt, ct))


def _canonical_en_match(display: str, term: str) -> bool:
    """Igualdade exata (case-sensitive) ou plural EN com inicial maiúscula."""
    d = _strip_markup(display)
    t = _strip_markup(term)
    if d == t:
        return True
    if t.count(" ") == 0 and d == t + "s":
        return True
    # plural em frase (ex.: Bounty Hunters) com a mesma caixa inicial
    if d.lower() == t.lower() + "s":
        return True
    words = t.split()
    if d.lower() == " ".join(words[:-1] + [words[-1] + "s"]).lower():
        return True
    return False


def _looks_like_abbr(display: str) -> bool:
    s = _strip_markup(display)
    if not s or " " in s:
        return False
    s = s.strip(".,:;!?()")
    return bool(re.fullmatch(r"[A-ZÀ-Ý]{2,4}", s))


# ─────────────────────────────────────────────────────────────────────────────
# Registro canônico (glossário + fallback embutido)
# ─────────────────────────────────────────────────────────────────────────────

def _load_glossary_terms(glossary_path: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    if not glossary_path:
        return {}
    path = Path(glossary_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    terms = data.get("terms") if isinstance(data, dict) else None
    if not isinstance(terms, list):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for entry in terms:
        if not isinstance(entry, dict):
            continue
        en = entry.get("term_english")
        if isinstance(en, str) and en.strip():
            out.setdefault(en.strip().casefold(), entry)
    return out


def build_registry(glossary_path: Optional[Path] = None
                   ) -> Dict[str, Dict[str, Any]]:
    """Constrói o mapa canônico das chaves acompanhadas.

    O termo PT canônico vem do glossário quando existir; os fallbacks
    embutidos cobrem projetos sem glossário e termos ausentes (ex.: Zealot,
    Bonus, ResistanceTest).
    """
    gloss = _load_glossary_terms(glossary_path)
    registry: Dict[str, Dict[str, Any]] = {}

    def _entry(key: str, group: str, term: str, pt: str,
               abbr: Iterable[str] = (), aliases: Iterable[str] = (),
               en_accept: Iterable[str] = (),
               pt_accept: Iterable[str] = ()) -> Dict[str, Any]:
        g = gloss.get(term.casefold()) or {}
        g_pt = g.get("term_translated")
        pt_term = str(g_pt).strip() if isinstance(g_pt, str) and g_pt.strip() else pt
        return {
            "key": key,
            "group": group,
            "term_en": term,
            "term_pt": pt_term,
            "abbr": tuple(abbr),
            "aliases": tuple(aliases),
            "en_accept": tuple(en_accept),
            "pt_accept": tuple(pt_accept),
        }

    for key, d in STAT_DEFS.items():
        registry[key] = _entry(
            key, "stat", d["term"], d["pt"], d.get("abbr", ()),
            d.get("aliases", ()))
    for key, d in CAREER_DEFS.items():
        registry[key] = _entry(key, "career", d["term"], d["pt"])
    for key, (term, pt) in SKILL_DEFS.items():
        registry[key] = _entry(key, "skill", term, pt)
    for key, d in MECHANIC_DEFS.items():
        registry[key] = _entry(
            key, "mechanic", d["term"], d["pt"],
            en_accept=d.get("en_accept", ()),
            pt_accept=d.get("pt_accept", ()))
    return registry


def _accepted_pt(entry: Dict[str, Any], display: str) -> bool:
    disp = _strip_markup(display)
    if not disp:
        return False
    group = entry["group"]
    if group == "stat":
        if _label_matches(disp, entry["term_pt"]):
            return True
        if _looks_like_abbr(disp):
            folded = _fold(disp)
            return folded in {_fold(a) for a in entry["abbr"]}
        return False
    if group == "career":
        if _label_matches(disp, entry["term_pt"]):
            return True
        # preservação de nome EN na Preservada é responsabilidade do track;
        # aqui só aceitamos PT canônico.
        return False
    # mechanic
    for cand in entry.get("pt_accept", ()):
        if _label_matches(disp, cand) or _fold(disp) == _fold(cand):
            return True
    if _label_matches(disp, entry["term_pt"]):
        return True
    return False


def _is_term_link_en(entry: Dict[str, Any], display: str) -> bool:
    """O display EN é um uso de TERMO (não palavra narrativa comum)?"""
    disp = _strip_markup(display)
    if not disp:
        return False
    group = entry["group"]
    if group == "stat":
        return _canonical_en_match(disp, entry["term_en"]) or any(
            disp == a for a in entry["abbr"])
    if group == "career":
        return _canonical_en_match(disp, entry["term_en"])
    return (_label_matches(disp, entry["term_en"]) or
            any(_fold(disp) == _fold(a) for a in entry.get("en_accept", ())))


def _swap_index(registry: Dict[str, Dict[str, Any]]
                ) -> Dict[str, set]:
    """rótulo normalizado (tokens) -> chaves canônicas que o possuem."""
    index: Dict[str, set] = {}

    def add(text: str, key: str) -> None:
        toks = _tokens(text)
        if toks:
            index.setdefault(" ".join(toks), set()).add(key)

    for key, entry in registry.items():
        group = entry["group"]
        add(entry["term_pt"], key)
        add(entry["term_en"], key)
        if group == "career":
            add(entry["term_en"] + "s", key)
        for a in entry.get("abbr", ()):
            add(a, key)
        for a in entry.get("aliases", ()):
            add(a, key)
        for a in entry.get("pt_accept", ()):
            add(a, key)
        for a in entry.get("en_accept", ()):
            add(a, key)
    return index


def _swap_match(display: str, own_key: str,
                index: Dict[str, set]) -> Optional[str]:
    toks = _tokens(display)
    if not toks:
        return None
    key = " ".join(toks)
    owners = set(index.get(key, set()))
    owners.discard(own_key)
    if not owners:
        # plural irregular em frase: tenta casar contra cada rótulo
        for label, ks in index.items():
            if own_key in ks:
                continue
            if _label_matches(display, label):
                owners |= ks - {own_key}
        if not owners:
            return None
    # prioridade: característica > carreira > mecânica; depois nome da chave
    def rank(k: str) -> Tuple[int, str]:
        g = REGISTRY_GROUPS.get(k, "mechanic")
        return ({"stat": 0, "career": 1, "skill": 2, "mechanic": 3}.get(g, 4), k)
    return sorted(owners, key=rank)[0]


def _similar_to_canonical(display: str, entry: Dict[str, Any]) -> bool:
    """Variante próxima: compartilha radical/palavra com o canônico PT/EN/abbr."""
    disp = _strip_markup(display)
    dtoks = [t for t in _tokens(disp) if t not in _STOPWORDS]
    if not dtoks:
        return False
    # abreviação canônica da própria chave dentro de uma frase
    folded_disp = {t for t in _tokens(disp)}
    for a in entry.get("abbr", ()):
        if _fold(a) in folded_disp:
            return True
    canonicals = [entry["term_pt"], entry["term_en"]] + list(entry.get("pt_accept", ()))
    for canonical in canonicals:
        ctoks = [t for t in _tokens(canonical) if t not in _STOPWORDS]
        if not ctoks:
            continue
        if len(dtoks) == len(ctoks) and all(
                _token_plural_eq(a, b) for a, b in zip(dtoks, ctoks)):
            return True
        for a in dtoks:
            for b in ctoks:
                if _token_plural_eq(a, b):
                    return True
                if a == b:
                    return True
                if len(a) >= 4 and b.startswith(a):
                    return True
                if len(b) >= 4 and a.startswith(b):
                    return True
                if len(a) >= 5 and len(b) >= 5 and a[:5] == b[:5]:
                    return True
    return False


# usado só para prioridade de desempate no swap
REGISTRY_GROUPS: Dict[str, str] = {
    **{k: "stat" for k in STAT_DEFS},
    **{k: "career" for k in CAREER_DEFS},
    **{k: "skill" for k in SKILL_DEFS},
    **{k: "mechanic" for k in MECHANIC_DEFS},
}


# ─────────────────────────────────────────────────────────────────────────────
# Extração e diagnóstico
# ─────────────────────────────────────────────────────────────────────────────

def _parse_links(text: str) -> List[Dict[str, Any]]:
    out = []
    for m in LINK_RE.finditer(text or ""):
        out.append({
            "key": m.group(1),
            "display": m.group(2),
            "start": m.start(),
            "end": m.end(),
            "tag": m.group(0),
        })
    return out


def _window(text: str, start: int, end: int, radius: int = 70) -> str:
    a = max(0, start - radius)
    b = min(len(text), end + radius)
    snippet = text[a:b].replace("\r", " ").replace("\n", " ")
    prefix = "…" if a > 0 else ""
    suffix = "…" if b < len(text) else ""
    return prefix + snippet + suffix


def _classify(entry: Dict[str, Any], display: str, en_display: Optional[str],
              track: str, registry: Dict[str, Dict[str, Any]],
              index: Dict[str, set]) -> Optional[Tuple[str, str, Optional[str]]]:
    """Retorna (reason, expected, matched_key) ou None se OK/ignorado."""
    disp = _strip_markup(display)
    key = entry["key"]
    if not disp:
        return None

    # Preservar as siglas originais nas fórmulas, mesmo quando a tradução é válida.
    if entry["group"] == "stat" and _strip_markup(en_display or "") in entry["abbr"] \
            and _label_matches(disp, entry["term_pt"]):
        return ("variante", entry["abbr"][0], None)
    locked = PRESERVED_LABELS.get(key) if track == wp.TRACK_PRESERVED else None
    if locked and _label_matches(disp, locked):
        return None
    if not locked and _accepted_pt(entry, disp):
        return None
    # carreira EN preservada na Preservada (ou preserve=False da trilha EN)
    if not locked and entry["group"] == "career" and track == wp.TRACK_PRESERVED \
            and _label_matches(disp, entry["term_en"]):
        return None

    expected = locked or entry["term_pt"]
    if entry["group"] == "stat" and entry.get("abbr"):
        expected = f"{entry['term_pt']} ({'/'.join(entry['abbr'])})"
    if not locked and entry["group"] == "career" and track == wp.TRACK_PRESERVED:
        expected = f"{entry['term_en']} (ou {entry['term_pt']} na Preservada)"

    # Mostrar o rótulo da chave atual, não da chave detectada na troca.
    matched = _swap_match(disp, key, index)
    if matched:
        return ("link_trocado", expected, matched)

    # 3) abreviação incorreta (token caixa alta não canônico)
    if _looks_like_abbr(disp):
        return ("abreviatura_incorreta", expected, None)

    # 4) divergência semântica só é cobrada quando o EN era uso de TERMO
    #    (evita palavras narrativas como "fellowship" minúsculo).
    if not en_display or not _is_term_link_en(entry, en_display):
        return None

    # termo EN completo dentro da trilha PT = não traduzido / divergente
    if entry["group"] == "stat" and _canonical_en_match(disp, entry["term_en"]):
        return ("glossary_mismatch", expected, None)
    if entry["group"] == "career" and track == wp.TRACK_FULL \
            and _label_matches(disp, entry["term_en"]):
        return ("glossary_mismatch", expected, None)
    if entry["group"] in ("skill", "mechanic") and _label_matches(disp, entry["term_en"]):
        return ("glossary_mismatch", expected, None)
    if entry["group"] == "mechanic" and any(
            _fold(disp) == _fold(a) for a in entry.get("en_accept", ())):
        return ("glossary_mismatch", expected, None)

    if _similar_to_canonical(disp, entry):
        return ("variante", expected, None)
    return ("glossary_mismatch", expected, None)


def diagnose_strings(en_strings: Dict[str, Dict[str, Any]],
                     pt_strings: Dict[str, Dict[str, Any]],
                     track: str,
                     registry: Optional[Dict[str, Dict[str, Any]]] = None,
                     glossary_path: Optional[Path] = None,
                     group: Optional[str] = None
                     ) -> Dict[str, Any]:
    """Diagnostica uma trilha já carregada (função pura, sem I/O)."""
    registry = registry or build_registry(glossary_path)
    index = _swap_index(registry)
    findings: List[Dict[str, Any]] = []
    total_links = 0

    for uuid, entry in pt_strings.items():
        if not isinstance(entry, dict):
            continue
        text = entry.get("Text") or ""
        links = _parse_links(text)
        if not links:
            continue
        en_text = ((en_strings.get(uuid) or {}).get("Text") or "")
        en_links = _parse_links(en_text)
        # ocorrências EN por chave, para alinhar pelo índice da mesma chave
        en_by_key: Dict[str, List[Dict[str, Any]]] = {}
        for ln in en_links:
            en_by_key.setdefault(ln["key"], []).append(ln)
        pt_seen: Dict[str, int] = {}

        for ln in links:
            key = ln["key"]
            if key not in registry or (group and registry[key]["group"] != group):
                continue
            total_links += 1
            idx = pt_seen.get(key, 0)
            pt_seen[key] = idx + 1
            en_refs = en_by_key.get(key, [])
            en_disp = en_refs[idx]["display"] if idx < len(en_refs) else None
            res = _classify(registry[key], ln["display"], en_disp, track,
                            registry, index)
            if res is None:
                continue
            reason, expected, matched_key = res
            item: Dict[str, Any] = {
                "uuid": uuid,
                "uuid_short": uuid[:8],
                "track": track,
                "reason": reason,
                "group": registry[key]["group"],
                "key": key,
                "display": _strip_markup(ln["display"]),
                "expected": expected,
                "en_display": _strip_markup(en_disp) if en_disp is not None else None,
                "en": en_text,
                "pt": text,
                "window": _window(text, ln["start"], ln["end"]),
                "tag": ln["tag"],
            }
            if matched_key:
                item["matched_key"] = matched_key
            item["message"] = (
                f"{key} exibe '{item['display']}'"
                + (f" (rótulo de {matched_key})" if matched_key else "")
                + f"; esperado: {expected}"
            )
            findings.append(item)

    findings.sort(key=lambda f: (f["uuid"], f["track"], f["reason"],
                                 f["key"], f["display"]))
    counts = {r: sum(1 for f in findings if f["reason"] == r) for r in REASONS}
    return {
        "track": track,
        "total_links": total_links,
        "findings": findings,
        "counts": counts,
        "total_findings": len(findings),
    }


def diagnose_paths(en_path: Path,
                   track_paths: Dict[str, Path],
                   glossary_path: Optional[Path] = None,
                   tracks: Optional[Iterable[str]] = None,
                   group: Optional[str] = None) -> Dict[str, Any]:
    """Diagnóstico a partir de caminhos (input EN + trilhas)."""
    en_path = Path(en_path)
    if not en_path.is_file():
        raise wp.ProjectError(f"Input EN não encontrado: {en_path}")
    en_strings = wp.load_localization(en_path)["strings"]
    registry = build_registry(glossary_path)
    selected = list(tracks) if tracks else [
        wp.TRACK_PRESERVED, wp.TRACK_FULL]
    result: Dict[str, Any] = {
        "input": str(en_path),
        "glossary": str(glossary_path) if glossary_path else None,
        "tracks": {},
        "counts": {r: 0 for r in REASONS},
        "total_findings": 0,
    }
    for track in selected:
        path = track_paths.get(track)
        if path is None:
            continue
        path = Path(path)
        if not path.is_file():
            raise wp.ProjectError(f"Trilha {track} não encontrada: {path}")
        pt_strings = wp.load_localization(path)["strings"]
        rep = diagnose_strings(en_strings, pt_strings, track, registry, group=group)
        result["tracks"][track] = rep
        for r in REASONS:
            result["counts"][r] += rep["counts"][r]
        result["total_findings"] += rep["total_findings"]
    if not result["tracks"]:
        raise wp.ProjectError("Nenhuma tradução disponível para a seleção de trilhas.")
    return result


def diagnose_project(project: wp.Project,
                     tracks: Optional[Iterable[str]] = None,
                     glossary_path: Optional[Path] = None,
                     group: Optional[str] = None) -> Dict[str, Any]:
    """Diagnóstico de um Project (ambas as trilhas por padrão). Somente leitura."""
    en_path = project.input_path()
    if en_path is None or not en_path.is_file():
        raise wp.ProjectError(
            "Input EN não registrado/encontrado no projeto — necessário "
            "para o diagnóstico semântico.")
    track_paths: Dict[str, Path] = {}
    for track in (wp.TRACK_PRESERVED, wp.TRACK_FULL):
        tp = project.track_path(track)
        if tp is not None and tp.is_file():
            track_paths[track] = tp
    if glossary_path is None:
        import w40k_preflight as _pf
        glossary_path = _pf.resolve_glossary_path(
            project, repo_root=Path(__file__).resolve().parent)
    result = diagnose_paths(en_path, track_paths, glossary_path, tracks, group=group)
    result["project"] = str(project.root)
    return result


# ─────────────────────────────────────────────────────────────────────────────
# CLI headless
# ─────────────────────────────────────────────────────────────────────────────

def format_report(report: Dict[str, Any], limit: int = 0) -> str:
    lines: List[str] = []
    lines.append("=== Diagnóstico semântico Encyclopedia ===")
    if report.get("project"):
        lines.append(f"Projeto: {report['project']}")
    lines.append(f"Glossário: {report.get('glossary') or '(não encontrado)'}")
    for track, rep in report.get("tracks", {}).items():
        c = rep["counts"]
        lines.append(
            f"[{track}] links analisados: {rep['total_links']} · "
            f"achados: {rep['total_findings']} "
            f"(trocados={c['link_trocado']}, abreviação={c['abreviatura_incorreta']}, "
            f"variantes={c['variante']}, glossário={c['glossary_mismatch']})")
        shown = rep["findings"] if not limit else rep["findings"][:limit]
        for f in shown:
            lines.append(
                f"  {f['uuid'][:8]} [{f['reason']}] {f['key']}: "
                f"exibe '{f['display']}' → esperado {f['expected']}"
                + (f" (rótulo de {f['matched_key']})" if f.get("matched_key") else ""))
            lines.append(f"    PT: {f['window']}")
        if limit and len(rep["findings"]) > limit:
            lines.append(f"  … +{len(rep['findings']) - limit} achados "
                         f"(use --json para a lista completa)")
    total = report.get("total_findings", 0)
    lines.append(f"TOTAL de achados: {total}")
    lines.append("Diagnóstico apenas informativo — não grava nada e não "
                 "bloqueia a release.")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Diagnóstico semântico dos links Encyclopedia "
                    "(somente leitura, não bloqueia release).")
    ap.add_argument("--project", "-p", default=None,
                    help="Caminho do projeto (project.json)")
    ap.add_argument("--input", default=None, help="EN alternativo (com --preserved/--full)")
    ap.add_argument("--preserved", default=None, help="Master da trilha Preservada")
    ap.add_argument("--full", default=None, help="Master da trilha Completa")
    ap.add_argument("--glossary", "-g", default=None, help="glossary.json")
    ap.add_argument("--track", choices=("both", "preserved", "full"),
                    default="both")
    ap.add_argument("--group", choices=tuple(GROUP_NAMES_PT), help="Filtrar grupo de links")
    ap.add_argument("--json", action="store_true", help="Saída JSON completa")
    ap.add_argument("--limit", type=int, default=0,
                    help="Limitar linhas impressas por trilha (0 = todas)")
    args = ap.parse_args(argv)

    try:
        if args.project:
            project = wp.Project.open(args.project, read_only=True)
            tracks = None if args.track == "both" else [args.track]
            report = diagnose_project(
                project, tracks=tracks, group=args.group,
                glossary_path=Path(args.glossary) if args.glossary else None)
        elif args.input and (args.preserved or args.full):
            tp = {}
            if args.preserved:
                tp[wp.TRACK_PRESERVED] = Path(args.preserved)
            if args.full:
                tp[wp.TRACK_FULL] = Path(args.full)
            tracks = None if args.track == "both" else [args.track]
            report = diagnose_paths(
                Path(args.input), tp,
                Path(args.glossary) if args.glossary else None,
                tracks=tracks, group=args.group)
        else:
            ap.error("informe --project OU --input com --preserved/--full")
            return 2
    except wp.ProjectError as exc:
        print(f"ERRO: {exc}", file=sys.stderr)
        return 1

    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report, limit=args.limit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
