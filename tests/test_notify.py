import json
from pathlib import Path

import httpx
import pytest

from bibwatch import notify as notify_mod
from bibwatch.init_data import init_data_root
from bibwatch.models import Abstract, Author, Journal, Paper
from bibwatch.notify import (
    batch_embeds,
    build_embed,
    Candidate,
    discord_poster,
    load_notified,
    MessageTooLarge,
    notify_discord,
)
from bibwatch.store import save_paper


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(notify_mod.time, "sleep", lambda _s: None)


def _paper(pid: str, *, ja: str | None = None) -> Paper:
    return Paper(
        id=pid,
        title=f"Paper {pid}",
        authors=[Author(name=n) for n in ("A", "B", "C", "D")],
        journal=Journal(name="Gut", published="2026-08-01"),
        abstract=Abstract(original="We studied serrated lesions.", ja=ja, translated=bool(ja)),
        ids={"pmid": pid.split(":")[-1]},
    )


def _root(tmp_path: Path) -> Path:
    init_data_root(tmp_path, feed_token="test-token-uuid-12345678")
    (tmp_path / "feeds.yaml").write_text(
        "feeds:\n  - id: all\n    filename: all.xml\n    title: All\n    journals: false\n",
        encoding="utf-8",
    )
    return tmp_path


def test_first_run_records_baseline_without_posting(tmp_path):
    root = _root(tmp_path)
    save_paper(root, _paper("pmid:1"))
    posts = []
    result = notify_discord(root, poster=posts.append)
    assert posts == []
    assert result.baseline == 1
    assert load_notified(root) == {"pmid:1"}


def test_posts_only_new_papers_once(tmp_path):
    root = _root(tmp_path)
    save_paper(root, _paper("pmid:1"))
    notify_discord(root, poster=lambda _p: None)  # baseline
    save_paper(root, _paper("pmid:2", ja="日本語の要旨"))
    posts = []
    result = notify_discord(root, poster=posts.append, today="2026-12-10")
    assert result.sent == 1
    assert "新着 1 件" in posts[0]["content"]
    embed = posts[1]["embeds"][0]
    assert embed["title"] == "Paper pmid:2"
    assert "日本語の要旨" in embed["description"]
    assert "A, B, C ほか" in embed["description"]
    assert embed["url"] == "https://pubmed.ncbi.nlm.nih.gov/2/"
    assert embed["footer"]["text"] == "All"

    again = []
    assert notify_discord(root, poster=again.append).message == "no new papers"
    assert again == []


def test_overflow_is_skipped_and_recorded(tmp_path):
    root = _root(tmp_path)
    notify_discord(root, poster=lambda _p: None)
    for i in range(5):
        save_paper(root, _paper(f"pmid:{i}"))
    posts = []
    result = notify_discord(root, poster=posts.append, max_papers=2)
    assert (result.sent, result.skipped) == (2, 3)
    assert "残り 3 件" in posts[0]["content"]
    assert len(load_notified(root)) == 5


def test_no_webhook_keeps_papers_pending(tmp_path, monkeypatch):
    monkeypatch.delenv("BIBWATCH_DISCORD_WEBHOOK", raising=False)
    root = _root(tmp_path)
    notify_discord(root, poster=lambda _p: None)
    save_paper(root, _paper("pmid:9"))
    result = notify_discord(root)
    assert result.pending == 1
    assert "pmid:9" not in load_notified(root)


def test_batches_respect_discord_limits():
    big = Candidate(paper=_paper("pmid:1", ja="あ" * 5000))
    embeds = [(str(i), build_embed(big)) for i in range(12)]
    batches = batch_embeds(embeds)
    assert all(len(b) <= 10 for b in batches)
    assert all(sum(len(e["description"]) for _, e in b) <= 5500 for b in batches)
    assert sum(len(b) for b in batches) == 12
    assert len(build_embed(big)["description"]) < 1700


def test_batches_cap_utf8_bytes():
    # Four Japanese abstracts of this size (about 10.7 KB together) got HTTP 413.
    embeds = [(str(i), build_embed(Candidate(paper=_paper(f"pmid:{i}", ja="あ" * 850)))) for i in range(4)]
    batches = batch_embeds(embeds)
    assert len(batches) == 2
    for b in batches:
        body = json.dumps({"embeds": [e for _, e in b]}, ensure_ascii=False).encode("utf-8")
        assert len(body) <= 8200


def test_too_large_message_is_split_and_each_paper_sent_once(tmp_path):
    root = _root(tmp_path)
    notify_discord(root, poster=lambda _p: None)
    for i in range(5):
        save_paper(root, _paper(f"pmid:{i}"))
    headers, sent = [], []

    def poster(payload):
        if "content" in payload:
            headers.append(payload)
            return
        if len(payload["embeds"]) > 2:
            raise MessageTooLarge("HTTP 413")
        sent.extend(e["title"] for e in payload["embeds"])

    assert notify_discord(root, poster=poster).sent == 5
    assert len(headers) == 1
    assert sorted(sent) == [f"Paper pmid:{i}" for i in range(5)]
    assert len(load_notified(root)) == 5


def test_single_too_large_paper_stays_pending(tmp_path):
    root = _root(tmp_path)
    notify_discord(root, poster=lambda _p: None)
    save_paper(root, _paper("pmid:1"))

    def poster(payload):
        if "embeds" in payload:
            raise MessageTooLarge("HTTP 413")

    with pytest.raises(MessageTooLarge):
        notify_discord(root, poster=poster)
    assert load_notified(root) == set()


def test_poster_raises_too_large_on_413():
    client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(413, json={"code": 40005})))
    with pytest.raises(MessageTooLarge) as exc:
        discord_poster("https://discord.invalid/hook", client=client)({"content": "x"})
    assert "discord.invalid" not in str(exc.value)


def test_poster_retries_on_429():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, json={"retry_after": 0.01})
        return httpx.Response(204)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    discord_poster("https://discord.invalid/hook", client=client)({"content": "x"})
    assert len(calls) == 2
