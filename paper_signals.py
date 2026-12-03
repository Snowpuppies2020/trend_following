"""
模擬取引用: 「短期反発(条件なし)+ETF+②現金」の毎日の注文案を作るプログラム

検証(plan1.py の「短期反発(条件なし) ②まで」)と同じルールです。
  - 買い: 5日間で5%以上下げた銘柄を、下げの大きい順に、空いている枠(最大5銘柄)の分だけ買う
          1銘柄あたりの金額は、資産合計の1/5(100株単位に切り捨て)
  - 売り: 終値が5日線を上回った、または買ってから10営業日たった銘柄を売る
          改善案2: 終値が買値から8%以上下がった銘柄も売る(損切り)
  - 改善案2: 保有を続ける銘柄・同じ日に買う銘柄と、直近60日の値動きの相関が0.6を超える候補は買わない
          (同じ業種・テーマの銘柄にまとめて賭けないため)
  - 改善案1: 売りの代金が入る前の買付余力で買いを減らした分は「売り約定後の追加買い」として出す
          (翌朝の約定確認で、売りが約定したのを確かめてから成行で買い足す)
  - 使っていない資金は TOPIX ETF(1305)で持つ。ただし日経平均が200日線より下なら、ETFは売って現金にする
  - 判定はその日の終値で行い、注文は翌営業日の寄付きに成行で出す

使い方:
  py paper_signals.py plan --cash 20000000 --power 20000000
                                                  # 注文案を作る(cash は現金残高、power は買付余力)
  py paper_signals.py record 7203.T buy 100 3500  # 約定した内容を記録する(日付は --date で指定、省略時は今日)
  py paper_signals.py plan                        # 現金・買付余力を paper_account.json から読む
  py paper_signals.py status                      # 記録している保有銘柄を表示する

保有銘柄と買った日は paper_state.json に記録します(10営業日ルールの判定に使うため)。
注意: 学習・検証用のプログラムです。このプログラム自体は注文を出しません。
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import date
from pathlib import Path

import plan1
import strategies as st
import trend_follow as tf

HERE = Path(__file__).parent
STATE = HERE / "paper_state.json"
ORDERS_DIR = HERE / "paper_orders"
ACCOUNT = HERE / "paper_account.json"  # 模擬口座の現金・買付余力(約定確認のたびに更新する)
SLOTS = 5
MAX_HOLD = 10
LOT = 100        # 日本株の売買単位
ETF_LOT = 1      # 1305 の売買単位(模擬口座で最初の注文のときに確認する)
CASH_BUFFER = 0.03  # 寄付きの価格が前日終値より高くなる場合に備えて、現金を3%残す
RESERVE = 1.2       # 模擬口座が成行の買い注文に確保する資金(前日終値の倍率)
STOP = 0.08         # 改善案2: 買値から終値でこれだけ下げたら売る
CORR_MAX = 0.6      # 改善案2: 保有銘柄との相関がこれを超える候補は買わない
CORR_DAYS = 60      # 相関を測る日数
SELL_HAIRCUT = 0.9  # 改善案1: 売り代金の見込み(前日終値の9割で計算し、寄付きの下落に備える)


def corr(a: list[float], b: list[float], i: int, n: int = CORR_DAYS) -> float:
    """終値の列 a, b の、i 日目までの n 日間の日々の騰落率の相関。"""
    if i < n:
        return 0.0
    x = [a[j] / a[j - 1] - 1 for j in range(i - n + 1, i + 1)]
    y = [b[j] / b[j - 1] - 1 for j in range(i - n + 1, i + 1)]
    mx, my = sum(x) / n, sum(y) / n
    sxy = sum((p - mx) * (q - my) for p, q in zip(x, y))
    sx = sum((p - mx) ** 2 for p in x) ** 0.5
    sy = sum((q - my) ** 2 for q in y) ** 0.5
    return sxy / (sx * sy) if sx > 0 and sy > 0 else 0.0


def check_missed(state, account):
    """
    改善案1: 注文案が作られない日・出されない日に気づけるよう、前回の注文案と記録を突き合わせる。
    見つかった注意点の文のリストを返す。
    """
    notes = []
    files = sorted(ORDERS_DIR.glob("orders_*.json"))
    if not files:
        return notes
    prev = json.loads(files[-1].read_text(encoding="utf-8"))
    sd = prev.get("signal_date", "")
    traded = [x for x in state.get("log", []) if x["date"] > sd]
    if prev.get("orders") and not traded:
        notes.append(f"前回の注文案({sd}判定、{len(prev['orders'])}件)の約定が記録されていません。"
                     "注文が出ていないか、約定確認が動いていない可能性があります")
    if account and account.get("as_of", "") <= sd and prev.get("orders"):
        notes.append(f"口座の値が{account.get('as_of', '日付不明')}のままです。約定確認で更新されていない可能性があります")
    return notes


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"positions": {}, "etf_shares": 0, "log": []}


def save_state(s):
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")


def plan(cash: float, power: float | None = None, account: dict | None = None):
    state = load_state()
    warnings = check_missed(state, account)
    names, bars, etf, skipped = plan1.load(plan1.read_universe(), 20, refresh=True)
    days = [b.day for b in etf]
    today = days[-1]
    i = len(days) - 1
    idx = {s: k for k, s in enumerate(names)}
    C = [[b.close for b in bb] for bb in bars]

    # 市場全体の判定(日経平均と200日線)
    n225 = st.get_bars("^N225", 20, refresh=True)
    nc = [b.close for b in n225]
    m200 = tf.sma(nc, 200)
    down = nc[-1] < m200[-1]

    # 現在の資産(前日終値で評価)
    held = state["positions"]
    stock_value = 0.0
    for code, p in held.items():
        if code in idx:
            stock_value += p["shares"] * C[idx[code]][i]
    etf_price = etf[-1].close
    etf_value = state["etf_shares"] * etf_price
    total = cash + stock_value + etf_value

    # 売り
    sells = []
    for code, p in held.items():
        if code not in idx:
            sells.append((code, p["shares"], "データが取れないため手仕舞い"))
            continue
        k = idx[code]
        sma5 = sum(C[k][i - 4:i + 1]) / 5
        entry_i = next((j for j, d in enumerate(days) if d >= date.fromisoformat(p["entry_date"])), i)
        held_days = i - entry_i
        loss = C[k][i] / p["price"] - 1
        if loss <= -STOP:
            sells.append((code, p["shares"], f"損切り: 買値{p['price']:,.1f}から{loss * 100:+.1f}%"))
        elif C[k][i] > sma5:
            sells.append((code, p["shares"], f"終値{C[k][i]:,.1f} > 5日線{sma5:,.1f}"))
        elif held_days >= MAX_HOLD:
            sells.append((code, p["shares"], f"保有{held_days}営業日"))

    # 買い
    free = SLOTS - (len(held) - len(sells))
    cands = []
    for code, k in idx.items():
        if code in held or i < 5:
            continue
        r5 = C[k][i] / C[k][i - 5] - 1
        if r5 <= -0.05:
            cands.append((r5, code))
    cands.sort()
    budget = total / SLOTS
    # 模擬口座では、成行の買い注文に前日終値の約1.2倍の資金が確保される。
    # 買付余力(--power)が分かっているときは、その範囲に収まるように株数を減らす
    room = power if power is not None else float("inf")
    # 改善案1: 売りの代金は、売りが約定したあと(翌朝)に使える。その分は追加買いに回す
    sold_codes = {s[0] for s in sells}
    later_room = sum(q * C[idx[c]][i] * SELL_HAIRCUT for c, q, _ in sells if c in idx)
    keep = [c for c in held if c not in sold_codes and c in idx]
    buys, passed, reduced, adds, skipped_corr = [], [], [], [], []
    for r5, code in cands:
        if len(buys) >= free:
            break
        px = C[idx[code]][i]
        # 改善案2: 保有を続ける銘柄・同じ日に買う銘柄と値動きが似ている候補は買わない
        hit = [(c, corr(C[idx[code]], C[idx[c]], i)) for c in keep + [b[0] for b in buys]]
        hit = [(c, r) for c, r in hit if r > CORR_MAX]
        if hit:
            c, r = max(hit, key=lambda x: x[1])
            skipped_corr.append(f"{code}({c}との相関{r:.2f})")
            continue
        qty = math.floor(budget / (px * LOT)) * LOT
        if qty == 0:
            passed.append(f"{code}(100株で{px * LOT:,.0f}円となり、1銘柄の予算{budget:,.0f}円を超える)")
            continue
        fit = max(math.floor(room / (px * RESERVE * LOT)) * LOT, 0)
        add = 0
        if fit < qty:
            # 足りない分は、売りの代金で翌朝に買い足す
            add = min(qty - fit, max(math.floor(later_room / (px * LOT)) * LOT, 0))
            later_room -= add * px
            if add:
                adds.append((code, add, px))
            if fit + add < qty:
                reduced.append(f"{code} {qty:,}→{fit + add:,}株")
            qty = fit
        if qty + add == 0:
            passed.append(f"{code}(買付余力が足りない)")
            continue
        room -= qty * px * RESERVE
        buys.append((code, qty, px, r5))

    # ETF
    sell_value = sum(s[1] * C[idx[s[0]]][i] for s in sells if s[0] in idx)
    buy_value = sum(q * px for _, q, px, _ in buys) + sum(q * px for _, q, px in adds)
    cash_after = cash + sell_value - buy_value
    if down:
        etf_target = 0
    else:
        etf_target = math.floor((cash_after + etf_value - total * CASH_BUFFER) / (etf_price * ETF_LOT)) * ETF_LOT
        etf_target = max(etf_target, 0)
    etf_diff = etf_target - state["etf_shares"]

    # 出力
    print(f"判定日: {today}(この日の終値で判定)→ 次の営業日の寄付きに成行で注文\n")
    print(f"資産合計(前日終値で評価): {total:,.0f}円  現金 {cash:,.0f}  株 {stock_value:,.0f}  ETF {etf_value:,.0f}")
    print(f"日経平均 {nc[-1]:,.0f} / 200日線 {m200[-1]:,.0f} → "
          f"{'下落中: ETFは持たない' if down else '下落中ではない: 使っていない資金はETFで持つ'}\n")
    print("【売り】" + ("なし" if not sells else ""))
    for code, q, why in sells:
        print(f"  {code}  {q:,}株  ({why})")
    print("【買い】" + ("なし" if not buys else ""))
    for code, q, px, r5 in buys:
        if q:
            print(f"  {code}  {q:,}株  (5日で{r5 * 100:+.1f}%、前日終値{px:,.1f}円 → 約{q * px:,.0f}円)")
    if adds:
        print("【売り約定後の追加買い】(翌朝、売りの約定を確かめてから成行で買い足す)")
        for code, q, px in adds:
            print(f"  {code}  {q:,}株  (前日終値{px:,.1f}円 → 約{q * px:,.0f}円)")
    if skipped_corr:
        print("  相関が高いので見送り: " + ", ".join(skipped_corr))
    if passed:
        print("  見送り: " + ", ".join(passed))
    if reduced:
        print("  買付余力に合わせて減らした: " + ", ".join(reduced))
    print(f"【ETF 1305】{'買い(翌朝、売りと追加買いの約定後)' if etf_diff > 0 else '売り' if etf_diff < 0 else '変更なし'}"
          + (f" {abs(etf_diff):,}口 (前日終値{etf_price:,.1f}円 → 約{abs(etf_diff) * etf_price:,.0f}円)" if etf_diff else ""))
    print(f"\n空き枠 {free}  候補 {len(cands)}銘柄  1銘柄の予算 {budget:,.0f}円")
    for w in warnings:
        print(f"【注意】{w}")

    ORDERS_DIR.mkdir(exist_ok=True)
    orders = ([{"symbol": c, "side": "sell", "qty": q, "reason": w} for c, q, w in sells]
              + ([{"symbol": "1305.T", "side": "sell", "qty": -etf_diff}] if etf_diff < 0 else [])
              + [{"symbol": c, "side": "buy", "qty": q} for c, q, _, _ in buys if q])
    # ETFの買いは、売りの代金と追加買いのあとに残った資金で行うので、翌朝の追加買いに回す
    after = ([{"symbol": c, "side": "buy", "qty": q} for c, q, _ in adds]
             + ([{"symbol": "1305.T", "side": "buy", "qty": etf_diff}] if etf_diff > 0 else []))
    out = ORDERS_DIR / f"orders_{today}.json"
    out.write_text(json.dumps({"signal_date": str(today), "market_down": down, "total": total,
                               "orders": orders,
                               "after_sells": after,
                               "warnings": warnings}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"注文案: {out}")


def record(code, side, qty, price, day):
    s = load_state()
    qty = int(qty)
    if code == "1305.T":
        s["etf_shares"] += qty if side == "buy" else -qty
    elif side == "buy":
        p = s["positions"].get(code)
        if p:  # 売り約定後の追加買い: 株数を足し、買値は平均、買った日は最初の日のまま
            total = p["shares"] + qty
            p["price"] = round((p["price"] * p["shares"] + price * qty) / total, 2)
            p["shares"] = total
        else:
            s["positions"][code] = {"shares": qty, "entry_date": day, "price": price}
    else:
        p = s["positions"].pop(code, None)
        if p:
            pnl = (price / p["price"] - 1) * 100
            print(f"{code}: 買値{p['price']:,.1f} → 売値{price:,.1f} ({pnl:+.2f}%)")
    s["log"].append({"date": day, "symbol": code, "side": side, "qty": qty, "price": price})
    save_state(s)
    print(f"記録しました: {day} {code} {side} {qty} @ {price}")


def status():
    s = load_state()
    print(f"ETF 1305: {s['etf_shares']:,}口")
    for code, p in s["positions"].items():
        print(f"  {code}  {p['shares']:,}株  買った日 {p['entry_date']}  買値 {p['price']:,.1f}")
    if not s["positions"]:
        print("  保有している株はありません")


def main():
    p = argparse.ArgumentParser(description="模擬取引の注文案づくり")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("plan")
    a.add_argument("--cash", type=float, help="模擬口座の現金残高(省略時は paper_account.json)")
    a.add_argument("--power", type=float, help="模擬口座の買付余力(売り注文の約定後の値)")
    r = sub.add_parser("record")
    r.add_argument("symbol")
    r.add_argument("side", choices=("buy", "sell"))
    r.add_argument("qty")
    r.add_argument("price", type=float)
    r.add_argument("--date", default=str(date.today()))
    sub.add_parser("status")
    a = p.parse_args()
    if a.cmd == "plan":
        cash, power, acc = a.cash, a.power, None
        if ACCOUNT.exists():
            acc = json.loads(ACCOUNT.read_text(encoding="utf-8"))
        if cash is None:  # GitHub Actions では、約定確認で保存した口座の値を使う
            cash, power = acc["cash"], acc.get("power")
            print(f"口座の値({acc.get('as_of', '日付不明')}時点): 現金 {cash:,.0f}円  買付余力 {power or 0:,.0f}円")
        plan(cash, power, acc)
    elif a.cmd == "record":
        record(a.symbol, a.side, a.qty, a.price, a.date)
    else:
        status()


if __name__ == "__main__":
    main()
