"""Real-data evolution, same-budget random control and frozen historical review."""
import os
for name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS', 'ARROW_NUM_THREADS'):
    os.environ[name] = '1'

import argparse
import gc
import json
import math
import sys
import threading
import time
import traceback
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import psutil
import pyarrow as pa
import pyarrow.feather as feather
from scipy.stats import rankdata
from threadpoolctl import threadpool_limits, threadpool_info

from runtime import ROOT, now, clean, save, digest, reserve_performance_cores
from evolution import (FACTORS, OPERATORS, canonical, key, formula, mutate, random_genome,
                       operator_probabilities, fitness, promotion_reasons)

sys.path.insert(0, str(ROOT / 'vendor'))
from lab import Config, Market, simulate
from v4_factors import FactorEngine, FACTOR_SPECS

pa.set_cpu_count(1)
pa.set_io_thread_count(1)
DEVELOPMENT = {'train_2021_2022': ('2021-01-04', '2022-12-30'),
               'validation_2023_2024': ('2023-01-03', '2024-12-31')}
HISTORICAL = {'history_2025': ('2025-01-02', '2025-12-31'),
              'history_2026': ('2026-01-05', '2026-10-16')}
SCENARIOS = {'base': (1., .01), 'double_cost': (2., .01), 'capacity_0p1pct': (1., .001)}


def base_config(start='2021-01-04', end='2024-12-31', **overrides):
    values = dict(start=start, end=end, capital=1_000_000_000., top_n=100, rebalance='weekly',
                  min_history=120, min_price=2., min_avg_amount=20_000_000., min_active_days20=18,
                  commission=.0001, min_commission=5., slippage=.0005, cash_buffer=.01,
                  max_participation=.01, open_guard=.048, writeoff_missing_days=20,
                  execution_model='daily_conservative', st_policy='price_proxy', universe='all_a',
                  liquidity_top_n=0, risk_proxy_window=20, max_daily_participation=.01,
                  liquidate_end=True, wind_down_days=20)
    values.update(overrides)
    return Config.from_dict(values)


def load_market(source, cutoff=None):
    """Only expose prefix rows to the controller; preserve original date positions."""
    market = Market.__new__(Market)
    market.source, market.raw = str(source), {}
    with zipfile.ZipFile(source) as archive:
        for field in ('open', 'high', 'low', 'close', 'amt', 'cumadj', 'num_trades'):
            table = feather.read_table(pa.BufferReader(archive.read(f'feathers/{field}.feather')))
            dates = pd.DatetimeIndex(table['date'].to_numpy())
            selected = np.flatnonzero(dates <= cutoff) if cutoff else np.arange(len(dates))
            if not np.array_equal(selected, np.arange(len(selected))):
                raise ValueError('Data must be an uncompressed chronological prefix')
            symbols = np.array(table.column_names[1:])
            if not market.raw:
                market.dates, market.symbols = dates[selected], symbols
            elif not market.dates.equals(dates[selected]) or not np.array_equal(market.symbols, symbols):
                raise ValueError('Seven source matrices are not aligned')
            market.raw[field] = np.column_stack([table.column(i).slice(0, len(selected)).to_numpy()
                                                 for i in range(1, table.num_columns)])
    if not market.dates.is_monotonic_increasing or market.dates.has_duplicates:
        raise ValueError('Source calendar is not increasing and unique')
    market.prepare()
    return market


def hac_mean(values, lag=5):
    x = np.asarray(values, dtype=float)
    valid = np.isfinite(x)
    n = int(valid.sum())
    mean = float(x[valid].mean()) if n else None
    out = dict(n=n, mean=mean, lag=lag, se=None, t=None, p_raw=None, ci95_low=None, ci95_high=None)
    if n < 20:
        return out
    centered = np.where(valid, x - mean, 0.)
    meat = float(centered @ centered)
    for k in range(1, min(lag, len(x) - 1) + 1):
        meat += 2 * (1 - k / (lag + 1)) * float(centered[k:] @ centered[:-k])
    se = math.sqrt(max(0., meat * n / (n - 1) / n**2))
    out.update(se=se, ci95_low=mean - 1.959963984540054 * se, ci95_high=mean + 1.959963984540054 * se)
    if se > 0:
        out.update(t=mean / se, p_raw=math.erfc(abs(mean / se) / math.sqrt(2)))
    return out


def rank_rows(x):
    return rankdata(x, method='average', nan_policy='omit', axis=1)


def row_correlation(x, y):
    common = np.isfinite(x) & np.isfinite(y)
    count = common.sum(axis=1)
    safe = np.maximum(count, 1)
    a = np.where(common, x, 0.)
    b = np.where(common, y, 0.)
    a = np.where(common, a - a.sum(axis=1)[:, None] / safe[:, None], 0.)
    b = np.where(common, b - b.sum(axis=1)[:, None] / safe[:, None], 0.)
    denominator = np.sqrt(np.sum(a * a, axis=1) * np.sum(b * b, axis=1))
    result = np.full(len(x), np.nan)
    np.divide(np.sum(a * b, axis=1), denominator, out=result, where=(count >= 30) & (denominator > 0))
    return result, count


class View:
    def __init__(self, market, progress=None):
        self.market = market
        common = market.eligible(base_config()).copy()
        engine = FactorEngine(market, max_cache=0)
        for fid in FACTORS:
            common &= np.isfinite(engine.compute(fid))
            if progress:
                progress('common_mask:' + fid)
        self.common = common
        self.features = []
        denominator = np.maximum(common.sum(axis=1), 1)[:, None]
        for fid in FACTORS:
            raw = engine.compute(fid)
            rank = rank_rows(np.where(common, raw, np.nan)) / denominator
            rank = rank.astype(np.float32)
            rank.setflags(write=False)
            self.features.append(rank)
            if progress:
                progress('rank_feature:' + fid)
        engine.clear()
        # t-close signal; t+1 opening entry, t+6 opening exit. Every intervening
        # opening must exist. Missing source dates remain explicit NaN positions.
        opening = market.open
        valid = np.isfinite(opening) & (opening > 0) & np.isfinite(market.raw['cumadj']) & (market.raw['cumadj'] > 0)
        target = np.full(opening.shape, np.nan)
        path = np.logical_and.reduce([valid[k:k + len(opening) - 6] for k in range(1, 7)])
        with np.errstate(all='ignore'):
            values = opening[6:] / opening[1:-5] - 1
        target[:-6] = np.where(path, values, np.nan)
        self.target = target
        self.label_rank = rank_rows(np.where(common & np.isfinite(target), target, np.nan))
        valid_sample = np.flatnonzero(common & (market.dates >= '2021-01-04')[:, None])
        self.sample_indices = valid_sample[np.linspace(0, len(valid_sample) - 1, min(8192, len(valid_sample)), dtype=int)]
        # Prewarm immutable old-engine execution metadata before parallel reads.
        from execution_metadata import corporate_action_mask
        corporate_action_mask(market)
        pa.set_cpu_count(1)
        pa.set_io_thread_count(1)

    def score(self, weights):
        result = np.zeros(self.common.shape, dtype=np.float64)
        for weight, feature in zip(weights, self.features):
            if weight:
                result += weight * feature
        result /= sum(weights)
        return np.where(self.common, result, np.nan)

    def embedding(self, weights):
        result = np.zeros(len(self.sample_indices), dtype=float)
        for weight, feature in zip(weights, self.features):
            if weight:
                result += weight * feature.ravel()[self.sample_indices]
        return result / sum(weights)

    def information(self, score, period):
        ranks = rank_rows(np.where(self.common & np.isfinite(self.target), score, np.nan))
        ic, count = row_correlation(ranks, self.label_rank)
        start, end = period
        dates = self.market.dates
        indices = np.arange(len(dates))
        in_period = np.zeros(len(dates), dtype=bool)
        in_period[:-6] = (dates[1:-5] >= start) & (dates[6:] <= end)
        selected = indices[(dates >= start) & (dates <= end)]
        masked = np.where(in_period, ic, np.nan)
        daily = pd.DataFrame({'signal_date': dates[selected].strftime('%Y-%m-%d'),
                              'rank_ic': masked[selected], 'pairs': np.where(in_period[selected], count[selected], 0)})
        return hac_mean(masked[selected]), daily


class Evaluator:
    def __init__(self, view, output):
        self.view, self.output = view, Path(output)
        self.lock = threading.Lock()
        self.active, self.max_active, self.worker_ids = 0, 0, set()

    def evaluate(self, proposal):
        started = time.monotonic()
        folder = self.output / 'candidates' / proposal['id']
        folder.mkdir(parents=True, exist_ok=False)
        result = dict(proposal, formula=formula(proposal['weights']), status='running')
        with self.lock:
            self.active += 1
            self.max_active = max(self.active, self.max_active)
            self.worker_ids.add(threading.get_native_id())
        try:
            canonical(list(proposal['weights']))
            score = self.view.score(proposal['weights'])
            result['periods'] = {}
            for name, period in DEVELOPMENT.items():
                information, daily_ic = self.view.information(score, period)
                daily_ic.to_csv(folder / (name + '_rank_ic.csv'), index=False)
                cfg = base_config(*period)
                sim = simulate(self.view.market, score, cfg, keep_trades=False)
                sim['daily'].to_csv(folder / (name + '_account.csv.gz'), index=False, compression='gzip')
                execution = {k: v for k, v in sim.items() if k not in ('daily', 'trades', 'orders', 'holdings')}
                result['periods'][name] = {'rank_ic': information, 'execution': execution}
            result['fitness'] = fitness(result['periods'], proposal['weights'])
            result['status'] = 'complete'
        except Exception as exc:
            result.update(status='error', error=str(exc), traceback=traceback.format_exc())
        finally:
            with self.lock:
                self.active -= 1
        result['elapsed_seconds'] = time.monotonic() - started
        save(folder / 'result.json', result)
        return result

    def batch(self, proposals, workers):
        def guarded(proposal):
            try:
                return self.evaluate(proposal)
            except Exception as exc:
                # Includes directory/I/O failures that can occur before a
                # candidate's metric evaluation begins. Preserve the queue.
                result = dict(proposal, status='error', error=str(exc), traceback=traceback.format_exc())
                try:
                    save(self.output / 'failures' / (proposal['id'] + '.json'), result)
                except OSError:
                    pass
                return result
        with ThreadPoolExecutor(max_workers=workers) as executor:
            # map preserves proposal order; individual task errors are recorded
            # by evaluate(), so one failed candidate does not stop this queue.
            return list(executor.map(guarded, proposals))


def similarity(view, weights, others):
    score = view.embedding(weights)
    correlations = []
    for other in others:
        baseline = view.embedding(other['weights'])
        if np.std(score) > 0 and np.std(baseline) > 0:
            correlations.append(abs(float(np.corrcoef(score, baseline)[0, 1])))
    return max(correlations, default=0.)


def run(source, generations=4, per_generation=6, workers=4):
    started = time.monotonic()
    affinity = reserve_performance_cores()
    stamp = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d_%H%M%S')
    output = ROOT / ('run_' + stamp)
    output.mkdir(exist_ok=False)

    def progress(message, **details):
        value = {'at': now(), 'elapsed_seconds': time.monotonic() - started,
                 'message': message, **details}
        save(output / 'progress.json', value)
        print(json.dumps(clean(value), ensure_ascii=False), flush=True)

    protocol = {'frozen_at': now(), 'timezone': 'Asia/Shanghai',
                'source': {'path': str(source), 'size': source.stat().st_size, 'sha256': digest(source)},
                'course_issue': 'https://github.com/aslan9/pku_quantllm/issues/10',
                'teacher_attachment_status': 'blocked_by_Edge_manual_handoff_pending',
                'controller': 'deterministic_feedback_controller_designed_and_reviewed_by_Codex',
                'online_external_LLM_calls': 0, 'seed': 20261103,
                'generations': generations, 'children_per_generation': per_generation,
                'random_new_candidates': generations * per_generation,
                'shared_seed_evaluations': 8, 'development': DEVELOPMENT, 'historical_review': HISTORICAL,
                'historical_role': 'previously_observed_history; temporal code isolation, not independent confirmation',
                'fitness': 'min(train_net_Sharpe,validation_net_Sharpe)-0.5*worst_abs_drawdown-0.01*(components-1)',
                'promotion': 'fitness >= parent+0.02; both RankIC means positive; no writeoff; residual<=1% NAV; sampled abs correlation<=0.995',
                'search_space': 'nonnegative integer-weight combinations of eight fixed signed rank factors; <=3 components; canonical proportional weights deduplicated',
                'factor_specs': {k: FACTOR_SPECS[k] for k in FACTORS},
                'base_execution': asdict(base_config()), 'scenarios': SCENARIOS,
                'HAC': 'Bartlett lag5; finite-n correction; original source-date gaps preserved; normal approximation; raw P only',
                'failure_policy': 'record error, reject candidate, continue remaining queue',
                'resource_policy': affinity, 'workers': workers,
                'code_sha256': {name: digest(ROOT / name) for name in ('runtime.py', 'evolution.py', 'experiment.py')},
                'vendor_provenance': json.loads((ROOT / 'vendor_provenance.json').read_text(encoding='utf-8-sig'))}
    save(output / 'protocol.json', protocol)
    progress('loading_development_prefix_only')
    market = load_market(source, '2024-12-31')
    view = View(market, progress)
    save(output / 'source_audit.json', {'development_first': str(market.dates[0].date()),
                                      'development_last': str(market.dates[-1].date()),
                                      'development_dates': len(market.dates), 'symbols': len(market.symbols),
                                      'common_stock_dates': int(view.common.sum())})
    evaluator = Evaluator(view, output)
    # Cache all invariant eligibility keys before workers enter the simulator.
    for period in DEVELOPMENT.values():
        market.eligible(base_config(*period))
    seeds = []
    for i in range(len(FACTORS)):
        weights = tuple(int(j == i) for j in range(len(FACTORS)))
        seeds.append({'id': f'seed_{i:02d}', 'weights': weights, 'generation': 0,
                      'arm': 'shared_seed', 'parents': [], 'operator': 'seed'})
    records = evaluator.batch(seeds, workers)
    pool = [r for r in records if r['status'] == 'complete']
    if not pool:
        raise RuntimeError('Every seed failed; recorded candidate errors are retained')
    seed_best = max(pool, key=lambda r: (r['fitness'], r['id']))
    seen = {key(r['weights']) for r in seeds}
    rng = np.random.default_rng(20261103)
    stats = {op: {'attempted': 0, 'accepted': 0} for op in OPERATORS}
    generations_log = []
    for generation in range(1, generations + 1):
        parents = sorted(pool, key=lambda r: (-r['fitness'], r['id']))[:6]
        proposals = []
        probabilities = operator_probabilities(stats)
        attempts = 0
        while len(proposals) < per_generation and attempts < 10000:
            attempts += 1
            parent, mate = [parents[int(rng.integers(len(parents)))] for _ in range(2)]
            op = str(rng.choice(OPERATORS, p=probabilities))
            weights = mutate(parent['weights'], mate['weights'], op, rng)
            if key(weights) in seen:
                continue
            seen.add(key(weights))
            proposals.append({'id': f'evo_g{generation:02d}_{len(proposals):02d}', 'weights': weights,
                              'generation': generation, 'arm': 'evolution',
                              'parents': [parent['id'], mate['id']] if op == 'crossover' else [parent['id']],
                              'operator': op})
        progress('generation_evaluation', generation=generation, proposals=len(proposals))
        children = evaluator.batch(proposals, workers)
        by_id = {r['id']: r for r in pool}
        for child in children:
            parent = by_id[child['parents'][0]]
            maximum = similarity(view, child['weights'], pool) if child['status'] == 'complete' else None
            reasons = promotion_reasons(child, parent, maximum)
            child.update(accepted=not reasons, rejection_reasons=reasons, max_sample_abs_correlation=maximum,
                         parent_fitness=parent['fitness'])
            stats[child['operator']]['attempted'] += 1
            if child['accepted']:
                stats[child['operator']]['accepted'] += 1
                pool.append(child)
            save(output / 'candidates' / child['id'] / 'result.json', child)
        records.extend(children)
        best = max(pool, key=lambda r: (r['fitness'], r['id']))
        feedback = {'generation': generation, 'proposals': len(proposals),
                    'accepted_ids': [r['id'] for r in children if r['accepted']],
                    'best_id': best['id'], 'best_fitness': best['fitness'], 'best_formula': best['formula'],
                    'operator_statistics': json.loads(json.dumps(stats)),
                    'next_operator_probabilities': dict(zip(OPERATORS, operator_probabilities(stats))),
                    'failure_count': sum(r['status'] != 'complete' for r in children)}
        generations_log.append(feedback)
        save(output / 'feedback' / f'generation_{generation:02d}.json', feedback)
        save(output / 'candidates.json', records)
        progress('generation_complete', **feedback)
    evolved_best = max(pool, key=lambda r: (r['fitness'], r['id']))
    # This independent generator receives no evolution feedback or score values.
    random_rng = np.random.default_rng(17092026)
    random_seen = {key(r['weights']) for r in seeds}
    random_proposals = []
    while len(random_proposals) < generations * per_generation:
        weights = random_genome(random_rng)
        if key(weights) in random_seen:
            continue
        random_seen.add(key(weights))
        random_proposals.append({'id': f'random_{len(random_proposals):03d}', 'weights': weights,
                                 'generation': None, 'arm': 'random', 'parents': [], 'operator': 'independent_random'})
    progress('same_budget_random_control', proposals=len(random_proposals))
    random_records = evaluator.batch(random_proposals, workers)
    records.extend(random_records)
    random_pool = [seed_best]
    for item in random_records:
        maximum = similarity(view, item['weights'], records[:8]) if item['status'] == 'complete' else None
        reasons = promotion_reasons(item, seed_best, maximum)
        item.update(accepted=not reasons, rejection_reasons=reasons,
                    max_sample_abs_correlation=maximum, parent_fitness=seed_best['fitness'])
        if item['accepted']:
            random_pool.append(item)
        save(output / 'candidates' / item['id'] / 'result.json', item)
    random_best = max(random_pool, key=lambda r: (r['fitness'], r['id']))
    fixed_weights = (1, 0, 1, 1, 1, 0, 0, 0)
    fixed = {'id': 'previous_four_equal', 'weights': fixed_weights, 'formula': formula(fixed_weights)}
    selected = {'seed_champion': seed_best, 'evolution_champion': evolved_best,
                'random_champion': random_best, 'previous_four_equal': fixed}
    frozen = {'frozen_at': now(), 'selection_uses_only': list(DEVELOPMENT),
              'development_last_exposed_date': str(market.dates[-1].date()),
              'selected': {role: {k: r[k] for k in ('id', 'weights', 'formula')} for role, r in selected.items()},
              'generation_feedback': generations_log, 'operator_statistics': stats}
    save(output / 'selection_freeze.json', frozen)
    save(output / 'candidates.json', records)
    save(output / 'search_runtime.json', {'max_active_evaluations': evaluator.max_active,
                                        'distinct_worker_native_threads': sorted(evaluator.worker_ids),
                                        'numeric_pools': threadpool_info(), 'affinity': psutil.Process().cpu_affinity(),
                                        'rss_gib': psutil.Process().memory_info().rss / 2**30})
    del evaluator, view, market
    gc.collect()
    # Historical labels are first exposed to this stage after the JSON freeze.
    progress('selection_frozen_loading_full_history')
    full_market = load_market(source)
    full_view = View(full_market, progress)
    finals, failures = [], []
    unique = {}
    for role, spec in frozen['selected'].items():
        unique.setdefault(key(spec['weights']), {'spec': spec, 'roles': []})['roles'].append(role)
    for value in unique.values():
        spec, roles = value['spec'], value['roles']
        score = full_view.score(spec['weights'])
        for period_name, period in HISTORICAL.items():
            ic, daily_ic = full_view.information(score, period)
            for scenario, (multiplier, capacity) in SCENARIOS.items():
                folder = output / 'historical' / spec['id'] / period_name / scenario
                folder.mkdir(parents=True, exist_ok=False)
                try:
                    cfg = base_config(*period, max_participation=capacity, max_daily_participation=capacity)
                    sim = simulate(full_market, score, cfg, cost_multiplier=multiplier, keep_trades=True)
                    for name in ('daily', 'trades', 'orders', 'holdings'):
                        sim[name].to_csv(folder / (name + '.csv.gz'), index=False, compression='gzip')
                    daily_ic.to_csv(folder / 'rank_ic.csv', index=False)
                    item = {'id': spec['id'], 'roles': roles, 'period': period_name, 'scenario': scenario,
                            'weights': spec['weights'], 'formula': spec['formula'], 'rank_ic': ic,
                            'config': asdict(cfg), 'cost_multiplier': multiplier,
                            **{k: v for k, v in sim.items() if k not in ('daily', 'trades', 'orders', 'holdings')},
                            'directory': str(folder.relative_to(output))}
                    save(folder / 'summary.json', item)
                    finals.append(item)
                    progress('historical_scenario_complete', id=spec['id'], period=period_name, scenario=scenario)
                except Exception as exc:
                    failure = {'id': spec['id'], 'period': period_name, 'scenario': scenario,
                               'error': str(exc), 'traceback': traceback.format_exc()}
                    failures.append(failure)
                    save(folder / 'error.json', failure)
    result = {'status': 'computed_pending_validation', 'finished_at': now(), 'run': output.name,
              'source_dates': len(full_market.dates), 'symbols': len(full_market.symbols),
              'last_source_date': str(full_market.dates[-1].date()), 'selection_freeze': frozen,
              'candidate_count': len(records), 'candidate_failures': [r['id'] for r in records if r['status'] != 'complete'],
              'historical_scenarios': finals, 'historical_failures': failures,
              'elapsed_seconds': time.monotonic() - started}
    save(output / 'result.json', result)
    save(ROOT / 'latest_run.json', {'run': output.name})
    progress('computation_complete', candidate_count=len(records), historical_scenarios=len(finals), failures=len(failures))
    print('OUTPUT=' + str(output), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, default=ROOT.parent / 'feathers.zip')
    parser.add_argument('--generations', type=int, default=4)
    parser.add_argument('--per-generation', type=int, default=6)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if not 1 <= args.generations <= 8 or not 1 <= args.per_generation <= 12 or not 1 <= args.workers <= 4:
        parser.error('Budget bound exceeded')
    with threadpool_limits(limits=1):
        run(args.source, args.generations, args.per_generation, args.workers)
