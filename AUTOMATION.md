# Daily feed: Claude scheduled task

要旨の日本語訳はエージェントが行う（DeepL は使わない）。GitHub Actions だけでは訳できないので、定期更新は **Claude（claude.ai）の bibwatch プロジェクトの定期実行** で回す。以前の Cursor Automation は使わない。

## 設定

| 項目 | 値 |
|------|----|
| 実行時刻 | 毎日 06:43（日本時間） |
| 実行場所 | claude.ai の bibwatch プロジェクト。毎回新しいスレッドで動く |
| リポジトリ | プロジェクトに付いている `mizuy/bibwatch`・`mizuy/bibwatch-data`・`mizuy/bibwatch-feed` |
| クラウド環境 | `bibwatch`（Project settings → Cloud environment で選ぶ）。PubMed・arXiv・OpenAlex・Discord だけ通す |
| プロンプト | 下のブロック。定期実行に保存済み。変えるときはプロジェクトのチャットで頼む |

## 環境変数（`bibwatch` 環境）

| 名前 | 必須 | 内容 |
|------|------|------|
| `BIBWATCH_DISCORD_WEBHOOK` | 任意 | 新着を Discord に投稿する Webhook URL。未設定なら投稿しない（未送信分は次回に回る） |
| `NCBI_API_KEY` | 任意 | PubMed レート制限緩和 |
| `BIBWATCH_FEED_TOKEN` | 不要 | 公開 `bibwatch-feed/docs/feeds/` のフォルダ名から自動で読む。購読 URL はすでに公開なので秘密ではない |

`DEEPL_API_KEY` は不要。

CLI は `uv run --project ../bibwatch bibwatch …` で bibwatch の main をそのまま使う（`bibwatch-data/uv.lock` の固定 commit に縛られない）。

## 保存済みプロンプト

```
Daily bibwatch run (new papers → Japanese abstracts → RSS → Discord). mizuy asked for this run and allows pushing directly to main of mizuy/bibwatch-data and mizuy/bibwatch-feed.

Repos: mizuy/bibwatch (CLI), mizuy/bibwatch-data (private watches + state), mizuy/bibwatch-feed (public RSS on GitHub Pages). Use their main branches as sibling checkouts; clone any that is missing. Read bibwatch/skills/bibwatch-run/SKILL.md first and follow it. Do not change watches, feeds.yaml, journals or CLI code.

Steps (run bibwatch from the bibwatch checkout so the latest main is used):
1. cd bibwatch-data; export BIBWATCH_DATA=$PWD BIBWATCH_FEED=$PWD/../bibwatch-feed. BW="uv run --project ../bibwatch bibwatch". The feed token is read from bibwatch-feed/docs/feeds/ automatically; never create a new one.
2. $BW doctor, then $BW run --site-base https://mizuy.github.io/bibwatch-feed
3. $BW translate list --json. Translate each missing abstract into Japanese yourself (medical tone). Never translate titles. Never use DeepL or any translation API. Write /tmp/translations.yaml (translations: - id: … ja: |) and run $BW translate apply /tmp/translations.yaml, then $BW publish --site-base https://mizuy.github.io/bibwatch-feed
4. $BW notify  (posts unsent papers to Discord via BIBWATCH_DISCORD_WEBHOOK and records them in state/notified.jsonl). Never print, log or commit the webhook URL. If the variable is missing, the command posts nothing; say so in the summary.
4b. Backlog pick (one important paper from the past year the user has not seen): $BW backlog next. If it prints JSON with needs_translation true, translate its abstract into Japanese yourself (same rules), write it to /tmp/backlog_ja.txt and run $BW backlog translate <id> --ja-file /tmp/backlog_ja.txt. Then $BW backlog post. If the backlog command does not exist yet, skip this step and say so.
5. If nothing changed in bibwatch-data (docs/, state/) or bibwatch-feed (docs/feeds/), stop. No empty commits.
6. Otherwise commit and push directly to origin main in each changed repo:
   bibwatch-data: git add docs state && git commit -m "feed: YYYY-MM-DD (N new)" && git push origin HEAD:main
   bibwatch-feed: git add docs && git commit -m "feed: YYYY-MM-DD (N new)" && git push origin HEAD:main
   Do not put watch or theme names in commit messages. If a push to main is refused, push a claude/ branch, open a PR with the same title, and say so.
7. If a network request is refused by the proxy, name the host in the summary.
8. Summary (short, Japanese): new papers, abstracts translated, papers posted to Discord, the backlog pick title, whether main was updated.
```

## Discord 通知

`bibwatch notify` は、どの feed にも載っていてまだ送っていない論文を Discord に投稿する。

- 1 回の実行で見出し 1 件 + 論文ごとのカード（タイトル・雑誌・著者・日本語要旨・PubMed / DOI リンク・載っている feed 名）。優先誌は ⭐ 付きで先頭
- 送った論文は `bibwatch-data/state/notified.jsonl` に記録し、二度送らない。翌朝の `git add docs state` でそのまま commit される
- 1 回 30 件まで（`--max`）。超えた分は送らずに記録だけして、RSS を見るよう案内する
- `notified.jsonl` が無い初回は、今ある論文を記録するだけで何も送らない
- `BIBWATCH_DISCORD_WEBHOOK` が無いときは何もしない。未送信分は設定後の次回にまとめて送る
- `--dry-run` で件数だけ確認できる

Webhook の作り方: Discord のサーバーでチャンネルの「設定 → 連携サービス → ウェブフック → 新しいウェブフック」→「ウェブフック URL をコピー」。その URL を Claude の `bibwatch` 環境の環境変数 `BIBWATCH_DISCORD_WEBHOOK` に入れる。repo・PR・ログには書かない。

## 過去1年のおすすめ（`bibwatch backlog`）

毎朝、新着とは別に「過去1年の未チェック論文のうち重要そうなもの」を 1 本 Discord に送る。

- 候補: `feeds.yaml` に出てくる watch の PubMed 検索を過去 365 日（出版日）で引き直したもの。日々の新着取得（retmax 付き）より広い。著者 watch（`w-authors`）は除く
- 除外: 新着として Discord に送った論文（`notified.jsonl` の `sent`）、ここで紹介済み・スキップ済みの論文、Letter・Comment・Editorial・Erratum など。Major GI だけに当たる論文は、タイトルに消化管の語がないもの（肥満薬や白血病の試験など）を除く
- 重要度: 雑誌 IF（`journals.yaml`・`journals/major.yaml`）、論文種別（RCT・ガイドライン・メタ解析など）、OpenAlex の被引用数、テーマ watch に当たるか。理由は Discord カードの下に出る
- 記録: `state/backlog.jsonl`（picked → sent / skipped）と `state/backlog/<id>.yaml`（論文と訳）。同じ論文は二度出ない
- Webhook が無い日は送らずに pending のまま残し、翌日それを送る
- 読んだことのある論文を外す: `bibwatch backlog skip <PMID>…`
- 候補の上位を見る: `bibwatch backlog list --pool`。履歴: `bibwatch backlog list`
- 設定（任意）: `bibwatch-data/backlog.yaml` に `days`・`watches`・`exclude_watches`

## 動作確認

- 成功: `bibwatch-data` と `bibwatch-feed` の `main` に `feed: YYYY-MM-DD (N new)` が載り、Discord に新着が届く
- 新規ゼロかつ未訳なし: commit なしで終了してよい
- Pages: `https://mizuy.github.io/bibwatch-feed/feeds/<token>/all.xml` ほか `feeds.yaml` の各 XML。ブラウザ用は `https://mizuy.github.io/bibwatch-feed/feeds/<token>/`（index.html）
