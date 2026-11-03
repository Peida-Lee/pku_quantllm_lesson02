"""Single fictional stock: deterministic limit-order matching and optional T+1 ledger."""
import argparse
import copy
import heapq
import json
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from pathlib import Path


def cents(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError('price must be numeric') from None
    if not number.is_finite() or number <= 0 or number != number.quantize(Decimal('.01')):
        raise ValueError('price must be a positive multiple of 0.01')
    return int(number * 100)


def money(value):
    return format(Decimal(value) / 100, '.2f')


@dataclass
class Order:
    order_id: str
    account: str
    side: str
    price: int
    quantity: int
    sequence: int
    remaining: int
    filled: int = 0
    canceled: int = 0
    executed_notional: int = 0
    paid_fee: int = 0
    reserved_cash: int = 0

    @property
    def status(self):
        if self.canceled:
            return 'CANCELED'
        return 'FILLED' if self.remaining == 0 else 'PARTIALLY_FILLED' if self.filled else 'OPEN'


class Simulator:
    def __init__(self, accounts=None, commission_bps=0, day='2026-01-01'):
        self.bids, self.asks, self.orders, self.trades = [], [], {}, []
        self.events, self.responses, self.applied_fills = {}, {}, set()
        self.sequence, self.day = 0, day
        self.commission = Decimal(str(commission_bps)) / 10000
        if self.commission < 0 or self.commission > Decimal('.05'):
            raise ValueError('commission_bps outside teaching range')
        self.ledger_enabled = accounts is not None
        self.accounts = {}
        for name, value in (accounts or {}).items():
            cash = Decimal(str(value.get('cash', 0)))
            shares = value.get('shares', 0)
            if cash < 0 or cash != cash.quantize(Decimal('.01')) or type(shares) is not int or shares < 0:
                raise ValueError('invalid initial account')
            self.accounts[name] = dict(cash=int(cash * 100), frozen_cash=0, shares=shares,
                                       available_shares=shares, frozen_shares=0, today_buys=0, fees=0)

    def fee(self, notional):
        return int((Decimal(notional) * self.commission).quantize(Decimal('1'), rounding=ROUND_HALF_UP))

    def _reserve(self, order):
        if not self.ledger_enabled:
            return None
        if order.account not in self.accounts:
            return 'UNKNOWN_ACCOUNT'
        account = self.accounts[order.account]
        if order.side == 'BUY':
            required = order.price * order.quantity + self.fee(order.price * order.quantity)
            if account['cash'] < required:
                return 'INSUFFICIENT_CASH'
            account['cash'] -= required
            account['frozen_cash'] += required
            order.reserved_cash = required
        else:
            if account['available_shares'] < order.quantity:
                return 'INSUFFICIENT_SELLABLE_SHARES'
            account['available_shares'] -= order.quantity
            account['frozen_shares'] += order.quantity
        return None

    def apply_fill(self, trade):
        """A fill ID posts to cash/positions at most once, including external replay."""
        signature = json.dumps(trade, sort_keys=True, ensure_ascii=False)
        if trade['trade_id'] in self.applied_fills:
            if self.events.get('fill:' + trade['trade_id']) != signature:
                raise ValueError('same fill ID with a different payload')
            return False
        if self.ledger_enabled:
            for side, identifier in (('BUY', trade['buy_order_id']), ('SELL', trade['sell_order_id'])):
                order = self.orders[identifier]
                account = self.accounts[order.account]
                notional = cents(trade['price']) * trade['quantity']
                new_notional = order.executed_notional + notional
                total_fee = self.fee(new_notional)
                incremental_fee = total_fee - order.paid_fee
                if side == 'BUY':
                    pending = order.price * order.remaining
                    reserve = pending + self.fee(new_notional + pending) - total_fee
                    released = order.reserved_cash - notional - incremental_fee - reserve
                    if released < 0:
                        raise AssertionError('reserved buy cash insufficient')
                    account['cash'] += released
                    account['frozen_cash'] -= order.reserved_cash - reserve
                    account['shares'] += trade['quantity']
                    account['today_buys'] += trade['quantity']
                    order.reserved_cash = reserve
                else:
                    account['cash'] += notional - incremental_fee
                    account['shares'] -= trade['quantity']
                    account['frozen_shares'] -= trade['quantity']
                account['fees'] += incremental_fee
                order.executed_notional, order.paid_fee = new_notional, total_fee
        self.applied_fills.add(trade['trade_id'])
        self.events['fill:' + trade['trade_id']] = signature
        return True

    def _top(self, heap):
        while heap:
            order = self.orders[heap[0][2]]
            if order.remaining > 0:
                return order
            heapq.heappop(heap)
        return None

    def _new(self, event):
        identifier, side, quantity = event['order_id'], event['side'], event['quantity']
        if not isinstance(identifier, str) or not identifier or side not in ('BUY', 'SELL'):
            raise ValueError('invalid order ID or side')
        if type(quantity) is not int or quantity <= 0:
            raise ValueError('quantity must be a positive integer')
        price = cents(event['price'])
        if identifier in self.orders:
            return {'status': 'REJECTED', 'reason': 'DUPLICATE_ORDER_ID', 'order_id': identifier}
        self.sequence += 1
        order = Order(identifier, event.get('account', ''), side, price, quantity, self.sequence, quantity)
        rejection = self._reserve(order)
        if rejection:
            return {'status': 'REJECTED', 'reason': rejection, 'order_id': identifier}
        self.orders[identifier] = order
        opposing = self.asks if side == 'BUY' else self.bids
        trades = []
        while order.remaining:
            maker = self._top(opposing)
            if maker is None or (side == 'BUY' and order.price < maker.price) or (side == 'SELL' and order.price > maker.price):
                break
            quantity = min(order.remaining, maker.remaining)
            order.remaining -= quantity
            maker.remaining -= quantity
            order.filled += quantity
            maker.filled += quantity
            trade = {'trade_id': f'T{len(self.trades) + 1:06d}', 'day': self.day,
                     'buy_order_id': order.order_id if side == 'BUY' else maker.order_id,
                     'sell_order_id': maker.order_id if side == 'BUY' else order.order_id,
                     'maker_order_id': maker.order_id, 'price': money(maker.price), 'quantity': quantity}
            self.apply_fill(trade)
            self.trades.append(trade)
            trades.append(copy.deepcopy(trade))
        if order.remaining:
            heapq.heappush(self.bids if side == 'BUY' else self.asks,
                           (-price if side == 'BUY' else price, order.sequence, identifier))
        return {'status': order.status, 'order_id': identifier, 'filled': order.filled,
                'remaining': order.remaining, 'trades': trades}

    def _cancel(self, event):
        order = self.orders.get(event['order_id'])
        if order is None or order.remaining == 0:
            return {'status': 'REJECTED', 'reason': 'ORDER_NOT_OPEN', 'order_id': event['order_id']}
        remaining = order.remaining
        if self.ledger_enabled:
            account = self.accounts[order.account]
            if order.side == 'BUY':
                account['frozen_cash'] -= order.reserved_cash
                account['cash'] += order.reserved_cash
                order.reserved_cash = 0
            else:
                account['frozen_shares'] -= remaining
                account['available_shares'] += remaining
        order.canceled += remaining
        order.remaining = 0
        return {'status': 'CANCELED', 'order_id': order.order_id, 'canceled_quantity': remaining}

    def process(self, event):
        event_id = event.get('event_id')
        if not isinstance(event_id, str) or not event_id or event_id.startswith('fill:'):
            raise ValueError('a nonempty event_id outside the fill: namespace is required')
        signature = json.dumps(event, sort_keys=True, ensure_ascii=False)
        if event_id in self.responses:
            if self.events[event_id] != signature:
                raise ValueError('same event_id with a different payload')
            return copy.deepcopy(self.responses[event_id])
        kind = event.get('type')
        if kind == 'NEW':
            response = self._new(event)
        elif kind == 'CANCEL':
            response = self._cancel(event)
        elif kind == 'DAY':
            day = event['day']
            from datetime import date
            if date.fromisoformat(day).isoformat() != day or day <= self.day:
                raise ValueError('DAY must advance to a later ISO date')
            self.day = day
            for account in self.accounts.values():
                account['available_shares'] += account['today_buys']
                account['today_buys'] = 0
            response = {'status': 'DAY_ADVANCED', 'day': day}
        else:
            raise ValueError('unknown event type')
        self.events[event_id], self.responses[event_id] = signature, copy.deepcopy(response)
        self.check_invariants()
        return response

    def check_invariants(self):
        for order in self.orders.values():
            if order.quantity != order.filled + order.remaining + order.canceled:
                raise AssertionError('order quantity conservation')
        for account in self.accounts.values():
            if any(v < 0 for v in account.values()):
                raise AssertionError('negative account resource')
            if account['shares'] != account['available_shares'] + account['frozen_shares'] + account['today_buys']:
                raise AssertionError('share bucket conservation')

    def snapshot(self):
        def side_values(side):
            rows = [o for o in self.orders.values() if o.side == side and o.remaining]
            rows.sort(key=lambda o: ((-o.price if side == 'BUY' else o.price), o.sequence))
            return [{'order_id': o.order_id, 'price': money(o.price), 'quantity': o.remaining} for o in rows]
        accounts = {}
        for name, account in self.accounts.items():
            accounts[name] = {k: money(v) if k in ('cash', 'frozen_cash', 'fees') else v for k, v in account.items()}
        return {'day': self.day, 'bids': side_values('BUY'), 'asks': side_values('SELL'),
                'trades': copy.deepcopy(self.trades),
                'orders': {o.order_id: {'status': o.status, 'original': o.quantity, 'filled': o.filled,
                           'remaining': o.remaining, 'canceled': o.canceled} for o in self.orders.values()},
                'accounts': accounts}


def run(document):
    simulator = Simulator(document.get('accounts'), document.get('commission_bps', 0), document.get('day', '2026-01-01'))
    responses = []
    for event in document['events']:
        try:
            responses.append(simulator.process(event))
        except (ValueError, KeyError, TypeError) as error:
            responses.append({'status': 'INVALID_EVENT', 'event_id': event.get('event_id'), 'error': str(error)})
    return {**simulator.snapshot(), 'responses': responses}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    answer = json.dumps(run(json.loads(args.input.read_text(encoding='utf-8-sig'))), ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(answer, encoding='utf-8')
    else:
        print(answer)
