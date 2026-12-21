import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import w40k_audit as audit
import w40k_gender as gender
import w40k_project as wp


def report(en, pt):
    return gender.diagnose_strings({'u': {'Text': en}}, {'u': {'Text': pt}}, wp.TRACK_FULL)


class TestGender(unittest.TestCase):
    def test_render_both_types_and_empty_side(self):
        text = '{name}: {mf|ele|ela} {rt_mf||também} {nc|a|b}'
        self.assertEqual(gender.render(text, female=False), '{name}: ele  {nc|a|b}')
        self.assertEqual(gender.render(text, female=True), '{name}: ela também {nc|a|b}')

    def test_multiple_and_case(self):
        result = report('Words', '{mf|Seu|Sua} nome, {rt_mf|seus|suas} olhos e de {mf|seu|sua}.')
        self.assertEqual(result['affected_strings'], 1)
        self.assertEqual(result['counts']['possessive'], 2)
        self.assertEqual(result['counts']['dangling'], 1)
        self.assertIn('Seu nome', result['findings'][0]['display'])
        self.assertIn('Sua nome', result['findings'][0]['expected'])

    def test_structure(self):
        self.assertEqual(report('{mf|he|she}', '{rt_mf|ele|ela}')['counts']['count'], 1)
        self.assertEqual(report('test', '{mf|a|b|c}')['counts']['broken'], 1)
        self.assertEqual(report('test', '{mf|a|b')['counts']['broken'], 1)

    def test_localized_sides_and_extra_article(self):
        self.assertEqual(report('{mf|his|her} life', '{mf|sua|sua} vida')['total_findings'], 0)
        self.assertEqual(report('Keeper', '{mf|o|a} {mf|Guardião|Guardiã}')['total_findings'], 0)

    def test_copied_and_localized_suffix(self):
        self.assertEqual(report('{mf|H|Sh}e', '{mf|H|Sh}e')['counts']['copied'], 1)
        self.assertEqual(report('Brav{mf|o|a}', 'Brav{mf|o|a}')['total_findings'], 0)
        self.assertEqual(report('Brav{mf|o|a}', 'X{mf|o|a}')['counts']['copied'], 1)

    def test_ignored_source(self):
        self.assertEqual(report('[obsolete] abc', '{mf|seu|sua}')['total_strings'], 0)

    def test_project_cli_read_only_and_labels(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p = wp.Project.create(root)
            p.state['tracks'][wp.TRACK_PRESERVED]['file'] = 'output/out.json'
            p.state['input'] = {'file': 'input/en.json', 'strings': 3}
            p.save()
            en = root / 'input' / 'en.json'
            pt = root / 'output' / 'out.json'
            label = 'A long phrase with several words'
            for path, text in [(en, 'Look at {mf|his|her} hand.'), (pt, 'Veja {mf|seu|sua} mão.')]:
                rows = {k: {'Offset': 0, 'Text': v} for k, v in [('a', label), ('b', label), ('c', text)]}
                path.write_text(json.dumps({'strings': rows}), encoding='utf8')
            glossary = root / 'glossary.json'
            glossary.write_text(json.dumps({'terms': [], 'preserved_labels': {'a': label, 'b': 'old'}}))
            for track in [wp.TRACK_PRESERVED, wp.TRACK_FULL, None]:
                rows = audit.audit_output(pt, en, glossary, track=track)['rows']
                self.assertEqual([x['uuid'] for x in rows if x['legit']], ['a'] if track == wp.TRACK_PRESERVED else [])
            def snapshot():
                return {f: f.read_bytes() for f in root.rglob('*') if f.is_file()}
            before = snapshot()
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                gender.main(['--project', td, '--track', 'preserved', '--json'])
            self.assertEqual(json.loads(buf.getvalue())['total_findings'], 1)
            self.assertEqual(before, snapshot())
