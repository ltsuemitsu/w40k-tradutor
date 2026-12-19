# -*- coding: utf-8 -*-
"""Applier generico de plano de repairs cirurgicos (UUID-directed old->new).

Uso: py -3 scripts/repair_batch.py <plan.json> <tag> [--apply] [--root DIR]

Dry-run por padrao (so mede). --apply faz backup (<tag>) + escrita atomica.
--root aponta a raiz do projeto (default: diretorio atual). O plano e uma lista
de objetos {u: <prefixo-8-do-uuid>, old, new, track?: 'P'|'F'|'both'}.

Invariantes (por string): tags non-mf identicas antes/depois (protege corpos de
chave Encyclopedia/ib/bind/uip/name); {mf|a|b}/{rt_mf|} so ambos os lados juntos,
sem destruir par existente nem deixar tag malformada; sem aninhamento de tags.
Qualquer erro aborta o --apply (nada e escrito).
"""
import argparse, json, re, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import w40k_project as wp
import w40k_audit as wa

ALL_TAG = re.compile(r"\{[^{}]*\}")
MF_START = re.compile(r"\{(?:mf|rt_mf|MF)\|")
MF_FULL = re.compile(r"\{(?:mf|rt_mf|MF)\|[^{}]*\|[^{}]*\}")


def is_mf(t): return t.startswith(("{mf|", "{rt_mf|", "{MF|"))
def non_mf_tags(text): return [t for t in ALL_TAG.findall(text) if not is_mf(t)]


def apply_repairs(strings, plan, letter):
    """Valida+aplica um plano a um dict de strings (uuid -> {"Text": ...}).

    Puro: nao escreve em disco nem altera `strings`. Retorna (touched, errors):
      touched = {uuid_full: novo_texto} (so as entradas que de fato mudam)
      errors  = [(letter, u8, motivo)] — qualquer erro deve abortar o --apply.
    """
    by8 = {u[:8]: u for u in strings}
    touched = {}; errors = []
    for r in plan:
        if r.get("track", "both") not in (letter, "both"): continue
        u8 = r["u"]; full = by8.get(u8)
        if full is None: errors.append((letter, u8, "uuid_not_found")); continue
        before = touched.get(full, strings[full]["Text"]); old, new = r["old"], r["new"]
        if old not in before: errors.append((letter, u8, "old_not_found")); continue
        after = before.replace(old, new)
        if non_mf_tags(before) != non_mf_tags(after):
            errors.append((letter, u8, "non_mf_tag_changed")); continue
        bmf_full = MF_FULL.findall(before); amf_full = MF_FULL.findall(after)
        # todo mf start em after deve ter tag completa bem-formada; permite INSERIR mf novo
        if len(MF_START.findall(after)) != len(amf_full):
            errors.append((letter, u8, "mf_malformed")); continue
        # nao pode DESTRUIR mf existente (contagem diminuir)
        if len(amf_full) < len(bmf_full):
            errors.append((letter, u8, "mf_destroyed")); continue
        if re.search(r"\{[^{}]*\{", after):
            errors.append((letter, u8, "nesting")); continue
        touched[full] = after
    return touched, errors


def main():
    ap = argparse.ArgumentParser(description="Applier generico de plano de repairs (dry-run por padrao).")
    ap.add_argument("plan"); ap.add_argument("tag")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--root", default=None, help="raiz do projeto (default: diretorio atual)")
    args = ap.parse_args()
    root = Path(args.root) if args.root else Path.cwd()
    project = wp.Project.open(root)
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    tracks = {wp.TRACK_PRESERVED: ("P", wp.load_localization(project.track_path(wp.TRACK_PRESERVED))),
              wp.TRACK_FULL: ("F", wp.load_localization(project.track_path(wp.TRACK_FULL)))}
    changed = {wp.TRACK_PRESERVED: 0, wp.TRACK_FULL: 0}; errors = []
    for track, (letter, data) in tracks.items():
        strings = data["strings"]
        touched, errs = apply_repairs(strings, plan, letter)
        errors.extend(errs)
        for full, after in touched.items():
            if after != strings[full]["Text"]:
                strings[full]["Text"] = after; changed[track] += 1
    print(f"changed: P={changed[wp.TRACK_PRESERVED]} F={changed[wp.TRACK_FULL]}")
    print(f"errors ({len(errors)}):"); [print("  ", e) for e in errors[:40]]
    if args.apply:
        if errors: print("ABORT: errors present, nothing written."); sys.exit(1)
        for track, (letter, data) in tracks.items():
            path = project.track_path(track)
            if path is None: raise RuntimeError(f"no path for {track}")
            project._backup_existing(path, args.tag); wa._atomic_write_json(data, path)
            print(f"written {path.name} (backup tag={args.tag})")
    else:
        print("DRY-RUN (use --apply to write)")


if __name__ == "__main__":
    main()