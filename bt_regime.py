"""
相場の局面(上昇トレンド・レンジ・下落)ごとに、
  - 現行の短期逆張り(5日で-5%下げた銘柄を買う。損切り-8%・相関0.6フィルタ込み)
  - 12-1モメンタム上位10銘柄(月次入れ替え)
のどちらが強いかを比べるバックテスト。

局面は日経平均(^N225)の前日終値までのデータだけで決めます(先読みなし)。判定方法は3通り:
  A 200日線+ADX : 下落 = 終値<200日線 かつ 200日線が20日前より下
                  上昇トレンド = 終値>200日線 かつ 200日線が上向き かつ ADX(14)>=20
                  レンジ = それ以外
  B ADXだけ      : トレンド = ADX(14)>=25、レンジ = ADX<20、中間 = 20〜25
  C 値動き       : 高ボラ = 20日ボラが過去全期間の70%点以上、低ボラ = それ以外
各戦略の日々の損益を、その日の局面ごとに集めて年率・最大下落・シャープを出します。
さらに局面で切り替える案・半々で持つ案の成績も出します(仮説を先に決めて1回だけ計算)。

全期間(2008〜2026)を使います。plan1 の「直近5年の取り置き」はこの検証では使い切ります。
片道コストは0.1%。切り替え時は、動かした資金に往復0.2%を追加で引きます。

注意: 学習・検証用のプログラムです。実際の発注は行いません。
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date

import bt_improve as bi
import plan1
import strategies as st
import trend_follow as tf


# ---------------------------------------------------------------------------
# 指標
# ---------------------------------------------------------------------------

def adx(bars, n=14):
    T = len(bars)
    out = [None] * T
    tr, pdm, mdm = [0.0] * T, [0.0] * T, [0.0] * T
    for i in range(1, T):
        h, l, pc = bars[i].high, bars[i].low, bars[i - 1].close
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
        up, dn = h - bars[i - 1].high, bars[i - 1].low - l
        pdm[i] = up if up > dn and up > 0 else 0.0
        mdm[i] = dn if dn > up and dn > 0 else 0.0
    atr = sp = sm = None
    dxs, a = [], None
    for i in range(1, T):
        if i <= n:
            if i == n:
                atr, sp, sm = sum(tr[1:n + 1]), sum(pdm[1:n + 1]), sum(mdm[1:n + 1])
            else:
                continue
        else:
            atr = atr - atr / n + tr[i]
            sp = sp - sp / n + pdm[i]
            sm = sm - sm / n + mdm[i]
        if atr <= 0:
            continue
        pdi, mdi = 100 * sp / atr, 100 * sm / atr
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi > 0 else 0.0
        if a is None:
            dxs.append(dx)
            if len(dxs) == n:
                a = sum(dxs) / n
                out[i] = a
        else:
            a = (a * (n - 1) + dx) / n
            out[i] = a
    return out


def regimes(idx_bars):
    """各日の終値時点での局面ラベル(A, B, C)を返す。"""
    c = [b.close for b in idx_bars]
    T = len(c)
    m200 = tf.sma(c, 200)
    ax = adx(idx_bars)
    r = [0.0] + [c[i] / c[i - 1] - 1 for i in range(1, T)]
    vol = [None] * T
    for i in range(20, T):
        x = r[i - 19:i + 1]
        mu = sum(x) / 20
        vol[i] = math.sqrt(sum((v - mu) ** 2 for v in x) / 20)
    A, B, Cc = [None] * T, [None] * T, [None] * T
    hist = []
    for i in range(T):
        if m200[i] is not None and i >= 20 and m200[i - 20] is not None and ax[i] is not None:
            slope_up = m200[i] > m200[i - 20]
            if c[i] < m200[i] and not slope_up:
                A[i] = "下落"
            elif c[i] > m200[i] and slope_up and ax[i] >= 20:
                A[i] = "上昇トレンド"
            else:
                A[i] = "レンジ"
        if ax[i] is not None:
            B[i] = "トレンド" if ax[i] >= 25 else ("レンジ" if ax[i] < 20 else "中間")
        if vol[i] is not None:
            hist.append(vol[i])
            if len(hist) >= 250:
                s = sorted(hist)
                Cc[i] = "高ボラ" if vol[i] >= s[int(len(s) * 0.7)] else "低ボラ"
    return {b.day: (A[i], B[i], Cc[i], ax[i]) for i, b in enumerate(idx_bars)}


# ---------------------------------------------------------------------------
# 集計
# ---------------------------------------------------------------------------

def seg_stats(rets):
    n = len(rets)
    if n < 20:
        return None
    eq, peak, dd = 1.0, 1.0, 0.0
    for x in rets:
        eq *= 1 + x
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
    mu = sum(rets) / n
    sd = math.sqrt(sum((x - mu) ** 2 for x in rets) / n)
    return dict(n=n, ann=(eq ** (245 / n) - 1) * 100, dd=dd * 100,
                sharpe=mu / sd * math.sqrt(245) if sd else 0.0)


def blend(rA, rB, w, cost=0.002, monthly_rebal=False, days=None):
    """
    2つの戦略の日々の損益 rA, rB を、重み w[i](Aの割合、前日までに決まる)で持つ。
    重みが変わったら、動かした資金に cost(往復)をかける。
    monthly_rebal=True なら、重みは月末にだけ合わせ直す(その間は値動きで比率がずれる)。
    """
    va, vb = w[0], 1 - w[0]
    eq = [1.0]
    for i in range(1, len(rA)):
        tot = va + vb
        want = w[i]
        do = (not monthly_rebal and abs(want - va / tot) > 1e-9) or (
            monthly_rebal and days[i].month != days[i - 1].month)
        if do:
            moved = abs(want * tot - va)
            tot -= moved * cost
            va, vb = want * tot, (1 - want) * tot
        va *= 1 + rA[i]
        vb *= 1 + rB[i]
        eq.append(va + vb)
    return eq


def rets_of(eq):
    return [0.0] + [eq[i] / eq[i - 1] - 1 for i in range(1, len(eq))]


def ycagr(days, eq, y0, y1):
    idx = [i for i, d in enumerate(days) if y0 <= d <= y1]
    if len(idx) < 20:
        return None
    a = max(idx[0] - 1, 0)
    return (eq[idx[-1]] / eq[a] - 1) * 100


def main():
    plan1.use_market("jp")
    names, bars, etf, skipped = plan1.load(plan1.read_universe(), 20, False)
    down = plan1.market_down(etf, 20)
    idx = st.get_bars("^N225", 20, False)
    lab = regimes(idx)
    days = [b.day for b in etf]
    T = len(days)
    # 前日終値時点のラベル(先読みなし)
    labs, prev = [], (None, None, None, None)
    for i, d in enumerate(days):
        labs.append(prev)
        prev = lab.get(d, prev)

    d = bi.prepare(bars)
    print(f"{len(bars)}銘柄(除外{len(skipped)}): {days[0]} 〜 {days[-1]}\n", flush=True)

    live = replace(bi.Cfg(), stop=0.08, corr=0.6)
    eq_rev, _, tr_rev = bi.run(d, etf, down, live)
    eq_rev0, _, _ = bi.run(d, etf, down, bi.Cfg())
    eq_mom, _, _ = bi.momentum(d, etf, down)
    eq_momr, _, _ = bi.momentum(d, etf, down, regime=True)
    e0 = etf[0].open
    eq_etf = [b.close / e0 for b in etf]

    rR, rM = rets_of(eq_rev), rets_of(eq_mom)

    # 局面で切り替える案(どの局面で何を持つかは、検証前に仮説で決めたもの)
    labA = [x[0] for x in labs]
    month_end_lab, cur = [], None
    for i in range(T):  # 月次判定: 前月末の終値時点の局面を翌月ずっと使う
        if i == 0 or days[i].month != days[i - 1].month:
            cur = labA[i]
        month_end_lab.append(cur)

    def weights(lbls, down_w):
        return [1.0 if l == "上昇トレンド" else (down_w if l == "下落" else 0.0) for l in lbls]
    # X1: 上昇トレンド→モメンタム、レンジ→逆張り、下落→現金(月次で判定)
    wM = weights(month_end_lab, 0.0)
    wR = [0.0 if l == "下落" else (1.0 if l == "レンジ" else 0.0) for l in month_end_lab]
    eq_x1 = [1.0]
    pm, pr = wM[0], wR[0]
    for i in range(1, T):
        cost = 0.0
        if wM[i] != pm or wR[i] != pr:
            cost = (abs(wM[i] - pm) + abs(wR[i] - pr)) / 2 * 0.002
            pm, pr = wM[i], wR[i]
        eq_x1.append(eq_x1[-1] * (1 - cost) * (1 + wM[i] * rM[i] + wR[i] * rR[i]))
    # X2: 上昇トレンド→モメンタム、それ以外→逆張り(月次)
    eq_x2 = blend(rM, rR, weights(month_end_lab, 0.0))
    # X3: 下落の月だけ逆張り、それ以外はモメンタム(= X2 の「レンジ」もモメンタム)
    eq_x3 = blend(rM, rR, [0.0 if l == "下落" else 1.0 for l in month_end_lab])
    # X4: 半々で持ち、月末に半々へ戻す
    eq_x4 = blend(rM, rR, [0.5] * T, monthly_rebal=True, days=days)
    # X5: 毎日判定で切り替え(X2の毎日版。切り替えコストの影響を見る)
    eq_x5 = blend(rM, rR, weights(labA, 0.0))

    series = [
        ("逆張り(現行: 損切り8%+相関)", eq_rev),
        ("逆張り(改善前)", eq_rev0),
        ("モメンタム上位10", eq_mom),
        ("モメンタム+200日線で現金", eq_momr),
        ("TOPIX ETF 放置", eq_etf),
        ("X1 切替 上昇M/レンジ逆/下落現金", eq_x1),
        ("X2 切替 上昇M/他は逆張り", eq_x2),
        ("X3 切替 下落だけ逆張り/他M", eq_x3),
        ("X4 半々(月次で戻す)", eq_x4),
        ("X5 X2を毎日判定", eq_x5),
    ]

    # --- 全期間 ---
    start = next(i for i in range(T) if labs[i][0] is not None)
    print(f"=== 全期間({days[start]} 〜 {days[-1]})。片道コスト0.1% ===")
    print(f"{'戦略':<30}{'年率':>8}{'最大下落':>8}{'シャープ':>7}")
    for name, eq in series:
        s = seg_stats(rets_of(eq)[start + 1:])
        print(f"{name:<30}{s['ann']:>7.1f}%{s['dd']:>7.1f}%{s['sharpe']:>8.2f}")
    print(f"\n逆張りの取引数 {len(tr_rev)}、1回平均 {sum(tr_rev) / len(tr_rev) * 100:+.2f}%(コスト込み)")

    # --- 局面ごと ---
    schemes = [("A 200日線+ADX", 0, ["上昇トレンド", "レンジ", "下落"]),
               ("B ADXだけ", 1, ["トレンド", "中間", "レンジ"]),
               ("C 値動き", 2, ["低ボラ", "高ボラ"])]
    core = series[:5]
    for title, k, cats in schemes:
        print(f"\n=== 局面別: {title}(年率は、その局面の日だけをつないだときの年率換算) ===")
        for cat in cats:
            sel = [i for i in range(start + 1, T) if labs[i][k] == cat]
            print(f"\n[{cat}] {len(sel)}日({len(sel) / (T - start - 1) * 100:.0f}%)")
            for name, eq in core:
                r = rets_of(eq)
                s = seg_stats([r[i] for i in sel])
                if s:
                    print(f"  {name:<28}{s['ann']:>7.1f}%  DD{s['dd']:>6.1f}%  シャープ{s['sharpe']:>6.2f}")

    # --- 年ごと ---
    print("\n=== 年ごとの損益(%)と、その年の局面Aの内訳 ===")
    short = [("逆張り", eq_rev), ("モメ", eq_mom), ("モメ200", eq_momr), ("ETF", eq_etf),
             ("X2", eq_x2), ("X3", eq_x3), ("X4", eq_x4)]
    print(f"{'年':<6}" + "".join(f"{n:>8}" for n, _ in short) + "   上昇/レンジ/下落 の日の割合")
    for y in range(days[start].year, days[-1].year + 1):
        line = f"{y:<6}"
        for _, eq in short:
            v = ycagr(days, eq, date(y, 1, 1), date(y, 12, 31))
            line += f"{v:>+7.1f}%" if v is not None else f"{'-':>8}"
        sel = [labs[i][0] for i in range(T) if days[i].year == y and labs[i][0]]
        if sel:
            line += "   " + "/".join(f"{sel.count(c) / len(sel) * 100:.0f}" for c in ["上昇トレンド", "レンジ", "下落"])
        print(line)

    # --- 直近の月ごとの局面 ---
    print("\n=== 2025年以降の月ごと(月初の局面Aと、その月の損益) ===")
    print(f"{'月':<9}{'局面':<8}{'ADX':>6}{'逆張り':>8}{'モメ':>8}{'ETF':>8}")
    i = 0
    while i < T:
        j = i
        while j + 1 < T and days[j + 1].month == days[i].month:
            j += 1
        if days[i] >= date(2025, 1, 1):
            a = max(i - 1, 0)
            l = labs[i]
            ax = f"{l[3]:.0f}" if l[3] is not None else "-"
            line = f"{days[i].year}-{days[i].month:02d}  {l[0] or '-':<8}{ax:>6}"
            for eq in (eq_rev, eq_mom, eq_etf):
                line += f"{(eq[j] / eq[a] - 1) * 100:>+7.1f}%"
            print(line)
        i = j + 1
    last = lab.get(idx[-1].day)
    if last:
        print(f"\n最新({idx[-1].day})の局面: A={last[0]} B={last[1]} C={last[2]} ADX={last[3]:.1f}")
    print("\n年率は税引前。モメンタムは今の大型株リストから選ぶため生存者バイアスで高めに出やすい。")


if __name__ == "__main__":
    main()
