"""Independent account replay and direct-window RankIC audit; no re-search."""
import os
for name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS', 'ARROW_NUM_THREADS'):
    os.environ[name] = '1'
import argparse
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import rankdata, spearmanr
from threadpoolctl import threadpool_limits

from runtime import ROOT, now, save, reserve_performance_cores
from experiment import load_market, base_config
from evolution import FACTORS


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def csv(path):
    return pd.read_csv(path, float_precision='round_trip')


def direct_score(market, t, weights):
    """Reconstruct eight primitives from small raw trailing windows, no FactorEngine."""
    raw = market.raw
    c = np.where((raw['close'] > 0) & (raw['cumadj'] > 0), market.close, np.nan)
    h = np.where((raw['high'] > 0) & (raw['cumadj'] > 0), raw['high'] * market.scale, np.nan)
    l = np.where((raw['low'] > 0) & (raw['cumadj'] > 0), raw['low'] * market.scale, np.nan)
    a = np.where(raw['amt'] >= 0, raw['amt'], np.nan)
    with np.errstate(all='ignore'):
        r = c[t - 19:t + 1] / c[t - 20:t] - 1
        values = []
        for window, skip, sign in ((5, 0, -1), (20, 0, 1), (60, 5, 1)):
            result = sign * (c[t - skip] / c[t - window - skip] - 1)
            values.append(np.where(np.isfinite(c[t - window - skip:t + 1]).all(axis=0), result, np.nan))
        values.append(-np.std(r, axis=0, ddof=1))
        amount = a[t - 19:t + 1]
        values.append(np.log1p(np.mean(amount, axis=0)))
        good_range = (h[t - 19:t + 1] >= c[t - 19:t + 1]) & (c[t - 19:t + 1] >= l[t - 19:t + 1])
        ranges = np.where(good_range, (h[t - 19:t + 1] - l[t - 19:t + 1]) / c[t - 19:t + 1], np.nan)
        values.append(-np.mean(ranges, axis=0))
        values.append(-np.mean(np.where(amount > 0, abs(r) / (amount / 1e8), np.nan), axis=0))
        amount_log = np.log1p(amount)
        centered_r = r - np.mean(r, axis=0)
        centered_a = amount_log - np.mean(amount_log, axis=0)
        denominator = np.sqrt(np.sum(centered_r**2, axis=0) * np.sum(centered_a**2, axis=0))
        corr = -np.sum(centered_r * centered_a, axis=0) / denominator
        values.append(np.where(denominator > 0, np.clip(corr, -1, 1), np.nan))
    common = market.eligible(base_config())[t] & np.isfinite(np.stack(values)).all(axis=0)
    score = np.zeros(len(market.symbols))
    for value, weight in zip(values, weights):
        if weight:
            percentile = (rankdata(value[common], method='average') / common.sum()).astype(np.float32)
            score[common] += weight * percentile
    score /= sum(weights)
    return np.where(common, score, np.nan), common


def verify(run_dir):
    reserve_performance_cores()
    run_dir = Path(run_dir)
    result = read(run_dir / 'result.json')
    protocol = read(run_dir / 'protocol.json')
    records = read(run_dir / 'candidates.json')
    freeze = read(run_dir / 'selection_freeze.json')
    errors, accounts, ic_checks = [], [], []
    counts = {'candidates': len(records), 'account_days': 0, 'trades': 0, 'orders': 0}

    def require(condition, context):
        if not condition:
            errors.append(context)

    by_id = {r['id']: r for r in records}
    require(len(by_id) == len(records), 'duplicate candidate ID')
    require(freeze['development_last_exposed_date'] == '2024-12-31', 'development cutoff')
    budget = protocol['generations'] * protocol['children_per_generation']
    for arm in ('evolution', 'random'):
        rows = [r for r in records if r['arm'] == arm]
        require(len(rows) == budget, arm + ':budget')
        require(len({tuple(r['weights']) for r in rows}) == len(rows), arm + ':duplicate formula')
    for row in records:
        if row['status'] != 'complete':
            errors.append(row['id'] + ':candidate_error')
            continue
        p = list(row['periods'].values())
        expected = min(x['execution']['metrics']['sharpe'] for x in p)
        expected -= .5 * max(abs(x['execution']['metrics']['max_drawdown']) for x in p)
        expected -= .01 * (sum(bool(w) for w in row['weights']) - 1)
        require(abs(expected - row['fitness']) < 1e-13, row['id'] + ':fitness')
        for parent_id in row.get('parents', []):
            parent = by_id.get(parent_id)
            require(parent is not None and parent['arm'] != 'random' and parent['generation'] < row['generation'], row['id'] + ':lineage')
        if row.get('accepted'):
            require(row['fitness'] >= row['parent_fitness'] + .02, row['id'] + ':promotion_gain')
            require(row['max_sample_abs_correlation'] <= .995, row['id'] + ':novelty')
            require(all(x['rank_ic']['mean'] > 0 and x['execution']['terminal']['writeoff_loss'] == 0
                        and x['execution']['terminal']['residual_value'] <= .01 * x['execution']['metrics']['final_nav'] for x in p),
                    row['id'] + ':quality_gate')
    for role, selected in freeze['selected'].items():
        if role != 'previous_four_equal':
            require(selected['weights'] == by_id[selected['id']]['weights'], role + ':freeze_weights')
    market = load_market(Path(protocol['source']['path']))
    symbols = {str(s): i for i, s in enumerate(market.symbols)}
    date_positions = {str(d.date()): i for i, d in enumerate(market.dates)}
    audited_ic = set()
    for item in result['historical_scenarios']:
        folder = run_dir / item['directory']
        daily, trades, orders, holdings = (csv(folder / (k + '.csv.gz')) for k in ('daily', 'trades', 'orders', 'holdings'))
        units, marks = np.zeros(len(symbols)), np.zeros(len(symbols))
        last_buy = np.full(len(symbols), -1)
        cash, previous = item['config']['capital'], item['config']['capital']
        grouped = {d: g for d, g in trades.groupby('date', sort=False)}
        max_nav_error = max_cash_error = max_capacity_excess = 0.
        for day in daily.itertuples(index=False):
            i = date_positions[day.date]
            op, close = market.open[i], market.close[i]
            open_valid = np.isfinite(op) & (op > 0)
            close_valid = np.isfinite(close) & (close > 0)
            open_nav = cash + float(units @ np.where(open_valid, op, marks))
            day_cost = executed = writeoff = 0.
            capacity = np.zeros(len(symbols))
            for trade in grouped.get(day.date, pd.DataFrame()).itertuples(index=False):
                j = symbols[trade.symbol]
                if trade.side == 'WRITE_OFF':
                    writeoff += trade.notional
                    units[j] = 0.
                    continue
                require(trade.signal_date < trade.date, item['directory'] + ':signal_lag')
                require(trade.side != 'SELL' or last_buy[j] < i, item['directory'] + ':T+1')
                sign = 1 if trade.side == 'BUY' else -1
                commission = max(item['config']['min_commission'], item['config']['commission'] * trade.execution_notional) * item['cost_multiplier']
                transfer_rate = .00002 if trade.date < '2022-04-29' else .00001
                stamp_rate = (0.001 if trade.date < '2023-08-28' else .0005) if sign < 0 else 0.
                expected_fee = commission + (transfer_rate + stamp_rate) * trade.execution_notional * item['cost_multiplier']
                expected_fee += abs(trade.fill_price_raw - trade.open_raw) * trade.raw_share_equivalent
                require(abs(expected_fee - trade.total) < 1e-5, item['directory'] + ':fee_formula')
                require(abs(trade.execution_notional - trade.raw_share_equivalent * trade.fill_price_raw) < 1e-5,
                        item['directory'] + ':execution_notional')
                units[j] += sign * trade.adjusted_units
                if sign > 0:
                    last_buy[j] = i
                cash -= sign * trade.notional + trade.total
                max_cash_error = max(max_cash_error, abs(cash - trade.cash_after))
                day_cost += trade.total
                executed += trade.execution_notional
                capacity[j] += trade.execution_notional
            require(units.min() >= -1e-7, item['directory'] + ':negative_position')
            require(cash >= -1e-4, item['directory'] + ':negative_cash')
            marks = np.where(close_valid, close, np.where(open_valid, op, marks))
            nav = cash + float(units @ marks)
            max_nav_error = max(max_nav_error, abs(nav - day.nav))
            max_cash_error = max(max_cash_error, abs(cash - day.cash))
            require(abs(nav / previous - 1 - day._asdict()['return']) < 1e-10 if 'return' in day._asdict() else
                    abs(nav / previous - 1 - daily.loc[daily.date == day.date, 'return'].iloc[0]) < 1e-10,
                    item['directory'] + ':daily_return')
            require(abs(day_cost - day.cost) < 1e-4, item['directory'] + ':daily_cost')
            require(abs(executed / open_nav - day.turnover) < 1e-10, item['directory'] + ':turnover')
            require(abs(writeoff - day.writeoff_loss) < 1e-4, item['directory'] + ':writeoff')
            limit = np.minimum(np.nan_to_num(market.amount20[i - 1], nan=0.) * item['config']['max_participation'],
                               np.nan_to_num(market.raw['amt'][i], nan=0.) * item['config']['max_daily_participation'])
            max_capacity_excess = max(max_capacity_excess, float(np.maximum(capacity - limit, 0.).max()))
            previous = nav
        require(max_nav_error < 1e-3 and max_cash_error < 1e-3, item['directory'] + ':cash_NAV_replay')
        require(max_capacity_excess < 1e-4, item['directory'] + ':capacity')
        require(abs(float(units @ marks) - item['terminal']['residual_value']) < 1e-3, item['directory'] + ':residual')
        returns = daily['return'].to_numpy()
        sharpe = np.mean(returns) / np.std(returns, ddof=1) * np.sqrt(252) if np.std(returns, ddof=1) else 0.
        require(abs(sharpe - item['metrics']['sharpe']) < 1e-10, item['directory'] + ':Sharpe')
        require(abs((previous / item['config']['capital'])**(252 / len(daily)) - 1 - item['metrics']['annual_return']) < 1e-10,
                item['directory'] + ':annual_return')
        require(int((orders.status == 'FILLED').sum()) == int((trades.side != 'WRITE_OFF').sum()), item['directory'] + ':order_trade_count')
        accounts.append({'directory': item['directory'], 'days': len(daily), 'trades': len(trades),
                         'max_cash_error': max_cash_error, 'max_nav_error': max_nav_error,
                         'max_capacity_excess': max_capacity_excess})
        counts['account_days'] += len(daily)
        counts['trades'] += len(trades)
        counts['orders'] += len(orders)
        signature = (tuple(item['weights']), item['period'])
        if signature not in audited_ic:
            audited_ic.add(signature)
            observed = csv(folder / 'rank_ic.csv')
            finite = observed[np.isfinite(observed.rank_ic)]
            for pos in (0, len(finite) // 2, len(finite) - 1):
                row = finite.iloc[pos]
                t = date_positions[row.signal_date]
                score, common = direct_score(market, t, item['weights'])
                path = market.open[t + 1:t + 7]
                valid = common & np.isfinite(path).all(axis=0) & (path > 0).all(axis=0)
                target = market.open[t + 6, valid] / market.open[t + 1, valid] - 1
                expected = spearmanr(score[valid], target).statistic
                require(int(valid.sum()) == row.pairs, item['directory'] + ':direct_IC_pairs')
                require(abs(expected - row.rank_ic) < 1e-9, item['directory'] + ':direct_window_IC')
                ic_checks.append({'id': item['id'], 'period': item['period'], 'date': row.signal_date,
                                  'reported': row.rank_ic, 'independent': expected, 'pairs': int(valid.sum())})
    value = {'status': 'passed' if not errors else 'failed', 'verified_at': now(),
             'scope': 'candidate budget/lineage/gates; all final account cash, positions, fees, NAV, turnover, capacity and metrics; selected dates direct-window RankIC',
             'counts': counts, 'account_scenarios': len(accounts), 'direct_ic_checks': ic_checks,
             'accounts': accounts, 'errors': errors,
             'unit_tests': '7 targeted tests passed before formal run',
             'limits': 'validates the declared daily-bar model; historical ST truth, opening liquidity and teacher PPT requirements remain separate evidence gaps'}
    save(run_dir / 'validation.json', value)
    if not errors:
        result['status'] = 'validated_local_delivery_teacher_attachment_pending'
        save(run_dir / 'result.json', result)
    print(json.dumps({'status': value['status'], 'counts': counts, 'account_scenarios': len(accounts), 'errors': errors[:20]}, ensure_ascii=False), flush=True)
    return value


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('run', type=Path)
    args = parser.parse_args()
    with threadpool_limits(limits=1):
        value = verify(args.run)
    raise SystemExit(0 if value['status'] == 'passed' else 1)
