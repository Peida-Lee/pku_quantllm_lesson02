"""Hand calculations, future poisoning, period fences and real queue recovery."""
import unittest
import uuid
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from threadpoolctl import threadpool_limits

import experiment as exp
from evolution import canonical, fitness, promotion_reasons


def synthetic_market(rows=240, columns=48):
    rng = np.random.default_rng(13)
    returns = rng.normal(.0002, .008, (rows, columns))
    close = 20 * np.cumprod(1 + returns, axis=0)
    opening = close * (1 + rng.normal(0., .002, close.shape))
    market = exp.Market.__new__(exp.Market)
    market.source = 'deterministic_test_fixture'
    market.dates = pd.bdate_range('2021-01-04', periods=rows)
    market.symbols = np.array([f'{600000 + i}.SH' for i in range(columns)])
    market.raw = {'open': opening, 'close': close,
                  'high': np.maximum(opening, close) * 1.01,
                  'low': np.minimum(opening, close) * .99,
                  'amt': rng.uniform(4e7, 8e7, close.shape),
                  'num_trades': rng.uniform(5000, 10000, close.shape),
                  'cumadj': np.ones(close.shape)}
    market.prepare()
    return market


class CoreTests(unittest.TestCase):
    def test_canonical_deduplicates_proportional_scores(self):
        self.assertEqual(canonical([2, 0, 4, 0, 0, 0, 0, 0]), canonical([1, 0, 2, 0, 0, 0, 0, 0]))
        for invalid in ([0] * 8, [-1] + [0] * 7, [1] * 8, [1.5] + [0] * 7):
            with self.assertRaises(ValueError):
                canonical(invalid)

    def test_spearman_matches_independent_scipy_with_ties_and_missing(self):
        x = np.tile(np.arange(48, dtype=float), (3, 1))
        y = x[:, ::-1].copy()
        x[0, :4] = 3
        x[1, :2] = np.nan
        y[1, 6:8] = np.nan
        valid = np.isfinite(x) & np.isfinite(y)
        got, counts = exp.row_correlation(exp.rank_rows(np.where(valid, x, np.nan)),
                                          exp.rank_rows(np.where(valid, y, np.nan)))
        for i in range(3):
            expected = spearmanr(x[i, valid[i]], y[i, valid[i]]).statistic
            self.assertAlmostEqual(got[i], expected, places=13)
            self.assertEqual(counts[i], valid[i].sum())

    def test_hac_uses_calendar_gaps_and_matches_covariance_matrix(self):
        x = np.sin(np.arange(70) / 4)
        x[[4, 12, 13, 25, 41]] = np.nan
        result = exp.hac_mean(x)
        ok = np.isfinite(x)
        z = np.where(ok, x - np.nanmean(x), 0.)
        distance = abs(np.arange(len(x))[:, None] - np.arange(len(x))[None, :])
        kernel = np.maximum(0., 1 - distance / 6.)
        n = int(ok.sum())
        expected = np.sqrt(z @ kernel @ z * n / (n - 1) / n**2)
        self.assertAlmostEqual(result['se'], expected, places=13)
        self.assertGreater(abs(result['se'] - exp.hac_mean(x[ok])['se']), 1e-5)

    def test_fitness_rejects_historical_metrics(self):
        with self.assertRaises(ValueError):
            fitness({'history_2025': {}}, [1] + [0] * 7)

    def test_future_poisoning_does_not_change_prior_features(self):
        full = synthetic_market()
        prefix = exp.Market.__new__(exp.Market)
        prefix.source, prefix.symbols = full.source, full.symbols.copy()
        prefix.dates = full.dates[:190]
        prefix.raw = {k: v[:190].copy() for k, v in full.raw.items()}
        prefix.prepare()
        before = exp.View(prefix)
        for field, values in full.raw.items():
            values[190:] *= 1000 if field != 'cumadj' else 3
        full.prepare()
        poisoned = exp.View(full)
        for a, b in zip(before.features, poisoned.features):
            np.testing.assert_allclose(a, b[:190], equal_nan=True, rtol=0, atol=0)
        np.testing.assert_array_equal(before.common, poisoned.common[:190])

    def test_target_is_next_open_to_sixth_open_and_missing_path_invalidates(self):
        market = synthetic_market()
        market.raw['open'][170, 0] = np.nan
        market.prepare()
        view = exp.View(market)
        self.assertTrue(np.isnan(view.target[164:170, 0]).all())
        t, j = 180, 3
        self.assertAlmostEqual(view.target[t, j], market.open[t + 6, j] / market.open[t + 1, j] - 1)
        score = view.score([1] + [0] * 7)
        end = str(market.dates[210].date())
        _, daily = view.information(score, (str(market.dates[130].date()), end))
        self.assertTrue(daily.iloc[-6:].rank_ic.isna().all())

    def test_invalid_candidate_does_not_stop_real_simulation_queue(self):
        market = synthetic_market()
        view = exp.View(market)
        original = exp.DEVELOPMENT
        exp.DEVELOPMENT = {'train_2021_2022': tuple(str(market.dates[i].date()) for i in (125, 175)),
                           'validation_2023_2024': tuple(str(market.dates[i].date()) for i in (176, 239))}
        try:
            folder = exp.ROOT / 'test_artifacts' / ('queue_' + uuid.uuid4().hex[:8])
            folder.mkdir(parents=True)
            evaluator = exp.Evaluator(view, folder)
            proposals = [dict(id='invalid', weights=[0] * 8), dict(id='valid', weights=[1] + [0] * 7)]
            result = evaluator.batch(proposals, 2)
            self.assertEqual([x['status'] for x in result], ['error', 'complete'])
            self.assertTrue((Path(folder) / 'candidates/valid/result.json').is_file())
            self.assertGreater(result[1]['periods']['validation_2023_2024']['execution']['metrics']['trades'], 0)
        finally:
            exp.DEVELOPMENT = original


if __name__ == '__main__':
    exp.reserve_performance_cores()
    with threadpool_limits(limits=1):
        unittest.main(verbosity=2)
