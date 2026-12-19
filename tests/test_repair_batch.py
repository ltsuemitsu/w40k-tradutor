# -*- coding: utf-8 -*-
"""Testes do applier generico de repairs (scripts/repair_batch.py).

Cobre as invariantes estruturais que protegem os masters durante um reparo
cirurgico: tags non-mf intactas, {mf|} so ambos os lados (sem destruir nem
deixar malformada), sem aninhamento, e os erros de UUID/old ausentes.
"""
import importlib.util
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "repair_batch", REPO_ROOT / "scripts" / "repair_batch.py")
assert _spec is not None and _spec.loader is not None
rb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rb)

U1 = "11111111-1111-1111-1111-111111111111"
U2 = "22222222-2222-2222-2222-222222222222"


def S(text):
    return {"Text": text}


class TestApplyRepairs(unittest.TestCase):
    def test_happy_path(self):
        strings = {U1: S("o soldado sorri")}
        touched, errors = rb.apply_repairs(strings, [{"u": "11111111", "old": "soldado", "new": "soldada"}], "P")
        self.assertEqual(errors, [])
        self.assertEqual(touched[U1], "o soldada sorri")

    def test_pure_does_not_mutate_input(self):
        strings = {U1: S("o soldado sorri")}
        rb.apply_repairs(strings, [{"u": "11111111", "old": "soldado", "new": "soldada"}], "P")
        self.assertEqual(strings[U1]["Text"], "o soldado sorri")

    def test_uuid_not_found(self):
        touched, errors = rb.apply_repairs({U1: S("x")}, [{"u": "99999999", "old": "x", "new": "y"}], "P")
        self.assertEqual(touched, {})
        self.assertEqual(errors, [("P", "99999999", "uuid_not_found")])

    def test_old_not_found(self):
        touched, errors = rb.apply_repairs({U1: S("o soldado")}, [{"u": "11111111", "old": "xyz", "new": "y"}], "P")
        self.assertEqual(touched, {})
        self.assertEqual(errors, [("P", "11111111", "old_not_found")])

    def test_non_mf_tag_changed(self):
        # trocar o corpo de {name} e proibido (tag non-mf deve ficar identica)
        touched, errors = rb.apply_repairs({U1: S("o {name} sorri")}, [{"u": "11111111", "old": "{name}", "new": "{nome}"}], "P")
        self.assertEqual(touched, {})
        self.assertEqual(errors, [("P", "11111111", "non_mf_tag_changed")])

    def test_mf_malformed(self):
        # deixar um {mf| sem fechar -> malformada
        touched, errors = rb.apply_repairs(
            {U1: S("a {mf|soldado|soldada} ri")},
            [{"u": "11111111", "old": "{mf|soldado|soldada}", "new": "{mf|soldado"}], "P")
        self.assertEqual(touched, {})
        self.assertEqual(errors, [("P", "11111111", "mf_malformed")])

    def test_mf_destroyed(self):
        # remover um par {mf|} existente -> destruido
        touched, errors = rb.apply_repairs(
            {U1: S("a {mf|soldado|soldada} ri")},
            [{"u": "11111111", "old": "{mf|soldado|soldada} ", "new": ""}], "P")
        self.assertEqual(touched, {})
        self.assertEqual(errors, [("P", "11111111", "mf_destroyed")])

    def test_nesting(self):
        # introduzir chaves aninhadas no texto visivel -> nesting
        touched, errors = rb.apply_repairs(
            {U1: S("{g|X}o soldado{/g}")},
            [{"u": "11111111", "old": "soldado", "new": "a{b"}], "P")
        self.assertEqual(touched, {})
        self.assertEqual(errors, [("P", "11111111", "nesting")])

    def test_mf_both_sides_allowed(self):
        touched, errors = rb.apply_repairs(
            {U1: S("a {mf|soldado|soldada} ri")},
            [{"u": "11111111", "old": "{mf|soldado|soldada}", "new": "{mf|guardiao|guardia}"}], "P")
        self.assertEqual(errors, [])
        self.assertEqual(touched[U1], "a {mf|guardiao|guardia} ri")

    def test_insert_new_mf_allowed(self):
        touched, errors = rb.apply_repairs(
            {U1: S("o soldado ri")},
            [{"u": "11111111", "old": "soldado", "new": "{mf|soldado|soldada}"}], "P")
        self.assertEqual(errors, [])
        self.assertEqual(touched[U1], "o {mf|soldado|soldada} ri")

    def test_track_filter(self):
        plan = [{"u": "11111111", "old": "soldado", "new": "soldada", "track": "F"}]
        touched, errors = rb.apply_repairs({U1: S("o soldado")}, plan, "P")
        self.assertEqual(touched, {})
        self.assertEqual(errors, [])
        touched, errors = rb.apply_repairs({U1: S("o soldado")}, plan, "F")
        self.assertEqual(touched[U1], "o soldada")

    def test_sequential_repairs_same_uuid(self):
        # dois repairs no mesmo uuid encadeiam sobre o texto ja tocado
        strings = {U1: S("o soldado forte")}
        plan = [{"u": "11111111", "old": "soldado", "new": "soldada"},
                {"u": "11111111", "old": "forte", "new": "fraca"}]
        touched, errors = rb.apply_repairs(strings, plan, "P")
        self.assertEqual(errors, [])
        self.assertEqual(touched[U1], "o soldada fraca")


if __name__ == "__main__":
    unittest.main()