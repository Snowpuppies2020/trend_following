"""
いま模擬取引で使っている「短期反発(条件なし)+ETF+②現金」の改善案を比べるバックテスト

前提は plan1.py と同じです(配当込みの株価、universe_jp.txt の銘柄、終値で判定して翌日の寄付きで売買、
直近5年は取り置き期間として使わない)。違いは次の点です。
  - 片道コスト(手数料ゼロでも寄付成行のスリッページがある)を既定で 0.1% にする
  - 改善案ごとの部品(枠の数、損切り、相関フィルタ、出口、下落時のETFの扱い、量の調整)を切り替えられる
  - 年率・最大下落に加え、シャープレシオと期間ごとの年率を出す

使い方:
  python bt_improve.py               # 開発期間で比べる
  python bt_improve.py --demo        # 乱数のデータで動作確認(ネット不要)

注意: 学習・検証用のプログラムです。実際の発注は行いません。
"""

from __future__ import annotations

import argparse
import math
import random
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

import plan1
import strategies as st
import trend_follow as tf


@dataclass
class Cfg:
    slots: int = 5            # 同時に持つ銘柄数(1銘柄 = 資産の 1/slots)
    th: float = 0.05          # 5日間でこれ以上下げたら候補
    rank: str = "r5"          # 候補の順番: r5=下げの大きい順, z=下げ÷普段の値動き の小さい順
    exit: str = "sma5"        # sma5=終値が5日線を上回ったら売る, prevhigh=終値が前日の高値を上回ったら売る
    max_hold: int = 10        # この営業日数を過ぎたら売る
    stop: float = 0.0         # 買値から終値でこれ以上下げたら売る(0 = 損切りなし)
    corr: float = 0.0         # 保有中の銘柄と直近60日の値動きの相関がこれより高い候補は買わない(0 = 使わない)
    down_etf: float = 0.0     # 日経平均が200日線より下のとき、使っていない資金のうちETFで持つ割合(現行は0 = 全部現金)
    invvol: bool = False      # 値動きの大きい銘柄ほど少なく買う(0.5〜1.5倍)
    fee: float = 0.001        # 片道コスト


def prepare(bars):
    C = [[b.close for b in bb] for bb in bars]
    O = [[b.open for b in bb] for bb in bars]
    H = [[b.high for b in bb] for bb in bars]
    R = [[0.0] + [c[i] / c[i - 1] - 1 for i in range(1, len(c))] for c in C]
    vol = [plan1.volatility(c) for c in C]
    sma5 = [tf.sma(c, 5) for c in C]
    T = len(C[0])
    med = []
    for i in range(T):
        v = sorted(x[i] for x in vol if x[i])
        med.append(v[len(v) // 2] if v else None)
    return dict(C=C, O=O, H=H, R=R, vol=vol, sma5=sma5, med=med)


def corr60(R, a, b, i, n=60):
    if i < n:
        return 0.0
    x, y = R[a][i - n + 1:i + 1], R[b][i - n + 1:i + 1]
    mx, my = sum(x) / n, sum(y) / n
    sxy = sum((p - mx) * (q - my) for p, q in zip(x, y))
    sx = math.sqrt(sum((p - mx) ** 2 for p in x))
    sy = math.sqrt(sum((q - my) ** 2 for q in y))
    return sxy / (sx * sy) if sx > 0 and sy > 0 else 0.0


def run(d, etf, down, cfg: Cfg, capital=1_000_000):
    C, O, H, R, vol, sma5, med = (d[k] for k in ("C", "O", "H", "R", "vol", "sma5", "med"))
    N, T, fee = len(C), len(etf), cfg.fee
    cash, units = capital, 0.0
    pos: dict[int, dict] = {}
    to_sell, to_buy = [], []
    equity, expo, trades = [], [], []

    for i in range(T):
        eo = etf[i].open
        # 1) 株の売り
        for k in to_sell:
            p = pos.pop(k)
            proceeds = p["sh"] * O[k][i] * (1 - fee)
            cash += proceeds
            trades.append(proceeds / p["cost"] - 1)
        # 2) 買う資金が足りなければETFを売る
        need = sum(b for _, b in to_buy)
        if need > cash and units > 0:
            u = min(units, (need - cash) / (eo * (1 - fee)))
            units -= u
            cash += u * eo * (1 - fee)
        # 3) 株の買い
        for k, budget in to_buy:
            spend = min(budget, cash)
            if spend > 0:
                pos[k] = {"sh": spend * (1 - fee) / O[k][i], "cost": spend, "entry_i": i,
                          "px": O[k][i]}
                cash -= spend
        to_sell, to_buy = [], []
        # 4) 使っていない資金を、相場の状態に応じてETF/現金に分ける(差が資産の2%以上のときだけ売買)
        frac = cfg.down_etf if (i > 0 and down[i - 1]) else 1.0
        idle = cash + units * eo
        target = frac * idle / eo
        diff = target - units
        if abs(diff) * eo > 0.02 * (idle + 1) or (frac == 0 and units > 0):
            if diff > 0:
                units += diff * (1 - fee)
                cash -= diff * eo
            else:
                units += diff
                cash += -diff * eo * (1 - fee)

        stocks = sum(p["sh"] * C[k][i] for k, p in pos.items())
        value = cash + units * etf[i].close + stocks
        equity.append(value)
        expo.append(stocks / value if value > 0 else 0)

        # 5) シグナル(執行は翌日の寄付き)
        for k, p in pos.items():
            held = i - p["entry_i"]
            if cfg.exit == "sma5":
                ex = sma5[k][i] is not None and C[k][i] > sma5[k][i]
            else:
                ex = C[k][i] > H[k][i - 1]
            if held >= cfg.max_hold or (cfg.stop and C[k][i] <= p["px"] * (1 - cfg.stop)):
                ex = True
            if ex:
                to_sell.append(k)
        free = cfg.slots - (len(pos) - len(to_sell))
        if free <= 0 or i < 5:
            continue
        cands = []
        for k in range(N):
            if k in pos:
                continue
            r5 = C[k][i] / C[k][i - 5] - 1
            if r5 > -cfg.th:
                continue
            if cfg.rank == "z":
                s = vol[k][i]
                if not s:
                    continue
                cands.append((r5 / (s * 5 ** 0.5), k))
            else:
                cands.append((r5, k))
        cands.sort()
        keep = [k for k in pos if k not in to_sell]
        size = value / cfg.slots
        for _, k in cands:
            if len(to_buy) >= free:
                break
            if cfg.corr and any(corr60(R, k, j, i) > cfg.corr for j in keep):
                continue
            m = 1.0
            if cfg.invvol and vol[k][i] and med[i]:
                m = min(1.5, max(0.5, med[i] / vol[k][i]))
            to_buy.append((k, size * m))
            keep.append(k)
    return equity, expo, trades


def momentum(d, etf, down, top=10, look=252, skip=21, regime=False, fee=0.001, capital=1_000_000):
    """
    本来のトレンドフォロー(銘柄間のモメンタム)との比較用。
    月末に、過去12か月(直近1か月を除く)の上昇率が大きい top 銘柄を選び、翌営業日の寄付きで均等に入れ替える。
    regime=True なら、日経平均が200日線より下の月は全部現金にする。使っていない資金は現金。
    """
    C, O = d["C"], d["O"]
    N, T = len(C), len(etf)
    days = [b.day for b in etf]
    cash, sh = capital, {}
    pending = None
    equity, expo, trades = [], [], []
    for i in range(T):
        if pending is not None:
            value = cash + sum(n * O[k][i] for k, n in sh.items())
            tgt = {k: value / len(pending) for k in pending} if pending else {}
            for k in list(sh):
                cur = sh[k] * O[k][i]
                want = tgt.get(k, 0.0)
                if want < cur:
                    sold = (cur - want) / O[k][i]
                    cash += sold * O[k][i] * (1 - fee)
                    sh[k] -= sold
                    if sh[k] <= 1e-9:
                        del sh[k]
            for k, want in tgt.items():
                cur = sh.get(k, 0.0) * O[k][i]
                if want > cur:
                    spend = min(want - cur, cash)
                    sh[k] = sh.get(k, 0.0) + spend * (1 - fee) / O[k][i]
                    cash -= spend
            pending = None
        stocks = sum(n * C[k][i] for k, n in sh.items())
        value = cash + stocks
        equity.append(value)
        expo.append(stocks / value if value > 0 else 0)
        month_end = i + 1 < T and days[i + 1].month != days[i].month
        if month_end and i >= look:
            if regime and down[i]:
                pending = []
            else:
                sc = sorted((-(C[k][i - skip] / C[k][i - look] - 1), k) for k in range(N))
                pending = [k for _, k in sc[:top]]
    return equity, expo, trades


def stats(days, eq, expo, trades):
    r = [eq[i] / eq[i - 1] - 1 for i in range(1, len(eq))]
    m = sum(r) / len(r)
    sd = math.sqrt(sum((x - m) ** 2 for x in r) / len(r))
    cg = tf.cagr(eq[0], eq[-1], days[0], days[-1])
    dd = tf.max_drawdown(eq)
    out = dict(cagr=cg, dd=dd, sharpe=m / sd * math.sqrt(245) if sd else 0, mar=cg / dd if dd else 0,
               expo=sum(expo) / len(expo) * 100, n=len(trades))
    if trades:
        out["win"] = sum(1 for t in trades if t > 0) / len(trades) * 100
        out["avg"] = sum(trades) / len(trades) * 100
        out["worst"] = min(trades) * 100
    return out


def sub_cagr(days, eq, d0, d1):
    idx = [i for i, d in enumerate(days) if d0 <= d <= d1]
    if len(idx) < 50:
        return None
    a, b = idx[0], idx[-1]
    return tf.cagr(eq[a], eq[b], days[a], days[b])


def demo(n=40, T=3000, seed=3):
    rnd = random.Random(seed)
    d0 = date(2008, 1, 4)
    days = []
    d = d0
    while len(days) < T:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    mk = [0.0]
    for _ in range(T - 1):
        mk.append(rnd.gauss(0.0002, 0.012))

    def series(beta, s):
        p, out = 1000.0, []
        for t in range(T):
            r = beta * mk[t] + rnd.gauss(0, s)
            o = p * (1 + rnd.gauss(0, 0.003))
            p *= 1 + r
            out.append(tf.Bar(days[t], o, max(o, p) * 1.005, min(o, p) * 0.995, p, 1e5))
        return out
    bars = [series(rnd.uniform(0.6, 1.4), rnd.uniform(0.01, 0.025)) for _ in range(n)]
    etf = series(1.0, 0.0)
    c = [b.close for b in etf]
    m = tf.sma(c, 200)
    down = [m[i] is not None and c[i] < m[i] for i in range(T)]
    return bars, etf, down


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args()

    if a.demo:
        bars, etf, down = demo()
        label = "乱数データ(動作確認用)"
    else:
        plan1.use_market("jp")
        names, bars, etf, skipped = plan1.load(plan1.read_universe(), 20, a.refresh)
        end = etf[-1].day
        cut = date(end.year - plan1.HOLDOUT_YEARS, end.month, end.day)
        dev_end = max(i for i, b in enumerate(etf) if b.day < cut)
        bars = [b[:dev_end + 1] for b in bars]
        etf = etf[:dev_end + 1]
        down = plan1.market_down(etf, 20, a.refresh)
        label = f"開発期間 {len(bars)}銘柄(除外{len(skipped)})"
    days = [b.day for b in etf]
    d = prepare(bars)
    print(f"{label}: {days[0]} 〜 {days[-1]}  下落判定の日 {sum(down) / len(down) * 100:.0f}%\n")

    base = Cfg()
    variants = [
        ("0 現行", base),
        ("0' 現行 コスト0%", replace(base, fee=0.0)),
        ("0'' 現行 コスト0.2%", replace(base, fee=0.002)),
        ("1 枠10(1銘柄1/10)", replace(base, slots=10)),
        ("2 下落時もETF", replace(base, down_etf=1.0)),
        ("3 下落時ETF半分", replace(base, down_etf=0.5)),
        ("4 損切り-8%", replace(base, stop=0.08)),
        ("5 相関0.6超は買わない", replace(base, corr=0.6)),
        ("6 出口=前日高値超え", replace(base, exit="prevhigh")),
        ("7 最長5日", replace(base, max_hold=5)),
        ("8 z順位", replace(base, rank="z")),
        ("9 逆ボラ量", replace(base, invvol=True)),
        ("10 下げ7%以上", replace(base, th=0.07)),
        ("A 枠10+相関", replace(base, slots=10, corr=0.6)),
        ("B 枠10+相関+ETF半分", replace(base, slots=10, corr=0.6, down_etf=0.5)),
        ("C 枠10+相関+逆ボラ", replace(base, slots=10, corr=0.6, invvol=True)),
    ]
    periods = [("08-12", date(2008, 1, 1), date(2012, 12, 31)),
               ("13-16", date(2013, 1, 1), date(2016, 12, 31)),
               ("17-", date(2017, 1, 1), date(2100, 1, 1))]
    print(f"{'案':<24}{'年率':>7}{'最大下落':>8}{'シャープ':>7}{'MAR':>6}{'株比率':>7}{'取引':>6}"
          f"{'勝率':>6}{'平均':>7}{'最悪':>8}" + "".join(f"{p[0]:>8}" for p in periods))
    for name, cfg in variants:
        eq, expo, trades = run(d, etf, down, cfg)
        s = stats(days, eq, expo, trades)
        line = (f"{name:<24}{s['cagr']:>6.1f}%{s['dd']:>7.1f}%{s['sharpe']:>8.2f}{s['mar']:>7.2f}"
                f"{s['expo']:>6.0f}%{s['n']:>7}{s.get('win', 0):>5.0f}%{s.get('avg', 0):>+6.2f}%"
                f"{s.get('worst', 0):>+7.1f}%")
        for _, d0, d1 in periods:
            v = sub_cagr(days, eq, d0, d1)
            line += f"{v:>+7.1f}%" if v is not None else f"{'-':>8}"
        print(line, flush=True)
    print("\n--- 参考: 1回あたりの利益(コスト前)と、別の考え方の戦略 ---")
    more = [
        ("0 現行 コスト0.05%", replace(base, fee=0.0005)),
        ("11 下げ10%以上 コスト0%", replace(base, th=0.10, fee=0.0)),
        ("11' 下げ10%以上", replace(base, th=0.10)),
        ("12 枠10+損切り8%+相関", replace(base, slots=10, stop=0.08, corr=0.6)),
    ]
    rows = [(n, *run(d, etf, down, c)) for n, c in more]
    rows += [("M モメンタム上位10(月次)", *momentum(d, etf, down)),
             ("M' モメンタム+200日線で現金", *momentum(d, etf, down, regime=True)),
             ("M'' モメンタム上位20+200日線", *momentum(d, etf, down, top=20, regime=True))]
    # ETFを買って持ち続けた場合
    e0 = etf[0].open
    rows.append(("ETF 買って放置", [1_000_000 * b.close / e0 for b in etf], [0.0] * len(etf), []))
    for name, eq, expo, trades in rows:
        s = stats(days, eq, expo, trades)
        line = (f"{name:<24}{s['cagr']:>6.1f}%{s['dd']:>7.1f}%{s['sharpe']:>8.2f}{s['mar']:>7.2f}"
                f"{s['expo']:>6.0f}%{s['n']:>7}{s.get('win', 0):>5.0f}%{s.get('avg', 0):>+6.2f}%"
                f"{s.get('worst', 0):>+7.1f}%")
        for _, d0, d1 in periods:
            v = sub_cagr(days, eq, d0, d1)
            line += f"{v:>+7.1f}%" if v is not None else f"{'-':>8}"
        print(line, flush=True)
    print("\n年率・期間別は税引前。株比率 = 資産のうち短期売買の株の割合の平均。平均/最悪 = 1回の取引の損益。")
    print("特に書いていない案の片道コストは0.1%。")


if __name__ == "__main__":
    main()
