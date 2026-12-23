"""Launch profiles are not QC rulers. Candidate outputs never authorize themselves."""
from dataclasses import dataclass

from . import codex_profile


@dataclass(frozen=True)
class Route:
    model: str
    response: str = ''  # exact OneAPI response id, never inferred from the request
    cli: str = ''
    effort: str = 'low'


ROUTES = {
    'oneapi-gpt62-sol': Route('gpt-6.2-sol', response='gpt-6.2-sol'),
    'oneapi-opus55': Route('Opus 5.5', response='Opus 5.5', effort=''),
    'codex-gpt63-astra': Route('gpt-6.3-astra', cli='codex-cli 0.177.4', effort='high'),
    'codex-gpt62-sol': Route(codex_profile.MODEL, cli=codex_profile.CLI_VERSION, effort='high'),
}
LEGACY_CODEX = 'codex-gpt62-sol'
PILOT_PROFILES = frozenset(ROUTES) - {LEGACY_CODEX}


def not_for_grading(entry):
    # Check both the marker and the known route id. An incomplete reject4
    # Codex entry may have lost the report envelope when copied out of it.
    return (bool(entry.get('pilot') or entry.get('notForGrading'))
            or any(entry.get('profile') == name for name in PILOT_PROFILES)
            or (entry.get('screenPolicy') == 'reject4' and
                (type(entry.get('nRuns')) is not int or entry['nRuns'] != 10)))


def not_for_card(entry):
    # Signed Codex vision entries are writable; unsigned pilot entries are not.
    # A trial must not update the tier or move the task between dataset splits.
    if not_for_grading(entry) or codex_profile.is_legacy(entry):
        return True
    if codex_profile.profile_of(entry) and codex_profile.has_vision(entry):
        # Formal signed Codex vision is writable; unsigned vision remains pilot-only.
        return not codex_profile.formal_vision(entry)
    return False


def screen(rows, policy):
    """Only lock a decision that no completion of ten valid trials could reverse."""
    if policy == 'fixed':
        return None
    if policy != 'reject4':
        raise ValueError('unknown screen policy')
    n = len(rows)
    if n >= 10:
        return None
    if any(type(row.get('passed')) is not bool for row in rows):
        raise ValueError('invalid trial outcome')
    k = sum(row['passed'] for row in rows)
    if k >= 4:
        return {'policy': policy, 'valid': n, 'full': k, 'possibleFullAt10': [k, k+10-n],
                'decision': 'screened-out', 'notForGrading': True}
    return None
