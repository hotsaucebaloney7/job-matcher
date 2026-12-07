"""End-to-End Job Matcher CLI Orchestrator (Stage 1 Ingest -> Stage 2 Store -> Stage 3 Score -> Stage 4 Export)."""

from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from rich.console import Console
from sqlalchemy import Engine, func, select, update

from src.analytics.forecaster import format_banner_summary, run_offer_forecast, write_forecast_markdown
from src.db.models import JobPosting
from src.db.session import expire_stale_postings, get_session_factory, init_db, upsert_job_postings
from src.exporters.markdown_digest import (
    DEFAULT_MIN_SCORE,
    DEFAULT_REPORTS_DIR,
    generate_markdown_digest,
    get_high_scoring_new_postings,
    render_cli_table,
)
from src.exporters.notion_sync import (
    archive_expired_notion_pages,
    is_notion_configured,
    sync_notion_board_transitions,
    sync_to_notion,
    update_notion_board_counts_banner,
)
from src.ingest.adzuna_client import poll_adzuna
from src.ingest.ats_poller import DEFAULT_CONFIG_PATH, poll_all_ats
from src.ingest.external_apis import (
    poll_jooble,
    poll_jsearch_rapidapi,
    poll_remotive,
    poll_the_muse,
    poll_usajobs,
)
from src.scoring.embed_scorer import DEFAULT_DATA_DIR, EmbeddingScorer, score_unscored_postings
from src.scoring.keyword_scorer import DEFAULT_KEYWORDS_PATH, KeywordScorer


def run_pipeline(
    engine: Optional[Engine] = None,
    companies_config: Path = DEFAULT_CONFIG_PATH,
    keywords_config: Path = DEFAULT_KEYWORDS_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    resume_path: Optional[Path] = None,
    reports_dir: Path = DEFAULT_REPORTS_DIR,
    min_score: float = DEFAULT_MIN_SCORE,
    skip_ingest: bool = False,
    rescore_all: bool = False,
    report_date: Optional[date] = None,
    embed_scorer: Optional[EmbeddingScorer] = None,
    enable_notion_sync: Optional[bool] = None,
    console: Optional[Console] = None,
) -> Path:
    """Execute the full Job Matcher pipeline and return the generated Markdown digest path."""
    out = console or Console()
    out.rule("[bold cyan]Job Matcher Pipeline[/bold cyan]")

    # Pre-initialize DB so Stage 1 can skip redundant Workday detail GETs for URLs already stored
    db_engine = init_db(engine)
    SessionLocal = get_session_factory(db_engine)
    known_workday_urls: Dict[str, str] = {}
    if not skip_ingest:
        with SessionLocal() as pre_session:
            wd_rows = pre_session.execute(
                select(JobPosting.url, JobPosting.job_hash).where(JobPosting.source == "workday")
            ).all()
            known_workday_urls = {str(u): str(h) for u, h in wd_rows if u and h}

    # Stage 1: Ingestion (Direct ATS Poller + Remotive + Adzuna + JSearch + USAJOBS + Jooble)
    merged_postings: Dict[str, dict] = {}
    failed_companies: set[str] = set()
    healthy_sources: set[str] = set()
    if not skip_ingest:
        out.print("[bold cyan]Stage 1:[/bold cyan] Polling Greenhouse, Lever, Ashby, Workday, SmartRecruiters, NEOGOV RSS, Remotive, Adzuna, JSearch & USAJOBS...")
        ats_jobs, ats_stats = poll_all_ats(
            config_path=companies_config,
            console=out,
            known_workday_urls=known_workday_urls,
        )
        for job in ats_jobs:
            merged_postings.setdefault(job["job_hash"], job)

        remotive_jobs, remotive_stats = poll_remotive(console=out)
        for job in remotive_jobs:
            merged_postings.setdefault(job["job_hash"], job)

        # The Muse public /api/public/jobs endpoint is deprecated (404); retired from daily pipeline.
        muse_stats: List[dict] = []

        adzuna_jobs, adzuna_stats = poll_adzuna(console=out)
        for job in adzuna_jobs:
            merged_postings.setdefault(job["job_hash"], job)

        jsearch_jobs, jsearch_stats = poll_jsearch_rapidapi(console=out)
        for job in jsearch_jobs:
            merged_postings.setdefault(job["job_hash"], job)

        usajobs_jobs, usajobs_stats = poll_usajobs(console=out)
        for job in usajobs_jobs:
            merged_postings.setdefault(job["job_hash"], job)

        jooble_jobs, jooble_stats = poll_jooble(console=out)
        for job in jooble_jobs:
            merged_postings.setdefault(job["job_hash"], job)

        all_stats = ats_stats + remotive_stats + muse_stats + adzuna_stats + jsearch_stats + usajobs_stats + jooble_stats
        for s in all_stats:
            src_name = str(s.get("ats") or "").lower()
            if s.get("status") == "OK":
                healthy_sources.add(src_name)
            else:
                failed_companies.add(str(s.get("company") or ""))

        total_raw = sum(s["raw"] for s in all_stats)
        out.print(
            f"  • Scanned [bold]{total_raw}[/bold] raw postings across all sources -> "
            f"[bold green]{len(merged_postings)}[/bold green] unique target matches passed knockout filters."
        )
    else:
        out.print("[dim]Stage 1: Skipped (--skip-ingest)[/dim]")

    # Stage 2: Normalization & MySQL 8.0 Storage
    out.print("[bold cyan]Stage 2:[/bold cyan] Syncing with MySQL 8.0 database...")

    with SessionLocal() as session:
        expired_rows: List[JobPosting] = []
        if merged_postings:
            to_upsert = [p for p in merged_postings.values() if not p.get("known_cached")]
            cached_hashes = [p["job_hash"] for p in merged_postings.values() if p.get("known_cached")]
            upserted = upsert_job_postings(session, to_upsert) if to_upsert else 0
            if cached_hashes:
                session.execute(
                    update(JobPosting)
                    .where(JobPosting.job_hash.in_(cached_hashes))
                    .values(date_last_seen=func.now())
                )
                session.commit()
            out.print(
                f"  • Upserted [bold green]{upserted}[/bold green] postings into `job_postings` "
                f"([dim]{len(cached_hashes)} known Workday URLs refreshed without detail GETs[/dim])."
            )
            expired_rows = expire_stale_postings(
                session,
                active_hashes=set(merged_postings.keys()),
                healthy_sources=healthy_sources,
                failed_companies=failed_companies,
            )
            if expired_rows:
                out.print(
                    f"  • Marked [bold yellow]{len(expired_rows)}[/bold yellow] offline/expired postings as closed."
                )

        if rescore_all:
            session.execute(
                update(JobPosting)
                .where(JobPosting.status != "rejected")
                .values(
                    keyword_score=None,
                    semantic_score=None,
                    match_score=None,
                    matched_keywords=None,
                )
            )
            session.commit()
            out.print("  • Reset existing scores on active postings (`--rescore` enabled).")

        # Stage 3: Hybrid Keyword + Local BGE Embedding Scoring
        out.print("[bold cyan]Stage 3:[/bold cyan] Scoring unscored postings against active resume...")
        kw_scorer = KeywordScorer(config_path=keywords_config)
        active_embed_scorer = embed_scorer or EmbeddingScorer(data_dir=data_dir, resume_path=resume_path)
        if active_embed_scorer.resume_source_path:
            out.print(f"  • Active Resume: [green]{active_embed_scorer.resume_source_path}[/green]")

        scored_count = score_unscored_postings(session, kw_scorer, active_embed_scorer)
        out.print(f"  • Newly Scored Postings: [bold green]{scored_count}[/bold green]")

        # Stage 4: Output & Review Layer (Rich CLI Table + Markdown Digest + Optional Notion Sync)
        out.print(f"[bold cyan]Stage 4:[/bold cyan] Exporting matches (match_score >= {min_score:.1f})...")
        qualifying = get_high_scoring_new_postings(session, min_score=min_score)

        # If no postings meet the 65+ threshold (e.g. with placeholder resume), still show top 5 in terminal
        render_cli_table(qualifying, console=out, min_score=min_score)
        report_path = generate_markdown_digest(
            qualifying,
            reports_dir=reports_dir,
            report_date=report_date,
            min_score=min_score,
        )
        out.print(f"  • Daily Markdown Digest written to: [bold green]{report_path}[/bold green]")

        should_sync_notion = (
            enable_notion_sync
            if enable_notion_sync is not None
            else (engine is None and is_notion_configured())
        )
        if should_sync_notion:
            trans_res = sync_notion_board_transitions(session, console=out)
            if trans_res.get("events_logged") or trans_res.get("dates_stamped"):
                out.print(
                    f"  • Logged [bold cyan]{trans_res['events_logged']}[/bold cyan] Notion board transitions "
                    f"(auto-stamped {trans_res['dates_stamped']} Applied dates)."
                )
            synced = sync_to_notion(session, min_score=min_score, console=out)
            out.print(f"  • Synced [bold green]{synced}[/bold green] new postings to Notion.")
            archived = archive_expired_notion_pages(session, expired_rows=expired_rows or None, console=out)
            if archived:
                out.print(
                    f"  • Archived [bold yellow]{archived}[/bold yellow] expired unapplied postings from Notion."
                )
            forecast_res = run_offer_forecast(session)
            write_forecast_markdown(forecast_res, output_path=reports_dir / "offer_forecast.md")
            banner_line = format_banner_summary(forecast_res)
            update_notion_board_counts_banner(forecast_summary=banner_line)
            out.print(f"  • [bold magenta]Offer Forecast:[/bold magenta] {banner_line}")

    out.rule("[bold green]Pipeline Complete[/bold green]")
    return report_path


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Job Matcher end-to-end pipeline.")
    parser.add_argument(
        "--min-score",
        type=float,
        default=DEFAULT_MIN_SCORE,
        help="Minimum composite match_score (0-100) for the daily digest (default: 65.0).",
    )
    parser.add_argument(
        "--rescore",
        action="store_true",
        help="Re-score all stored database postings (use after updating your resume or keywords.yaml).",
    )
    parser.add_argument(
        "--skip-ingest",
        action="store_true",
        help="Skip live ATS/Adzuna network polling and score/export existing database rows.",
    )
    parser.add_argument(
        "--resume",
        type=Path,
        default=None,
        help="Optional explicit path to a resume file (.pdf, .docx, .txt, .md).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = parse_args(argv)
    run_pipeline(
        min_score=args.min_score,
        skip_ingest=args.skip_ingest,
        rescore_all=args.rescore,
        resume_path=args.resume,
    )


if __name__ == "__main__":
    main()
