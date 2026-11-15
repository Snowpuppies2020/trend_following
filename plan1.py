"""
改善プランのステップ1と①を検証するプログラム

  ステップ1(検証の前提を固める)
    - 配当込みの株価(調整後終値)を使う
    - 対象を universe_jp.txt の約190銘柄に広げる
    - 直近5年は「取り置き期間」として、ふだんは一切使わない(--holdout を付けたときだけ使う)
  ①使っていない資金を指数ETFに入れる
    - 短期売買に使っていない資金は、TOPIX連動ETF(1305.T)で持つ
    - 株を買う資金が足りないときは、必要な分だけETFを売る

どの戦略も、その日の終値までの情報でシグナルを出し、翌営業日の始値で売買します。
TOPIX ETFのデータが2008年1月からなので、検証も2008年1月から始めます。

使い方:
  py plan1.py                # 開発期間(2008年1月〜5年前)で検証
  py plan1.py --fee 0.0005   # 片道コストを変える
  py plan1.py --holdout      # 取り置き期間(直近5年)で検証する。改善が終わったときに1回だけ使う

注意: 学習・検証用のプログラムです。実際の発注は行いません。
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
from pathlib import Path

import strategies as st
import swing as sw
import trend_follow as tf

HOLDOUT_YEARS = 5
HERE = Path(__file__).parent

# 市場ごとの設定(--market で切り替え)
MARKETS = {
    "jp": dict(
        etf="1305.T", etf_label="TOPIX ETF",   # TOPIX連動ETF(配当込みのデータが2008年1月から)
        index="^N225",                          # 市場全体の下落を判定する指数(改善策②)
        universe=HERE / "universe_jp.txt", years=20,
        broken=(0.6, 1.6),                      # 値幅制限があるので、これを超える1日の動きはデータの誤り
    ),
    "us": dict(
        etf="SPY", etf_label="S&P500 ETF",
        index="SPY",
        universe=HERE / "universe_us.txt", years=21,  # 200日線の計算のため、1年多く取る
        broken=(0.35, 2.5),                     # 米国株は値幅制限がないので、範囲を広めにとる
    ),
}
ETF, ETF_LABEL, INDEX = "1305.T", "TOPIX ETF", "^N225"
UNIVERSE_FILE, BROKEN = MARKETS["jp"]["universe"], (0.6, 1.6)


def use_market(name):
    global ETF, ETF_LABEL, INDEX, UNIVERSE_FILE, BROKEN
    m = MARKETS[name]
    ETF, ETF_LABEL, INDEX, UNIVERSE_FILE, BROKEN = m["etf"], m["etf_label"], m["index"], m["universe"], m["broken"]
    return m


# ---------------------------------------------------------------------------
# データ
# ---------------------------------------------------------------------------

def read_universe(path=None) -> list[str]:
    path = path or UNIVERSE_FILE
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        code = line.split("#")[0].strip()
        if code:
            out.append(code)
    return out


def looks_broken(bars) -> bool:
    """日本株には値幅制限があるので、1日で価格が0.6倍未満・1.6倍超になるのはデータの誤り(分割の調整漏れなど)とみなします。"""
    for i in range(1, len(bars)):
        p = bars[i - 1].close
        lo, hi = BROKEN
        if not (lo < bars[i].close / p < hi and lo < bars[i].open / p < hi):
            return True
    return False


def clean(bars):
    """始値が0などになっている日(データの欠け)は、その日の終値で埋めます。"""
    out = []
    for b in bars:
        if b.close <= 0:
            continue
        o = b.open if b.open > 0 else b.close
        out.append(tf.Bar(b.day, o, max(b.high, o, b.close), min(x for x in (b.low, o, b.close) if x > 0),
                          b.close, b.volume))
    return out


def load(symbols, years, refresh):
    etf = clean(st.get_bars(ETF, years, refresh, adjusted=True))
    cal = [b.day for b in etf]
    names, out, skipped = [], [], []
    for s in symbols:
        try:
            bars = clean(st.get_bars(s, years, refresh, adjusted=True))
        except Exception as e:
            skipped.append(f"{s}(取得失敗: {e})")
            continue
        if not bars or bars[0].day > cal[0] + timedelta(days=10):
            skipped.append(f"{s}(上場が{bars[0].day if bars else '?'}と新しい)")
            continue
        if bars[-1].day < cal[-1] - timedelta(days=10):
            skipped.append(f"{s}(データが{bars[-1].day}で終わっている)")
            continue
        if looks_broken(bars):
            skipped.append(f"{s}(株価データに不自然な飛びがある)")
            continue
        # ETFの営業日にそろえる。値が付かなかった日は前日の終値で埋める
        by_day = {b.day: b for b in bars}
        prev = next(b for b in bars if b.day >= cal[0])
        filled = []
        for d in cal:
            b = by_day.get(d)
            if b is None:
                b = tf.Bar(d, prev.close, prev.close, prev.close, prev.close, 0.0)
            filled.append(b)
            prev = b
        names.append(s)
        out.append(filled)
    return names, out, etf, skipped


# ---------------------------------------------------------------------------
# シミュレーション(swing.simulate に「使っていない資金はETFで持つ」を加えたもの)
# ---------------------------------------------------------------------------

def market_down(etf, years, refresh=False, margin=0.0) -> list[bool]:
    """
    改善策②: 日経平均が200日線より下なら「市場全体が下落中」とみなします。
    (TOPIX ETF のデータは2008年1月からで、200日線が2008年秋まで計算できないため、
     2006年からデータのある日経平均で判定します)
    """
    idx = st.get_bars(INDEX, years, refresh)
    c = [b.close for b in idx]
    m = tf.sma(c, 200)
    # margin: 改善案C。200日線を margin(0.05 = 5%)以上下回ったときだけ「下落中」とする
    flag = {b.day: m[i] is not None and c[i] < m[i] * (1 - margin) for i, b in enumerate(idx)}
    out, prev = [], False
    for b in etf:
        prev = flag.get(b.day, prev)  # 日付が合わない日は前の日の判定を使う
        out.append(prev)
    return out


def volatility(closes: list[float], n: int = 20) -> list[float | None]:
    """改善策③: 直近20日の日々の騰落率の標準偏差(その銘柄の「普段の値動きの大きさ」)。"""
    r = [None] + [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]
    out: list[float | None] = [None] * len(closes)
    for i in range(n, len(closes)):
        w = r[i - n + 1:i + 1]
        m = sum(w) / n
        out[i] = (sum((x - m) ** 2 for x in w) / n) ** 0.5
    return out


def make_step3(closes):
    """
    改善策③の部品を作ります。
      z_entry(need_trend): 5日間の下落を、その銘柄の普段の値動きで割った値(z)が -2 未満なら買う。
                           z が小さい(普段に比べて大きく下げた)銘柄ほど優先
      size(k, i)         : 値動きの大きい銘柄ほど少なく買う倍率。
                           その日の全銘柄の値動きの中央値 ÷ その銘柄の値動き(0.5〜1.5倍に制限)
    """
    vol = [volatility(c) for c in closes]
    m200 = [tf.sma(c, 200) for c in closes]
    T = len(closes[0])
    med = []
    for i in range(T):
        v = sorted(x[i] for x in vol if x[i])
        med.append(v[len(v) // 2] if v else None)

    def z_entry(need_trend):
        def entry(k, i):
            c, s = closes[k], vol[k][i]
            if i < 5 or not s:
                return None
            if need_trend and (m200[k][i] is None or c[i] <= m200[k][i]):
                return None
            z = (c[i] / c[i - 5] - 1) / (s * 5 ** 0.5)
            return z if z < -2 else None
        return entry

    def size(k, i):
        s = vol[k][i]
        if not s or not med[i]:
            return 1.0
        return min(1.5, max(0.5, med[i] / s))

    return z_entry, size


def volume_ratio(bars, n: int = 20) -> list[float | None]:
    """改善策⑤: その日の出来高 ÷ 前日までの20日間の平均出来高。出来高のない日は None。"""
    v = [b.volume for b in bars]
    out: list[float | None] = [None] * len(v)
    total = sum(v[:n])
    for i in range(n, len(v)):
        avg = total / n
        out[i] = v[i] / avg if avg > 0 and v[i] > 0 else None
        total += v[i] - v[i - n]
    return out


def with_volume(entry, vr, mode):
    """
    改善策⑤: もとの買い条件に出来高を組み合わせます。
      "filter": もとの条件を満たし、さらに出来高が普段の2倍以上の銘柄だけ買う(投げ売りのような下げ)
      "rank"  : 買う条件は変えず、出来高が普段より多い銘柄から順に買う
    """
    def f(k, i):
        s = entry(k, i)
        if s is None:
            return None
        r = vr[k][i]
        if mode == "filter":
            return s if r is not None and r >= 2 else None
        return -(r or 0)
    return f


def gap_down_returns(bars, fee, picks=5, threshold=-0.03, slip=0.0):
    """
    改善策④: ギャップダウン反発の、日ごとの騰落率(建てた金額の合計に対する割合)。
    前日終値より3%以上安く始まった銘柄を、下げの大きい順に最大5銘柄、1/5ずつ始値で買い、終値で売ります。
    いちにち信用で、その日のうちに決済する想定です。
    slip: 実際の買値が始値よりどれだけ高くなるか。始値が決まってから窓の大きさが分かるので、
          始値ちょうどでは買えず、少し後の価格で買うことになるためです。
    """
    T = len(bars[0])
    out, n = [0.0] * T, 0
    for i in range(1, T):
        gaps = sorted((bars[k][i].open / bars[k][i - 1].close - 1, k) for k in range(len(bars)))
        chosen = [k for g, k in gaps if g <= threshold][:picks]
        out[i] = sum(bars[k][i].close / (bars[k][i].open * (1 + slip)) * (1 - fee) ** 2 - 1
                     for k in chosen) / picks
        n += len(chosen)
    return out, n


def simulate(bars, etf, entry, exit_, slots, capital, fee, tax=False, start=0, use_etf=True,
             down=None, half_in_down=False, cash_in_down=False, size_fn=None,
             intraday=None, intraday_scale=0.0):
    """
    down         : market_down() の結果。None なら改善策②を使わない
    half_in_down : 市場全体が下落中は、1銘柄あたりの買う量を半分にする
    cash_in_down : 市場全体が下落中は、使っていない資金をETFではなく現金で持つ
    size_fn      : 改善策③。銘柄ごとの買う量の倍率を返す関数(None なら全銘柄同じ量)
    intraday     : 改善策④。gap_down_returns() の日ごとの騰落率
    intraday_scale: ④で1日に建てる金額の合計を、前日の資産の何倍にするか(1.0 = 資産と同じ額)
                    いちにち信用なので、ほかで持っている株やETFとは別に、資産を担保にして取引します
    """
    T = len(etf)
    days = [b.day for b in etf]
    down = down or [False] * T
    cash, units, etf_cost = capital, 0.0, 0.0
    pos: dict[int, dict] = {}
    to_sell, to_buy = [], []
    book = sw.TaxBook()
    equity, stock_share, trades = [], [], []

    for i in range(start, T):
        eo = etf[i].open
        # 1) 株の売り
        for k in to_sell:
            p = pos.pop(k)
            proceeds = p["shares"] * bars[k][i].open * (1 - fee)
            cash += proceeds
            book.add(proceeds - p["cost"])
            trades.append(((proceeds - p["cost"]) / p["cost"], i - p["entry_i"]))
        # 2) 株を買う資金(と税金の支払い)が足りなければ、必要な分だけETFを売る
        #    市場全体が下落中で cash_in_down なら、ETFはすべて売って現金にする
        hold_etf = use_etf and not (cash_in_down and i > 0 and down[i - 1])
        need = sum(b for _, b in to_buy)
        if use_etf and units > 0 and (need > cash or not hold_etf):
            value = units * eo if not hold_etf else min(need - cash, units * eo)
            u = value / eo
            part = etf_cost * u / units
            proceeds = value * (1 - fee)
            book.add(proceeds - part)
            etf_cost -= part
            units -= u
            cash += proceeds
        # 3) 株の買い
        for k, budget in to_buy:
            spend = min(budget, cash)
            if spend > 0:
                pos[k] = {"shares": spend * (1 - fee) / bars[k][i].open, "cost": spend, "entry_i": i}
                cash -= spend
        to_sell, to_buy = [], []
        # 4) 残った現金はETFに入れる
        if hold_etf and cash > 0:
            units += cash * (1 - fee) / eo
            etf_cost += cash
            cash = 0.0

        # 改善策④: その日のうちに決済するギャップダウン反発の損益
        if intraday and intraday_scale:
            pnl = (equity[-1] if equity else capital) * intraday_scale * intraday[i]
            cash += pnl
            book.add(pnl)

        stocks = sum(p["shares"] * bars[k][i].close for k, p in pos.items())
        value = cash + units * etf[i].close + stocks
        if tax and (i == T - 1 or days[i + 1].year != days[i].year):
            if i == T - 1:  # 最終日は、持っているものをすべて売ったものとして精算
                for k, p in pos.items():
                    book.add(p["shares"] * bars[k][i].close * (1 - fee) - p["cost"])
                book.add(units * etf[i].close * (1 - fee) - etf_cost)
            t = book.close_year()
            cash -= t
            value -= t
        equity.append(value)
        stock_share.append(stocks / value if value > 0 else 0)

        # 5) シグナル判定(執行は翌日)
        to_sell = [k for k, p in pos.items() if exit_(k, i, i - p["entry_i"])]
        free = slots - (len(pos) - len(to_sell))
        if free > 0:
            cands = []
            for k in range(len(bars)):
                if k not in pos:
                    s = entry(k, i)
                    if s is not None:
                        cands.append((s, k))
            cands.sort()
            size = value / slots * (0.5 if half_in_down and down[i] else 1.0)
            to_buy = [(k, size * (size_fn(k, i) if size_fn else 1.0)) for _, k in cands[:free]]

    return equity, sum(stock_share) / len(stock_share), trades


def buy_hold(series_list, capital, fee, start, tax):
    """複数の銘柄(またはETF1本)を均等に買って持ち続けた場合。初日の終値で決めて翌日の始値で買います。"""
    n = len(series_list)
    shares = [capital / n * (1 - fee) / s[start + 1].open for s in series_list]
    eq = [capital] + [sum(sh * s[i].close for sh, s in zip(shares, series_list))
                      for i in range(start + 1, len(series_list[0]))]
    final = eq[-1]
    if tax:
        final -= max(final * (1 - fee) - capital, 0) * sw.TAX_RATE
    return eq, final


# ---------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description="改善プラン ステップ1+①の検証")
    p.add_argument("--market", choices=MARKETS, default="jp", help="jp=日本株, us=米国株")
    p.add_argument("--years", type=int, help="取得する年数(省略時は市場ごとの既定値)")
    p.add_argument("--positions", type=int, default=5)
    p.add_argument("--capital", type=float, default=1_000_000)
    p.add_argument("--fee", type=float, default=0.0, help="片道コスト(楽天証券ゼロコースの寄付成行を想定して0)")
    p.add_argument("--holdout", action="store_true", help="取り置き期間(直近5年)で検証する")
    p.add_argument("--step", type=int, choices=(2, 3, 4, 5, 6), default=6, help="どの改善策を比べるか")
    p.add_argument("--gap-slip", type=float, default=0.0,
                   help="④で、買値が始値よりどれだけ高くなるか(0.002 = 0.2%%)")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--chart", help="チャートの出力先")
    a = p.parse_args()
    m = use_market(a.market)
    years = a.years or m["years"]

    names, bars, etf, skipped = load(read_universe(), years, a.refresh)
    end = etf[-1].day
    cut = date(end.year - HOLDOUT_YEARS, end.month, end.day)
    dev_end = max(i for i, b in enumerate(etf) if b.day < cut)

    if a.holdout:
        start = dev_end + 1 - 1          # 取り置き期間の直前の日から(指標の計算には過去のデータも使う)
        label = "取り置き期間"
    else:
        # 開発期間: 取り置き期間のデータは切り捨てて、計算にも一切使わない
        bars = [b[:dev_end + 1] for b in bars]
        etf = etf[:dev_end + 1]
        start = 0
        label = "開発期間"
    days = [b.day for b in etf][start:]
    C = [[b.close for b in bb] for bb in bars]

    print(f"{label}: {days[0]} 〜 {days[-1]}  {len(bars)}銘柄(除外 {len(skipped)}銘柄)  "
          f"同時に最大{a.positions}銘柄  片道コスト{a.fee * 100:.2f}%  配当込み\n")

    rows = []
    eq, after = buy_hold([etf], a.capital, a.fee, start, True)
    rows.append((f"{ETF_LABEL} 買って放置", eq, after, 1.0, None))
    eq, after = buy_hold(bars, a.capital, a.fee, start, True)
    rows.append((f"{len(bars)}銘柄均等 買って放置", eq, after, 1.0, None))

    down = market_down(etf, years, a.refresh)
    print(f"市場全体が下落中({INDEX}が200日線より下)だった日: "
          f"{sum(down[start:]) / len(down[start:]) * 100:.0f}%\n")

    # 改善策②の参考: ETFだけを、200日線より上のときに持ち、下のときは現金にする
    none = lambda k, i: None
    args = (bars, etf, none, lambda k, i, h: True, a.positions, a.capital, a.fee)
    eq, *_ = simulate(*args, start=start, down=down, cash_in_down=True)
    eq_t, *_ = simulate(*args, tax=True, start=start, down=down, cash_in_down=True)
    rows.append((f"{ETF_LABEL} 200日線で退避", eq, eq_t[-1], 0.0, None))

    z_entry, size = make_step3(C)
    base = dict(use_etf=True, cash_in_down=True)  # ②までで一番良かった組み合わせ
    if a.step == 2:
        variants = [
            ("", dict(use_etf=False), False),
            (" +ETF", dict(use_etf=True), False),
            (" +ETF ②現金", base, False),
            (" +ETF ②現金・半分", dict(base, half_in_down=True), False),
            (" ②半分", dict(use_etf=False, half_in_down=True), False),
        ]
    elif a.step == 3:
        variants = [
            (" ②まで", base, False),
            (" ③判断", base, True),
            (" ③量", dict(base, size_fn=size), False),
            (" ③判断+量", dict(base, size_fn=size), True),
        ]
    elif a.step == 6:
        # 改善案A(ETFを中心に持つ)と C(200日線のルールを緩める)
        down5 = market_down(etf, years, a.refresh, margin=0.05)
        loose = dict(base, down=down5)
        variants = [
            (" ②まで", base, False),
            (" C 5%下で現金", loose, False),
            (" C ②なし", dict(use_etf=True), False),
            (" A 中心75%", dict(base, core=0.75), False),
            (" A+C", dict(loose, core=0.75), False),
        ]
    elif a.step == 5:
        vr = [volume_ratio(bb) for bb in bars]
        variants = [
            (" ②まで", base, False),
            (" ⑤条件", base, "filter"),
            (" ⑤優先", base, "rank"),
        ]
    else:
        gap, n_gap = gap_down_returns(bars, a.fee, slip=a.gap_slip)
        active = sum(1 for r in gap[start:] if r != 0)
        print(f"④ギャップダウン反発: 取引 {n_gap}回、取引のあった日 {active / len(gap[start:]) * 100:.0f}%\n")
        args = (bars, etf, none, lambda k, i, h: True, a.positions, a.capital, a.fee)
        kw = dict(use_etf=False, intraday=gap, intraday_scale=1.0)
        eq, *_ = simulate(*args, start=start, **kw)
        eq_t, *_ = simulate(*args, tax=True, start=start, **kw)
        rows.append(("ギャップダウン反発のみ", eq, eq_t[-1], 0.0, None))
        variants = [
            (" ②まで", base, False),
            (" ④半分", dict(base, intraday=gap, intraday_scale=0.5), False),
            (" ④全額", dict(base, intraday=gap, intraday_scale=1.0), False),
        ]
    z_versions = {"短期反発": z_entry(True), "短期反発(条件なし)": z_entry(False)}
    for name, entry0, exit_, _ in sw.make_strategies(C):
        if a.step == 6 and name == "短期反発":
            continue  # 最終候補の2つ(RSI(2)逆張り、短期反発(条件なし))だけを比べる
        for suffix, kw, use_z in variants:
            kw = dict(kw)
            dn = kw.pop("down", down)
            core = kw.pop("core", 0.0)
            if use_z in ("filter", "rank"):        # 改善策⑤
                entry = with_volume(entry0, vr, use_z)
            elif use_z and name not in z_versions:
                continue  # RSI(2)はもともと値動きで割った指標なので、③判断は使わない
            else:
                entry = z_versions[name] if use_z else entry0
            # 改善案A: 資産の core(75%)はずっとETFで持ち、残りだけで短期売買する
            sat = a.capital * (1 - core)
            args = (bars, etf, entry, exit_, a.positions, sat, a.fee)
            eq, share, trades = simulate(*args, start=start, down=dn, **kw)
            eq_t, *_ = simulate(*args, tax=True, start=start, down=dn, **kw)
            after = eq_t[-1]
            if core:
                core_eq, core_after = buy_hold([etf], a.capital * core, a.fee, start, True)
                eq = [x + y for x, y in zip(eq, core_eq)]
                after += core_after
                share *= 1 - core
            rows.append((f"{name}{suffix}", eq, after, share, trades))

    periods = [(n, d0, d1) for n, d0, d1 in st.PERIODS if d0 <= days[-1] and d1 >= days[0]]
    print(f"{'戦略':<26}{'最終資産':>9}{'税引後':>8}{'年率':>7}{'最大下落':>6}{'MAR':>6}"
          f"{'株の比率':>6}{'取引':>6}{'勝率':>5}{'平均損益':>6}"
          + "".join(f"{n:>8}" for n, _, _ in periods))
    for name, eq, after, share, trades in rows:
        r = tf.cagr(a.capital, eq[-1], days[0], days[-1])
        dd = tf.max_drawdown(eq)
        line = (f"{name:<26}{eq[-1] / 1e4:>7,.0f}万{after / 1e4:>6,.0f}万{r:>6.1f}%{dd:>7.1f}%"
                f"{r / dd:>7.2f}{share * 100:>7.0f}%")
        if trades:
            wins = sum(1 for t, _ in trades if t > 0) / len(trades) * 100
            avg = sum(t for t, _ in trades) / len(trades) * 100
            line += f"{len(trades):>7}{wins:>6.0f}%{avg:>+7.2f}%"
        else:
            line += f"{'':>7}{'':>7}{'':>8}"
        line += "".join(f"{v:>+7.1f}%" if v is not None else f"{'-':>8}"
                        for v in (st.period_return(days, eq, d0, d1) for _, d0, d1 in periods))
        print(line)

    print("\n株の比率 = 資産のうち、短期売買で持っている株の割合の平均(+ETF では残りはETF)")
    print("②現金 = 市場全体が下落中は、使っていない資金をETFから現金に移す")
    print("②半分 = 市場全体が下落中は、1銘柄あたりの買う量を半分にする")
    print("③判断 = 5日間の下落を普段の値動き(20日の標準偏差)で割った値が -2 未満なら買う(5%の基準の代わり)")
    print("③量   = 値動きの大きい銘柄ほど少なく買う(全銘柄の中央値との比、0.5〜1.5倍)")
    print("④半分/全額 = ギャップダウン反発をいちにち信用で重ねる。1日に建てる金額の合計が資産の半分/同額")
    print("⑤条件 = もとの買い条件に加えて、出来高が普段(前日までの20日平均)の2倍以上のときだけ買う")
    print("⑤優先 = 買い条件は同じで、出来高が普段より多い銘柄から順に買う")
    print("C 5%下で現金 = ②現金の判定を緩め、200日線を5%以上下回ったときだけ現金にする")
    print("C ②なし = ②現金をやめ、使っていない資金はいつもETFで持つ")
    print("A 中心75% = 資産の75%はずっとETFで持ち、残り25%で短期売買(②現金あり)。A+C は25%側に「C 5%下で現金」")
    print("税引後 = 利益に20.315%の税金がかかった場合(短期売買は年ごと、買って放置は最後に1回)")
    if a.market == "jp" and any(n == "リーマン" for n, _, _ in periods):
        print("リーマン = 2008年1月〜2009年3月(ETFのデータが2008年1月からのため)")
    if skipped:
        print(f"\n除外した銘柄: {', '.join(skipped)}")

    prefix = "plan1" if a.market == "jp" else f"plan1_{a.market}"
    out = Path(a.chart or (f"{prefix}_holdout.html" if a.holdout else f"{prefix}.html")).resolve()
    keep = [r for r in rows if r[0].startswith((ETF_LABEL, f"{len(bars)}銘柄", "短期反発(条件なし)"))]
    st.write_chart(out, days, [(r[0], r[1]) for r in keep][:8])
    print(f"チャート: {out}")


if __name__ == "__main__":
    main()
