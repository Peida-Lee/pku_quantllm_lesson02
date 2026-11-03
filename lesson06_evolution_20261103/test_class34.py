"""Unified admission of seeds and new candidates; training information fences."""
import copy
import unittest
import numpy as np
from class34_comparison import choose_qualified, fit_surrogate, features, quality_reasons


def record(identifier,fitness,residual=0.,arm='shared_seed'):
    period={'rank_ic':{'n':200,'mean':.03},'execution':{'metrics':{'final_nav':100.,'sharpe':1.,'max_drawdown':-.1},
                                                     'terminal':{'residual_value':residual,'writeoff_loss':0.}}}
    weights=[0]*8;weights[int(identifier[-1])%8]=1
    return {'id':identifier,'arm':arm,'weights':weights,'fitness':fitness,'status':'complete',
            'periods':{'train_2021_2022':copy.deepcopy(period),'validation_2023_2024':copy.deepcopy(period)}}


class ComparisonTests(unittest.TestCase):
    def test_ineligible_high_scoring_seed_cannot_win(self):
        bad=record('seed_0',10.,residual=2.)
        good=record('child_1',.2,arm='training')
        self.assertEqual(choose_qualified([bad,good])['id'],'child_1')
        self.assertIsNone(choose_qualified([bad]))

    def test_surrogate_refuses_other_arms_and_historical_labels(self):
        rows=[record('seed_0',.1),record('seed_1',.2)]
        bank=[(1,1,0,0,0,0,0,0),(0,1,1,0,0,0,0,0)]
        for wrong in ('random','evolution'):
            polluted=copy.deepcopy(rows);polluted[0]['arm']=wrong
            with self.assertRaises(ValueError):fit_surrogate(polluted,bank)
        polluted=copy.deepcopy(rows);polluted[0]['periods']['history_2025']={}
        with self.assertRaises(ValueError):fit_surrogate(polluted,bank)

    def test_fitted_model_responds_to_training_labels_and_is_reproducible(self):
        rows=[record('seed_0',-.1,residual=2.),record('seed_1',.4),record('seed_2',.2)]
        bank=[(1,1,0,0,0,0,0,0),(0,1,1,0,0,0,0,0)]
        a=fit_surrogate(rows,bank);b=fit_surrogate(copy.deepcopy(rows),bank)
        np.testing.assert_array_equal(a[0],b[0])
        altered=copy.deepcopy(rows);altered[1]['fitness']=-2.
        c=fit_surrogate(altered,bank)
        self.assertGreater(np.max(abs(a[1]-c[1])),.1)
        self.assertEqual(len(features(bank[0])),45)


if __name__=='__main__':unittest.main(verbosity=2)
