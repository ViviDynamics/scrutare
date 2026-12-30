"""The App authenticates before admitting bounded, durable review work."""

import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from scrutare.interfaces.app import AppError, AppSettings, JobStore, admit_webhook


def settings(tmp_path):
    return AppSettings(123, tmp_path / "key.pem", "webhook-secret", "api-secret",
                       {"owner/repo": 456}, tmp_path, ("https://models.example",), 2)


def payload(action="opened", head="a" * 40):
    return {"action": action, "installation": {"id": 456},
            "repository": {"full_name": "owner/repo"}, "number": 12,
            "pull_request": {"number": 12, "state": "open", "head": {"sha": head},
                             "base": {"repo": {"full_name": "owner/repo"}}}}


def signed(document):
    body = json.dumps(document).encode()
    signature = "sha256=" + hmac.new(b"webhook-secret", body, hashlib.sha256).hexdigest()
    return body, signature


def test_signed_open_and_push_are_durable_idempotent_jobs(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite", max_pending=2)
    body, signature = signed(payload())
    first = admit_webhook(settings(tmp_path), store, "pull_request", "delivery", signature, body)
    assert first["status"] == "queued"
    assert admit_webhook(settings(tmp_path), store, "pull_request", "delivery", signature,
                         body) == first
    # The delivery header is unsigned: a replay under a fresh ID is still the same job,
    # as is a later event that announces the head already admitted.
    assert admit_webhook(settings(tmp_path), store, "pull_request", "replayed", signature,
                         body) == first
    body, signature = signed(payload("reopened"))
    assert admit_webhook(settings(tmp_path), store, "pull_request", "reopen", signature,
                         body) == first
    body, signature = signed(payload("synchronize", "b" * 40))
    pushed = admit_webhook(settings(tmp_path), store, "pull_request", "push", signature, body)
    assert pushed["id"] != first["id"] and pushed["head"] == "b" * 40
    # The newer push replaces the queued one; both survive a restart.
    reopened = JobStore(tmp_path / "jobs.sqlite", max_pending=2)
    assert reopened.get(pushed["id"]) == pushed
    assert reopened.get(first["id"])["result"] == {"superseded_by": pushed["id"]}


@pytest.mark.parametrize("signature", [
    pytest.param("", id="empty"),
    pytest.param("sha1=bad", id="wrong-algorithm"),
    pytest.param("sha256=" + "0" * 64, id="wrong-digest"),
])
def test_invalid_signatures_never_admit(tmp_path, signature):
    store = JobStore(tmp_path / "jobs.sqlite")
    with pytest.raises(AppError, match="signature"):
        admit_webhook(settings(tmp_path), store, "pull_request", "delivery", signature, b"{}")
    assert store.claim() is None


@pytest.mark.parametrize("mutate", [
    lambda p: p["installation"].update(id=789),
    lambda p: p["repository"].update(full_name="other/repo"),
    lambda p: p.update(number=True),
    lambda p: p["pull_request"]["base"]["repo"].update(full_name="other/repo"),
    lambda p: p["pull_request"]["head"].update(sha="main"),
    lambda p: p["pull_request"].pop("head"),
])
def test_signed_but_unauthorized_or_malformed_events_are_refused(tmp_path, mutate):
    document = payload()
    mutate(document)
    body, signature = signed(document)
    store = JobStore(tmp_path / "jobs.sqlite")
    with pytest.raises(AppError):
        admit_webhook(settings(tmp_path), store, "pull_request", "delivery", signature, body)
    assert store.claim() is None


def test_irrelevant_events_are_ignored_after_authentication(tmp_path):
    body, signature = signed(payload("closed"))
    store = JobStore(tmp_path / "jobs.sqlite")
    assert admit_webhook(settings(tmp_path), store, "pull_request", "delivery", signature,
                         body) == {"status": "ignored"}
    assert store.claim() is None


def test_queue_is_bounded_and_atomic_across_concurrent_connections(tmp_path):
    path = tmp_path / "jobs.sqlite"
    store = JobStore(path, max_pending=2)
    def submit(n):
        try:
            return JobStore(path, max_pending=2).enqueue(str(n), "owner/repo", 12, 456)
        except AppError:
            return None
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(submit, range(8)))
    assert sum(result is not None for result in results) == 2
    job = store.claim()
    assert job["status"] == "running"
    store.finish(job["id"], "posted", {"verdict": "approve"})
    assert store.get(job["id"])["result"] == {"verdict": "approve"}


def test_restart_retains_uncertain_delivery_and_never_retries(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    job = store.enqueue("delivery", "owner/repo", 12, 456)
    assert store.claim()["id"] == job["id"]
    running, = store.running()
    store.finish(running["id"], "interrupted", {"error": "restarted", "delivery": "uncertain"})
    assert store.get(job["id"])["status"] == "interrupted"
    assert store.claim() is None


def test_admission_keeps_one_queued_push_per_pull_request(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite", max_pending=3)
    opened = store.enqueue("webhook:opened", "owner/repo", 12, 456, "a" * 40)
    performer = store.enqueue("api:task", "owner/repo", 12, 456)
    other = store.enqueue("webhook:other", "owner/repo", 13, 456, "c" * 40)
    # At the cap, a newer push replaces its pull request's queued one instead of
    # being refused, so one author cannot fill the queue for everyone else.
    pushed = store.enqueue("webhook:pushed", "owner/repo", 12, 456, "b" * 40)
    newest = store.enqueue("webhook:newest", "owner/repo", 12, 456, "d" * 40)
    assert [store.get(job["id"])["status"] for job in (opened, pushed, newest)] == [
        "superseded", "superseded", "queued"]
    assert store.get(pushed["id"])["result"] == {"superseded_by": newest["id"]}
    with pytest.raises(AppError) as full:
        store.enqueue("webhook:third", "owner/repo", 14, 456, "e" * 40)
    assert full.value.status == 503
    # A refused admission supersedes nothing.
    assert store.get(newest["id"])["status"] == "queued"
    # Explicit performer requests are never merged; a running review is not replaced.
    for expected in (performer, other):
        assert store.claim()["id"] == expected["id"]
        store.finish(expected["id"], "failed", {"error": "x", "delivery": "not_sent"})
    assert store.claim()["id"] == newest["id"]
    later = store.enqueue("webhook:later", "owner/repo", 12, 456, "f" * 40)
    assert store.get(newest["id"])["status"] == "running"
    store.finish(newest["id"], "failed", {"error": "transient", "delivery": "not_sent"})
    assert store.claim()["id"] == later["id"]


def test_superseded_head_is_admitted_again_when_it_becomes_the_head_once_more(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    first = store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)
    second = store.enqueue("webhook:h2", "owner/repo", 12, 456, "b" * 40)
    assert store.get(first["id"])["status"] == "superseded"
    store.claim()
    store.finish(second["id"], "posted", {"head_sha": "b" * 40}, reviewed="b" * 40)
    # A force-push back to the never-reviewed head runs its original job.
    again = store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)
    assert (again["id"], again["status"], again["result"]) == (first["id"], "queued", None)
    assert store.claim()["id"] == first["id"]
    # A reviewed or failed head stays admitted once: no automatic second review.
    assert store.enqueue("webhook:h2", "owner/repo", 12, 456, "b" * 40)["status"] == "posted"
    store.finish(first["id"], "failed", {"error": "x", "delivery": "not_sent"})
    assert store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)["status"] == "failed"


def test_released_job_returns_to_the_queue_and_only_its_owner_can_release(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    job = store.enqueue("webhook:opened", "owner/repo", 12, 456, "a" * 40)
    assert store.claim()["id"] == job["id"]
    store.release(job["id"])
    assert store.get(job["id"])["status"] == "queued"
    with pytest.raises(AppError):
        store.release(job["id"])
    assert store.running() == []
    claimed = store.claim()
    assert claimed["id"] == job["id"] and claimed["claimed"] >= job["created"]
    assert [row["id"] for row in store.running()] == [job["id"]]


@pytest.mark.parametrize(("status", "result", "reviewed"), [
    ("posted", {"head_sha": "b" * 40}, True),
    # Delivered or possibly delivered reviews count, whatever the job's status.
    ("failed", {"error": "x", "delivery": "confirmed"}, True),
    ("interrupted", {"error": "x", "delivery": "uncertain"}, True),
])
def test_reviewed_names_every_job_that_may_have_delivered_a_review_of_that_head(
        tmp_path, status, result, reviewed):
    store = JobStore(tmp_path / "jobs.sqlite")
    job = store.enqueue("webhook:opened", "owner/repo", 12, 456, "a" * 40)
    store.claim()
    assert store.reviewed("owner/repo", 12, "a" * 40) is None
    # The CLI reviews the head current at capture, which can be newer than announced.
    store.finish(job["id"], status, result, reviewed="b" * 40)
    assert store.reviewed("owner/repo", 12, "b" * 40) == job["id"]
    assert store.reviewed("owner/repo", 12, "a" * 40) is None
    assert store.reviewed("owner/repo", 13, "b" * 40) is None
    assert store.get(job["id"])["head"] == "a" * 40


def test_job_that_sent_nothing_does_not_mark_its_head_reviewed(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    job = store.enqueue("webhook:opened", "owner/repo", 12, 456, "a" * 40)
    store.claim()
    store.finish(job["id"], "failed", {"error": "x", "delivery": "not_sent"})
    assert store.reviewed("owner/repo", 12, "a" * 40) is None


def test_redelivery_budget_counts_only_recorded_requests_and_is_pruned(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    assert store.redelivery_due("guid-1") and store.redelivery_due("guid-1")
    for _ in range(3):
        assert store.redelivery_due("guid-1")
        store.redelivery_requested("guid-1", now=1000.0)
    assert not JobStore(tmp_path / "jobs.sqlite").redelivery_due("guid-1")
    assert store.redelivery_due("guid-2")
    # Deliveries older than the reconciliation window no longer need a budget row.
    store.redelivery_requested("guid-2", now=1000.0 + 3 * 86400)
    assert store.redelivery_due("guid-1")


@pytest.mark.parametrize("origins", [
    (), ["https://models.example"], "https://models.example", ("http://models.example",),
    ("https://models.example/v1",), ("https://user@models.example",), ("https://",),
    ("https://Models.Example",), (7,)])
def test_model_origins_must_be_a_nonempty_tuple_of_https_origins(tmp_path, origins):
    with pytest.raises(AppError):
        AppSettings(123, tmp_path / "key.pem", "webhook-secret", "api-secret",
                    {"owner/repo": 456}, tmp_path, origins)
    AppSettings(123, tmp_path / "key.pem", "webhook-secret", "api-secret",
                {"owner/repo": 456}, tmp_path, ("https://models.example:8443",))


def reply_event(action="created", *, comment=51, body="This is intentional.", thread=50,
                login="lead", kind="User", number=12, head="a" * 40, state="open"):
    comment_document = {"id": comment, "body": body, "user": {"login": login, "type": kind}}
    if thread is not None:
        comment_document["in_reply_to_id"] = thread
    return {"action": action, "installation": {"id": 456},
            "repository": {"full_name": "owner/repo"}, "comment": comment_document,
            "sender": {"login": login, "type": kind},
            "pull_request": {"number": number, "state": state, "head": {"sha": head},
                             "base": {"repo": {"full_name": "owner/repo"}}}}


def admit_reply(tmp_path, store, document, delivery="reply"):
    body, signature = signed(document)
    return admit_webhook(settings(tmp_path), store, "pull_request_review_comment", delivery,
                         signature, body)


def finish(store, status="posted"):
    job = store.claim()
    store.finish(job["id"], status, {"head_sha": job["head"]}, reviewed=job["head"])
    return job


def test_signed_reply_is_admitted_once_however_often_it_is_delivered(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite", max_pending=5)
    first = admit_reply(tmp_path, store, reply_event())
    assert first["status"] == "queued" and first["head"] == "a" * 40
    assert first["delivery"].startswith("webhook:reply:")
    assert (first["repository"], first["number"], first["installation"]) == (
        "owner/repo", 12, 456)
    # A redelivery, and a replay under a fresh unsigned delivery ID, are the same job.
    assert admit_reply(tmp_path, store, reply_event()) == first
    assert admit_reply(tmp_path, store, reply_event(), "replayed") == first
    finish(store)
    done = store.get(first["id"])
    assert admit_reply(tmp_path, store, reply_event()) == done
    # An edit that leaves the text unchanged is not new evidence.
    assert admit_reply(tmp_path, store, reply_event("edited")) == done
    edited = admit_reply(tmp_path, store, reply_event("edited", body="Edited reasoning."))
    assert edited["id"] != first["id"] and edited["status"] == "queued"
    assert admit_reply(tmp_path, store, reply_event("edited", body="Edited reasoning.")) == edited
    assert store.claim()["id"] == edited["id"] and store.claim() is None


@pytest.mark.parametrize("document", [
    reply_event(thread=None),                      # a new thread, not a reply
    reply_event("deleted"),
    reply_event(kind="Bot", login="scrutare[bot]"),  # Scrutare's own response
    reply_event(kind="Bot", login="renovate"),
    reply_event(login="helper[bot]"),
    reply_event(kind="Organization"),
    reply_event(state="closed"),
])
def test_replies_that_can_never_contest_are_ignored_after_authentication(tmp_path, document):
    store = JobStore(tmp_path / "jobs.sqlite")
    assert admit_reply(tmp_path, store, document) == {"status": "ignored"}
    assert store.claim() is None


def test_reply_edited_by_a_bot_is_ignored(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    document = reply_event("edited")
    document["sender"] = {"login": "scrutare[bot]", "type": "Bot"}
    assert admit_reply(tmp_path, store, document) == {"status": "ignored"}


@pytest.mark.parametrize("mutate", [
    lambda p: p["installation"].update(id=789),
    lambda p: p["repository"].update(full_name="other/repo"),
    lambda p: p["pull_request"].update(number=True),
    lambda p: p["pull_request"]["base"]["repo"].update(full_name="other/repo"),
    lambda p: p["pull_request"]["head"].update(sha="main"),
    lambda p: p["comment"].update(id="51"),
    lambda p: p["comment"].update(id=0),
    lambda p: p["comment"].update(in_reply_to_id="50"),
    lambda p: p["comment"].update(in_reply_to_id=True),
    lambda p: p["comment"].update(body=None),
    lambda p: p["comment"].pop("user"),
    lambda p: p.pop("comment"),
    lambda p: p.pop("sender"),
])
def test_signed_but_unauthorized_or_malformed_replies_are_refused(tmp_path, mutate):
    document = reply_event()
    mutate(document)
    store = JobStore(tmp_path / "jobs.sqlite")
    with pytest.raises(AppError):
        admit_reply(tmp_path, store, document)
    assert store.claim() is None


def test_unsigned_reply_is_never_parsed(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    body, _ = signed(reply_event())
    with pytest.raises(AppError, match="signature"):
        admit_webhook(settings(tmp_path), store, "pull_request_review_comment", "d",
                      "sha256=" + "0" * 64, body)
    assert store.claim() is None


def test_replies_coalesce_with_the_queued_job_of_their_pull_request(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite", max_pending=3)
    body, signature = signed(payload("synchronize", "b" * 40))
    pushed = admit_webhook(settings(tmp_path), store, "pull_request", "push", signature, body)
    # The queued push will capture this reply, so it needs no job of its own.
    assert admit_reply(tmp_path, store, reply_event(head="b" * 40)) == pushed
    assert store.claim()["id"] == pushed["id"]
    # A review already running may have captured before the reply: queue exactly one.
    first = admit_reply(tmp_path, store, reply_event(head="b" * 40))
    assert first["id"] != pushed["id"] and first["status"] == "queued"
    second = admit_reply(tmp_path, store, reply_event(comment=52, body="And another thing."))
    third = admit_reply(tmp_path, store, reply_event(comment=53, body="One more."))
    assert second == first and third == first
    # Another pull request has its own slot.
    other = admit_reply(tmp_path, store, reply_event(number=13))
    assert other["id"] != first["id"]
    # A new push covers the queued reply job.
    body, signature = signed(payload("synchronize", "c" * 40))
    newer = admit_webhook(settings(tmp_path), store, "pull_request", "push2", signature, body)
    assert store.get(first["id"])["status"] == "superseded"
    assert store.get(first["id"])["result"] == {"superseded_by": newer["id"]}
    assert store.get(other["id"])["status"] == "queued"


def test_replies_respect_the_admission_cap(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite", max_pending=1)
    admit_reply(tmp_path, store, reply_event())
    with pytest.raises(AppError) as full:
        admit_reply(tmp_path, store, reply_event(number=13))
    assert full.value.status == 503


def test_unchanged_is_a_terminal_status(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    job = admit_reply(tmp_path, store, reply_event())
    store.claim()
    store.finish(job["id"], "unchanged", {"reason": "nothing to reassess"})
    saved = store.get(job["id"])
    assert saved["status"] == "unchanged" and saved["reviewed"] is None
    assert store.claim() is None


def test_push_event_from_an_unlisted_repository_is_refused_before_its_body_is_read(tmp_path):
    document = payload()
    document["repository"]["full_name"] = "other/repo"
    del document["pull_request"]
    body, signature = signed(document)
    with pytest.raises(AppError) as refused:
        admit_webhook(settings(tmp_path), JobStore(tmp_path / "jobs.sqlite"), "pull_request",
                      "delivery", signature, body)
    assert refused.value.status == 403


def test_held_job_records_its_reason_and_a_later_event_for_its_head_admits_it_again(tmp_path):
    """A held head is recorded `held` with its reason, and is not reviewed twice (#111)."""
    store = JobStore(tmp_path / "jobs.sqlite")
    job = store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)
    store.claim()
    store.hold(job["id"], {"reason": "draft", "head": "a" * 40})
    held = store.get(job["id"])
    assert (held["status"], held["result"]) == ("held", {"reason": "draft", "head": "a" * 40})
    assert held["not_before"] is None and held["held_since"] is None
    # Held is not pending work: it never blocks admission and is never claimed by itself.
    assert store.claim() is None
    with pytest.raises(AppError, match="running lease"):
        store.hold(job["id"], {"reason": "draft"})
    # `ready_for_review` (or any event) announcing the same head admits the same job again.
    again = store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)
    assert (again["id"], again["status"], again["result"]) == (job["id"], "queued", None)
    store.claim()
    store.finish(job["id"], "posted", {"head_sha": "a" * 40}, reviewed="a" * 40)
    assert store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)["status"] == "posted"


def test_held_jobs_do_not_count_against_the_admission_cap(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite", max_pending=1)
    job = store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)
    store.claim()
    store.hold(job["id"], {"reason": "draft"})
    assert store.enqueue("webhook:other", "owner/repo", 13, 456, "c" * 40)["status"] == "queued"


def test_a_held_head_waiting_on_checks_is_checked_again_when_due(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    job = store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)
    store.claim(now=1000.0)
    store.hold(job["id"], {"reason": "checks_pending"}, recheck_at=1300.0, since=1000.0)
    held = store.get(job["id"])
    assert (held["status"], held["not_before"], held["held_since"]) == ("held", 1300.0, 1000.0)
    assert store.claim(now=1299.0) is None
    rechecked = store.claim(now=1300.0)
    assert (rechecked["id"], rechecked["status"]) == (job["id"], "running")
    # The hold's start is kept across rechecks and revivals, so its timeout cannot slide.
    store.hold(job["id"], {"reason": "checks_pending"}, recheck_at=1600.0, since=1300.0)
    assert store.get(job["id"])["held_since"] == 1000.0
    store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)
    assert store.get(job["id"])["held_since"] == 1000.0
    # A hold for another reason (a draft) starts no clock.
    store.claim(now=2000.0)
    store.hold(job["id"], {"reason": "draft"})
    assert store.get(job["id"])["held_since"] is None


def test_a_new_push_supersedes_a_held_head(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    held = store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)
    store.claim()
    store.hold(held["id"], {"reason": "checks_failed"})
    pushed = store.enqueue("webhook:h2", "owner/repo", 12, 456, "b" * 40)
    assert store.get(held["id"])["status"] == "superseded"
    assert store.get(held["id"])["result"] == {"superseded_by": pushed["id"]}
    assert store.get(pushed["id"])["status"] == "queued"


def test_check_suite_revival_admits_only_a_head_held_for_its_checks(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    # Nothing admitted for the head: a completed check suite creates no job.
    assert store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40,
                         held_only=True) == {"status": "ignored"}
    assert store.claim() is None
    job = store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)
    # A queued or running head is left alone.
    assert store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40,
                         held_only=True) == {"status": "ignored"}
    store.claim()
    store.hold(job["id"], {"reason": "draft"})
    # A draft is admitted again by `ready_for_review`, never by its checks.
    assert store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40,
                         held_only=True) == {"status": "ignored"}
    store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40)
    store.claim()
    store.hold(job["id"], {"reason": "checks_failed"})
    revived = store.enqueue("webhook:h1", "owner/repo", 12, 456, "a" * 40, held_only=True)
    assert (revived["id"], revived["status"]) == (job["id"], "queued")


# Holds (#111): drafts and required checks, end to end through signed admission and the
# worker, with GitHub and the review CLI replaced at their boundaries.

HOLD_CONFIG = (b"models:\n  default:\n    provider: openai\n"
               b"    base_url: https://models.example/v1\n    model: example\n")


class HoldClient:
    """GitHub as the worker sees it: one pull request, its draft state and check runs."""

    def __init__(self, config=b"", *, draft=False, head="a" * 40):
        self.config = HOLD_CONFIG + config
        self.state = {"head": head, "draft": draft, "open": True}
        self.runs = {}  # (head, name) -> [check runs]
        self.check_reads = []

    def installation_token(self, repository, installation):
        return "scoped-token"

    def head(self, repository, number, token):
        return self.state["head"]

    def pull(self, repository, number, token):
        return dict(self.state)

    def configuration(self, repository, token):
        return self.config

    def check_runs(self, repository, installation, head, names):
        self.check_reads.append((head, tuple(names)))
        return {name: list(self.runs.get((head, name), [])) for name in names}

    def check(self, head, name, status, conclusion=None):
        self.runs[(head, name)] = [{"name": name, "status": status, "conclusion": conclusion}]


class ReviewCLI:
    """The review CLI: each call reviews and posts the head current at capture."""

    def __init__(self, client):
        self.client, self.reviewed = client, []

    def __call__(self, argv, **kwargs):
        import subprocess
        head = self.client.state["head"]
        run = kwargs["cwd"] / ".scrutare" / "runs" / f"run-{len(self.reviewed)}"
        run.mkdir(parents=True)
        document = {"schema_version": 1, "scrutare_version": "2026.10.2",
                    "status": "posted", "run_dir": str(run), "head_sha": head,
                    "verdict": "approve", "rule": "no_blocking_findings",
                    "panel_status": "complete", "usage": {}, "accounting_complete": True,
                    "review": {"id": 1}}
        raw = (json.dumps(document, sort_keys=True, indent=2) + "\n").encode()
        (run / "result.json").write_bytes(raw)
        self.reviewed.append(head)
        return subprocess.CompletedProcess(argv, 0, raw, b"")


def deliver(tmp_path, store, document, event="pull_request"):
    body, signature = signed(document)
    return admit_webhook(settings(tmp_path), store, event, "delivery", signature, body)


def work(tmp_path, store, client, cli):
    from scrutare.interfaces.app_worker import work_once
    return work_once(settings(tmp_path), store, client=client, runner=cli)


def push(tmp_path, store, client, head, action="synchronize"):
    client.state["head"] = head
    return deliver(tmp_path, store, payload(action, head))


def check_suite(head, *, number=12, repository_id=7, action="completed"):
    return {"action": action, "installation": {"id": 456},
            "repository": {"full_name": "owner/repo", "id": 7},
            "check_suite": {"head_sha": head, "pull_requests": [
                {"number": number, "head": {"sha": head},
                 "base": {"repo": {"id": repository_id}}}]}}


def test_draft_pushes_are_held_and_ready_for_review_reviews_only_the_final_head(
    tmp_path, record_testsuite_property,
):
    """A draft with three pushes and then `ready_for_review` produces exactly one review,
    of the final head."""
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  review_drafts: false\n", draft=True)
    cli = ReviewCLI(client)
    jobs = []
    for action, head in (("opened", "a" * 40), ("synchronize", "b" * 40),
                         ("synchronize", "c" * 40)):
        jobs.append(push(tmp_path, store, client, head, action))
        assert work(tmp_path, store, client, cli)
        held = store.get(jobs[-1]["id"])
        assert (held["status"], held["result"]) == ("held", {"reason": "draft", "head": head})
    assert cli.reviewed == []
    record_testsuite_property("draft_pushes", len(jobs))
    record_testsuite_property("draft_reviews", len(cli.reviewed))
    # Each push replaced the held head before it, so the job table holds one waiting head.
    assert [store.get(job["id"])["status"] for job in jobs] == ["superseded", "superseded",
                                                                "held"]
    client.state["draft"] = False
    ready = deliver(tmp_path, store, payload("ready_for_review", "c" * 40))
    assert (ready["id"], ready["status"]) == (jobs[-1]["id"], "queued")
    assert work(tmp_path, store, client, cli)
    assert cli.reviewed == ["c" * 40]
    assert store.get(jobs[-1]["id"])["status"] == "posted"
    assert store.reviewed("owner/repo", 12, "c" * 40) == jobs[-1]["id"]
    # A late or repeated event for the reviewed head reviews nothing again.
    deliver(tmp_path, store, payload("ready_for_review", "c" * 40))
    assert not work(tmp_path, store, client, cli)
    assert cli.reviewed == ["c" * 40]
    record_testsuite_property("ready_reviews_after_redelivery", len(cli.reviewed))
    record_testsuite_property("only_final_revision", cli.reviewed == ["c" * 40])


def test_required_checks_hold_a_red_head_and_review_the_next_green_head(
    tmp_path, record_testsuite_property,
):
    """With `require_checks`, a red head produces no review and the next green head is
    reviewed."""
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  require_checks: [test, lint]\n")
    cli = ReviewCLI(client)
    client.check("a" * 40, "test", "completed", "failure")
    client.check("a" * 40, "lint", "completed", "success")
    red = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, cli)
    held = store.get(red["id"])
    assert held["status"] == "held"
    assert held["result"] == {"reason": "checks_failed", "head": "a" * 40,
                              "checks": {"test": "failed", "lint": "passed"}}
    assert held["not_before"] is None
    # A failed head is never reviewed: another suite completing admits it, and it is held again.
    assert deliver(tmp_path, store, check_suite("a" * 40), "check_suite")["status"] == "queued"
    assert work(tmp_path, store, client, cli)
    assert store.get(red["id"])["result"]["reason"] == "checks_failed"
    assert cli.reviewed == []
    record_testsuite_property("hold_reason", held["result"]["reason"])
    record_testsuite_property("failed_revision_reviews", len(cli.reviewed))
    client.check("b" * 40, "test", "completed", "success")
    client.check("b" * 40, "lint", "completed", "skipped")
    green = push(tmp_path, store, client, "b" * 40)
    assert work(tmp_path, store, client, cli)
    assert cli.reviewed == ["b" * 40]
    assert store.get(green["id"])["status"] == "posted"
    assert store.get(red["id"])["status"] == "superseded"
    record_testsuite_property("eligible_revision_reviews", len(cli.reviewed))
    record_testsuite_property("only_next_revision", cli.reviewed == ["b" * 40])
    assert client.check_reads == [("a" * 40, ("test", "lint"))] * 2 + [
        ("b" * 40, ("test", "lint"))]


def test_check_suite_completion_admits_a_head_held_for_pending_checks(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  require_checks: [test]\n")
    cli = ReviewCLI(client)
    client.check("a" * 40, "test", "in_progress")
    job = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, cli)
    held = store.get(job["id"])
    assert held["status"] == "held"
    assert held["result"]["reason"] == "checks_pending"
    assert held["result"]["checks"] == {"test": "pending"}
    assert held["not_before"] == held["result"]["recheck_at"]
    assert cli.reviewed == []
    client.check("a" * 40, "test", "completed", "success")
    assert deliver(tmp_path, store, check_suite("a" * 40), "check_suite") == {
        **store.get(job["id"]), "status": "queued"}
    assert work(tmp_path, store, client, cli)
    assert cli.reviewed == ["a" * 40]
    assert store.get(job["id"])["status"] == "posted"


def test_missing_or_pending_checks_time_out_instead_of_waiting_forever(tmp_path, monkeypatch):
    """Timeouts and missing checks are handled explicitly, never by waiting forever."""
    import time
    clock = [10_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  require_checks: [test]\n  checks_timeout_seconds: 600\n")
    cli = ReviewCLI(client)
    job = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, cli)
    held = store.get(job["id"])
    # No run of the named check exists yet: held as missing, checked again in 300 seconds.
    assert (held["status"], held["result"]["reason"]) == ("held", "checks_missing")
    assert held["result"]["checks"] == {"test": "missing"}
    assert held["not_before"] == 10_300.0 and held["held_since"] == 10_000.0
    clock[0] = 10_299.0
    assert not work(tmp_path, store, client, cli)
    clock[0] = 10_300.0
    client.check("a" * 40, "test", "queued")
    assert work(tmp_path, store, client, cli)
    held = store.get(job["id"])
    assert held["result"]["reason"] == "checks_pending"
    assert held["not_before"] == 10_600.0  # Never past the timeout.
    clock[0] = 10_600.0
    assert work(tmp_path, store, client, cli)
    held = store.get(job["id"])
    assert (held["status"], held["not_before"]) == ("held", None)
    assert held["result"] == {"reason": "checks_timed_out", "head": "a" * 40,
                              "checks": {"test": "pending"}, "waited_seconds": 600}
    clock[0] = 50_000.0
    assert not work(tmp_path, store, client, cli)
    # A timed-out head is admitted again when a suite completes, and its clock is kept.
    deliver(tmp_path, store, check_suite("a" * 40), "check_suite")
    assert work(tmp_path, store, client, cli)
    assert store.get(job["id"])["result"]["reason"] == "checks_timed_out"
    client.check("a" * 40, "test", "completed", "success")
    deliver(tmp_path, store, check_suite("a" * 40), "check_suite")
    assert work(tmp_path, store, client, cli)
    assert cli.reviewed == ["a" * 40]


def test_unreadable_checks_hold_the_head_with_the_reason(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  require_checks: [test]\n")
    def refused(*args):
        raise AppError("GitHub App request failed; check installation permissions")
    client.check_runs = refused
    cli = ReviewCLI(client)
    job = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, cli)
    held = store.get(job["id"])
    assert held["status"] == "held" and held["not_before"] is None
    assert held["result"] == {"reason": "checks_unreadable", "head": "a" * 40,
                              "error": "GitHub App request failed; check installation "
                                       "permissions"}
    assert cli.reviewed == []


def test_without_the_hold_settings_drafts_and_red_heads_are_reviewed_as_before(tmp_path):
    """Both settings default off: existing installations see no change until they opt in."""
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(draft=True)
    client.check("a" * 40, "test", "completed", "failure")
    def unexpected(*args):
        raise AssertionError("no hold setting is on, so nothing is read for one")
    client.pull = client.check_runs = unexpected
    cli = ReviewCLI(client)
    job = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, cli)
    assert cli.reviewed == ["a" * 40]
    assert store.get(job["id"])["status"] == "posted"


def test_performer_requests_are_never_held(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  review_drafts: false\n  require_checks: [test]\n",
                        draft=True)
    cli = ReviewCLI(client)
    job = store.enqueue("api:task", "owner/repo", 12, 456)
    assert work(tmp_path, store, client, cli)
    assert cli.reviewed == ["a" * 40]
    assert store.get(job["id"])["status"] == "posted"


def test_a_draft_the_cli_holds_is_recorded_held(tmp_path):
    """A pull request made a draft after the worker's own read is held by the CLI (exit 5)."""
    import subprocess
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  review_drafts: false\n")
    held = {"schema_version": 1, "scrutare_version": "2026.10.2", "status": "held",
            "reason": "draft", "head_sha": "a" * 40}
    def cli(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 5, json.dumps(held).encode(), b"")
    job = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, cli)
    record = store.get(job["id"])
    assert record["status"] == "held"
    assert (record["result"]["reason"], record["result"]["head"]) == ("draft", "a" * 40)
    assert store.reviewed("owner/repo", 12, "a" * 40) is None


@pytest.mark.parametrize("document", [
    check_suite("a" * 40, action="requested"),
    check_suite("a" * 40, action="rerequested"),
    # A pull request whose base is another repository (a fork's own suite).
    check_suite("a" * 40, repository_id=8),
    {**check_suite("a" * 40), "check_suite": {"head_sha": "a" * 40, "pull_requests": []}},
])
def test_check_suites_that_admit_nothing_are_ignored(tmp_path, document):
    store = JobStore(tmp_path / "jobs.sqlite")
    assert deliver(tmp_path, store, document, "check_suite") == {"status": "ignored"}
    assert store.claim() is None


def test_check_suite_events_are_authenticated_and_authorized(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    body = json.dumps(check_suite("a" * 40)).encode()
    with pytest.raises(AppError, match="signature"):
        admit_webhook(settings(tmp_path), store, "check_suite", "d", "sha256=" + "0" * 64, body)
    other = {**check_suite("a" * 40), "repository": {"full_name": "other/repo", "id": 7}}
    with pytest.raises(AppError) as refused:
        deliver(tmp_path, store, other, "check_suite")
    assert refused.value.status == 403
    with pytest.raises(AppError, match="invalid check suite event"):
        deliver(tmp_path, store, {**check_suite("a" * 40), "check_suite": {
            "head_sha": "not-a-sha", "pull_requests": []}}, "check_suite")


def test_docs_describe_every_hold_setting_reason_and_surface():
    """The configuration, App, CLI and Action docs cover what the holds record (#111)."""
    from pathlib import Path

    from scrutare.interfaces.app_worker import HOLD_REASONS
    docs = Path(__file__).resolve().parents[1] / "docs"
    config = (docs / "config.md").read_text()
    for field in ("github.review_drafts", "github.require_checks",
                  "github.checks_timeout_seconds"):
        assert f"| `{field}` |" in config
    assert "## Holds for drafts and required checks (opt-in)" in config
    app = (docs / "app.md").read_text()
    assert "| `held` |" in app and "## Holds" in app
    section = app.split("\n## Holds\n", 1)[1].split("\n## ", 1)[0]
    documented = {line.split("`")[1] for line in section.splitlines() if line.startswith("| `")}
    assert documented == set(HOLD_REASONS)
    assert "**Checks** read" in app and "**Check suite**" in app
    assert "| 5 | `github.review_drafts` is `false`" in (docs / "cli.md").read_text()
    assert "| `outputs.held` |" in (docs / "pipeline.md").read_text()


def test_a_closed_pull_request_is_not_held_waiting_on_its_checks(tmp_path):
    """A closed pull request takes the path it always took (the CLI refuses it), rather
    than being read again every few minutes until the timeout."""
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  review_drafts: false\n  require_checks: [test]\n",
                        draft=True)
    client.state["open"] = False
    client.check("a" * 40, "test", "in_progress")
    cli = ReviewCLI(client)
    job = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, cli)
    assert store.get(job["id"])["status"] != "held"
    assert client.check_reads == []


# Push bursts (#112): the quiet period and stopping superseded reviews.

def test_a_burst_of_pushes_inside_the_quiet_period_produces_one_review_of_the_last_head(
        tmp_path, monkeypatch):
    import time
    clock = [1_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  quiet_seconds: 60\n")
    cli = ReviewCLI(client)
    first = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, cli)
    waiting = store.get(first["id"])
    assert (waiting["status"], waiting["not_before"]) == ("queued", 1_060.0)
    clock[0] = 1_030.0
    second = push(tmp_path, store, client, "b" * 40)  # Restarts the wait.
    assert work(tmp_path, store, client, cli)
    assert store.get(second["id"])["not_before"] == 1_090.0
    clock[0] = 1_080.0
    third = push(tmp_path, store, client, "c" * 40)
    clock[0] = 1_089.0
    assert work(tmp_path, store, client, cli)
    assert store.get(third["id"])["not_before"] == 1_140.0
    clock[0] = 1_139.0
    assert not work(tmp_path, store, client, cli)
    assert cli.reviewed == []
    clock[0] = 1_140.0
    assert work(tmp_path, store, client, cli)
    assert cli.reviewed == ["c" * 40]
    assert [store.get(job["id"])["status"] for job in (first, second, third)] == [
        "superseded", "superseded", "posted"]


def test_the_quiet_period_applies_to_pushes_only(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  quiet_seconds: 600\n")
    cli = ReviewCLI(client)
    job = store.enqueue("api:task", "owner/repo", 12, 456)
    assert work(tmp_path, store, client, cli)
    assert cli.reviewed == ["a" * 40]
    assert store.get(job["id"])["status"] == "posted"


class StoppableCLI:
    """A review that is still running when a newer push arrives, until it is interrupted.

    It spends tokens first (its run records them, as an interrupted run does), then waits.
    The newer push is admitted from this thread, as the HTTP intake would while it runs.
    """

    def __init__(self, tmp_path, store, client, *, newer="b" * 40, posting=False,
                 newer_delivery=None, stopped_exit=3):
        import threading
        self.tmp_path, self.store, self.client = tmp_path, store, client
        self.newer, self.posting, self.newer_delivery = newer, posting, newer_delivery
        self.stopped_exit = stopped_exit
        self.interrupted = threading.Event()
        self.stop_file = None

    def interrupt(self):
        self.interrupted.set()

    def __call__(self, argv, **kwargs):
        import subprocess
        run = kwargs["cwd"] / ".scrutare" / "runs" / "run-stopped"
        run.mkdir(parents=True)
        (run / "timing.json").write_text(json.dumps({"tokens": 1234, "output_tokens": 56}))
        if self.posting:
            (run / "posting.json").write_text(json.dumps({"status": "prepared"}))
        self.stop_file = kwargs["env"].get("SCRUTARE_STOP_FILE")
        if self.newer_delivery is not None:
            self.store.enqueue(self.newer_delivery, "owner/repo", 12, 456,
                               None if self.newer_delivery.startswith("api:") else self.newer)
        else:
            push(self.tmp_path, self.store, self.client, self.newer)
        if not self.interrupted.wait(2):
            document = {"schema_version": 1, "scrutare_version": "2026.10.2",
                        "status": "posted", "run_dir": str(run), "head_sha": "a" * 40,
                        "verdict": "approve", "rule": "no_blocking_findings",
                        "panel_status": "complete", "usage": {}, "accounting_complete": True,
                        "review": {"id": 1}}
            raw = (json.dumps(document, sort_keys=True, indent=2) + "\n").encode()
            (run / "result.json").write_bytes(raw)
            (run / "posting.json").write_text(json.dumps({"status": "posted",
                                                          "head_sha": "a" * 40}))
            return subprocess.CompletedProcess(argv, 0, raw, b"")
        return subprocess.CompletedProcess(
            argv, self.stopped_exit, b"", b"scrutare: a newer push superseded this review")


@pytest.fixture
def fast_watch(monkeypatch):
    from scrutare.interfaces import app_worker
    monkeypatch.setattr(app_worker, "STOP_POLL_SECONDS", 0.01)


@pytest.mark.parametrize("stopped_exit", [3, 130])
def test_a_newer_push_stops_the_running_review_which_records_its_usage_and_posts_nothing(
        tmp_path, fast_watch, stopped_exit):
    """A stopped review records the usage it actually spent and posts nothing, and the
    newer head is queued and reviewed (#112). On Python 3.10 a stop can reach the CLI
    outside the review and exit 130; with nothing sent it is the same stop."""
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  stop_superseded: true\n")
    stoppable = StoppableCLI(tmp_path, store, client, stopped_exit=stopped_exit)
    running = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, stoppable)
    assert stoppable.interrupted.is_set()
    stop = json.loads(Path(stoppable.stop_file).read_text())
    stopped = store.get(running["id"])
    newer = store.newer_push("owner/repo", 12, running["id"])
    assert stopped["status"] == "superseded"
    assert stop == {"superseded_by": newer}
    assert stopped["result"]["superseded_by"] == newer
    assert stopped["result"]["delivery"] == "not_sent"
    assert stopped["result"]["exit_code"] == stopped_exit
    assert stopped["result"]["timing"] == {"tokens": 1234, "output_tokens": 56}
    assert store.reviewed("owner/repo", 12, "a" * 40) is None
    cli = ReviewCLI(client)
    assert work(tmp_path, store, client, cli)
    assert cli.reviewed == ["b" * 40]
    assert store.get(newer)["status"] == "posted"


def test_a_review_that_began_posting_is_never_stopped(tmp_path, fast_watch):
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(b"github:\n  stop_superseded: true\n")
    stoppable = StoppableCLI(tmp_path, store, client, posting=True)
    running = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, stoppable)
    assert not stoppable.interrupted.is_set()
    assert store.get(running["id"])["status"] == "posted"


@pytest.mark.parametrize(("config", "newer_delivery"), [
    (b"", None),  # Off by default: a newer push waits for the running review, as before.
    (b"github:\n  stop_superseded: true\n", "api:task"),
    (b"github:\n  stop_superseded: true\n", "webhook:reply:abc"),
])
def test_only_a_newer_push_stops_a_review_and_only_when_asked(tmp_path, fast_watch, config,
                                                               newer_delivery):
    store = JobStore(tmp_path / "jobs.sqlite")
    client = HoldClient(config)
    stoppable = StoppableCLI(tmp_path, store, client, newer_delivery=newer_delivery)
    running = push(tmp_path, store, client, "a" * 40, "opened")
    assert work(tmp_path, store, client, stoppable)
    assert not stoppable.interrupted.is_set()
    assert store.get(running["id"])["status"] == "posted"


def test_newer_push_names_only_a_queued_push_of_the_same_pull_request(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    running = store.enqueue("webhook:a", "owner/repo", 12, 456, "a" * 40)
    store.claim()
    assert store.newer_push("owner/repo", 12, running["id"]) is None
    store.enqueue("webhook:reply:r", "owner/repo", 12, 456, "a" * 40)
    store.enqueue("api:task", "owner/repo", 12, 456)
    store.enqueue("webhook:other", "owner/repo", 13, 456, "c" * 40)
    assert store.newer_push("owner/repo", 12, running["id"]) is None
    newer = store.enqueue("webhook:b", "owner/repo", 12, 456, "b" * 40)
    assert store.newer_push("owner/repo", 12, running["id"]) == newer["id"]


def test_recovery_ends_a_lease_left_mid_stop_as_it_ends_any_interrupted_one(tmp_path):
    """Recovery handles a stopped review the same way as an interrupted one (#112)."""
    from scrutare.interfaces.app_worker import recover_jobs
    config = settings(tmp_path)
    store = JobStore(tmp_path / "jobs.sqlite")
    jobs = []
    for name, number in (("stopping", 12), ("interrupted", 13)):
        jobs.append(store.enqueue(f"webhook:{name}", "owner/repo", number, 456, "a" * 40))
        store.claim()
    work = config.data_dir / "work" / jobs[0]["id"]
    work.mkdir(parents=True)
    (work / "stop").write_text('{"superseded_by": "newer"}')
    assert recover_jobs(config, store) == 2
    results = [store.get(job["id"]) for job in jobs]
    assert [job["status"] for job in results] == ["interrupted", "interrupted"]
    assert [job["result"]["delivery"] for job in results] == ["not_sent", "not_sent"]


def test_docs_describe_the_quiet_period_and_stopping_superseded_reviews():
    """The configuration, App and CLI docs cover push bursts (#112)."""
    docs = Path(__file__).resolve().parents[1] / "docs"
    config = (docs / "config.md").read_text()
    for field in ("github.quiet_seconds", "github.stop_superseded"):
        assert f"| `{field}` |" in config
    assert "## Push bursts (opt-in)" in config
    assert "default" in config.split("## Push bursts (opt-in)", 1)[1].split("\n## ", 1)[0]
    app = (docs / "app.md").read_text()
    assert "\n## Push bursts\n" in app and "SCRUTARE_STOP_FILE" in app
    assert "| 3 | Superseded" in (docs / "cli.md").read_text()


# Operator default strategy (#110): `SCRUTARE_APP_DEFAULT_STRATEGY` fills the strategy of a
# repository file that names none. Unset, every repository reads exactly as before.

class ConfigCLI(ReviewCLI):
    """The review CLI, keeping the configuration bytes the worker handed it."""

    def __init__(self, client):
        super().__init__(client)
        self.configs = []
        self.argvs = []

    def __call__(self, argv, **kwargs):
        self.configs.append(Path(argv[argv.index("--config") + 1]).read_bytes())
        self.argvs.append(argv)
        return super().__call__(argv, **kwargs)


def defaulted(tmp_path, strategy):
    from dataclasses import replace
    return replace(settings(tmp_path), default_strategy=strategy)


def review_with(tmp_path, client, app_settings):
    from scrutare.interfaces.app_worker import work_once
    store = JobStore(tmp_path / "jobs.sqlite")
    cli = ConfigCLI(client)
    job = push(tmp_path, store, client, "a" * 40, "opened")
    assert work_once(app_settings, store, client=client, runner=cli)
    return store.get(job["id"]), cli


def test_without_an_operator_default_the_repository_configuration_is_used_unchanged(tmp_path):
    client = HoldClient(b"rounds: {max: 2}  # kept as written\n")
    job, cli = review_with(tmp_path, client, settings(tmp_path))
    assert job["status"] == "posted"
    assert cli.configs == [client.config]
    assert "--operator-default-strategy" not in cli.argvs[0]


def test_an_operator_default_strategy_applies_when_the_repository_names_none(tmp_path):
    from scrutare.config import apply_operator_defaults, parse_config
    client = HoldClient()
    job, cli = review_with(tmp_path, client, defaulted(tmp_path, "iterative"))
    assert job["status"] == "posted"
    # The repository's file is handed over as it reads; the CLI fills the default (#171).
    assert cli.configs == [client.config]
    argv = cli.argvs[0]
    assert argv[argv.index("--operator-default-strategy") + 1] == "iterative"
    config = parse_config(apply_operator_defaults(cli.configs[0], "iterative"))
    assert (config.strategy, config.default_strategy) == ("iterative", "iterative")
    # What the CLI records as the run's resolved configuration (config.json).
    assert config.to_dict()["operator_defaults"] == {"strategy": "iterative"}


@pytest.mark.parametrize("strategy", ["panel", "iterative", "debate"])
def test_a_repository_that_sets_strategy_sees_no_change_from_the_operator_default(
        tmp_path, strategy):
    client = HoldClient(f"strategy: {strategy}\n".encode())
    job, cli = review_with(tmp_path, client, defaulted(tmp_path, "iterative"))
    assert job["status"] == "posted"
    assert cli.configs == [client.config]


def test_a_default_the_repository_settings_refuse_is_not_applied(tmp_path):
    client = HoldClient(b"context: {enabled: true}\nfindings: {evidence: v2, assessment: "
                        b"{enabled: true, tokens: 100, overrun: fallback}}\n")
    job, cli = review_with(tmp_path, client, defaulted(tmp_path, "iterative"))
    assert job["status"] == "posted"
    assert cli.configs == [client.config]


def test_an_operator_default_does_not_opt_a_repository_into_replies(tmp_path):
    """replies.enabled needs the repository itself to name strategy iterative (#171)."""
    client = HoldClient(b"replies: {enabled: true}\n")
    job, cli = review_with(tmp_path, client, defaulted(tmp_path, "iterative"))
    assert cli.configs == []
    assert job["status"] == "failed"
    assert "replies.enabled: requires strategy iterative" in job["result"]["error"]


def test_a_repository_cannot_claim_an_operator_default(tmp_path):
    client = HoldClient(b"operator_defaults: {strategy: iterative}\n")
    job, cli = review_with(tmp_path, client, defaulted(tmp_path, None))
    assert cli.configs == []
    assert job["status"] == "failed"
    assert "operator_defaults" in job["result"]["error"]


@pytest.mark.parametrize("strategy", ["fast", "", 1])
def test_operator_default_strategy_setting_is_validated(tmp_path, strategy):
    with pytest.raises(AppError):
        defaulted(tmp_path, strategy)


def test_docs_describe_the_operator_default_strategy():
    """The App, configuration and replay docs cover the operator default (#110)."""
    docs = Path(__file__).resolve().parents[1] / "docs"
    app = (docs / "app.md").read_text()
    assert "| `SCRUTARE_APP_DEFAULT_STRATEGY` |" in app
    assert "\n## Default strategy\n" in app
    section = app.split("\n## Default strategy\n", 1)[1].split("\n## ", 1)[0]
    for phrase in ("operator_defaults", "unset", "iterative-review.md"):
        assert phrase in section
    config = (docs / "config.md").read_text()
    assert "| `operator_defaults.strategy` |" in config
    assert "operator_default_strategy" in (docs / "replay.md").read_text()
