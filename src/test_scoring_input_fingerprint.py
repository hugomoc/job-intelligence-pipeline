"""Offline regressions for forward-only scoring-input fingerprints (synthetic data, mocked providers)."""
import pytest
import hashlib
import json
import os
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src import database
from src import candidate_assessments as store
from src.ai import resume_matcher as matcher
from src.ai import scoring_input_fingerprint as fp
from src.ai.matcher_contract import MATCHER_PROMPT_VERSION
from src.ai.resume_matcher import FitScore, build_resume_job_match, build_score_only_prompt, fit_score_to_job_match_analysis
from src.score_jobs_ai import save_job_score
from src.test_candidate_assessments import JD, NEW, OLD, migrate
from src.test_recommendation_repository import seed_review_job, with_temp_review_database
from src.test_resume_matcher_validation import make_profile
from src.verified_posting_identity import description_hash

RESUME = "Synthetic resume: Python, SQL, dbt, Snowflake pipelines."

# Rendered v8 prompts captured on unmodified main dcf9c2c (SHA-256 of UTF-8).
RENDER_CASES = {
    "resume_text_with_braces": dict(
        resume_text="Synthetic resume {braces} {{double}} %s ${x}\n  trailing  \n",
        job={"company_name": "Acme {Co}", "title": "Data Engineer"},
        description="Build {pipelines} {0} {title} with SQL.\n\n\tTabs & Ümlauts — { } }} {{"),
    "profile_json_none_fields": dict(resume_text=None, job={"company_name": None, "title": None},
                                     description="Plain synthetic description."),
    "placeholder_lookalikes": dict(resume_text="R", job={"company_name": 123, "title": ["x"]},
                                   description="{evidence_text} {description}"),
}
RENDERED_ON_MAIN = {
    "resume_text_with_braces": "7f41302c34f47e0c0e8e5df5d89111e66367309ba9266fd458ab36005dc1a792",
    "profile_json_none_fields": "838b904ac2b3988ab825254b5fa4bf5b177987bc8f348aaa2d19124895cca032",
    "placeholder_lookalikes": "5a872e7d4170bec31f519d827450759dd22a69a34bab592ecb4b70e67be989c1",
}


class ServiceUnavailable(Exception):
    code = 503


def job(description=JD, record_key="job"):
    return {"record_key": record_key, "title": "Senior Data Engineer", "company_name": "Example Co",
            "location": "Remote", "description": description}


def gemini_ok(score=83):
    return SimpleNamespace(parsed=FitScore(fit_score=score), text=None)


GEMINI_BAD = SimpleNamespace(parsed=None, text="not json")


def openai_reply(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def gemini_client(effects):
    return SimpleNamespace(models=SimpleNamespace(generate_content=Mock(side_effect=effects)))


def openai_client(effects):
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=Mock(side_effect=effects))))


def independent_sha256(provider, request):
    """Hash the documented canonical form directly, without the production helper."""
    envelope = {"fingerprint_version": "scoring-input-v1", "provider": provider,
                "prompt_version": MATCHER_PROMPT_VERSION, "request": request}
    return hashlib.sha256(json.dumps(envelope, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def received_gemini_request(call):
    """Rebuild the application-level request from what the mocked Gemini SDK received."""
    kwargs = call.kwargs
    config = kwargs["config"]
    # Every explicitly supplied config field must be represented in the fingerprint.
    assert set(config.model_dump(exclude_none=True)) == {"response_mime_type", "response_schema", "temperature"}
    return {"model": kwargs["model"], "contents": kwargs["contents"],
            "config": {"response_mime_type": config.response_mime_type,
                       "response_schema": config.response_schema.model_json_schema(),
                       "temperature": config.temperature}}


def received_openai_request(call):
    assert not call.args
    return dict(call.kwargs)


def score_gemini(effects, description=JD, resume_text=RESUME, model="gemini-synthetic"):
    client = gemini_client(effects)
    with patch.object(matcher, "get_gemini_client", return_value=client), patch.object(matcher.time, "sleep"):
        match = matcher.score_resume_against_job(make_profile(), job(description), model_name=model,
                                                 resume_text=resume_text)
    return match, client


def score_openai(effects, description=JD, model="openai-synthetic"):
    client = openai_client(effects)
    with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-test-key"}), \
            patch("openai.OpenAI", return_value=client), patch.object(matcher.time, "sleep"):
        match = matcher.score_resume_against_job_openai(make_profile(), job(description), model_name=model,
                                                        resume_text=RESUME)
    return match, client


def stored_rows():
    with database.get_connection() as c:
        rows = c.execute("SELECT record_key, origin, payload_json FROM candidate_assessments "
                         "ORDER BY record_key, origin, completed_at").fetchall()
    return [(key, origin, json.loads(payload)) for key, origin, payload in rows]


def run_backlog(gemini_effects, openai_effects):
    from src import score_backlog as backlog
    seed_review_job("new-job", "Senior Data Engineer", description=JD)
    with database.get_connection() as c:
        c.execute("INSERT INTO job_matches(record_key,search_id,search_title,match_score,title_score,location_score,"
                  "keyword_score,freshness_score,matched_keywords,excluded_keywords,reasons,is_recommended,needs_review) "
                  "VALUES('new-job','search','Data Engineer',90,90,90,90,90,'[]','[]','[]',true,false)")
    g, o = gemini_client(gemini_effects), openai_client(openai_effects)
    with patch.object(backlog, "screen_unscreened_jobs") as screen, patch.object(backlog, "run_dbt_build"), \
            patch.object(matcher, "get_gemini_client", return_value=g), patch("openai.OpenAI", return_value=o), \
            patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-test-key"}), patch.object(matcher.time, "sleep"):
        screen.return_value.screened = 0
        result = backlog.score_backlog(OLD, 10, 0)
    return result, g, o


class FingerprintDeterminismTests(unittest.TestCase):
    BASE = {"model": "m", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "score_only", "schema": {"a": 1}}},
            "temperature": 0.1}

    def test_identical_requests_and_key_order_produce_identical_fingerprints(self):
        reordered = {"temperature": 0.1, "response_format": {"json_schema": {"schema": {"a": 1}, "name": "score_only"},
                                                             "type": "json_schema"},
                     "messages": [{"content": "s", "role": "system"}, {"content": "u", "role": "user"}], "model": "m"}
        self.assertEqual(fp.effective_input_sha256("openai", self.BASE), fp.effective_input_sha256("openai", dict(self.BASE)))
        self.assertEqual(fp.effective_input_sha256("openai", self.BASE), fp.effective_input_sha256("openai", reordered))
        self.assertEqual(fp.effective_input_sha256("openai", self.BASE), independent_sha256("openai", self.BASE))

    def test_message_order_and_every_request_field_are_significant(self):
        base = fp.effective_input_sha256("openai", self.BASE)
        variants = {
            "message order": {**self.BASE, "messages": list(reversed(self.BASE["messages"]))},
            "system message": {**self.BASE, "messages": [{"role": "system", "content": "s2"}, self.BASE["messages"][1]]},
            "model": {**self.BASE, "model": "m2"},
            "schema": {**self.BASE, "response_format": {"type": "json_schema", "json_schema": {"name": "score_only", "schema": {"a": 2}}}},
            "temperature": {**self.BASE, "temperature": 0.2},
            "extra parameter": {**self.BASE, "top_p": 1},
        }
        for name, request in variants.items():
            self.assertNotEqual(fp.effective_input_sha256("openai", request), base, name)
        self.assertNotEqual(fp.effective_input_sha256("gemini", self.BASE), base, "provider")
        self.assertNotEqual(fp.effective_input_sha256("openai", self.BASE, prompt_version="v9"), base, "prompt version")

    def test_exact_description_and_resume_changes_change_the_whole_request_fingerprint(self):
        original, _ = score_gemini([gemini_ok()])
        # Whitespace-only change: invisible to the normalized description hash.
        spaced, _ = score_gemini([gemini_ok()], description=JD.replace(". ", ".  ", 1))
        other_resume, _ = score_gemini([gemini_ok()], resume_text=RESUME + " Airflow.")
        self.assertNotEqual(spaced.input_receipt["effective_input_sha256"], original.input_receipt["effective_input_sha256"])
        self.assertEqual(spaced.input_receipt["description_sha256"], original.input_receipt["description_sha256"])
        self.assertNotEqual(other_resume.input_receipt["effective_input_sha256"], original.input_receipt["effective_input_sha256"])
        model_changed, _ = score_gemini([gemini_ok()], model="gemini-synthetic-2")
        self.assertNotEqual(model_changed.input_receipt["effective_input_sha256"], original.input_receipt["effective_input_sha256"])


class ComponentFingerprintTests(unittest.TestCase):
    def test_description_sha256_uses_the_existing_description_hash(self):
        match, _ = score_gemini([gemini_ok()])
        self.assertEqual(match.input_receipt["description_sha256"], description_hash(JD))
        self.assertEqual(match.input_receipt["description_sha256"], description_hash(JD.strip()))
        changed, _ = score_gemini([gemini_ok()], description=JD + " Additional requirement: Kafka.")
        self.assertNotEqual(changed.input_receipt["description_sha256"], match.input_receipt["description_sha256"])

    def test_template_hash_ignores_data_and_tracks_template_edits(self):
        match, _ = score_gemini([gemini_ok()])
        other_data, _ = score_gemini([gemini_ok()], description=JD + " Extra.", resume_text=RESUME + " Extra.")
        template_sha = match.input_receipt["prompt_template_sha256"]
        self.assertEqual(template_sha, hashlib.sha256(matcher.SCORE_ONLY_PROMPT_TEMPLATE.encode("utf-8")).hexdigest())
        self.assertEqual(other_data.input_receipt["prompt_template_sha256"], template_sha)
        edited = matcher.SCORE_ONLY_PROMPT_TEMPLATE.replace("Return ONLY one integer", "Return one integer")
        with patch.object(matcher, "SCORE_ONLY_PROMPT_TEMPLATE", edited):
            after_edit, _ = score_gemini([gemini_ok()])
        self.assertNotEqual(after_edit.input_receipt["prompt_template_sha256"], template_sha)
        self.assertNotEqual(after_edit.input_receipt["effective_input_sha256"], match.input_receipt["effective_input_sha256"])
        self.assertEqual(after_edit.input_receipt["description_sha256"], match.input_receipt["description_sha256"])

    def test_rendered_prompt_is_byte_identical_to_main(self):
        for name, case in RENDER_CASES.items():
            prompt = build_score_only_prompt(resume_profile=make_profile(), job=case["job"],
                                             description=case["description"], resume_text=case["resume_text"])
            self.assertEqual(hashlib.sha256(prompt.encode("utf-8")).hexdigest(), RENDERED_ON_MAIN[name], name)


class ActualRequestProvenanceTests(unittest.TestCase):
    def test_gemini_receipt_matches_the_request_the_sdk_received(self):
        match, client = score_gemini([gemini_ok(81)])
        self.assertEqual(client.models.generate_content.call_count, 1)
        request = received_gemini_request(client.models.generate_content.call_args)
        self.assertEqual(match.input_receipt["effective_input_sha256"], independent_sha256("gemini", request))
        self.assertEqual((match.input_receipt["provider"], match.input_receipt["model"],
                          match.input_receipt["prompt_version"], match.input_receipt["fingerprint_version"]),
                         ("gemini", "gemini-synthetic", MATCHER_PROMPT_VERSION, "scoring-input-v1"))
        # The existing description handling strips surrounding whitespace before prompting.
        self.assertIn(JD.strip(), request["contents"])

    def test_openai_receipt_matches_the_request_the_sdk_received(self):
        match, client = score_openai([openai_reply('{"fit_score": 77}')])
        self.assertEqual(client.chat.completions.create.call_count, 1)
        request = received_openai_request(client.chat.completions.create.call_args)
        self.assertEqual([m["role"] for m in request["messages"]], ["system", "user"])
        self.assertEqual(match.input_receipt["effective_input_sha256"], independent_sha256("openai", request))
        self.assertEqual((match.input_receipt["provider"], match.input_receipt["model"]), ("openai", "openai-synthetic"))

    def test_malformed_response_retry_keeps_behaviour_and_attests_the_accepted_request(self):
        match, client = score_gemini([GEMINI_BAD, gemini_ok(71)])
        self.assertEqual(client.models.generate_content.call_count, 2)
        self.assertEqual(match.overall_score, build_resume_job_match(
            make_profile(), job(), "gemini-synthetic", fit_score_to_job_match_analysis(FitScore(fit_score=71)),
            match.description_word_count, True).overall_score)
        accepted = received_gemini_request(client.models.generate_content.call_args_list[1])
        self.assertEqual(match.input_receipt["effective_input_sha256"], independent_sha256("gemini", accepted))
        with self.assertRaises(matcher.ResumeMatcherError):
            score_gemini([GEMINI_BAD, GEMINI_BAD])
        with self.assertRaises(matcher.ResumeMatcherError):
            score_openai([openai_reply("oops"), openai_reply("still bad")])

    def test_transient_retries_are_unchanged(self):
        match, client = score_gemini([RuntimeError("503 UNAVAILABLE"), gemini_ok(64)])
        self.assertEqual(client.models.generate_content.call_count, 2)
        self.assertEqual(match.input_receipt["effective_input_sha256"],
                         independent_sha256("gemini", received_gemini_request(client.models.generate_content.call_args)))
        with self.assertRaises(matcher.ResumeMatcherError):
            score_gemini([RuntimeError("503 UNAVAILABLE")] * 3)

    @pytest.mark.grouping_off
    def test_gemini_failure_then_openai_success_persists_the_openai_fingerprint(self):
        def run():
            migrate()
            result, g, o = run_backlog([ServiceUnavailable("503 UNAVAILABLE")] * 3, [openai_reply('{"fit_score": 79}')])
            self.assertEqual((result.scores_saved, result.openai_scores_saved, result.gemini_scores_saved), (1, 1, 0))
            self.assertEqual((g.models.generate_content.call_count, o.chat.completions.create.call_count), (3, 1))
            saved = [p for key, origin, p in stored_rows() if key == "new-job"]
            self.assertEqual(len(saved), 1)
            receipt = saved[0][fp.RECEIPT_KEY]
            self.assertEqual(receipt["provider"], "openai")
            self.assertEqual(receipt["model"], saved[0]["model_name"])
            self.assertEqual(receipt["effective_input_sha256"],
                             independent_sha256("openai", received_openai_request(o.chat.completions.create.call_args)))
        with_temp_review_database(run)

    @pytest.mark.grouping_off
    def test_failed_scoring_persists_no_receipt(self):
        def run():
            migrate()
            before = stored_rows()
            result, g, o = run_backlog([ServiceUnavailable("503 UNAVAILABLE")] * 3,
                                       [openai_reply("bad"), openai_reply("bad")])
            self.assertEqual((result.scores_saved, result.jobs_failed), (0, 1))
            self.assertEqual(stored_rows(), before)
            self.assertFalse(any(fp.RECEIPT_KEY in p for _, _, p in stored_rows()))
        with_temp_review_database(run)


class PersistenceAndImmutabilityTests(unittest.TestCase):
    @pytest.mark.grouping_off
    def test_automatic_assessment_stores_and_reloads_its_receipt_and_is_never_retrofitted(self):
        def run():
            migrate()
            result, g, _ = run_backlog([gemini_ok(88)], AssertionError("no fallback"))
            self.assertEqual((result.scores_saved, g.models.generate_content.call_count), (1, 1))
            rows = stored_rows()
            migrated = [p for key, origin, p in rows if origin == "migration"]
            self.assertTrue(migrated)
            self.assertFalse(any(fp.RECEIPT_KEY in p for p in migrated))
            new = [(origin, p) for key, origin, p in rows if key == "new-job"]
            self.assertEqual([origin for origin, _ in new], ["automatic"])
            receipt = new[0][1][fp.RECEIPT_KEY]
            self.assertEqual(receipt["effective_input_sha256"],
                             independent_sha256("gemini", received_gemini_request(g.models.generate_content.call_args)))
            self.assertEqual(receipt["description_sha256"], description_hash(JD))
            with database.get_connection() as c:
                candidate = store.candidate_for_resume(c, NEW)
                active = store.active_assessments(c, candidate)
                reloaded = [a["score"] for a in active.values() if a["record_key"] == "new-job"]
                legacy = [a["score"] for a in active.values() if a["record_key"] == "job"]
            self.assertEqual(reloaded[0][fp.RECEIPT_KEY], receipt)
            self.assertNotIn(fp.RECEIPT_KEY, legacy[0])  # Historical rows stay readable and unattested.
            # A repeated automatic run neither calls a provider nor rewrites saved receipts.
            again, g2, _ = run_backlog_again()
            self.assertEqual((again.scores_saved, g2.models.generate_content.call_count), (0, 0))
            self.assertEqual(stored_rows(), rows)
        with_temp_review_database(run)

    @pytest.mark.grouping_off
    def test_later_description_change_leaves_the_saved_receipt_unchanged(self):
        def run():
            migrate()
            run_backlog([gemini_ok(88)], AssertionError("no fallback"))
            saved = [p for key, _, p in stored_rows() if key == "new-job"][0][fp.RECEIPT_KEY]
            changed = JD + " Updated requirement: Kafka streaming."
            with database.get_connection() as c:
                c.execute("UPDATE raw_jobs SET description=? WHERE record_key='new-job'", [changed])
                current = c.execute("SELECT description FROM raw_jobs WHERE record_key='new-job'").fetchone()[0]
            after = [p for key, _, p in stored_rows() if key == "new-job"][0][fp.RECEIPT_KEY]
            self.assertEqual(after, saved)
            self.assertNotEqual(description_hash(current), saved["description_sha256"])
        with_temp_review_database(run)

    def test_manual_rescore_keeps_its_own_receipt_and_previous_history(self):
        def run():
            migrate()
            before = stored_rows()
            match, client = score_gemini([gemini_ok(66)])
            with store.scoring_claim(NEW, {"record_key": "job"}, manual=True):
                save_job_score(resume_hash=NEW, match=match)
            rows = stored_rows()
            self.assertEqual([r for r in rows if r[1] == "migration"], [r for r in before if r[1] == "migration"])
            manual = [p for _, origin, p in rows if origin == "manual"]
            self.assertEqual(manual[0][fp.RECEIPT_KEY], match.input_receipt)
            self.assertEqual(manual[0][fp.RECEIPT_KEY]["effective_input_sha256"],
                             independent_sha256("gemini", received_gemini_request(client.models.generate_content.call_args)))
        with_temp_review_database(run)

    def test_match_without_receipt_persists_exactly_as_before(self):
        def run():
            migrate()
            match = build_resume_job_match(make_profile(), {"record_key": "job", "description": JD}, "fixture",
                                           fit_score_to_job_match_analysis(FitScore(fit_score=88)), 200, True)
            self.assertIsNone(match.input_receipt)
            with store.scoring_claim(NEW, {"record_key": "job"}, manual=True):
                save_job_score(NEW, match)
            manual = [p for _, origin, p in stored_rows() if origin == "manual"]
            self.assertNotIn(fp.RECEIPT_KEY, manual[0])
        with_temp_review_database(run)


class BehaviourPreservationTests(unittest.TestCase):
    def test_scoring_result_is_unchanged_apart_from_the_receipt(self):
        for scorer, effects, model, score in ((score_gemini, [gemini_ok(83)], "gemini-synthetic", 83),
                                              (score_openai, [openai_reply('{"fit_score": 83}')], "openai-synthetic", 83)):
            match, _ = scorer(effects)
            expected = build_resume_job_match(make_profile(), job(), model,
                                              fit_score_to_job_match_analysis(FitScore(fit_score=score)),
                                              match.description_word_count, True)
            self.assertEqual(replace(match, input_receipt=None), expected)
            self.assertEqual(set(match.input_receipt), {"fingerprint_version", "effective_input_sha256",
                                                        "description_sha256", "prompt_template_sha256",
                                                        "provider", "model", "prompt_version"})


def run_backlog_again():
    from src import score_backlog as backlog
    g, o = gemini_client(AssertionError("no call")), openai_client(AssertionError("no call"))
    with patch.object(backlog, "screen_unscreened_jobs") as screen, patch.object(backlog, "run_dbt_build"), \
            patch.object(matcher, "get_gemini_client", return_value=g), patch("openai.OpenAI", return_value=o):
        screen.return_value.screened = 0
        result = backlog.score_backlog(OLD, 10, 0)
    return result, g, o


if __name__ == "__main__":
    unittest.main()
