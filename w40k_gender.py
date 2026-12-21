"""Diagnóstico de gênero PT-BR sem alteração do projeto ou dos masters."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re

import w40k_project as wp

GROUP_NAMES_PT = {'agreement': 'Concordância', 'source': 'Original', 'structure': 'Estrutura'}
REASON_NAMES_PT = {
    'possessive': 'Possessivo variável', 'dangling': 'Possessivo isolado',
    'copied': 'Par igual ao EN', 'broken': 'Tag incompleta', 'count': 'Quantidade divergente',
}
REASONS = tuple(REASON_NAMES_PT)
_START = re.compile(r'\{((?:rt_)?mf)\|', re.I)
_PAIR = re.compile(r'\{((?:rt_)?mf)\|([^{}|]*)\|([^{}|]*)\}', re.I)
_POSSESSIVES = {('seu', 'sua'), ('seus', 'suas')}


def render(text, *, female):
    """Simula a mesma escolha em todas as tags mf e rt_mf, sem tocar nas demais."""
    return _PAIR.sub(lambda m: m[3 if female else 2], text)


def copied_pair(en, pt, match):
    """Par herdado com letras. Um sufixo compartilhado em Bravo/Brava é válido."""
    token = match[0]
    if token not in en or not re.search('[a-z]', token.split('|', 1)[1], re.I):
        return False
    return not (token.lower() == '{mf|o|a}' and
                pt[:match.start()].lower().endswith('brav') and
                ('brav' + token).lower() in en.lower())


def _issues(en, pt):
    source = Counter(m[1].lower() for m in _START.finditer(en))
    target = Counter(m[1].lower() for m in _START.finditer(pt))
    for kind in sorted(source.keys() | target.keys()):
        # More tags may be needed in PT (article + title). Never accept a loss.
        if source[kind] > target[kind]:
            yield 'structure', 'count', kind, 0
    for m in _START.finditer(pt):
        pair = _PAIR.match(pt, m.start())
        if not pair:
            yield 'structure', 'broken', m[1], m.start()
            continue
        if (pair[2].lower(), pair[3].lower()) in _POSSESSIVES:
            tail = pt[pair.end():].lstrip()
            reason = 'dangling' if not tail or tail.startswith(('.', ',', '!', '?', ';', ':', '…', '{/')) else 'possessive'
            yield 'agreement', reason, pair[0], pair.start()
        elif copied_pair(en, pt, pair):
            yield 'source', 'copied', pair[0], pair.start()


def diagnose_strings(source, target, track):
    findings = []
    counts = dict.fromkeys(REASONS, 0)
    checked = 0
    for uid, entry in target.items():
        if uid not in source:
            continue
        en, pt = source[uid]['Text'], entry['Text']
        if en.lstrip().lower().startswith(('[obsolete]', '[draft]')):
            continue
        checked += 1
        if not (_START.search(pt) or _START.search(en)):
            continue
        for group, reason, key, offset in _issues(en, pt):
            counts[reason] += 1
            left, right = max(0, offset - 42), offset + len(key) + 54
            # Render before slicing at the outside edges so adjacent tags stay whole.
            a = render(pt[:offset], female=False)[-42:]
            b = render(pt[:offset], female=True)[-42:]
            male = a + render(pt[offset:], female=False)[:64]
            female = b + render(pt[offset:], female=True)[:64]
            findings.append(dict(uuid=uid, track=track, group=group, reason=reason,
                                 key=key, offset=offset, display=male, expected=female,
                                 window=pt[left:right], message=en))
    return dict(total_strings=checked, total_findings=len(findings), counts=counts,
                affected_strings=len({r['uuid'] for r in findings}), findings=findings)


def diagnose_project(project, tracks=None):
    path = project.input_path()
    if not path or not path.is_file():
        raise wp.ProjectError('Original EN não encontrado.')
    source = wp.load_localization(path)['strings']
    reports = {}
    for track in tracks or (wp.TRACK_PRESERVED, wp.TRACK_FULL):
        output = project.track_path(track)
        if output and output.is_file():
            reports[track] = diagnose_strings(source, wp.load_localization(output)['strings'], track)
    if not reports:
        raise wp.ProjectError('Nenhuma tradução disponível nas trilhas selecionadas.')
    return dict(tracks=reports, total_findings=sum(x['total_findings'] for x in reports.values()))


def main(argv=None):
    parser = argparse.ArgumentParser(description='Concordância dinâmica (somente leitura)')
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--track', choices=(wp.TRACK_PRESERVED, wp.TRACK_FULL))
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try:
        project = wp.Project.open(args.project, read_only=True)
        report = diagnose_project(project, [args.track] if args.track else None)
    except (OSError, ValueError, wp.ProjectError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(report))
    else:
        for track, result in report['tracks'].items():
            print(f"{track}: {result['total_findings']} alertas em {result['affected_strings']} textos")
            for item in result['findings']:
                print(item['uuid'], REASON_NAMES_PT[item['reason']],
                      'M:', item['display'], 'F:', item['expected'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
