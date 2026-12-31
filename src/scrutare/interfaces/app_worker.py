"""Scoped GitHub App credentials and isolated calls to the production review CLI."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import jwt

from scrutare.config import (
    ConfigError,
    ReviewConfig,
    apply_operator_defaults,
    parse_config,
)
from scrutare.engine.github import TOKEN_FILE_VARIABLE
from scrutare.engine.preflight import PreflightError, PreflightReport, run_preflight
from scrutare.engine.session_models import NareRuntime
from scrutare.engine.stopping import STOP_FILE_VARIABLE
from scrutare.interfaces.app import (
    CHECK_SUITE_ACTIONS,
    CHECK_SUITE_EVENT,
    MAX_BODY,
    REPLY_ACTIONS,
    REPLY_DELIVERY,
    REPLY_EVENT,
    REVIEWED_ACTIONS,
    AppError,
    AppSettings,
    JobStore,
    WorkerStopping,
)
from scrutare.organization import resolve_organization

RequestFn = Callable[[str, str, str, dict[str, Any] | None], dict[str, Any]]
PreflightFn = Callable[[ReviewConfig, "AppSettings", Path], "PreflightReport | None"]
# The longest a job waits for its next preflight, however many it has failed.
PREFLIGHT_MAX_DELAY = 3600


class NoRedirect(HTTPRedirectHandler):
    """Refuse redirects before an Authorization header could cross an origin."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> None:
        raise AppError("GitHub App API redirects are refused")


def github_request(method: str, path: str, token: str, body: dict[str, Any] | None,
                   *, opener: Any = None) -> dict[str, Any]:
    """Fixed GitHub HTTPS origin; never surface tokens or remote error bodies."""
    request = Request("https://api.github.com" + path, method=method,
                      data=json.dumps(body).encode() if body is not None else None,
                      headers={"Authorization": "Bearer " + token,
                               "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28",
                               "Content-Type": "application/json"})
    try:
        transport = opener if opener is not None else build_opener(NoRedirect()).open
        with transport(request, timeout=60) as response:
            if urlsplit(response.url).netloc != "api.github.com":
                raise AppError("GitHub App response redirected outside the API")
            raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise AppError("GitHub App response is too large")
        result = json.loads(raw) if raw.strip() else {}
        if isinstance(result, list):
            return {"items": result}
        if not isinstance(result, dict):
            raise ValueError
        return result
    except AppError:
        raise
    except HTTPError as error:
        if error.code == 404:
            raise AppError("GitHub App resource was not found", 404) from None
        raise AppError("GitHub App request failed; check installation permissions") from None
    except (OSError, ValueError):
        raise AppError("GitHub App request failed; check installation permissions") from None


class GitHubAppClient:
    """Sign short-lived App JWTs, then narrow tokens to one permitted repository."""

    def __init__(self, settings: AppSettings, *, request: RequestFn = github_request):
        self.settings = settings
        self.request = request

    def _jwt(self) -> str:
        try:
            now = int(time.time())
            return jwt.encode({"iat": now - 60, "exp": now + 480,
                               "iss": str(self.settings.app_id)},
                              self.settings.private_key.read_bytes(), algorithm="RS256")
        except (OSError, ValueError, jwt.PyJWTError):
            raise AppError("cannot sign GitHub App identity; check private key") from None

    def installation_token(self, repository: str, installation: int) -> str:
        return self._token(repository, installation, {
            "contents": "read", "pull_requests": "write", "issues": "read"})

    def _token(self, repository: str, installation: int, permissions: dict[str, str]) -> str:
        self.settings.authorize(repository, 1, installation)
        result = self.request("POST", f"/app/installations/{installation}/access_tokens",
                              self._jwt(),
                              {"repositories": [repository.split("/")[1]],
                               "permissions": permissions})
        token = result.get("token")
        if not isinstance(token, str) or not token:
            raise AppError("GitHub App returned no installation token")
        return token

    def head(self, repository: str, number: int, token: str) -> str:
        """Read the pull request head a review started now would capture."""
        result = self.request("GET", f"/repos/{repository}/pulls/{number}", token, None)
        head = result.get("head")
        sha = head.get("sha") if isinstance(head, dict) else None
        if (result.get("number") != number or not isinstance(sha, str)
                or re.fullmatch(r"[0-9a-f]{40}", sha) is None):
            raise AppError("GitHub App returned invalid pull request identity")
        return sha

    def pull(self, repository: str, number: int, token: str) -> dict[str, Any]:
        """The pull request's current head, whether it is a draft and whether open (#111)."""
        result = self.request("GET", f"/repos/{repository}/pulls/{number}", token, None)
        head = result.get("head")
        sha = head.get("sha") if isinstance(head, dict) else None
        if (result.get("number") != number or not isinstance(sha, str)
                or re.fullmatch(r"[0-9a-f]{40}", sha) is None
                or type(result.get("draft")) is not bool
                or result.get("state") not in ("open", "closed")):
            raise AppError("GitHub App returned invalid pull request identity")
        return {"head": sha, "draft": result["draft"], "open": result["state"] == "open"}

    def check_runs(self, repository: str, installation: int, head: str,
                   names: tuple[str, ...]) -> dict[str, list[dict[str, Any]]]:
        """The latest check runs of each named check on one commit (#111).

        Read with a token narrowed to Checks read, asked for only here, so an installation
        that never sets `github.require_checks` needs no new permission.
        """
        if re.fullmatch(r"[0-9a-f]{40}", head) is None:
            raise AppError("invalid check run target")
        token = self._token(repository, installation, {"checks": "read"})
        found: dict[str, list[dict[str, Any]]] = {}
        for name in names:
            result = self.request(
                "GET", f"/repos/{repository}/commits/{head}/check-runs?check_name="
                + quote(name, safe="") + "&filter=latest&per_page=100", token, None)
            runs = result.get("check_runs")
            if not isinstance(runs, list) or any(
                    not isinstance(run, dict) or run.get("name") != name
                    or not isinstance(run.get("status"), str)
                    or not (run.get("conclusion") is None
                            or isinstance(run.get("conclusion"), str))
                    for run in runs):
                raise AppError("GitHub App returned invalid check runs")
            found[name] = [{"name": name, "status": run["status"],
                            "conclusion": run.get("conclusion")} for run in runs]
        return found

    def configuration(self, repository: str, token: str) -> bytes:
        """Honor maintained repository config, never attacker changes on the PR head."""
        metadata = self.request("GET", f"/repos/{repository}", token, None)
        branch = metadata.get("default_branch")
        if metadata.get("full_name") != repository or not isinstance(branch, str) or not branch:
            raise AppError("GitHub App returned invalid repository identity")
        try:
            result = self.request("GET", f"/repos/{repository}/contents/scrutare.yaml?ref="
                                  + quote(branch, safe=""), token, None)
        except AppError as error:
            if error.status != 404:
                raise
            result = {}
        if result.get("type") != "file" or result.get("encoding") != "base64":
            raise AppError("repository requires a scrutare.yaml file on its default branch")
        try:
            content = base64.b64decode("".join(result["content"].split()), validate=True)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise AppError("invalid repository configuration encoding") from None
        if len(content) > MAX_BODY:
            raise AppError("repository configuration is too large")
        return content

    def failed_deliveries(self, now: float | None = None) -> list[tuple[int, str]]:
        """List recent reviewable deliveries GitHub could not hand to this service.

        GitHub never redelivers on its own, and a redelivery keeps its delivery's GUID.
        Only transport failures and 5xx answers count: a 4xx is this service's own
        deliberate refusal. Records this code does not understand are skipped.
        """
        result = self.request("GET", "/app/hook/deliveries?per_page=100", self._jwt(), None)
        items = result.get("items")
        if not isinstance(items, list):
            raise AppError("GitHub App returned invalid delivery records")
        current = time.time() if now is None else now
        latest: dict[str, int] = {}
        delivered: set[str] = set()
        failed: set[str] = set()
        for item in items:
            try:
                guid, identity = item["guid"], item["id"]
                if not isinstance(guid, str) or not guid or type(identity) is not int:
                    continue
                age = current - datetime.fromisoformat(
                    item["delivered_at"].replace("Z", "+00:00")).timestamp()
                wanted = {"pull_request": REVIEWED_ACTIONS, REPLY_EVENT: REPLY_ACTIONS,
                          CHECK_SUITE_EVENT: CHECK_SUITE_ACTIONS}
                if (item["action"] not in wanted.get(item["event"], ())
                        or item["installation_id"] not in self.settings.installations.values()
                        or age > 86400):
                    continue
                code = item.get("status_code")
                code = code if type(code) is int else 0
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            latest[guid] = max(identity, latest.get(guid, 0))
            if item.get("status") == "OK" or 200 <= code < 300:
                delivered.add(guid)
            elif not 400 <= code < 500:
                failed.add(guid)
        return sorted((latest[guid], guid) for guid in failed - delivered)

    def redeliver(self, delivery: int) -> None:
        self.request("POST", f"/app/hook/deliveries/{delivery}/attempts", self._jwt(), None)


def reconcile(store: JobStore, client: Any) -> int:
    """Ask GitHub to resend missed deliveries; they return through signed admission."""
    requested, refused = 0, 0
    for delivery, guid in client.failed_deliveries():
        if not store.redelivery_due(guid):
            continue
        try:
            client.redeliver(delivery)
        except AppError:
            refused += 1  # One refusal must not strand the rest of this cycle.
            continue
        store.redelivery_requested(guid)
        requested += 1
    if refused:
        raise AppError(f"{refused} webhook redelivery requests failed")
    return requested


_DEFAULT_ORIGINS = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com"}


def _config_origins(config: ReviewConfig, settings: AppSettings) -> None:
    rails = [config.models.default, *(rail for _, rail in config.models.overrides)]
    for rail in rails:
        parsed = urlsplit(rail.base_url or _DEFAULT_ORIGINS[rail.provider])
        origin = f"{parsed.scheme}://{parsed.netloc}"
        # A vendor's own origin only ever receives that vendor's credential.
        foreign = any(origin == default and provider != rail.provider
                      for provider, default in _DEFAULT_ORIGINS.items())
        if parsed.scheme != "https" or origin not in settings.model_origins or foreign:
            raise AppError("repository model origin is not authorized by the App operator")


def _session_fits(config: ReviewConfig, settings: AppSettings) -> None:
    """Refuse a configured session timeout that one session could spend past the deadline.

    The longest one session may run is its timeout plus the capacity waits it may be
    credited. A job that could be killed at the deadline mid-session is refused before it
    spends or posts anything. A configuration that sets no timeout keeps its 600 seconds and
    is never refused here, as before.
    """
    seconds = config.models.session_timeout_seconds
    if seconds is None:
        return
    capacity = config.models.capacity
    credit = capacity.wait_seconds if capacity.mode != "off" and capacity.wait_seconds else 0
    if seconds + credit >= settings.job_timeout:
        raise AppError(
            f"repository models.session_timeout_seconds ({seconds:g}"
            + (f" plus {credit:g} capacity wait seconds" if credit else "")
            + f") does not fit inside the App job deadline ({settings.job_timeout} seconds); "
            "lower it or raise SCRUTARE_APP_JOB_TIMEOUT")


def app_preflight(config: ReviewConfig, settings: AppSettings,
                  nare: Path) -> PreflightReport | None:
    """The shared route preflight, sending credentials only to the operator's origins."""
    return asyncio.run(run_preflight(config, NareRuntime(nare), origins=settings.model_origins))


# A head waiting on a pending or missing required check is read again this often, until
# the repository's `github.checks_timeout_seconds` ends the wait (#111).
CHECKS_RECHECK_SECONDS = 300
# The conclusions GitHub's required status checks accept.
PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
# The CLI's exit for a draft the configuration holds.
HELD_EXIT = 5
# Every reason a held job records (docs/app.md, Holds).
HOLD_REASONS = ("draft", "checks_failed", "checks_pending", "checks_missing",
                "checks_timed_out", "checks_unreadable")


def check_states(runs: dict[str, list[dict[str, Any]]]) -> dict[str, str]:
    """Each named check as passed, failed, pending or missing; all its latest runs count."""
    states = {}
    for name, items in runs.items():
        if not items:
            states[name] = "missing"
        elif any(item["status"] != "completed" for item in items):
            states[name] = "pending"
        elif all(item["conclusion"] in PASSING_CONCLUSIONS for item in items):
            states[name] = "passed"
        else:
            states[name] = "failed"
    return states


def hold_head(store: JobStore, job: dict[str, Any], config: ReviewConfig, api: Any,
              token: str) -> bool:
    """Hold a webhook job's head without a review when the repository asks (#111).

    A draft is held until an event announces its head again (`ready_for_review`). A head
    whose named check failed is held and never reviewed; one whose checks are pending or
    missing is read again every few minutes and held as timed out at the repository's
    limit. Returns whether the job was held; nothing was started or spent either way.
    """
    state = api.pull(job["repository"], job["number"], token)
    if not state["open"]:
        # A closed pull request is never held: the CLI refuses it, as it always has.
        return False
    head = state["head"]
    if not config.github.review_drafts and state["draft"]:
        store.hold(job["id"], {"reason": "draft", "head": head})
        return True
    names = config.github.require_checks
    if not names:
        return False
    try:
        checks = check_states(api.check_runs(job["repository"], job["installation"], head,
                                             names))
    except AppError as error:
        store.hold(job["id"], {"reason": "checks_unreadable", "head": head,
                               "error": str(error)})
        return True
    if all(value == "passed" for value in checks.values()):
        return False
    if "failed" in checks.values():
        store.hold(job["id"], {"reason": "checks_failed", "head": head, "checks": checks})
        return True
    now = time.time()
    since = job["held_since"] if job.get("held_since") is not None else now
    deadline = since + config.github.checks_timeout_seconds
    if now >= deadline:
        store.hold(job["id"], {"reason": "checks_timed_out", "head": head, "checks": checks,
                               "waited_seconds": round(now - since)}, since=now)
        return True
    recheck = min(now + CHECKS_RECHECK_SECONDS, deadline)
    reason = "checks_pending" if "pending" in checks.values() else "checks_missing"
    store.hold(job["id"], {"reason": reason, "head": head, "checks": checks,
                           "recheck_at": recheck}, recheck_at=recheck, since=now)
    return True


def preflight_delay(settings: AppSettings, failures: int) -> int:
    """Seconds before a job's next preflight after this many failed ones: doubling, capped."""
    return int(min(settings.preflight_backoff * 2 ** (failures - 1), PREFLIGHT_MAX_DELAY))


# Installation tokens last one hour. Refreshing at half that leaves the CLI a valid token
# however long the job's deadline is, and an hour's margin for one failed refresh.
TOKEN_REFRESH_SECONDS = 1800.0
# After a refused refresh, try again sooner; the current token is still valid.
TOKEN_RETRY_SECONDS = 60.0
TOKEN_FILE = "gh-token"


def _write_token(path: Path, token: str) -> None:
    """Replace the job's private token file atomically, never through a link."""
    staging = path.with_name(f".{path.name}-{os.getpid()}-{threading.get_ident()}.tmp")
    descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(token.encode("ascii"))
        os.replace(staging, path)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise


class TokenRefresher:
    """Keep a review's GitHub token fresh while the CLI runs, from a background thread.

    The CLI reads the file before every GitHub call (`SCRUTARE_GH_TOKEN_FILE`), so a review
    that outlasts one installation token posts with a new one instead of failing. A refused
    refresh keeps the current token and tries again after `retry` seconds. The file is
    removed when the job ends.
    """

    def __init__(self, path: Path, fetch: Callable[[], str], *, initial: str,
                 interval: float = TOKEN_REFRESH_SECONDS, retry: float = TOKEN_RETRY_SECONDS):
        self.path, self.fetch, self.initial = path, fetch, initial
        self.interval, self.retry = interval, min(retry, interval)
        self.refreshes, self.failures = 0, 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="token-refresh", daemon=True)

    def _run(self) -> None:
        wait = self.interval
        while not self._stop.wait(wait):
            try:
                token = self.fetch()
                if not token.isascii() or not token.isprintable():
                    raise AppError("GitHub App returned an invalid installation token")
                _write_token(self.path, token)
            except (AppError, OSError):
                self.failures += 1
                wait = self.retry
                continue
            self.refreshes += 1
            wait = self.interval

    def __enter__(self) -> TokenRefresher:
        try:
            _write_token(self.path, self.initial)
        except OSError:
            self.path.unlink(missing_ok=True)
            raise
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()
        self.path.unlink(missing_ok=True)


# How often a running review checks for a newer push of its pull request (#112).
STOP_POLL_SECONDS = 2.0
STOP_FILE = "stop"


def _posting_started(runs: set[Path]) -> bool:
    """Whether any of these runs began posting a review or a threaded response."""
    return any((run / name).exists() or (run / name).is_symlink()
               for run in runs for name in ("posting.json", "reply-posting.json"))


class SupersedeWatcher:
    """Stop the running review when a newer push of its pull request is queued (#112).

    Opt-in with `github.stop_superseded`. It never stops a run that began posting: that
    review finishes, and the newer head is reviewed after it. To stop, it writes the job's
    stop file, which tells the CLI the interruption is for a newer push, then interrupts
    the CLI as the job deadline would.
    """

    def __init__(self, store: JobStore, job: dict[str, Any], runs: Path, known: set[Path],
                 stop_file: Path, interrupt: Callable[[], None]):
        self.store, self.job, self.runs, self.known = store, job, runs, known
        self.stop_file, self.interrupt = stop_file, interrupt
        self.superseded_by: str | None = None
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="supersede-watch", daemon=True)

    def _run(self) -> None:
        while not self._done.wait(STOP_POLL_SECONDS):
            try:
                newer = self.store.newer_push(self.job["repository"], self.job["number"],
                                              self.job["id"])
                if newer is None:
                    continue
                if _posting_started(_runs(self.runs) - self.known):
                    return
                _write_token(self.stop_file, json.dumps({"superseded_by": newer}))
            except (AppError, OSError, sqlite3.Error):
                continue  # A missed check is retried; the review is never stopped blind.
            self.superseded_by = newer
            self.interrupt()
            return

    def __enter__(self) -> SupersedeWatcher:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._done.set()
        self._thread.join()


def _run_timing(runs: set[Path]) -> dict[str, Any] | None:
    """The latest new run's timing record, for jobs that stopped before a CLI result."""
    for run in sorted(runs, reverse=True):
        try:
            document = json.loads((run / "timing.json").read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(document, dict):
            return document
    return None


def worker_environment(token: str) -> dict[str, str]:
    environment = {key: os.environ[key] for key in (
        "PATH", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY") if key in os.environ}
    environment.update(GH_TOKEN=token, GH_HOST="github.com", PYTHONUNBUFFERED="1")
    return environment


def _runs(root: Path) -> set[Path]:
    if not root.is_dir():
        return set()
    return {path for path in root.iterdir() if path.is_dir() and not path.name.startswith(".")}


def _replies(run: Path) -> str:
    """One run's threaded responses: any uncertain POST, else any confirmed one."""
    journal = run / "reply-posting.json"
    if not journal.exists():
        return "not_sent"
    try:
        states = {{"posted": "confirmed", "pending": "not_sent", "rejected": "not_sent",
                   "observed": "not_sent"}.get(response.get("status"), "uncertain")
                  for response in json.loads(journal.read_bytes())["responses"]}
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        return "uncertain"
    return next((state for state in ("uncertain", "confirmed") if state in states), "not_sent")


def _journal(runs: set[Path]) -> tuple[str, str | None]:
    """Read these runs' posting journals: confirmed, not_sent or uncertain, and the head.

    The head is the one whose review was or may have been sent; responses carry none.
    """
    states: set[str] = set()
    heads: set[str] = set()
    try:
        for run in runs:
            journal = run / "posting.json"
            state = "not_sent"
            if journal.exists():
                document = json.loads(journal.read_bytes())
                state = {"posted": "confirmed", "prepared": "not_sent",
                         "rejected": "not_sent"}.get(document.get("status"), "uncertain")
                if state != "not_sent" and isinstance(document.get("head_sha"), str):
                    heads.add(document["head_sha"])
            states.add(next((value for value in ("uncertain", "confirmed")
                             if value in (state, _replies(run))), "not_sent"))
        if not states:
            return "not_sent", None
        delivery = states.pop() if len(states) == 1 else "uncertain"
        return delivery, heads.pop() if len(heads) == 1 else None
    except (OSError, ValueError, AttributeError, TypeError):
        return "uncertain", None


def _repository_root(settings: AppSettings, job: dict[str, Any]) -> Path:
    return (settings.data_dir / "repositories" / hashlib.sha256(
        job["repository"].encode()).hexdigest()).absolute()


def recover_jobs(settings: AppSettings, store: JobStore) -> int:
    """End leases nothing is executing, with delivery read from the runs they left.

    One worker runs one job, so any lease it finds before claiming is an orphan from a
    restart or an unexpected worker failure.
    """
    orphans = store.running()
    for job in orphans:
        runs = _repository_root(settings, job) / ".scrutare" / "runs"
        since = (job["claimed"] or job["created"]) - 1
        try:
            delivery, head = _journal({run for run in _runs(runs)
                                       if run.stat().st_mtime >= since})
        except OSError:
            delivery, head = "uncertain", None
        store.finish(job["id"], "interrupted", {
            "error": "worker stopped during this job; inspect job artifacts",
            "delivery": delivery,
            "work_dir": str((settings.data_dir / "work" / job["id"]).absolute())},
            reviewed=head)
    return len(orphans)


def _configuration(api: Any, settings: AppSettings, repository: str,
                   token: str) -> tuple[bytes, bytes]:
    """Use one snapshot for preflight and the CLI, even if the catalog changes mid-job.

    The CLI receives the snapshot before the operator's strategy is applied and fills
    it the same way (#171), so a repository can never supply that record.
    """
    original = api.configuration(repository, token)
    if settings.org_config is not None:
        inherited = resolve_organization(settings.org_config, repository, original,
                                         posting=True, strategy=settings.default_strategy)
        return inherited.snapshot, inherited.data
    return original, apply_operator_defaults(original, settings.default_strategy)


def work_once(settings: AppSettings, store: JobStore, *, client: Any = None,
              runner: Any = subprocess.run, preflight: PreflightFn = app_preflight) -> bool:
    """Recover orphaned leases, then run at most one queued job that is due."""
    recover_jobs(settings, store)
    job = store.claim()
    if job is None:
        return False
    run_job(settings, store, job, client=client, runner=runner, preflight=preflight)
    return True


def run_job(settings: AppSettings, store: JobStore, job: dict[str, Any], *,
            client: Any = None, runner: Any = subprocess.run,
            preflight: PreflightFn = app_preflight,
            refresh_seconds: float = TOKEN_REFRESH_SECONDS) -> None:
    """Run the same installed engine; retain every job directory on success or failure."""
    root = (settings.data_dir / "work" / job["id"]).absolute()
    repository_root = _repository_root(settings, job)
    runs = repository_root / ".scrutare" / "runs"
    before: set[Path] | None = None
    code: int | None = None
    # Measured only once the CLI ran: how long it took and how often its token was renewed.
    measured: dict[str, Any] = {}

    def stop(error: str, *, interrupted: bool = False) -> None:
        # Callers decide whether to resubmit from `delivery`, never from the status alone.
        delivery, head = ("not_sent", None) if before is None else _journal(
            _runs(runs) - before)
        if code == 0 and delivery != "confirmed":
            delivery = "uncertain"
        result: dict[str, Any] = {"error": error, "delivery": delivery,
                                  "work_dir": str(root), **measured}
        if before is not None and "timing" not in result:
            timing = _run_timing(_runs(runs) - before)
            if timing is not None:
                result["timing"] = timing
        if code is not None:
            result["exit_code"] = code
        status = "interrupted" if interrupted or delivery == "uncertain" else "failed"
        # A later webhook job must not review this head again if a review may exist.
        store.finish(job["id"], status, result, reviewed=head)

    try:
        settings.authorize(job["repository"], job["number"], job["installation"])
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        repository_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        api = client if client is not None else GitHubAppClient(settings)
        token = api.installation_token(job["repository"], job["installation"])
        reply = job["delivery"].startswith(REPLY_DELIVERY)
        raw: bytes | None = None
        original = b""
        if not reply and not job["delivery"].startswith("api:"):
            # A late or redelivered event must not re-review a head already reviewed.
            prior = store.reviewed(job["repository"], job["number"],
                                   api.head(job["repository"], job["number"], token))
            if prior is not None:
                # Replies may have been coalesced into this job. Where the repository
                # answers them, it still runs, and posts only for a trusted contest.
                try:
                    original, raw = _configuration(api, settings, job["repository"], token)
                    reply = parse_config(raw).replies.enabled
                except (AppError, ConfigError):
                    reply = False
                if not reply:
                    store.finish(job["id"], "superseded", {"superseded_by": prior})
                    return
        if raw is None:
            original, raw = _configuration(api, settings, job["repository"], token)
        config = parse_config(raw)
        if reply and not config.replies.enabled:
            # Opt-in: without the setting a reply starts no review and spends nothing.
            store.finish(job["id"], "unchanged",
                         {"reason": "replies are not enabled for this repository"})
            return
        push = not reply and job["delivery"].startswith("webhook:")
        if push and config.github.quiet_seconds:
            # Opt-in (#112): start a push's review only once the pull request has been
            # quiet this long. A newer push supersedes this job, so its wait restarts.
            due = job["created"] + config.github.quiet_seconds
            if time.time() < due:
                store.defer(job["id"], due)
                return
        if (push and (not config.github.review_drafts or config.github.require_checks)
                and hold_head(store, job, config, api, token)):
            # Opt-in (#111): a performer request is never held, and a reply reassesses a
            # head already reviewed.
            return
        _config_origins(config, settings)
        _session_fits(config, settings)
        nare = os.environ.get("SCRUTARE_APP_NARE_EXECUTABLE", "nare")
        checked = False
        if config.models.preflight.enabled:
            # Opt-in, before the review CLI: a route that cannot answer starts no review,
            # charges nothing and posts nothing. The job is queued again with a backoff.
            failure: PreflightError | None = None
            try:
                report = preflight(config, settings, Path(nare))
            except PreflightError as error:
                report, failure = error.report, error
            if report is not None:
                history = store.record_preflight(job["id"], {
                    "at": round(time.time(), 3), **report.to_dict()})
                failures = sum(record["status"] == "failed" for record in history)
                if failure is not None:
                    if failures < settings.preflight_attempts:
                        store.defer(job["id"], time.time() + preflight_delay(settings, failures))
                        return
                    store.finish(job["id"], "not_started", {
                        "reason": failure.reason, "delivery": "not_sent",
                        "preflight": history, "work_dir": str(root)})
                    return
                checked = True
        config_path = root / "scrutare.yaml"
        config_path.write_bytes(original)
        environment = worker_environment(token)
        environment["HOME"] = str(root)
        token_file = root / TOKEN_FILE
        environment[TOKEN_FILE_VARIABLE] = str(token_file)
        argv = [sys.executable, "-m", "scrutare", "review", "--pr",
                f"https://github.com/{job['repository']}/pull/{job['number']}",
                "--config", str(config_path), "--nare-executable",
                nare]
        if reply:
            # The head was reviewed already. Post again only for a trusted contest.
            argv.append("--replies-only")
        if checked:
            argv.append("--skip-preflight")
        if settings.default_strategy is not None:
            argv.extend(("--operator-default-strategy", settings.default_strategy))
        if settings.whole_review_retry:
            argv.extend(("--whole-review-retry", "--expected-head",
                         api.head(job["repository"], job["number"], token)))
        known = _runs(runs)
        watcher: SupersedeWatcher | None = None
        interrupt = getattr(runner, "interrupt", None)
        if push and config.github.stop_superseded and callable(interrupt):
            stop_file = root / STOP_FILE
            stop_file.unlink(missing_ok=True)
            environment[STOP_FILE_VARIABLE] = str(stop_file)
            watcher = SupersedeWatcher(store, job, runs, known, stop_file, interrupt)
        started = time.monotonic()
        refresher = TokenRefresher(
            token_file, lambda: api.installation_token(job["repository"], job["installation"]),
            initial=token, interval=refresh_seconds)
        try:
            with refresher, watcher if watcher is not None else nullcontext():
                completed = runner(argv, cwd=repository_root, env=environment,
                                   capture_output=True, shell=False,
                                   timeout=settings.job_timeout)
        except WorkerStopping:
            store.release(job["id"])
            return
        except subprocess.TimeoutExpired as expired:
            measured.update(job_seconds=round(time.monotonic() - started, 3),
                            token_refreshes=refresher.refreshes)
            before = known
            (root / "stdout.json").write_bytes(expired.stdout or b"")
            (root / "stderr.log").write_bytes(expired.stderr or b"")
            stop("review exceeded the job deadline; inspect job artifacts", interrupted=True)
            return
        before, code = known, completed.returncode
        measured.update(job_seconds=round(time.monotonic() - started, 3),
                        token_refreshes=refresher.refreshes)
        # CLI diagnostics exclude credentials. Save both streams for failed-run inspection.
        (root / "stdout.json").write_bytes(completed.stdout)
        (root / "stderr.log").write_bytes(completed.stderr)
        if watcher is not None and watcher.superseded_by is not None and code != 0:
            # Stopped for a newer push (#112). Superseded only when the journal shows
            # nothing was sent; otherwise it is the interruption it would have been.
            delivery, _ = _journal(_runs(runs) - known)
            if delivery == "not_sent":
                superseded: dict[str, Any] = {
                    "superseded_by": watcher.superseded_by,
                    "reason": "a newer push arrived; the review was stopped before posting",
                    "delivery": delivery, "work_dir": str(root), "exit_code": code,
                    **measured}
                timing = _run_timing(_runs(runs) - known)
                if timing is not None:
                    superseded["timing"] = timing
                store.finish(job["id"], "superseded", superseded)
                return
        if code == HELD_EXIT:
            # The pull request became a draft after the worker's own read.
            try:
                held = json.loads(completed.stdout)
                if (held["status"] != "held" or held["reason"] != "draft"
                        or re.fullmatch(r"[0-9a-f]{40}", held["head_sha"]) is None):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                held = None
            if held is not None:
                store.hold(job["id"], {"reason": "draft", "head": held["head_sha"],
                                       "work_dir": str(root), **measured})
                return
        if settings.whole_review_retry and code == 3:
            delivery, _ = _journal(_runs(runs) - known)
            if delivery == "not_sent":
                store.finish(job["id"], "superseded", {
                    "reason": "PR head moved; retained attempts have no accepted answer",
                    "delivery": delivery, "work_dir": str(root)})
                return
        if code != 0:
            # Exit 130 and signal deaths are interruptions. Exit 1 covers refusals, a
            # failure after confirmed delivery and an uncertain POST alike, so the
            # posting journal, not the exit code, says whether a review was delivered.
            stopped = code == 130 or code < 0
            stop("review CLI was interrupted; inspect job artifacts" if stopped
                 else "review CLI failed; inspect job artifacts", interrupted=stopped)
            return
        # Exit 0 means the CLI confirmed delivery. An unusable document is therefore an
        # uncertain outcome for callers, never grounds for an automatic second review.
        try:
            result = json.loads(completed.stdout)
            run_dir = Path(result["run_dir"])
            if (type(result["schema_version"]) is not int or result["schema_version"] != 1
                    or result["status"] not in (("posted", "unchanged") if reply else ("posted",))
                    or (result["status"] == "unchanged") == ("review" in result)
                    or result["verdict"] not in ("approve", "changes_requested", "escalated")
                    or re.fullmatch(r"[0-9a-f]{40}", result["head_sha"]) is None
                    or not run_dir.resolve().is_relative_to(runs.resolve())
                    or (run_dir / "result.json").read_bytes() != completed.stdout):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            raise AppError("review CLI succeeded without its installed result; "
                           "inspect job artifacts") from None
        # The CLI document carries the run's timing; the job adds its own clock.
        result.update(measured)
        if result["status"] == "unchanged":
            store.finish(job["id"], "unchanged", result)
        else:
            store.finish(job["id"], "posted", result, reviewed=result["head_sha"])
    except (AppError, ConfigError) as error:
        stop(str(error))
    except (OSError, ValueError, KeyError, TypeError):
        stop("App worker failed; inspect job artifacts")
