"""Daily backlog pick: one important, not-yet-seen paper from the past year.

The pool is the PubMed result of each watch query over the last N days (not the
retmax-limited daily poll). Papers already posted to Discord as new arrivals, and
papers already picked or skipped here, are left out. The rest are scored by
journal IF, publication type, OpenAlex citations and theme match.
"""

from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml

from bibwatch.feeds import load_feeds
from bibwatch.journals import ListedJournal, load_journal_catalog, match_journal
from bibwatch.models import Journal, Paper
from bibwatch.notify import (
    ENV_DISCORD_WEBHOOK,
    JST,
    Candidate,
    Poster,
    build_embed,
    discord_poster,
    notified_path,
)
from bibwatch.paths import state_dir
from bibwatch.pubmed import (
    EUTILS,
    _ncbi_params,
    fetch_pubmed_articles,
    paper_from_pubmed_article,
)
from bibwatch.store import list_papers, normalize_doi
from bibwatch.watch import load_all_watches

DEFAULT_DAYS = 365
DEFAULT_EXCLUDE_WATCHES = ("w-authors",)
GENERAL_WATCHES = ("w-major-gi",)
SEARCH_RETMAX = 2000
CITATION_TOP_N = 150
COLOR_BACKLOG = 0x2ECC71
THEME_BONUS = 4.0
# General watches (Major GI) match "gastrointestinal" anywhere in the abstract, which
# pulls in obesity or leukemia trials. Papers only in a general watch must have one of
# these in the title.
LUMINAL_TITLE_TERMS = (
    "colorectal", "colon", "rectal", "rectum", "gastric", "stomach", "esophag", "oesophag",
    "barrett", "duoden", "bowel", "colitis", "crohn", "ibd", "celiac", "coeliac", "colonoscop",
    "gastroscop", "endoscop", "gastrointestinal", "polyp", "adenoma", "helicobacter",
    "diverticul", "digestive", "anal ", "intestin",
)

# Publication types that are never picked.
EXCLUDED_TYPES = {
    "Comment",
    "Letter",
    "Editorial",
    "Published Erratum",
    "Retraction of Publication",
    "Retracted Publication",
    "News",
    "Newspaper Article",
    "Biography",
    "Portrait",
    "Interview",
    "Preprint",
    "Expression of Concern",
}
TYPE_BONUS = {
    "Randomized Controlled Trial": (3.0, "RCT"),
    "Practice Guideline": (3.0, "ガイドライン"),
    "Guideline": (3.0, "ガイドライン"),
    "Consensus Development Conference": (2.5, "コンセンサス"),
    "Meta-Analysis": (2.5, "メタ解析"),
    "Systematic Review": (2.0, "システマティックレビュー"),
    "Multicenter Study": (1.0, "多施設"),
    "Clinical Trial": (1.0, "臨床試験"),
    "Review": (0.5, "レビュー"),
    "Case Reports": (-2.0, "症例報告"),
}


def backlog_path(root: Path) -> Path:
    return state_dir(root) / "backlog.jsonl"


def backlog_papers_dir(root: Path) -> Path:
    return state_dir(root) / "backlog"


def _paper_path(root: Path, paper_id: str) -> Path:
    safe = paper_id.replace(":", "_").replace("/", "_")
    return backlog_papers_dir(root) / f"{safe}.yaml"


def save_backlog_paper(root: Path, paper: Paper) -> None:
    path = _paper_path(root, paper.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(paper.to_dict(), allow_unicode=True, sort_keys=False), encoding="utf-8")


def load_backlog_paper(root: Path, paper_id: str) -> Paper | None:
    path = _paper_path(root, paper_id)
    if not path.is_file():
        return None
    return Paper.from_dict(yaml.safe_load(path.read_text(encoding="utf-8")))


def load_records(root: Path) -> list[dict[str, Any]]:
    path = backlog_path(root)
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def append_record(root: Path, record: dict[str, Any]) -> None:
    path = backlog_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": datetime.now(UTC).replace(microsecond=0).isoformat(), **record}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def latest_status(root: Path) -> dict[str, dict[str, Any]]:
    """Last record per paper id."""
    out: dict[str, dict[str, Any]] = {}
    for rec in load_records(root):
        if rec.get("id"):
            out[rec["id"]] = rec
    return out


def pending_pick(root: Path) -> dict[str, Any] | None:
    for rec in reversed(list(latest_status(root).values())):
        if rec.get("status") == "picked":
            return rec
    return None


@dataclass
class BacklogConfig:
    days: int = DEFAULT_DAYS
    watches: list[str] | None = None
    exclude_watches: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_WATCHES))


def load_config(root: Path) -> BacklogConfig:
    """Optional bibwatch-data/backlog.yaml (days, watches, exclude_watches)."""
    path = root / "backlog.yaml"
    if not path.is_file():
        return BacklogConfig()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg = BacklogConfig()
    if data.get("days"):
        cfg.days = int(data["days"])
    if data.get("watches"):
        cfg.watches = [str(w) for w in data["watches"]]
    if "exclude_watches" in data:
        cfg.exclude_watches = [str(w) for w in (data.get("exclude_watches") or [])]
    return cfg


def backlog_watches(root: Path, cfg: BacklogConfig) -> list[tuple[str, str, str]]:
    """(watch id, title, PubMed query) for every watch in the pool."""
    if cfg.watches is not None:
        wanted = list(cfg.watches)
    else:
        wanted = []
        for spec in load_feeds(root):
            for wid in spec.watches or []:
                if wid not in wanted:
                    wanted.append(wid)
    out = []
    for w in load_all_watches(root):
        if not w.enabled or w.id in cfg.exclude_watches:
            continue
        if wanted and w.id not in wanted:
            continue
        for feed in w.feeds:
            if feed.get("type") == "pubmed_search" and (feed.get("query") or "").strip():
                out.append((w.id, w.title, " ".join(str(feed["query"]).split())))
    return out


def _catalogs(root: Path) -> list[ListedJournal]:
    seen: set[str] = set()
    merged: list[ListedJournal] = []
    paths: list[Any] = [None]
    for spec in load_feeds(root):
        if spec.journals and spec.journals not in paths:
            paths.append(spec.journals)
    for p in paths:
        try:
            catalog = load_journal_catalog(root, path=p) or []
        except (FileNotFoundError, OSError):
            continue
        for j in catalog:
            if j.name not in seen:
                seen.add(j.name)
                merged.append(j)
    return merged


@dataclass
class Scored:
    pmid: str
    title: str
    journal: str
    pubdate: str
    doi: str | None
    watch_ids: list[str]
    pubtypes: list[str]
    impact: float | None = None
    citations: int | None = None
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)




def _esearch(client: httpx.Client, query: str, mindate: str, maxdate: str) -> list[str]:
    resp = client.post(
        f"{EUTILS}/esearch.fcgi",
        data=_ncbi_params(
            db="pubmed",
            term=query,
            retmax=SEARCH_RETMAX,
            retmode="json",
            datetype="pdat",
            mindate=mindate,
            maxdate=maxdate,
        ),
        headers={"User-Agent": "bibwatch/0.1"},
    )
    resp.raise_for_status()
    return list(resp.json().get("esearchresult", {}).get("idlist") or [])


def _esummary(client: httpx.Client, pmids: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(pmids), 200):
        chunk = pmids[i : i + 200]
        resp = client.post(
            f"{EUTILS}/esummary.fcgi",
            data=_ncbi_params(db="pubmed", id=",".join(chunk), retmode="json"),
            headers={"User-Agent": "bibwatch/0.1"},
        )
        resp.raise_for_status()
        result = resp.json().get("result", {})
        for pmid in chunk:
            if isinstance(result.get(pmid), dict):
                out[pmid] = result[pmid]
        time.sleep(0.35)
    return out


def _citations(client: httpx.Client, pmids: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for i in range(0, len(pmids), 50):
        chunk = pmids[i : i + 50]
        resp = client.get(
            "https://api.openalex.org/works",
            params={"filter": "pmid:" + "|".join(chunk), "select": "ids,cited_by_count", "per-page": 50},
            headers={"User-Agent": "bibwatch/0.1"},
        )
        if resp.status_code >= 400:
            continue
        for work in resp.json().get("results") or []:
            pm = str((work.get("ids") or {}).get("pmid") or "").rstrip("/").rsplit("/", 1)[-1]
            if pm:
                out[pm] = int(work.get("cited_by_count") or 0)
    return out


def _summary_doi(summary: dict[str, Any]) -> str | None:
    for aid in summary.get("articleids") or []:
        if aid.get("idtype") == "doi" and aid.get("value"):
            return normalize_doi(aid["value"])
    return None


def score_candidate(cand: Scored, catalog: list[ListedJournal], titles: dict[str, str]) -> None:
    score = 0.0
    reasons: list[str] = []
    probe = Paper(id="x", title=cand.title, journal=Journal(name=cand.journal))
    listed = match_journal(probe, catalog) if catalog else None
    if listed is None and cand.journal:
        probe = Paper(id="x", title=cand.title, journal=Journal(iso_abbrev=cand.journal))
        listed = match_journal(probe, catalog) if catalog else None
    if listed and listed.if_2025:
        cand.impact = listed.if_2025
        score += 2.0 * math.log1p(listed.if_2025)
        reasons.append(f"{listed.abbrev or listed.name}（IF {listed.if_2025:g}）")
    elif listed:
        score += 3.0
        reasons.append(f"{listed.abbrev or listed.name}（優先誌）")
    for ptype in cand.pubtypes:
        if ptype in TYPE_BONUS:
            bonus, label = TYPE_BONUS[ptype]
            score += bonus
            if label not in reasons:
                reasons.append(label)
    if cand.citations:
        score += 1.5 * math.log1p(cand.citations)
        reasons.append(f"被引用 {cand.citations}")
    themes = [w for w in cand.watch_ids if w not in GENERAL_WATCHES]
    if themes:
        score += THEME_BONUS + 0.5 * (len(themes) - 1)
        reasons.append("テーマ: " + " / ".join(titles.get(w, w) for w in themes))
    cand.score = round(score, 2)
    cand.reasons = reasons


def checked_keys(root: Path) -> set[str]:
    """pmids and paper ids the user has seen: Discord-sent papers and every backlog record."""
    keys: set[str] = set()
    sent_ids: set[str] = set()
    path = notified_path(root)
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("status") == "sent":
                sent_ids.add(rec["id"])
    keys |= sent_ids
    if sent_ids:
        for paper in list_papers(root):
            if paper.id in sent_ids:
                if paper.ids.get("pmid"):
                    keys.add(paper.ids["pmid"])
                if paper.ids.get("doi"):
                    keys.add("doi:" + paper.ids["doi"])
    for pid, rec in latest_status(root).items():
        keys.add(pid)
        if rec.get("pmid"):
            keys.add(str(rec["pmid"]))
    return keys


def build_pool(
    root: Path,
    *,
    client: httpx.Client | None = None,
    today: date | None = None,
    with_citations: bool = True,
) -> list[Scored]:
    cfg = load_config(root)
    watches = backlog_watches(root, cfg)
    titles = {wid: title for wid, title, _ in watches}
    end = today or datetime.now(JST).date()
    start = end - timedelta(days=cfg.days)
    mindate, maxdate = start.strftime("%Y/%m/%d"), end.strftime("%Y/%m/%d")
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=60.0)
    try:
        by_pmid: dict[str, list[str]] = {}
        for wid, _title, query in watches:
            for pmid in _esearch(client, query, mindate, maxdate):
                lst = by_pmid.setdefault(pmid, [])
                if wid not in lst:
                    lst.append(wid)
            time.sleep(0.35)
        checked = checked_keys(root)
        pmids = [p for p in by_pmid if p not in checked]
        summaries = _esummary(client, pmids)
        catalog = _catalogs(root)
        pool: list[Scored] = []
        for pmid in pmids:
            s = summaries.get(pmid)
            if not s:
                continue
            ptypes = [str(t) for t in (s.get("pubtype") or [])]
            if any(t in EXCLUDED_TYPES for t in ptypes):
                continue
            title = str(s.get("title") or "")
            if all(w in GENERAL_WATCHES for w in by_pmid[pmid]):
                low = title.lower()
                if not any(t in low for t in LUMINAL_TITLE_TERMS):
                    continue
            doi = _summary_doi(s)
            if doi and "doi:" + doi in checked:
                continue
            cand = Scored(
                pmid=pmid,
                title=title,
                journal=str(s.get("fulljournalname") or s.get("source") or ""),
                pubdate=str(s.get("sortpubdate") or s.get("pubdate") or "")[:10],
                doi=doi,
                watch_ids=by_pmid[pmid],
                pubtypes=ptypes,
            )
            score_candidate(cand, catalog, titles)
            pool.append(cand)
        pool.sort(key=lambda c: c.score, reverse=True)
        if with_citations and pool:
            top = pool[:CITATION_TOP_N]
            cites = _citations(client, [c.pmid for c in top])
            for c in top:
                c.citations = cites.get(c.pmid)
                score_candidate(c, catalog, titles)
            pool.sort(key=lambda c: c.score, reverse=True)
        return pool
    finally:
        if own:
            client.close()


def _fetch_paper(client: httpx.Client, cand: Scored) -> Paper:
    root_el = fetch_pubmed_articles([cand.pmid], client=client)
    for article in root_el.findall("PubmedArticle"):
        paper = paper_from_pubmed_article(article, cand.watch_ids[0] if cand.watch_ids else "backlog")
        if paper:
            paper.watch_ids = list(cand.watch_ids)
            return paper
    raise RuntimeError(f"PubMed returned no article for pmid {cand.pmid}")


@dataclass
class PickResult:
    paper: Paper | None
    record: dict[str, Any] | None
    pool_left: int = 0
    reused: bool = False


def pick_next(root: Path, *, client: httpx.Client | None = None, dry_run: bool = False) -> PickResult:
    """Return the pending pick, or choose and store a new one."""
    pending = pending_pick(root)
    if pending:
        paper = load_backlog_paper(root, pending["id"])
        if paper is not None:
            return PickResult(paper=paper, record=pending, pool_left=int(pending.get("pool_left") or 0), reused=True)
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=60.0)
    try:
        pool = build_pool(root, client=client)
        if not pool:
            return PickResult(paper=None, record=None)
        best = pool[0]
        if dry_run:
            paper = Paper(id=f"pmid:{best.pmid}", title=best.title, journal=Journal(name=best.journal))
            rec = {"id": paper.id, "pmid": best.pmid, "score": best.score, "reasons": best.reasons}
            return PickResult(paper=paper, record=rec, pool_left=len(pool) - 1)
        paper = _fetch_paper(client, best)
    finally:
        if own:
            client.close()
    save_backlog_paper(root, paper)
    record = {
        "id": paper.id,
        "pmid": best.pmid,
        "status": "picked",
        "score": best.score,
        "reasons": best.reasons,
        "pool_left": len(pool) - 1,
    }
    append_record(root, record)
    return PickResult(paper=paper, record=record, pool_left=len(pool) - 1)


def set_translation(root: Path, paper_id: str, ja: str) -> Paper:
    paper = load_backlog_paper(root, paper_id)
    if paper is None:
        raise ValueError(f"backlog paper not found: {paper_id}")
    paper.abstract.ja = ja.strip()
    paper.abstract.translated = True
    save_backlog_paper(root, paper)
    return paper


def build_backlog_embed(paper: Paper, record: dict[str, Any], watch_titles: dict[str, str]) -> dict[str, Any]:
    cand = Candidate(paper=paper, feeds=[], priority=False)
    embed = build_embed(cand)
    embed["color"] = COLOR_BACKLOG
    reasons = record.get("reasons") or []
    if reasons:
        embed["footer"] = {"text": ("選んだ理由: " + " · ".join(reasons))[:200]}
    return embed


def post_pick(
    root: Path,
    *,
    webhook_url: str | None = None,
    poster: Poster | None = None,
    today: str | None = None,
) -> str:
    pending = pending_pick(root)
    if not pending:
        return "no pending pick"
    paper = load_backlog_paper(root, pending["id"])
    if paper is None:
        return f"pending pick {pending['id']} has no stored paper"
    if poster is None:
        url = webhook_url if webhook_url is not None else os.environ.get(ENV_DISCORD_WEBHOOK, "").strip()
        if not url:
            return f"{ENV_DISCORD_WEBHOOK} not set: nothing posted (pick stays pending)"
        poster = discord_poster(url)
    cfg = load_config(root)
    titles = {wid: t for wid, t, _ in backlog_watches(root, cfg)}
    day = today or datetime.now(JST).date().isoformat()
    left = int(pending.get("pool_left") or 0)
    header = f"📖 **過去1年のおすすめ 1 本**（{day}・未チェックの候補 残り約 {left} 本）"
    poster(
        {
            "content": header,
            "embeds": [build_backlog_embed(paper, pending, titles)],
            "allowed_mentions": {"parse": []},
        }
    )
    append_record(root, {"id": paper.id, "pmid": pending.get("pmid"), "status": "sent"})
    return f"posted {paper.id}"


def skip(root: Path, keys: list[str]) -> list[str]:
    """Mark papers as already checked so they are never picked."""
    done = []
    for key in keys:
        key = key.strip()
        if not key:
            continue
        if key.isdigit():
            pid, pmid = f"pmid:{key}", key
            pending = pending_pick(root)
            if pending and str(pending.get("pmid")) == key:
                pid = pending["id"]
        else:
            pid, pmid = key, None
            for rec in latest_status(root).values():
                if rec.get("id") == key:
                    pmid = rec.get("pmid")
        append_record(root, {"id": pid, "pmid": pmid, "status": "skipped"})
        done.append(pid)
    return done
