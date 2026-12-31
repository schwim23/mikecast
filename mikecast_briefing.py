#!/usr/bin/env python3
"""
MikeCast Daily Briefing — entry point.

Two execution paths:

  --legacy (default while migration is in flight)
    The original procedural 10-step pipeline. Untouched.

  --crew
    Steps 0–8b are executed via the CrewAI crews in the `crew/` package
    (planning, research, sports research, picks, writing, critic).
    Steps 9 (audio) and 10 (deliver/email/RSS) are unchanged regardless
    of which path runs.

All secrets are read from environment variables — nothing is hardcoded.
Run with --force to regenerate today's briefing even if one already exists.
"""

import json
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from mc_config import DATA_DIR, ELEVENLABS_API_KEY, TODAY, TODAY_DISPLAY, TOP_ARTICLES_TOTAL
from mc_audio import LAST_QA_REPORT, generate_elevenlabs_audio, generate_podcast_audio
from mc_deliver import (
    generate_manifest,
    generate_rss_feed,
    save_daily_data,
    send_email,
    send_newsletter_broadcast,
)
from mc_dist_state import channel_sent, load_dist_state, record_send
from mc_facts import fix_stale_titles_in_outputs
from mc_metrics import submit_run_metrics
from mc_tracing import init_tracing, shutdown_tracing, step_span
from eval.dump import dump_fixture
from eval.dump import enabled as eval_dump_enabled

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
logger = logging.getLogger("mikecast")


# ---------------------------------------------------------------------------
# Legacy path (Steps 0–8b)
# ---------------------------------------------------------------------------

def _run_legacy_steps_0_to_8b(trending_holder: list):
    """Legacy procedural pipeline. Returns (html, single_script, conv_script, top_articles,
    picks, article_stats, critic_metrics) — the last two are for Datadog metrics."""
    from mc_collect import (
        cluster_articles,
        collect_all_news,
        deduplicate,
        enrich_top_stories,
        filter_repeat_events,
        filter_stale_articles,
        merge_duplicate_stories,
        filter_sports_by_trusted_sources,
        process_picks,
        score_and_rank_articles,
        select_top_articles,
    )
    from mc_critic import run_critic_pass
    from mc_generate import (
        generate_conversational_script,
        generate_html_briefing,
        generate_podcast_script,
    )
    from mc_plan import plan_daily_searches

    logger.info("Step 0/10: Planning today's searches with xAI Grok…")
    dynamic_queries: dict[str, list[str]] = {}
    trending_context: str = ""
    trending: list[dict] = []
    with step_span("plan", "legacy"):
        try:
            dynamic_queries, trending_context, trending = plan_daily_searches()
            if dynamic_queries:
                total_dyn = sum(len(v) for v in dynamic_queries.values())
                logger.info("Planning complete: %d dynamic queries generated.", total_dyn)
            else:
                logger.info("Planning skipped or returned no queries (XAI_API_KEY may not be set).")
        except Exception as exc:
            logger.warning("Planning step failed (non-fatal): %s", exc)

    trending_holder.append(trending)

    with step_span("collect", "legacy"):
        logger.info("Step 1/10: Collecting news…")
        raw_news = collect_all_news(dynamic_queries=dynamic_queries or None)
        raw_total = sum(len(v) for v in raw_news.values())
        if raw_total == 0:
            logger.critical("No articles collected from any source — aborting.")
            sys.exit(1)
        if raw_total < 5:
            logger.warning("Very few articles collected (%d) — possible widespread API failure.", raw_total)

        logger.info("Step 2/10: Deduplicating…")
        deduped = deduplicate(raw_news)
        deduped = filter_stale_articles(deduped, max_age_days=3)
        from mc_facts import filter_resurfaced_leadership_news
        deduped = filter_resurfaced_leadership_news(deduped)
        deduped = filter_sports_by_trusted_sources(deduped)
        deduped_total = sum(len(v) for v in deduped.values())

        logger.info("Step 3/10: Clustering duplicate stories…")
        clustered = cluster_articles(deduped)

    with step_span("score_select_enrich", "legacy"):
        logger.info("Step 4/10: Scoring and ranking articles…")
        scored = score_and_rank_articles(clustered, trending_context=trending_context)

        scored = merge_duplicate_stories(scored, total=TOP_ARTICLES_TOTAL)
        scored = filter_repeat_events(scored, total=TOP_ARTICLES_TOTAL)

        logger.info("Step 5/10: Selecting top articles…")
        top_articles = select_top_articles(scored, total=TOP_ARTICLES_TOTAL)
        total = sum(len(v) for v in top_articles.values())
        logger.info("Selected %d articles across %d categories.", total, len(top_articles))
        if total == 0:
            logger.warning("All articles were duplicates — briefing will have no new stories.")

        logger.info("Step 6/10: Enriching top stories…")
        top_articles = enrich_top_stories(top_articles, top_n=15)

        article_stats = {"raw_collected": raw_total, "deduped": deduped_total, "selected": total}

    with step_span("picks", "legacy"):
        logger.info("Step 7/10: Processing Mike's Picks…")
        picks = process_picks()

    with step_span("generate", "legacy"):
        logger.info("Step 8/10: Generating HTML briefing and podcast scripts…")
        html: str = ""
        single_voice_script: str = ""
        conversational_script: str = ""

        with ThreadPoolExecutor(max_workers=3) as ex:
            f_html = ex.submit(generate_html_briefing, top_articles, picks, trending)
            f_single = ex.submit(generate_podcast_script, top_articles, picks, trending)
            f_conv = ex.submit(generate_conversational_script, top_articles, picks, trending)
            try:
                html = f_html.result()
            except Exception as exc:
                logger.error("HTML briefing generation failed: %s", exc)
                html = "<p>Briefing generation failed.</p>"
            try:
                single_voice_script = f_single.result()
            except Exception as exc:
                logger.error("Single-voice script generation failed: %s", exc)
            try:
                conversational_script = f_conv.result()
            except Exception as exc:
                logger.error("Conversational script generation failed: %s", exc)

    critic_metrics: dict = {}
    with step_span("critic", "legacy", **{"mikecast.ny_sports_never_patched": True}):
        logger.info("Step 8b/10: Running quality critic pass…")
        try:
            html, single_voice_script, conversational_script, critic_metrics = run_critic_pass(
                html, single_voice_script, conversational_script, top_articles, picks,
            )
        except Exception as exc:
            logger.warning("Critic pass failed entirely (non-fatal): %s", exc)

    return html, single_voice_script, conversational_script, top_articles, picks, article_stats, critic_metrics


# ---------------------------------------------------------------------------
# CrewAI path (Steps 0–8b)
# ---------------------------------------------------------------------------

def _run_crew_steps_0_to_8b(trending_holder: list):
    """CrewAI pipeline. Returns (html, single_script, conv_script, top_articles, picks,
    article_stats, critic_metrics) — the last two are for Datadog metrics."""
    from crew.critic_crew import run_critic_pass as crew_run_critic_pass
    from crew.grounding_check import check_grounding
    from crew.picks_crew import run_picks
    from crew.planning_crew import run_planning
    from crew.research_crew import run_research
    from crew.sports_research_crew import fetch_all_ny_team_updates, run_sports_research
    from crew.writing_crew import run_writing

    with step_span("plan", "crew"):
        logger.info("Step 0/10 [crew]: Planning Crew…")
        dynamic_queries, trending_context, trending = run_planning()
    trending_holder.append(trending)

    with step_span("collect", "crew"):
        logger.info("Steps 1–6/10 [crew]: Research Crew…")
        top_articles, article_stats = run_research(
            dynamic_queries=dynamic_queries,
            trending_context=trending_context,
            total_target=TOP_ARTICLES_TOTAL,
            enrich_top_n=15,
        )
        total = sum(len(v) for v in top_articles.values())
        if total == 0:
            logger.warning("Research Crew returned no articles — briefing will be sparse.")

    with step_span("sports_research", "crew"):
        logger.info("Steps 1–6/10 [crew]: NY Sports Research Crew (Gatekeeper + Researcher)…")
        try:
            verified_sports_facts = run_sports_research(top_articles)
        except Exception as exc:
            logger.warning("Sports Research Crew failed (non-fatal): %s", exc)
            verified_sports_facts = {}

        # Deterministic per-team results + next-game fetch — covers the case where
        # today's article batch misses an NY team that nonetheless has a game (e.g.
        # the Yankees, who play almost daily in season). Bypasses the LLM and pulls
        # last score + next game directly from ESPN so the briefing can always state
        # the score and when the next game is.
        try:
            ny_team_updates = fetch_all_ny_team_updates()
        except Exception as exc:
            logger.warning("NY team-updates fetch failed (non-fatal): %s", exc)
            ny_team_updates = []

    with step_span("picks", "crew"):
        logger.info("Step 7/10 [crew]: Picks Crew…")
        picks = run_picks()

    with step_span("generate", "crew"):
        logger.info("Step 8/10 [crew]: Writing Crew (3 parallel Claude writers)…")
        html, single_voice_script, conversational_script = run_writing(
            top_articles, picks, trending,
            verified_sports_facts=verified_sports_facts,
            ny_team_updates=ny_team_updates,
        )
        dump_fixture("writer", TODAY, {
            "input": {
                "top_articles": top_articles,
                "picks": picks,
                "trending": trending,
                "verified_sports_facts": verified_sports_facts,
                "ny_team_updates": ny_team_updates,
            },
            "output": {
                "html": html,
                "single_voice_script": single_voice_script,
                "conversational_script": conversational_script,
            },
        })

    critic_metrics: dict = {}
    pre_critic_html, pre_critic_single, pre_critic_conv = html, single_voice_script, conversational_script
    with step_span("critic", "crew", **{"mikecast.ny_sports_never_patched": True}):
        logger.info("Step 8b/10 [crew]: Critic Crew…")
        try:
            html, single_voice_script, conversational_script, critic_metrics = crew_run_critic_pass(
                html, single_voice_script, conversational_script,
                top_articles, picks, trending,
                verified_sports_facts=verified_sports_facts,
            )
        except Exception as exc:
            logger.warning("Critic Crew failed entirely (non-fatal): %s", exc)
        dump_fixture("critic", TODAY, {
            "input": {
                "html": pre_critic_html,
                "single_voice_script": pre_critic_single,
                "conversational_script": pre_critic_conv,
                "top_articles": top_articles,
                "picks": picks,
                "trending": trending,
                "verified_sports_facts": verified_sports_facts,
            },
            "output": {
                "html": html,
                "single_voice_script": single_voice_script,
                "conversational_script": conversational_script,
                "critic_metrics": critic_metrics,
            },
        })

    with step_span("grounding_check", "crew"):
        logger.info("Step 8c/10 [crew]: Grounding check (log-only)…")
        critic_metrics["grounding"] = check_grounding(
            html, conversational_script, top_articles, picks,
            verified_sports_facts=verified_sports_facts, ny_team_updates=ny_team_updates,
        )

    return html, single_voice_script, conversational_script, top_articles, picks, article_stats, critic_metrics


# ---------------------------------------------------------------------------
# Shared Steps 9 & 10 (audio + deliver) — unchanged by migration
# ---------------------------------------------------------------------------

def _run_steps_9_and_10(html, single_voice_script, conversational_script, top_articles, picks, trending, pipeline_path, resend=False):
    """
    Audio generation + save + RSS + email + social. Identical for legacy and crew paths.

    First-run-of-day gating: personal email, newsletter broadcast, and social posts
    each check per-date distribution state and skip if already sent, so a `--force`
    rerun regenerates content WITHOUT re-emailing or re-posting. `resend=True`
    (from `--resend`) bypasses the gate and re-sends everything.
    """
    with step_span("audio", pipeline_path):
        logger.info("Step 9/10: Generating audio…")
        audio_path = DATA_DIR / f"MikeCast_{TODAY}.mp3"
        el_audio_path = DATA_DIR / f"MikeCast_3voice_{TODAY}.mp3"
        audio_ok = False
        el_audio_ok = False
        audio_filename = None
        el_audio_filename = None

        if conversational_script and ELEVENLABS_API_KEY:
            logger.info("Generating ElevenLabs 3-voice audio…")
            el_audio_ok = generate_elevenlabs_audio(conversational_script, el_audio_path)
            if not el_audio_ok and el_audio_path.exists():
                el_audio_path.unlink()
                logger.warning("Removed partial ElevenLabs audio: %s", el_audio_path)
            el_audio_filename = el_audio_path.name if el_audio_ok else None

        script_for_tts = single_voice_script or conversational_script
        if script_for_tts and not el_audio_ok:
            logger.info("Generating OpenAI TTS single-voice audio (ElevenLabs unavailable)…")
            audio_ok = generate_podcast_audio(script_for_tts, audio_path)
            if not audio_ok and audio_path.exists():
                audio_path.unlink()
                logger.warning("Removed partial OpenAI TTS audio: %s", audio_path)
            audio_filename = audio_path.name if audio_ok else None

        primary_audio_file = el_audio_filename or audio_filename
        primary_audio_path = el_audio_path if el_audio_ok else (audio_path if audio_ok else None)

    with step_span("deliver", pipeline_path):
        logger.info("Step 10/10: Saving data & sending email…")
        save_daily_data(
            html,
            top_articles,
            picks,
            single_voice_script,
            primary_audio_file,
            conversational_script=conversational_script,
            elevenlabs_audio_filename=el_audio_filename,
            trending=trending,
        )
        generate_manifest()
        generate_rss_feed()

        # ----- Delivery (first-run-of-day gated) -----
        state = load_dist_state(TODAY)

        # Personal Gmail send to Mike. Gated so --force reruns don't re-email.
        if channel_sent(state, "personal_email") and not resend:
            logger.info("Personal email already sent for %s — skipping (use --resend to re-send).", TODAY)
            email_ok = True
        else:
            email_ok = send_email(html, single_voice_script or conversational_script, primary_audio_path)
            if email_ok:
                record_send(TODAY, "personal_email", {})

        # Additive newsletter broadcast to public Resend subscribers. Same HTML body
        # as the personal email; skips gracefully (and never raises) if Resend isn't
        # configured, so a newsletter problem can't break the daily pipeline. Gated
        # so --force reruns don't re-broadcast to subscribers.
        if channel_sent(state, "newsletter") and not resend:
            logger.info("Newsletter already broadcast for %s — skipping (use --resend to re-send).", TODAY)
        else:
            try:
                broadcast_id = send_newsletter_broadcast(html)
                if broadcast_id:
                    record_send(TODAY, "newsletter", {"broadcast_id": broadcast_id})
            except Exception as exc:
                logger.warning("Newsletter broadcast raised (non-fatal): %s", exc)

    # ----- Step 11: social distribution (X + Instagram) -----
    # Its own per-channel gating + graceful skips; never raises out to the pipeline.
    social_results = {}
    with step_span("distribute", pipeline_path):
        try:
            from mc_social import run_social_distribution
            social_results = run_social_distribution(TODAY, force=resend)
        except Exception as exc:
            logger.warning("Social distribution raised (non-fatal): %s", exc)

    return audio_ok, el_audio_ok, email_ok, social_results


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--special":
        # One-off specials (render / publish / email) — never the daily pipeline.
        from publish_special import main as special_main
        special_main(sys.argv[2:])
        return
    force = "--force" in sys.argv
    resend = "--resend" in sys.argv
    use_crew = "--crew" in sys.argv
    use_legacy = "--legacy" in sys.argv
    eval_only = "--eval-only" in sys.argv
    if "--dump-eval-fixture" in sys.argv:
        import os
        os.environ["MIKECAST_DUMP_EVAL_FIXTURE"] = "1"
    if use_crew and use_legacy:
        logger.error("Cannot pass both --crew and --legacy. Pick one.")
        sys.exit(2)
    if not use_crew and not use_legacy:
        # CUTOVER: default is now --crew. The legacy procedural pipeline is
        # kept reachable via the explicit --legacy flag for fast rollback.
        # To revert the cutover: change this line to `use_legacy = True` and
        # merge; the next GH Actions deploy returns the scheduler to legacy.
        use_crew = True

    path_label = "crew" if use_crew else "legacy"

    logger.info("=" * 60)
    logger.info("MikeCast Daily Briefing — %s — path=%s", TODAY_DISPLAY, path_label)
    logger.info("=" * 60)

    # Idempotency guard — skipped for --eval-only, which never reads or writes
    # today's published data/manifest/RSS and is safe to run any number of times.
    daily_path = DATA_DIR / f"{TODAY}.json"
    if daily_path.exists() and not force and not eval_only:
        logger.warning(
            "Today's briefing (%s) already exists. "
            "Re-run with --force to regenerate. Exiting.",
            TODAY,
        )
        sys.exit(0)

    started_at = time.time()
    trending_holder: list = []

    tracer = init_tracing()
    try:
        with tracer.start_as_current_span("mikecast.daily_run") as root_span:
            root_span.set_attribute("mikecast.pipeline_path", path_label)
            root_span.set_attribute("mikecast.date", TODAY)
            root_span.set_attribute("mikecast.eval_only", eval_only)

            if use_crew:
                html, single_voice_script, conversational_script, top_articles, picks, article_stats, critic_metrics = _run_crew_steps_0_to_8b(trending_holder)
            else:
                html, single_voice_script, conversational_script, top_articles, picks, article_stats, critic_metrics = _run_legacy_steps_0_to_8b(trending_holder)

            # Deterministic backstop for stale titles from the writers' training
            # data ("former President Trump") — see mc_facts.py. Runs after the
            # critic so patched/regenerated sections are covered too.
            fixed = fix_stale_titles_in_outputs(
                html=html, single_voice_script=single_voice_script,
                conversational_script=conversational_script,
            )
            html = fixed["html"]
            single_voice_script = fixed["single_voice_script"]
            conversational_script = fixed["conversational_script"]

            trending = trending_holder[0] if trending_holder else []
            total = sum(len(v) for v in top_articles.values())

            # --eval-only stops here — no audio, no S3 data/manifest/RSS write,
            # no email, no social, no Datadog run metrics. Used for capturing
            # eval fixtures (--dump-eval-fixture) without touching anything
            # already published for today. See MODEL_EVAL_PLAN.md.
            if not eval_only:
                audio_ok, el_audio_ok, email_ok, social_results = _run_steps_9_and_10(
                    html, single_voice_script, conversational_script, top_articles, picks, trending,
                    path_label, resend=resend,
                )

                # save_daily_data() (inside _run_steps_9_and_10) already computed and
                # persisted the true audio duration — read it back rather than
                # touching mc_deliver.py's itunes:duration logic a second time.
                audio_duration_secs = 0
                try:
                    with open(DATA_DIR / f"{TODAY}.json") as f:
                        audio_duration_secs = json.load(f).get("audio_duration_secs", 0)
                except Exception as exc:
                    logger.warning("Could not read back audio_duration_secs for metrics (non-fatal): %s", exc)

                submit_run_metrics(
                    path_label, TODAY, article_stats, critic_metrics,
                    audio_duration_secs, social_results, audio_qa=LAST_QA_REPORT,
                )
    finally:
        shutdown_tracing()

    runtime_s = int(time.time() - started_at)
    if eval_only:
        logger.info(
            "Eval-only run summary [%s] — runtime: %dm%02ds | articles: %d | picks: %d | "
            "fixtures dumped: %s",
            path_label, runtime_s // 60, runtime_s % 60, total, len(picks),
            "yes" if eval_dump_enabled() else "no (pass --dump-eval-fixture too)",
        )
    else:
        logger.info(
            "Run summary [%s] — runtime: %dm%02ds | articles: %d | picks: %d | "
            "elevenlabs: %s | openai_tts: %s | audio_qa: %s | email: %s | x: %s | instagram: %s",
            path_label, runtime_s // 60, runtime_s % 60, total, len(picks),
            "ok" if el_audio_ok else ("skip" if not ELEVENLABS_API_KEY else "FAILED"),
            # OpenAI TTS is only the backup — it never runs when ElevenLabs succeeded, so
            # "not attempted" is "skip", not "FAILED" (it read FAILED on every good run).
            "ok" if audio_ok else ("skip" if el_audio_ok else "FAILED"),
            LAST_QA_REPORT.get("status", "skip"),
            "ok" if email_ok else "FAILED",
            social_results.get("x", "skip"),
            social_results.get("instagram", "skip"),
        )
    logger.info("MikeCast briefing complete.")


if __name__ == "__main__":
    main()
