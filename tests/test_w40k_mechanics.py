import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import w40k_mechanics as mm
import w40k_project as wp


def reasons(en, pt):
    return [r[1] for r in mm.check_pair(en, pt)]


class MechanicsTests(unittest.TestCase):
    def test_numbers_exclude_markup_and_ids(self):
        self.assertEqual(reasons('<indent=5%>5 + 2 × {uip|DC|19}</indent>',
                                 '<indent=5%>10 + 2 × {uip|DC|19}</indent>'), ['numbers'])
        self.assertEqual(reasons('18 damage', '13 de dano'), ['numbers'])
        self.assertFalse(reasons('2.5% damage', '2,5% de dano'))

    def test_signs(self):
        self.assertIn('operators', reasons('−{uip|DC|123} penalty', 'penalidade de {uip|DC|123}'))
        self.assertIn('operators', reasons('−15% damage', '+15% de dano'))
        self.assertFalse(reasons('−50% damage', '50% menos dano'))
        self.assertIn('operators', reasons('5 × 2', '5 ÷ 2'))

    def test_stats(self):
        self.assertFalse(reasons('2AP + 3MP + FEL', '2PA + 3PM + FEL'))
        self.assertIn('stats', reasons('2 × TGH', '2 × FEL'))

    def test_links_not_just_counts(self):
        a, b, end = '{g|Encyclopedia:A}', '{g|Encyclopedia:B}', '{/g}'
        good = a + 'a' + end + b + 'b' + end
        self.assertIn('links', reasons(good, a + 'a' + b + 'b' + end + end))
        self.assertIn('links', reasons(good, end + a + b + end))
        self.assertFalse(reasons(good, b + 'b' + end + a + 'a' + end))

    def test_rich_text(self):
        self.assertEqual(reasons('<u>5</u>', '<u>5'), ['markup'])
        self.assertEqual(reasons('<indent=5%>a</indent>', 'a</indent>'), ['markup'])
        self.assertEqual(reasons('<b><i>a</i></b>', '<b><i>a</b></i>'), ['markup'])

    def test_rounds(self):
        self.assertEqual(reasons('This turn and next round', 'Neste turno e no próximo turno'), ['duration'])
        self.assertFalse(reasons('This turn and next round', 'Neste turno e na próxima rodada'))
        self.assertFalse(reasons('[obsolete] 1 round', '2 turnos'))
        self.assertFalse(reasons('Turn away', 'Vire-se'))
        link = '{g|Encyclopedia:Round}'
        self.assertIn('duration', reasons('one ' + link + 'round{/g}', 'um ' + link + 'rodada{/g}'))
        self.assertFalse(reasons('one ' + link + 'round{/g}', 'uma ' + link + 'rodada{/g}'))

    def test_injury_is_not_wounds(self):
        self.assertIn('collision', reasons('Fresh injury', 'Ferimento recente'))
        self.assertFalse(reasons('Heal wounds and treat injuries', 'Restaurar ferimentos e tratar lesões'))
        tag = '{g|Encyclopedia:Injury}'
        self.assertIn('collision', reasons(tag + 'injury{/g}', tag + 'ferimento{/g}'))
        self.assertFalse(reasons('Her injuries hurt.', 'Seus ferimentos doíam.'))

    def test_terms(self):
        self.assertIn('variant', reasons('Available Characteristics', 'Atributos disponíveis'))
        self.assertIn('variant', reasons('Parry bonus', 'Bônus de Aparada'))
        self.assertFalse(reasons('Can parry attacks', 'Pode aparar ataques'))
        self.assertFalse(reasons('Resolve a problem', 'Resolver um problema'))

    def test_glossary(self):
        data = json.loads((Path(__file__).resolve().parents[1] / 'glossary.json').read_text(encoding='utf8'))
        terms = {item['term_english']: item for item in data['terms']}
        for key, value in [('Steel Resolve', 'Determinação de Aço'),
                           ('Bolstering Resolve', 'Determinação Reforçada')]:
            self.assertEqual(terms[key]['term_translated'], value)
            self.assertTrue(terms[key]['preserve'])

    def test_cli_read_only(self):
        with tempfile.TemporaryDirectory() as folder:
            p = wp.Project.create(Path(folder) / 'proj')
            p.state['input'] = {'file': 'input/en.json', 'strings': 1}
            p.state['tracks'] = {wp.TRACK_FULL: {'file': 'output/pt.json'}}
            p.save()
            for name, text in [('input/en.json', '1 round'), ('output/pt.json', '1 turno')]:
                (p.root / name).write_text(json.dumps({'strings': {'u': {'Text': text, 'Offset': 0}}}), encoding='utf8')
            def snapshot():
                return {f: f.read_bytes() for f in p.root.rglob('*') if f.is_file()}
            before = snapshot()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(mm.main(['--project', str(p.root), '--track', 'full', '--json']), 0)
            findings = json.loads(out.getvalue())['tracks']['full']['findings']
            self.assertEqual([(f['uuid'], f['reason']) for f in findings], [('u', 'duration')])
            self.assertEqual(before, snapshot())
