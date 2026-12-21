"""Comparação read-only de um pacote de colaborador (enGB.json externo).

Lote 28: confronta o ``enGB.json`` enviado por um colaborador com o dump EN
registrado no projeto, os masters das trilhas (Preservada/Completa) e,
opcionalmente, um pacote anterior do mesmo colaborador (para isolar as
edições próprias da linhagem herdada).

Somente leitura: nunca grava no projeto, não usa API e não interfere no
portão de release. Os achados são indícios para revisão — o glossário
local do projeto tem prioridade sobre o glossário da raiz do repositório.
"""

from __future__ import annotations

import argparse
from collections import Counter
from functools import lru_cache
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple

import w40k_audit as wa
import w40k_glossary as gl
import w40k_preflight as pf
import w40k_project as wp

REPO_ROOT = Path(__file__).resolve().parent
TRACKS = (wp.TRACK_PRESERVED, wp.TRACK_FULL)

# Grupos de achados (filtro da GUI e da CLI)
GROUP_NAMES_PT = {
    "tags": "Tags (perdas)",
    "destinations": "Destinos de link",
    "extra_mf": "mf extra (revisar)",
    "diff": "Diferenças vs master",
    "glossary": "Nomes preservados",
    "scripts": "Scripts inesperados",
    "residues": "Resíduos em inglês",
    "composed": "UI composta",
    "gender": "Gênero (Theodora)",
}
GROUPS = tuple(GROUP_NAMES_PT)

TRIAGE_NAMES_PT = {
    "glossary_preserve": "Glossário: nome preservado (EN correto)",
    "glossary_translate": "Glossário: traduzir (PT nosso correto)",
    "ui_formula": "UI/fórmula (protegido)",
    "review_name": "Revisar nome",
}
TRIAGE = tuple(TRIAGE_NAMES_PT)

# Chaves de UI composta (valores EN de uma palavra) e a forma esperada em PT.
# A interface monta o rótulo concatenando a palavra genérica com o substantivo:
# "Nova" + "Missão", "atualizada" + "Notícia", "concluída" + "Tarefa",
# "fofoca" + "Rumor"; "contract" é a oferta/serviço do painel, não o documento.
COMPOSED_UI = {
    "New": {"expected": "Nova", "kind": "genero",
            "note": "concorda com Missão/Fofoca (feminino)"},
    "updated": {"expected": "atualizada", "kind": "genero",
                "note": "concorda com Missão/Notícia (feminino)"},
    "completed": {"expected": "concluída", "kind": "genero",
                  "note": "concorda com Missão/Tarefa (feminino)"},
    "rumour": {"expected": "fofoca", "kind": "wording",
               "note": "substantivo feminino usado nas telas"},
    "contract": {"expected": "contratação", "kind": "wording",
                 "note": "oferta/serviço no painel, não documento"},
}

_TAG_RE = re.compile(r"\{[^{}]*\}")
_SIDED_RE = re.compile(r"^\{(mf|rt_mf|nc)\|", re.IGNORECASE)
_DEST_RE = re.compile(r"\{(g|d)\|([^{}]*)\}|\{uip\|([^{}|]*)(?:\|[^{}]*)?\}")
_LEAK_RE = re.compile(
    r"§(?:TAG|TERM)\d+§|\$TAG\d+\$|\$TERM\d+\$|\[\[W40K[TG]\d+\]\]")
# Indicadores de inglês resídual (mesma lista do scripts/audit_translation.py)
_EN_INDICATORS = re.compile(
    r"\b("
    r"the|and|you|with|this|that|have|from|they|your|was|were|been|will|"
    r"would|could|should|about|which|their|what|when|where|while|after|"
    r"before|between|through|during|against|without|within|along|across|"
    r"because|unless|although|however|therefore|moreover"
    r")\b",
    re.IGNORECASE,
)
_PT_MARKER = re.compile(
    r"\b(?:de|da|do|das|dos|em|no|na|nos|nas|com|para|por|pelo|pela|que|"
    r"não|uma?|os?|as?|se|ao|à|é|são|foi|está|você|seu|sua|teu|tua|"
    r"muito|mais)\b|[ãáàâéêíóôúç]",
    re.IGNORECASE,
)
_STRONG_RESIDUE = frozenset(
    {"the", "your", "you", "they", "with", "and", "this", "that", "from"})

# Scripts inesperados em texto PT-BR (caracteres que não estão no EN do UUID)
_SCRIPTS = (
    ("han", re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")),
    ("kana", re.compile(r"[\u3040-\u30ff]")),
    ("hangul", re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")),
    ("cyrillic", re.compile(r"[\u0400-\u04ff]")),
    ("arabic", re.compile(r"[\u0600-\u06ff\u0750-\u077f]")),
    ("hebrew", re.compile(r"[\u0590-\u05ff]")),
    ("greek", re.compile(r"[\u0370-\u03ff]")),
    ("devanagari", re.compile(r"[\u0900-\u097f]")),
    ("thai", re.compile(r"[\u0e00-\u0e7f]")),
)
_MOJIBAKE_RE = re.compile(r"Ã[\x80-\xbf]|Â[\x80-\xbf]|â€|ðŸ|\ufffd")
_ANY_SCRIPT_RE = re.compile("|".join(rx.pattern for _name, rx in _SCRIPTS))

# Concordância de gênero de personagem: Theodora é personagem feminina.
# "Lady Theodora" (Preservada) e "Dama Theodora" (Completa) são ambas aceitas;
# o que se aponta é artigo/particípio/tratamento masculino junto ao nome.
_CHARACTER_GENDER = {
    "Theodora": (
        (re.compile(
            r"\b(?:o|do|no|ao|pelo|um|esse|este|aquele|seu)\s+"
            r"(?:(?:Lady|Dama|Senhora)\s+)?Theodora\b", re.IGNORECASE),
         "artigo masculino antes de Theodora"),
        (re.compile(
            r"\b(?:falecido|finado|saudoso|morto|senhor|lorde)\s+"
            r"(?:(?:Lady|Dama|Senhora)\s+)?Theodora\b", re.IGNORECASE),
         "particípio/tratamento masculino antes de Theodora"),
        (re.compile(
            r"\bTheodora\b[^.!?]{0,40}?\b(?:foi|é|estava|era)\s+"
            r"(?:visto|encontrado|morto|enterrado|sepultado|conhecido|"
            r"chamado|tratado)\b", re.IGNORECASE),
         "particípio masculino depois de Theodora"),
        (re.compile(r"\bTheodoro\b"), "nome masculino Theodoro"),
    ),
}


# ─────────────────────────────────────────────────────────────────────────────
# Utilidades de texto/tags
# ─────────────────────────────────────────────────────────────────────────────

def normalize_tags(text: str) -> Counter:
    """Multiconjunto normalizado de tags.

    ``{mf|a|b}`` / ``{rt_mf|…}`` / ``{nc|…}`` viram ``{mf}`` / ``{rt_mf}`` /
    ``{nc}`` (os lados mudam de idioma legitimamente). Demais tags ficam
    completas — ``{g|Encyclopedia:Chave}`` e ``{uip|Chave|guid}`` preservam o
    alvo, que é o que permite detectar destino de link alterado.
    """
    out: Counter = Counter()
    for tag in _TAG_RE.findall(text or ""):
        m = _SIDED_RE.match(tag)
        out["{" + m.group(1).lower() + "}" if m else tag] += 1
    return out


def _tag_kind(token: str) -> str:
    return token[1:-1].split("|", 1)[0].lower() if token.startswith("{") else token


def _sided_tags(text: str) -> Counter:
    """Tags ``{mf|…}``/``{rt_mf|…}`` reais (sem normalizar os lados)."""
    return Counter(
        tok for tok in _TAG_RE.findall(text or "")
        if _SIDED_RE.match(tok) and _tag_kind(tok) in ("mf", "rt_mf"))


def link_destinations(text: str) -> Counter:
    """Destinos de link por UUID: ``g:Encyclopedia:…``/``d:…`` e ``uip:Chave``."""
    out: Counter = Counter()
    for m in _DEST_RE.finditer(text or ""):
        if m.group(1):
            out[f"{m.group(1)}:{m.group(2)}"] += 1
        else:
            out[f"uip:{m.group(3)}"] += 1
    return out


def visible_text(text: str) -> str:
    """Texto visível: remove ``{…}``, mantendo os lados de ``mf/rt_mf/nc``."""
    def repl(match: "re.Match[str]") -> str:
        tok = match.group(0)
        if tok.startswith(("{mf|", "{rt_mf|", "{nc|")):
            return " " + tok[1:-1].split("|", 1)[1].replace("|", " ") + " "
        return " "

    return re.sub(r"\s+", " ", _TAG_RE.sub(repl, text or "")).strip()


def _snippet(text: str, start: Optional[int] = None, radius: int = 70,
             limit: int = 300) -> str:
    if start is None:
        s = text or ""
    else:
        s = (text or "")[max(0, start - radius): start + radius]
    return re.sub(r"\s+", " ", s).strip()[:limit]


def _texts(strings: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for uid, entry in strings.items():
        out[uid] = (entry.get("Text")
                    if isinstance(entry, dict)
                    and isinstance(entry.get("Text"), str) else "")
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Glossário (prioridade: glossário local do projeto)
# ─────────────────────────────────────────────────────────────────────────────

_GLOSSARY_CACHE: Dict[Tuple[str, int], Dict[str, Any]] = {}
_WORD_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_EMPTY_GLOSSARY = {"entries": {}, "preserved": {}, "single": {}, "multi": {},
                   "max_words": 0}


def _alias_entries(entry: Dict[str, str]):
    """Formas de um termo preservado: o EN e a forma PT do glossário."""
    out = []
    for kind, text in (("en", entry["en"]), ("pt", entry["pt"])):
        if not text:
            continue
        found = list(_WORD_TOKEN_RE.finditer(text))
        if not found:
            continue
        words = tuple(m.group(0).casefold() for m in found)
        lead = found[0].start()
        trail = len(text) - found[-1].end()
        out.append((kind, words, lead, trail, text.casefold()))
    return out


def glossary_info(glossary_path: Optional[Path]):
    """Carrega entries por casefold, preservados e índice por primeira palavra."""
    if glossary_path is None:
        return _EMPTY_GLOSSARY
    path = Path(glossary_path)
    if not path.is_file():
        return _EMPTY_GLOSSARY
    key = (str(path), path.stat().st_mtime_ns)
    cached = _GLOSSARY_CACHE.get(key)
    if cached is not None:
        return cached
    data = gl.load_glossary(path)
    entries: Dict[str, Dict[str, Any]] = {}
    preserved: Dict[str, Dict[str, str]] = {}
    for item in data.get("terms", []):
        if not isinstance(item, dict):
            continue
        en = item.get("term_english")
        if not isinstance(en, str) or not en.strip():
            continue
        en = en.strip()
        preserve = gl._as_bool(item.get("preserve"), False)
        pt = item.get("term_translated")
        pt = pt.strip() if isinstance(pt, str) else ""
        entries[en.casefold()] = {"preserve": preserve, "en": en, "pt": pt}
        if preserve and len(en) >= 2:
            preserved[en.lower()] = {
                "en": en,
                "pt": pt if pt.casefold() != en.casefold() else "",
            }
    single: Dict[str, List[tuple]] = {}
    multi: Dict[Tuple[str, str], List[tuple]] = {}
    max_words = 0
    for term_key, entry in preserved.items():
        for kind, words, lead, trail, alias_cf in _alias_entries(entry):
            if len(words) == 1:
                single.setdefault(words[0], []).append(
                    (term_key, alias_cf, lead, trail))
            else:
                multi.setdefault((words[0], words[1]), []).append(
                    (term_key, words, lead, trail, alias_cf))
            max_words = max(max_words, len(words))
    info = {"entries": entries, "preserved": preserved,
            "single": single, "multi": multi, "max_words": max_words}
    _GLOSSARY_CACHE[key] = info
    return info


@lru_cache(maxsize=16384)
def _term_pattern(term: str) -> "re.Pattern[str]":
    return re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)", re.IGNORECASE)


def _term_present(vis: str, entry: Dict[str, str]) -> bool:
    """Nome preservado presente: forma EN ou forma PT do glossário."""
    if _term_pattern(entry["en"]).search(vis):
        return True
    return bool(entry["pt"]) and bool(_term_pattern(entry["pt"]).search(vis))


def _term_spans(text: str, gref: Dict[str, Any]) -> List[Tuple[int, int, str]]:
    """Ocorrências de termos preservados (forma EN ou PT) no texto."""
    single = gref.get("single") or {}
    multi = gref.get("multi") or {}
    if not single and not multi:
        return []
    if not text:
        return []
    tokens = [(m.group(0).casefold(), m.start(), m.end())
              for m in _WORD_TOKEN_RE.finditer(text)]
    spans: List[Tuple[int, int, str]] = []
    ntok = len(tokens)
    for i, (word, start_tok, end_tok) in enumerate(tokens):
        for key, alias_cf, lead, trail in single.get(word, ()):
            start = start_tok - lead
            end = end_tok + trail
            if start < 0 or end > len(text):
                continue
            if text[start:end].casefold() != alias_cf:
                continue
            if start > 0 and (text[start - 1].isalnum()
                              or text[start - 1] == "_"):
                continue
            if end < len(text) and (text[end].isalnum() or text[end] == "_"):
                continue
            spans.append((start, end, key))
        if i + 1 >= ntok:
            continue
        for key, words, lead, trail, alias_cf in multi.get(
                (word, tokens[i + 1][0]), ()):
            n = len(words)
            if i + n > ntok:
                continue
            if n > 2 and any(tokens[i + k][0] != words[k]
                             for k in range(2, n)):
                continue
            start = start_tok - lead
            end = tokens[i + n - 1][2] + trail
            if start < 0 or end > len(text):
                continue
            if text[start:end].casefold() != alias_cf:
                continue
            if start > 0 and (text[start - 1].isalnum()
                              or text[start - 1] == "_"):
                continue
            if end < len(text) and (text[end].isalnum() or text[end] == "_"):
                continue
            spans.append((start, end, key))
    return spans


def _preserved_matches(text: str, gref: Dict[str, Any]) -> set:
    return {key for _s, _e, key in _term_spans(text, gref)}


def _mask_preserved(text: str, gref: Dict[str, Any]) -> str:
    spans = _term_spans(text, gref)
    if not spans:
        return text
    chars = list(text)
    for start, end, _key in spans:
        for idx in range(start, end):
            chars[idx] = " "
    return "".join(chars)


# ─────────────────────────────────────────────────────────────────────────────
# Checks pontuais (scripts, resíduos, gênero, UI composta)
# ─────────────────────────────────────────────────────────────────────────────

def _unexpected_scripts_in(vis: str, en_vis: str) -> Dict[str, List[str]]:
    if not _ANY_SCRIPT_RE.search(vis) and not _MOJIBAKE_RE.search(vis):
        return {}
    en_chars = set(en_vis)
    found: Dict[str, List[str]] = {}
    for name, rx in _SCRIPTS:
        chars: List[str] = []
        for ch in rx.findall(vis):
            if ch not in en_chars and ch not in chars:
                chars.append(ch)
        if chars:
            found[name] = chars
    moji: List[str] = []
    for m in _MOJIBAKE_RE.finditer(vis):
        tok = m.group(0)
        if tok not in en_vis and tok not in moji:
            moji.append(tok)
    if moji:
        found["mojibake"] = moji
    return found


def find_unexpected_scripts(text: str, en_text: str = "") -> Dict[str, List[str]]:
    """Caracteres de script inesperado (ou mojibake) ausentes no EN do UUID."""
    return _unexpected_scripts_in(visible_text(text), visible_text(en_text))


def _residue_hits_in(vis: str, en_vis: str, gref) -> List[str]:
    if not vis or vis == en_vis:
        return []
    raw = [(m.group(0), m.group(0).lower())
           for m in _EN_INDICATORS.finditer(vis)]
    if not raw:
        return []
    masked = _mask_preserved(vis, gref) if gref else vis
    pairs = (raw if masked is vis else
             [(m.group(0), m.group(0).lower())
              for m in _EN_INDICATORS.finditer(masked)])
    if not pairs:
        return []
    hits = [low for _tok, low in pairs]
    if len(hits) >= 2:
        return hits
    # Um único indicador forte ("the"/"your"…): só é resíduo se estiver em
    # minúscula (não é nome EN capitalizado) ou se houver contexto PT.
    token, low = pairs[0]
    if low in _STRONG_RESIDUE and (token.islower() or _PT_MARKER.search(masked)):
        return hits
    return []


def english_residue_hits(text: str, en_text: str = "",
                         gref: Optional[Dict[str, Any]] = None) -> List[str]:
    """Palavras EN resíduais no texto PT visível, fora do glossário."""
    return _residue_hits_in(visible_text(text), visible_text(en_text), gref)


def _gender_issues_in(vis: str) -> List[Dict[str, Any]]:
    low = vis.lower()
    if "theodora" not in low and "theodoro" not in low:
        return []
    issues: List[Dict[str, Any]] = []
    for name, patterns in _CHARACTER_GENDER.items():
        for rx, label in patterns:
            m = rx.search(vis)
            if m:
                issues.append({"name": name, "label": label,
                               "match": m.group(0), "start": m.start()})
    return issues


def character_gender_issues(text: str) -> List[Dict[str, Any]]:
    """Concordância masculina indevida junto a Theodora (personagem fem.)."""
    return _gender_issues_in(visible_text(text))


def _bare_word(text: str) -> Optional[str]:
    s = (text or "").strip()
    if not s or "{" in s or "<" in s or not re.fullmatch(r"[A-Za-zÀ-ÿ]+", s):
        return None
    return s


def _gender_swapped(a: str, b: str) -> bool:
    """True quando a e b diferem só na vogal final de gênero (o/a, os/as)."""
    a, b = (a or "").strip(), (b or "").strip()
    if not a or not b or a.casefold() == b.casefold():
        return False

    def _norm(w: str) -> str:
        w = w.casefold()
        return w[:-1] if len(w) > 3 and w.endswith("s") else w

    x, y = _norm(a), _norm(b)
    return (len(x) == len(y) and x[:-1] == y[:-1]
            and x[-1] in "oa" and y[-1] in "oa" and x[-1] != y[-1])


# ─────────────────────────────────────────────────────────────────────────────
# Análise de tags
# ─────────────────────────────────────────────────────────────────────────────

def _tag_analysis(en_texts: Dict[str, str], target_texts: Dict[str, str],
                  common: Iterable[str], delta_set: set,
                  collect_rows: bool = False) -> Tuple[Dict[str, Any], Dict[str, list]]:
    lost = Counter()
    extra = Counter()
    extra_mf = Counter()
    other_mf = Counter()
    dest_rows: List[Dict[str, Any]] = []
    lost_rows: List[Dict[str, Any]] = []
    extra_mf_rows: List[Dict[str, Any]] = []
    leak_uuids: List[str] = []
    stats: Dict[str, Any] = {
        "divergent": 0, "divergent_delta": 0,
        "lost_strings": 0, "lost_delta": 0, "lost": {},
        "extra_strings": 0, "extra": {},
        "structural_strings": 0,
        "intentional_extra_mf": {"strings": 0, "delta_strings": 0, "tags": {}},
        "other_extra_mf": {"strings": 0, "tags": {}},
        "changed_destinations": {"strings": 0, "delta_strings": 0},
        "placeholder_leaks": {"strings": 0, "uuids": []},
    }
    for uid in common:
        e = en_texts[uid]
        t = target_texts[uid]
        if _LEAK_RE.search(t):
            leak_uuids.append(uid)
        a, b = normalize_tags(e), normalize_tags(t)
        if a == b:
            continue
        stats["divergent"] += 1
        in_delta = uid in delta_set
        if in_delta:
            stats["divergent_delta"] += 1
        l, ad = a - b, b - a
        kinds_added = {_tag_kind(tok) for tok in ad}
        intentional = (not l) and bool(ad) and kinds_added <= {"mf", "rt_mf"}
        if l:
            stats["lost_strings"] += 1
            if in_delta:
                stats["lost_delta"] += 1
            lost.update(_tag_kind(tok) for tok in l.elements())
        if any(_tag_kind(tok) not in ("mf", "rt_mf") for tok in list(l) + list(ad)):
            stats["structural_strings"] += 1
        if intentional:
            stats["intentional_extra_mf"]["strings"] += 1
            if in_delta:
                stats["intentional_extra_mf"]["delta_strings"] += 1
            raw_extra = _sided_tags(t) - _sided_tags(e)
            extra_mf.update(raw_extra if raw_extra else Counter(ad))
            if collect_rows:
                extra_mf_rows.append({"uuid": uid,
                                      "tags": [f"{tok}×{n}" if n > 1 else tok
                                               for tok, n in raw_extra.most_common()]
                                              or sorted(ad),
                                      "window": _snippet(t, limit=400)})
        else:
            if ad:
                stats["extra_strings"] += 1
                extra.update(_tag_kind(tok) for tok in ad.elements())
            mf_added = [tok for tok in ad.elements() if _tag_kind(tok) in ("mf", "rt_mf")]
            if mf_added:
                stats["other_extra_mf"]["strings"] += 1
                other_mf.update(mf_added)
            if collect_rows and (l or ad):
                lost_rows.append({"uuid": uid, "lost": list(l.elements()), "added": list(ad.elements()),
                                  "window": _snippet(t, limit=400), "raw": t})
        d_en, d_t = link_destinations(e), link_destinations(t)
        if d_en != d_t:
            d_lost, d_added = d_en - d_t, d_t - d_en
            if d_lost and d_added:
                stats["changed_destinations"]["strings"] += 1
                if in_delta:
                    stats["changed_destinations"]["delta_strings"] += 1
                if collect_rows:
                    dest_rows.append({"uuid": uid,
                                      "added": sorted(d_added.elements()),
                                      "lost": sorted(d_lost.elements()),
                                      "window": _snippet(t, limit=400),
                                      "raw": t})
    stats["lost"] = dict(lost.most_common())
    stats["extra"] = dict(extra.most_common())
    stats["intentional_extra_mf"]["tags"] = dict(extra_mf.most_common())
    stats["other_extra_mf"]["tags"] = dict(other_mf.most_common())
    stats["placeholder_leaks"] = {"strings": len(leak_uuids),
                                  "uuids": leak_uuids[:200]}
    rows = {"lost": lost_rows, "destinations": dest_rows, "extra_mf": extra_mf_rows}
    return stats, rows


# ─────────────────────────────────────────────────────────────────────────────
# Classificação das diferenças vs master
# ─────────────────────────────────────────────────────────────────────────────

def _triage(value: str, entries: Dict[str, Dict[str, Any]]) -> str:
    entry = entries.get((value or "").strip().casefold())
    if entry is not None:
        return "glossary_preserve" if entry["preserve"] else "glossary_translate"
    if re.search(r"[{}<>]|^(?:Archetype|Skill|Characteristic Training|Base Skill):",
                 value or ""):
        return "ui_formula"
    return "review_name"


def _differences(en_texts, contrib_texts, master_texts, common, delta_set,
                 entries) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for track, m_texts in master_texts.items():
        counts = Counter({"equal": 0, "wording": 0,
                          "contributor_en_master_pt": 0,
                          "contributor_pt_master_en": 0,
                          "master_missing": 0})
        dcounts: Counter = Counter()
        triage: Counter = Counter()
        triage_rev: Counter = Counter()
        en_rows: List[Dict[str, Any]] = []
        for uid in common:
            if uid not in m_texts:
                counts["master_missing"] += 1
                continue
            e, c, m = en_texts[uid], contrib_texts[uid], m_texts[uid]
            in_delta = uid in delta_set
            if c == m:
                counts["equal"] += 1
                if in_delta:
                    dcounts["equal"] += 1
                continue
            if c == e:
                key = "contributor_en_master_pt"
                cls = _triage(e, entries)
                triage[cls] += 1
                en_rows.append({"uuid": uid, "en": e, "master": m,
                                "triage": cls})
            elif m == e:
                key = "contributor_pt_master_en"
                triage_rev[_triage(m, entries)] += 1
            else:
                key = "wording"
            counts[key] += 1
            if in_delta:
                dcounts[key] += 1
        result[track] = {
            "equal": counts["equal"],
            "wording": counts["wording"],
            "contributor_en_master_pt": counts["contributor_en_master_pt"],
            "contributor_pt_master_en": counts["contributor_pt_master_en"],
            "master_missing": counts["master_missing"],
            "delta": dict(dcounts),
            "triage": dict(triage),
            "triage_reverse": dict(triage_rev),
            "en_rows": en_rows,
        }
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Nomes preservados / checks por coleção / UI composta / linhagem
# ─────────────────────────────────────────────────────────────────────────────

def _glossary_preserved(en_texts, contrib_texts, master_texts, common,
                        preserved, gref) -> Dict[str, Any]:
    en_terms: Dict[str, set] = {}
    for uid in common:
        terms = _preserved_matches(visible_text(en_texts[uid]), gref)
        if terms:
            en_terms[uid] = terms

    def status(texts: Dict[str, str]):
        kept: Counter = Counter()
        dropped: Counter = Counter()
        pairs = set()
        for uid, terms in en_terms.items():
            if uid not in texts:
                continue
            vis = visible_text(texts[uid])
            for term in terms:
                if _term_present(vis, preserved[term]):
                    kept[term] += 1
                else:
                    dropped[term] += 1
                    pairs.add((uid, term))
        return kept, dropped, pairs

    c_kept, c_dropped, c_pairs = status(contrib_texts)
    out: Dict[str, Any] = {
        "terms": len(preserved),
        "strings_with_terms": len(en_terms),
        "terms_seen": 0,
        "contributor": {
            "kept": sum(c_kept.values()),
            "dropped": sum(c_dropped.values()),
            "dropped_terms": dict(c_dropped.most_common()),
        },
        "masters": {},
        "rows": [],
    }
    seen = set(c_kept) | set(c_dropped)
    for track, texts in master_texts.items():
        m_kept, m_dropped, m_pairs = status(texts)
        seen |= set(m_kept) | set(m_dropped)
        out["masters"][track] = {
            "kept": sum(m_kept.values()),
            "dropped": sum(m_dropped.values()),
            "dropped_terms": dict(m_dropped.most_common()),
        }
        for uid, term in sorted(c_pairs - m_pairs):
            entry = preserved[term]
            out["rows"].append({
                "uuid": uid, "term": entry["en"], "pt": entry["pt"],
                "contributor": "ausente", "master": "presente", "track": track,
                "window": visible_text(contrib_texts[uid])[:200],
                "master_text": visible_text(texts[uid])[:200]})
        for uid, term in sorted(m_pairs - c_pairs):
            entry = preserved[term]
            out["rows"].append({
                "uuid": uid, "term": entry["en"], "pt": entry["pt"],
                "contributor": "presente", "master": "ausente", "track": track,
                "window": visible_text(contrib_texts[uid])[:200],
                "master_text": visible_text(texts[uid])[:200]})
    out["terms_seen"] = len(seen)
    return out


def _collection_checks(en_texts, texts, common, gref) -> Dict[str, Any]:
    script_counts: Counter = Counter()
    script_rows: List[Dict[str, Any]] = []
    residue_rows: List[Dict[str, Any]] = []
    gender_rows: List[Dict[str, Any]] = []
    for uid in common:
        e, t = en_texts[uid], texts[uid]
        vis = visible_text(t)
        en_vis = visible_text(e)
        found = _unexpected_scripts_in(vis, en_vis)
        if found:
            for name in found:
                script_counts[name] += 1
            script_rows.append({"uuid": uid, "scripts": found,
                                "window": vis[:300]})
        hits = _residue_hits_in(vis, en_vis, gref)
        if hits:
            residue_rows.append({"uuid": uid, "hits": hits,
                                 "window": vis[:300]})
        issues = _gender_issues_in(vis)
        if issues:
            gender_rows.append({
                "uuid": uid,
                "matches": [i["match"] for i in issues],
                "labels": [i["label"] for i in issues],
                "window": vis[:300]})
    return {
        "unexpected_scripts": {
            "strings": len(script_rows),
            "counts": dict(script_counts),
            "rows": script_rows,
        },
        "english_residues": {"strings": len(residue_rows), "rows": residue_rows},
        "character_gender": {"strings": len(gender_rows), "rows": gender_rows},
    }


def _composed_ui(en_texts, contrib_texts, master_texts, common) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for uid in sorted(common):
        raw = en_texts[uid].strip()
        c_val = contrib_texts[uid].strip()
        m_vals = {t: m[uid].strip() for t, m in master_texts.items()
                  if uid in m}
        ref = COMPOSED_UI.get(raw)
        if ref is not None:
            expected = ref["expected"]
            if (c_val.casefold() != expected.casefold()
                    or any(v.casefold() != expected.casefold()
                           for v in m_vals.values())):
                rows.append({
                    "uuid": uid, "track": "", "en": raw,
                    "contributor": c_val, "expected": expected,
                    "kind": ref["kind"], "note": ref["note"],
                    "masters": m_vals,
                    "agrees_contributor": c_val.casefold() == expected.casefold(),
                    "agrees_masters": all(
                        v.casefold() == expected.casefold() for v in m_vals.values()),
                })
            continue
        if not _bare_word(raw) or not _bare_word(c_val):
            continue
        swapped = {track: mv for track, mv in m_vals.items()
                   if _bare_word(mv) and _gender_swapped(c_val, mv)}
        if not swapped:
            continue
        if len(set(swapped.values())) == 1:
            mv = next(iter(swapped.values()))
            rows.append({
                "uuid": uid, "track": "", "en": raw,
                "contributor": c_val, "expected": mv,
                "kind": "genero",
                "note": "concordância de gênero (opinativo)",
                "masters": m_vals,
                "agrees_contributor": False,
                "agrees_masters": False,
            })
        else:
            for track, mv in swapped.items():
                rows.append({
                    "uuid": uid, "track": track, "en": raw,
                    "contributor": c_val, "expected": mv,
                    "kind": "genero",
                    "note": f"concordância de gênero (master {track})",
                    "masters": m_vals,
                    "agrees_contributor": False,
                    "agrees_masters": True,
                })
    return rows


def _lineage(en_texts, contrib_texts, prev_texts, master_texts,
             delta_set) -> Dict[str, Any]:
    en_keys, c_keys, p_keys = set(en_texts), set(contrib_texts), set(prev_texts)
    common = en_keys & c_keys & p_keys
    changed = sorted(u for u in common if prev_texts[u] != contrib_texts[u])
    out: Dict[str, Any] = {
        "own_edits": len(changed),
        "translated": 0, "restored": 0, "reworded": 0,
        "delta_edits": sum(1 for u in changed if u in delta_set),
        "tag_fixed": 0, "tag_introduced": 0,
        "divergent_previous": 0, "divergent_contributor": 0,
        "match_masters": {},
        "added_keys": len(c_keys - p_keys),
        "removed_keys": len(p_keys - c_keys),
        "rows": [],
    }
    for uid in changed:
        e, c, p = en_texts[uid], contrib_texts[uid], prev_texts[uid]
        if p == e and c != e:
            out["translated"] += 1
        elif p != e and c == e:
            out["restored"] += 1
        elif p != e and c != e:
            out["reworded"] += 1
        te, tp, tc = normalize_tags(e), normalize_tags(p), normalize_tags(c)
        if tp != te and tc == te:
            out["tag_fixed"] += 1
        if tp == te and tc != te:
            out["tag_introduced"] += 1
    for uid in common:
        te = normalize_tags(en_texts[uid])
        if normalize_tags(prev_texts[uid]) != te:
            out["divergent_previous"] += 1
        if normalize_tags(contrib_texts[uid]) != te:
            out["divergent_contributor"] += 1
    for track, texts in master_texts.items():
        out["match_masters"][track] = sum(
            1 for uid in changed if uid in texts and contrib_texts[uid] == texts[uid])
    out["rows"] = [{"uuid": uid} for uid in changed]
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Montagem dos achados (tabela única da GUI/CLI)
# ─────────────────────────────────────────────────────────────────────────────

def _fmt_counter(counter: Dict[str, int], limit: int = 6) -> str:
    items = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return ", ".join(f"{k}×{v}" if v > 1 else k for k, v in items)


def _build_findings(report: Dict[str, Any], tag_rows: Dict[str, list],
                    checks: Dict[str, Any], glossary: Dict[str, Any],
                    composed: List[Dict[str, Any]],
                    master_checks: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []

    # Tags (perdas/estruturais; mf extra intencional vai em grupo próprio)
    for row in tag_rows["lost"]:
        lost = Counter(row["lost"])
        added = [z for z in row["added"] if _tag_kind(z) not in ("mf", "rt_mf")]
        parts = []
        if lost:
            parts.append("perde: " + _fmt_counter(dict(lost)))
        if added:
            parts.append("extra: " + ", ".join(added[:6]))
        findings.append({
            "group": "tags", "track": "", "uuid": row["uuid"],
            "display": " · ".join(parts), "master": "",
            "expected": "mesmas tags do EN", "window": row["window"],
            "message": row["raw"]})
    for row in tag_rows["extra_mf"]:
        findings.append({
            "group": "extra_mf", "track": "", "uuid": row["uuid"],
            "display": ", ".join(row["tags"][:6]), "master": "",
            "expected": "mf extra possivelmente intencional — conferir contexto",
            "window": row["window"], "message": row["window"]})
    for row in tag_rows["destinations"]:
        findings.append({
            "group": "destinations", "track": "", "uuid": row["uuid"],
            "display": ", ".join(row["added"]), "master": "",
            "expected": ", ".join(row["lost"]), "window": row["window"],
            "message": row["raw"]})

    # Diferenças vs master que voltaram ao EN (com triagem do valor EN)
    for track, diff in report["differences"].items():
        for row in diff["en_rows"]:
            cls = row["triage"]
            findings.append({
                "group": "diff", "track": track, "uuid": row["uuid"],
                "display": row["en"], "master": row["master"],
                "expected": TRIAGE_NAMES_PT.get(cls, cls),
                "window": "", "message": row["master"]})

    # Nomes preservados: só desvios entre colaborador e master
    for row in glossary["rows"]:
        findings.append({
            "group": "glossary", "track": row["track"], "uuid": row["uuid"],
            "display": f"{row['term']} — {row['contributor']}",
            "master": f"{row['master']} ({row['pt'] or row['term']})",
            "expected": "manter o nome preservado (EN ou PT do glossário)",
            "window": row["window"], "message": row["master_text"]})

    # Scripts inesperados / resíduos em inglês
    for row in checks["unexpected_scripts"]["rows"]:
        label = " · ".join(
            f"{name}: {''.join(chars[:8])}" for name, chars in row["scripts"].items())
        findings.append({
            "group": "scripts", "track": "", "uuid": row["uuid"],
            "display": label, "master": "",
            "expected": "sem caracteres de script inesperado",
            "window": row["window"], "message": row["window"]})
    for row in checks["english_residues"]["rows"]:
        findings.append({
            "group": "residues", "track": "", "uuid": row["uuid"],
            "display": ", ".join(row["hits"]), "master": "",
            "expected": "sem resíduo em inglês fora do glossário",
            "window": row["window"], "message": row["window"]})

    # UI composta
    for row in composed:
        masters = " · ".join(f"{t}: {v}" for t, v in row["masters"].items())
        findings.append({
            "group": "composed", "track": row.get("track", ""),
            "uuid": row["uuid"], "display": row["contributor"],
            "master": masters, "expected": row["expected"],
            "window": f"EN: {row['en']} — {row['note']}", "message": row["note"]})

    # Gênero de personagem (Theodora)
    master_gender_sets = {
        t: {r["uuid"] for r in c.get("character_gender", {}).get("rows", [])}
        for t, c in master_checks.items()
    }
    for row in checks["character_gender"]["rows"]:
        status = " · ".join(
            f"{t}: {'falha' if row['uuid'] in master_gender_sets.get(t, set()) else 'ok'}"
            for t in sorted(master_checks))
        findings.append({
            "group": "gender", "track": "", "uuid": row["uuid"],
            "display": ", ".join(row["matches"]),
            "master": status,
            "expected": "concordância feminina (Theodora)",
            "window": row["window"], "message": row["window"]})

    order = {g: i for i, g in enumerate(GROUPS)}
    findings.sort(key=lambda f: (order.get(f["group"], 99), f["track"],
                                 f["uuid"], f["display"]))
    return findings


# ─────────────────────────────────────────────────────────────────────────────
# Comparação principal
# ─────────────────────────────────────────────────────────────────────────────

def _audit_summary(output_path: Path, en_path: Path, glossary_path,
                   delta_set: set, track=None) -> Dict[str, Any]:
    rep = wa.audit_output(output_path, en_path, glossary_path=glossary_path,
                          check_articles=False, track=track)
    suspects = [r for r in rep["rows"] if r["category"] == "suspect"]
    reasons = Counter(r["reason"] for r in suspects)
    failed = Counter(r["reason"] for r in rep["rows"] if r["category"] == "failed")
    return {
        "counts": dict(rep["counts"]),
        "suspect_reasons": dict(reasons),
        "failed_reasons": dict(failed),
        "suspect_delta": (sum(1 for r in suspects if r["uuid"] in delta_set)
                          if delta_set else None),
    }


def compare_paths(contributor_path: Path | str,
                  en_path: Path | str,
                  track_paths: Dict[str, Optional[Path]],
                  glossary_path: Optional[Path | str] = None,
                  previous_path: Optional[Path | str] = None,
                  delta_path: Optional[Path | str] = None) -> Dict[str, Any]:
    """Compara o pacote do colaborador com EN, masters e anterior (opcional).

    Somente leitura: recebe caminhos e nunca grava nada.
    """
    contributor_path = Path(contributor_path)
    en_path = Path(en_path)
    if not contributor_path.is_file():
        raise wp.ProjectError(
            f"Arquivo do colaborador não encontrado: {contributor_path}")
    if not en_path.is_file():
        raise wp.ProjectError(f"Input EN não encontrado: {en_path}")
    en_texts = _texts(wp.load_localization(en_path)["strings"])
    contrib_texts = _texts(wp.load_localization(contributor_path)["strings"])

    prev_texts: Optional[Dict[str, str]] = None
    prev_path: Optional[Path] = None
    if previous_path:
        prev_path = Path(previous_path)
        if not prev_path.is_file():
            raise wp.ProjectError(
                f"Arquivo do contribuinte anterior não encontrado: {prev_path}")
        prev_texts = _texts(wp.load_localization(prev_path)["strings"])

    master_texts: Dict[str, Dict[str, str]] = {}
    master_paths: Dict[str, Path] = {}
    for track, path in (track_paths or {}).items():
        if path is None:
            continue
        p = Path(path)
        if not p.is_file():
            raise wp.ProjectError(f"Master da trilha {track} não encontrado: {p}")
        master_paths[track] = p
        master_texts[track] = _texts(wp.load_localization(p)["strings"])
    if not master_texts:
        raise wp.ProjectError(
            "Nenhum master disponível para comparar (registre a Preservada "
            "e/ou a Completa).")

    delta_set: set = set()
    delta_summary = None
    if delta_path:
        dp = Path(delta_path)
        if not dp.is_file():
            raise wp.ProjectError(f"Delta não encontrado: {dp}")
        delta_texts = _texts(wp.load_localization(dp)["strings"])
        delta_set = set(delta_texts)
        delta_summary = {
            "path": str(dp),
            "total": len(delta_texts),
            "present": sum(1 for u in delta_set if u in contrib_texts),
            "translated": sum(
                1 for u in delta_set
                if contrib_texts.get(u, "").strip()
                and contrib_texts.get(u) != en_texts.get(u)),
            "identical_en": sum(
                1 for u in delta_set
                if contrib_texts.get(u, "").strip()
                and contrib_texts.get(u) == en_texts.get(u)),
            "missing": sum(1 for u in delta_set if u not in contrib_texts),
        }

    glossary_file = Path(glossary_path) if glossary_path else None
    gref = glossary_info(glossary_file)
    entries, preserved = gref["entries"], gref["preserved"]

    en_keys, c_keys = set(en_texts), set(contrib_texts)
    common = sorted(en_keys & c_keys)
    missing = en_keys - c_keys
    orphan = c_keys - en_keys
    shape: Dict[str, Any] = {
        "contributor_strings": len(contrib_texts),
        "en_strings": len(en_texts),
        "common": len(common),
        "missing": len(missing),
        "missing_nonempty": sum(1 for u in missing if en_texts[u].strip()),
        "orphan": len(orphan),
        "empty": sum(1 for u in common
                     if en_texts[u].strip() and not contrib_texts[u].strip()),
    }
    if prev_texts is not None:
        pk = set(prev_texts)
        shape["added_vs_previous"] = len(c_keys - pk)
        shape["removed_vs_previous"] = len(pk - c_keys)

    audit = _audit_summary(contributor_path, en_path, glossary_file, delta_set)

    tag_stats, tag_rows = _tag_analysis(en_texts, contrib_texts, common,
                                        delta_set, collect_rows=True)
    differences = _differences(en_texts, contrib_texts, master_texts, common,
                               delta_set, entries)
    glossary_stats = _glossary_preserved(en_texts, contrib_texts, master_texts,
                                         common, preserved, gref)
    contrib_checks = _collection_checks(en_texts, contrib_texts, common, gref)
    master_checks: Dict[str, Dict[str, Any]] = {}
    master_tags: Dict[str, Dict[str, Any]] = {}
    master_audit: Dict[str, Dict[str, Any]] = {}
    for track, texts in master_texts.items():
        m_common = sorted(en_keys.intersection(texts))
        m_checks = _collection_checks(en_texts, texts, m_common, gref)
        master_checks[track] = m_checks
        master_tags[track], _ = _tag_analysis(en_texts, texts, m_common, delta_set)
        try:
            master_audit[track] = _audit_summary(
                master_paths[track], en_path, glossary_file, delta_set, track=track)
        except Exception as exc:  # baseline nunca derruba a análise
            master_audit[track] = {"error": str(exc)}
    composed = _composed_ui(en_texts, contrib_texts, master_texts, common)

    report: Dict[str, Any] = {
        "contributor": str(contributor_path),
        "previous": str(prev_path) if prev_path else None,
        "input": str(en_path),
        "glossary": str(glossary_file) if glossary_file else None,
        "project": None,
        "delta": delta_summary,
        "shape": shape,
        "audit": audit,
        "tags": tag_stats,
        "differences": differences,
        "glossary_preserved": glossary_stats,
        "unexpected_scripts": {
            "contributor": contrib_checks["unexpected_scripts"],
            "masters": {t: {"strings": c["unexpected_scripts"]["strings"],
                            "counts": c["unexpected_scripts"]["counts"]}
                        for t, c in master_checks.items()},
        },
        "english_residues": {
            "contributor": contrib_checks["english_residues"],
            "masters": {t: {"strings": c["english_residues"]["strings"]}
                        for t, c in master_checks.items()},
        },
        "composed_ui": {"rows": composed},
        "character_gender": {
            "name": "Theodora",
            "contributor": contrib_checks["character_gender"],
            "masters": {t: {"strings": c["character_gender"]["strings"]}
                        for t, c in master_checks.items()},
        },
        "lineage": (_lineage(en_texts, contrib_texts, prev_texts, master_texts,
                             delta_set) if prev_texts is not None else None),
        "masters": {
            t: {"path": str(master_paths[t]), "audit": master_audit[t],
                "tags": master_tags[t],
                "character_gender_strings":
                    master_checks[t]["character_gender"]["strings"]}
            for t in master_texts
        },
    }
    findings = _build_findings(report, tag_rows, contrib_checks, glossary_stats,
                               composed, master_checks)
    counts = {g: 0 for g in GROUPS}
    for f in findings:
        counts[f["group"]] += 1
    report["counts"] = counts
    report["total_findings"] = len(findings)
    report["findings"] = findings
    return report


def _find_delta(project: wp.Project) -> Optional[Path]:
    folder = project.root / "patches"
    if not folder.is_dir():
        return None
    cands = [p for p in folder.glob("*_delta.json")
             if "ptbr" not in p.name.lower() and p.is_file()]
    return max(cands, key=lambda p: p.stat().st_mtime) if cands else None


def compare_project(project: wp.Project,
                    contributor_path: Path | str,
                    previous_path: Optional[Path | str] = None,
                    tracks: Optional[Iterable[str]] = None,
                    glossary_path: Optional[Path | str] = None,
                    delta_path: Optional[Path | str] = None) -> Dict[str, Any]:
    """Compara um colaborador com um Project existente. Somente leitura.

    O glossário local do projeto tem prioridade; o da raiz do repositório só
    é usado como fallback (``w40k_preflight.resolve_glossary_path``). O
    ``project.json`` e os masters nunca são gravados.
    """
    en_path = project.input_path()
    if en_path is None or not en_path.is_file():
        raise wp.ProjectError(
            "Input EN não registrado/encontrado no projeto — necessário para "
            "a comparação com o colaborador.")
    selected = list(tracks) if tracks else list(TRACKS)
    track_paths: Dict[str, Optional[Path]] = {}
    for track in selected:
        tp = project.track_path(track)
        if tp is not None and tp.is_file():
            track_paths[track] = tp
    if not track_paths:
        raise wp.ProjectError(
            "Nenhum master disponível para comparar (registre a Preservada "
            "e/ou a Completa).")
    if glossary_path is None:
        glossary_path = pf.resolve_glossary_path(project, repo_root=REPO_ROOT)
    if delta_path is None:
        delta_path = _find_delta(project)
    report = compare_paths(contributor_path, en_path, track_paths,
                           glossary_path=glossary_path,
                           previous_path=previous_path,
                           delta_path=delta_path)
    report["project"] = str(project.root)
    return report


# ─────────────────────────────────────────────────────────────────────────────
# Relatório textual / CLI
# ─────────────────────────────────────────────────────────────────────────────

def _track_label(track: str) -> str:
    return {wp.TRACK_PRESERVED: "Preservada", wp.TRACK_FULL: "Completa"}.get(
        track, track)


def _source_label(path: str) -> str:
    p = Path(path)
    return f"{p.parent.name}/{p.name}" if p.parent.name else p.name


def _compact_summary(report: Dict[str, Any]) -> List[str]:
    sh = report["shape"]
    lines = [f"Colaborador: {_source_label(report['contributor'])} · "
             f"comuns={sh['common']} · faltando={sh['missing']} "
             f"(não vazios={sh['missing_nonempty']}) · órfãos={sh['orphan']} · "
             f"PT vazio={sh['empty']}"]
    if report.get("previous"):
        lines.append(f"Contribuinte anterior: {_source_label(report['previous'])} "
                     f"· edições próprias={report['lineage']['own_edits']}")
    a = report["audit"]
    c = a["counts"]
    reasons = ", ".join(f"{k}={v}" for k, v in
                        sorted(a["suspect_reasons"].items()))
    lines.append(
        f"Auditoria: falhas={c['failed']} · idênticas={c['identical']} "
        f"(legítimas={c.get('identical_legit', 0)}) · suspeitas={c['suspect']}"
        + (f" ({reasons})" if reasons else ""))
    t = report["tags"]
    lines.append(
        f"Tags: divergentes={t['divergent']} (delta={t['divergent_delta']}) · "
        f"perdas={t['lost_strings']} {t['lost']} · mf extra isolado="
        f"{t['intentional_extra_mf']['strings']} · destinos alterados="
        f"{t['changed_destinations']['strings']} · placeholders vazados="
        f"{t['placeholder_leaks']['strings']}")
    for track, diff in report["differences"].items():
        lines.append(
            f"Diferenças [{_track_label(track)}]: iguais={diff['equal']} · "
            f"redação={diff['wording']} · colab EN/nós PT="
            f"{diff['contributor_en_master_pt']} · colab PT/nós EN="
            f"{diff['contributor_pt_master_en']}")
    g = report["glossary_preserved"]
    lines.append(
        f"Glossário (nomes preservados): colaborador mantém="
        f"{g['contributor']['kept']}, ausentes={g['contributor']['dropped']}"
        + "".join(
            f" · [{_track_label(t)}] mantém={m['kept']}, ausentes={m['dropped']}"
            for t, m in g["masters"].items()))
    lines.append(
        f"Scripts inesperados={report['unexpected_scripts']['contributor']['strings']} · "
        f"resíduos em inglês={report['english_residues']['contributor']['strings']} · "
        f"UI composta={len(report['composed_ui']['rows'])} · "
        f"gênero Theodora={report['character_gender']['contributor']['strings']}")
    if report.get("lineage"):
        lin = report["lineage"]
        lines.append(
            f"Anterior: traduzidas={lin['translated']} · restauradas ao EN="
            f"{lin['restored']} · reescritas={lin['reworded']} · tags corrigidas="
            f"{lin['tag_fixed']}, introduzidas={lin['tag_introduced']} · "
            f"divergentes antes={lin['divergent_previous']}, "
            f"depois={lin['divergent_contributor']}")
    lines.append(f"Achados: {report['total_findings']} (" + ", ".join(
        f"{GROUP_NAMES_PT[k]}={v}" for k, v in report["counts"].items()) + ")")
    return lines


def summary_lines(report: Dict[str, Any],
                  compact: bool = False) -> List[str]:
    if compact:
        return _compact_summary(report)
    sh = report["shape"]
    lines: List[str] = []
    lines.append(
        f"Colaborador: {_source_label(report['contributor'])} · "
        f"{sh['contributor_strings']} strings · comuns ao EN={sh['common']} · "
        f"faltando={sh['missing']} (não vazios={sh['missing_nonempty']}) · "
        f"órfãos={sh['orphan']} · PT vazio={sh['empty']}")
    if report.get("previous"):
        lines.append(f"Contribuinte anterior: {_source_label(report['previous'])} "
                     f"(edições próprias={report['lineage']['own_edits']})")
    lines.append(f"Glossário: {report.get('glossary') or '(não encontrado)'}")
    if report.get("delta"):
        d = report["delta"]
        lines.append(
            f"Delta: {d['total']} strings · presentes={d['present']} · "
            f"traduzidas={d['translated']} · idênticas ao EN={d['identical_en']}"
            f" · faltando={d['missing']}")
    a = report["audit"]
    c = a["counts"]
    reasons = ", ".join(f"{k}={v}" for k, v in
                        sorted(a["suspect_reasons"].items()))
    delta_s = (f" · suspeitas no delta={a['suspect_delta']}"
               if a.get("suspect_delta") is not None else "")
    lines.append(
        f"Auditoria: falhas={c['failed']} · idênticas={c['identical']} "
        f"(legítimas={c.get('identical_legit', 0)}) · suspeitas={c['suspect']}"
        + (f" ({reasons})" if reasons else "") + delta_s)
    t = report["tags"]
    lines.append(
        f"Tags: divergentes={t['divergent']} strings (delta={t['divergent_delta']}) · "
        f"perdas={t['lost_strings']} {t['lost']} · extras={t['extra_strings']} "
        f"{t['extra']} · estruturais={t['structural_strings']} · "
        f"placeholders vazados={t['placeholder_leaks']['strings']}")
    im = t["intentional_extra_mf"]
    lines.append(
        f"mf extra isolado: {im['strings']} strings (delta={im['delta_strings']})"
        + (f" — {_fmt_counter(im['tags'])}" if im["tags"] else ""))
    if t["other_extra_mf"]["strings"]:
        lines.append(f"mf extra fora do padrão intencional: "
                     f"{t['other_extra_mf']['strings']} strings "
                     f"{_fmt_counter(t['other_extra_mf']['tags'])}")
    d = t["changed_destinations"]
    lines.append(f"Destinos de link alterados: {d['strings']} strings "
                 f"(delta={d['delta_strings']})")
    for track, diff in report["differences"].items():
        lines.append(
            f"Diferenças vs master [{_track_label(track)}]: iguais={diff['equal']} · "
            f"redação={diff['wording']} · colaborador EN/nós PT="
            f"{diff['contributor_en_master_pt']} · colaborador PT/nós EN="
            f"{diff['contributor_pt_master_en']}")
        if diff["triage"]:
            lines.append("  triagem EN: " + ", ".join(
                f"{TRIAGE_NAMES_PT.get(k, k)}={v}"
                for k, v in sorted(diff["triage"].items())))
        if diff["triage_reverse"]:
            lines.append("  triagem reversa: " + ", ".join(
                f"{TRIAGE_NAMES_PT.get(k, k)}={v}"
                for k, v in sorted(diff["triage_reverse"].items())))
    g = report["glossary_preserved"]
    lines.append(
        f"Glossário (nomes preservados): {g['terms']} termos · "
        f"{g['strings_with_terms']} strings com termo · "
        f"colaborador mantém={g['contributor']['kept']} "
        f"ausentes={g['contributor']['dropped']}")
    for track, m in g["masters"].items():
        lines.append(f"  [{_track_label(track)}] mantém={m['kept']} "
                     f"ausentes={m['dropped']}")
    s = report["unexpected_scripts"]["contributor"]
    lines.append(f"Scripts inesperados: {s['strings']} strings "
                 f"{s['counts'] or ''}".rstrip())
    lines.append("Resíduos em inglês: "
                 f"{report['english_residues']['contributor']['strings']} strings")
    lines.append(f"UI composta: {len(report['composed_ui']['rows'])} divergência(s)")
    lines.append("Gênero (Theodora): "
                 f"{report['character_gender']['contributor']['strings']} strings")
    if report.get("lineage"):
        lin = report["lineage"]
        lines.append(
            f"Contribuinte anterior: edições próprias={lin['own_edits']} "
            f"(traduzidas={lin['translated']}, restauradas ao EN={lin['restored']}, "
            f"reescritas={lin['reworded']}; no delta={lin['delta_edits']}) · "
            f"tags corrigidas={lin['tag_fixed']}, introduzidas={lin['tag_introduced']}"
            f" · divergentes antes={lin['divergent_previous']}, "
            f"depois={lin['divergent_contributor']} · "
            "iguais ao nosso master: " + ", ".join(
                f"{_track_label(t)}={v}" for t, v in lin["match_masters"].items()))
    lines.append(f"Achados: {report['total_findings']} (" + ", ".join(
        f"{GROUP_NAMES_PT[k]}={v}" for k, v in report["counts"].items()) + ")")
    return lines


def format_report(report: Dict[str, Any], limit: int = 0) -> str:
    lines = ["=== Comparação de colaborador (somente leitura) ==="]
    if report.get("project"):
        lines.append(f"Projeto: {report['project']}")
    lines.extend(summary_lines(report))
    findings = report["findings"]
    shown = findings if not limit else findings[:limit]
    if shown:
        lines.append("--- Achados ---")
    for f in shown:
        track = _track_label(f["track"]) if f["track"] else "—"
        lines.append(f"  [{track}] {f['group']} · {f['uuid'][:8]} · "
                     f"{f['display']} → {f['expected']}")
        if f.get("window"):
            lines.append(f"      {f['window'][:200]}")
    if limit and len(findings) > limit:
        lines.append(f"  … +{len(findings) - limit} achados "
                     "(use --json para a lista completa)")
    lines.append("Diagnóstico apenas informativo — não grava nada e não "
                 "bloqueia a release.")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Comparação read-only de um pacote de colaborador "
                    "(enGB.json externo) com o projeto.")
    ap.add_argument("--project", "-p", default=None,
                    help="Caminho do projeto (project.json)")
    ap.add_argument("--input", default=None,
                    help="EN alternativo (com --preserved/--full)")
    ap.add_argument("--preserved", default=None, help="Master da trilha Preservada")
    ap.add_argument("--full", default=None, help="Master da trilha Completa")
    ap.add_argument("--contributor", "-c", required=True,
                    help="enGB.json externo do colaborador (nunca é importado)")
    ap.add_argument("--previous", default=None,
                    help="(opcional) pacote anterior do mesmo colaborador")
    ap.add_argument("--glossary", "-g", default=None,
                    help="glossary.json (padrão: o local do projeto, depois o da raiz)")
    ap.add_argument("--delta", default=None,
                    help="(opcional) delta EN; padrão no projeto: o mais novo em patches/")
    ap.add_argument("--track", choices=("both", "preserved", "full"),
                    default="both")
    ap.add_argument("--group", choices=GROUPS, help="Filtrar achados por grupo")
    ap.add_argument("--json", action="store_true", help="Saída JSON completa")
    ap.add_argument("--limit", type=int, default=0,
                    help="Limitar linhas de achados impressas (0 = todas)")
    args = ap.parse_args(argv)

    try:
        tracks = None if args.track == "both" else [args.track]
        if args.project:
            project = wp.Project.open(args.project, read_only=True)
            report = compare_project(
                project, args.contributor,
                previous_path=args.previous,
                tracks=tracks,
                glossary_path=Path(args.glossary) if args.glossary else None,
                delta_path=Path(args.delta) if args.delta else None)
        elif args.input and (args.preserved or args.full):
            tp: Dict[str, Optional[Path]] = {}
            if args.preserved:
                tp[wp.TRACK_PRESERVED] = Path(args.preserved)
            if args.full:
                tp[wp.TRACK_FULL] = Path(args.full)
            if tracks is not None:
                tp = {k: v for k, v in tp.items() if k in tracks}
            report = compare_paths(
                args.contributor, args.input, tp,
                glossary_path=Path(args.glossary) if args.glossary else None,
                previous_path=args.previous,
                delta_path=Path(args.delta) if args.delta else None)
        else:
            ap.error("informe --project OU --input com --preserved/--full")
            return 2
    except (wp.ProjectError, OSError, ValueError) as exc:
        print(f"ERRO: {exc}", file=sys.stderr)
        return 1

    if args.group:
        report["findings"] = [f for f in report["findings"]
                              if f["group"] == args.group]
        report["total_findings"] = len(report["findings"])
        report["counts"] = {g: (v if g == args.group else 0)
                            for g, v in report["counts"].items()}

    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report, limit=args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
