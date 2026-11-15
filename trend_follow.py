"""
トレンドフォロー戦略(移動平均クロス)のバックテスト

Python標準ライブラリだけで動きます(pandas などのインストールは不要です)。

ルール(買いのみ):
  - エントリー: 短期移動平均が長期移動平均を下から上に抜けた(ゴールデンクロス)
  - 手仕舞い  : 短期が長期を上から下に抜けた(デッドクロス)
                または、買値から stop_loss_pct 以上下落した(損切り)
  - 執行      : シグナルが出た「翌営業日の始値」で売買します(未来の情報を使わないため)

使い方:
  py trend_follow.py                      # トヨタ(7203.T)で5年分
  py trend_follow.py AAPL --short 20 --long 50
  py trend_follow.py 7203.T --csv data.csv   # 自分のCSV(Date,Open,High,Low,Close)を使う
  py trend_follow.py --demo               # ネット接続なしで、ランダムな価格データで試す
  py trend_follow.py 7203.T --optimize --years 10   # 最適な日数の組み合わせを探す
  py trend_follow.py --multi --years 10             # 日本の大型株10銘柄で比べる
  py trend_follow.py AAPL MSFT NVDA --multi --years 10

注意: これは学習・検証用のプログラムです。実際の発注は行いません。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import statistics
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


# ---------------------------------------------------------------------------
# データ
# ---------------------------------------------------------------------------

@dataclass
class Bar:
    day: date
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0  # 出来高(データがないときは0)


def fetch_yahoo(symbol: str, years: int, adjusted: bool = False) -> list[Bar]:
    """
    Yahoo Finance から日足を取得します。
    adjusted=True のときは、配当も含めて調整した株価(調整後終値の比率で始値・高値・安値もそろえる)を返します。
    """
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        f"?range={years}y&interval=1d&events=div%2Csplit"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.load(resp)

    result = data["chart"]["result"][0]
    q = result["indicators"]["quote"][0]
    adj = result["indicators"].get("adjclose", [{}])[0].get("adjclose") if adjusted else None
    if adjusted and not adj:
        raise ValueError("調整後終値がありません")
    vols = q.get("volume") or [0] * len(result["timestamp"])
    bars = []
    for j, (ts, o, h, l, c) in enumerate(zip(result["timestamp"], q["open"], q["high"], q["low"], q["close"])):
        if None in (o, h, l, c) or c == 0:  # 欠損した日は飛ばす
            continue
        f = 1.0
        if adjusted:
            if adj[j] is None:
                continue
            f = adj[j] / c
        bars.append(Bar(datetime.fromtimestamp(ts, timezone.utc).date(), o * f, h * f, l * f, c * f,
                        float(vols[j] or 0)))
    return bars


def load_csv(path: str) -> list[Bar]:
    """Date,Open,High,Low,Close の列を持つCSVを読み込みます。"""
    bars = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            bars.append(Bar(
                date.fromisoformat(row["Date"][:10]),
                float(row["Open"]), float(row["High"]),
                float(row["Low"]), float(row["Close"]),
                float(row.get("Volume") or 0),
            ))
    bars.sort(key=lambda b: b.day)
    return bars


def demo_data(days: int = 1250, seed: int = 1) -> list[Bar]:
    """トレンドのある期間とない期間が混ざったランダムな価格を作ります。"""
    rng = random.Random(seed)
    price, drift = 1000.0, 0.0
    d = date(2021, 1, 4)
    bars = []
    while len(bars) < days:
        if d.weekday() < 5:
            if rng.random() < 0.01:  # ときどき相場の流れが変わる
                drift = rng.choice([-0.0015, 0.0, 0.0, 0.002])
            o = price * (1 + rng.gauss(0, 0.004))
            c = o * (1 + drift + rng.gauss(0, 0.015))
            h = max(o, c) * (1 + abs(rng.gauss(0, 0.005)))
            l = min(o, c) * (1 - abs(rng.gauss(0, 0.005)))
            bars.append(Bar(d, o, h, l, c))
            price = c
        d += timedelta(days=1)
    return bars


# ---------------------------------------------------------------------------
# 指標
# ---------------------------------------------------------------------------

def sma(values: list[float], n: int) -> list[float | None]:
    """単純移動平均。最初の n-1 日分は None になります。"""
    out: list[float | None] = [None] * len(values)
    total = 0.0
    for i, v in enumerate(values):
        total += v
        if i >= n:
            total -= values[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


# ---------------------------------------------------------------------------
# バックテスト
# ---------------------------------------------------------------------------

@dataclass
class Trade:
    entry_day: date
    entry_price: float
    exit_day: date | None = None
    exit_price: float | None = None
    reason: str = ""

    @property
    def pnl_pct(self) -> float:
        return (self.exit_price / self.entry_price - 1) * 100


def backtest(bars, short_n, long_n, capital, stop_loss_pct, fee_pct, trade_from=0):
    """trade_from より前の日は移動平均の計算にだけ使い、売買はしません。"""
    closes = [b.close for b in bars]
    ma_s, ma_l = sma(closes, short_n), sma(closes, long_n)

    cash, shares = capital, 0.0
    trades: list[Trade] = []
    equity: list[float] = []
    pending: str | None = None  # 翌日始値で執行する注文("buy" / "sell")
    pending_reason = ""

    for i, bar in enumerate(bars):
        if i < trade_from:
            continue
        # 1) 前日に出たシグナルを今日の始値で執行
        if pending == "buy" and shares == 0:
            price = bar.open
            shares = cash * (1 - fee_pct) / price
            cash = 0.0
            trades.append(Trade(bar.day, price))
        elif pending == "sell" and shares > 0:
            price = bar.open
            cash = shares * price * (1 - fee_pct)
            shares = 0.0
            t = trades[-1]
            t.exit_day, t.exit_price, t.reason = bar.day, price, pending_reason
        pending = None

        # 2) 今日の終値でシグナルを判定(執行は翌日)
        if i > trade_from and ma_l[i - 1] is not None:
            golden = ma_s[i - 1] <= ma_l[i - 1] and ma_s[i] > ma_l[i]
            dead = ma_s[i - 1] >= ma_l[i - 1] and ma_s[i] < ma_l[i]
            if shares == 0 and golden:
                pending = "buy"
            elif shares > 0:
                entry = trades[-1].entry_price
                if bar.close <= entry * (1 - stop_loss_pct):
                    pending, pending_reason = "sell", "損切り"
                elif dead:
                    pending, pending_reason = "sell", "デッドクロス"

        equity.append(cash + shares * bar.close)

    # 最終日に持っていれば、終値で評価して閉じる
    if shares > 0:
        t = trades[-1]
        t.exit_day, t.exit_price, t.reason = bars[-1].day, bars[-1].close, "期間終了"

    return trades, equity, ma_s, ma_l


def max_drawdown(equity: list[float]) -> float:
    peak, mdd = equity[0], 0.0
    for v in equity:
        peak = max(peak, v)
        mdd = max(mdd, (peak - v) / peak)
    return mdd * 100


def cagr(start: float, end: float, d0: date, d1: date) -> float:
    years = max((d1 - d0).days / 365.25, 1e-9)
    return ((end / start) ** (1 / years) - 1) * 100


# ---------------------------------------------------------------------------
# 最適な日数を探す
# ---------------------------------------------------------------------------

SHORTS = [5, 10, 15, 20, 25, 30, 40, 50]
LONGS = [20, 30, 40, 50, 60, 75, 100, 125, 150, 200]


def evaluate(bars, s, l, a, trade_from=0):
    """年率リターン・最大下落率・MAR(年率÷最大下落率)・取引回数を返します。"""
    trades, equity, _, _ = backtest(bars, s, l, a.capital, a.stop, a.fee, trade_from)
    r = cagr(a.capital, equity[-1], bars[trade_from].day, bars[-1].day)
    dd = max_drawdown(equity)
    return {"cagr": r, "dd": dd, "mar": r / dd if dd > 0 else r, "n": len(trades)}


def buy_and_hold(bars, a, trade_from=0):
    sub = bars[trade_from:]
    eq = [a.capital * b.close / sub[0].close for b in sub]
    r = cagr(a.capital, eq[-1], sub[0].day, sub[-1].day)
    dd = max_drawdown(eq)
    return {"cagr": r, "dd": dd, "mar": r / dd if dd > 0 else r, "n": 1}


def optimize(symbol, bars, a):
    """
    データを「学習期間」と「検証期間」に分けて日数を探します。

    学習期間だけで一番良い日数を選び、その日数が検証期間(選ぶときに見ていない
    データ)でも通用するかを確かめます。学習期間の成績だけを見ると、たまたま
    過去に合っただけの日数(過学習)を選んでしまうためです。
    """
    split = int(len(bars) * a.train)
    if split <= max(LONGS) or len(bars) - split < 60:
        print(f"データが足りません({len(bars)}日分)。--years を増やしてください。")
        return
    train = bars[:split]

    results = []
    for s in SHORTS:
        for l in LONGS:
            if s >= l:
                continue
            results.append((s, l, evaluate(train, s, l, a), evaluate(bars, s, l, a, split)))
    results.sort(key=lambda r: r[2]["mar"], reverse=True)

    def row(label, tr, te):
        return (f"{label:>12} | {tr['cagr']:>6.1f}% {tr['dd']:>6.1f}% {tr['mar']:>5.2f} {tr['n']:>4}"
                f" | {te['cagr']:>6.1f}% {te['dd']:>6.1f}% {te['mar']:>5.2f} {te['n']:>4}")

    print(f"\n=== {symbol} 日数の最適化({len(results)}通りを比較)===")
    print(f"学習期間: {bars[0].day} 〜 {bars[split - 1].day}  ← この期間の成績で順位を付ける")
    print(f"検証期間: {bars[split].day} 〜 {bars[-1].day}  ← 選んだ日数が通用するか確かめる\n")
    print(f"{'短期/長期':>10} | {'---------- 学習期間 ----------':^28} | {'---------- 検証期間 ----------':^28}")
    print(f"{'':>12} | {'年率':>6} {'最大下落':>5} {'MAR':>5} {'取引':>3} | {'年率':>6} {'最大下落':>5} {'MAR':>5} {'取引':>3}")
    for s, l, tr, te in results[:10]:
        print(row(f"{s}/{l}", tr, te))
    print("-" * 74)
    default = next(r for r in results if (r[0], r[1]) == (25, 75))
    print(row("25/75(初期値)", default[2], default[3]))
    print(row("買って放置", buy_and_hold(train, a), buy_and_hold(bars, a, split)))

    # 上位10個の検証期間での成績が、全組み合わせの中でどのあたりか
    test_mars = sorted(r[3]["mar"] for r in results)
    top10_test = sorted(r[3]["mar"] for r in results[:10])
    median = lambda v: v[len(v) // 2]
    print(f"\n検証期間のMAR(中央値): 学習の上位10個 {median(top10_test):.2f} / 全組み合わせ {median(test_mars):.2f}")
    best = results[0]
    rank = sorted(results, key=lambda r: r[3]["mar"], reverse=True).index(best) + 1
    print(f"学習期間で1位の {best[0]}/{best[1]} は、検証期間では {len(results)}通り中 {rank}位でした。")
    print("\nMAR = 年率リターン ÷ 最大下落率。大きいほど、少ない下落で多く稼げたことを示します。")


# ---------------------------------------------------------------------------
# 複数銘柄でまとめて確かめる
# ---------------------------------------------------------------------------

# 業種がばらけるように選んだ日本の大型株
DEFAULT_BASKET = {
    "7203.T": "トヨタ", "6758.T": "ソニーG", "9984.T": "ソフトバンクG",
    "8306.T": "三菱UFJ", "9432.T": "NTT", "6501.T": "日立",
    "4502.T": "武田薬品", "9983.T": "ファストリ", "8058.T": "三菱商事",
    "7974.T": "任天堂",
}


def multi(symbols, a):
    """
    全組み合わせを各銘柄で試し、次の2つを比べます。
      - 個別最適: 銘柄ごとに、その銘柄の学習期間で一番良かった日数を使う
      - 共通    : 全銘柄の学習期間の成績(中央値)で一番良かった日数を、全銘柄に使う
    どちらも、日数を選ぶときに見ていない検証期間の成績で評価します。
    """
    combos = [(s, l) for s in SHORTS for l in LONGS if s < l]
    data = {}
    for sym in symbols:
        try:
            bars = fetch_yahoo(sym, a.years)
        except Exception as e:
            print(f"  {sym}: 取得できなかったので飛ばします({e})")
            continue
        split = int(len(bars) * a.train)
        if split <= max(LONGS) or len(bars) - split < 60:
            print(f"  {sym}: データが足りないので飛ばします({len(bars)}日分)")
            continue
        grid = {c: (evaluate(bars[:split], *c, a), evaluate(bars, *c, a, split)) for c in combos}
        data[sym] = {"grid": grid, "bh": buy_and_hold(bars, a, split),
                     "period": (bars[split].day, bars[-1].day)}
        print(f"  {sym} {DEFAULT_BASKET.get(sym, '')}: 完了")

    if len(data) < 2:
        print("2銘柄以上のデータが必要です。")
        return

    med = statistics.median
    summary = []
    for c in combos:
        tr = [d["grid"][c][0]["mar"] for d in data.values()]
        te = [d["grid"][c][1]["mar"] for d in data.values()]
        beat = sum(d["grid"][c][1]["mar"] > d["bh"]["mar"] for d in data.values())
        summary.append({"c": c, "train": med(tr), "test": med(te), "beat": beat})
    summary.sort(key=lambda r: r["train"], reverse=True)
    by_test = sorted(summary, key=lambda r: r["test"], reverse=True)
    common = summary[0]["c"]
    n = len(data)

    print(f"\n=== {n}銘柄で{len(combos)}通りを比較(MARは銘柄の中央値)===")
    d0, d1 = next(iter(data.values()))["period"]
    print(f"検証期間: {d0} 〜 {d1} ごろ(銘柄によって数日ずれます)\n")
    print(f"{'短期/長期':>10} | {'学習MAR':>6} | {'検証MAR':>6} | 検証で買って放置に勝った銘柄")
    for r in summary[:10]:
        s, l = r["c"]
        print(f"{f'{s}/{l}':>12} | {r['train']:>7.2f} | {r['test']:>7.2f} | {r['beat']:>2}/{n}")
    print("-" * 60)
    d = next(r for r in summary if r["c"] == (25, 75))
    print(f"{'25/75(初期値)':>10} | {d['train']:>7.2f} | {d['test']:>7.2f} | {d['beat']:>2}/{n}")
    print(f"{'買って放置':>10} | {'':>7} | {med(v['bh']['mar'] for v in data.values()):>7.2f} |")
    rank = by_test.index(summary[0]) + 1
    print(f"\n学習で1位の {common[0]}/{common[1]} は、検証では {len(combos)}通り中 {rank}位。")
    print(f"検証で1位だったのは {by_test[0]['c'][0]}/{by_test[0]['c'][1]}"
          f"(MAR {by_test[0]['test']:.2f})。これは後から分かることで、事前には選べません。")

    # 銘柄ごとの内訳
    print(f"\n--- 銘柄ごとの検証期間MAR ---")
    print(f"{'銘柄':<14}| {'個別最適':^14} | {f'共通 {common[0]}/{common[1]}':^10} | {'25/75':>6} | {'買って放置':>6}")
    own_list, common_list = [], []
    for sym, v in data.items():
        g = v["grid"]
        own = max(combos, key=lambda c: g[c][0]["mar"])
        own_list.append(g[own][1]["mar"])
        common_list.append(g[common][1]["mar"])
        name = f"{sym} {DEFAULT_BASKET.get(sym, '')}"
        print(f"{name:<14}| {f'{own[0]}/{own[1]}':>7} {g[own][1]['mar']:>6.2f} | {g[common][1]['mar']:>10.2f} |"
              f" {g[(25, 75)][1]['mar']:>6.2f} | {v['bh']['mar']:>6.2f}")
    print(f"{'中央値':<12}| {med(own_list):>14.2f} | {med(common_list):>10.2f} |"
          f" {med(g2['grid'][(25, 75)][1]['mar'] for g2 in data.values()):>6.2f} |"
          f" {med(v['bh']['mar'] for v in data.values()):>6.2f}")


# ---------------------------------------------------------------------------
# 出力
# ---------------------------------------------------------------------------

def print_report(symbol, bars, trades, equity, capital):
    bh_equity = [capital * b.close / bars[0].close for b in bars]
    wins = [t for t in trades if t.pnl_pct > 0]

    print(f"\n=== {symbol}  {bars[0].day} 〜 {bars[-1].day}({len(bars)}営業日) ===\n")
    print(f"{'':16}{'この戦略':>14}{'買って放置':>14}")
    print(f"{'最終資産':16}{equity[-1]:>14,.0f}{bh_equity[-1]:>14,.0f}")
    print(f"{'リターン':16}{(equity[-1]/capital-1)*100:>13.1f}%{(bh_equity[-1]/capital-1)*100:>13.1f}%")
    print(f"{'年率リターン':14}{cagr(capital, equity[-1], bars[0].day, bars[-1].day):>13.1f}%"
          f"{cagr(capital, bh_equity[-1], bars[0].day, bars[-1].day):>13.1f}%")
    print(f"{'最大下落率':15}{max_drawdown(equity):>13.1f}%{max_drawdown(bh_equity):>13.1f}%")
    print()
    print(f"取引回数: {len(trades)}回  勝ち: {len(wins)}回  "
          f"勝率: {len(wins)/len(trades)*100 if trades else 0:.0f}%")

    if trades:
        print("\n  買った日       買値      売った日       売値     損益   理由")
        for t in trades:
            print(f"  {t.entry_day}  {t.entry_price:>9.1f}  {t.exit_day}  {t.exit_price:>9.1f}"
                  f"  {t.pnl_pct:>+6.1f}%  {t.reason}")


def write_chart(path: Path, symbol, bars, ma_s, ma_l, trades, equity, short_n, long_n):
    """価格・移動平均・売買ポイント・資産推移をSVGで描いたHTMLを書き出します。"""
    W, H1, H2, PAD = 1000, 380, 180, 50
    n = len(bars)
    x = lambda i: PAD + i * (W - 2 * PAD) / max(n - 1, 1)

    def scaler(vals, top, height):
        lo, hi = min(vals), max(vals)
        span = (hi - lo) or 1
        return lambda v: top + height - (v - lo) / span * height, lo, hi

    closes = [b.close for b in bars]
    y1, lo1, hi1 = scaler(closes, 20, H1 - 40)
    y2, lo2, hi2 = scaler(equity, H1 + 20, H2 - 40)

    def line(vals, yf, color, width=1.5):
        pts = " ".join(f"{x(i):.1f},{yf(v):.1f}" for i, v in enumerate(vals) if v is not None)
        return f'<polyline fill="none" stroke="{color}" stroke-width="{width}" points="{pts}"/>'

    idx = {b.day: i for i, b in enumerate(bars)}
    marks = []
    for t in trades:
        i = idx[t.entry_day]
        marks.append(f'<path d="M{x(i):.1f},{y1(t.entry_price)+4:.1f} l-6,12 h12 z" fill="var(--buy)"/>')
        j = idx[t.exit_day]
        marks.append(f'<path d="M{x(j):.1f},{y1(t.exit_price)-4:.1f} l-6,-12 h12 z" fill="var(--sell)"/>')

    svg = f"""<svg viewBox="0 0 {W} {H1 + H2}" role="img" aria-label="価格と資産の推移">
  <text x="{PAD}" y="14" class="lbl">株価 {lo1:,.0f}〜{hi1:,.0f}</text>
  {line(closes, y1, "var(--price)", 1)}
  {line(ma_s, y1, "var(--short)")}
  {line(ma_l, y1, "var(--long)")}
  {''.join(marks)}
  <text x="{PAD}" y="{H1 + 14}" class="lbl">資産 {lo2:,.0f}〜{hi2:,.0f}</text>
  {line(equity, y2, "var(--eq)", 2)}
  <text x="{PAD}" y="{H1 + H2 - 4}" class="lbl">{bars[0].day}</text>
  <text x="{W - PAD}" y="{H1 + H2 - 4}" class="lbl" text-anchor="end">{bars[-1].day}</text>
</svg>"""

    html = f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{symbol} トレンドフォロー</title>
<style>
:root {{ --bg:#fff; --fg:#222; --muted:#777; --price:#bbb; --short:#e8871e; --long:#2b6cb0;
        --eq:#2f855a; --buy:#2f855a; --sell:#c53030; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#16181c; --fg:#eee; --muted:#999;
        --price:#555; --short:#f6ad55; --long:#63b3ed; --eq:#68d391; --buy:#68d391; --sell:#fc8181; }} }}
body {{ background:var(--bg); color:var(--fg); font-family:system-ui,sans-serif; margin:16px; }}
svg {{ width:100%; height:auto; max-width:1000px; }}
.lbl {{ fill:var(--muted); font-size:12px; }}
.key span {{ margin-right:16px; font-size:14px; }}
</style></head><body>
<h2>{symbol}:移動平均クロス({short_n}日 / {long_n}日)</h2>
<div class="key">
  <span style="color:var(--short)">━ {short_n}日線</span>
  <span style="color:var(--long)">━ {long_n}日線</span>
  <span style="color:var(--buy)">▲ 買い</span>
  <span style="color:var(--sell)">▼ 売り</span>
  <span style="color:var(--eq)">━ 資産</span>
</div>
{svg}
</body></html>"""
    path.write_text(html, encoding="utf-8")


# ---------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description="移動平均クロスのトレンドフォロー・バックテスト")
    p.add_argument("symbols", nargs="*", help="銘柄コード(例: 7203.T, AAPL)。--multi では複数指定できます")
    p.add_argument("--short", type=int, default=25, help="短期移動平均の日数")
    p.add_argument("--long", type=int, default=75, help="長期移動平均の日数")
    p.add_argument("--years", type=int, default=5, help="取得する年数")
    p.add_argument("--capital", type=float, default=1_000_000, help="初期資金")
    p.add_argument("--stop", type=float, default=0.10, help="損切りライン(0.10 = 10%%)")
    p.add_argument("--fee", type=float, default=0.001, help="片道の手数料+スリッページ(0.001 = 0.1%%)")
    p.add_argument("--csv", help="価格データのCSVファイル")
    p.add_argument("--demo", action="store_true", help="ランダムな価格データで試す")
    p.add_argument("--chart", default="chart.html", help="チャートの出力先")
    p.add_argument("--optimize", action="store_true", help="最適な日数の組み合わせを探す")
    p.add_argument("--train", type=float, default=0.7, help="最適化で学習に使う割合(0.7 = 前半70%%)")
    p.add_argument("--multi", action="store_true", help="複数銘柄で日数の組み合わせを比べる")
    a = p.parse_args()

    if a.multi:
        multi(a.symbols or list(DEFAULT_BASKET), a)
        return
    if len(a.symbols) > 1:
        p.error("複数の銘柄を指定するときは --multi を付けてください")
    a.symbol = a.symbols[0] if a.symbols else "7203.T"

    if a.short >= a.long:
        p.error("--short は --long より小さくしてください")

    if a.demo:
        symbol, bars = "DEMO", demo_data()
    elif a.csv:
        symbol, bars = a.symbol, load_csv(a.csv)
    else:
        symbol = a.symbol
        try:
            bars = fetch_yahoo(symbol, a.years)
        except Exception as e:
            print(f"データを取得できませんでした({e})。--demo で試すか --csv を指定してください。")
            return

    if a.optimize:
        optimize(symbol, bars, a)
        return

    if len(bars) <= a.long:
        print(f"データが足りません({len(bars)}日分)。長期移動平均 {a.long}日より多く必要です。")
        return

    trades, equity, ma_s, ma_l = backtest(bars, a.short, a.long, a.capital, a.stop, a.fee)
    print_report(symbol, bars, trades, equity, a.capital)

    out = Path(a.chart).resolve()
    write_chart(out, symbol, bars, ma_s, ma_l, trades, equity, a.short, a.long)
    print(f"\nチャート: {out}")


if __name__ == "__main__":
    main()
