"""Sufficient weekly playoff scenarios, independent of unresolved tiebreakers."""
from itertools import product


def status(points, remaining, spots, divisions):
    names = list(points)
    groups = set(divisions.values()) if divisions else set()
    result = {}
    for team in names:
        rivals = [other for other in names if other != team]
        division_rivals = [other for other in rivals if divisions and divisions[other] == divisions[team]]
        division_berths = len(groups) if 1 < len(groups) <= spots else 0
        division_win = division_berths and all(points[team] > points[r] + remaining for r in division_rivals)
        division_possible = division_berths and all(points[r] <= points[team] + remaining for r in division_rivals)
        # Promoted division winners can only worsen an overall-record seed by D.
        catch_up = sum(points[r] + remaining >= points[team] for r in rivals)
        ahead = sum(points[r] > points[team] + remaining for r in rivals)
        result[team] = 'clinch' if division_win or catch_up + division_berths < spots else 'eliminate' if ahead >= spots and not division_possible else None
    return result


def compress(outcomes, count):
    """Cover true assignments by rectangles containing no false assignments."""
    left = set(outcomes)
    terms = []
    while left:
        seed = min(left)
        masks = [1 << value for value in seed]
        for i in range(count):
            for bit in (1, 2, 4):
                trial = masks.copy()
                trial[i] |= bit
                choices = [[v for v in range(3) if mask & (1 << v)] for mask in trial]
                covered = set(product(*choices))
                if covered <= outcomes:
                    masks = trial
        choices = [[v for v in range(3) if mask & (1 << v)] for mask in masks]
        left.difference_update(product(*choices))
        terms.append(masks)
    return sorted(terms, key=lambda term: sum(mask != 7 for mask in term))


def win_loss_conditions(terms):
    """Hide tie-dependent paths, retaining all-outcome guarantees for omitted games."""
    result = set()
    for term in terms:
        choices = [[7] if mask == 7 else [bit for bit in (1, 4) if mask & bit] for mask in term]
        result.update(product(*choices))
    # Removing tie branches can leave duplicate/subsumed alternatives.
    return [list(term) for term in sorted(result) if not any(
        other != term and all(a == 7 or a == b for a, b in zip(other, term))
        for other in result)]


def build_scenarios(records, matchups, week, completed_week, season_end, spots, divisions=None):
    result = dict(week=week, matchups=matchups, teams=[], already=[], note='')
    if week > season_end or completed_week >= season_end:
        result['note'] = 'The regular season is complete. No weekly clinch/elimination scenarios remain.'
        return result
    names = set(records)
    participants = [team for pair in matchups for team in pair]
    if not 0 < spots < len(names) or week != completed_week + 1 or set(participants) != names or len(participants) != len(names) or len(matchups) > 8 or len({r['games'] for r in records.values()}) != 1:
        result['note'] = 'Weekly scenarios are unavailable until complete regular-season records and matchups are available.'
        return result
    if divisions and (set(divisions) != names or None in divisions.values() or len(set(divisions.values())) > spots):
        result['note'] = 'Scenarios are unavailable for this division configuration.'
        return result
    base = {name: row['wins'] + row['ties'] * .5 for name, row in records.items()}
    before = status(base, season_end - completed_week, spots, divisions)
    result['already'] = [dict(team=team, kind=kind) for team, kind in before.items() if kind]
    possibilities = {(team, kind): set() for team in names if not before[team] for kind in ('clinch', 'eliminate')}
    for outcomes in product(range(3), repeat=len(matchups)):
        points = base.copy()
        for (home, away), outcome in zip(matchups, outcomes):
            gain = (1, .5, 0)[outcome]
            points[home] += gain
            points[away] += 1 - gain
        after = status(points, season_end - week, spots, divisions)
        for team, kind in after.items():
            if (team, kind) in possibilities:
                possibilities[team, kind].add(outcomes)
    for (team, kind), outcomes in sorted(possibilities.items()):
        if outcomes:
            conditions = win_loss_conditions(compress(outcomes, len(matchups)))
            if conditions:
                result['teams'].append(dict(team=team, kind=kind, conditions=conditions))
    result['note'] = 'Win/loss paths shown; ties remain in the calculations. Guaranteed record-based scenarios. Tiebreak-dependent paths and some remaining-schedule combinations may be unresolved. Refreshes with dashboard updates.'
    return result
