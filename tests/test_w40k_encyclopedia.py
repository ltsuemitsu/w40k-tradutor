"""Testes do diagnóstico semântico Encyclopedia (w40k_encyclopedia.py)."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import _isolate  # noqa: F401 — isola W40K_CONFIG_DIR (flat discovery)
except ImportError:
    pass  # modo pacote: tests/__init__.py já isolou

import w40k_encyclopedia as enc
import w40k_project as wp


def make_loc(path: Path, entries: dict) -> Path:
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


def _link(key: str, display: str) -> str:
    return f"{{g|Encyclopedia:{key}}}{display}{{/g}}"


class TestEncyclopediaRules(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="w40k_enc_test_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _diag(self, en: dict, pt: dict, track: str = wp.TRACK_PRESERVED,
              glossary: Optional[Path] = None) -> dict:
        en_strings = {u: {"Text": t} for u, t in en.items()}
        pt_strings = {u: {"Text": t} for u, t in pt.items()}
        return enc.diagnose_strings(en_strings, pt_strings, track,
                                    glossary_path=glossary)

    def test_swapped_characteristic_and_career_links(self):
        en = {"5139ce96-aaaa": (
            "(2 × " + _link("CareerOverseerGlossary", "Overseer") + "'s "
            + _link("WarhammerToughness", "TGH") + " bonus)")}
        pt = {"5139ce96-aaaa": (
            "(2 × bônus de " + _link("CareerOverseerGlossary", "TGH")
            + " do " + _link("WarhammerToughness", "Supervisor") + ")")}
        rep = self._diag(en, pt)
        self.assertEqual(rep["counts"]["link_trocado"], 2)
        by_key = {f["key"]: f for f in rep["findings"]}
        self.assertEqual(by_key["CareerOverseerGlossary"]["matched_key"],
                         "WarhammerToughness")
        self.assertEqual(by_key["CareerOverseerGlossary"]["display"], "TGH")
        self.assertEqual(by_key["WarhammerToughness"]["matched_key"],
                         "CareerOverseerGlossary")
        self.assertEqual(by_key["WarhammerToughness"]["display"], "Supervisor")
        f = by_key["CareerOverseerGlossary"]
        self.assertEqual(f["uuid"], "5139ce96-aaaa")
        self.assertEqual(f["track"], wp.TRACK_PRESERVED)
        self.assertIn("TGH", f["window"])
        self.assertIn("Overseer", f["en"])
        self.assertIn("Supervisor", f["pt"])
        self.assertIn(f["key"], f["tag"])
        self.assertIn("Supervisor", f["expected"])
        self.assertIn("TGH", by_key["WarhammerToughness"]["expected"])
        self.assertIn("WarhammerToughness", by_key["WarhammerToughness"]["tag"])

    def test_career_link_displaying_fellowship_abbreviation(self):
        en = {"f6fca7a9-bbbb": _link("CareerOverseerGlossary", "Overseer")
              + "'s " + _link("WarhammerFellowship", "FEL") + " bonus"}
        pt = {"f6fca7a9-bbbb": _link("CareerOverseerGlossary", "FEL")
              + " da " + _link("WarhammerFellowship", "Aptidão Social")}
        rep = self._diag(en, pt)
        reasons = {(f["key"], f["display"]): f["reason"]
                   for f in rep["findings"]}
        self.assertEqual(reasons[("CareerOverseerGlossary", "FEL")],
                         "link_trocado")
        f = next(x for x in rep["findings"]
                 if x["key"] == "CareerOverseerGlossary")
        self.assertEqual(f["matched_key"], "WarhammerFellowship")
        self.assertEqual(reasons[("WarhammerFellowship", "Aptidão Social")], "variante")

    def test_swaps_with_bonus_and_resistance_test(self):
        en = {"u-bonus": _link("Bonus", "bonus") + " " + _link("WarhammerAgility", "AGI"),
              "u-save": _link("ResistanceTest", "resistance test") + " "
              + _link("WarhammerWillpower", "Willpower")}
        pt = {"u-bonus": _link("Bonus", "resistência") + " "
              + _link("WarhammerAgility", "bônus"),
              "u-save": _link("ResistanceTest", "Agilidade") + " "
              + _link("WarhammerWillpower", "teste de resistência")}
        rep = self._diag(en, pt)
        got = {(f["uuid"], f["key"]): f for f in rep["findings"]}
        self.assertEqual(got[("u-bonus", "Bonus")]["reason"], "link_trocado")
        self.assertEqual(got[("u-bonus", "Bonus")]["matched_key"],
                         "WarhammerToughness")
        self.assertEqual(got[("u-bonus", "WarhammerAgility")]["matched_key"],
                         "Bonus")
        self.assertEqual(got[("u-save", "ResistanceTest")]["matched_key"],
                         "WarhammerAgility")
        self.assertEqual(got[("u-save", "WarhammerWillpower")]["matched_key"],
                         "ResistanceTest")

    def test_strength_displaying_intelligence_is_swap(self):
        en = {"u-sw": _link("WarhammerStrength", "Strength")}
        pt = {"u-sw": _link("WarhammerStrength", "Inteligência")}
        rep = self._diag(en, pt)
        self.assertEqual(rep["findings"][0]["reason"], "link_trocado")
        self.assertEqual(rep["findings"][0]["matched_key"],
                         "WarhammerIntelligence")

    def test_incorrect_abbreviation(self):
        en = {"u-bs": _link("WarhammerBallisticSkill", "BS"),
              "u-str": _link("WarhammerStrength", "STR"),
              "u-ws": _link("WarhammerWeaponSkill", "WS")}
        pt = {"u-bs": _link("WarhammerBallisticSkill", "PB"),
              "u-str": _link("WarhammerStrength", "FOR"),
              "u-ws": _link("WarhammerWeaponSkill", "HA")}
        rep = self._diag(en, pt)
        reasons = {f["uuid"]: f["reason"] for f in rep["findings"]}
        self.assertEqual(reasons, {"u-bs": "abreviatura_incorreta",
                                   "u-str": "abreviatura_incorreta",
                                   "u-ws": "abreviatura_incorreta"})
        self.assertEqual(rep["counts"]["abreviatura_incorreta"], 3)
        self.assertEqual(rep["counts"]["link_trocado"], 0)

    def test_canonical_abbreviations_and_markup_accepted(self):
        en = {"u1": _link("WarhammerToughness", "TGH") + _link("WarhammerWillpower", "WP")
              + _link("WarhammerBallisticSkill", "BS") + _link("WarhammerWeaponSkill", "WS")}
        pt = {"u1": _link("WarhammerToughness", "<u>TGH</u>")
              + _link("WarhammerWillpower", "WP")
              + _link("WarhammerBallisticSkill", "BS")
              + _link("WarhammerWeaponSkill", "WS")}
        rep = self._diag(en, pt)
        self.assertEqual(rep["findings"], [])

    def test_legacy_abbreviations_are_not_canonical(self):
        for key, original, bad in (("Willpower", "WP", "WIL"), ("Willpower", "WP", "HP"),
                                   ("BallisticSkill", "BS", "BAL"), ("WeaponSkill", "WS", "WPN")):
            with self.subTest(bad):
                rep = self._diag({"u": _link("Warhammer" + key, original)},
                                 {"u": _link("Warhammer" + key, bad)})
                self.assertEqual(rep["counts"]["abreviatura_incorreta"], 1)

    def test_absent_track_is_not_a_clean_report(self):
        en = make_loc(self.tmp / "en.json", {"u": "FEL"})
        with self.assertRaises(wp.ProjectError):
            enc.diagnose_paths(en, {}, tracks=[wp.TRACK_FULL])

    def test_variant_vs_glossary_mismatch_and_plurals(self):
        en = {"u-var": _link("WarhammerWeaponSkill", "Weapon Skill")
              + _link("WarhammerFellowship", "Fellowship")
              + _link("CareerTacticianGlossary", "Master Tactician")
              + _link("WarhammerToughness", "Toughness"),
              "u-ok": _link("CareerOverseerGlossary", "Overseer")
              + _link("CareerLeaderGlossary", "Officer")
              + _link("WarhammerWillpower", "Willpower")}
        pt = {"u-var": _link("WarhammerWeaponSkill", "Perícia com Armas")
              + _link("WarhammerFellowship", "Carisma")
              + _link("CareerTacticianGlossary", "Tático Mestre")
              + _link("WarhammerToughness", "Resiliência"),
              "u-ok": _link("CareerOverseerGlossary", "Supervisores")
              + _link("CareerLeaderGlossary", "Oficiais")
              + _link("WarhammerWillpower", "Vontade")}
        rep = self._diag(en, pt)
        got = {(f["key"], f["display"]): f["reason"] for f in rep["findings"]}
        self.assertEqual(got[("WarhammerWeaponSkill", "Perícia com Armas")], "variante")
        self.assertEqual(got[("CareerTacticianGlossary", "Tático Mestre")], "variante")
        self.assertEqual(got[("WarhammerWillpower", "Vontade")], "variante")
        self.assertEqual(got[("WarhammerFellowship", "Carisma")], "glossary_mismatch")
        self.assertEqual(got[("WarhammerToughness", "Resiliência")], "glossary_mismatch")
        # plurais canônicos não geram achados
        self.assertNotIn(("CareerOverseerGlossary", "Supervisores"), got)
        self.assertNotIn(("CareerLeaderGlossary", "Oficiais"), got)

    def test_untranslated_stat_and_career_term(self):
        en = {"u-en": _link("WarhammerStrength", "Strength")
              + " " + _link("CareerBladedancerGlossary", "Bladedancer")}
        pt_pres = {"u-en": _link("WarhammerStrength", "Strength")
                   + " " + _link("CareerBladedancerGlossary", "Bladedancer")}
        rep_p = self._diag(en, pt_pres, wp.TRACK_PRESERVED)
        # Preservada aceita o nome EN da carreira; a stat NÃO (PO: PT nas duas)
        self.assertEqual([(f["key"], f["reason"]) for f in rep_p["findings"]],
                         [("WarhammerStrength", "glossary_mismatch")])
        pt_full = {"u-en": _link("WarhammerStrength", "Força")
                   + " " + _link("CareerBladedancerGlossary", "Bladedancer")}
        rep_f = self._diag(en, pt_full, wp.TRACK_FULL)
        self.assertEqual([(f["key"], f["reason"]) for f in rep_f["findings"]],
                         [("CareerBladedancerGlossary", "glossary_mismatch")])

    def test_narrative_lowercase_link_is_not_flagged(self):
        en = {"u-narr": "He is a member of the "
              + _link("WarhammerFellowship", "fellowship") + " of Tech-Priests."}
        pt = {"u-narr": "Ele é membro da "
              + _link("WarhammerFellowship", "irmandade") + " de Tecno-Sacerdotes."}
        rep = self._diag(en, pt, wp.TRACK_FULL)
        self.assertEqual(rep["findings"], [])

    def test_resistance_short_display_is_not_swap_with_toughness(self):
        en = {"u-res": "It must pass a "
              + _link("ResistanceTest", "resistance") + " test."}
        pt = {"u-res": "Deve passar em um teste de "
              + _link("ResistanceTest", "resistência") + "."}
        rep = self._diag(en, pt)
        self.assertEqual(rep["findings"], [])

    def test_glossary_override_is_source_of_truth(self):
        gloss = self.tmp / "glossary.json"
        gloss.write_text(json.dumps({"metadata": {}, "terms": [
            {"term_english": "Toughness", "term_translated": "Vigor",
             "category": "concept", "preserve": False},
            {"term_english": "Overseer", "term_translated": "Chefe",
             "category": "archetype", "preserve": True},
        ]}, ensure_ascii=False), encoding="utf-8")
        en = {"u-g": _link("WarhammerToughness", "Toughness") + " "
              + _link("CareerOverseerGlossary", "Overseer"),
              "u-g2": _link("WarhammerToughness", "Toughness")}
        pt = {"u-g": _link("WarhammerToughness", "Vigor") + " "
              + _link("CareerOverseerGlossary", "Chefe"),
              "u-g2": _link("WarhammerToughness", "Resiliência")}
        rep = self._diag(en, pt, glossary=gloss)
        self.assertEqual([(f["uuid"], f["key"], f["reason"])
                          for f in rep["findings"]],
                         [("u-g2", "WarhammerToughness",
                           "glossary_mismatch")])

    def test_counts_cover_all_tracks_via_paths(self):
        en = make_loc(self.tmp / "en.json", {
            "u1": _link("CareerOverseerGlossary", "Overseer") + " "
                  + _link("WarhammerToughness", "TGH"),
            "u2": _link("WarhammerFellowship", "FEL"),
        })
        pres = make_loc(self.tmp / "pres.json", {
            "u1": _link("CareerOverseerGlossary", "TGH") + " "
                  + _link("WarhammerToughness", "Supervisor"),
            "u2": _link("WarhammerFellowship", "FEL"),
        })
        full = make_loc(self.tmp / "full.json", {
            "u1": _link("CareerOverseerGlossary", "Supervisor") + " "
                  + _link("WarhammerToughness", "TGH"),
            "u2": _link("WarhammerFellowship", "Carisma"),
        })
        rep = enc.diagnose_paths(en, {wp.TRACK_PRESERVED: pres,
                                      wp.TRACK_FULL: full})
        self.assertEqual(rep["tracks"][wp.TRACK_PRESERVED]["counts"]
                         ["link_trocado"], 2)
        self.assertEqual(rep["tracks"][wp.TRACK_FULL]["counts"]
                         ["glossary_mismatch"], 1)
        self.assertEqual(rep["tracks"][wp.TRACK_FULL]["counts"]
                         ["link_trocado"], 0)
        self.assertEqual(rep["total_findings"], 3)
        only = enc.diagnose_paths(en, {wp.TRACK_PRESERVED: pres,
                                       wp.TRACK_FULL: full},
                                  tracks=[wp.TRACK_PRESERVED])
        self.assertEqual(list(only["tracks"]), [wp.TRACK_PRESERVED])

    def test_project_api_read_only_and_cli(self):
        project = wp.Project.create(self.tmp / "proj")
        en = make_loc(project.root / "input" / "enGB.json", {
            "5139ce96-aaaa": _link("CareerOverseerGlossary", "Overseer")
            + " " + _link("WarhammerToughness", "TGH"),
            "f6fca7a9-bbbb": _link("WarhammerBallisticSkill", "BS"),
        })
        project.state["input"] = {
            "file": "input/enGB.json", "original_name": "enGB.json",
            "sha256": "x", "strings": 2}
        project.state["tracks"] = {
            wp.TRACK_PRESERVED: {"file": "output/ptBR_preserved.json"},
            wp.TRACK_FULL: {"file": "output/ptBR_full.json"},
        }
        project.save()
        make_loc(project.root / "output" / "ptBR_preserved.json", {
            "5139ce96-aaaa": _link("CareerOverseerGlossary", "TGH")
            + " " + _link("WarhammerToughness", "Supervisor"),
            "f6fca7a9-bbbb": _link("WarhammerBallisticSkill", "PB"),
        })
        make_loc(project.root / "output" / "ptBR_full.json", {
            "5139ce96-aaaa": _link("CareerOverseerGlossary", "Supervisor")
            + " " + _link("WarhammerToughness", "TGH"),
            "f6fca7a9-bbbb": _link("WarhammerBallisticSkill", "BS"),
        })
        before = (project.root / "project.json").read_bytes()
        rep = enc.diagnose_project(project)
        after = (project.root / "project.json").read_bytes()
        self.assertEqual(before, after)
        self.assertEqual(rep["counts"]["link_trocado"], 2)
        self.assertEqual(rep["counts"]["abreviatura_incorreta"], 1)
        self.assertEqual(rep["tracks"][wp.TRACK_FULL]["total_findings"], 0)

        # Uma abertura normal migraria/regravaria este projeto legado.
        state = json.loads(before)
        del state["glossary_stamp"]
        legacy = json.dumps(state).encode()
        (project.root / "project.json").write_bytes(legacy)
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent.parent
                                 / "w40k_encyclopedia.py"),
             "--project", str(project.root), "--json"],
            capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["counts"]["link_trocado"], 2)
        self.assertEqual(payload["counts"]["abreviatura_incorreta"], 1)

        proc2 = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent.parent
                                 / "w40k_encyclopedia.py"),
             "--project", str(project.root), "--track", "full"],
            capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn("[full]", proc2.stdout)
        self.assertIn("TOTAL de achados: 0", proc2.stdout)
        self.assertEqual((project.root / "project.json").read_bytes(), legacy)


if __name__ == "__main__":
    unittest.main()
