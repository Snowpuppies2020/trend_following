# 模擬取引(短期反発(条件なし)+ETF+②現金)

実際のお金での注文は出しません。注文はユーザーの承認後に模擬口座で出します。

## 役割分担
| 時刻(平日) | どこで | やること |
|---|---|---|
| 18:04 | GitHub Actions(paper-plan) | Yahoo Financeから株価を取り、`paper_signals.py plan` で注文案を作って `paper_orders/` にコミット |
| 18:04のあと | Claude | 注文案をユーザーに見せ、承認されたら模擬口座に注文 |
| 9:33 | Claude | 約定を確認し、`paper_signals.py record`・`paper_account.json`・`paper_log.md` を更新してコミット、Notion「取引記録」に記録 |

## ファイル
- `paper_state.json` 保有銘柄と買った日
- `paper_account.json` 模擬口座の現金・買付余力(約定確認のたびに更新)
- `paper_log.md` 総資産の推移
- `paper_orders/` 毎日の注文案(.json と .txt)。.json の `orders` は前日夕方に出す注文、`after_sells` は翌朝の約定確認で売りの約定を確かめてから成行で出す追加買い(ETFの買いを含む)、`warnings` は注文案が出ていない・記録が更新されていないなどの注意

## はじめの設定(ユーザーが行う)
1. GitHubで非公開(Private)の空リポジトリを作る
2. このフォルダの中身をすべてアップロードする(`.github` フォルダも含む)
3. Settings → Actions → General → Workflow permissions を「Read and write permissions」にする
4. Actions タブ → paper-plan → Run workflow で1回手動実行して、注文案が出るか確認する

APIキーは不要です(株価はYahoo Financeの公開データ)。キーのファイルはアップロードしないでください。
