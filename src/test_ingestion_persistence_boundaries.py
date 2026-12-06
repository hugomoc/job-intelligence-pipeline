"""Offline preservation guards for existing ingestion writes and retries."""

import duckdb
import pytest

from src import database, ingest_all


SOURCE = {"source_id": "synthetic", "source_name": "Synthetic", "mailbox_folder": "jobs/Test"}


def message(number):
    return {
        "email_message_id": f"<message-{number}@example.invalid>",
        "subject": f"Fixture {number}",
        "folder": SOURCE["mailbox_folder"],
    }


def posting(number, *, title="Data Analyst"):
    return {
        "source": SOURCE["source_id"],
        "source_job_id": str(number),
        "title": title,
        "company_name": "Example Company",
        "apply_url": f"https://example.invalid/jobs/{number}",
    }


@pytest.fixture
def ingestion_database(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "ingestion.duckdb")
    database.initialize_database()


def test_only_parser_positive_messages_receive_markers(ingestion_database, monkeypatch):
    accepted, empty, failed, repeated = (message(number) for number in range(4))
    accepted_job = posting(100)
    seen = []

    def parse(email):
        seen.append(email)
        if email == empty:
            return []
        if email == failed:
            raise ValueError("Malformed fixture")
        return [accepted_job, accepted_job] if email == accepted else [accepted_job]

    monkeypatch.setitem(ingest_all.PARSERS, SOURCE["source_id"], parse)
    monkeypatch.setattr(
        ingest_all, "read_messages", lambda **kwargs: [accepted, empty, failed, repeated, accepted]
    )

    assert ingest_all.ingest_source(SOURCE) == (2, 1, 1)
    assert seen == [accepted, empty, failed, repeated]
    assert [database.is_email_processed(SOURCE["source_id"], item) for item in seen] == [
        True, False, False, True
    ]
    with database.get_connection() as connection:
        assert connection.execute(
            "SELECT source_job_id, email_message_id FROM raw_jobs ORDER BY email_message_id"
        ).fetchall() == [
            ("100", accepted["email_message_id"]),
            ("100", repeated["email_message_id"]),
        ]


def test_row_failure_can_leave_committed_prefix_without_marker(ingestion_database, monkeypatch):
    email = message(1)
    jobs = [posting(100), posting(200, title=None)]
    monkeypatch.setitem(ingest_all.PARSERS, SOURCE["source_id"], lambda item: jobs)
    monkeypatch.setattr(ingest_all, "read_messages", lambda **kwargs: [email])

    with pytest.raises(duckdb.ConstraintException, match="title"):
        ingest_all.ingest_source(SOURCE)

    assert not database.is_email_processed(SOURCE["source_id"], email)
    with database.get_connection() as connection:
        assert connection.execute("SELECT source_job_id FROM raw_jobs").fetchall() == [("100",)]

    jobs[1] = posting(200)
    assert ingest_all.ingest_source(SOURCE) == (1, 1, 0)
    assert database.is_email_processed(SOURCE["source_id"], email)


def test_marker_failure_leaves_rows_and_retry_can_save_marker(ingestion_database, monkeypatch):
    email = message(1)
    monkeypatch.setitem(ingest_all.PARSERS, SOURCE["source_id"], lambda item: [posting(100)])
    monkeypatch.setattr(ingest_all, "read_messages", lambda **kwargs: [email])

    def unavailable_marker(*args, **kwargs):
        raise OSError("Synthetic marker failure")

    with monkeypatch.context() as patch:
        patch.setattr(ingest_all, "mark_email_processed", unavailable_marker)
        with pytest.raises(OSError, match="Synthetic marker failure"):
            ingest_all.ingest_source(SOURCE)

    assert not database.is_email_processed(SOURCE["source_id"], email)
    with database.get_connection() as connection:
        assert connection.execute("SELECT source_job_id FROM raw_jobs").fetchall() == [("100",)]

    assert ingest_all.ingest_source(SOURCE) == (0, 1, 0)
    assert database.is_email_processed(SOURCE["source_id"], email)
