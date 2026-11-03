"""Literal hand-worked examples required by lecture PDF page 36."""
import copy
import json
import unittest
from pathlib import Path
from simulator import Simulator, run

ROOT = Path(__file__).resolve().parent


def order(event, identifier, side, price, quantity, account=None):
    result = dict(event_id=event, type='NEW', order_id=identifier, side=side, price=price, quantity=quantity)
    if account:
        result['account'] = account
    return result


CASES = [
    ('01_lecture_600_shares', {'events': [order('1', 'S1', 'SELL', '10.01', 300), order('2', 'S2', 'SELL', '10.02', 700), order('3', 'B1', 'BUY', '10.02', 600)]},
     {'trades': [['B1','S1','10.01',300],['B1','S2','10.02',300]], 'bids': [], 'asks': [['S2','10.02',400]]}),
    ('02_time_priority', {'events': [order('1','S1','SELL','10.01',200),order('2','S2','SELL','10.01',300),order('3','B1','BUY','10.01',250)]},
     {'trades': [['B1','S1','10.01',200],['B1','S2','10.01',50]], 'bids': [], 'asks': [['S2','10.01',250]]}),
    ('03_price_before_time', {'events': [order('1','S1','SELL','10.02',100),order('2','S2','SELL','10.01',100),order('3','B1','BUY','10.02',150)]},
     {'trades': [['B1','S2','10.01',100],['B1','S1','10.02',50]], 'bids': [], 'asks': [['S1','10.02',50]]}),
    ('04_no_cross', {'events': [order('1','B1','BUY','10.00',100),order('2','S1','SELL','10.01',100)]},
     {'trades': [], 'bids': [['B1','10.00',100]], 'asks': [['S1','10.01',100]]}),
    ('05_partial_then_cancel', {'events': [order('1','B1','BUY','10.00',100),order('2','S1','SELL','9.99',40),{'event_id':'3','type':'CANCEL','order_id':'B1'}]},
     {'trades': [['B1','S1','10.00',40]], 'bids': [], 'asks': []}),
    ('06_duplicate_event', {'events': [order('1','B1','BUY','10.00',100),order('2','S1','SELL','10.00',40),order('2','S1','SELL','10.00',40)]},
     {'trades': [['B1','S1','10.00',40]], 'bids': [['B1','10.00',60]], 'asks': []}),
    ('07_invalid_then_continue', {'events': [order('bad','X','BUY','bad',100),order('1','B1','BUY','10.00',100),order('2','S1','SELL','10.00',100)]},
     {'trades': [['B1','S1','10.00',100]], 'bids': [], 'asks': []}),
]


def project(result):
    return {'trades': [[t['buy_order_id'],t['sell_order_id'],t['price'],t['quantity']] for t in result['trades']],
            **{side: [[o['order_id'],o['price'],o['quantity']] for o in result[side]] for side in ('bids','asks')}}


class SimulatorTests(unittest.TestCase):
    def test_seven_literal_expected_outputs_and_replay(self):
        for name, document, expected in CASES:
            with self.subTest(name=name):
                result = run(document)
                self.assertEqual(project(result), expected)
                self.assertEqual(result, run(copy.deepcopy(document)))

    def test_lecture_notional_and_average_price(self):
        result = run(CASES[0][1])
        self.assertEqual(sum(int(t['price'].replace('.',''))*t['quantity'] for t in result['trades']), 600900)
        self.assertEqual(6009 / 600, 10.015)

    def test_buy_cash_release_and_cancel(self):
        simulator = Simulator({'A':{'cash':'2000.00'},'B':{'cash':'0.00','shares':100}},commission_bps=10)
        simulator.process(order('1','B1','BUY','10.02',100,'A'))
        simulator.process(order('2','S1','SELL','10.00',40,'B'))
        simulator.process({'event_id':'3','type':'CANCEL','order_id':'B1'})
        state=simulator.snapshot()
        self.assertEqual(state['accounts']['A']['cash'],'1598.80')  # maker price 10.02: 400.80 + 0.40 fee
        self.assertEqual(state['accounts']['A']['frozen_cash'],'0.00')
        self.assertEqual(state['accounts']['A']['today_buys'],40)
        self.assertEqual(state['orders']['B1']['canceled'],60)

    def test_t_plus_one_and_hand_calculated_fee_conservation(self):
        simulator=Simulator({'Alice':{'cash':'10000.00'},'Bob':{'cash':'0.00','shares':100},'Carol':{'cash':'5000.00'}},commission_bps=10)
        simulator.process(order('1','S1','SELL','10.00',100,'Bob'))
        simulator.process(order('2','B1','BUY','10.00',100,'Alice'))
        denied=simulator.process(order('3','S2','SELL','11.00',100,'Alice'))
        self.assertEqual(denied['reason'],'INSUFFICIENT_SELLABLE_SHARES')
        simulator.process({'event_id':'4','type':'DAY','day':'2026-01-02'})
        simulator.process(order('5','B2','BUY','11.00',100,'Carol'))
        simulator.process(order('6','S3','SELL','11.00',100,'Alice'))
        state=simulator.snapshot()
        self.assertEqual(state['accounts']['Alice']['cash'],'10097.90')
        self.assertEqual(state['accounts']['Bob']['cash'],'999.00')
        self.assertEqual(state['accounts']['Carol']['cash'],'3898.90')
        self.assertEqual(state['accounts']['Carol']['available_shares'],0)
        self.assertEqual(sum(a['shares'] for a in state['accounts'].values()),100)
        self.assertAlmostEqual(sum(float(a['cash'])+float(a['frozen_cash'])+float(a['fees']) for a in state['accounts'].values()),15000.)
        before=simulator.snapshot()
        self.assertFalse(simulator.apply_fill(simulator.trades[-1]))
        self.assertEqual(before,simulator.snapshot())

    def test_event_id_conflict_preserves_state(self):
        simulator=Simulator()
        simulator.process(order('1','B1','BUY','10.00',100))
        before=simulator.snapshot()
        with self.assertRaises(ValueError):
            simulator.process(order('1','B2','BUY','12.00',200))
        self.assertEqual(before,simulator.snapshot())

    def test_two_sided_price_time_priority_and_filled_cancel(self):
        simulator=Simulator()
        simulator.process(order('1','B1','BUY','10.00',100))
        simulator.process(order('2','B2','BUY','10.01',80))
        simulator.process(order('3','B3','BUY','10.01',70))
        result=simulator.process(order('4','S1','SELL','9.99',120))
        self.assertEqual([(t['buy_order_id'],t['quantity']) for t in result['trades']],[('B2',80),('B3',40)])
        self.assertEqual(simulator.process({'event_id':'5','type':'CANCEL','order_id':'B2'})['reason'],'ORDER_NOT_OPEN')


def write_examples():
    examples, outputs=ROOT/'examples',ROOT/'outputs'
    examples.mkdir(exist_ok=True);outputs.mkdir(exist_ok=True)
    for name, document, expected in CASES:
        for path,value in ((examples/(name+'.input.json'),document),(examples/(name+'.expected.json'),expected),
                           (outputs/(name+'.actual.json'),run(document))):
            path.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')


if __name__=='__main__':
    write_examples()
    suite=unittest.defaultTestLoader.loadTestsFromTestCase(SimulatorTests)
    answer=unittest.TextTestRunner(verbosity=2).run(suite)
    receipt={'status':'passed' if answer.wasSuccessful() else 'failed','test_methods':answer.testsRun,
             'literal_input_expected_pairs':len(CASES),'replay_checked_pairs':len(CASES),
             'requirements_source':'lecture PDF physical page 36','failures':len(answer.failures),'errors':len(answer.errors)}
    (ROOT/'outputs'/'validation.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8')
    raise SystemExit(0 if answer.wasSuccessful() else 1)
