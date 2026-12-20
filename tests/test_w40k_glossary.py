"""Testes de w40k_glossary — jornada ⑤ Glossário (stdlib only).

LLM e wiki ao vivo são mockados na camada HTTP (opener injetável);
wiki offline usa wiki_sync.get_wiki_data monkeypatchado — nada de rede,
nada de %APPDATA%/keyring reais.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import _isolate  # noqa: F401 — isola W40K_CONFIG_DIR (flat discovery)
except ImportError:
    pass

import w40k_glossary as gl
import w40k_project as wp


def make_glossary(tmp: Path, terms: list) -> Path:
    path = tmp / "glossary.json"
    path.write_text(json.dumps({
        "metadata": {"version": "2.1", "name": "Rogue Trader",
                     "game": "rogue_trader", "total_terms": len(terms)},
        "terms": terms,
    }), encoding="utf-8")
    return path


def entry(en, pt=None, category="talent", preserve=True, inline=False,
          source="wh40k_wiki", usage=1):
    return {
        "term_english": en,
        "term_translated": pt if pt is not None else en,
        "category": category,
        "preserve": preserve,
        "inline": inline,
        "source": source,
        "context": f"WH40K Wiki — {category}",
        "confidence": "medium",
        "usage_count": usage,
        "created_at": "2026-06-17T22:52:09",
    }


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)


class TestLoadSave(TempDirCase):
    def test_load_tolerates_missing_and_malformed(self):
        data = gl.load_glossary(self.tmp / "nada.json")
        self.assertEqual(data, {"metadata": {}, "terms": []})
        bad = self.tmp / "bad.json"
        bad.write_text("{lixo", encoding="utf-8")
        data = gl.load_glossary(bad)
        self.assertEqual(data["terms"], [])

    def test_atomic_write_updates_metadata(self):
        path = self.tmp / "g.json"
        data = {"metadata": {"name": "X"}, "terms": [entry("A"), entry("B")]}
        gl.atomic_write_glossary(path, data)
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["metadata"]["total_terms"], 2)
        self.assertIn("updated_at", saved["metadata"])
        self.assertFalse((self.tmp / "g.json.tmp").exists())

    def test_save_project_glossary_updates_stamp(self):
        project = wp.Project.create(self.tmp / "proj")
        project.import_glossary(make_glossary(
            self.tmp, [entry("Voidship", "Voidship", "weapon")]))
        data = gl.load_glossary(project.glossary_path())
        gl.add_term(data, entry("Plasma Gun", "Arma de Plasma", "weapon"))
        stamp = gl.save_project_glossary(project, data)
        self.assertEqual(stamp["terms"], 2)
        project2 = wp.Project.open(project.root)
        self.assertEqual(project2.state["glossary_stamp"]["terms"], 2)

    def test_backup_glossary_into_backups(self):
        project = wp.Project.create(self.tmp / "proj")
        project.import_glossary(make_glossary(self.tmp, [entry("A")]))
        dest = gl.backup_glossary(project)
        self.assertIsNotNone(dest)
        self.assertTrue(dest.is_file())
        self.assertIn("backups", str(dest))
        self.assertIn("glossary_pre-edit_", dest.name)


class TestCrud(TempDirCase):
    def test_add_validates_and_dedupes_case_insensitive(self):
        data = {"metadata": {}, "terms": [entry("Voidship")]}
        with self.assertRaises(ValueError):
            gl.add_term(data, entry("voidship"))
        with self.assertRaises(ValueError):
            gl.add_term(data, entry(""))
        added = gl.add_term(data, entry("Plasma Gun", "Arma de Plasma"))
        self.assertEqual(added["term_translated"], "Arma de Plasma")

    def test_normalize_defaults(self):
        n = gl.normalize_entry({"term_english": "X"})
        self.assertEqual(n["term_translated"], "X")
        self.assertEqual(n["category"], gl.DEFAULT_CATEGORY)
        self.assertTrue(n["preserve"])
        self.assertTrue(n["inline"])  # LOCKED: termos novos travam em frases
        self.assertEqual(n["confidence"], "medium")
        self.assertIn("created_at", n)

    def test_update_preserves_created_and_usage(self):
        data = {"metadata": {}, "terms": [
            entry("Voidship", "Voidship", usage=42)]}
        gl.update_term(data, "Voidship",
                       entry("Voidship", "Nave Estelar", usage=1))
        t = data["terms"][gl.find_term(data["terms"], "Voidship")]
        self.assertEqual(t["term_translated"], "Nave Estelar")
        self.assertEqual(t["usage_count"], 42)

    def test_update_rename_dup_rejected(self):
        data = {"metadata": {}, "terms": [entry("A"), entry("B")]}
        with self.assertRaises(ValueError):
            gl.update_term(data, "A", entry("b"))
        gl.update_term(data, "A", entry("C"))
        self.assertEqual(gl.find_term(data["terms"], "A"), -1)
        self.assertGreaterEqual(gl.find_term(data["terms"], "C"), 0)

    def test_remove(self):
        data = {"metadata": {}, "terms": [entry("A"), entry("B")]}
        self.assertTrue(gl.remove_term(data, "a"))
        self.assertFalse(gl.remove_term(data, "A"))
        self.assertEqual(len(data["terms"]), 1)


class TestFilter(unittest.TestCase):
    def setUp(self):
        self.terms = [
            entry("Plasma Gun", "Arma de Plasma", "weapon"),
            entry("Voidship", "Voidship", "weapon", inline=True),
            entry("Medicae", "Médicae", "skill", preserve=False),
            entry("Bolt Pistol", "Pistola Bolter", "weapon"),
        ]

    def test_text_search_en_pt(self):
        self.assertEqual(len(gl.filter_terms(self.terms, "plasma")), 1)
        self.assertEqual(len(gl.filter_terms(self.terms, "bolter")), 1)
        self.assertEqual(len(gl.filter_terms(self.terms)), 4)

    def test_category_and_flags(self):
        self.assertEqual(len(gl.filter_terms(
            self.terms, category="skill")), 1)
        self.assertEqual(len(gl.filter_terms(
            self.terms, category="weapon", inline=True)), 1)
        self.assertEqual(len(gl.filter_terms(
            self.terms, preserve=False)), 1)

    def test_categories_of(self):
        self.assertEqual(gl.categories_of(self.terms), ["skill", "weapon"])


class TestCandidateScan(TempDirCase):
    def test_scan_rows_have_defaults_and_context(self):
        project = wp.Project.create(self.tmp / "proj")
        loc = self.tmp / "enGB.json"
        strings = {
            f"u{i}": {"Offset": i,
                      "Text": f"The Star Port guards Voidship Alpha "
                              f"near Star Port bay {i}."}
            for i in range(5)
        }
        strings["skip"] = {"Offset": 9, "Text": "TBD"}
        loc.write_text(json.dumps({"strings": strings}), encoding="utf-8")
        project.set_input(loc)
        gloss = make_glossary(self.tmp, [entry("Voidship Alpha")])
        rows = gl.scan_project_candidates(project, gloss, min_count=3)
        terms = [r["term"] for r in rows]
        self.assertIn("Star Port", terms)
        self.assertNotIn("Voidship Alpha", terms)  # já no glossário
        row = rows[terms.index("Star Port")]
        self.assertGreaterEqual(row["count"], 3)
        self.assertIn("Star Port", row["context"])
        self.assertTrue(row["preserve"])           # default visível
        self.assertTrue(row["approved"])
        self.assertEqual(row["source"], gl.SOURCE_AUTO_BUILD)

    def test_guess_category_inherits_from_existing(self):
        existing = [entry("Plasma Gun", category="weapon"),
                    entry("Medicae", category="skill")]
        self.assertEqual(gl.guess_category("Plasma Cannon", existing),
                         "weapon")
        self.assertEqual(gl.guess_category("Zygor Prime", existing),
                         gl.DEFAULT_CATEGORY)


class TestMerge(TempDirCase):
    def test_merge_dedupes_and_stamps(self):
        data = {"metadata": {}, "terms": [entry("Voidship")]}
        added, skipped = gl.merge_terms(data, [
            entry("voidship"),          # dup case-insensitive
            entry("Plasma Gun"),
            entry("Medicae"),
        ])
        self.assertEqual((added, skipped), (2, 1))
        self.assertEqual(data["metadata"]["total_terms"], 3)

    def test_entries_from_rows_rules(self):
        rows = [
            {"term": "Star Port", "pt": "Porto Estelar", "approved": True,
             "category": "location", "preserve": True, "inline": False,
             "count": 7, "source": gl.SOURCE_AUTO_BUILD, "context": "…"},
            {"term": "Void Kraken", "pt": "Kraken do Vazio", "approved": True,
             "category": "mod", "preserve": True, "inline": True,
             "count": 4, "source": gl.SOURCE_AUTO_BUILD_LLM, "context": "…"},
            {"term": "Rejected", "pt": "", "approved": False,
             "category": "mod", "preserve": True, "inline": False,
             "count": 3, "source": gl.SOURCE_AUTO_BUILD, "context": ""},
        ]
        entries = gl.entries_from_candidate_rows(rows)
        self.assertEqual(len(entries), 2)  # rejeitado ficou de fora
        manual, llm = entries
        self.assertEqual(manual["confidence"], "medium")
        self.assertEqual(manual["usage_count"], 7)
        self.assertEqual(llm["confidence"], "low")   # revisão pendente
        self.assertEqual(llm["source"], "auto_build_llm")
        self.assertTrue(llm["inline"])


class TestLlmSuggestion(unittest.TestCase):
    TERMS = ["Star Port", "Void Kraken", "Medicae Veil"]

    def test_prompt_is_numbered_single_batch(self):
        system, user = gl.build_llm_prompt(self.TERMS)
        self.assertIn("PT-BR", user)
        for i, t in enumerate(self.TERMS):
            self.assertIn(f"{i + 1}. {t}", user)

    def test_parse_json_list(self):
        content = json.dumps([{"en": t, "pt": f"PT::{t}"}
                              for t in self.TERMS])
        out = gl.parse_llm_suggestions(content, self.TERMS)
        self.assertEqual(out["Star Port"], "PT::Star Port")
        self.assertEqual(len(out), 3)

    def test_parse_tolerates_fences_dict_and_numbering(self):
        content = "```json\n{\"1. Star Port\": \"Porto Estelar\", " \
                  "\"void kraken\": \"Kraken do Vazio\", " \
                  "\"Unknown Term\": \"ignorar\"}\n```"
        out = gl.parse_llm_suggestions(content, self.TERMS)
        self.assertEqual(out["Star Port"], "Porto Estelar")
        self.assertEqual(out["Void Kraken"], "Kraken do Vazio")
        self.assertNotIn("Unknown Term", out)
        self.assertNotIn("Medicae Veil", out)  # sem sugestão, sem crash

    def test_parse_line_fallback(self):
        content = "Star Port = Porto Estelar\nVoid Kraken — Kraken do Vazio"
        out = gl.parse_llm_suggestions(content, self.TERMS)
        self.assertEqual(out["Star Port"], "Porto Estelar")
        self.assertEqual(out["Void Kraken"], "Kraken do Vazio")

    def test_suggest_uses_one_batched_call(self):
        calls = []
        content = json.dumps([{"en": t, "pt": f"PT::{t}"}
                              for t in self.TERMS])
        body = json.dumps({"choices": [{"message": {"content": content}}]})

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return body.encode()

        def fake_opener(req, timeout=0):
            calls.append(req)
            return _Resp()

        out = gl.suggest_translations_llm(
            self.TERMS, "glm-4.7-flash", "sk-x",
            "https://glm.example/v1", opener=fake_opener)
        self.assertEqual(len(calls), 1)  # UMA chamada
        self.assertEqual(out["Medicae Veil"], "PT::Medicae Veil")
        payload = json.loads(calls[0].data.decode())
        self.assertEqual(payload["model"], "glm-4.7-flash")
        for t in self.TERMS:
            self.assertIn(t, payload["messages"][1]["content"])

    def test_suggest_requires_key(self):
        with self.assertRaises(ValueError):
            gl.suggest_translations_llm(self.TERMS, "m", "", "https://x")


class TestWikiSeed(unittest.TestCase):
    def test_offline_seed_entries(self):
        import wiki_sync
        original = wiki_sync.get_wiki_data
        wiki_sync.get_wiki_data = lambda path=None: {
            "weapon": ["Plasma Gun", "Bolt Pistol"],
            "skill": ["Medicae"],
        }
        try:
            entries = gl.wiki_seed_entries()
            filtered = gl.wiki_seed_entries(only_cats=["skill"])
        finally:
            wiki_sync.get_wiki_data = original
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["category"], "weapon")
        self.assertTrue(all(e["preserve"] for e in entries))
        self.assertTrue(all(e["source"] == "wh40k_wiki" for e in entries))
        self.assertEqual(len(filtered), 1)

    def test_live_fetch_parses_mediawiki(self):
        calls = []

        class _Resp:
            def __init__(self, obj):
                self.obj = obj

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(self.obj).encode()

        wikitext = "{{Weapon\n|type=Plasma\n|rarity=Rare\n"
        page_obj = {"query": {"pages": {"1": {
            "title": "Plasma Gun",
            "revisions": [{"slots": {"main": {"*": wikitext}}}]}}}}

        def fake_opener(req, timeout=0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            calls.append(url)
            if "list=search" in url:
                return _Resp({"query": {"search": [
                    {"title": "Plasma Gun"}]}})
            return _Resp(page_obj)

        entry_out = gl.wiki_fetch_live("plasma gun", opener=fake_opener)
        self.assertEqual(len(calls), 2)  # search → wikitext
        self.assertEqual(entry_out["term_english"], "Plasma Gun")
        self.assertEqual(entry_out["category"], "weapon")
        self.assertEqual(entry_out["source"], "live_wiki")
        self.assertTrue(entry_out["preserve"])
        self.assertIn("type=Plasma", entry_out["context"])

    def test_live_fetch_not_found(self):
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"query": {"search": []}}).encode()

        with self.assertRaises(ValueError):
            gl.wiki_fetch_live("xyz-nada", opener=lambda r, timeout=0: _Resp())


class TestToolWritesMatchEngineReads(TempDirCase):
    """LOCKED (PO, dez/2026): o que as ferramentas GRAVAM é o que o motor LÊ.
    Antes as ferramentas gravavam inline=False e o motor tratava ausência
    como True — termo novo da GUI nunca travava dentro de uma frase."""

    def test_normalized_entry_is_inline_locked_for_engine(self):
        import tradutor
        e = gl.normalize_entry({"term_english": "Lord Captain",
                                "term_translated": "Capitão Senhor",
                                "category": "archetype"})
        self.assertTrue(e["inline"])
        path = make_glossary(self.tmp, [e])
        sg = tradutor.SmartGlossary(str(path), preserve_mode="preserve")
        kind, terms = sg.classify_preserve("The Lord Captain gives an order.")
        self.assertEqual(kind, "inline")
        self.assertEqual(terms, ["Lord Captain"])

    def test_scan_candidates_and_llm_rows_are_inline(self):
        rows = [{"en": "Miraculist", "pt": "Miraculista", "category": "talent",
                 "usage_count": 3, "context": "type=talent"}]
        out = gl.entries_from_candidate_rows(rows)
        self.assertTrue(all(r["inline"] for r in out))
        self.assertTrue(all(r["preserve"] for r in out))

    def test_scan_project_candidates_inline_default(self):
        project = wp.Project.create(self.tmp / "proj")
        loc = self.tmp / "enGB.json"
        strings = {f"u{i}": {"Offset": i,
                             "Text": f"Zealot of the Processional guards bay {i}."}
                   for i in range(5)}
        loc.write_text(json.dumps({"strings": strings}), encoding="utf-8")
        project.set_input(loc)
        gloss = make_glossary(self.tmp, [])
        cands = gl.scan_project_candidates(project, gloss, min_count=3)
        self.assertTrue(cands)
        self.assertTrue(all(c.get("inline", True) for c in cands))

    def test_as_bool_strict(self):
        self.assertTrue(gl._as_bool("false", True) is False)
        self.assertTrue(gl._as_bool("no", True) is False)
        self.assertTrue(gl._as_bool("true", False) is True)
        self.assertTrue(gl._as_bool("não", True) is False)
        self.assertTrue(gl._as_bool(None, False) is False)
        self.assertTrue(gl._as_bool(1, False) is True)
        self.assertTrue(gl._as_bool("talvez", True) is True)  # desconhecido → default


class TestParseSuggestionsShapes(TempDirCase):
    """parse_llm_suggestions aceita todas as formas que o LLM devolve."""

    def _parse(self, text, terms=("Star Port",)):
        return gl.parse_llm_suggestions(text, list(terms))

    def test_numbered_dict_of_objects(self):
        out = self._parse('{"1": {"en": "Star Port", "pt": "Porto Estelar"}}')
        self.assertEqual(out, {"Star Port": "Porto Estelar"})

    def test_translations_object_nested(self):
        out = self._parse('{"translations": {"Star Port": "Porto Estelar"}}')
        self.assertEqual(out, {"Star Port": "Porto Estelar"})

    def test_pt_with_numbering_and_quotes_is_cleaned(self):
        out = self._parse('{"translations": [{"en": "Star Port", "pt": "1. \\"Porto Estelar\\""}]}')
        self.assertEqual(out, {"Star Port": "Porto Estelar"})

    def test_non_string_pt_is_rejected(self):
        out = self._parse('{"translations": [{"en": "Star Port", "pt": 7}]}')
        self.assertEqual(out, {})

    def test_list_shape_still_works(self):
        out = self._parse('[{"en": "Star Port", "pt": "Porto Estelar"}]')
        self.assertEqual(out, {"Star Port": "Porto Estelar"})

    def test_prompt_asks_for_object_not_array(self):
        system, user = gl.build_llm_prompt(["Star Port"])
        self.assertIn('"translations"', system)
        self.assertIn("JSON object", system)
        self.assertNotIn("JSON array", system)


class TestMergeTermsIndexed(TempDirCase):
    def test_merge_dedupes_case_insensitive_and_preserves_existing(self):
        data = {"metadata": {}, "terms": [entry("Plasma Gun", "Arma de Plasma")]}
        added, skipped = gl.merge_terms(
            data, [entry("plasma gun", "ARMA"), entry("Nova", "Nova PT")])
        self.assertEqual((added, skipped), (1, 1))
        self.assertEqual(len(data["terms"]), 2)
        self.assertEqual(data["terms"][0]["term_translated"], "Arma de Plasma")


class TestRtGlossaryProperNouns(unittest.TestCase):
    """Decisões do PO (dez/2026) sobre o glossário RT que acompanha o app:
    nomes próprios travados com gênero, 'Rogue Trader' = 'Mercador Rogue',
    'Tech-Priest' e 'Arch-Militant' → Arqui-Militante."""

    def _terms(self):
        path = Path(__file__).resolve().parent.parent / "glossary.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        return {t["term_english"].lower(): t for t in data["terms"]}

    def test_core_proper_nouns_are_locked_with_gender(self):
        import tradutor
        terms = self._terms()
        for en, pt, gender in (("Emperor", "Imperador", "m"), ("Imperium", "Império", "m"),
                               ("Expanse", "Expansão", "f"), ("Inquisition", "Inquisição", "f"),
                               ("Children of Asuryan", "Filhos de Asuryan", "mp"),
                               ("Omnissiah", "Omnissiah", "m")):
            with self.subTest(en):
                t = terms[en.lower()]
                self.assertEqual(t["term_translated"], pt)
                self.assertTrue(t["preserve"] and t["inline"])
                self.assertEqual(tradutor.entry_gender(t), gender)

    def test_characteristic_training_translates_on_both_tracks(self):
        import tradutor
        path = Path(__file__).resolve().parent.parent / "glossary.json"
        sg = tradutor.SmartGlossary(str(path), preserve_mode="preserve")
        stats = {
            "Weapon Skill": "Habilidade com Armas", "Ballistic Skill": "Habilidade Balística",
            "Strength": "Força", "Toughness": "Resistência", "Agility": "Agilidade",
            "Intelligence": "Inteligência", "Perception": "Percepção",
            "Willpower": "Força de Vontade", "Fellowship": "Aptidão Social",
        }
        training = {f"Characteristic Training: {en}": f"Treinamento de Característica: {pt}"
                    for en, pt in stats.items()}
        mapping = sg.en_to_pt_map()
        for en, pt in {**stats, **training}.items():
            with self.subTest(en):
                entry = sg.entries[en.lower()]
                self.assertEqual(entry["term_translated"], pt)
                self.assertEqual(entry["category"], "concept")
                self.assertFalse(entry["preserve"])
                self.assertTrue(entry["inline"])
                self.assertFalse(sg.should_preserve(en))
                self.assertEqual(tradutor.fullize_text(en, mapping), pt)

    def test_adherent_rank_translates_on_both_tracks(self):
        import tradutor
        path = Path(__file__).resolve().parent.parent / "glossary.json"
        sg = tradutor.SmartGlossary(str(path), preserve_mode="preserve")
        mapping = sg.en_to_pt_map()
        for en, pt in (("Dogmatic", "Dogmático"), ("Heretical", "Herético"),
                       ("Iconoclast", "Iconoclasta")):
            label = f"{en} — Adherent"
            with self.subTest(label):
                self.assertFalse(sg.should_preserve(label))
                self.assertEqual(tradutor.fullize_text(label, mapping), f"{pt} — Adepto")

    def test_rogue_trader_is_mercador_rogue(self):
        terms = self._terms()
        self.assertEqual(terms["rogue trader"]["term_translated"], "Mercador Rogue")
        for key, t in terms.items():
            if "rogue trader" in key:
                with self.subTest(key):
                    # plural do lock do PO: Rogue Traders → Mercadores Rogue
                    self.assertRegex(t["term_translated"], r"Mercador(?:es)? Rogue")

    def test_tech_priest_kept_in_english_and_arch_militant_arqui(self):
        terms = self._terms()
        self.assertEqual(terms["tech-priest"]["term_translated"], "Tech-Priest")
        self.assertEqual(terms["arch-militant"]["term_translated"], "Arqui-Militante")

    def test_annals_avoids_anais(self):
        # PO: "Anais" tem cacofonia → Crônicas / Registros
        terms = self._terms()
        self.assertEqual(terms["annals of the imperium"]["term_translated"], "Crônicas do Império")
        self.assertEqual(terms["logis annals"]["term_translated"], "Registros Logis")
        self.assertFalse([t for t in terms.values() if "Anais" in t["term_translated"]])

    def test_normalize_entry_keeps_valid_gender(self):
        g = gl.normalize_entry({"term_english": "X", "term_translated": "Crônicas",
                                "gender": "fp"})["gender"]
        self.assertEqual(g, "fp")
        self.assertNotIn("gender", gl.normalize_entry({"term_english": "Y", "gender": "plural"}))

    def test_the_inside_compound_term_is_untouched(self):
        import tradutor
        g = {"annals of the imperium": "fp", "imperium": "m"}
        f = lambda s: tradutor.fix_articles_before_terms(
            s, tradutor._terms_pattern(("Annals of the Imperium", "Imperium")), g)
        self.assertEqual(f("Anais de the Annals of the Imperium"), "Anais das Annals of the Imperium")

    def test_build_labels_and_ui(self):
        import tradutor
        path = Path(__file__).resolve().parent.parent / "glossary.json"
        sg = tradutor.SmartGlossary(str(path), "preserve")
        for en, pt in (("Distorted Halo", "Halo Distorcido"),
                       ("Ruinous Distorted Halo", "Halo Distorcido Ruinoso"),
                       ("Favour of the God-Emperor", "Favor do Deus-Imperador"),
                       ("Devotion of the Aquila", "Devoção da Áquila"),
                       ('MK "Operative"', 'MK "Operativo"')):
            with self.subTest(en=en):
                self.assertTrue(sg.should_preserve(en))
                self.assertEqual(tradutor.fullize_text(en, sg.en_to_pt_map()), pt)
        for label in ("Trap", "Melee", "Pistol", "Heavy", "Throwing", "Holy Gifts"):
            self.assertFalse(sg.should_preserve(label), label)

    def test_fullize_of_delta_string(self):
        """O delta 1.7 nasce com artigo certo na Preservada e PT na Completa."""
        import tradutor
        sg = tradutor.SmartGlossary(str(Path(__file__).resolve().parent.parent / "glossary.json"))
        self.assertTrue(sg.sanity()["ok"])
        pat = tradutor._terms_pattern(tuple(sg._preserve_terms_list))
        preserved = tradutor.fix_articles_before_terms(
            "Registros de the Imperium, pelo Rogue Trader e the Arch-Militant.", pat)
        self.assertEqual(preserved, "Registros do Imperium, pelo Rogue Trader e o Arch-Militant.")
        self.assertEqual(tradutor.fullize_text(preserved, sg.en_to_pt_map()),
                         "Registros do Império, pelo Mercador Rogue e o Arqui-Militante.")


if __name__ == "__main__":
    unittest.main()
