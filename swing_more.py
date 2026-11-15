"""
短期売買の戦略をさらに検証するプログラム(swing.py の続き)

A. 短期ブレイクアウト : 終値が20日高値を更新したら買い、5日後に売る(短期の勢いに乗る)
B. 窓開け上昇の追随  : 4%以上の窓を開けて上がり、その日も陽線なら買い、20日後に売る
                       (決算などの良いニュースの後も上がり続けやすい、という傾向を価格だけで近似)
C. 月末・月初効果     : 月末の3営業日前から翌月3営業日目まで、全銘柄を均等に持つ
D. ギャップダウン反発 : 寄付きで前日終値より3%以上安く始まった銘柄を始値で買い、その日の終値で売る
E. 夜間だけ / 日中だけ: 毎日「終値で買って翌朝の始値で売る」/「始値で買って終値で売る」
                       (買って放置の値上がりが、夜間と日中のどちらで生まれているかを見る)

A〜C は swing.py と同じく、終値でシグナルを出して翌営業日の始値で売買します。
D と E は、始値や終値ちょうどで売買できたとみなしています(実際には難しい場合があります)。

使い方:
  py swing_more.py
  py swing_more.py --fee 0.002

注意: 学習・検証用のプログラムです。実際の発注は行いません。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import strategies as st
import swing as sw
import trend_follow as tf


def daily_equity(days, rets, capital, tax):
    """日々のポートフォリオの騰落率から資産の推移を作ります(税金は年末ごと)。"""
    book, v, eq = sw.TaxBook(), capital, []
    for i, r in enumerate(rets):
        pnl = v * r
        v += pnl
        book.add(pnl)
        if tax and (i == len(days) - 1 or days[i + 1].year != days[i].year):
            v -= book.close_year()
        eq.append(v)
    return eq


def main():
    p = argparse.ArgumentParser(description="短期売買の戦略の追加検証")
    p.add_argument("symbols", nargs="*")
    p.add_argument("--years", type=int, default=20)
    p.add_argument("--positions", type=int, default=5)
    p.add_argument("--capital", type=float, default=1_000_000)
    p.add_argument("--fee", type=float, default=0.001)
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--chart", default="swing_more.html")
    a = p.parse_args()

    symbols = a.symbols or list(tf.DEFAULT_BASKET) + list(st.MID_BASKET)
    _, bars = st.load_universe(symbols, a.years, a.refresh)
    days = [b.day for b in bars[0]]
    N, T = len(bars), len(days)
    O = [[b.open for b in bb] for bb in bars]
    C = [[b.close for b in bb] for bb in bars]
    K, fee = a.positions, a.fee
    print(f"{N}銘柄、{days[0]} 〜 {days[-1]}  同時に最大{K}銘柄  片道コスト{fee * 100:.1f}%\n")

    rows = []  # (名前, 税引前の資産推移, 税引後の最終資産, 投資比率, 取引の記録)

    def add_slot(name, entry, exit_, slots=K):
        eq, expo, trades, _ = sw.simulate(bars, entry, exit_, slots, a.capital, fee)
        eq_t, *_ = sw.simulate(bars, entry, exit_, slots, a.capital, fee, tax=True)
        rows.append((name, eq, eq_t[-1], expo, trades))

    # 比較用
    eq, _, _ = st.simulate(bars, [[1 / N] * N for _ in days], a.capital, fee)
    rows.append(("買って放置(均等)", eq, sw.buy_hold_after_tax(eq[-1], a.capital), 1.0, None))
    _, entry, exit_, _ = sw.make_strategies(C)[2]
    add_slot("短期反発(条件なし)", entry, exit_)

    # A. 短期ブレイクアウト
    def bo_entry(k, i):
        c = C[k]
        if i < 20 or c[i] < max(c[i - 19:i + 1]):
            return None
        return -(c[i] / c[i - 20])  # 20日の上昇率が大きいほど優先
    add_slot("A 短期ブレイクアウト", bo_entry, lambda k, i, h: h >= 5)

    # B. 窓開け上昇の追随
    def gap_entry(k, i):
        if i < 1:
            return None
        gap = O[k][i] / C[k][i - 1] - 1
        return -gap if gap >= 0.04 and C[k][i] >= O[k][i] else None
    add_slot("B 窓開け上昇の追随", gap_entry, lambda k, i, h: h >= 20)

    # C. 月末・月初効果(月末の3営業日前の終値で買いを決め、翌月3営業日目の終値で売りを決める)
    buy_day, sell_day = [False] * T, [False] * T
    for i in range(1, T):
        if days[i].month != days[i - 1].month:      # i は月初の営業日
            if i - 4 >= 0:
                buy_day[i - 4] = True               # 翌日(月末の3営業日前)の始値で買う
            if i + 2 < T:
                sell_day[i + 2] = True              # 翌日(月初4営業日目)の始値で売る
    add_slot("C 月末・月初効果", lambda k, i: 0 if buy_day[i] else None,
             lambda k, i, h: sell_day[i], slots=N)

    # D. ギャップダウン反発(当日中に手仕舞い)
    rets_d, expo_d, trades_d = [0.0], [0.0], []
    for i in range(1, T):
        cands = sorted((O[k][i] / C[k][i - 1] - 1, k) for k in range(N))
        picks = [k for g, k in cands if g <= -0.03][:K]
        rs = [(C[k][i] / O[k][i]) * (1 - fee) ** 2 - 1 for k in picks]
        trades_d += [(r, 0) for r in rs]
        rets_d.append(sum(rs) / K)
        expo_d.append(len(picks) / K)

    # E. 夜間だけ / 日中だけ(全銘柄均等、毎日売買)
    rets_n = [0.0] + [sum(O[k][i] / C[k][i - 1] for k in range(N)) / N * (1 - fee) ** 2 - 1
                      for i in range(1, T)]
    rets_i = [sum(C[k][i] / O[k][i] for k in range(N)) / N * (1 - fee) ** 2 - 1 for i in range(T)]

    for name, rets, expo, trades in [
        ("D ギャップダウン反発", rets_d, sum(expo_d) / T, trades_d),
        ("E1 夜間だけ持つ", rets_n, None, None),
        ("E2 日中だけ持つ", rets_i, None, None),
    ]:
        eq = daily_equity(days, rets, a.capital, False)
        eq_t = daily_equity(days, rets, a.capital, True)
        rows.append((name, eq, eq_t[-1], expo, trades))

    # 夜間・日中はコストなしでも計算しておく(値上がりがどこで生まれているかを見るため)
    gross_n = daily_equity(days, [0.0] + [sum(O[k][i] / C[k][i - 1] for k in range(N)) / N - 1
                                          for i in range(1, T)], a.capital, False)
    gross_i = daily_equity(days, [sum(C[k][i] / O[k][i] for k in range(N)) / N - 1
                                  for i in range(T)], a.capital, False)

    # ---- 出力 ----
    print(f"{'戦略':<18}{'最終資産':>9}{'税引後':>8}{'年率':>7}{'最大下落':>6}{'MAR':>6}"
          f"{'投資比率':>6}{'取引':>6}{'勝率':>5}{'平均損益':>6}"
          + "".join(f"{n:>8}" for n, _, _ in st.PERIODS))
    for name, eq, after, expo, trades in rows:
        r = tf.cagr(a.capital, eq[-1], days[0], days[-1]) if eq[-1] > 0 else -100.0
        dd = tf.max_drawdown(eq)
        line = (f"{name:<18}{eq[-1] / 1e4:>7,.0f}万{after / 1e4:>6,.0f}万"
                f"{r:>6.1f}%{dd:>7.1f}%{r / dd:>7.2f}"
                + (f"{expo * 100:>7.0f}%" if expo is not None else f"{'毎日':>7}"))
        if trades:
            wins = sum(1 for t, _ in trades if t > 0) / len(trades) * 100
            avg = sum(t for t, _ in trades) / len(trades) * 100
            line += f"{len(trades):>7}{wins:>6.0f}%{avg:>+7.2f}%"
        else:
            line += f"{'':>7}{'':>7}{'':>8}"
        line += "".join(f"{v:>+7.1f}%" if v is not None else f"{'-':>8}"
                        for v in (st.period_return(days, eq, d0, d1) for _, d0, d1 in st.PERIODS))
        print(line)

    print(f"\n[コストなしの場合] 夜間だけ: {gross_n[-1] / 1e4:,.0f}万  日中だけ: {gross_i[-1] / 1e4:,.0f}万"
          f"  (買って放置: {rows[0][1][-1] / 1e4:,.0f}万)")
    print("税引後 = 利益に20.315%の税金がかかった場合(短期売買は年ごと、買って放置は最後に1回)")

    out = Path(a.chart).resolve()
    # 夜間・日中だけの戦略はコスト込みでほぼ0円になり、対数目盛りが潰れるので描きません
    st.write_chart(out, days, [(r[0], r[1]) for r in rows if not r[0].startswith("E")])
    print(f"チャート: {out}")


if __name__ == "__main__":
    main()
