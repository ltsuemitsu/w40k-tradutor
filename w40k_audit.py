"""W40K Translator — Corrigir & Auditar + gate de release (Fase 4, sem Qt).

Lógica da jornada ② (auditoria) e do gate da jornada ③ (§4.2/§4.3):

  - audit_output: classifica o output em Falhas / Idênticas / Suspeitas
    reusando scripts/audit_translation.py (import direto) + varredura
    extra de placeholders vazados ($TERM4$, §TAGn§, [[W40KTn]], [[W40KGn]],
    tag de gênero com lado EN ou malformada, PT vazio, termo travado perdido)
  - run_audit: grava o relatório em audit/ e atualiza project.json
    (state.audits[trilha] por trilha + last_audit = mais recente)
  - write_retry_uuids / build_retry_args: export de UUIDs e comando do
    engine (--retranslate-map) para retraduzir só os selecionados
  - mark_for_retry / merge_with_backup: backup em backups/ + escrita
    atômica, seguindo a semântica do merge.py
  - release_gate_decision: função pura do gate de publicação
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import w40k_preflight as _pf
import w40k_project as wp
import w40k_settings as _settings
import w40k_gender as gender_qa

REPO_ROOT = Path(__file__).resolve().parent

CATEGORIES = ("failed", "identical", "suspect")
CATEGORY_NAMES_PT = {
    "failed": "Falhas (erros de API)",
    "identical": "Idênticas (EN = PT)",
    "suspect": "Suspeitas (placeholders/tags/meio-tradução)",
}


def _profile_run_flags(model: str) -> List[str]:
    """-w/--save-every do perfil EFETIVO (overrides das Configurações).

    Sem flags explícitas o engine auto-resolve pelos padrões de CÓDIGO de
    model_profiles e ignora os overrides do usuário em w40k_settings.
    """
    _rid, prof = _settings.resolve_effective_profile(model)
    workers = int(prof.get("workers") or 3)
    save_every = max(1, int(prof.get("save_every") or 5))
    return ["-w", str(workers), "--save-every", str(save_every)]

# Placeholders/artefatos que NUNCA deveriam aparecer no PT final.
# (Tags {mf|a|b} NÃO entram aqui: a tag localizada {mf|soldado|soldada} é o
# resultado correto — ela era 2.748 das 2.757 "suspeitas" do RT Preserved.
# O que é flaggado é tag de gênero com lado em INGLÊS ou malformada, abaixo.)
_LEAK_RES = [
    re.compile(r"§TAG\d+§"),
    re.compile(r"§TERM\d+§"),
    re.compile(r"\$TERM\d+\$"),
    re.compile(r"\$TAG\d+\$"),
    re.compile(r"\[\[W40KT\d+\]\]"),
    re.compile(r"\[\[W40KG\d+\]\]"),
]
_MF_ANY_RE = re.compile(r"\{(?:rt_)?mf\|[^{}]*\}?", re.IGNORECASE)
_MF_FULL_RE = re.compile(r"^\{(?:rt_)?mf\|([^{}|]*)\|([^{}|]*)\}$",
                        re.IGNORECASE)  # lados podem ser vazios
_MF_TAG_RE = re.compile(r"\{(?:rt_)?mf\|[^{}]*\}", re.IGNORECASE)  # só completas
_MF_EN_PAIRS: Optional[set] = None


def _mf_en_pairs() -> set:
    """Pares (a, b) em inglês que o motor sabe localizar — se a tag final ainda
    tem um desses, o LLM entregou a tag sem traduzir (ou o par não está na
    tabela do motor)."""
    global _MF_EN_PAIRS
    if _MF_EN_PAIRS is None:
        pairs = set()
        try:
            import tradutor  # noqa: WPS433 — lazy: só a auditoria precisa
            for a, b in tradutor._MF_PAIR_MAP:
                pairs.add((str(a).lower(), str(b).lower()))
        except Exception:
            pairs = set()
        _MF_EN_PAIRS = pairs
    return _MF_EN_PAIRS


def gender_tag_issues(pt: str) -> List[str]:
    """Problemas com tags de gênero no PT final."""
    issues: List[str] = []
    for m in _MF_ANY_RE.finditer(pt):
        tok = m.group(0)
        full = _MF_FULL_RE.match(tok)
        if full is None:
            issues.append("gender_tag_quebrada")
            continue
        pair = (full.group(1).strip().lower(), full.group(2).strip().lower())
        if pair in _mf_en_pairs():
            issues.append("gender_tag_en")
    return sorted(set(issues))


def _identical_is_legit(en: str) -> bool:
    """EN == PT é legítimo quando não há o que traduzir: sem letras, só
    markup/números, siglas, ou nome próprio (≤ 3 palavras, todas com inicial
    maiúscula — 'Rogue Trader', 'Koronus Expanse', 'Aeldari')."""
    s = re.sub(r"<[^>]*>|\{[^}]*\}", " ", en).strip()
    if not re.search(r"[A-Za-zÀ-ÿ]", s):
        return True
    if len(s) <= 3:
        return True
    words = re.findall(r"[A-Za-zÀ-ÿ']+", s)
    if not words:
        return True
    if len(words) <= 3 and all(w[0].isupper() for w in words):
        return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Import do script de auditoria do engine (sem modificá-lo)
# ─────────────────────────────────────────────────────────────────────────────

def _load_audit_script():
    """Importa scripts/audit_translation.py pelo caminho (scripts/ não é
    pacote). None se indisponível."""
    script = REPO_ROOT / "scripts" / "audit_translation.py"
    if not script.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            "w40k_audit_translation", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Auditoria
# ─────────────────────────────────────────────────────────────────────────────

_PRESERVE_CACHE: Dict[tuple, Any] = {}


def _preserve_pattern(glossary_path: Optional[Path]):
    """Regex dos termos COM preserve do glossário do projeto (mesma regra do
    motor). Na trilha Preservada esses termos ficam em EN por decisão de
    projeto — não podem contar como 'meio traduzido'."""
    if glossary_path is None or not Path(glossary_path).is_file():
        return None
    key = (str(glossary_path), Path(glossary_path).stat().st_mtime_ns)  # cache por conteúdo
    if key not in _PRESERVE_CACHE:
        try:
            import tradutor  # noqa: WPS433 — lazy
            sg = tradutor.SmartGlossary(str(glossary_path), preserve_mode="preserve")
            _PRESERVE_CACHE[key] = sg._combined_pattern
        except Exception:
            _PRESERVE_CACHE[key] = None
    return _PRESERVE_CACHE[key]


def _english_hits_outside_terms(module, pt: str, preserve_pattern) -> List[str]:
    hits = [h.group(0) for h in module._EN_INDICATORS.finditer(pt.lower())]
    if not hits or preserve_pattern is None:
        return hits
    inside = set()
    for m in preserve_pattern.finditer(pt):
        for w in re.findall(r"[a-z']+", m.group(0).lower()):
            inside.add(w)
    return [h for h in hits if h not in inside]


def audit_output(output_path: Path, input_path: Path,
                 glossary_path: Optional[Path] = None,
                 check_articles: bool = False, *, track: Optional[str] = None) -> Dict[str, Any]:
    """Audita um output contra o input EN.

    glossary_path (opcional): termos com preserve ficam em EN na trilha
    Preservada por decisão de projeto — a heurística 'meio traduzido' do
    script ignora palavras-inglês que estejam DENTRO de um desses termos
    (1.914 dos 1.920 'suspeitos' do RT Preserved eram isso).

    check_articles (trilha Completa): artigo maiúsculo no meio da frase
    ("Anais de O Império", herança do par antigo "the X → O X") é Suspeita
    com reason 'artigo_maiusculo' — repara com repair_full_articles.

    Retorna {"rows": [{uuid, category, reason, en, pt, legit}], "counts":
    {failed, identical, identical_legit, suspect}, "total": N}. Levanta
    ProjectError (PT-BR) quando os arquivos faltam ou o script falha.
    """
    output_path = Path(output_path)
    input_path = Path(input_path)
    if not output_path.is_file():
        raise wp.ProjectError(f"Output não encontrado: {output_path.name}")
    if not input_path.is_file():
        raise wp.ProjectError(
            "O input/enGB.json é necessário para comparar EN × PT na "
            "auditoria.")

    pt_data = wp.load_localization(output_path)
    en_data = wp.load_localization(input_path)
    pt_strings = pt_data["strings"]
    en_strings = en_data["strings"]

    module = _load_audit_script()
    if module is None:
        raise wp.ProjectError(
            "scripts/audit_translation.py não pôde ser carregado.")
    raw = module.audit_strings(pt_data, en_data)
    preserve_pattern = _preserve_pattern(glossary_path)
    # A build label may also be a quest or a map name. No global term lock.
    labels = {}
    if track == wp.TRACK_PRESERVED and glossary_path:
        import w40k_glossary as gl
        reviewed = gl.load_glossary(Path(glossary_path)).get('preserved_labels')
        if isinstance(reviewed, dict):
            labels = reviewed

    rows: List[Dict[str, Any]] = []
    flagged = set()

    def _texts(uuid: str) -> Tuple[str, str]:
        en = (en_strings.get(uuid) or {}).get("Text", "")
        pt = (pt_strings.get(uuid) or {}).get("Text", "")
        return en, pt

    def _add(uuid: str, category: str, reason: str) -> None:
        en, pt = _texts(uuid)
        rows.append({"uuid": uuid, "category": category, "reason": reason,
                     "en": en, "pt": pt,
                     "legit": category == "identical" and (
                         _identical_is_legit(en) or labels.get(uuid) == en == pt)})
        flagged.add(uuid)

    # O script agrupa "identical_to_en" dentro de "failed" — separar aqui
    # nas três categorias do design (Falhas / Idênticas / Suspeitas).
    for item in raw.get("failed", []):
        uuid = item["uuid"]
        _add(uuid, "identical" if item.get("reason") == "identical_to_en"
             else "failed", item.get("reason", ""))

    for item in raw.get("suspect", []):
        uuid = item["uuid"]
        if uuid in flagged:
            continue
        reason = item.get("reason", "")
        if reason in ("half_translated", "looks_untranslated"):
            # Termos com preserve ficam em EN na trilha Preservada por decisão
            # de projeto: desconta as palavras-inglês que estão DENTRO deles.
            _, pt = _texts(uuid)
            remaining = _english_hits_outside_terms(module, pt, preserve_pattern)
            need = 3 if reason == "looks_untranslated" else 2
            if len(remaining) < need:
                continue
        _add(uuid, "suspect", reason)

    # Varredura extra do design: placeholders/tags vazados no PT final,
    # PT vazio sem _failed (falso negativo do script) e termo travado que o
    # LLM descartou (_term_dropped, marcado pelo motor).
    for uuid, entry in pt_strings.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("_skipped") or entry.get("_preserved"):
            continue
        pt = (entry.get("Text") or "")
        en, _ = _texts(uuid)
        if entry.get("_term_dropped"):
            # falha real: sobrepõe qualquer suspeita que o script já tenha posto
            rows[:] = [r for r in rows if r["uuid"] != uuid]
            flagged.discard(uuid)
            _add(uuid, "failed", "termo_perdido")
            continue
        if uuid in flagged:
            continue
        if not pt.strip():
            if en.strip() and not entry.get("_failed"):
                _add(uuid, "failed", "pt_vazio")
            continue
        leaks = [rx.pattern for rx in _LEAK_RES if rx.search(pt)]
        if leaks:
            _add(uuid, "suspect", "placeholder_vazou")
            continue
        if check_articles and _mid_sentence_cap_article(pt):
            _add(uuid, "suspect", "artigo_maiusculo")
            continue
        # Tag {mf|a|b} IGUAL à do EN = lados não traduzidos ('{mf||wo}' de
        # 'lay{mf||wo}man' virou 'leigo{mf||wo}' → 'leigowo' no jogo).
        en_tags = set(_MF_TAG_RE.findall(en))
        if en_tags and any(gender_qa.copied_pair(en, pt, match)
                           for match in _MF_TAG_RE.finditer(pt)):
            _add(uuid, "suspect", "gender_tag_en")
            continue
        for issue in gender_tag_issues(pt):
            _add(uuid, "suspect", issue)
            break

    counts = {cat: sum(1 for r in rows if r["category"] == cat)
              for cat in CATEGORIES}
    counts["identical_legit"] = sum(
        1 for r in rows if r["category"] == "identical" and r.get("legit"))
    return {"rows": rows, "counts": counts, "total": len(pt_strings)}


def audit_entry_for(project: wp.Project, track: str) -> Optional[Dict[str, Any]]:
    """Resultado da última auditoria DESTA trilha (state.audits[track]); cai
    para o last_audit legado (sem trilha) quando só ele existe."""
    audits = project.state.get("audits") or {}
    if isinstance(audits, dict) and isinstance(audits.get(track), dict):
        return audits[track]
    legacy = project.state.get("last_audit")
    return legacy if isinstance(legacy, dict) else None


def run_audit(project: wp.Project, track: str) -> Dict[str, Any]:
    """Audita a trilha, grava audit/<data>_audit_<trilha>.json e atualiza
    project.json: state.audits[<trilha>] (o gate lê por trilha — antes havia
    UM slot por projeto e auditar a Preservada apagava as falhas da Completa)
    e state.last_audit (resumo da mais recente, compat)."""
    input_path = project.input_path()
    if input_path is None:
        raise wp.ProjectError("Nenhum input registrado no projeto.")
    output = project.track_path(track)
    if output is None:
        raise wp.ProjectError(
            f"Nenhum master registrado para a trilha {track}.")
    report = audit_output(output, input_path,
                          _pf.resolve_glossary_path(project, repo_root=REPO_ROOT),
                          check_articles=(track == wp.TRACK_FULL), track=track)
    report["track"] = track
    report["date"] = datetime.now().isoformat(timespec="milliseconds")

    audit_dir = project.root / "audit"
    try:
        audit_dir.mkdir(exist_ok=True)
        report_path = audit_dir / f"{date.today().isoformat()}_audit_{track}.json"
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    except OSError as exc:
        raise wp.ProjectError(f"Não foi possível gravar o relatório: {exc}")

    entry = {
        "track": track,
        "date": report["date"],
        "failed": report["counts"]["failed"],
        "identical": report["counts"]["identical"],
        "identical_legit": report["counts"].get("identical_legit", 0),
        "suspect": report["counts"]["suspect"],
    }
    audits = project.state.get("audits")
    if not isinstance(audits, dict):
        audits = {}
    audits[track] = entry
    project.state["audits"] = audits
    project.state["last_audit"] = entry
    project.save()
    report["report_path"] = report_path
    return report


# ─────────────────────────────────────────────────────────────────────────────
# Retradução dos selecionados
# ─────────────────────────────────────────────────────────────────────────────

def write_retry_uuids(project: wp.Project, uuids: List[str]) -> Path:
    """Grava audit/<data>_retry_uuids.json (lista simples de UUIDs — formato
    aceito pelo --retranslate-map do engine)."""
    if not uuids:
        raise wp.ProjectError("Nenhum UUID selecionado para retraduzir.")
    audit_dir = project.root / "audit"
    try:
        audit_dir.mkdir(exist_ok=True)
    except OSError as exc:
        raise wp.ProjectError(f"Não foi possível criar audit/: {exc}")
    path = audit_dir / f"{date.today().isoformat()}_retry_uuids.json"
    if path.exists():
        path = audit_dir / (
            f"{datetime.now().strftime('%Y-%m-%d_%H%M%S')}_retry_uuids.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(sorted(uuids), fh, indent=2)
    except OSError as exc:
        raise wp.ProjectError(f"Não foi possível gravar os UUIDs: {exc}")
    return path


def build_retry_args(tradutor_py: Path, project: wp.Project, track: str,
                     retry_file: Path, model: str,
                     glossary_path: Optional[Path]) -> List[str]:
    """Comando do engine para retraduzir SÓ os UUIDs exportados.

    --mode preserve na trilha Preservada; --mode complete na Completa
    (100% PT). --resume mantém o resto do output intacto.
    """
    mode = "preserve" if track == wp.TRACK_PRESERVED else "complete"
    args = [
        str(tradutor_py),
        "-i", str(project.input_path()),
        "-o", str(project.track_target(track)),
        "--mode", mode,
        "--resume",
        "--retranslate-map", str(retry_file),
        "--model", model,
    ]
    args += _profile_run_flags(model)
    if track == wp.TRACK_PRESERVED:
        args += ["--preserve-map",
                 str(project.root / "patches" / "preserve_map.json")]
    if glossary_path is not None:
        args += ["-g", str(glossary_path)]
    return args


# ─────────────────────────────────────────────────────────────────────────────
# Merge com backup (semântica do merge.py, backups/ do projeto)
# ─────────────────────────────────────────────────────────────────────────────

def _atomic_write_json(data: Any, path: Path) -> None:
    """Escrita atômica (tmp + move), como o atomic_save do engine."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        shutil.move(str(tmp), str(path))
    except OSError as exc:
        raise wp.ProjectError(f"Falha ao gravar {path.name}: {exc}")


def backup_output(project: wp.Project, output_path: Path) -> Path:
    """Copia o output para backups/<datahora>_pre-merge_<nome>.json."""
    backups_dir = project.root / "backups"
    try:
        backups_dir.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        dest = backups_dir / f"{stamp}_pre-merge_{output_path.name}"
        shutil.copy2(output_path, dest)
        return dest
    except OSError as exc:
        raise wp.ProjectError(f"Falha ao criar backup: {exc}")


def merge_with_backup(project: wp.Project, track: str,
                      updates: Dict[str, str]) -> Dict[str, Any]:
    """Aplica textos novos no output da trilha, com backup antes.

    Semântica do merge.py: ignora textos vazios, só grava se mudou, limpa
    a flag _failed das entradas corrigidas. Retorna {backup, changed}.
    """
    output_path = project.track_path(track)
    if output_path is None or not output_path.is_file():
        raise wp.ProjectError(
            f"Output não encontrado para a trilha {track}.")
    data = wp.load_localization(output_path)
    strings = data["strings"]

    todo = {k: v for k, v in updates.items()
            if k in strings and v and v.strip()}
    if not todo:
        raise wp.ProjectError("Nada para mesclar (textos vazios ou UUIDs "
                              "ausentes do output).")

    backup = backup_output(project, output_path)
    changed = 0
    for uuid, text in todo.items():
        entry = strings[uuid]
        if entry.get("Text") != text:
            entry["Text"] = text
            entry.pop("_failed", None)
            changed += 1
    if changed:
        _atomic_write_json(data, output_path)
    return {"backup": backup, "changed": changed}


def repair_preserved_articles(project: wp.Project, track: str = wp.TRACK_PRESERVED,
                              dry_run: bool = False) -> Dict[str, Any]:
    """Reparo GRÁTIS num master existente: ``the <termo preservado>`` →
    ``o/a <termo>`` (1.714 strings do RT Preserved saíram do LLM assim).

    O motor já aplica a mesma regra na tradução nova; isto conserta o que
    já está gravado. ``dry_run`` só conta. Gravação com backup em backups/
    e escrita atômica. Retorna {changed, backup, dry_run, examples}.
    """
    import tradutor  # lazy: o motor só é necessário aqui e no reparo

    gloss = _pf.resolve_glossary_path(project, repo_root=REPO_ROOT)
    if gloss is None:
        raise wp.ProjectError(
            "Glossário não encontrado — a regra do artigo precisa do glossário.")
    output = project.track_path(track)
    if output is None or not output.is_file():
        raise wp.ProjectError(
            f"Nenhum master registrado para a trilha {track}.")
    sg = tradutor.SmartGlossary(str(gloss), preserve_mode="preserve")
    if sg._combined_pattern is None:
        return {"changed": 0, "backup": None, "dry_run": dry_run, "examples": []}
    genders = dict(tradutor.ARTICLE_GENDERS)
    data = wp.load_localization(output)
    inp = project.input_path()
    src = wp.load_localization(inp)["strings"] if inp is not None else {}
    changed = 0
    examples: List[Tuple[str, str, str]] = []
    for uuid, entry in data["strings"].items():
        if not isinstance(entry, dict) or entry.get("_skipped") or entry.get("_preserved"):
            continue
        old = entry.get("Text") or ""
        en_entry = src.get(uuid)
        en = (en_entry.get("Text") or "") if isinstance(en_entry, dict) else ""
        if old.strip() and old.strip() == en.strip():
            # string mantida idêntica ao EN (nome EN preservado): o "the" é
            # inglês de verdade — não é o "the <termo>" do LLM a corrigir.
            continue
        new = tradutor.fix_articles_before_terms(old, sg._combined_pattern, genders)
        # "do o God-Emperor" (LLM mistura contração PT + artigo) → "do God-Emperor"
        new = tradutor.fix_double_articles(new, sg._combined_pattern, genders)
        if new != old:
            changed += 1
            if len(examples) < 8:
                examples.append((uuid, old[:120], new[:120]))
            if not dry_run:
                entry["Text"] = new
    backup = None
    if changed and not dry_run:
        backup = project._backup_existing(output, "articles")
        _atomic_write_json(data, output)
    return {"changed": changed, "backup": backup, "dry_run": dry_run,
            "examples": examples}


_TAG_BODY_RE = re.compile(r"\{[^{}]*\}")


def repair_full_tags(project: wp.Project, dry_run: bool = False) -> Dict[str, Any]:
    """Reparo cirúrgico da Completa: nas strings cujos tokens ``{...}`` diferem
    da Preservada (fullize antigo traduziu o corpo de ``Encyclopedia:``/``ib:``),
    restaura os tokens da Preservada posição a posição, sem tocar no texto.

    Re-fullize inteiro NÃO serve aqui: o glossário atual não contém os pares
    que geraram a Completa (re-fullize do RT derruba 'O Imperador' ×2.256 para
    106 e cria 4.548 'the Emperor'). ``dry_run`` só conta.
    """
    pres_path = project.track_path(wp.TRACK_PRESERVED)
    full_path = project.track_path(wp.TRACK_FULL)
    if pres_path is None or full_path is None or not full_path.is_file():
        raise wp.ProjectError("Preservada e Completa precisam existir para o reparo de tags.")
    pres = wp.load_localization(pres_path)
    full = wp.load_localization(full_path)

    def _localized(tok: str) -> bool:
        # {mf|a|b} / {rt_mf|a|b} / {nc|a|b} têm lados traduzidos POR TRILHA
        # (na Completa o fullize traduz os lados de nc de forma independente):
        # o token da Completa é o dela, nunca é "restaurado" da Preservada.
        return bool(_MF_ANY_RE.match(tok)) or tok.lower().startswith("{nc|")

    def tokens(s: str) -> List[str]:
        return [t for t in _TAG_BODY_RE.findall(s or "") if not _localized(t)]

    changed, unaligned = 0, 0
    examples: List[Tuple[str, str, str]] = []
    for uuid, entry in full["strings"].items():
        if not isinstance(entry, dict) or entry.get("_skipped") or entry.get("_preserved"):
            continue
        src = pres["strings"].get(uuid)
        if not isinstance(src, dict):
            continue
        want = tokens(src.get("Text") or "")
        text = entry.get("Text") or ""
        have = tokens(text)
        if want == have:
            continue
        if len(want) != len(have):
            unaligned += 1
            continue
        out, pos, k = [], 0, 0
        for m in _TAG_BODY_RE.finditer(text):
            out.append(text[pos:m.start()])
            tok = m.group(0)
            if _localized(tok):
                out.append(tok)          # {mf|a|b} / {nc|a|b} localizados são corretos na Completa
            else:
                out.append(want[k])      # token da Preservada, posição a posição
                k += 1
            pos = m.end()
        out.append(text[pos:])
        new = "".join(out)
        if new == text:
            continue
        changed += 1
        if len(examples) < 8:
            examples.append((uuid, text[:120], new[:120]))
        if not dry_run:
            entry["Text"] = new
    backup = None
    if changed and not dry_run:
        backup = project._backup_existing(full_path, "tags")
        _atomic_write_json(full, full_path)
    return {"changed": changed, "backup": backup, "unaligned": unaligned,
            "dry_run": dry_run, "examples": examples}


# --- Reparo da Completa antiga: terminologia + artigos --------------------
# PO (2026-12-16): Arch-Militant = Arqui-Militante; Tech-Priest fica em EN.
_TERM_FIXES: List[Tuple["re.Pattern[str]", str]] = [
    (re.compile(r"\bArcont[ei]-Militant(?:e)?\b"), "Arqui-Militante"),
    (re.compile(r"\bArch-Militante\b"), "Arch-Militant"),
]
_TECH_HYBRID_RE = re.compile(
    r"\b(?:Tecnologia-(?:Sacerdot(?:e|es|isa|isas|ista)|Priests?e?|Padre)|"
    r"Tec-Sacerdotes?|Tech-Sacerdot(?:e|es|a|as|ista|istas)?|Tech-Padres?|"
    r"Sacerdotes?-o Tech|Sacerdotisa-The Tech|"
    # Lote parecer 2026-12-18: fullize legado verteu Tech-Priest como
    # "Sacerdote-a Tecnologia" (preposição quebrada) e "Sacerdote Tecnológico".
    # PO: Tech-Priest fica em EN nas duas trilhas.
    r"Sacerdotes?-a Tecnologia|Sacerdotisa-a Tecnologia|"
    r"Sacerdotes? Tecnol[óo]gicos?|Sacerdotisa Tecnol[óo]gica)\b")


def _tech_hybrid_repl(m: "re.Match[str]") -> str:
    plural = re.search(r"Sacerdotes|Sacerdotisas|Sacerdotistas|Priests|Padres|isas|istas", m.group(0))
    return "Tech-Priests" if plural else "Tech-Priest"


_TECH_ART_RE = re.compile(r"\b(a|as|da|das|na|nas|à|às|uma)\s+(Tech-Priests?)\b", re.IGNORECASE)
_TECH_ART_MAP = {"a": "o", "as": "os", "da": "do", "das": "dos", "na": "no", "nas": "nos",
                 "à": "ao", "às": "aos", "uma": "um"}


def _fix_tech_article(text: str) -> str:
    """Tech-Priest é masculino em PT ("o Tech-Priest") — corrige "A Tech-Priest"."""
    def repl(m: "re.Match[str]") -> str:
        art = _TECH_ART_MAP[m.group(1).lower()]
        return (art.capitalize() if m.group(1)[0].isupper() else art) + " " + m.group(2)
    return _TECH_ART_RE.sub(repl, text)


def _fix_terms_text(text: str) -> str:
    out, pos = [], 0
    for m in _TAG_BODY_RE.finditer(text or ""):
        out.append(_fix_tech_article(_TECH_HYBRID_RE.sub(_tech_hybrid_repl, (text or "")[pos:m.start()])))
        for pat, rep in _TERM_FIXES:
            out[-1] = pat.sub(rep, out[-1])
        out.append(m.group(0))
        pos = m.end()
    tail = (text or "")[pos:]
    tail = _fix_tech_article(_TECH_HYBRID_RE.sub(_tech_hybrid_repl, tail))
    for pat, rep in _TERM_FIXES:
        tail = pat.sub(rep, tail)
    out.append(tail)
    return "".join(out)


def repair_master_terms(project: wp.Project, track: str,
                        dry_run: bool = False) -> Dict[str, Any]:
    """Normaliza termos nas duas trilhas conforme decisões do PO: híbridos do
    Tech-Priest ("Tech-Sacerdote", "Tecnologia-Priest"…) → ``Tech-Priest(s)``
    em EN; "Arconte-Militant(e)" → ``Arqui-Militante``. Nunca toca ``{...}``.
    Idempotente; gravação com backup. Retorna {changed, backup, dry_run,
    examples, counts}."""
    output = project.track_path(track)
    if output is None or not output.is_file():
        raise wp.ProjectError(f"Nenhum master registrado para a trilha {track}.")
    data = wp.load_localization(output)
    changed = 0
    counts: Dict[str, int] = {}
    examples: List[Tuple[str, str, str]] = []
    for uuid, entry in data["strings"].items():
        if not isinstance(entry, dict) or entry.get("_skipped") or entry.get("_preserved"):
            continue
        old = entry.get("Text") or ""
        new = _fix_terms_text(old)
        if new == old:
            continue
        stripped = _strip_tags(old)
        for pat, _ in _TERM_FIXES:
            n = len(pat.findall(stripped))
            if n:
                counts[pat.pattern] = counts.get(pat.pattern, 0) + n
        n = len(_TECH_HYBRID_RE.findall(stripped))
        if n:
            counts["tech_hybrid"] = counts.get("tech_hybrid", 0) + n
        if _TAG_BODY_RE.findall(new) != _TAG_BODY_RE.findall(old):
            raise RuntimeError(f"Reparo de termos mexeu em tag na string {uuid}")
        changed += 1
        if len(examples) < 8:
            examples.append((uuid, old[:120], new[:120]))
        if not dry_run:
            entry["Text"] = new
    backup = None
    if changed and not dry_run:
        backup = project._backup_existing(output, "terms")
        _atomic_write_json(data, output)
    return {"changed": changed, "backup": backup, "dry_run": dry_run,
            "examples": examples, "counts": counts}


_R_CAP_ART = re.compile(r"(?<![\wÀ-ÿ])(O|A|Os|As)\s+(?=[A-ZÀ-Ý])")


def _pt_genders(glossary: Optional[Path]) -> Dict[str, str]:
    """PT (minúsculas) → gênero, a partir do glossário: ``gender`` explícito,
    senão artigo inicial da tradução, senão heurística do motor."""
    import tradutor
    if glossary is None:
        return {}
    sg = tradutor.SmartGlossary(str(glossary), preserve_mode="preserve")
    out: Dict[str, str] = {}
    for entry in sg.entries.values():
        if not isinstance(entry, dict):
            continue
        pt = str(entry.get("term_translated") or "").strip().lower()
        if not pt:
            continue
        g = tradutor.entry_gender(entry)
        m = re.match(r"^(o|a|os|as)\b", pt)
        if m:
            g = {"o": "m", "a": "f", "os": "mp", "as": "fp"}[m.group(1)]
            pt = pt[m.end():].strip()
        out[pt] = g
    return out


def fix_full_articles(text: str, pt_genders: Dict[str, str],
                      terms_pt: Optional["re.Pattern[str]"],
                      tag_spans: List[Tuple[int, int]]) -> str:
    """Repara artigos da Completa numa string (texto fora de ``{...}``):
    artigo dobrado/contração com o gênero do glossário ("de O Império" →
    "do Império", "do O Arqui-Militante" → "do Arqui-Militante", "A Adeptus
    Mechanicus" → "O Adeptus Mechanicus") e artigo maiúsculo no meio da
    frase em minúscula ("que O Imortal" → "que o Imortal"). Início de frase
    mantém a maiúscula. Idempotente."""
    import tradutor

    def in_tag(pos: int) -> bool:
        return any(a <= pos < b for a, b in tag_spans)

    def cap_repl(m: "re.Match[str]") -> str:
        if in_tag(m.start(1)):
            return m.group(0)
        g = tradutor._ART2_GENDER[m.group(1).lower()]
        if terms_pt is not None:
            tm = terms_pt.match(text, m.end(1))
            if tm:
                g = pt_genders.get(tm.group(0).lower(), g)
        art = tradutor._ARTICLES.get(g, "o")
        return (art.capitalize() if tradutor._at_sentence_start(text, m.start(1))
                else art) + " "

    out = _R_CAP_ART.sub(cap_repl, text)          # posições válidas em `text`
    return tradutor.fix_double_articles(out, terms_pt, pt_genders)


def repair_full_articles(project: wp.Project, dry_run: bool = False,
                         examples_max: int = 8) -> Dict[str, Any]:
    """Reparo da Completa antiga: 9 mil strings saíram do fullize antigo com
    par "the X → O X" e hoje têm artigo maiúsculo no meio da frase ("Anais de
    O Império", "Queimado por O Imperador") e gênero errado ("A Adeptus
    Mechanicus"). Nunca toca ``{...}`` (tokens conferidos por string).
    ``dry_run`` só conta. Retorna {changed, backup, dry_run, examples,
    remaining}."""
    gloss = _pf.resolve_glossary_path(project, repo_root=REPO_ROOT)
    import tradutor  # lazy: o motor só é necessário aqui e no reparo
    pt_genders = _pt_genders(gloss)
    terms_pt = tradutor._terms_pattern(tuple(sorted(pt_genders, key=len, reverse=True))) if pt_genders else None
    output = project.track_path(wp.TRACK_FULL)
    if output is None or not output.is_file():
        raise wp.ProjectError("Nenhum master registrado para a trilha completa.")
    data = wp.load_localization(output)
    changed = 0
    examples: List[Tuple[str, str, str]] = []
    for uuid, entry in data["strings"].items():
        if not isinstance(entry, dict) or entry.get("_skipped") or entry.get("_preserved"):
            continue
        old = entry.get("Text") or ""
        spans = [(m.start(), m.end()) for m in _TAG_BODY_RE.finditer(old)]
        new = fix_full_articles(old, pt_genders, terms_pt, spans)
        if new == old:
            continue
        if _TAG_BODY_RE.findall(new) != _TAG_BODY_RE.findall(old):
            raise RuntimeError(f"Reparo de artigos mexeu em tag na string {uuid}")
        changed += 1
        if len(examples) < examples_max:
            examples.append((uuid, old[:120], new[:120]))
        if not dry_run:
            entry["Text"] = new
    backup = None
    if changed and not dry_run:
        backup = project._backup_existing(output, "articles")
        _atomic_write_json(data, output)
    remaining = sum(1 for e in data["strings"].values()
                    if isinstance(e, dict) and not e.get("_skipped")
                    and _R_CAP_ART.search(_strip_tags(e.get("Text") or "")))
    return {"changed": changed, "backup": backup, "dry_run": dry_run,
            "examples": examples, "remaining": remaining}


def _strip_tags(text: str) -> str:
    return _TAG_BODY_RE.sub(" ", text)


# --- Compostos Tech-X que não são Tech-Priest (PO 2026-12-16, opção A) -------
# Títulos/cargos ficam em EN como Tech-Priest; conceitos descritivos vão em
# PT completo. Chave = 2ª parte do híbrido (minúscula) → (forma, gênero).
_TECH_COMPOUND_RE = re.compile(r"\b(?:Tech|Tecnologia)-([A-Za-zà-ÿ]+)\b", re.IGNORECASE)
_TECH_COMPOUNDS: Dict[str, Tuple[str, str]] = {
    "irmão": ("Tech-Brother", "m"), "irmãos": ("Tech-Brethren", "mp"),
    "irmã": ("Tech-Sister", "f"), "companheiro": ("Tech-Comrade", "m"),
    "companheiros": ("Tech-Comrades", "mp"), "adepto": ("Tech-Adept", "m"),
    "adeptos": ("Tech-Adepts", "mp"), "purgadores": ("Tech-Purgator", "m"),
    "ordinador": ("Tech-Ordinator", "m"), "interrogador": ("Tech-Interrogator", "m"),
    "núncio": ("Tech-Nuncio", "m"), "sacerdócio": ("Tech-Priesthood", "m"),
    "heresia": ("heresia tecnológica", "f"), "heresias": ("heresias tecnológicas", "fp"),
    "hereges": ("hereges tecnológicos", "mp"), "herética": ("tecnologicamente herética", ""),
    "praga": ("praga tecnológica", "f"), "blight": ("praga tecnológica", "f"),
    "leprosy": ("lepra tecnológica", "f"), "xamã": ("xamã tecnológico", "m"),
    "catedral": ("catedral tecnológica", "f"), "clero": ("clero tecnológico", "m"),
    "mutações": ("mutações tecnológicas", "fp"), "corrupção": ("corrupção tecnológica", "f"),
    "sabotage": ("sabotagem tecnológica", "f"), "splicing": ("splice tecnológico", "m"),
    "rituals": ("rituais tecnológicos", "mp"), "litanies": ("ladainhas tecnológicas", "fp"),
    "commands": ("comandos tecnológicos", "mp"), "serviço": ("serviço tecnológico", "m"),
    "station": ("estação tecnológica", "f"), "relic": ("relíquia tecnológica", "f"),
    "phenomenon": ("fenômeno tecnológico", "m"), "unidade": ("unidade tecnológica", "f"),
    "guards": ("guardas técnicos", "mp"),
}


def _regender_article(art_form: str, g: str) -> str:
    """Artigo/contração acompanha o gênero do termo que vem a seguir
    ("a Tech-Interrogador" → "o Tech-Interrogador"). Recebe só a forma."""
    import tradutor
    low = art_form.lower()
    cap = art_form[0].isupper()
    if not g:
        art = low
    elif low in ("um", "uma"):
        art = "um" if g in ("m", "mp") else "uma"
    elif low in ("o", "a", "os", "as"):
        art = tradutor._ARTICLES.get(g, "o")
    else:
        art = tradutor._contract(low, tradutor._ARTICLES.get(g, "o"))
    return (art.capitalize() if cap else art) + " "


def _art_forms_pattern(forms: Tuple[str, ...]) -> "re.Pattern[str]":
    return re.compile(
        r"(?<![\wÀ-ÿ])((?:do|da|dos|das|no|na|nos|nas|ao|aos|à|às|pelo|pela|pelos|pelas|um|uma|o|a|os|as)\s+)"
        r"(" + "|".join(re.escape(f) for f in forms) + r")(?![\wÀ-ÿ])", re.IGNORECASE)


_FORMS_SORTED = tuple(sorted({f for f, g in _TECH_COMPOUNDS.values() if g}, key=len, reverse=True))
_THE_BEFORE_ADJ_RE = re.compile(r"\bthe\s+(?=tech-herética\b)", re.IGNORECASE)
_ART_FORMS_RE = _art_forms_pattern(_FORMS_SORTED)
_FORMS_GENDERS = {f.lower(): g for f, g in _TECH_COMPOUNDS.values() if g}


def _fix_compounds_text(text: str, pt_genders: Dict[str, str],
                        forms_pattern: Optional["re.Pattern[str]"]) -> str:
    import tradutor
    out, pos = [], 0
    for m in _TAG_BODY_RE.finditer(text or ""):
        out.append(_fix_compounds_seg((text or "")[pos:m.start()], pt_genders, forms_pattern))
        out.append(m.group(0))
        pos = m.end()
    out.append(_fix_compounds_seg((text or "")[pos:], pt_genders, forms_pattern))
    return "".join(out)


def _fix_compounds_seg(seg: str, pt_genders: Dict[str, str],
                       forms_pattern: Optional["re.Pattern[str]"]) -> str:
    import tradutor

    def repl(m: "re.Match[str]") -> str:
        form = _TECH_COMPOUNDS.get(m.group(1).lower())
        if form is None:
            return m.group(0)                       # Tech-Priest, Tech-Use…: já certo
        new = form[0]
        if not new.startswith("Tech-") and tradutor._at_sentence_start(seg, m.start()):
            new = new[0].upper() + new[1:]       # conceito PT: maiúscula só no início da frase
        return new

    # adjetivo ("natureza the tech-herética"): o "the" some antes do mapeamento
    seg = _THE_BEFORE_ADJ_RE.sub("", seg)

    # 1) troca o composto; 2) "the"/contração antes da nova forma; 3) artigo
    #    PT que já estava ali acompanha o gênero ("a Tech-Interrogador" → "o")
    out = _TECH_COMPOUND_RE.sub(repl, seg)
    if forms_pattern is None:
        return out
    out = tradutor.fix_articles_before_terms(out, forms_pattern, pt_genders)
    return _ART_FORMS_RE.sub(
        lambda m: _regender_article(m.group(1).strip(), pt_genders.get(m.group(2).lower(), "")) + m.group(2),
        out)


def repair_tech_compounds(project: wp.Project, track: str,
                          dry_run: bool = False) -> Dict[str, Any]:
    """Compostos ``Tech-X`` que não são Tech-Priest (PO 2026-12-16, opção A):
    títulos em EN (``Tech-Brother``, ``Tech-Adept``…), conceitos em PT
    completo ("heresia tecnológica", "xamã tecnológico"). Nunca toca
    ``{...}``; idempotente; gravação com backup."""
    import tradutor
    output = project.track_path(track)
    if output is None or not output.is_file():
        raise wp.ProjectError(f"Nenhum master registrado para a trilha {track}.")
    forms = _FORMS_SORTED
    forms_pattern = tradutor._terms_pattern(forms)
    pt_genders = dict(_FORMS_GENDERS)
    data = wp.load_localization(output)
    inp = project.input_path()
    src = wp.load_localization(inp)["strings"] if inp is not None else {}
    changed = 0
    counts: Dict[str, int] = {}
    examples: List[Tuple[str, str, str]] = []
    for uuid, entry in data["strings"].items():
        if not isinstance(entry, dict) or entry.get("_skipped") or entry.get("_preserved"):
            continue
        old = entry.get("Text") or ""
        en_entry = src.get(uuid)
        en = (en_entry.get("Text") or "") if isinstance(en_entry, dict) else ""
        if old.strip() and old.strip() == en.strip():
            continue  # nome EN preservado idêntico ao EN: não é composto tech do LLM
        new = _fix_compounds_text(old, pt_genders, forms_pattern)
        if new == old:
            continue
        for m in _TECH_COMPOUND_RE.finditer(_strip_tags(old)):
            k = m.group(1).lower()
            if k in _TECH_COMPOUNDS:
                counts[k] = counts.get(k, 0) + 1
        if _TAG_BODY_RE.findall(new) != _TAG_BODY_RE.findall(old):
            raise RuntimeError(f"Reparo de compostos mexeu em tag na string {uuid}")
        changed += 1
        if len(examples) < 8:
            examples.append((uuid, old[:120], new[:120]))
        if not dry_run:
            entry["Text"] = new
    backup = None
    if changed and not dry_run:
        backup = project._backup_existing(output, "compounds")
        _atomic_write_json(data, output)
    return {"changed": changed, "backup": backup, "dry_run": dry_run,
            "examples": examples, "counts": counts}


# ── Lote A (PO 2026-12-16): masters alinhados às decisões de glossário ──
# Características/perícias em PT nas duas trilhas; Warrant of Trade em EN na
# Preservada e "Mandato de Comércio" (forma dominante da Completa) na Completa;
# perícia Awareness → "Alerta" (sem colidir com a característica Percepção);
# Medicae e Tech-Use padronizados. Nunca toca {...}; idempotente.
_WARRANT_PT_RE = re.compile(
    r"(?<![\wÀ-ÿ])(?:(do|da|dos|das|no|na|nos|nas|ao|aos|à|às|pelo|pela|pelos|pelas|um|uma|o|a|os|as)\s+)?"
    r"(?:Carta|Alvará|Mandado|Mandato) de Comércio\b", re.IGNORECASE)
_ART_PERCEPCAO_RE = re.compile(
    r"(?<![\wÀ-ÿ])(do|da|dos|das|no|na|nos|nas|ao|aos|à|às|pelo|pela|pelos|pelas|um|uma|o|a|os|as)\s+Percepção\b", re.IGNORECASE)
_SIMPLE_RULES: Tuple[Tuple[str, str], ...] = (
    ("Médicae", "Medicae"),
    ("Uso de Tecnologia", "Uso Tecnológico"),
)
# Características/perícias em PT nas duas trilhas (Lote A, PO 2026-12-16).
_STAT_PT: Dict[str, str] = {
    "Weapon Skill": "Habilidade com Armas", "Ballistic Skill": "Habilidade Balística",
    "Strength": "Força", "Toughness": "Resistência", "Agility": "Agilidade",
    "Intelligence": "Inteligência", "Perception": "Percepção", "Willpower": "Força de Vontade",
    "Fellowship": "Aptidão Social", "Dodge": "Esquiva", "Persuasion": "Persuasão",
    "Logic": "Lógica", "Coercion": "Coerção", "Commerce": "Comércio", "Medicae": "Medicae",
    "Tech-Use": "Uso Tecnológico", "Awareness": "Alerta",
}
_TRAINING_PREFIX_PT: Dict[str, str] = {
    "Characteristic Training": "Treinamento de Característica",
    "Skill Training": "Treinamento de Perícia",
    "Base Skill Training": "Treinamento de Perícia Básica",
    "Advanced Skill Training": "Treinamento de Perícia Avançada",
}
_LABEL_RE = re.compile(r"^(Characteristic Training|Base Skill Training|Advanced Skill Training|Skill Training):\s*(.+?)\s*$")
_TERM_WORD_RE = re.compile(r"(?<!\w)(Perception|Awareness)(?!\w)", re.IGNORECASE)
_PT_TERM_RE = re.compile(r"(?<![\wÀ-ÿ])(Percepção|Awareness)(?![\wÀ-ÿ])", re.IGNORECASE)


def _fix_awareness_positional(en: str, pt: str) -> str:
    """Strings com Awareness E Perception no EN: mapeia por ordem de ocorrência
    (fora de tags). Só mexe se a contagem de termos bater nos dois lados."""
    en_seq = [m.group(1).lower() for m in _TERM_WORD_RE.finditer(_strip_tags(en))]
    pt_seq = [m.group(1).lower() for m in _PT_TERM_RE.finditer(_strip_tags(pt))]
    if len(en_seq) != len(pt_seq) or not en_seq:
        return pt
    out = []
    idx = 0
    pos = 0
    for m in _TAG_BODY_RE.finditer(pt):
        out.append(_replace_seq(pt[pos:m.start()], en_seq, idx))
        idx += len(_PT_TERM_RE.findall(pt[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_replace_seq(pt[pos:], en_seq, idx))
    return "".join(out)


def _replace_seq(seg: str, en_seq: List[str], start: int) -> str:
    pieces = []
    last = 0
    i = start
    for m in _PT_TERM_RE.finditer(seg):
        pieces.append(seg[last:m.start()])
        want = "Alerta" if en_seq[i] == "awareness" else "Percepção"
        if m.group(1).lower() == "percepção" and want == "Alerta":
            # artigo feminino antes → masculino ('a Percepção' → 'o Alerta')
            pre = pieces[-1] if pieces else ""
            am = _ART_PERCEPCAO_RE.search(pre + "Percepção")
            if am and pre.endswith(am.group(1) + " "):
                pieces[-1] = pre[: -len(am.group(1)) - 1] + _regender_article(am.group(1), "m").strip() + " "
        pieces.append(want)
        last = m.end()
        i += 1
    pieces.append(seg[last:])
    return "".join(pieces)


def _has_word(text: str, word: str) -> bool:
    return re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", text or "",
                     re.IGNORECASE) is not None


def _sub_outside_tags(text: str, fn) -> str:
    """Aplica ``fn`` só nos segmentos fora de ``{...}`` (corpo de tag é intocado)."""
    out = []
    pos = 0
    for m in _TAG_BODY_RE.finditer(text):
        out.append(fn(text[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(fn(text[pos:]))
    return "".join(out)


def repair_game_terms(project: wp.Project, track: str,
                      dry_run: bool = False) -> Dict[str, Any]:
    """Reparos determinísticos do Lote A (ver tabela acima). ``dry_run`` só conta.
    Strings com Awareness E Perception no EN ficam de fora (ambíguas) e são
    devolvidas em ``skipped_mixed`` para revisão. Nunca toca ``{...}``."""
    output = project.track_path(track)
    if output is None or not output.is_file():
        raise wp.ProjectError(f"Nenhum master registrado para a trilha {track}.")
    src = wp.load_localization(project.input_path())["strings"]
    data = wp.load_localization(output)
    preserved = track == wp.TRACK_PRESERVED
    changed = 0
    counts: Dict[str, int] = {}
    examples: List[Tuple[str, str, str]] = []
    skipped_mixed: List[str] = []
    for uuid, entry in data["strings"].items():
        if not isinstance(entry, dict) or entry.get("_skipped"):
            continue
        en_entry = src.get(uuid)
        en = en_entry.get("Text") or "" if isinstance(en_entry, dict) else ""
        old = entry.get("Text") or ""
        new = old
        bump = lambda k: counts.__setitem__(k, counts.get(k, 0) + 1)  # noqa: E731
        # rótulos "Characteristic Training: X" / nome puro de característica ou perícia → PT
        lm = _LABEL_RE.match(en.strip()) if len(en) < 80 else None
        label = None
        if lm and lm.group(2) in _STAT_PT:
            label = f"{_TRAINING_PREFIX_PT[lm.group(1)]}: {_STAT_PT[lm.group(2)]}"
        elif len(en) < 40 and en.strip() in _STAT_PT:
            label = _STAT_PT[en.strip()]
        if label is not None:
            if entry.get("_preserved") and entry.get("_preserve_kind") == "exact":
                new = label
                bump("label")
                if not dry_run:
                    entry.pop("_preserved", None)
                    entry.pop("_preserve_kind", None)
            elif entry.get("_preserved"):
                continue
            else:
                new = label
                bump("label")
        if entry.get("_preserved") and label is None:
            continue
        if _has_word(en, "Warrant of Trade") and _WARRANT_PT_RE.search(_strip_tags(new)):
            target = "Warrant of Trade" if preserved else "Mandato de Comércio"
            new = _sub_outside_tags(new, lambda s, t=target: _WARRANT_PT_RE.sub(
                lambda m, t=t: (f"{_regender_article(m.group(1), 'm').strip()} {t}" if m.group(1) else t), s))
            bump("warrant_en" if preserved else "warrant_mandato")
        if preserved:
            if _has_word(en, "Weapon Skill") and _has_word(_strip_tags(new), "Weapon Skill"):
                new = _sub_outside_tags(new, lambda s: re.sub(r"\bWeapon Skill\b", "Habilidade com Armas", s, flags=re.IGNORECASE)); bump("weapon_skill")
            if _has_word(en, "Ballistic Skill") and _has_word(_strip_tags(new), "Ballistic Skill"):
                new = _sub_outside_tags(new, lambda s: re.sub(r"\bBallistic Skill\b", "Habilidade Balística", s, flags=re.IGNORECASE)); bump("ballistic_skill")
        if _has_word(en, "Awareness"):
            if _has_word(en, "Perception"):
                fixed = _fix_awareness_positional(en, new)
                if fixed != new:
                    new = fixed; bump("awareness_mista")
                elif _has_word(_strip_tags(new), "Percepção"):
                    skipped_mixed.append(uuid)  # contagens não batem: revisar à mão
            else:
                def _alerta(s: str) -> str:
                    s = _ART_PERCEPCAO_RE.sub(lambda m: f"{_regender_article(m.group(1), 'm').strip()} Alerta", s)
                    s = re.sub(r"\bPercepção\b", "Alerta", s)
                    return re.sub(r"\bAwareness\b", "Alerta", s)
                before = new
                new = _sub_outside_tags(new, _alerta)
                if new != before:
                    bump("awareness")
        for a, b in _SIMPLE_RULES:
            if a in _strip_tags(new):
                new = _sub_outside_tags(new, lambda s, a=a, b=b: s.replace(a, b)); bump(a)
        if new == old:
            continue
        if _TAG_BODY_RE.findall(new) != _TAG_BODY_RE.findall(old):
            raise RuntimeError(f"Reparo de termos do jogo mexeu em tag na string {uuid}")
        changed += 1
        if len(examples) < 8:
            examples.append((uuid, old[:110], new[:110]))
        if not dry_run:
            entry["Text"] = new
    backup = None
    if changed and not dry_run:
        backup = project._backup_existing(output, "game_terms")
        _atomic_write_json(data, output)
    return {"changed": changed, "backup": backup, "dry_run": dry_run,
            "examples": examples, "counts": counts, "skipped_mixed": skipped_mixed}


_BULLET_START_RE = re.compile(r"(?:[\\/][nN]|[:\[\-]|\{[^{}]*\})\s*$")


def _mid_sentence_cap_article(pt: str) -> bool:
    """Artigo maiúsculo no meio da frase fora de ``{...}`` (não após fim de
    frase, quebra \\\\n, rótulo 'X:' ou início de lista)."""
    import tradutor
    spans = [(m.start(), m.end()) for m in _TAG_BODY_RE.finditer(pt)]
    for m in _R_CAP_ART.finditer(pt):
        if any(a <= m.start(1) < b for a, b in spans):
            continue
        if tradutor._at_sentence_start(pt, m.start(1)):
            continue
        if _BULLET_START_RE.search(pt[:m.start(1)]):
            continue
        return True
    return False


def mark_for_retry(project: wp.Project, track: str,
                   uuids: List[str]) -> Dict[str, Any]:
    """Marca UUIDs como _failed (com backup) para que o engine os retraduza
    mesmo com --resume (a checagem de 'já feito' pula entradas com texto
    que NÃO estão _failed)."""
    output_path = project.track_path(track)
    if output_path is None or not output_path.is_file():
        raise wp.ProjectError(
            f"Output não encontrado para a trilha {track}.")
    data = wp.load_localization(output_path)
    strings = data["strings"]
    targets = [u for u in uuids if u in strings]
    if not targets:
        raise wp.ProjectError("Nenhum dos UUIDs selecionados existe no "
                              "output da trilha.")
    backup = backup_output(project, output_path)
    for uuid in targets:
        strings[uuid]["_failed"] = True
    _atomic_write_json(data, output_path)
    return {"backup": backup, "marked": len(targets)}


# ─────────────────────────────────────────────────────────────────────────────
# Gate de release (§4.3) — função pura
# ─────────────────────────────────────────────────────────────────────────────

GATE_OK = "ok"
GATE_WARN = "warn"
GATE_BLOCKED = "blocked"


def _audit_timestamp(audit_date: str) -> float:
    """ISO datetime → timestamp; date-only (schema antigo) → fim do dia,
    para não marcar como desatualizado quem auditou no mesmo dia."""
    text = str(audit_date).strip()
    try:
        if "T" not in text and " " not in text:
            # date-only: considera o fim do dia
            day = date.fromisoformat(text[:10])
            return datetime.combine(day, time(23, 59, 59)).timestamp()
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def release_gate_decision(last_audit: Optional[Dict[str, Any]],
                          output_mtimes: List[float]
                          ) -> Tuple[str, str]:
    """Decide se a release pode sair.

    Entradas: project.json.last_audit (ou None) e mtimes dos outputs que
    serão exportados. Retorna (decisão, motivo PT-BR):
      - "blocked": sem auditoria ou outputs mais novos que a auditoria
      - "warn":    auditoria em dia, mas com falhas/suspeitas pendentes
      - "ok":      auditoria em dia e limpa (idênticas não bloqueiam)
    """
    if not last_audit or not last_audit.get("date"):
        return (GATE_BLOCKED,
                "Auditoria nunca executada. Rode a auditoria antes de "
                "publicar — a release precisa sair 100% auditada.")

    audit_ts = _audit_timestamp(str(last_audit["date"]))
    # Tolerância de 1s: mtimes do filesystem e o relógio do ISO podem
    # divergir por frações de segundo dentro da mesma execução.
    if any(m > audit_ts + 1.0 for m in output_mtimes):
        return (GATE_BLOCKED,
                "Os outputs mudaram desde a última auditoria. Rode a "
                "auditoria novamente antes de publicar — a release precisa "
                "sair 100% auditada.")

    failed = int(last_audit.get("failed") or 0)
    suspect = int(last_audit.get("suspect") or 0)
    identical = int(last_audit.get("identical") or 0)
    legit = int(last_audit.get("identical_legit") or 0)
    review = max(0, identical - legit)
    if failed > 0 or suspect > 0 or review > 0:
        partes = []
        if failed:
            partes.append(f"{failed} falhas")
        if suspect:
            partes.append(f"{suspect} suspeitas")
        if review:
            partes.append(f"{review} idênticas a revisar")
        if legit:
            partes.append(f"{legit} idênticas legítimas (nomes próprios)")
        return (GATE_WARN,
                "A última auditoria desta trilha encontrou " + " · ".join(partes) + ".")
    if legit > 0:
        return (GATE_OK,
                f"Auditoria limpa — {legit} idênticas (legítimas).")
    return (GATE_OK, "Auditoria limpa ✓")
