"""
いろいろな投資戦略を、同じ銘柄・同じ期間・同じ条件で比べるプログラム

資金を銘柄数で等分して運用するポートフォリオとして比べます。
どの戦略も、その日の終値までの情報でシグナルを出し、翌営業日の始値で売買します。
手数料+スリッページとして、売買金額の0.1%を差し引きます。配当は含みません。

使い方:
  py strategies.py                       # 日本の大型株10銘柄、20年分
  py strategies.py --basket mid          # 中型株20銘柄で比べる
  py strategies.py AAPL MSFT NVDA --years 15
  py strategies.py --refresh             # 保存済みデータを使わずに取り直す

注意: 学習・検証用のプログラムです。実際の発注は行いません。
"""

from __future__ import annotations

import argparse
import csv
import time
from datetime import date
from pathlib import Path

import trend_follow as tf

CACHE = Path(__file__).with_name("data_cache")

# 中型株(TOPIX Mid400 に含まれてきた規模の銘柄から、業種がばらけるように選んだもの)
MID_BASKET = {
    "6268.T": "ナブテスコ", "6136.T": "OSG", "7240.T": "NOK", "6302.T": "住友重機械",
    "9706.T": "日本空港ビル", "2282.T": "日本ハム", "8016.T": "オンワード", "4631.T": "DIC",
    "2002.T": "日清製粉G", "9364.T": "上組", "8252.T": "丸井G", "6448.T": "ブラザー",
    "3401.T": "帝人", "5214.T": "日本電気硝子", "6754.T": "アンリツ", "6473.T": "ジェイテクト",
    "4061.T": "デンカ", "6703.T": "沖電気", "8233.T": "高島屋", "2531.T": "宝HD",
}
BASKETS = {"large": tf.DEFAULT_BASKET, "mid": MID_BASKET}


# ---------------------------------------------------------------------------
# データ(取得したものは data_cache に保存して再利用します)
# ---------------------------------------------------------------------------

def get_bars(symbol: str, years: int, refresh: bool, adjusted: bool = False) -> list[tf.Bar]:
    path = CACHE / f"{symbol}_{years}y{'_adj' if adjusted else ''}.csv"
    if path.exists() and not refresh:
        with open(path, encoding="utf-8") as f:
            has_volume = "Volume" in f.readline()
        if has_volume or not adjusted:  # 配当込みのデータは、出来高のない古い保存分を取り直す
            return tf.load_csv(str(path))
    time.sleep(0.2)  # 取得先に負担をかけないよう、少し間を空ける
    bars = tf.fetch_yahoo(symbol, years, adjusted)
    CACHE.mkdir(exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
        for b in bars:
            w.writerow([b.day.isoformat(), b.open, b.high, b.low, b.close, b.volume])
    return bars


def align(all_bars: list[list[tf.Bar]]) -> list[list[tf.Bar]]:
    """全銘柄に共通する営業日だけを残して、日付をそろえます。"""
    common = set.intersection(*({b.day for b in bars} for bars in all_bars))
    return [[b for b in bars if b.day in common] for bars in all_bars]


def load_universe(symbols, years, refresh=False):
    """銘柄のデータを読み込み、日付をそろえて (銘柄リスト, 価格データ) を返します。"""
    raw = {}
    for s in symbols:
        try:
            raw[s] = get_bars(s, years, refresh)
        except Exception as e:
            print(f"{s}: 取得できなかったので飛ばします({e})")
    # 上場が新しい・上場廃止などでデータが短い銘柄は、全体の期間が縮まないよう除きます
    longest = max(len(b) for b in raw.values())
    for s, b in list(raw.items()):
        if len(b) < longest * 0.95:
            print(f"{s}: データが短いので除きます({len(b)}日分、{b[0].day} 〜 {b[-1].day})")
            del raw[s]
    return list(raw), align(list(raw.values()))


# ---------------------------------------------------------------------------
# 指標
# ---------------------------------------------------------------------------

def rsi(closes: list[float], n: int) -> list[float | None]:
    """RSI(ワイルダー方式)。"""
    out: list[float | None] = [None] * len(closes)
    gain = loss = 0.0
    for i in range(1, len(closes)):
        ch = closes[i] - closes[i - 1]
        g, l = max(ch, 0.0), max(-ch, 0.0)
        if i <= n:
            gain += g / n
            loss += l / n
        else:
            gain = (gain * (n - 1) + g) / n
            loss = (loss * (n - 1) + l) / n
        if i >= n:
            out[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return out


def stdev(closes: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        w = closes[i - n + 1:i + 1]
        m = sum(w) / n
        out[i] = (sum((x - m) ** 2 for x in w) / n) ** 0.5
    return out


def month_ends(days: list[date]) -> list[bool]:
    return [i == len(days) - 1 or days[i + 1].month != days[i].month for i in range(len(days))]


# ---------------------------------------------------------------------------
# 戦略
#   それぞれ「日 i の終値時点で、銘柄 k を持っていたいか(1)/持ちたくないか(0)」を返します。
#   日 i の判断には、日 i までのデータしか使いません。
# ---------------------------------------------------------------------------

def s_buy_hold(c):
    return [1] * len(c)


def s_ma_cross(c, short=25, long=75):
    """トレンドフォロー: 短期線が長期線より上にある間だけ持つ。"""
    ms, ml = tf.sma(c, short), tf.sma(c, long)
    return [int(ml[i] is not None and ms[i] > ml[i]) for i in range(len(c))]


def s_ma200(c):
    """トレンドフォロー: 終値が200日線より上にある間だけ持つ。"""
    m = tf.sma(c, 200)
    return [int(m[i] is not None and c[i] > m[i]) for i in range(len(c))]


def s_breakout(c, entry=55, exit_=20):
    """ブレイクアウト: 過去55日の最高値を超えたら買い、過去20日の最安値を割ったら売る。"""
    out, hold = [0] * len(c), 0
    for i in range(entry, len(c)):
        if not hold and c[i] > max(c[i - entry:i]):
            hold = 1
        elif hold and c[i] < min(c[i - exit_:i]):
            hold = 0
        out[i] = hold
    return out


def s_rsi2(c):
    """逆張り: 上昇トレンド中(200日線の上)の短期的な売られすぎ(RSI(2)<10)で買い、5日線を上回ったら売る。"""
    r, m5, m200 = rsi(c, 2), tf.sma(c, 5), tf.sma(c, 200)
    out, hold = [0] * len(c), 0
    for i in range(len(c)):
        if m200[i] is None:
            continue
        if not hold and c[i] > m200[i] and r[i] < 10:
            hold = 1
        elif hold and c[i] > m5[i]:
            hold = 0
        out[i] = hold
    return out


def s_bollinger(c, n=20, k=2.0):
    """逆張り: ボリンジャーバンドの-2σを割ったら買い、20日線まで戻ったら売る。"""
    m, sd = tf.sma(c, n), stdev(c, n)
    out, hold = [0] * len(c), 0
    for i in range(len(c)):
        if m[i] is None:
            continue
        if not hold and c[i] < m[i] - k * sd[i]:
            hold = 1
        elif hold and c[i] > m[i]:
            hold = 0
        out[i] = hold
    return out


def s_abs_momentum(c, days, lookback=252):
    """モメンタム: 月末に、過去1年で値上がりしていれば翌月も持つ。"""
    me = month_ends(days)
    out, hold = [0] * len(c), 0
    for i in range(len(c)):
        if me[i] and i >= lookback:
            hold = int(c[i] > c[i - lookback])
        out[i] = hold
    return out


def w_rotation(closes, days, top=3, lookback=252):
    """
    相対モメンタム(ローテーション): 月末に、過去1年の上昇率が高い上位3銘柄を
    1/3ずつ持つ。ただし値下がりしている銘柄は選ばない(その分は現金)。
    この戦略だけは、銘柄ごとではなく全体の比率を直接返します。
    """
    N, T = len(closes), len(days)
    me = month_ends(days)
    weights, cur = [], [0.0] * N
    for i in range(T):
        if me[i] and i >= lookback:
            mom = [(closes[k][i] / closes[k][i - lookback] - 1, k) for k in range(N)]
            picks = [k for r, k in sorted(mom, reverse=True)[:top] if r > 0]
            cur = [1 / top if k in picks else 0.0 for k in range(N)]
        weights.append(cur)
    return weights


# ---------------------------------------------------------------------------
# ポートフォリオのシミュレーション
# ---------------------------------------------------------------------------

def simulate(bars, weights, capital, fee):
    """
    weights[i][k] は、日 i の終値時点で決めた銘柄 k の目標比率です。
    比率が前日から変わった銘柄だけを、翌営業日の始値で目標比率まで売買します。
    """
    N, T = len(bars), len(bars[0])
    cash, sh = capital, [0.0] * N
    held = [0.0] * N          # 現在の目標比率
    pending = None
    equity, exposure, entries = [], [], 0

    for i in range(T):
        if pending is not None:
            value = cash + sum(sh[k] * bars[k][i].open for k in range(N))
            changed = [k for k in range(N) if pending[k] != held[k]]
            # 先に売ってから買う
            for k in sorted(changed, key=lambda k: pending[k] - held[k]):
                px = bars[k][i].open
                diff = pending[k] * value - sh[k] * px
                if diff < 0:
                    cash += -diff * (1 - fee)
                    sh[k] += diff / px
                else:
                    spend = min(diff, cash)
                    sh[k] += spend * (1 - fee) / px
                    cash -= spend
                    if held[k] == 0:
                        entries += 1
                held[k] = pending[k]
            pending = None

        value = cash + sum(sh[k] * bars[k][i].close for k in range(N))
        equity.append(value)
        exposure.append(1 - cash / value)
        if weights[i] != held:
            pending = weights[i]

    return equity, sum(exposure) / T, entries


# ---------------------------------------------------------------------------

STRATEGIES = [
    # (名前, 種類, 関数)
    ("買って放置", "基準", s_buy_hold),
    ("移動平均クロス25/75", "トレンド", s_ma_cross),
    ("200日線フィルター", "トレンド", s_ma200),
    ("ブレイクアウト55/20", "トレンド", s_breakout),
    ("絶対モメンタム", "モメンタム", s_abs_momentum),
    ("ローテーション", "モメンタム", None),  # 名前は持つ銘柄数に合わせて付け直します
    ("RSI(2)逆張り", "逆張り", s_rsi2),
    ("ボリンジャー逆張り", "逆張り", s_bollinger),
]

PERIODS = [
    ("リーマン", date(2007, 7, 1), date(2009, 3, 31)),
    ("アベノミクス", date(2012, 11, 1), date(2015, 6, 30)),
    ("コロナ", date(2020, 1, 15), date(2020, 3, 31)),
    ("直近3年", date(2023, 11, 1), date(2100, 1, 1)),
]


def period_return(days, equity, d0, d1):
    idx = [i for i, d in enumerate(days) if d0 <= d <= d1]
    if len(idx) < 2:
        return None
    return (equity[idx[-1]] / equity[idx[0]] - 1) * 100


def write_chart(path, days, curves):
    """資産の推移を対数目盛りで描いたHTMLを書き出します。"""
    import math
    W, H, PAD = 1000, 460, 50
    colors = ["#888888", "#2b6cb0", "#3182ce", "#63b3ed", "#d69e2e", "#dd6b20", "#38a169", "#9ae6b4"]
    logs = [math.log10(v) for _, eq in curves for v in eq]
    lo, hi = min(logs), max(logs)
    x = lambda i: PAD + i * (W - 2 * PAD) / (len(days) - 1)
    y = lambda v: 20 + (H - 60) * (1 - (math.log10(v) - lo) / (hi - lo))
    step = max(1, len(days) // 600)
    lines, keys = [], []
    for (name, eq), col in zip(curves, colors):
        pts = " ".join(f"{x(i):.1f},{y(eq[i]):.1f}" for i in range(0, len(eq), step))
        w = 2.5 if name == "買って放置" else 1.5
        lines.append(f'<polyline fill="none" stroke="{col}" stroke-width="{w}" points="{pts}"><title>{name}</title></polyline>')
        keys.append(f'<span style="color:{col}">━ {name}</span>')
    grid = []
    for p in range(math.floor(lo), math.ceil(hi) + 1):
        for m in (1, 2, 5):
            v = m * 10 ** p
            if lo <= math.log10(v) <= hi:
                grid.append(f'<line x1="{PAD}" x2="{W - PAD}" y1="{y(v):.1f}" y2="{y(v):.1f}" class="g"/>'
                            f'<text x="{PAD - 4}" y="{y(v) + 4:.1f}" class="lbl" text-anchor="end">{v / 1e4:,.0f}万</text>')
    years = []
    for i in range(1, len(days)):
        if days[i].year != days[i - 1].year and days[i].year % 2 == 0:
            years.append(f'<text x="{x(i):.1f}" y="{H - 20}" class="lbl" text-anchor="middle">{days[i].year}</text>')
    html = f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>投資戦略の比較</title>
<style>
:root {{ --bg:#fff; --fg:#222; --muted:#777; --grid:#eee; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#16181c; --fg:#eee; --muted:#999; --grid:#2a2d33; }} }}
body {{ background:var(--bg); color:var(--fg); font-family:system-ui,sans-serif; margin:16px; }}
svg {{ width:100%; height:auto; max-width:1000px; }}
.lbl {{ fill:var(--muted); font-size:12px; }} .g {{ stroke:var(--grid); }}
.key span {{ display:inline-block; margin:0 14px 4px 0; font-size:14px; }}
</style></head><body>
<h2>資産の推移(初期資金100万円、対数目盛り)</h2>
<div class="key">{''.join(keys)}</div>
<svg viewBox="0 0 {W} {H}">{''.join(grid)}{''.join(years)}{''.join(lines)}</svg>
</body></html>"""
    path.write_text(html, encoding="utf-8")


def main():
    p = argparse.ArgumentParser(description="投資戦略の比較")
    p.add_argument("symbols", nargs="*")
    p.add_argument("--years", type=int, default=20)
    p.add_argument("--capital", type=float, default=1_000_000)
    p.add_argument("--fee", type=float, default=0.001)
    p.add_argument("--refresh", action="store_true", help="保存済みデータを使わずに取り直す")
    p.add_argument("--basket", choices=BASKETS, default="large",
                   help="銘柄を指定しないときに使う銘柄群(large=大型株10, mid=中型株20)")
    p.add_argument("--top", type=int, help="ローテーションで持つ銘柄数(省略時は銘柄数の約3割)")
    p.add_argument("--chart", help="チャートの出力先")
    a = p.parse_args()

    symbols = a.symbols or list(BASKETS[a.basket])
    chart = a.chart or ("strategies.html" if a.symbols or a.basket == "large" else f"strategies_{a.basket}.html")
    _, bars = load_universe(symbols, a.years, a.refresh)
    days = [b.day for b in bars[0]]
    closes = [[b.close for b in bb] for bb in bars]
    N = len(bars)
    top = a.top or max(1, round(N * 0.3))
    print(f"{N}銘柄、{days[0]} 〜 {days[-1]}({len(days)}営業日)\n")

    results, curves = [], []
    for name, kind, fn in STRATEGIES:
        if fn is None:
            name = f"ローテーション上位{top}"
            weights = w_rotation(closes, days, top)
        else:
            wants = [fn(c, days) if fn is s_abs_momentum else fn(c) for c in closes]
            weights = [[wants[k][i] / N for k in range(N)] for i in range(len(days))]
        eq, expo, n = simulate(bars, weights, a.capital, a.fee)
        r = tf.cagr(a.capital, eq[-1], days[0], days[-1])
        dd = tf.max_drawdown(eq)
        results.append((name, kind, eq[-1], r, dd, r / dd, expo * 100, n,
                        [period_return(days, eq, d0, d1) for _, d0, d1 in PERIODS]))
        curves.append((name, eq))

    head = f"{'戦略':<14}{'種類':<6}{'最終資産':>10}{'年率':>7}{'最大下落':>7}{'MAR':>6}{'投資比率':>6}{'取引':>6}"
    head += "".join(f"{n:>9}" for n, _, _ in PERIODS)
    print(head)
    for name, kind, final, r, dd, mar, expo, n, per in results:
        line = (f"{name:<14}{kind:<6}{final / 1e4:>8,.0f}万{r:>6.1f}%{dd:>7.1f}%{mar:>7.2f}"
                f"{expo:>7.0f}%{n:>7}")
        line += "".join(f"{v:>+8.1f}%" if v is not None else f"{'-':>9}" for v in per)
        print(line)
    print("\n投資比率 = 期間中、平均して資金の何%を株に投じていたか。取引 = 買いを入れた回数(全銘柄の合計)")

    out = Path(chart).resolve()
    write_chart(out, days, curves)
    print(f"チャート: {out}")


if __name__ == "__main__":
    main()
