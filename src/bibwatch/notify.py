"""Post new feed papers to a Discord channel via webhook."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from bibwatch.feeds import load_feeds
from bibwatch.journals import match_journal
from bibwatch.models import Paper
from bibwatch.paths import state_dir
from bibwatch.rss import journal_label, year_month

ENV_DISCORD_WEBHOOK = "BIBWATCH_DISCORD_WEBHOOK"
JST = timezone(timedelta(hours=9))

# Discord limits: 10 embeds per message, 6000 chars across embeds, 4096 per description.
MAX_EMBEDS = 10
MAX_MESSAGE_CHARS = 5500
# Discord has also refused a ~10.7 KB message with HTTP 413 (9.5 KB passed). Japanese
# text is 3 bytes per character, so cap the UTF-8 size too.
MAX_MESSAGE_BYTES = 8000
MAX_TITLE = 256
MAX_ABSTRACT = 1500
DEFAULT_MAX_PAPERS = 30
COLOR_PRIORITY = 0xE67E22
COLOR_DEFAULT = 0x5865F2


def notified_path(root: Path) -> Path:
    return state_dir(root) / "notified.jsonl"


def load_notified(root: Path) -> set[str] | None:
    """Paper ids already posted. None when the file does not exist yet."""
    path = notified_path(root)
    if not path.is_file():
        return None
    ids: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ids.add(json.loads(line)["id"])
        except (json.JSONDecodeError, KeyError):
            continue
    return ids


def mark_notified(root: Path, paper_ids: list[str], *, status: str = "sent") -> None:
    if not paper_ids:
        return
    path = notified_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    with path.open("a", encoding="utf-8") as f:
        for pid in paper_ids:
            f.write(json.dumps({"id": pid, "ts": ts, "status": status}, ensure_ascii=False) + "\n")


@dataclass
class Candidate:
    paper: Paper
    feeds: list[str] = field(default_factory=list)
    priority: bool = False


def feed_candidates(root: Path) -> list[Candidate]:
    """Every paper in any named feed (no max_items cap), in feeds.yaml order."""
    from bibwatch.run import catalog_for_feed, papers_for_feed

    by_id: dict[str, Candidate] = {}
    for spec in load_feeds(root):
        catalog = catalog_for_feed(root, spec)
        for paper in papers_for_feed(root, spec, max_items=10**9):
            cand = by_id.get(paper.id)
            if cand is None:
                cand = by_id[paper.id] = Candidate(paper=paper)
            if spec.title not in cand.feeds:
                cand.feeds.append(spec.title)
            if catalog and match_journal(paper, catalog) is not None:
                cand.priority = True
    return list(by_id.values())


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _link(paper: Paper) -> str | None:
    if paper.ids.get("pmid"):
        return f"https://pubmed.ncbi.nlm.nih.gov/{paper.ids['pmid']}/"
    return paper.urls.get("doi") or paper.urls.get("landing") or paper.urls.get("pdf")


def _authors(paper: Paper) -> str | None:
    names = [a.name for a in paper.authors if a.name]
    if not names:
        return None
    if len(names) > 3:
        return ", ".join(names[:3]) + " ほか"
    return ", ".join(names)


def build_embed(cand: Candidate) -> dict[str, Any]:
    paper = cand.paper
    lines: list[str] = []
    journal = journal_label(paper)
    head = " · ".join(x for x in (journal, year_month(paper.journal.published)) if x)
    if cand.priority:
        head = f"⭐ {head}" if head else "⭐ 優先誌"
    if head:
        lines.append(f"**{head}**")
    authors = _authors(paper)
    if authors:
        lines.append(authors)
    abstract = paper.abstract.ja or paper.abstract.original
    if abstract:
        lines.append("")
        lines.append(_clip(abstract, MAX_ABSTRACT))
    embed: dict[str, Any] = {
        "title": _clip(paper.title or "Untitled", MAX_TITLE),
        "description": "\n".join(lines) or "（要旨なし）",
        "color": COLOR_PRIORITY if cand.priority else COLOR_DEFAULT,
    }
    url = _link(paper)
    if url:
        embed["url"] = url
    if cand.feeds:
        embed["footer"] = {"text": _clip(" / ".join(cand.feeds), 200)}
    return embed


def _embed_size(embed: dict[str, Any]) -> int:
    return len(embed.get("title", "")) + len(embed.get("description", "")) + len(
        (embed.get("footer") or {}).get("text", "")
    )


def _embed_bytes(embed: dict[str, Any]) -> int:
    return len(json.dumps(embed, ensure_ascii=False).encode("utf-8"))


def batch_embeds(embeds: list[tuple[str, dict[str, Any]]]) -> list[list[tuple[str, dict[str, Any]]]]:
    batches: list[list[tuple[str, dict[str, Any]]]] = []
    cur: list[tuple[str, dict[str, Any]]] = []
    size = nbytes = 0
    for item in embeds:
        n, b = _embed_size(item[1]), _embed_bytes(item[1])
        if cur and (
            len(cur) >= MAX_EMBEDS or size + n > MAX_MESSAGE_CHARS or nbytes + b > MAX_MESSAGE_BYTES
        ):
            batches.append(cur)
            cur, size, nbytes = [], 0, 0
        cur.append(item)
        size += n
        nbytes += b
    if cur:
        batches.append(cur)
    return batches


Poster = Callable[[dict[str, Any]], None]


class MessageTooLarge(RuntimeError):
    """Discord refused the message with HTTP 413."""


def discord_poster(webhook_url: str, *, client: httpx.Client | None = None) -> Poster:
    http = client or httpx.Client(timeout=30)

    def post(payload: dict[str, Any]) -> None:
        for _ in range(5):
            resp = http.post(webhook_url, json=payload)
            if resp.status_code == 429:
                try:
                    wait = float(resp.json().get("retry_after", 1))
                except ValueError:
                    wait = 1.0
                time.sleep(min(wait, 30) + 0.2)
                continue
            if resp.status_code >= 400:
                # Do not echo the webhook URL (it is a secret).
                error = MessageTooLarge if resp.status_code == 413 else RuntimeError
                raise error(f"Discord webhook returned HTTP {resp.status_code}: {resp.text[:200]}")
            return
        raise RuntimeError("Discord webhook kept rate-limiting (HTTP 429)")

    return post


@dataclass
class NotifyResult:
    sent: int = 0
    skipped: int = 0
    baseline: int = 0
    pending: int = 0
    message: str = ""


def notify_discord(
    root: Path,
    *,
    webhook_url: str | None = None,
    poster: Poster | None = None,
    dry_run: bool = False,
    max_papers: int = DEFAULT_MAX_PAPERS,
    today: str | None = None,
) -> NotifyResult:
    candidates = feed_candidates(root)
    done = load_notified(root)

    if done is None:
        # First run: record what is already in the feeds so the channel is not flooded.
        if not dry_run:
            notified_path(root).parent.mkdir(parents=True, exist_ok=True)
            notified_path(root).touch()
            mark_notified(root, [c.paper.id for c in candidates], status="baseline")
        msg = "first run: recorded existing papers, nothing posted"
        if dry_run:
            msg = "dry run: first run would record existing papers and post nothing"
        return NotifyResult(baseline=len(candidates), message=msg)

    new = [c for c in candidates if c.paper.id not in done]
    if not new:
        return NotifyResult(message="no new papers")

    # Priority-journal papers first, then the rest; keep feed order inside each group.
    new.sort(key=lambda c: not c.priority)
    to_send, overflow = new[:max_papers], new[max_papers:]

    if dry_run:
        return NotifyResult(pending=len(new), message=f"dry run: would post {len(to_send)}, skip {len(overflow)}")

    url = webhook_url if webhook_url is not None else os.environ.get(ENV_DISCORD_WEBHOOK, "").strip()
    if poster is None:
        if not url:
            return NotifyResult(pending=len(new), message=f"{ENV_DISCORD_WEBHOOK} not set: nothing posted")
        poster = discord_poster(url)

    day = today or datetime.now(JST).date().isoformat()
    header = f"📚 **bibwatch 新着 {len(new)} 件**（{day}）"
    if overflow:
        header += f"\n多いので {len(to_send)} 件だけ載せます。残り {len(overflow)} 件は RSS で見てください。"
    poster({"content": header, "allowed_mentions": {"parse": []}})

    sent = 0
    queue = batch_embeds([(c.paper.id, build_embed(c)) for c in to_send])
    while queue:
        batch = queue.pop(0)
        try:
            poster({"embeds": [e for _, e in batch], "allowed_mentions": {"parse": []}})
        except MessageTooLarge:
            if len(batch) == 1:
                raise
            mid = len(batch) // 2
            queue[:0] = [batch[:mid], batch[mid:]]
            continue
        mark_notified(root, [pid for pid, _ in batch])
        sent += len(batch)
        time.sleep(0.5)

    mark_notified(root, [c.paper.id for c in overflow], status="skipped")
    return NotifyResult(sent=sent, skipped=len(overflow), message=f"posted {sent}")
