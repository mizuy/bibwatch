## Automation: 新規文献 ingest

定期実行は Claude の定期実行（親 repo の `AUTOMATION.md`）。

1. `export BIBWATCH_FEED="${BIBWATCH_FEED:-$PWD/../bibwatch-feed}"`
2. `uv run bibwatch run --site-base https://<user>.github.io/bibwatch-feed`（`feeds.yaml` の各 XML。未定義時は `all.xml` + `priority.xml`）
3. 新規要旨をエージェントが日本語訳し、`bibwatch translate apply` → `bibwatch publish` → `bibwatch notify`（Discord）
4. data 側に変更があれば commit & push **main**（`docs/`, `state/`）
5. `bibwatch-feed` の `docs/feeds/` が変わっていれば commit & push **main**
6. commit message: `feed: YYYY-MM-DD (N new)` — watch 名を書かない
7. 変更なしなら commit しない

環境変数: `BIBWATCH_DISCORD_WEBHOOK`（任意・秘密）, `NCBI_API_KEY`（任意）。feed token は `bibwatch-feed/docs/feeds/` から自動で読む
