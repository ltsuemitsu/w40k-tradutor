"""Read-only EN/PT mechanics checks. Findings are review hints, not release gates."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re

import w40k_project as wp

GROUP_NAMES_PT = {'structure': 'Estrutura', 'formula': 'Fórmulas', 'terms': 'Terminologia'}
REASON_NAMES_PT = {
    'links': 'Ordem dos links', 'markup': 'Formatação', 'numbers': 'Valores numéricos',
    'operators': 'Operadores e sinais', 'stats': 'Siglas', 'duration': 'Rodada e turno',
    'collision': 'Lesão e ferimentos', 'variant': 'Variante mecânica',
}
REASONS = tuple(REASON_NAMES_PT)
_LINK = re.compile(r'\{(?:g\|[^{}]+|/g)\}')
_RICH = re.compile(r'<(/?)(indent|color|size|u|b|i)(?:=[^<>]+)?>', re.I)
_TAG = re.compile(r'\{[^{}]*\}')
_NUMBER = re.compile(r'\d+(?:[.,]\d+)?')
_STATS = re.compile(r'(?<![A-Za-z_])(?:WS|BS|STR|TGH|AGI|INT|PER|WP|FEL|AP|MP|PA|PM)\b')
_MECH = re.compile(r'\d|%|\{g\|Encyclopedia:|\{uip\||\b(?:combat|attacks?|damage|bonus|penalty|tests?|cooldown|talents?|weapons?|medikit|traumas?|characters?|effects?|wielder|wearer|skills?)\b', re.I)
_INJURY = re.compile(r'\{g\|Encyclopedia:Injury\}([^{}]+)\{/g\}')
_VARIANTS = [
    (r'characteristics?', r'atributos?', 'Característica'),
    (r'resolve', r'resolução', 'Determinação'),
    (r'armour penetration', r'perfuração de armadura', 'Penetração de Armadura'),
    (r'wounds?', r'pontos de vida|feridas não temporárias', 'Ferimentos'),
    (r'psy rating', r'(?:grau|índice|classificação) psíquic[oa]', 'Nível Psíquico'),
    (r'parry', r'aparagem|aparada|(?:teste de|bônus de|% de|esquiva e|o) aparar|tentativa falha de defesa', 'Aparo'),
]
_TERMS = [(re.compile(r'\b(?:' + a + r')\b', re.I), re.compile(r'\b(?:' + b + r')\b', re.I), label)
          for a, b, label in _VARIANTS]


def _structure(text):
    depth = 0
    for match in _LINK.finditer(text):
        depth += -1 if match[0] == '{/g}' else 1
        if depth not in (0, 1):
            return 'fechamento antecipado' if depth < 0 else 'link aninhado'
    return 'link aberto' if depth else ''


def _format(text):
    stack = []
    tokens = Counter()
    for match in _RICH.finditer(text):
        tokens[match[0]] += 1
        if not match[1]:
            stack.append(match[2].lower())
        elif not stack or stack.pop() != match[2].lower():
            return tokens, False
    return tokens, not stack


def _visible(text):
    def show(match):
        token = match[0]
        if token.startswith(('{mf|', '{rt_mf|', '{nc|')):
            return token[1:-1].split('|', 1)[1].replace('|', ' ')
        return '' if token.startswith(('{g|', '{/g}')) else '¤'
    return _TAG.sub(show, _RICH.sub('', text)).replace('−', '-').replace('–', '-')


def _formula(a, b):
    def values(text):
        return [v.replace(',', '.') for v in _NUMBER.findall(text)
                if not re.fullmatch('[01]{8,}', v)]

    def operators(text):
        return Counter(re.findall(r'[+\-](?=\s*(?:\d|¤|\())|(?<= )\+(?= [A-Za-zÀ-ÿ])|[%×÷]', text))

    expected, actual = values(a), values(b)
    if Counter(expected) != Counter(actual) and not re.fullmatch(r'\d+(st|nd|rd|th) [A-Za-z]+', a):
        yield 'numbers', 'EN → PT', ' '.join(actual), ' '.join(expected)
    left, right = operators(a), operators(b)
    # “50% menos” can legitimately express “−50%”. A reversed sign is not equivalent.
    if left != right:
        missing = left - right
        if re.search(r'\b(?:menos|reduz\w*|perde\w*)\b|penalidade de \d', b, re.I):
            missing.pop('-', None)
        if re.search(r'\b(?:mais|ganha\w*)\b', b, re.I):
            missing.pop('+', None)
        if missing or right - left:
            yield 'operators', 'Sinais', ' '.join(right.elements()), ' '.join(left.elements())
    aliases = {'AP': 'PA', 'MP': 'PM'}
    expected = [aliases.get(v, v) for v in _STATS.findall(a)]
    actual = _STATS.findall(b)
    if expected and Counter(expected) != Counter(actual):
        yield 'stats', 'Siglas', ' '.join(actual), ' '.join(expected)


def _terms(a, b, raw):
    # Only count unlinked durations: links have an independent semantic check.
    rounds = len(re.findall(r'\brounds?\b', a, re.I))
    turns = len(re.findall(r'\bturns?\b', a, re.I))
    rodadas = len(re.findall(r'\brodadas?\b', b, re.I))
    turnos = len(re.findall(r'\bturnos?\b', b, re.I))
    if rounds > rodadas and turnos:
        yield 'duration', 'round', 'turno', 'rodada'
    if turns > turnos and rodadas > rounds:
        yield 'duration', 'turn', 'rodada', 'turno'
    injury_context = (re.fullmatch(r'(?:fresh |old )?injur(?:y|ies)', a, re.I) or
                      re.search(r'\b(?:fresh|old|traumas?|medikit|medicae|damage|treating|unconscious)\b|◆', a, re.I))
    if (any(re.search('feriment', v, re.I) for v in _INJURY.findall(raw)) or
            (injury_context and re.search(r'\binjur(?:y|ies)\b', a, re.I) and re.search(r'\bferimentos?\b', b, re.I)
             and not re.search(r'\bles(?:ão|ões)\b', b, re.I))):
        yield 'collision', 'Injury', 'ferimento', 'lesão (Wounds = ferimentos)'
    for source, variant, canonical in _TERMS:
        if source.search(a):
            found = variant.search(b)
            if found:
                yield 'variant', canonical, found[0], canonical
    if a.strip().lower() in ('parry', '(parry)') and 'aparar' in b.lower():
        yield 'variant', 'Parry', 'Aparar', 'Aparo (se substantivo)'


_ENC = re.compile(r'\{g\|Encyclopedia:[^{}]+\}[^{}]*\{/g\}')


def check_pair(en, pt):
    """Yield group, reason, key, display and expected for one aligned pair."""
    if not en or not pt or en.lstrip().lower().startswith('[obsolete]'):
        return
    if '{' in en or '{' in pt:
        if re.search(r'\b(?:um(?: único)?|(?:no|do|o) (?:primeiro|próximo)) \{g\|Encyclopedia:Round\}rodada\b', pt, re.I):
            yield 'terms', 'duration', 'Round', 'concordância masculina', 'rodada (feminino)'
        issue = _structure(pt)
        if issue and issue != _structure(en):
            yield 'structure', 'links', 'g', issue, 'links separados e balanceados'
        if Counter(_LINK.findall(en)) != Counter(_LINK.findall(pt)):
            yield 'structure', 'links', 'g', 'destinos ou quantidade diferentes', 'mesmos links do EN'
    if '<' in en or '<' in pt:
        source, valid = _format(en)
        target, ok = _format(pt)
        if source != target or (valid and not ok):
            yield 'structure', 'markup', 'Rich text', 'tags divergentes', 'pares e atributos do EN'
    mechanical = bool(_MECH.search(en))
    if not mechanical and len(en) > 65 and not _STATS.search(en) and not re.search(r'\brounds?\b', en, re.I):
        return
    a, b = _visible(en), _visible(pt)
    if mechanical or (_STATS.search(a) and en != pt):
        for finding in _formula(a, b):
            yield 'formula', *finding
    if 'Encyclopedia:' in en or 'Encyclopedia:' in pt:
        a, b = (_visible(_ENC.sub(' ◆ ', t)) for t in (en, pt))
    for finding in _terms(a, b, pt):
        yield 'terms', *finding


def diagnose_strings(source, target, track):
    findings = []
    counts = dict.fromkeys(REASONS, 0)
    checked = 0
    for uid, entry in target.items():
        if uid not in source:
            continue
        en, pt = source[uid]['Text'], entry['Text']
        checked += 1
        for group, reason, key, display, expected in check_pair(en, pt):
            counts[reason] += 1
            findings.append(dict(uuid=uid, track=track, group=group, reason=reason, key=key,
                                 display=display, expected=expected, window=pt, message=en))
    return dict(total_strings=checked, total_findings=len(findings), counts=counts, findings=findings)


def diagnose_project(project, tracks=None):
    path = project.input_path()
    if not path or not path.is_file():
        raise wp.ProjectError('Original EN não encontrado.')
    source = wp.load_localization(path)['strings']
    reports = {}
    for track in tracks or (wp.TRACK_PRESERVED, wp.TRACK_FULL):
        path = project.track_path(track)
        if path and path.is_file():
            reports[track] = diagnose_strings(source, wp.load_localization(path)['strings'], track)
    if not reports:
        raise wp.ProjectError('Nenhuma tradução disponível para as trilhas selecionadas.')
    return dict(tracks=reports, total_findings=sum(r['total_findings'] for r in reports.values()))


def main(argv=None):
    parser = argparse.ArgumentParser(description='Diagnóstico mecânico (somente leitura)')
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--track', choices=(wp.TRACK_PRESERVED, wp.TRACK_FULL))
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try:
        report = diagnose_project(wp.Project.open(args.project, read_only=True),
                                  [args.track] if args.track else None)
    except (OSError, ValueError, wp.ProjectError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(report))
    else:
        for track, result in report['tracks'].items():
            print(f"{track}: {result['total_findings']} alertas em {result['total_strings']} textos")
            for item in result['findings']:
                print(item['uuid'], REASON_NAMES_PT[item['reason']], item['display'], '->', item['expected'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
