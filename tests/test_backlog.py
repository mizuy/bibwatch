from datetime import date
from pathlib import Path

import httpx
import pytest

from bibwatch import backlog as bl
from bibwatch.init_data import init_data_root
from bibwatch.models import Paper
from bibwatch.notify import mark_notified, notified_path
from bibwatch.store import save_paper

ARTICLE = """<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article>
<Journal><Title>Gut</Title><ISOAbbreviation>Gut</ISOAbbreviation><JournalIssue><PubDate><Year>2026</Year><Month>Mar</Month></PubDate></JournalIssue></Journal>
<ArticleTitle>Paper {pmid}</ArticleTitle><Abstract><AbstractText>Serrated lesions.</AbstractText></Abstract>
</Article></MedlineCitation><PubmedData><ArticleIdList><ArticleId IdType="doi">10.1/x{pmid}</ArticleId></ArticleIdList></PubmedData></PubmedArticle></PubmedArticleSet>"""

SUMMARIES = {
    "1": {"title": "Serrated lesion RCT", "fulljournalname": "Gut", "pubtype": ["Randomized Controlled Trial"]},
    "2": {"title": "Serrated lesion cohort", "fulljournalname": "Some Journal", "pubtype": ["Journal Article"]},
    "3": {"title": "A letter", "fulljournalname": "Gut", "pubtype": ["Letter"]},
    "4": {"title": "Obesity drug trial", "fulljournalname": "Gut", "pubtype": ["Randomized Controlled Trial"]},
    "5": {"title": "Already sent", "fulljournalname": "Gut", "pubtype": ["Randomized Controlled Trial"]},
}


def _root(tmp_path: Path) -> Path:
    init_data_root(tmp_path, feed_token="test-token-uuid-12345678")
    (tmp_path / "feeds.yaml").write_text(
        "feeds:\n  - id: all\n    filename: all.xml\n    title: All\n    watches: [w-ser, w-major-gi, w-authors]\n"
        "    journals: journals.yaml\n",
        encoding="utf-8",
    )
    (tmp_path / "journals.yaml").write_text("journals:\n  - name: Gut\n    abbrev: Gut\n    if_2025: 24.6\n", encoding="utf-8")
    wd = tmp_path / "watches"
    wd.mkdir(exist_ok=True)
    for wid, q in (("w-ser", "serrated"), ("w-major-gi", "gi"), ("w-authors", "people")):
        (wd / f"{wid}.yaml").write_text(
            f"id: {wid}\ntitle: {wid}\nfeeds:\n  - type: pubmed_search\n    query: {q}\n", encoding="utf-8"
        )
    return tmp_path


def _client() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        form = dict(httpx.QueryParams(request.content.decode())) if request.content else {}
        if "esearch" in url:
            ids = {"serrated": ["1", "2", "3", "5"], "gi": ["1", "4"], "people": ["9"]}[form["term"]]
            return httpx.Response(200, json={"esearchresult": {"idlist": ids}})
        if "esummary" in url:
            ids = form["id"].split(",")
            return httpx.Response(200, json={"result": {i: SUMMARIES[i] for i in ids if i in SUMMARIES}})
        if "openalex" in url:
            return httpx.Response(200, json={"results": [{"ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/2"}, "cited_by_count": 3}]})
        if "efetch" in url:
            pmid = request.url.params["id"]
            return httpx.Response(200, content=ARTICLE.format(pmid=pmid).encode())
        raise AssertionError(url)

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(bl.time, "sleep", lambda _s: None)


def test_pool_filters_and_ranks(tmp_path):
    root = _root(tmp_path)
    save_paper(root, Paper(id="pmid:5", title="x", ids={"pmid": "5"}))
    notified_path(root).touch()
    mark_notified(root, ["pmid:5"])
    pool = bl.build_pool(root, client=_client(), today=date(2026, 12, 10))
    pmids = [c.pmid for c in pool]
    # 3 is a letter, 4 is a non-GI title only in Major GI, 5 was already sent, 9 is authors-only.
    assert pmids == ["1", "2"]
    assert "Gut（IF 24.6）" in pool[0].reasons and "RCT" in pool[0].reasons
    assert pool[1].citations == 3


def test_pick_post_and_no_repeat(tmp_path):
    root = _root(tmp_path)
    client = _client()
    res = bl.pick_next(root, client=client)
    assert res.paper.ids["pmid"] == "1"
    again = bl.pick_next(root, client=client)
    assert again.reused and again.paper.id == res.paper.id

    bl.set_translation(root, res.paper.id, "日本語要旨")
    posts = []
    assert bl.post_pick(root, poster=posts.append, today="2026-12-10").startswith("posted")
    assert "過去1年" in posts[0]["content"]
    assert posts[0]["embeds"][0]["description"].endswith("日本語要旨")

    nxt = bl.pick_next(root, client=client)
    assert nxt.paper.ids["pmid"] == "5"


def test_post_without_webhook_keeps_pending(tmp_path, monkeypatch):
    monkeypatch.delenv(bl.ENV_DISCORD_WEBHOOK, raising=False)
    root = _root(tmp_path)
    bl.pick_next(root, client=_client())
    assert "not set" in bl.post_pick(root)
    assert bl.pending_pick(root) is not None


def test_skip_removes_from_pool(tmp_path):
    root = _root(tmp_path)
    bl.pick_next(root, client=_client())
    bl.skip(root, ["1", "2", "5"])
    assert bl.pending_pick(root) is None
    assert bl.build_pool(root, client=_client(), today=date(2026, 12, 10)) == []
