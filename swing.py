"""
短期売買(スイング)を「資金をまとめて回す」形で検証するプログラム

strategies.py では資金を銘柄数で等分していたため、シグナルが出ていない銘柄の分の
資金がずっと現金のままでした。ここでは資金を1つにまとめ、シグナルが出た銘柄に
最大 --positions 銘柄まで(1銘柄あたり資産の 1/positions ずつ)回します。

どの戦略も、その日の終値までの情報でシグナルを出し、翌営業日の始値で売買します。
--tax を付けると、日本の税金(利益の20.315%、年内の損益通算、3年間の損失繰越)を
年末ごとに差し引いた成績も出します。配当は含みません。

使い方:
  py swing.py                    # 大型株10 + 中型株20(取れたもの)、20年分
  py swing.py --positions 10 --fee 0.003
  py swing.py 7203.T 6758.T 9984.T --years 10

注意: 学習・検証用のプログラムです。実際の発注は行いません。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import strategies as st
import trend_follow as tf

TAX_RATE = 0.20315
MAX_HOLD = 10  # 最長の保有日数(これを過ぎたら、条件に関係なく売る)


# ---------------------------------------------------------------------------
# 戦略
#   entry(k, i) : 日 i の終値で銘柄 k を買いたいなら「優先度」(小さいほど優先)、買わないなら None
#   exit(k, i, held_days) : 持っている銘柄 k を日 i の終値で売るなら True
# ---------------------------------------------------------------------------

def make_strategies(closes):
    ind = []
    for c in closes:
        r5 = [None] * 5 + [c[i] / c[i - 5] - 1 for i in range(5, len(c))]
        ind.append({"c": c, "rsi2": st.rsi(c, 2), "sma5": tf.sma(c, 5),
                    "sma200": tf.sma(c, 200), "r5": r5})

    def uptrend(k, i):
        m = ind[k]["sma200"][i]
        return m is not None and ind[k]["c"][i] > m

    def rebound_exit(k, i, held):
        return ind[k]["c"][i] > ind[k]["sma5"][i] or held >= MAX_HOLD

    def rsi2_entry(k, i):
        r = ind[k]["rsi2"][i]
        return r if uptrend(k, i) and r is not None and r < 10 else None

    def reversal_entry(k, i, need_trend):
        r = ind[k]["r5"][i]
        if r is None or r > -0.05 or (need_trend and not uptrend(k, i)):
            return None
        return r  # 下げが大きいほど優先

    return [
        ("RSI(2)逆張り", rsi2_entry, rebound_exit,
         "200日線より上で RSI(2)<10 → 5日線を上回るか10日で売る"),
        ("短期反発", lambda k, i: reversal_entry(k, i, True), rebound_exit,
         "200日線より上で、5日で5%以上下落 → 同上"),
        ("短期反発(条件なし)", lambda k, i: reversal_entry(k, i, False), rebound_exit,
         "200日線の条件を外したもの"),
    ]


# ---------------------------------------------------------------------------
# シミュレーション
# ---------------------------------------------------------------------------

class TaxBook:
    """年ごとの実現損益に税金をかけます(年内の損益通算と、3年間の損失繰越あり)。"""

    def __init__(self):
        self.year_pnl = 0.0
        self.carry: list[list[float]] = []  # [残っている損失, 残り年数]
        self.paid = 0.0

    def add(self, pnl):
        self.year_pnl += pnl

    def close_year(self) -> float:
        taxable, self.year_pnl = self.year_pnl, 0.0
        if taxable < 0:
            self.carry.append([-taxable, 3])
            taxable = 0.0
        for c in self.carry:
            use = min(c[0], taxable)
            c[0] -= use
            taxable -= use
        self.carry = [[amt, yrs - 1] for amt, yrs in self.carry if amt > 0 and yrs > 1]
        tax = taxable * TAX_RATE
        self.paid += tax
        return tax


def simulate(bars, entry, exit_, slots, capital, fee, tax=False):
    N, T = len(bars), len(bars[0])
    days = [b.day for b in bars[0]]
    cash = capital
    pos: dict[int, dict] = {}       # 銘柄 → {shares, cost, entry_i}
    to_sell: list[int] = []
    to_buy: list[tuple[int, float]] = []
    book = TaxBook()
    equity, exposure, trades = [], [], []

    for i in range(T):
        # 1) 前日に決めた売り・買いを、今日の始値で執行
        for k in to_sell:
            p = pos.pop(k)
            proceeds = p["shares"] * bars[k][i].open * (1 - fee)
            cash += proceeds
            pnl = proceeds - p["cost"]
            book.add(pnl)
            trades.append((pnl / p["cost"], i - p["entry_i"]))
        for k, budget in to_buy:
            spend = min(budget, cash)
            if spend > 0:
                pos[k] = {"shares": spend * (1 - fee) / bars[k][i].open, "cost": spend, "entry_i": i}
                cash -= spend
        to_sell, to_buy = [], []

        # 2) 今日の終値で資産を評価(年末なら税金を払う)
        value = cash + sum(p["shares"] * bars[k][i].close for k, p in pos.items())
        if tax and (i == T - 1 or days[i + 1].year != days[i].year):
            if i == T - 1:  # 最終日は持っている分も売ったものとして精算
                for k, p in pos.items():
                    book.add(p["shares"] * bars[k][i].close * (1 - fee) - p["cost"])
            t = book.close_year()
            cash -= t
            value -= t
        equity.append(value)
        exposure.append((value - cash) / value if value > 0 else 0)

        # 3) 今日の終値でシグナルを判定(執行は翌日)
        to_sell = [k for k, p in pos.items() if exit_(k, i, i - p["entry_i"])]
        free = slots - (len(pos) - len(to_sell))
        if free > 0:
            cands = []
            for k in range(N):
                if k in pos:
                    continue
                score = entry(k, i)
                if score is not None:
                    cands.append((score, k))
            cands.sort()
            to_buy = [(k, value / slots) for _, k in cands[:free]]

    return equity, sum(exposure) / T, trades, book.paid


def buy_hold_after_tax(final, capital):
    gain = final - capital
    return final - max(gain, 0) * TAX_RATE


# ---------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description="短期売買(資金をまとめて回す形)の検証")
    p.add_argument("symbols", nargs="*")
    p.add_argument("--years", type=int, default=20)
    p.add_argument("--positions", type=int, default=5, help="同時に持つ最大の銘柄数")
    p.add_argument("--capital", type=float, default=1_000_000)
    p.add_argument("--fee", type=float, default=0.001, help="片道の手数料+スリッページ")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--chart", default="swing.html")
    a = p.parse_args()

    symbols = a.symbols or list(tf.DEFAULT_BASKET) + list(st.MID_BASKET)
    names, bars = st.load_universe(symbols, a.years, a.refresh)
    days = [b.day for b in bars[0]]
    closes = [[b.close for b in bb] for bb in bars]
    N = len(bars)
    print(f"{N}銘柄、{days[0]} 〜 {days[-1]}  同時に最大{a.positions}銘柄  "
          f"片道コスト{a.fee * 100:.1f}%\n")

    rows, curves = [], []

    # 比較用: 買って放置(均等)と、前回の「資金を等分する」RSI(2)
    w_bh = [[1 / N] * N for _ in days]
    eq, expo, n = st.simulate(bars, w_bh, a.capital, a.fee)
    rows.append(("買って放置(均等)", eq, expo, None, buy_hold_after_tax(eq[-1], a.capital)))
    curves.append(("買って放置", eq))

    wants = [st.s_rsi2(c) for c in closes]
    w = [[wants[k][i] / N for k in range(N)] for i in range(len(days))]
    eq, expo, n = st.simulate(bars, w, a.capital, a.fee)
    rows.append(("RSI(2) 資金等分(前回)", eq, expo, None, None))
    curves.append(("RSI(2) 資金等分", eq))

    for name, entry, exit_, rule in make_strategies(closes):
        eq, expo, trades, _ = simulate(bars, entry, exit_, a.positions, a.capital, a.fee)
        eq_tax, *_ = simulate(bars, entry, exit_, a.positions, a.capital, a.fee, tax=True)
        rows.append((name, eq, expo, trades, eq_tax[-1]))
        curves.append((name, eq))

    print(f"{'戦略':<16}{'最終資産':>9}{'税引後':>8}{'年率':>7}{'最大下落':>6}{'MAR':>6}"
          f"{'投資比率':>6}{'取引':>6}{'勝率':>5}{'平均損益':>6}{'平均日数':>5}"
          + "".join(f"{n:>8}" for n, _, _ in st.PERIODS))
    for name, eq, expo, trades, after in rows:
        r = tf.cagr(a.capital, eq[-1], days[0], days[-1])
        dd = tf.max_drawdown(eq)
        line = (f"{name:<16}{eq[-1] / 1e4:>7,.0f}万"
                + (f"{after / 1e4:>6,.0f}万" if after is not None else f"{'-':>8}")
                + f"{r:>6.1f}%{dd:>7.1f}%{r / dd:>7.2f}{expo * 100:>7.0f}%")
        if trades:
            wins = sum(1 for t, _ in trades if t > 0) / len(trades) * 100
            avg = sum(t for t, _ in trades) / len(trades) * 100
            hold = sum(h for _, h in trades) / len(trades)
            line += f"{len(trades):>7}{wins:>6.0f}%{avg:>+7.2f}%{hold:>7.1f}"
        else:
            line += f"{'':>7}{'':>7}{'':>8}{'':>7}"
        line += "".join(f"{v:>+7.1f}%" if v is not None else f"{'-':>8}"
                        for v in (st.period_return(days, eq, d0, d1) for _, d0, d1 in st.PERIODS))
        print(line)

    print("\n税引後 = 利益に20.315%の税金がかかった場合の最終資産(短期売買は年ごと、買って放置は最後に1回)")
    print("平均損益・平均日数 = 1回の取引あたり(手数料込み)")
    for name, _, _, rule in make_strategies(closes):
        print(f"  {name}: {rule}")

    out = Path(a.chart).resolve()
    st.write_chart(out, days, curves)
    print(f"チャート: {out}")


if __name__ == "__main__":
    main()
