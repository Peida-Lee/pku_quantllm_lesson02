"""Bounded feedback controller. Genomes are data, never executable Python."""
import math
from functools import reduce

FACTORS = ('reversal_w005', 'momentum_w020', 'momentum_skip5_w060', 'lowvol_w020',
           'liquidity_w020', 'lowrange_w020', 'amihud_w020', 'return_amount_corr_w020')
OPERATORS = ('add', 'drop', 'reweight', 'crossover')


def canonical(weights, max_components=3):
    if len(weights) != len(FACTORS):
        raise ValueError('Exactly eight weights are required')
    if any(type(x) is not int or x < 0 or x > 8 for x in weights):
        raise ValueError('Weights must be bounded nonnegative integers')
    active = [x for x in weights if x]
    if not active or len(active) > max_components:
        raise ValueError('Invalid component count')
    divisor = reduce(math.gcd, active)
    return tuple(x // divisor for x in weights)


def key(weights):
    return '_'.join(map(str, weights))


def formula(weights):
    parts = [f'{w}*rank({f})' for f, w in zip(FACTORS, weights) if w]
    return '(' + '+'.join(parts) + f')/{sum(weights)}'


def random_genome(rng):
    weights = [0] * len(FACTORS)
    for i in rng.choice(len(FACTORS), size=int(rng.integers(2, 4)), replace=False):
        weights[int(i)] = int(rng.integers(1, 5))
    return canonical(weights)


def mutate(parent, mate, operator, rng):
    weights = list(parent)
    active = [i for i, w in enumerate(weights) if w]
    if operator == 'drop' and len(active) > 1:
        weights[int(rng.choice(active))] = 0
    elif operator == 'reweight' and len(active) > 1:
        i = int(rng.choice(active))
        weights[i] = int(rng.integers(1, 5))
    elif operator == 'crossover':
        union = [i for i in range(len(weights)) if parent[i] or mate[i]]
        if len(union) > 3:
            union = list(map(int, rng.choice(union, size=3, replace=False)))
        weights = [min(8, parent[i] + mate[i]) if i in union else 0 for i in range(len(weights))]
    else:
        if len(active) == 3:
            weights[int(rng.choice(active))] = 0
        missing = [i for i, w in enumerate(weights) if not w]
        weights[int(rng.choice(missing))] = int(rng.integers(1, 5))
    return canonical(weights)


def operator_probabilities(stats):
    values = [(stats[op]['accepted'] + 1) / (stats[op]['attempted'] + 2) for op in OPERATORS]
    total = sum(values)
    return [x / total for x in values]


def fitness(periods, weights):
    """All inputs must be development periods; no evaluation metrics accepted."""
    if set(periods) != {'train_2021_2022', 'validation_2023_2024'}:
        raise ValueError('Fitness accepts only the two declared development periods')
    values = list(periods.values())
    robust_sharpe = min(float(x['execution']['metrics']['sharpe']) for x in values)
    worst_drawdown = max(abs(float(x['execution']['metrics']['max_drawdown'])) for x in values)
    return robust_sharpe - .5 * worst_drawdown - .01 * (sum(bool(w) for w in weights) - 1)


def promotion_reasons(candidate, parent, max_similarity):
    reasons = []
    if candidate.get('status') != 'complete':
        return ['evaluation_error']
    if candidate['fitness'] < parent['fitness'] + .02:
        reasons.append('fitness_gain_below_0.02')
    if max_similarity > .995:
        reasons.append('similarity_above_0.995')
    for name, value in candidate['periods'].items():
        if value['rank_ic']['mean'] is None or value['rank_ic']['mean'] <= 0:
            reasons.append(name + ':nonpositive_rank_ic')
        terminal = value['execution']['terminal']
        if terminal['writeoff_loss'] > 0:
            reasons.append(name + ':writeoff')
        nav = value['execution']['metrics']['final_nav']
        if terminal['residual_value'] > .01 * nav:
            reasons.append(name + ':residual_above_1pct')
    return reasons
