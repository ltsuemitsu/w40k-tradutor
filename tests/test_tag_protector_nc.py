"""{nc|a|b} (RT 1.7): lados visíveis para o LLM, delimitadores protegidos.

Regras do produto: nunca tocar o corpo de {...}; a única exceção eram os
lados de {mf|a|b}/{rt_mf|a|b}. O 1.7 trouxe {nc|escolha A|escolha B} —
texto visível que o jogo escolhe em tempo de execução — e os lados também
são texto: precisam ser traduzidos, com delimitadores e ordem intactos.
"""
import unittest

from tradutor import TagProtector, fullize_text, fullize_tag_violations


class NcTagProtectTests(unittest.TestCase):
    SRC = '{nc|Rogue Trader|Your Higherness}... {mf|his|her} word {name}'

    def test_sides_visible_delimiters_protected(self):
        protected, ph = TagProtector.protect(self.SRC)
        self.assertNotIn("{nc|", protected)
        self.assertNotIn("§TAG", "Rogue Trader")
        self.assertIn("Rogue Trader", protected)
        self.assertIn("Your Higherness", protected)
        delims = [v for v in ph.values() if v in ("{nc|", "|", "}")]
        self.assertEqual(delims.count("{nc|"), 1)
        self.assertEqual(delims.count("|"), 1)
        self.assertEqual(delims.count("}"), 1)
        # mf continua inteiro como um placeholder só
        self.assertIn("{mf|his|her}", ph.values())
        self.assertNotIn("his", protected)

    def test_round_trip(self):
        protected, ph = TagProtector.protect(self.SRC)
        self.assertEqual(TagProtector.restore(protected, ph), self.SRC)

    def test_three_sided_tag_keeps_all_delimiters(self):
        src = "x {nc|a|b|c} y"
        protected, ph = TagProtector.protect(src)
        self.assertNotIn("{nc|", protected)
        self.assertEqual(TagProtector.restore(protected, ph), src)
        self.assertEqual(sum(1 for v in ph.values() if v == "|"), 2)

    def test_sided_order_ok_and_broken(self):
        src = "A {nc|one|two} B {nc|three|four} C"
        protected, ph = TagProtector.protect(src)
        self.assertTrue(TagProtector.sided_order_ok(protected, ph))
        groups = TagProtector.sided_groups(ph)
        self.assertEqual([len(g) for g in groups], [3, 3])  # {nc| , | , } por tag
        # O texto entre delimitadores pode mudar (tradução); a ordem não.
        translated = protected.replace("one", "um").replace("two", "dois").replace("three", "três").replace("four", "quatro")
        self.assertTrue(TagProtector.sided_order_ok(translated, ph))
        # Um delimitador perdido (o modelo comeu um "}") reprova.
        lost = protected.replace(next(p for p in ph if ph[p] == "}"), "", 1)
        self.assertFalse(TagProtector.sided_order_ok(lost, ph))

    def test_nc_structure_ok(self):
        src = "a {nc|x|y} b {nc|p|q|r} c"
        self.assertTrue(TagProtector.nc_structure_ok(src, "A {nc|X|Y} B {nc|P|Q|R} C"))
        self.assertFalse(TagProtector.nc_structure_ok(src, "A {nc|X|Y} B"))            # tag sumiu
        self.assertFalse(TagProtector.nc_structure_ok(src, "A {nc|X|Y} B {nc|P|Q} C"))  # lado sumiu
        self.assertFalse(TagProtector.nc_structure_ok("a {nc|x|y} b", "a {nc|x|y} {nc|p|q} b"))  # tag inventada

    def test_no_leak(self):
        self.assertEqual(TagProtector.leak_scan(self.SRC), [])

    def test_case_insensitive_prefix(self):
        protected, ph = TagProtector.protect("{NC|Lord Captain|My Lady}")
        self.assertIn("Lord Captain", protected)
        self.assertEqual(TagProtector.restore(protected, ph), "{NC|Lord Captain|My Lady}")


class NcFullizeTests(unittest.TestCase):
    MAP = {"Rogue Trader": "Mercador Rogue", "God-Emperor": "Deus-Imperador"}

    def test_fullize_translates_each_side(self):
        src = '{nc|Rogue Trader|the God-Emperor} said'
        out = fullize_text(src, self.MAP)
        self.assertEqual(out, "{nc|Mercador Rogue|the Deus-Imperador} said")
        self.assertFalse(fullize_tag_violations(src, out))

    def test_fullize_keeps_prefix_case_and_side_count(self):
        src = "{NC|Rogue Trader|God-Emperor|plain} x"
        out = fullize_text(src, self.MAP)
        self.assertEqual(out, "{NC|Mercador Rogue|Deus-Imperador|plain} x")
        self.assertFalse(fullize_tag_violations(src, out))

    def test_fullize_never_touches_opaque_tags(self):
        src = '{g|f:abc}Rogue Trader{/g} {name}'
        out = fullize_text(src, self.MAP)
        self.assertEqual(out, "{g|f:abc}Mercador Rogue{/g} {name}")
        self.assertTrue(fullize_tag_violations(src, "{g|f:xyz}Mercador Rogue{/g} {name}"))


if __name__ == "__main__":
    unittest.main()
