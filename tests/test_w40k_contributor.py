"""Testes do Lote 28: comparação read-only de pacote de colaborador."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

import w40k_contributor as wc
import w40k_project as wp


def write_dump(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    strings = {}
    for key, value in entries.items():
        if isinstance(value, dict):
            strings[key] = {"Offset": 0, **value}
        else:
            strings[key] = {"Offset": 0, "Text": value}
    path.write_text(json.dumps({"strings": strings}, ensure_ascii=False),
                    encoding="utf-8")


def snapshot(root):
    return {str(f.relative_to(root)): f.read_bytes()
            for f in sorted(Path(root).rglob("*")) if f.is_file()}


DEFAULT_GLOSSARY = [
    {"term_english": "Rogue Trader", "term_translated": "Mercador Rogue",
     "category": "proper_noun", "preserve": True},
    {"term_english": "Tech-Priest", "term_translated": "Tech-Priest",
     "category": "proper_noun", "preserve": True},
    {"term_english": "Nova Esperança", "term_translated": "Nova Esperança",
     "category": "proper_noun", "preserve": True},
    {"term_english": "Lady Theodora", "term_translated": "Lady Theodora",
     "category": "proper_noun", "preserve": True},
    {"term_english": "Awareness", "term_translated": "Alerta",
     "category": "concept", "preserve": False},
]


class Fixture:
    """Projeto sintético + arquivos externos do colaborador (nunca no projeto)."""

    def __init__(self, tmpdir, *, en, contributor, preserved=None, full=None,
                 previous=None, glossary=None, delta=None,
                 contributor_name="contributor.json",
                 previous_name="previous.json"):
        self.base = Path(tmpdir)
        self.root = self.base / "proj"
        self.project = wp.Project.create(self.root)
        write_dump(self.root / "input" / "en.json", en)
        self.en = en
        if preserved is not None:
            write_dump(self.root / "output" / "ptBR_preserved.json", preserved)
            self.project.state["tracks"][wp.TRACK_PRESERVED]["file"] = (
                "output/ptBR_preserved.json")
        if full is not None:
            write_dump(self.root / "output" / "ptBR_full.json", full)
            self.project.state["tracks"][wp.TRACK_FULL]["file"] = (
                "output/ptBR_full.json")
        self.project.state["input"] = {"file": "input/en.json",
                                       "strings": len(en)}
        self.project.save()
        terms = DEFAULT_GLOSSARY if glossary is None else glossary
        (self.root / "glossary.json").write_text(
            json.dumps({"metadata": {"total_terms": len(terms)},
                        "terms": terms}, ensure_ascii=False),
            encoding="utf-8")
        self.contributor = self.base / contributor_name
        write_dump(self.contributor, contributor)
        self.previous = None
        if previous is not None:
            self.previous = self.base / previous_name
            write_dump(self.previous, previous)
        self.delta = None
        if delta is not None:
            self.delta = self.root / "patches" / "2026-12-17_172_delta.json"
            write_dump(self.delta, delta)

    def compare(self, **kwargs):
        project = wp.Project.open(self.root, read_only=True)
        return wc.compare_project(project, self.contributor,
                                  previous_path=self.previous, **kwargs)

    def snapshot(self):
        return snapshot(self.root)


class TagHelperTests(unittest.TestCase):
    def test_repeated_tokens_count_each_loss(self):
        stats, rows = wc._tag_analysis({'x': '{name}{name}'}, {'x': ''}, ['x'], set(), True)
        self.assertEqual(stats['lost'], {'name': 2})
        self.assertEqual(rows['lost'][0]['lost'], ['{name}', '{name}'])

    def test_normalize_tags(self):
        text = ("{mf|Guardião|Guardiã} {rt_mf|a|b} {nc|sim|não} "
                "{g|Encyclopedia:Imperator}Imperador{/g} "
                "{uip|Awareness|guid} {name} {n}x{/n} {br}")
        norm = wc.normalize_tags(text)
        self.assertEqual(norm["{mf}"], 1)
        self.assertEqual(norm["{rt_mf}"], 1)
        self.assertEqual(norm["{nc}"], 1)
        self.assertEqual(norm["{g|Encyclopedia:Imperator}"], 1)
        self.assertEqual(norm["{uip|Awareness|guid}"], 1)
        self.assertEqual(norm["{/g}"], 1)
        self.assertEqual(norm["{name}"], 1)
        self.assertEqual(norm["{n}"], 1)
        self.assertEqual(norm["{/n}"], 1)
        self.assertEqual(norm["{br}"], 1)

    def test_link_destinations(self):
        dest = wc.link_destinations(
            "{g|Encyclopedia:Imperator}x{/g} {d|Encyclopedia:CharGen_Arbitrator}y{/d} "
            "{uip|Awareness|guid} {uip|Alerta}")
        self.assertEqual(dest["g:Encyclopedia:Imperator"], 1)
        self.assertEqual(dest["d:Encyclopedia:CharGen_Arbitrator"], 1)
        self.assertEqual(dest["uip:Awareness"], 1)
        self.assertEqual(dest["uip:Alerta"], 1)

    def test_visible_text(self):
        self.assertEqual(
            wc.visible_text("A {mf|um|uma} {g|Encyclopedia:X}coisa{/g} {nc|a|b}!"),
            "A um uma coisa a b !")
        self.assertEqual(wc.visible_text("{name} {uip|A|g}teste{/uip}"), "teste")


class TagAnalysisTests(unittest.TestCase):
    def test_losses_destinations_leaks_and_intentional_extra_mf(self):
        en = {
            "a": "Keeper {name} guards {g|Encyclopedia:Imperator}it{/g}.",
            "b": "Use {uip|Awareness|guid} now.",
            "c": "Roll {mf|one|two} dice.",
            "d": "{n}Note{/n}",
            "e": "Leak test",
            "f": "Keeper",
        }
        contrib = {
            "a": "{mf|Guardião|Guardiã} guards "
                 "{g|Encyclopedia:Imperador}it{/g}.",
            "b": "Use {uip|Alerta|guid} agora.",
            "c": "{mf|um|duas} dados.",
            "d": "Nota",
            "e": "Leak §TAG1§ test",
            "f": "{mf|Guardião|Guardiã}",
        }
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=contrib, full=contrib)
            stats, rows = wc._tag_analysis(
                wc._texts(wp.load_localization(
                    fx.root / "input" / "en.json")["strings"]),
                wc._texts(wp.load_localization(fx.contributor)["strings"]),
                sorted(en), set(),
                collect_rows=True)
            self.assertEqual(stats["divergent"], 4)  # a, b, d, e
            self.assertEqual(stats["lost_strings"], 3)  # a, b, d
            self.assertEqual(stats["lost"]["name"], 1)
            self.assertEqual(stats["lost"]["g"], 1)
            self.assertEqual(stats["lost"]["uip"], 1)
            self.assertEqual(stats["lost"]["n"], 1)
            self.assertEqual(stats["lost"]["/n"], 1)
            self.assertEqual(stats["structural_strings"], 3)
            self.assertEqual(stats["intentional_extra_mf"]["strings"], 1)
            self.assertEqual(stats["intentional_extra_mf"]["tags"],
                             {"{mf|Guardião|Guardiã}": 1})
            self.assertEqual(stats["other_extra_mf"]["strings"], 1)  # a
            self.assertEqual(stats["changed_destinations"]["strings"], 2)
            self.assertEqual(stats["placeholder_leaks"]["strings"], 1)
            self.assertEqual(stats["placeholder_leaks"]["uuids"], ["e"])
            # 'c' tem só os lados traduzidos: tags normalizadas iguais
            self.assertNotIn("c", [r["uuid"] for r in rows["lost"]])
            self.assertEqual(sorted(r["uuid"] for r in rows["destinations"]),
                             ["a", "b"])
            self.assertEqual([r["uuid"] for r in rows["extra_mf"]], ["f"])
            report = fx.compare()
            groups = {f["group"] for f in report["findings"]}
            self.assertIn("extra_mf", groups)
            self.assertIn("destinations", groups)
            extra = [f for f in report["findings"] if f["group"] == "extra_mf"]
            self.assertEqual(extra[0]["display"], "{mf|Guardião|Guardiã}")
            self.assertIn("intencional", extra[0]["expected"])
            dest = {(f["uuid"], f["display"], f["expected"])
                    for f in report["findings"] if f["group"] == "destinations"}
            self.assertIn(("a", "g:Encyclopedia:Imperador",
                           "g:Encyclopedia:Imperator"), dest)
            self.assertIn(("b", "uip:Alerta", "uip:Awareness"), dest)


class AuditAndShapeTests(unittest.TestCase):
    def test_shape_and_read_only_audit(self):
        en = {
            "ok": "Hello world friend",
            "fail": "Another string",
            "ident": "Long identical sentence here",
            "legit": "Rogue Trader",
            "sus": "The old enemy and the foe approach quietly",
            "gender": "lay{mf||wo}man",
            "miss1": "Missing nonempty",
            "miss2": "",
            "empty": "Filled",
        }
        contrib = {
            "ok": "Olá mundo amigo",
            "fail": {"Text": "Another string", "_failed": True},
            "ident": "Long identical sentence here",
            "legit": "Rogue Trader",
            "sus": "The ancient enemy and the foe se aproximam",
            "gender": "leigo{mf||wo}",
            "empty": "",
            "orph": "Órfão",
        }
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=contrib, full=contrib)
            before = fx.snapshot()
            report = fx.compare()
            self.assertEqual(before, fx.snapshot())
            shape = report["shape"]
            self.assertEqual(shape["contributor_strings"], len(contrib))
            self.assertEqual(shape["en_strings"], len(en))
            self.assertEqual(shape["missing"], 2)
            self.assertEqual(shape["missing_nonempty"], 1)
            self.assertEqual(shape["orphan"], 1)
            self.assertEqual(shape["empty"], 1)
            self.assertEqual(shape["common"], len(en) - 2)
            counts = report["audit"]["counts"]
            self.assertEqual(counts["failed"], 2)  # _failed + pt_vazio
            self.assertEqual(counts["identical"], 2)
            self.assertEqual(counts["identical_legit"], 1)
            self.assertEqual(report["audit"]["failed_reasons"],
                             {"api_error": 1, "pt_vazio": 1})
            self.assertEqual(report["audit"]["suspect_reasons"],
                             {"looks_untranslated": 1, "gender_tag_en": 1})
            self.assertIsNone(report["audit"]["suspect_delta"])
            self.assertIsNone(report["lineage"])
            self.assertEqual(report["glossary"], str(fx.root / "glossary.json"))


class DifferenceClassificationTests(unittest.TestCase):
    def test_differences_vs_master_and_triage(self):
        en = {
            "eq": "Equal text one",
            "word": "Different words",
            "rev_gl": "Rogue Trader",
            "rev_gl_tr": "Awareness",
            "rev_ui": "Skill: Dodge",
            "rev_name": "Hidden Blade of the Martyr",
            "rev_tag": "Open {name} gate",
            "add_pt": "Awareness",
            "only_full": "Only in full master",
        }
        preserved = {
            "eq": "Texto igual um",
            "word": "Palavras diferentes",
            "rev_gl": "Mercador Rogue",
            "rev_gl_tr": "Alerta",
            "rev_ui": "Perícia: Esquiva",
            "rev_name": "Lâmina Oculta do Mártir",
            "rev_tag": "Abra o portão {name}",
            "add_pt": "Awareness",
        }
        full = dict(preserved)
        full["only_full"] = "Só na completa"
        contrib = {
            "eq": "Texto igual um",
            "word": "Outras palavras",
            "rev_gl": "Rogue Trader",
            "rev_gl_tr": "Awareness",
            "rev_ui": "Skill: Dodge",
            "rev_name": "Hidden Blade of the Martyr",
            "rev_tag": "Open {name} gate",
            "add_pt": "Alerta",
            "only_full": "Só na completa",
        }
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=preserved, full=full)
            report = fx.compare()
            p = report["differences"][wp.TRACK_PRESERVED]
            self.assertEqual(p["equal"], 1)
            # only_full está em EN/comum mas ausente na Preservada
            self.assertEqual(p["master_missing"], 1)
            self.assertEqual(p["wording"], 1)
            self.assertEqual(p["contributor_en_master_pt"], 5)
            self.assertEqual(p["contributor_pt_master_en"], 1)
            self.assertEqual(p["triage"], {
                "glossary_preserve": 1, "glossary_translate": 1,
                "ui_formula": 2, "review_name": 1})
            self.assertEqual(p["triage_reverse"], {"glossary_translate": 1})
            f = report["differences"][wp.TRACK_FULL]
            self.assertEqual(f["equal"], 2)
            self.assertEqual(f["master_missing"], 0)
            self.assertEqual(f["contributor_en_master_pt"], 5)
            rows = {r["uuid"]: r["triage"] for r in p["en_rows"]}
            self.assertEqual(rows["rev_gl"], "glossary_preserve")
            self.assertEqual(rows["rev_gl_tr"], "glossary_translate")
            self.assertEqual(rows["rev_ui"], "ui_formula")
            self.assertEqual(rows["rev_tag"], "ui_formula")
            self.assertEqual(rows["rev_name"], "review_name")
            diff_rows = [x for x in report["findings"] if x["group"] == "diff"]
            self.assertEqual(len(diff_rows), 10)  # 5 por trilha
            labels = {x["expected"] for x in diff_rows}
            self.assertIn(wc.TRIAGE_NAMES_PT["glossary_preserve"], labels)
            self.assertIn(wc.TRIAGE_NAMES_PT["review_name"], labels)


class GlossaryPreservedTests(unittest.TestCase):
    def test_alias_master_rows_and_counts(self):
        en = {
            "r1": "Rogue Trader arrives.",
            "r2": "The Tech-Priest waits.",
            "r3": "Tech-Priest",
            "aw": "Awareness is tested.",
        }
        preserved = {
            "r1": "Mercador Rogue chega.",
            "r2": "O Tech-Priest aguarda.",
            "r3": "Tech-Priest",
            "aw": "Alerta é testado.",
        }
        contrib = {
            "r1": "Mercador Rogue chega.",
            "r2": "O Tech-Sacerdote aguarda.",
            "r3": "Tech-Sacerdote",
            "aw": "Alerta é testado.",
        }
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=preserved, full=preserved)
            report = fx.compare()
            g = report["glossary_preserved"]
            self.assertEqual(g["terms"], 4)  # 4 preservados (Awareness fora)
            self.assertEqual(g["strings_with_terms"], 3)
            self.assertEqual(g["terms_seen"], 2)
            self.assertEqual(g["contributor"]["kept"], 1)
            self.assertEqual(g["contributor"]["dropped"], 2)
            self.assertEqual(g["contributor"]["dropped_terms"],
                             {"tech-priest": 2})
            self.assertEqual(g["masters"][wp.TRACK_PRESERVED]["kept"], 3)
            self.assertEqual(g["masters"][wp.TRACK_PRESERVED]["dropped"], 0)
            self.assertEqual(g["masters"][wp.TRACK_FULL]["kept"], 3)
            rows = g["rows"]
            self.assertEqual({r["term"] for r in rows}, {"Tech-Priest"})
            self.assertEqual({r["contributor"] for r in rows}, {"ausente"})
            self.assertEqual({r["master"] for r in rows}, {"presente"})
            self.assertEqual({r["uuid"] for r in rows}, {"r2", "r3"})
            self.assertEqual(len(rows), 4)  # 2 strings x 2 trilhas
            gl_rows = [x for x in report["findings"] if x["group"] == "glossary"]
            self.assertEqual(len(gl_rows), 4)
            self.assertIn("Tech-Priest — ausente", gl_rows[0]["display"])

    def test_master_dropping_term_is_reported_as_our_deviation(self):
        en = {"x": "Tech-Priest stands."}
        contrib = {"x": "Tech-Priest está de pé."}
        master = {"x": "Tech-Sacerdote está de pé."}
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=master, full=master)
            report = fx.compare()
            g = report["glossary_preserved"]
            self.assertEqual(g["contributor"]["kept"], 1)
            self.assertEqual(g["masters"][wp.TRACK_PRESERVED]["dropped"], 1)
            row = g["rows"][0]
            self.assertEqual(row["contributor"], "presente")
            self.assertEqual(row["master"], "ausente")


class ScriptsResiduesComposedGenderTests(unittest.TestCase):
    def test_unexpected_scripts(self):
        en = {
            "han": "Activate device",
            "hanen": "填充 device",
            "moji": "Lost knowledge",
            "greek": "α decay",
            "cyr": "Signal",
            "clean": "Plain text",
        }
        contrib = {
            "han": "Ative o 填充 dispositivo",
            "hanen": "填充 dispositivo",
            "moji": "Conhecimento perdido Ã©",
            "greek": "α decaimento",
            "cyr": "Сигнал recebido",
            "clean": "Texto simples",
        }
        preserved = {
            "han": "Ative o dispositivo",
            "hanen": "填充 dispositivo",
            "moji": "Conhecimento perdido",
            "greek": "α decaimento",
            "cyr": "Sinal recebido",
            "clean": "Texto simples",
        }
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=preserved, full=preserved)
            report = fx.compare()
            sec = report["unexpected_scripts"]["contributor"]
            self.assertEqual(sec["counts"],
                             {"han": 1, "mojibake": 1, "cyrillic": 1})
            self.assertEqual(sec["strings"], 3)
            self.assertEqual({r["uuid"] for r in sec["rows"]},
                             {"han", "moji", "cyr"})
            self.assertEqual(report["unexpected_scripts"]["masters"]
                             [wp.TRACK_PRESERVED]["strings"], 0)
            rows = [f for f in report["findings"] if f["group"] == "scripts"]
            self.assertEqual(len(rows), 3)
            self.assertEqual(wc.find_unexpected_scripts("plain", "plain"), {})

    def test_english_narrative_residues(self):
        en = {
            "cult": "Burn the cult.",
            "as": "As your master commands.",
            "title": "The Inevitable",
            "undying": "The Undying waits.",
            "ok": "Open the door.",
        }
        preserved = {
            "cult": "Queime o culto.",
            "as": "Como seu mestre ordena.",
            "title": "O Inevitável",
            "undying": "The Undying aguarda.",
            "ok": "Abra a porta.",
        }
        contrib = {
            "cult": "Queime the culto.",
            "as": "Como your mestre ordena.",
            "title": "The Inevitable",
            "undying": "The Undying aguarda.",
            "ok": "Abra a porta.",
        }
        with tempfile.TemporaryDirectory() as tmp:
            glossary = list(DEFAULT_GLOSSARY) + [
                {"term_english": "The Undying", "term_translated": "O Imortal",
                 "category": "proper_noun", "preserve": True}]
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=preserved, full=preserved, glossary=glossary)
            report = fx.compare()
            res = report["english_residues"]["contributor"]
            self.assertEqual(res["strings"], 2)
            hits = {r["uuid"]: r["hits"] for r in res["rows"]}
            self.assertEqual(hits, {"cult": ["the"], "as": ["your"]})
            self.assertEqual(report["english_residues"]["masters"]
                             [wp.TRACK_PRESERVED]["strings"], 0)
            self.assertEqual(wc.english_residue_hits("The Inevitable",
                                                     "The Inevitable"), [])
            self.assertEqual(wc.english_residue_hits("de the cult",
                                                     "from the cult"), ["the"])

    def test_composed_ui(self):
        en = {"n": "New", "u": "updated", "c": "completed", "r": "rumour",
              "ct": "contract", "act": "Active", "cap": "Completed"}
        preserved = {"n": "Nova", "u": "atualizada", "c": "concluída",
                     "r": "fofoca", "ct": "contratação", "act": "Ativa",
                     "cap": "Concluído"}
        contrib = {"n": "Novo", "u": "atualizado", "c": "concluído",
                   "r": "boato", "ct": "contrato", "act": "Ativo",
                   "cap": "Concluído"}
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=preserved, full=preserved)
            report = fx.compare()
            rows = {r["en"]: r for r in report["composed_ui"]["rows"]}
            self.assertEqual(rows["New"]["expected"], "Nova")
            self.assertEqual(rows["updated"]["expected"], "atualizada")
            self.assertEqual(rows["completed"]["expected"], "concluída")
            self.assertEqual(rows["rumour"]["expected"], "fofoca")
            self.assertEqual(rows["contract"]["expected"], "contratação")
            self.assertEqual(rows["Active"]["kind"], "genero")
            self.assertEqual(rows["Active"]["expected"], "Ativa")
            self.assertNotIn("Completed", rows)
            self.assertEqual(rows["New"]["masters"],
                             {"preserved": "Nova", "full": "Nova"})
            self.assertFalse(rows["New"]["agrees_contributor"])
            self.assertTrue(rows["New"]["agrees_masters"])
            made = [f for f in report["findings"] if f["group"] == "composed"]
            self.assertEqual(len(made), 6)
            self.assertEqual({f["display"] for f in made},
                             {"Novo", "atualizado", "concluído", "boato",
                              "contrato", "Ativo"})

    def test_composed_ui_clean_when_agrees(self):
        en = {"n": "New"}
        preserved = {"n": "Nova"}
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor={"n": "Nova"},
                         preserved=preserved, full=preserved)
            report = fx.compare()
            self.assertEqual(report["composed_ui"]["rows"], [])
            self.assertEqual(report["counts"]["composed"], 0)

    def test_character_gender_theodora(self):
        self.assertTrue(wc.character_gender_issues("ao falecido Dama Theodora"))
        self.assertTrue(wc.character_gender_issues(
            "Theodora foi visto nos conveses."))
        self.assertTrue(wc.character_gender_issues(
            "{g|Encyclopedia:Theodora}Theodora{/g} foi visto"))
        self.assertTrue(wc.character_gender_issues("O Theodoro aguarda."))
        self.assertEqual(wc.character_gender_issues(
            "à falecida Dama Theodora"), [])
        self.assertEqual(wc.character_gender_issues(
            "A falecida Lady Theodora foi vista."), [])
        self.assertEqual(wc.character_gender_issues("Theodora aguarda."), [])
        en = {"th": "The late Lady Theodora was seen below."}
        preserved = {"th": "A falecida Lady Theodora foi vista abaixo."}
        full = {"th": "A falecida Dama Theodora foi vista abaixo."}
        contrib = {"th": "A falecido Lady Theodora foi visto abaixo."}
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=preserved, full=full)
            report = fx.compare()
            sec = report["character_gender"]
            self.assertEqual(sec["name"], "Theodora")
            self.assertEqual(sec["contributor"]["strings"], 1)
            self.assertEqual(sec["masters"][wp.TRACK_PRESERVED]["strings"], 0)
            self.assertEqual(sec["masters"][wp.TRACK_FULL]["strings"], 0)
            rows = [f for f in report["findings"] if f["group"] == "gender"]
            self.assertEqual(len(rows), 1)
            self.assertIn("falecido", rows[0]["display"])
            self.assertIn("preserved: ok", rows[0]["master"])
            self.assertIn("full: ok", rows[0]["master"])


class LineageAndDeltaTests(unittest.TestCase):
    def test_previous_contributor_isolation(self):
        en = {
            "t": "Old gate",
            "r": "Sealed vault",
            "w": "The red star",
            "fix": "Hold {name} tight",
            "intro": "Use {n}the key{/n} now",
            "match": "Open the door",
            "added": "New in the second package",
        }
        previous = {
            "t": "Old gate",
            "r": "Cofre selado",
            "w": "A estrela vermelha",
            "fix": "Segure firme",
            "intro": "Use {n}a chave{/n} agora",
            "match": "Abrir a porta",
        }
        contrib = {
            "t": "Portão antigo",
            "r": "Sealed vault",
            "w": "A estrela rubra",
            "fix": "Segure {name} firme",
            "intro": "Use a chave agora",
            "match": "Abra a porta",
            "added": "Novo no segundo pacote",
        }
        preserved = dict(contrib)
        preserved["match"] = "Abra a porta"
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=preserved, full=preserved,
                         previous=previous)
            report = fx.compare()
            lin = report["lineage"]
            self.assertEqual(lin["own_edits"], 6)
            self.assertEqual(lin["translated"], 1)
            self.assertEqual(lin["restored"], 1)
            self.assertEqual(lin["reworded"], 4)
            self.assertEqual(lin["tag_fixed"], 1)
            self.assertEqual(lin["tag_introduced"], 1)
            self.assertEqual(lin["divergent_previous"], 1)
            self.assertEqual(lin["divergent_contributor"], 1)
            self.assertEqual(lin["added_keys"], 1)
            self.assertEqual(lin["removed_keys"], 0)
            self.assertEqual(lin["match_masters"], {
                wp.TRACK_PRESERVED: 6, wp.TRACK_FULL: 6})
            self.assertEqual(report["shape"]["added_vs_previous"], 1)
            self.assertEqual(report["shape"]["removed_vs_previous"], 0)
            self.assertIn("Contribuinte anterior",
                          "\n".join(wc.summary_lines(report)))

    def test_delta_coverage_ties_and_ptbr_ignored(self):
        en = {
            "d1": "Delta one",
            "d2": "Delta two",
            "d3": "Delta {name} three",
            "d4": "Delta four",
            "noise": "Base line",
        }
        preserved = {
            "d1": "Delta um",
            "d2": "Delta dois",
            "d3": "Delta {name} três",
            "d4": "Delta quatro",
            "noise": "Linha base",
        }
        contrib = {
            "d1": "Delta um",
            "d2": "Delta two",
            "d3": "Delta três",
            "noise": "Linha base",
        }
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=preserved, full=preserved,
                         delta={"d1": "Delta one", "d2": "Delta two",
                                "d3": "Delta {name} three",
                                "d4": "Delta four"})
            decoy = fx.root / "patches" / "2026-12-17_172_delta_ptBR_preserved.json"
            write_dump(decoy, {"d1": "Delta um"})
            os.utime(decoy, (1, 1))
            report = fx.compare()
            d = report["delta"]
            self.assertEqual(d["path"], str(fx.delta))
            self.assertEqual(d["total"], 4)
            self.assertEqual(d["present"], 3)
            self.assertEqual(d["translated"], 2)
            self.assertEqual(d["identical_en"], 1)
            self.assertEqual(d["missing"], 1)
            self.assertEqual(report["tags"]["divergent_delta"], 1)
            self.assertEqual(report["tags"]["lost_delta"], 1)
            pd = report["differences"][wp.TRACK_PRESERVED]["delta"]
            self.assertEqual(pd.get("equal"), 1)
            self.assertEqual(pd.get("contributor_en_master_pt"), 1)
            self.assertIsNotNone(report["audit"]["suspect_delta"])


class ProjectPriorityAndCliTests(unittest.TestCase):
    def test_project_local_glossary_priority(self):
        en = {"z": "Zebulon Prime rises.", "rt": "Rogue Trader calls."}
        preserved = {"z": "Zebulon Prime se ergue.",
                     "rt": "Mercador Rogue chama."}
        contrib = dict(preserved)
        local = [{"term_english": "Zebulon Prime",
                  "term_translated": "Zebulon Prime",
                  "category": "proper_noun", "preserve": True}]
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=preserved, full=preserved, glossary=local)
            report = fx.compare()
            # glossário local (1 termo) vence o da raiz do repositório
            self.assertEqual(report["glossary"],
                             str(fx.root / "glossary.json"))
            g = report["glossary_preserved"]
            self.assertEqual(g["terms"], 1)
            self.assertEqual(g["strings_with_terms"], 1)
            self.assertEqual(g["terms_seen"], 1)
            self.assertEqual(g["contributor"]["kept"], 1)
            # caminho explícito externo tem prioridade sobre o do projeto
            other = Path(tmp) / "external_glossary.json"
            other.write_text(json.dumps({"metadata": {}, "terms": [
                {"term_english": "Rogue Trader",
                 "term_translated": "Mercador Rogue",
                 "preserve": True}]}), encoding="utf-8")
            report2 = fx.compare(glossary_path=other)
            self.assertEqual(report2["glossary"], str(other))
            self.assertEqual(report2["glossary_preserved"]["terms"], 1)

    def test_cli_read_only_json_filters_and_errors(self):
        en = {
            "a": "Keeper {name} guards the way.",
            "b": "New",
            "c": "ao falecido Dama Theodora",
            "d": "Open the {g|Encyclopedia:Imperator}Emperor{/g} gate.",
        }
        preserved = {
            "a": "{mf|Guardião|Guardiã} {name} guarda o caminho.",
            "b": "Nova",
            "c": "A falecida Dama Theodora",
            "d": "Abra o portão do {g|Encyclopedia:Imperator}Imperador{/g}.",
        }
        contrib = {
            "a": "Guardião guarda o caminho.",
            "b": "Novo",
            "c": "ao falecido Dama Theodora",
            "d": "Abra o portão do {g|Encyclopedia:Imperador}Imperador{/g}.",
        }
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=preserved, full=preserved,
                         previous=preserved)
            before = fx.snapshot()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = wc.main(["--project", str(fx.root),
                                "--contributor", str(fx.contributor),
                                "--previous", str(fx.previous), "--json"])
            self.assertEqual(code, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["project"], str(fx.root))
            self.assertEqual(report["previous"], str(fx.previous))
            self.assertGreater(report["total_findings"], 0)
            self.assertEqual(sum(report["counts"].values()),
                             report["total_findings"])
            self.assertEqual(len(report["findings"]),
                             report["total_findings"])
            self.assertEqual({f["group"] for f in report["findings"]},
                             set(report["counts"]) - {
                                 k for k, v in report["counts"].items() if not v})
            self.assertEqual(before, fx.snapshot())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = wc.main(["--project", str(fx.root),
                                "--contributor", str(fx.contributor),
                                "--group", "gender", "--json"])
            self.assertEqual(code, 0)
            filtered = json.loads(out.getvalue())
            self.assertTrue(filtered["findings"])
            self.assertTrue(all(f["group"] == "gender"
                                for f in filtered["findings"]))
            self.assertEqual(sum(filtered["counts"].values()),
                             filtered["total_findings"])
            self.assertEqual(filtered["counts"]["gender"],
                             filtered["total_findings"])

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = wc.main(["--project", str(fx.root),
                                "--contributor", str(fx.contributor),
                                "--track", "full", "--json"])
            self.assertEqual(code, 0)
            one = json.loads(out.getvalue())
            self.assertEqual(list(one["differences"]), [wp.TRACK_FULL])

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = wc.main(["--project", str(fx.root),
                                "--contributor", str(fx.contributor),
                                "--limit", "3"])
            self.assertEqual(code, 0)
            text = out.getvalue()
            self.assertIn("Comparação de colaborador", text)
            self.assertIn("somente leitura", text)
            self.assertIn("informativo", text)
            self.assertIn("+", text)  # linha de truncamento
            self.assertEqual(before, fx.snapshot())

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = wc.main(["--project", str(fx.root),
                                "--contributor", str(fx.base / "missing.json")])
            self.assertEqual(code, 1)
            self.assertIn("ERRO:", err.getvalue())

            # modo standalone (--input/--preserved/--full/--glossary)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = wc.main([
                    "--input", str(fx.root / "input" / "en.json"),
                    "--preserved", str(fx.root / "output" / "ptBR_preserved.json"),
                    "--full", str(fx.root / "output" / "ptBR_full.json"),
                    "--glossary", str(fx.root / "glossary.json"),
                    "--contributor", str(fx.contributor), "--json"])
            self.assertEqual(code, 0)
            standalone = json.loads(out.getvalue())
            self.assertIsNone(standalone["project"])
            self.assertEqual(before, fx.snapshot())

    def test_errors_for_missing_project_pieces(self):
        en = {"a": "Text one"}
        contrib = {"a": "Texto um"}
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp, en=en, contributor=contrib,
                         preserved=contrib, full=contrib)
            broken = wp.Project.open(fx.root, read_only=True)
            broken.state["input"] = {"file": "input/nope.json"}
            with self.assertRaises(wp.ProjectError):
                wc.compare_project(broken, fx.contributor)
            no_master = wp.Project.open(fx.root, read_only=True)
            no_master.state["tracks"] = {
                wp.TRACK_PRESERVED: {"file": "output/none.json"},
                wp.TRACK_FULL: {"file": "output/none.json"}}
            with self.assertRaises(wp.ProjectError):
                wc.compare_project(no_master, fx.contributor)
            with self.assertRaises(wp.ProjectError):
                wc.compare_project(fx.project, fx.base / "missing.json")


if __name__ == "__main__":
    unittest.main()
