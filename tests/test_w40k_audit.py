"""Testes do módulo de auditoria (w40k_audit.py) — Fase 4.

Stdlib-only: roda sem PySide6 com `python -m unittest discover -s tests`.
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import _isolate  # noqa: F401 — isola W40K_CONFIG_DIR (flat discovery)
except ImportError:
    pass  # modo pacote: tests/__init__.py já isolou

import w40k_audit as au
import w40k_project as wp


def make_loc(path: Path, entries: dict) -> Path:
    """entries: {uuid: texto} ou {uuid: {"Text": t, flags...}}."""
    strings = {}
    for i, (uid, val) in enumerate(entries.items()):
        if isinstance(val, dict):
            strings[uid] = {"Offset": i * 16, **val}
        else:
            strings[uid] = {"Offset": i * 16, "Text": val}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"strings": strings}, ensure_ascii=False),
                    encoding="utf-8")
    return path


EN_TEXTS = {
    "u-ok": "The voidship drifts through the darkness.",
    "u-fail": "This weapon deals massive damage to enemies.",
    "u-ident": "You have acquired a new talent for your hero.",
    "u-suspect": "The captain orders you to defend the ship.",
    "u-leak": "The Plasma Gun deals {mf|his|her} damage.",
    "u-preserved": "Plasma Gun",
    "u-skip": "placeholder",
    "u-mf-ok": "The {mf|soldier|soldier} fights.",
    "u-name": "Koronus Expanse",
    "u-empty": "This string lost its text.",
    "u-drop": "Equip the Plasma Gun now.",
    "u-mf-wo": "You are a mere lay{mf||wo}man.",
    "u-mf-loc": "The god{mf||dess} watches you.",
}

PT_ENTRIES = {
    "u-ok": "A nave à deriva atravessa a escuridão.",
    "u-fail": {"Text": "This weapon deals massive damage to enemies.",
               "_failed": True},
    # Idêntica ao EN, >10 chars → Idênticas.
    "u-ident": "You have acquired a new talent for your hero.",
    # PT com acento + ≥2 palavras EN comuns → Suspeita (meio-tradução).
    "u-suspect": "O capitão ordena that you defenda the ship.",
    # Tag de gênero com lados em INGLÊS → Suspeita (gender_tag_en).
    "u-leak": "A Arma de Plasma causa {mf|his|her} dano.",
    "u-preserved": {"Text": "Plasma Gun", "_preserved": True},
    "u-skip": {"Text": "placeholder", "_skipped": "placeholder"},
    # Tag de gênero CORRETAMENTE localizada → não é suspeita.
    "u-mf-ok": "O {mf|soldado|soldada} luta.",
    # Nome próprio legítimo (≤3 palavras, iniciais maiúsculas) → idêntica legítima.
    "u-name": "Koronus Expanse",
    # PT vazio sem _failed → falha (falso negativo do script).
    "u-empty": {"Text": ""},
    # Termo travado descartado pelo LLM → falha (marcado pelo motor).
    "u-drop": {"Text": "Equip the now.", "_term_dropped": True},
    # Tag {mf||wo} IDÊNTICA ao EN → lados não localizados ('leigowo' no jogo).
    "u-mf-wo": "Você é apenas um leigo{mf||wo}.",
    # Tag de sufixo corretamente localizada → não é suspeita.
    "u-mf-loc": "O deus{mf||a} observa você.",
}


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="w40k_au_test_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.project = wp.Project.create(self.tmp / "proj")
        make_loc(self.project.root / "input" / "enGB.json", EN_TEXTS)
        self.project.state["input"] = {
            "file": "input/enGB.json", "original_name": "enGB.json",
            "sha256": "x", "strings": len(EN_TEXTS)}
        self.project.save()
        make_loc(self.project.output_path(wp.TRACK_PRESERVED), PT_ENTRIES)


class TestAuditCategories(TempDirCase):
    def _report(self):
        return au.audit_output(
            self.project.output_path(wp.TRACK_PRESERVED),
            self.project.root / "input" / "enGB.json")

    def test_three_categories(self):
        report = self._report()
        counts = report["counts"]
        cats = {r["uuid"]: r["category"] for r in report["rows"]}
        # u-fail (_failed) + u-empty (PT vazio) + u-drop (termo perdido)
        self.assertEqual(counts["failed"], 3, cats)
        self.assertEqual(counts["identical"], 2)  # u-ident + u-name (legítima)
        self.assertEqual(counts["identical_legit"], 1)
        self.assertEqual(counts["suspect"], 3)    # u-suspect + u-leak + u-mf-wo
        self.assertEqual(cats["u-fail"], "failed")
        self.assertEqual(cats["u-ident"], "identical")
        self.assertEqual(cats["u-suspect"], "suspect")
        self.assertEqual(cats["u-leak"], "suspect")
        self.assertEqual(cats["u-mf-wo"], "suspect")
        reasons = {r["uuid"]: r["reason"] for r in report["rows"]}
        self.assertEqual(reasons["u-leak"], "gender_tag_en")
        self.assertEqual(reasons["u-mf-wo"], "gender_tag_en")
        self.assertEqual(reasons["u-empty"], "pt_vazio")
        self.assertEqual(reasons["u-drop"], "termo_perdido")
        # Linhas trazem EN × PT completos para a tabela.
        row = next(r for r in report["rows"] if r["uuid"] == "u-fail")
        self.assertEqual(row["en"], EN_TEXTS["u-fail"])
        self.assertEqual(row["pt"], PT_ENTRIES["u-fail"]["Text"])

    def test_preserved_and_skipped_ignored(self):
        report = self._report()
        uuids = {r["uuid"] for r in report["rows"]}
        self.assertNotIn("u-preserved", uuids)
        self.assertNotIn("u-skip", uuids)
        self.assertNotIn("u-ok", uuids)
        # Tag {mf|pt|pt} localizada NÃO é vazamento (era 2.748 falsos positivos no RT)
        self.assertNotIn("u-mf-ok", uuids)
        self.assertNotIn("u-mf-loc", uuids)   # sufixo {mf||a} localizado

    def test_identical_legit_heuristic(self):
        self.assertTrue(au._identical_is_legit("Koronus Expanse"))
        self.assertTrue(au._identical_is_legit("ROGUE TRADER"))
        self.assertTrue(au._identical_is_legit("<color=#fff>123</color>"))
        self.assertTrue(au._identical_is_legit("AB"))
        self.assertFalse(au._identical_is_legit("You have acquired a new talent."))
        self.assertFalse(au._identical_is_legit("the Expanse"))

    def test_gender_tag_issues(self):
        self.assertEqual(au.gender_tag_issues("O {mf|soldado|soldada} luta."), [])
        self.assertEqual(au.gender_tag_issues("O {mf|sua senhoria|sua senhoria} fala."), [])
        self.assertEqual(au.gender_tag_issues("O {mf|his|her} fala."), ["gender_tag_en"])
        self.assertEqual(au.gender_tag_issues("O {mf|soldado luta."), ["gender_tag_quebrada"])
        self.assertEqual(au.gender_tag_issues("O {mf|a|b|c} luta."), ["gender_tag_quebrada"])

    def test_leak_regexes_cover_engine_placeholders(self):
        for tok in ("§TAG1§", "§TERM2§", "$TERM3$", "$TAG4$", "[[W40KT5]]", "[[W40KG6]]"):
            self.assertTrue(any(rx.search(tok) for rx in au._LEAK_RES), tok)

    def test_preserved_terms_do_not_count_as_half_translated(self):
        """Trilha Preservada: palavras-inglês DENTRO de um termo com preserve
        (ex.: 'Strike Against the Heretic') não contam como meio traduzido.
        Artigo solto antes do termo ('the Aeldari') continua sendo suspeita —
        é falha real do LLM (1.914 strings do RT Preserved)."""
        gloss = self.tmp / "glossary.json"
        gloss.write_text(json.dumps({"metadata": {}, "terms": [
            {"term_english": "Strike Against the Heretic",
             "term_translated": "Golpe Contra o Herege",
             "category": "talent", "preserve": True}]}), encoding="utf-8")
        make_loc(self.project.root / "input" / "en2.json", {
            "a": "You can use Strike Against the Heretic once per round.",
            "b": "You gain the item and the captain attacks you with the sword."})
        out = make_loc(self.tmp / "out2.json", {
            "a": "Você pode usar Strike Against the Heretic uma vez por rodada.",
            "b": "Você receives the item e the captain attacks with the sword."})
        r = au.audit_output(out, self.project.root / "input" / "en2.json", gloss)
        reasons = {row["uuid"]: row["reason"] for row in r["rows"]}
        self.assertNotIn("a", reasons)          # EN só dentro de termos preservados
        self.assertEqual(reasons.get("b"), "half_translated")  # EN solto = suspeita
        # sem o glossário, a heurística do script manda (a também é suspeita)
        r2 = au.audit_output(out, self.project.root / "input" / "en2.json")
        self.assertIn("a", {row["uuid"] for row in r2["rows"]})

    def test_per_track_audit_and_gate(self):
        """BUG FIX: havia UM slot de auditoria por projeto; auditar a
        Preservada depois da Completa fazia a Completa com falha passar no gate."""
        make_loc(self.project.output_path(wp.TRACK_FULL),
                 {k: ("Texto limpo em português aqui." if k == "u-fail" else v)
                  for k, v in PT_ENTRIES.items() if k not in ("u-empty", "u-drop", "u-name")})
        au.run_audit(self.project, wp.TRACK_FULL)
        au.run_audit(self.project, wp.TRACK_PRESERVED)   # sobrescreve o slot antigo
        pres = au.audit_entry_for(self.project, wp.TRACK_PRESERVED)
        full = au.audit_entry_for(self.project, wp.TRACK_FULL)
        self.assertIsNotNone(pres)
        self.assertIsNotNone(full)
        assert pres is not None and full is not None
        self.assertEqual(pres["failed"], 3)
        self.assertEqual(full["failed"], 0)
        full_mtime = self.project.output_path(wp.TRACK_FULL).stat().st_mtime
        decision, _ = au.release_gate_decision(full, [full_mtime])
        self.assertEqual(decision, au.GATE_WARN)   # 1 idêntica a revisar (u-ident)
        pres_mtime = self.project.output_path(wp.TRACK_PRESERVED).stat().st_mtime
        decision, _ = au.release_gate_decision(pres, [pres_mtime])
        self.assertEqual(decision, au.GATE_WARN)
        self.assertIn("falhas", _)
        self.assertEqual(au.release_gate_decision(None, [pres_mtime])[0], au.GATE_BLOCKED)

    def test_gate_legacy_slot_falls_back(self):
        self.project.state.pop("audits", None)
        self.project.state["last_audit"] = {"date": "2026-01-01T00:00:00", "failed": 0,
                                            "identical": 0, "suspect": 0}
        legacy = au.audit_entry_for(self.project, wp.TRACK_FULL)
        self.assertIsNotNone(legacy)
        assert legacy is not None
        self.assertEqual(legacy["failed"], 0)

    def test_gate_non_legit_identical_warns(self):
        entry = {"date": datetime.now().isoformat(timespec="milliseconds"),
                 "failed": 0, "suspect": 0, "identical": 3, "identical_legit": 2}
        decision, reason = au.release_gate_decision(entry, [])
        self.assertEqual(decision, au.GATE_WARN)
        self.assertIn("1 idênticas a revisar", reason)
        entry["identical_legit"] = 3
        self.assertEqual(au.release_gate_decision(entry, [])[0], au.GATE_OK)

    def test_repair_preserved_articles(self):
        """Opção B (PO): 'the <termo preservado>' → 'o/a <termo>' no master
        já gravado — dry-run não escreve; escrita real faz backup; idempotente."""
        (self.tmp / "glossary.json").write_text(json.dumps({"metadata": {}, "terms": [
            {"term_english": "Plasma Gun", "term_translated": "Arma de Plasma",
             "category": "weapon", "preserve": True}]}), encoding="utf-8")
        master = make_loc(self.project.output_path(wp.TRACK_PRESERVED), {
            "u-1": "Você dispara the Plasma Gun.", "u-2": "Texto limpo em português."})
        dry = au.repair_preserved_articles(self.project, wp.TRACK_PRESERVED, dry_run=True)
        self.assertEqual(dry["changed"], 1)
        self.assertEqual(json.loads(master.read_text(encoding="utf-8"))["strings"]["u-1"]["Text"],
                         "Você dispara the Plasma Gun.")
        res = au.repair_preserved_articles(self.project, wp.TRACK_PRESERVED)
        self.assertEqual(res["changed"], 1)
        assert res["backup"] is not None
        self.assertTrue(Path(res["backup"]).is_file())
        self.assertEqual(json.loads(master.read_text(encoding="utf-8"))["strings"]["u-1"]["Text"],
                         "Você dispara a Plasma Gun.")
        self.assertEqual(au.repair_preserved_articles(self.project, wp.TRACK_PRESERVED)["changed"], 0)

    def test_repair_preserved_articles_skips_en_names(self):
        """Nome EN preservado (idêntico ao EN, ex. 'Champion of the Darkness')
        não tem 'the' de LLM para consertar — o reparo de artigo não pode
        virar 'Champion of o Darkness'."""
        (self.tmp / "glossary.json").write_text(json.dumps({"metadata": {}, "terms": [
            {"term_english": "Plasma Gun", "term_translated": "Arma de Plasma",
             "category": "weapon", "preserve": True}]}), encoding="utf-8")
        inp = self.project.input_path()
        assert inp is not None
        make_loc(inp, {
            "u-1": "Champion of the Darkness",
            "u-2": "You fire the Plasma Gun."})
        master = make_loc(self.project.output_path(wp.TRACK_PRESERVED), {
            "u-1": "Champion of the Darkness", "u-2": "Você dispara the Plasma Gun."})
        res = au.repair_preserved_articles(self.project, wp.TRACK_PRESERVED)
        self.assertEqual(res["changed"], 1)
        texts = {u: e["Text"] for u, e in json.loads(master.read_text(encoding="utf-8"))["strings"].items()}
        self.assertEqual(texts["u-1"], "Champion of the Darkness")
        self.assertEqual(texts["u-2"], "Você dispara a Plasma Gun.")

    def test_repair_preserved_doubled_articles(self):
        """LLM mistura contração PT + 'the': 'do the God-Emperor' → 'do
        God-Emperor' (motor) e o que já está gravado como 'do o X' sai no
        mesmo reparo; 'a Ele' (pronome) não é tocado."""
        (self.tmp / "glossary.json").write_text(json.dumps({"metadata": {}, "terms": [
            {"term_english": "God-Emperor", "term_translated": "Deus-Imperador", "preserve": True},
            {"term_english": "Inquisition", "term_translated": "Inquisição", "preserve": True,
             "gender": "f"}]}), encoding="utf-8")
        master = make_loc(self.project.output_path(wp.TRACK_PRESERVED), {
            "u-1": "Louvado seja do the God-Emperor e do o God-Emperor.",
            "u-2": "Fiel a do the Inquisition. Em vez de a Ele.",
            "u-3": "Limpo."})
        res = au.repair_preserved_articles(self.project, wp.TRACK_PRESERVED)
        self.assertEqual(res["changed"], 2)
        texts = {u: e["Text"] for u, e in json.loads(master.read_text(encoding="utf-8"))["strings"].items()}
        self.assertEqual(texts["u-1"], "Louvado seja do God-Emperor e do God-Emperor.")
        self.assertEqual(texts["u-2"], "Fiel a da Inquisition. Em vez de a Ele.")
        self.assertEqual(au.repair_preserved_articles(self.project, wp.TRACK_PRESERVED)["changed"], 0)

    def test_repair_master_terms(self):
        """PO: Tech-Priest em EN e Arch-Militant = Arqui-Militante — híbridos
        das duas trilhas somem, tags intactas, idempotente."""
        master = make_loc(self.project.output_path(wp.TRACK_PRESERVED), {
            "u-1": "{n}Ambos os Tech-Sacerdotes{g|Encyclopedia:Tech-Sacerdote} e o o Arch-Militante.{/n}",
            "u-2": "A Tech-Padre sorri."})
        res = au.repair_master_terms(self.project, wp.TRACK_PRESERVED)
        self.assertEqual(res["counts"]["tech_hybrid"], 2)   # o da tag não conta
        texts = {u: e["Text"] for u, e in json.loads(master.read_text(encoding="utf-8"))["strings"].items()}
        self.assertEqual(texts["u-1"], "{n}Ambos os Tech-Priests{g|Encyclopedia:Tech-Sacerdote} e o o Arch-Militant.{/n}")
        self.assertEqual(texts["u-2"], "O Tech-Priest sorri.")
        self.assertEqual(au.repair_master_terms(self.project, wp.TRACK_PRESERVED)["changed"], 0)

    def test_repair_master_terms_garbled_tech_priest(self):
        """Lote parecer 2026-12-18: fullize legado verteu Tech-Priest como
        'Sacerdote-a Tecnologia' (preposição quebrada) e 'Sacerdote Tecnológico'.
        PO: Tech-Priest em EN nas duas trilhas. Tags intactas, idempotente."""
        master = make_loc(self.project.output_path(wp.TRACK_FULL), {
            "u-1": "{n}os Sacerdotes-a Tecnologia observam{/n}",
            "u-2": "o Sacerdote-a Tecnologia sorri",
            "u-3": "um Sacerdote Tecnológico trabalha",
            "u-4": "os Sacerdotes Tecnológicos trabalham",
            "u-5": "a Sacerdotisa-a Tecnologia fala",
            "u-6": "{g|Encyclopedia:Tech-Priest}Sacerdote Tecnológico{/g} usa Tech-Use."})
        res = au.repair_master_terms(self.project, wp.TRACK_FULL)
        texts = {u: e["Text"] for u, e in json.loads(master.read_text(encoding="utf-8"))["strings"].items()}
        self.assertEqual(texts["u-1"], "{n}os Tech-Priests observam{/n}")
        self.assertEqual(texts["u-2"], "o Tech-Priest sorri")
        self.assertEqual(texts["u-3"], "um Tech-Priest trabalha")
        self.assertEqual(texts["u-4"], "os Tech-Priests trabalham")
        self.assertEqual(texts["u-5"], "o Tech-Priest fala")  # artigo segue o gênero masc do título EN
        # chave do link intacta; texto de exibição (fora das chaves) vira EN
        self.assertEqual(texts["u-6"], "{g|Encyclopedia:Tech-Priest}Tech-Priest{/g} usa Tech-Use.")
        self.assertEqual(au.repair_master_terms(self.project, wp.TRACK_FULL)["changed"], 0)

    def test_fix_full_articles(self):
        """Completa antiga (par 'the X → O X'): contração, artigo dobrado,
        gênero pelo glossário e minúscula no meio da frase; início de frase
        e tags intactos; idempotente."""
        import tradutor
        pt = {"império": "m", "adeptus mechanicus": "m", "drukhari": "mp", "mercador rogue": "m",
              "expansão": "f", "tech-priest": "m"}
        pat = tradutor._terms_pattern(tuple(sorted(pt, key=len, reverse=True)))

        def f(s):
            return au.fix_full_articles(s, pt, pat, [(m.start(), m.end()) for m in au._TAG_BODY_RE.finditer(s)])

        self.assertEqual(f("Anais de O Império"), "Anais do Império")
        self.assertEqual(f("Queimado por O Imperador"), "Queimado pelo Imperador")
        self.assertEqual(f("Os lábios do O Arqui-Militante"), "Os lábios do Arqui-Militante")
        self.assertEqual(f("negociador da Os Drukhari"), "negociador dos Drukhari")
        self.assertEqual(f("Quantos servos de A Adeptus Mechanicus há?"), "Quantos servos do Adeptus Mechanicus há?")
        self.assertEqual(f("O A Tech-Priest vira a cabeça."), "O Tech-Priest vira a cabeça.")
        self.assertEqual(f("dada a O Mercador Rogue"), "dada ao Mercador Rogue")
        self.assertEqual(f("Convenceu a O Arqui-Militante a obedecer"), "Convenceu ao Arqui-Militante a obedecer")
        self.assertEqual(f("que O Imortal havia levado"), "que o Imortal havia levado")
        self.assertEqual(f("O Imperador protege. Que o O Deus-Imperador o ajude."),
                         "O Imperador protege. Que o Deus-Imperador o ajude.")
        self.assertEqual(f("{n}O Imperador protege.{/n} E O Império segue."),
                         "{n}O Imperador protege.{/n} E o Império segue.")
        self.assertEqual(f("Mundos de A Expansão"), "Mundos da Expansão")
        for s in ("Anais de O Império", "Os lábios do O Arqui-Militante", "que O Imortal"):
            self.assertEqual(f(f(s)), f(s))

    def test_fix_tech_compounds(self):
        """Opção A do PO: títulos em EN (como Tech-Priest), conceitos em PT
        completo; artigo acompanha o gênero; Tech-Priest/Tech-Use intactos."""
        import tradutor
        fp = tradutor._terms_pattern(au._FORMS_SORTED)
        g = dict(au._FORMS_GENDERS)

        def f(s):
            return au._fix_compounds_text(s, g, fp)

        self.assertEqual(f("A Tecnologia-Interrogador Brasswhisper"), "O Tech-Interrogator Brasswhisper")
        self.assertEqual(f('"Tech-companheiro, você precisa"'), '"Tech-Comrade, você precisa"')
        self.assertEqual(f("os tech-irmãos, pois"), "os Tech-Brethren, pois")
        self.assertEqual(f("da Tecnologia-Adeptos"), "dos Tech-Adepts")
        self.assertEqual(f("é a Tecnologia-heresia que destruiu"), "é a heresia tecnológica que destruiu")
        self.assertEqual(f("Tecnologia-heresia é ruim."), "Heresia tecnológica é ruim.")
        self.assertEqual(f("O The tech-xamã ergue"), "O xamã tecnológico ergue")
        self.assertEqual(f("de the tech-catedral"), "da catedral tecnológica")
        self.assertEqual(f("A Tecnologia-xamã ergue"), "O xamã tecnológico ergue")
        self.assertEqual(f("natureza the tech-herética"), "natureza tecnologicamente herética")
        self.assertEqual(f("O Tech-Priest usa Tech-Use."), "O Tech-Priest usa Tech-Use.")
        self.assertEqual(f("{g|Encyclopedia:Tech-Sacerdote} o Tech-Adepto"), "{g|Encyclopedia:Tech-Sacerdote} o Tech-Adept")
        master = make_loc(self.project.output_path(wp.TRACK_PRESERVED), {"u-1": "O tech-irmão sorri."})
        res = au.repair_tech_compounds(self.project, wp.TRACK_PRESERVED)
        self.assertEqual((res["changed"], res["counts"]), (1, {"irmão": 1}))
        self.assertEqual(json.loads(master.read_text(encoding="utf-8"))["strings"]["u-1"]["Text"], "O Tech-Brother sorri.")
        self.assertEqual(au.repair_tech_compounds(self.project, wp.TRACK_PRESERVED)["changed"], 0)

    def test_repair_tech_compounds_skips_en_names(self):
        """Nome EN preservado com 'the' (ex. 'Finish the Job') não é composto
        tech do LLM — o reparo de compostos não vira 'Finish o Job'."""
        inp = self.project.input_path()
        assert inp is not None
        make_loc(inp, {
            "u-1": "Finish the Job",
            "u-2": "The brother smiles."})
        master = make_loc(self.project.output_path(wp.TRACK_PRESERVED), {
            "u-1": "Finish the Job", "u-2": "O tech-irmão sorri."})
        res = au.repair_tech_compounds(self.project, wp.TRACK_PRESERVED)
        self.assertEqual(res["changed"], 1)
        texts = {u: e["Text"] for u, e in json.loads(master.read_text(encoding="utf-8"))["strings"].items()}
        self.assertEqual(texts["u-1"], "Finish the Job")
        self.assertEqual(texts["u-2"], "O Tech-Brother sorri.")

    def test_repair_game_terms(self):
        """Lote A (PO 2026-12-16): WS/BS em PT na Preservada; Warrant of Trade em
        EN na Preservada e 'Mandato de Comércio' na Completa; Awareness → Alerta
        (artigo regenerado, tag {uip|Awareness|…} intocada); Medicae/Tech-Use."""
        en = dict(EN_TEXTS, **{
            "a1": "Your Weapon Skill and Ballistic Skill increase. {uip|Awareness|x}",
            "a2": "The Warrant of Trade of the Carta de Comércio holder.",
            "a3": "Awareness checks vs Perception checks.",
            "a4": "Base Skill: Tech-Use and Medicae Signal.",
        })
        make_loc(self.project.root / "input" / "enGB.json", en)
        make_loc(self.project.output_path(wp.TRACK_PRESERVED), dict(PT_ENTRIES, **{
            "a1": "Sua Weapon Skill e Ballistic Skill aumentam. {uip|Awareness|x} Testes de Percepção.",
            "a2": "O Warrant of Trade da Carta de Comércio.",
            "a3": "Testes de Percepção contra Percepção.",
            "a4": "Perícia Básica: Uso de Tecnologia e Sinal Médicae.",
        }))
        res = au.repair_game_terms(self.project, wp.TRACK_PRESERVED)
        self.assertEqual(res["changed"], 4)
        m = json.loads(self.project.output_path(wp.TRACK_PRESERVED).read_text(encoding="utf-8"))["strings"]
        self.assertEqual(m["a1"]["Text"], "Sua Habilidade com Armas e Habilidade Balística aumentam. {uip|Awareness|x} Testes de Alerta.")
        self.assertEqual(m["a2"]["Text"], "O Warrant of Trade do Warrant of Trade.")
        self.assertEqual(m["a3"]["Text"], "Testes de Alerta contra Percepção.")  # posicional: 1ª ocorrência é Awareness
        self.assertEqual(res["skipped_mixed"], [])
        self.assertEqual(m["a4"]["Text"], "Perícia Básica: Uso Tecnológico e Sinal Medicae.")
        # rótulo exato preservado (EN) vira PT nas duas trilhas e perde a marca _preserved
        en["a5"] = "Characteristic Training: Weapon Skill"
        make_loc(self.project.root / "input" / "enGB.json", en)
        m["a5"] = {"Text": "Characteristic Training: Weapon Skill", "_preserved": True, "_preserve_kind": "exact"}
        make_loc(self.project.output_path(wp.TRACK_PRESERVED), m)
        self.assertEqual(au.repair_game_terms(self.project, wp.TRACK_PRESERVED)["counts"], {"label": 1})
        m = json.loads(self.project.output_path(wp.TRACK_PRESERVED).read_text(encoding="utf-8"))["strings"]
        self.assertEqual(m["a5"]["Text"], "Treinamento de Característica: Habilidade com Armas")
        self.assertNotIn("_preserved", m["a5"])
        make_loc(self.project.output_path(wp.TRACK_FULL), {"a5": "Treinamento de Característica: Perícia com Armas"})
        au.repair_game_terms(self.project, wp.TRACK_FULL)
        self.assertEqual(json.loads(self.project.output_path(wp.TRACK_FULL).read_text(encoding="utf-8"))["strings"]["a5"]["Text"],
                         "Treinamento de Característica: Habilidade com Armas")
        self.assertEqual(au.repair_game_terms(self.project, wp.TRACK_PRESERVED)["changed"], 0)
        make_loc(self.project.output_path(wp.TRACK_FULL), {
            "a2": "O Alvará de Comércio da Carta de Comércio.",
            "a1": "Testes de Percepção. {uip|Awareness|x}",
        })
        res = au.repair_game_terms(self.project, wp.TRACK_FULL)
        self.assertEqual(res["changed"], 2)
        m = json.loads(self.project.output_path(wp.TRACK_FULL).read_text(encoding="utf-8"))["strings"]
        self.assertEqual(m["a2"]["Text"], "O Mandato de Comércio do Mandato de Comércio.")
        self.assertEqual(m["a1"]["Text"], "Testes de Alerta. {uip|Awareness|x}")

    def test_audit_flags_cap_article_in_full(self):
        """Completa: 'de O Império' no meio da frase é Suspeita
        (artigo_maiusculo); início de frase, quebra \n e rótulo 'X:' não."""
        master = make_loc(self.project.output_path(wp.TRACK_FULL), {
            "u-1": "Anais de O Império.", "u-2": "O Império protege.",
            "u-3": "Relatório:\\nO Império segue.", "u-4": "Missão: O Império.",
            "u-5": "que O Imortal havia levado"})
        (self.tmp / "input").mkdir(exist_ok=True)
        inp = self.tmp / "input" / "enGB.json"
        inp.write_text(json.dumps({"strings": {u: {"Text": "Annals of the Imperium."} for u in ("u-1", "u-2", "u-3", "u-4", "u-5")}}), encoding="utf-8")
        report = au.audit_output(master, inp, None, check_articles=True)
        flagged = {r["uuid"] for r in report["rows"] if r["reason"] == "artigo_maiusculo"}
        self.assertEqual(flagged, {"u-1", "u-5"})

    def test_repair_full_tags(self):
        """Completa com {g|Encyclopedia:Kit} (fullize antigo dentro da tag)
        recebe o token da Preservada, posição a posição, sem tocar no texto."""
        make_loc(self.project.output_path(wp.TRACK_PRESERVED),
                 {"u-1": "Use {g|Encyclopedia:Medikit}o kit{/g} agora."})
        full = make_loc(self.project.output_path(wp.TRACK_FULL), {
            "u-1": "Use {g|Encyclopedia:Kit}o kit{/g} agora.", "u-2": "Sem tags aqui."})
        dry = au.repair_full_tags(self.project, dry_run=True)
        self.assertEqual(dry["changed"], 1)
        self.assertIn("{g|Encyclopedia:Kit}",
                      json.loads(full.read_text(encoding="utf-8"))["strings"]["u-1"]["Text"])
        res = au.repair_full_tags(self.project)
        self.assertEqual(res["changed"], 1)
        assert res["backup"] is not None
        self.assertTrue(Path(res["backup"]).is_file())
        self.assertEqual(json.loads(full.read_text(encoding="utf-8"))["strings"]["u-1"]["Text"],
                         "Use {g|Encyclopedia:Medikit}o kit{/g} agora.")
        self.assertEqual(au.repair_full_tags(self.project)["changed"], 0)

    def test_repair_full_tags_keeps_nc_sides(self):
        """{nc|a|b} tem lados traduzidos por trilha: a Completa mantém os
        seus (fullize traduz os lados de nc de forma independente), mesmo
        quando diferem dos lados da Preservada."""
        make_loc(self.project.output_path(wp.TRACK_PRESERVED),
                 {"u-1": "Jura: {nc|God-Emperor|God-Emperor nos guarda}."})
        full = make_loc(self.project.output_path(wp.TRACK_FULL),
                        {"u-1": "Jura: {nc|Deus-Imperador|Deus-Imperador nos guarda}."})
        res = au.repair_full_tags(self.project)
        self.assertEqual(res["changed"], 0)
        self.assertIn("Deus-Imperador",
                      json.loads(full.read_text(encoding="utf-8"))["strings"]["u-1"]["Text"])

    def test_missing_input_gate(self):
        (self.project.root / "input" / "enGB.json").unlink()
        with self.assertRaises(wp.ProjectError) as ctx:
            au.audit_output(self.project.output_path(wp.TRACK_PRESERVED),
                            self.project.root / "input" / "enGB.json")
        self.assertIn("input", str(ctx.exception))

    def test_run_audit_writes_report_and_state(self):
        report = au.run_audit(self.project, wp.TRACK_PRESERVED)
        self.assertTrue(report["report_path"].is_file())
        self.assertIn("_audit_preserved.json", report["report_path"].name)
        state = json.loads(
            (self.project.root / "project.json").read_text(encoding="utf-8"))
        audit = state["last_audit"]
        self.assertEqual(audit["failed"], 3)
        self.assertEqual(audit["identical"], 2)
        self.assertEqual(audit["identical_legit"], 1)
        self.assertEqual(audit["suspect"], 3)
        self.assertEqual(audit["track"], wp.TRACK_PRESERVED)
        self.assertEqual(state["audits"][wp.TRACK_PRESERVED]["failed"], 3)
        self.assertNotIn(wp.TRACK_FULL, state["audits"])
        self.assertTrue(audit["date"])


class TestRetry(TempDirCase):
    def test_write_retry_uuids(self):
        path = au.write_retry_uuids(self.project, ["u-fail", "u-leak"])
        self.assertIn("_retry_uuids.json", path.name)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data, ["u-fail", "u-leak"])
        with self.assertRaises(wp.ProjectError):
            au.write_retry_uuids(self.project, [])

    def test_build_retry_args_preserved(self):
        args = au.build_retry_args(Path("tradutor.py"), self.project,
                                   wp.TRACK_PRESERVED,
                                   Path("audit/retry.json"),
                                   "deepseek-v4-flash", Path("glossary.json"))
        self.assertEqual(args[args.index("--mode") + 1], "preserve")
        self.assertIn("--resume", args)
        self.assertIn("--retranslate-map", args)
        self.assertIn("--preserve-map", args)
        self.assertEqual(args[args.index("--model") + 1],
                         "deepseek-v4-flash")

    def test_build_retry_args_full_uses_complete_mode(self):
        args = au.build_retry_args(Path("tradutor.py"), self.project,
                                   wp.TRACK_FULL, Path("retry.json"),
                                   "glm-5.2", None)
        self.assertEqual(args[args.index("--mode") + 1], "complete")
        self.assertNotIn("--preserve-map", args)
        self.assertNotIn("-g", args)

    def test_build_retry_args_carries_effective_profile_flags(self):
        """Overrides de workers/save_every das Configurações chegam ao engine
        via -w/--save-every explícitos (Issue 1)."""
        import os
        import w40k_settings as st
        old = os.environ.get("W40K_CONFIG_DIR")
        os.environ["W40K_CONFIG_DIR"] = str(self.tmp / "cfg")
        try:
            st.set_profile_override("deepseek-v4-flash",
                                    {"workers": 12, "save_every": 9})
            args = au.build_retry_args(Path("tradutor.py"), self.project,
                                       wp.TRACK_PRESERVED,
                                       Path("audit/retry.json"),
                                       "deepseek-v4-flash",
                                       Path("glossary.json"))
            self.assertEqual(args[args.index("-w") + 1], "12")
            self.assertEqual(args[args.index("--save-every") + 1], "9")
            # Sem override → padrões de código do perfil (flash: 8/8).
            st.reset_profile_overrides("deepseek-v4-flash")
            args = au.build_retry_args(Path("tradutor.py"), self.project,
                                       wp.TRACK_PRESERVED,
                                       Path("audit/retry.json"),
                                       "deepseek-v4-flash",
                                       Path("glossary.json"))
            self.assertEqual(args[args.index("-w") + 1], "8")
            self.assertEqual(args[args.index("--save-every") + 1], "8")
        finally:
            if old is None:
                os.environ.pop("W40K_CONFIG_DIR", None)
            else:
                os.environ["W40K_CONFIG_DIR"] = old

    def test_mark_for_retry_flags_and_backs_up(self):
        output = self.project.output_path(wp.TRACK_PRESERVED)
        before = output.stat().st_size
        result = au.mark_for_retry(self.project, wp.TRACK_PRESERVED,
                                   ["u-ident", "u-leak"])
        self.assertEqual(result["marked"], 2)
        self.assertTrue(result["backup"].is_file())
        self.assertIn("_pre-merge_ptBR_preserved.json",
                      result["backup"].name)
        data = json.loads(output.read_text(encoding="utf-8"))
        self.assertTrue(data["strings"]["u-ident"]["_failed"])
        self.assertTrue(data["strings"]["u-leak"]["_failed"])
        self.assertNotEqual(output.stat().st_size, before)


class TestMergeWithBackup(TempDirCase):
    def test_manual_edit_merge(self):
        output = self.project.output_path(wp.TRACK_PRESERVED)
        result = au.merge_with_backup(
            self.project, wp.TRACK_PRESERVED,
            {"u-suspect": "O capitão ordena que você defenda a nave."})
        self.assertEqual(result["changed"], 1)
        self.assertTrue(result["backup"].is_file())
        data = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(data["strings"]["u-suspect"]["Text"],
                         "O capitão ordena que você defenda a nave.")

    def test_merge_clears_failed_flag(self):
        au.merge_with_backup(self.project, wp.TRACK_PRESERVED,
                             {"u-fail": "Esta arma causa dano massivo."})
        data = json.loads(
            self.project.output_path(wp.TRACK_PRESERVED)
            .read_text(encoding="utf-8"))
        self.assertNotIn("_failed", data["strings"]["u-fail"])

    def test_merge_skips_empty_and_missing(self):
        with self.assertRaises(wp.ProjectError):
            au.merge_with_backup(self.project, wp.TRACK_PRESERVED,
                                 {"u-ok": "   "})
        with self.assertRaises(wp.ProjectError):
            au.merge_with_backup(self.project, wp.TRACK_PRESERVED,
                                 {"uuid-inexistente": "texto"})


class TestReleaseGate(TempDirCase):
    def test_blocked_when_never_audited(self):
        decision, reason = au.release_gate_decision(None, [time.time()])
        self.assertEqual(decision, au.GATE_BLOCKED)
        self.assertIn("nunca executada", reason)

    def test_blocked_when_output_newer(self):
        audit = {"date": "2026-07-25T10:00:00",
                 "failed": 0, "identical": 0, "suspect": 0}
        newer = datetime(2026, 7, 25, 12, 0, 0).timestamp()
        decision, reason = au.release_gate_decision(audit, [newer])
        self.assertEqual(decision, au.GATE_BLOCKED)
        self.assertIn("mudaram desde a última auditoria", reason)

    def test_warn_with_pending_issues(self):
        audit = {"date": "2026-07-25T10:00:00",
                 "failed": 12, "identical": 340, "suspect": 88}
        older = datetime(2026, 7, 25, 9, 0, 0).timestamp()
        decision, reason = au.release_gate_decision(audit, [older])
        self.assertEqual(decision, au.GATE_WARN)
        self.assertIn("12 falhas", reason)
        self.assertIn("88 suspeitas", reason)

    def test_ok_clean_and_identical_only(self):
        older = datetime(2026, 7, 25, 9, 0, 0).timestamp()
        clean = {"date": "2026-07-25T10:00:00",
                 "failed": 0, "identical": 0, "suspect": 0}
        self.assertEqual(au.release_gate_decision(clean, [older])[0],
                         au.GATE_OK)
        ident = {"date": "2026-07-25T10:00:00",
                 "failed": 0, "identical": 340, "identical_legit": 340, "suspect": 0}
        decision, reason = au.release_gate_decision(ident, [older])
        self.assertEqual(decision, au.GATE_OK)  # idênticas LEGÍTIMAS não bloqueiam
        self.assertIn("340", reason)
        # 340 idênticas sem marcação de legítimas → revisar (WARN), não OK
        unmarked = {"date": "2026-07-25T10:00:00",
                    "failed": 0, "identical": 340, "suspect": 0}
        self.assertEqual(au.release_gate_decision(unmarked, [older])[0], au.GATE_WARN)

    def test_date_only_schema_not_stale_same_day(self):
        # Schema antigo (date-only): auditoria do mesmo dia não é velha.
        audit = {"date": "2026-07-25", "failed": 0, "suspect": 0}
        same_day_morning = datetime(2026, 7, 25, 8, 0, 0).timestamp()
        decision, _ = au.release_gate_decision(audit, [same_day_morning])
        self.assertEqual(decision, au.GATE_OK)


if __name__ == "__main__":
    unittest.main()
