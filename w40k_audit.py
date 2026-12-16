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
                 glossary_path: Optional[Path] = None) -> Dict[str, Any]:
    """Audita um output contra o input EN.

    glossary_path (opcional): termos com preserve ficam em EN na trilha
    Preservada por decisão de projeto — a heurística 'meio traduzido' do
    script ignora palavras-inglês que estejam DENTRO de um desses termos
    (1.914 dos 1.920 'suspeitos' do RT Preserved eram isso).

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
                     "legit": category == "identical" and _identical_is_legit(en)})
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
        # Tag {mf|a|b} IGUAL à do EN = lados não traduzidos ('{mf||wo}' de
        # 'lay{mf||wo}man' virou 'leigo{mf||wo}' → 'leigowo' no jogo).
        en_tags = set(_MF_TAG_RE.findall(en))
        if en_tags and any(tag in en_tags and re.search(r"[A-Za-z]", tag)
                           for tag in _MF_TAG_RE.findall(pt)):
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
                          _pf.resolve_glossary_path(project, repo_root=REPO_ROOT))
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
    changed = 0
    examples: List[Tuple[str, str, str]] = []
    for uuid, entry in data["strings"].items():
        if not isinstance(entry, dict) or entry.get("_skipped") or entry.get("_preserved"):
            continue
        old = entry.get("Text") or ""
        new = tradutor.fix_articles_before_terms(old, sg._combined_pattern, genders)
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

    def tokens(s: str) -> List[str]:
        return [t for t in _TAG_BODY_RE.findall(s or "") if not _MF_ANY_RE.match(t)]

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
            if _MF_ANY_RE.match(tok):
                out.append(tok)          # {mf|a|b} localizado é correto na Completa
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
