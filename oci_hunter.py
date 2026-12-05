#!/usr/bin/env python3
"""
OCI Hunter
==========

Keeps running APPLY jobs on an existing Oracle Cloud Resource Manager stack
until the server is created, then sends a Telegram message.

Two ways to run it:

  * Normal mode (Windows PC): reads settings from .env, keeps retrying forever.
  * GitHub Actions mode: ``python oci_hunter.py --loop`` reads settings from
    environment variables and keeps hunting inside one run for up to about six
    hours, then exits so the next scheduled run can continue. It never gives up
    on its own: capacity errors, rate limits and API problems are retried. Only
    a created server ends the schedule. ``--once`` is the same mode but makes a
    single attempt, which is handy for a quick test.

What it does:
  * reads credentials from your OCI config file (normal mode) or from
    environment variables (one-shot mode)
  * finds the stack by STACK_OCID
  * creates APPLY jobs with an AUTO_APPROVED execution plan
  * waits for each job, reads its result and logs
  * retries when the failure is "Out of host capacity" (normal mode)
  * stops and reports anything else (permissions, quota, config, ...)
  * never changes the stack, its Terraform configuration, or any resource

What it never does:
  * it does not call update_stack, create_stack, delete_stack, or destroy
  * it does not cancel a running job
  * it does not write to your OCI account except creating APPLY jobs
"""

from __future__ import annotations

import argparse
import configparser
import json
import logging
import os
import random
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import oci
import requests
from dotenv import load_dotenv
from oci.resource_manager import ResourceManagerClient
from oci.resource_manager.models import (
    CreateApplyJobOperationDetails,
    CreateJobDetails,
)

# ---------------------------------------------------------------------------
# Paths and tunable settings
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
LOG_FILE = BASE_DIR / "oci_hunter.log"
LOCK_FILE = BASE_DIR / "oci_hunter.lock"
STOP_FILE = BASE_DIR / "STOP"
DONE_FILE = BASE_DIR / "DONE"
RESULT_FILE = BASE_DIR / "LAST_RESULT.txt"
STATUS_DIR = BASE_DIR / ".oci_hunter_status"
STATUS_FILE = STATUS_DIR / "last_status_at"
STATUS_SENT_MARKER = STATUS_DIR / "sent"
TELEGRAM_OFFSET_FILE = STATUS_DIR / "telegram_offset"
ATTEMPT_HISTORY_FILE = STATUS_DIR / "attempts.jsonl"

CAPACITY_RETRY_MIN_SECONDS = 5 * 60
CAPACITY_RETRY_MAX_SECONDS = 10 * 60
STATUS_INTERVAL_SECONDS = 3 * 60 * 60
STATUS_ONCE_INTERVAL_SECONDS = 6 * 60 * 60
RATE_LIMIT_BACKOFF_SECONDS = 30 * 60
JOB_POLL_SECONDS = 30

# GitHub Actions mode keeps hunting inside a single run instead of trusting the
# schedule to fire on time. GitHub's cron is best-effort and can be late or
# skipped, so one run tries every LOOP_INTERVAL_SECONDS for up to
# LOOP_BUDGET_SECONDS. A hosted runner is killed after 6 hours, so 5h45m
# leaves headroom for the final attempt to finish and the job to clean up.
LOOP_INTERVAL_SECONDS = 10 * 60
LOOP_BUDGET_SECONDS = 5 * 60 * 60 + 45 * 60

# Stop watching a single APPLY job after this long so a stuck job cannot keep
# the run from reaching its budget check and queuing the next run.
JOB_WATCH_LIMIT_SECONDS = 25 * 60

# How often to check Telegram for a status request while waiting.
TELEGRAM_POLL_SECONDS = 30

ACTIVE_JOB_STATES = ("IN_PROGRESS", "ACCEPTED", "CANCELING")
TERMINAL_JOB_STATES = {"SUCCEEDED", "FAILED", "CANCELED"}

# Phrases that mean "the data centre has no free A1 capacity right now".
# Deliberately does not match "quota" or "service limit" errors, which must
# stop the script instead of being retried forever.
CAPACITY_PATTERNS = (
    r"\bout\s+of\s+(?:host\s+|compute\s+)?capacity\b",
    r"\boutofhostcapacity\b",
    r"\binsufficient\s+(?:host\s+|compute\s+)?capacity\b",
    r"\binsufficientcapacity\b",
    r"\bnot\s+enough\s+(?:host\s+|compute\s+)?capacity\b",
    r"\bno\s+(?:available\s+)?(?:host\s+|compute\s+)?capacity\b",
    r"\bhost\s+capacity\b",
    r"\bcapacity\s+(?:is\s+|was\s+)?(?:temporarily\s+)?(?:unavailable|exhausted)\b",
    r"\bcapacity\s+(?:is\s+|was\s+)?not\s+(?:available|sufficient)\b",
)

# Attribute names that are safe and useful to show from stack resources.
SAFE_ATTRIBUTE_HINTS = (
    "display_name",
    "shape",
    "state",
    "availability_domain",
    "fault_domain",
    "ocpu",
    "memory",
    "private_ip",
    "public_ip",
    "time_created",
)

# Output names that are never shown, even if Terraform did not mark them
# sensitive. Defence in depth for the "never reveal secrets" rule.
UNSAFE_OUTPUT_HINTS = (
    "secret",
    "password",
    "passwd",
    "token",
    "private_key",
    "api_key",
    "access_key",
    "auth",
)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class StopRequested(Exception):
    """Raised when the user asks the script to stop."""


class ConfigError(Exception):
    """A setup problem that the user must fix (not retried)."""


class FatalOciError(Exception):
    """Oracle kept failing in a way we should report and stop for."""


class RateLimited(Exception):
    """Oracle returned HTTP 429; in one-shot mode we simply try next time."""


class TelegramError(Exception):
    """Telegram rejected a request or could not be reached."""


# ---------------------------------------------------------------------------
# Logging with secret redaction
# ---------------------------------------------------------------------------

_SECRETS: set[str] = set()
_stop_logged = False


def register_secret(value: str) -> None:
    """Remember a secret so it can be removed from log output."""
    if value and len(value) >= 6:
        _SECRETS.add(value)


def redact(value: Any) -> str:
    """Remove known secrets and anything that looks like a Telegram bot token."""
    result = str(value)
    for secret in _SECRETS:
        result = result.replace(secret, "***")
    # A bot token looks like 123456789:AA... (defence in depth).
    result = re.sub(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b", "<telegram-token>", result)
    # Also hide common "name = value" secret assignments that may appear in
    # Terraform error output.
    result = re.sub(
        r"(?i)\b(password|passwd|secret(?:[_-]?key)?|token|api[_-]?key|"
        r"private[_-]?key|access[_-]?key|auth[_-]?token)\b"
        r"([\"']?\s*[=:]\s*[\"']?)([^\s\"',}]+)",
        r"\1\2***",
        result,
    )
    return result


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    formatter = RedactingFormatter(
        "%(asctime)s  %(levelname)-7s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        file_handler = RotatingFileHandler(
            LOG_FILE,
            maxBytes=5_000_000,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError as exc:
        if sys.stderr is not None:
            print(f"Could not open log file {LOG_FILE}: {exc}", file=sys.stderr)

    # pythonw.exe (used for the hidden startup task) has no stderr.
    if sys.stderr is not None:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        root.addHandler(console_handler)

    # Keep third-party library logging quiet and avoid any noisy internals.
    logging.getLogger("oci").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def check_stop() -> None:
    global _stop_logged
    if STOP_FILE.exists():
        if not _stop_logged:
            _stop_logged = True
            logging.getLogger(__name__).info(
                "STOP file found. Stopping without canceling any Oracle job."
            )
        raise StopRequested("STOP file found")


def sleep_interruptible(seconds: float, step: float = 5.0) -> None:
    """Sleep, but notice a STOP file (or Ctrl+C) quickly."""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        check_stop()
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(step, remaining))


NON_CAPACITY_PATTERNS = (
    r"\bquota\w*",
    r"\bservice\s*limits?\b",
    r"\bservicelimit\w*",
    r"\blimits?\s+exceeded\b",
    r"\blimitexceeded\b",
    r"\bnot\s*authori[sz]ed",
    r"\bnot\s*authenticated\b",
    r"\bforbidden\b",
    r"\binvalid\s*parameter\b",
)


def is_capacity_error(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    # A quota or permission message can sometimes also mention capacity. Those
    # are not temporary data-centre shortages, so never retry them forever.
    if any(re.search(pattern, lowered) for pattern in NON_CAPACITY_PATTERNS):
        return False
    return any(re.search(pattern, lowered) for pattern in CAPACITY_PATTERNS)


def split_message(text: str, limit: int = 3900) -> list[str]:
    """Split a long Telegram message at line boundaries."""
    text = (text or "").strip()
    if not text:
        return []
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


def shorten(text: str, limit: int = 300) -> str:
    text = str(text).replace("\r", " ").replace("\n", " ").strip()
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def describe_exception(exc: BaseException) -> str:
    if isinstance(exc, oci.exceptions.ServiceError):
        pieces = [f"HTTP {exc.status}", f"code {exc.code}", str(exc.message)]
        if getattr(exc, "opc_request_id", None):
            pieces.append(f"request id {exc.opc_request_id}")
        return " | ".join(piece for piece in pieces if piece)
    return f"{type(exc).__name__}: {exc}"


def write_result(text: str) -> None:
    try:
        RESULT_FILE.write_text(redact(text), encoding="utf-8")
        logging.getLogger(__name__).info("Final result written to %s.", RESULT_FILE)
    except OSError as exc:
        logging.getLogger(__name__).warning("Could not write %s: %s", RESULT_FILE, exc)


# ---------------------------------------------------------------------------
# One-copy-at-a-time lock
# ---------------------------------------------------------------------------


class SingleInstance:
    """Prevent two copies from creating competing APPLY jobs."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._handle = None

    def acquire(self) -> bool:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self._path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(
                    self._handle.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
        except OSError:
            self._handle.close()
            self._handle = None
            return False
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._handle.close()
            self._handle = None


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    config_file: Path
    config_profile: str
    stack_ocid: str
    bot_token: str
    chat_id: str


def _required_env(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise ConfigError(f"{name} is missing from {ENV_FILE.name}.")
    if "replace_me" in value.lower():
        raise ConfigError(
            f"{name} still has the placeholder value in {ENV_FILE.name}. "
            "Open .env in Notepad and fill in your real value."
        )
    return value


def load_settings() -> Settings:
    if not ENV_FILE.is_file():
        raise ConfigError(
            f"{ENV_FILE.name} was not found in {BASE_DIR}. "
            "Copy .env.example to .env and fill it in."
        )

    try:
        load_dotenv(
            dotenv_path=ENV_FILE,
            override=True,
            encoding="utf-8-sig",
        )
    except Exception as exc:
        raise ConfigError(f"Could not read {ENV_FILE.name}: {exc}") from exc

    raw_config_path = _required_env("OCI_CONFIG_FILE")
    config_path = Path(os.path.expandvars(raw_config_path)).expanduser()
    if not config_path.is_absolute():
        config_path = (BASE_DIR / config_path).resolve()
    if not config_path.is_file():
        raise ConfigError(
            f"The OCI config file was not found at: {config_path}. "
            "Check OCI_CONFIG_FILE in .env."
        )

    profile = (os.getenv("OCI_CONFIG_PROFILE") or "DEFAULT").strip() or "DEFAULT"
    stack_ocid = _required_env("STACK_OCID")
    if not stack_ocid.startswith("ocid1."):
        raise ConfigError(
            "STACK_OCID does not look like an OCI OCID (it should start with 'ocid1.')."
        )

    bot_token = _required_env("TELEGRAM_BOT_TOKEN")
    chat_id = _required_env("TELEGRAM_CHAT_ID")

    return Settings(
        config_file=config_path,
        config_profile=profile,
        stack_ocid=stack_ocid,
        bot_token=bot_token,
        chat_id=chat_id,
    )


def _required_github_env(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise ConfigError(
            f"{name} is missing. Add it under GitHub repository "
            "Settings -> Secrets and variables -> Actions."
        )
    if "replace_me" in value.lower():
        raise ConfigError(
            f"{name} still has a placeholder value. Put the real value in "
            "GitHub repository Settings -> Secrets and variables -> Actions."
        )
    if "\n" in value or "\r" in value:
        raise ConfigError(f"{name} must be a single line.")
    return value


def _normalise_private_key(raw: str) -> str:
    """Turn a GitHub Secret value into a usable PEM private key."""
    key = (raw or "").strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in "\"'":
        key = key[1:-1].strip()

    # GitHub usually preserves real newlines. If the value was pasted as one
    # line with literal \n sequences, turn those into real newlines too.
    key = key.replace("\r\n", "\n").replace("\r", "\n").replace("\\n", "\n")
    if (
        "BEGIN" not in key
        or "PRIVATE KEY" not in key
        or "END" not in key
    ):
        raise ConfigError(
            "OCI_PRIVATE_KEY does not look like a PEM private key. Paste the "
            "whole file, including the BEGIN and END lines. Do not add quotes."
        )
    return key.strip() + "\n"


def load_settings_from_env(temp_dir: Path) -> Settings:
    """Read the GitHub Actions secrets and build temporary OCI credential files.

    Nothing from .env is read in this mode. The private key and config file are
    written only to a temporary directory on the runner and are removed when
    the run finishes.
    """
    user = _required_github_env("OCI_USER")
    fingerprint = _required_github_env("OCI_FINGERPRINT")
    tenancy = _required_github_env("OCI_TENANCY")
    region = _required_github_env("OCI_REGION")
    stack_ocid = _required_github_env("STACK_OCID")
    bot_token = _required_github_env("TELEGRAM_BOT_TOKEN")
    chat_id = _required_github_env("TELEGRAM_CHAT_ID")
    private_key = _normalise_private_key(os.getenv("OCI_PRIVATE_KEY") or "")

    if not user.startswith("ocid1.user."):
        raise ConfigError(
            "OCI_USER should be a user OCID starting with 'ocid1.user.'."
        )
    if not tenancy.startswith("ocid1.tenancy."):
        raise ConfigError(
            "OCI_TENANCY should be a tenancy OCID starting with 'ocid1.tenancy.'."
        )
    if not stack_ocid.startswith("ocid1.ormstack."):
        raise ConfigError(
            "STACK_OCID should be a Resource Manager stack OCID starting with "
            "'ocid1.ormstack.'."
        )
    if not re.fullmatch(r"-?\d+", chat_id):
        raise ConfigError(
            "TELEGRAM_CHAT_ID should be a number, for example 123456789. "
            "A group ID starts with a minus sign."
        )
    if ":" not in bot_token:
        raise ConfigError(
            "TELEGRAM_BOT_TOKEN does not look like a Telegram bot token."
        )

    # Make sure the token and the private key can never appear in a log line.
    register_secret(bot_token)
    register_secret(private_key)
    for line in private_key.splitlines():
        if len(line) >= 24 and "BEGIN" not in line and "END" not in line:
            register_secret(line)

    temp_dir.mkdir(parents=True, exist_ok=True)
    key_path = temp_dir / "oci_api_key.pem"
    with open(key_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(private_key)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass

    config_path = temp_dir / "oci_config"
    parser = configparser.ConfigParser(interpolation=None)
    parser["DEFAULT"] = {
        "user": user,
        "fingerprint": fingerprint,
        "tenancy": tenancy,
        "region": region,
        "key_file": str(key_path),
    }
    with open(config_path, "w", encoding="utf-8", newline="\n") as handle:
        parser.write(handle)
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        pass

    return Settings(
        config_file=config_path,
        config_profile="DEFAULT",
        stack_ocid=stack_ocid,
        bot_token=bot_token,
        chat_id=chat_id,
    )


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------


class Telegram:
    def __init__(self, token: str, chat_id: str) -> None:
        self._token = token
        self._chat_id = chat_id
        self._session = requests.Session()

    @property
    def chat_id(self) -> str:
        return self._chat_id

    def get_updates(self, offset: int | None = None) -> list[dict[str, Any]]:
        """Read new Telegram messages without a webhook.

        ``offset`` is the id of the first update to return; older updates are
        confirmed and forgotten by Telegram.
        """
        payload: dict[str, Any] = {
            "timeout": 0,
            "allowed_updates": ["message"],
        }
        if offset is not None:
            payload["offset"] = offset
        result = self._api("getUpdates", payload)
        return result or []

    def _api(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        delay = 3.0
        last_problem = "unknown error"

        for _ in range(5):
            check_stop()
            try:
                response = self._session.post(
                    url,
                    json=payload or {},
                    timeout=30,
                )
            except requests.exceptions.RequestException as exc:
                # Do not log str(exc): it can contain the request URL with token.
                last_problem = f"network error ({type(exc).__name__})"
                logging.getLogger(__name__).warning(
                    "Telegram %s failed: %s. Retrying in %d seconds.",
                    method,
                    last_problem,
                    int(delay),
                )
                sleep_interruptible(delay)
                delay = min(delay * 2, 60)
                continue

            if response.status_code == 429:
                retry_after = 10
                try:
                    info = response.json()
                    retry_after = int(
                        info.get("parameters", {}).get("retry_after", retry_after)
                    )
                except (ValueError, TypeError, AttributeError):
                    pass
                retry_after = max(1, min(retry_after, 3600))
                logging.getLogger(__name__).warning(
                    "Telegram rate limit. Waiting %d seconds.", retry_after
                )
                sleep_interruptible(retry_after)
                continue

            if response.status_code >= 500:
                last_problem = f"HTTP {response.status_code}"
                logging.getLogger(__name__).warning(
                    "Telegram temporary error %s. Retrying in %d seconds.",
                    last_problem,
                    int(delay),
                )
                sleep_interruptible(delay)
                delay = min(delay * 2, 60)
                continue

            try:
                data = response.json()
            except ValueError as exc:
                raise TelegramError(
                    f"Telegram returned HTTP {response.status_code} with an unreadable response."
                ) from exc

            if response.status_code >= 400 or not data.get("ok"):
                description = str(data.get("description") or "unknown error")
                raise TelegramError(
                    f"Telegram HTTP {response.status_code}: {description}"
                )
            return data.get("result")

        raise TelegramError(
            f"Telegram {method} failed after several tries: {last_problem}"
        )

    def validate(self) -> None:
        me = self._api("getMe")
        username = (me or {}).get("username", "unknown")
        logging.getLogger(__name__).info(
            "Telegram bot token is valid (bot @%s).", username
        )
        chat = self._api("getChat", {"chat_id": self._chat_id})
        logging.getLogger(__name__).info(
            "Telegram chat is reachable (type: %s).", (chat or {}).get("type", "unknown")
        )

    def send_message(self, text: str) -> None:
        parts = split_message(redact(text))
        for part in parts:
            self._api(
                "sendMessage",
                {
                    "chat_id": self._chat_id,
                    "text": part,
                    "disable_web_page_preview": True,
                },
            )


def safe_send(telegram: Telegram, text: str, label: str) -> bool:
    """Send a message without letting a Telegram problem stop the main work."""
    logger = logging.getLogger(__name__)
    try:
        telegram.send_message(text)
        logger.info("Sent Telegram %s message.", label)
        return True
    except StopRequested:
        raise
    except Exception as exc:
        logger.error("Could not send Telegram %s message: %s", label, exc)
        return False


class GitHubActions:
    """Small GitHub API helper used only by the one-shot GitHub mode."""

    def __init__(self) -> None:
        self.token = (os.getenv("GITHUB_TOKEN") or "").strip()
        self.repo = (os.getenv("GITHUB_REPOSITORY") or "").strip()
        self.api_url = (
            os.getenv("GITHUB_API_URL") or "https://api.github.com"
        ).rstrip("/")
        # GITHUB_WORKFLOW_REF looks like:
        #   owner/repo/.github/workflows/oci_hunter.yml@refs/heads/main
        # The disable endpoint only needs the file name.
        workflow_file = (os.getenv("GITHUB_WORKFLOW_FILE") or "").strip()
        if not workflow_file:
            workflow_ref = (os.getenv("GITHUB_WORKFLOW_REF") or "").strip()
            if "@" in workflow_ref:
                workflow_ref = workflow_ref.split("@", 1)[0]
            workflow_file = workflow_ref.rsplit("/", 1)[-1].strip()
        self.workflow_file = workflow_file or "oci_hunter.yml"
        self.running_in_actions = (
            os.getenv("GITHUB_ACTIONS") or ""
        ).strip().lower() == "true"
        self._session = requests.Session()

    @property
    def available(self) -> bool:
        return self.running_in_actions and bool(self.token and self.repo)

    @property
    def run_url(self) -> str:
        server = (os.getenv("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
        run_id = (os.getenv("GITHUB_RUN_ID") or "").strip()
        if self.repo and run_id:
            return f"{server}/{self.repo}/actions/runs/{run_id}"
        return ""

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "oci-hunter",
        }

    def _request(
        self, method: str, path: str, **kwargs: Any
    ) -> requests.Response | None:
        if not self.available:
            return None

        logger = logging.getLogger(__name__)
        url = self.api_url + path
        delay = 2.0
        for attempt in range(3):
            try:
                response = self._session.request(
                    method,
                    url,
                    headers=self._headers(),
                    timeout=20,
                    **kwargs,
                )
            except requests.exceptions.RequestException as exc:
                logger.warning(
                    "GitHub API network problem (%s). Retrying in %d seconds.",
                    type(exc).__name__,
                    int(delay),
                )
                if attempt == 2:
                    return None
                time.sleep(delay)
                delay = min(delay * 2, 10)
                continue

            if response.status_code in (500, 502, 503, 504) and attempt < 2:
                logger.warning(
                    "GitHub API temporary error HTTP %s. Retrying in %d seconds.",
                    response.status_code,
                    int(delay),
                )
                time.sleep(delay)
                delay = min(delay * 2, 10)
                continue
            return response
        return None

    def workflow_is_disabled(self) -> bool | None:
        """Return True when the workflow is disabled, None when unknown."""
        if not self.available:
            return None
        workflow_id = quote(self.workflow_file, safe="")
        response = self._request(
            "GET", f"/repos/{self.repo}/actions/workflows/{workflow_id}"
        )
        if response is None or response.status_code != 200:
            return None
        try:
            state = (response.json() or {}).get("state")
        except ValueError:
            return None
        return state == "disabled_manually"

    def dispatch_workflow(self) -> bool:
        """Queue the next run of this workflow.

        GitHub's cron is best-effort and sometimes skips a scheduled run, so
        each long run queues its own successor before it exits. A run started
        with GITHUB_TOKEN is allowed to create a workflow_dispatch run.
        """
        logger = logging.getLogger(__name__)
        if not self.available:
            logger.info(
                "Not running inside GitHub Actions, so there is no workflow to queue."
            )
            return True

        ref = (os.getenv("GITHUB_REF_NAME") or "main").strip() or "main"
        workflow_id = quote(self.workflow_file, safe="")
        response = self._request(
            "POST",
            f"/repos/{self.repo}/actions/workflows/{workflow_id}/dispatches",
            json={"ref": ref},
        )
        if response is None:
            logger.error("GitHub API did not respond while queuing the next run.")
            return False
        if response.status_code in (200, 204):
            logger.info(
                "Queued the next run of '%s' on branch '%s'.",
                self.workflow_file,
                ref,
            )
            return True

        logger.error(
            "GitHub could not queue the next run (HTTP %s). The scheduled run "
            "will still continue the hunt if the schedule fires.",
            response.status_code,
        )
        return False

    def disable_workflow(self) -> bool:
        """Disable this workflow so the schedule stops. Requires actions: write."""
        logger = logging.getLogger(__name__)
        if not self.available:
            logger.info(
                "Not running inside GitHub Actions, so there is no workflow to disable."
            )
            return True

        workflow_id = quote(self.workflow_file, safe="")
        response = self._request(
            "PUT",
            f"/repos/{self.repo}/actions/workflows/{workflow_id}/disable",
        )
        if response is None:
            logger.error("GitHub API did not respond while disabling the workflow.")
            return False
        if response.status_code in (200, 204):
            logger.info("GitHub Actions workflow '%s' is now disabled.", self.workflow_file)
            return True

        logger.error(
            "GitHub could not disable the workflow (HTTP %s). "
            "Check that the workflow has 'permissions: actions: write'.",
            response.status_code,
        )
        return False


def disable_workflow_or_warn(
    github: GitHubActions | None,
    telegram: Telegram,
    reason: str,
) -> bool:
    """Disable the GitHub workflow and tell the user if that failed."""
    logger = logging.getLogger(__name__)
    if github is None:
        return True
    if not github.available:
        logger.info("GitHub workflow disable skipped (not running on GitHub Actions).")
        return True
    if github.disable_workflow():
        logger.info("Workflow disabled after %s.", reason)
        return True

    safe_send(
        telegram,
        "⚠️ OCI Hunter could not disable its GitHub workflow automatically.\n\n"
        "Please open the repository on GitHub, go to the Actions tab, select "
        "the OCI Hunter workflow, and disable it manually.",
        "disable warning",
    )
    return False


# ---------------------------------------------------------------------------
# OCI configuration and stack lookup
# ---------------------------------------------------------------------------


def load_oci_config(settings: Settings) -> dict[str, Any]:
    try:
        config = oci.config.from_file(
            str(settings.config_file),
            settings.config_profile,
        )
    except oci.exceptions.ConfigFileNotFound as exc:
        raise ConfigError(f"The OCI config file could not be read: {exc}") from exc
    except oci.exceptions.InvalidConfig as exc:
        raise ConfigError(f"The OCI config file is invalid: {exc}") from exc
    except Exception as exc:
        raise ConfigError(
            f"Could not load the OCI config ({type(exc).__name__}: {exc})"
        ) from exc

    for key in ("key_file", "security_token_file"):
        if config.get(key):
            path = Path(os.path.expanduser(str(config[key])))
            if not path.is_absolute():
                path = (settings.config_file.parent / path).resolve()
            config[key] = str(path)

    key_file = config.get("key_file")
    if key_file and not Path(key_file).is_file():
        raise ConfigError(
            f"The key_file in the OCI config does not exist: {key_file}"
        )

    try:
        oci.config.validate_config(config)
    except Exception as exc:
        raise ConfigError(f"The OCI config is incomplete: {exc}") from exc

    region = str(config.get("region") or "").strip()
    if not region:
        raise ConfigError("The OCI config has no 'region' value.")
    if region != "ap-hyderabad-1":
        logging.getLogger(__name__).warning(
            "Your OCI config region is '%s', not 'ap-hyderabad-1'. "
            "If the stack cannot be found, change the region in %s.",
            region,
            settings.config_file,
        )
    return config


def load_stack(
    config: dict[str, Any], settings: Settings, once: bool = False
) -> tuple[Any, ResourceManagerClient]:
    client = ResourceManagerClient(config)
    logger = logging.getLogger(__name__)
    transient_failures = 0

    while True:
        check_stop()
        try:
            response = client.get_stack(settings.stack_ocid)
            return response.data, client
        except oci.exceptions.ServiceError as exc:
            if exc.status == 429:
                if once:
                    logger.warning(
                        "HTTP 429 while reading the stack. Ending this run; "
                        "the next scheduled run will try again."
                    )
                    raise RateLimited("reading the stack") from exc
                logger.warning(
                    "HTTP 429 while reading the stack. Backing off for 30 minutes."
                )
                sleep_interruptible(RATE_LIMIT_BACKOFF_SECONDS)
                continue
            if (
                exc.status is not None
                and 500 <= exc.status < 600
                and transient_failures < 5
            ):
                transient_failures += 1
                wait = min(60 * transient_failures, 300)
                logger.warning(
                    "Temporary Oracle error HTTP %s while reading the stack. "
                    "Retrying in %d seconds (%d/5).",
                    exc.status,
                    wait,
                    transient_failures,
                )
                sleep_interruptible(wait)
                continue
            raise
        except (
            oci.exceptions.RequestException,
            requests.exceptions.RequestException,
            TimeoutError,
        ) as exc:
            transient_failures += 1
            if transient_failures > 5:
                raise
            wait = min(30 * transient_failures, 180)
            logger.warning(
                "Network problem while reading the stack (%s). "
                "Retrying in %d seconds (%d/5).",
                type(exc).__name__,
                wait,
                transient_failures,
            )
            sleep_interruptible(wait)


# ---------------------------------------------------------------------------
# The hunter
# ---------------------------------------------------------------------------


class Hunter:
    def __init__(
        self,
        settings: Settings,
        client: ResourceManagerClient,
        stack: Any,
        telegram: Telegram,
        region: str,
        once: bool = False,
        github: GitHubActions | None = None,
        loop: bool = False,
        loop_interval: int = LOOP_INTERVAL_SECONDS,
        loop_budget: int = LOOP_BUDGET_SECONDS,
    ) -> None:
        self.settings = settings
        self.client = client
        self.stack = stack
        self.telegram = telegram
        self.region = region
        self.once = once
        self.github = github
        self.loop = loop
        self.loop_interval = max(60, loop_interval)
        self.loop_budget = max(self.loop_interval, loop_budget)
        self._loop_deadline: float | None = None
        self.log = logging.getLogger(__name__)
        self.attempts = 0
        self.last_status_at = time.monotonic()
        self.last_reason = ""
        self.last_rate_limit_at = 0.0
        self._job_logs_cache: dict[str, list[str]] = {}
        self._run_started_at: datetime | None = None
        self._next_attempt_at: float | None = None
        self._last_job_id = ""
        self._last_job_state = ""
        self._telegram_offset: int | None = self._load_telegram_offset()
        self._telegram_polling = True
        self._attempt_history: list[dict[str, str]] = (
            self._load_attempt_history() if loop else []
        )

        if once:
            # The restored GitHub Actions cache may contain the marker from a
            # previous run. Only a send in *this* run should create it again.
            try:
                STATUS_SENT_MARKER.unlink(missing_ok=True)
            except OSError:
                pass

    # -- low-level calls ---------------------------------------------------

    def call(self, description: str, func: Callable[..., Any], *args, **kwargs):
        """Call the OCI API, honoring 429 and retrying transient failures."""
        transient_failures = 0
        while True:
            check_stop()
            try:
                return func(*args, **kwargs)
            except oci.exceptions.ServiceError as exc:
                if exc.status == 429:
                    if self.once:
                        self.log.warning(
                            "HTTP 429 (too many requests) while trying to %s. "
                            "Ending this run; the next scheduled run will try again.",
                            description,
                        )
                        raise RateLimited(description) from exc
                    self.log.warning(
                        "HTTP 429 (too many requests) while trying to %s. "
                        "Backing off for 30 minutes.",
                        description,
                    )
                    self.notify_rate_limit()
                    sleep_interruptible(RATE_LIMIT_BACKOFF_SECONDS)
                    continue

                if exc.status is not None and 500 <= exc.status < 600:
                    transient_failures += 1
                    if transient_failures > 5:
                        raise FatalOciError(
                            f"Oracle kept returning HTTP {exc.status} while trying to "
                            f"{description}. Last message: {exc.message}"
                        ) from exc
                    wait = min(60 * transient_failures, 300)
                    self.log.warning(
                        "Temporary Oracle error HTTP %s while trying to %s. "
                        "Retrying in %d seconds (%d/5).",
                        exc.status,
                        description,
                        wait,
                        transient_failures,
                    )
                    sleep_interruptible(wait)
                    continue

                raise
            except (
                oci.exceptions.RequestException,
                requests.exceptions.RequestException,
                TimeoutError,
            ) as exc:
                transient_failures += 1
                if transient_failures > 5:
                    raise FatalOciError(
                        f"Could not reach Oracle while trying to {description} "
                        f"({type(exc).__name__})."
                    ) from exc
                wait = min(30 * transient_failures, 180)
                self.log.warning(
                    "Network problem while trying to %s (%s). "
                    "Retrying in %d seconds (%d/5).",
                    description,
                    type(exc).__name__,
                    wait,
                    transient_failures,
                )
                sleep_interruptible(wait)
                continue

    def notify_rate_limit(self) -> None:
        now = time.monotonic()
        if now - self.last_rate_limit_at < RATE_LIMIT_BACKOFF_SECONDS:
            return
        self.last_rate_limit_at = now
        safe_send(
            self.telegram,
            "⏳ Oracle asked me to slow down (HTTP 429). "
            "I will wait 30 minutes and then continue. "
            f"Attempts so far: {self.attempts}.",
            "rate-limit",
        )

    def maybe_send_status(self) -> None:
        if self.once:
            return
        if self.attempts <= 0:
            return
        now = time.monotonic()
        if now - self.last_status_at < STATUS_INTERVAL_SECONDS:
            return
        self.last_status_at = now
        text = f"⏳ Still trying. {self.attempts} attempt(s) so far."
        if self.last_reason:
            text += f"\nLast result: {self.last_reason}."
        safe_send(self.telegram, text, "progress")

    def _read_last_status_time(self) -> datetime | None:
        try:
            raw = STATUS_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not raw:
            return None
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def maybe_send_once_status(self, reason: str) -> bool:
        """Send 'still trying' at most once every 6 hours.

        GitHub Actions runs are separate machines, so the timestamp is kept in
        .oci_hunter_status/last_status_at and carried between runs by the
        workflow's Actions cache.
        """
        if not self.once:
            return False

        now = datetime.now(timezone.utc)
        last = self._read_last_status_time()
        if last is not None:
            elapsed = now - last
            if timedelta(0) <= elapsed < timedelta(
                seconds=STATUS_ONCE_INTERVAL_SECONDS
            ):
                self.log.info(
                    "Skipping 'still trying' message; the last one was sent at "
                    "%s UTC.",
                    last.strftime("%Y-%m-%d %H:%M:%S"),
                )
                return False

        try:
            STATUS_DIR.mkdir(parents=True, exist_ok=True)
            stamp = now.isoformat(timespec="seconds")
            STATUS_FILE.write_text(stamp, encoding="utf-8")
            STATUS_SENT_MARKER.write_text(stamp, encoding="utf-8")
        except OSError as exc:
            self.log.warning(
                "Could not save the status timestamp, so I will not send the "
                "message: %s",
                exc,
            )
            return False

        text = f"⏳ Still trying. {reason}"
        if self.github is not None and self.github.run_url:
            text += f"\nRun: {self.github.run_url}"
        try:
            self.telegram.send_message(text)
            self.log.info("Sent 'still trying' Telegram message.")
            return True
        except StopRequested:
            raise
        except Exception as exc:
            self.log.error("Could not send the 'still trying' message: %s", exc)
            return False

    # -- Telegram status requests ------------------------------------------

    def _load_telegram_offset(self) -> int | None:
        try:
            raw = TELEGRAM_OFFSET_FILE.read_text(encoding="utf-8").strip()
            return int(raw)
        except (OSError, ValueError):
            return None

    def _load_attempt_history(self) -> list[dict[str, str]]:
        try:
            raw = ATTEMPT_HISTORY_FILE.read_text(encoding="utf-8")
        except OSError:
            return []
        history: list[dict[str, str]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("at") and item.get("result"):
                history.append(
                    {"at": str(item["at"]), "result": str(item["result"])}
                )
        return history[-20:]

    def _record_attempt(self, result: str) -> None:
        if not self.loop:
            return
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._attempt_history.append({"at": stamp, "result": result})
        self._attempt_history = self._attempt_history[-20:]
        try:
            STATUS_DIR.mkdir(parents=True, exist_ok=True)
            lines = [json.dumps(item) for item in self._attempt_history]
            ATTEMPT_HISTORY_FILE.write_text(
                "\n".join(lines) + "\n", encoding="utf-8"
            )
        except OSError as exc:
            self.log.warning("Could not save the attempt history: %s", exc)

    def _save_telegram_offset(self) -> None:
        if self._telegram_offset is None:
            return
        try:
            STATUS_DIR.mkdir(parents=True, exist_ok=True)
            TELEGRAM_OFFSET_FILE.write_text(
                str(self._telegram_offset), encoding="utf-8"
            )
        except OSError as exc:
            self.log.warning("Could not save the Telegram offset: %s", exc)

    def build_status_message(self) -> str:
        now = datetime.now(timezone.utc)
        lines = ["🔎 OCI Hunter status", "", f"Stack: {self.stack.display_name}"]
        if self._run_started_at is not None:
            minutes = int((now - self._run_started_at).total_seconds() // 60)
            lines.append(f"Running for: {minutes} minute(s)")
        lines.append(f"Attempts this run: {self.attempts}")
        lines.append(f"Last result: {self.last_reason or 'no attempt finished yet'}")
        if self._last_job_id:
            lines.append(f"Last job: {self._last_job_id} ({self._last_job_state})")
        if self._attempt_history:
            lines.append("")
            lines.append("Recent attempts:")
            for item in self._attempt_history[-6:]:
                lines.append(f"  {item['at'][11:16]} UTC — {item['result']}")
        if self._next_attempt_at is not None:
            wait = int((self._next_attempt_at - time.monotonic()) // 60)
            if wait >= 0:
                lines.append(f"Next attempt: in about {max(1, wait)} minute(s)")
        run_url = self.github.run_url if self.github is not None else ""
        if run_url:
            lines.append(f"Run: {run_url}")
        lines.append("")
        lines.append("I am still hunting. I will message you when the server exists.")
        return "\n".join(lines)

    def poll_telegram(self) -> None:
        """Answer a status request sent to the bot.

        Only the configured chat is answered, so a stranger who finds the bot
        cannot ask it anything.
        """
        if not (self.once and self.loop) or not self._telegram_polling:
            return

        first_poll = self._telegram_offset is None
        try:
            updates = self.telegram.get_updates(self._telegram_offset)
        except StopRequested:
            raise
        except Exception as exc:
            text = str(exc).lower()
            if "409" in text or "conflict" in text or "webhook" in text:
                self._telegram_polling = False
                self.log.warning(
                    "Telegram has a webhook set, so status requests cannot be "
                    "read. Remove the webhook to use them."
                )
            else:
                self.log.warning("Could not read Telegram messages: %s", exc)
            return

        # On the first poll of a run, ignore messages older than an hour so an
        # old backlog does not cause a burst of replies.
        cutoff = time.time() - 3600 if first_poll else None
        for update in updates:
            update_id = int(update.get("update_id") or 0)
            if update_id:
                self._telegram_offset = update_id + 1
            message = update.get("message") or {}
            chat = message.get("chat") or {}
            if str(chat.get("id")) != str(self.telegram.chat_id):
                continue
            if not (message.get("text") or "").strip():
                continue
            if cutoff is not None and float(message.get("date") or 0) < cutoff:
                continue
            try:
                self.telegram.send_message(self.build_status_message())
                self.log.info("Sent a Telegram status reply.")
            except StopRequested:
                raise
            except Exception as exc:
                self.log.error("Could not send the Telegram status reply: %s", exc)

        if updates:
            self._save_telegram_offset()

    def _wait_between_attempts(self, seconds: int) -> None:
        """Wait, checking Telegram now and then for a status request."""
        end = time.monotonic() + seconds
        self._next_attempt_at = end
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            sleep_interruptible(min(TELEGRAM_POLL_SECONDS, remaining))
            self.poll_telegram()
        self._next_attempt_at = None

    # -- jobs --------------------------------------------------------------

    def find_active_job(self):
        """Return the newest running job on the stack, or None."""
        found = []
        for state in ACTIVE_JOB_STATES:
            response = self.call(
                f"list {state} jobs",
                self.client.list_jobs,
                stack_id=self.stack.id,
                lifecycle_state=state,
            )
            found.extend(response.data or [])

        if not found:
            return None

        def created_key(job):
            return job.time_created or datetime.min.replace(tzinfo=timezone.utc)

        found.sort(key=created_key, reverse=True)
        newest = found[0]
        return self.call("read job details", self.client.get_job, newest.id).data

    def create_apply_job(self):
        display_name = "oci-hunter APPLY " + datetime.now().strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        details = CreateJobDetails(
            stack_id=self.stack.id,
            display_name=display_name,
            operation="APPLY",
            job_operation_details=CreateApplyJobOperationDetails(
                execution_plan_strategy="AUTO_APPROVED",
            ),
        )
        job = self.call("create APPLY job", self.client.create_job, details).data
        self.log.info(
            "Created APPLY job %s (state %s).", job.id, job.lifecycle_state
        )
        return job

    @staticmethod
    def _is_already_running_error(exc: oci.exceptions.ServiceError) -> bool:
        """True when Oracle says another job is already running on the stack."""
        return exc.status == 409 or "already running" in (
            exc.message or ""
        ).lower()

    def wait_for_job(self, job_id: str, max_wait_seconds: int | None = None):
        started = time.monotonic()
        last_state = None
        while True:
            job = self.call("read job", self.client.get_job, job_id).data
            if job.lifecycle_state != last_state:
                self.log.info(
                    "Job %s is now %s.", job.id, job.lifecycle_state
                )
                last_state = job.lifecycle_state

            if job.lifecycle_state in TERMINAL_JOB_STATES:
                return job

            if (
                max_wait_seconds is not None
                and time.monotonic() - started >= max_wait_seconds
            ):
                self.log.warning(
                    "Job %s is still %s after %d minutes. I will stop watching "
                    "it for now and check again on the next attempt.",
                    job.id,
                    job.lifecycle_state,
                    max_wait_seconds // 60,
                )
                return job

            self.maybe_send_status()
            self.poll_telegram()
            sleep_interruptible(JOB_POLL_SECONDS)

    # -- failure information ----------------------------------------------

    def read_job_logs(self, job_id: str) -> list[str]:
        if job_id in self._job_logs_cache:
            return self._job_logs_cache[job_id]

        try:
            entries = self.call(
                "read job logs",
                self.client.get_job_logs,
                job_id,
                sort_order="DESC",
                limit=1000,
            ).data or []
        except StopRequested:
            raise
        except RateLimited:
            raise
        except Exception as exc:
            self.log.warning(
                "Could not read the job logs: %s", describe_exception(exc)
            )
            self._job_logs_cache[job_id] = []
            return []

        messages: list[str] = []
        for entry in reversed(entries):
            message = (entry.message or "").strip()
            if message:
                messages.append(f"{entry.level or 'INFO'}: {message}")

        self._job_logs_cache[job_id] = messages
        return messages

    def failure_context(self, job) -> tuple[str, str]:
        """Return (text used to classify the error, text to show the user)."""
        details = getattr(job, "failure_details", None)
        detail_lines = []
        if details:
            if getattr(details, "code", None):
                detail_lines.append(f"Error code: {details.code}")
            if getattr(details, "message", None):
                detail_lines.append(f"Error message: {details.message}")

        logs = self.read_job_logs(job.id)
        detection_text = "\n".join(detail_lines + logs)

        relevant = [
            line
            for line in logs
            if re.search(
                r"error|fail|denied|not authori[sz]ed|quota|capacity|"
                r"exception|forbidden|limit",
                line,
                re.IGNORECASE,
            )
        ]
        if not relevant:
            relevant = logs[-20:]

        shown_lines = list(detail_lines)
        if relevant:
            shown_lines.append("")
            shown_lines.append("Relevant job log lines:")
            shown_lines.extend(relevant[-60:])

        shown = "\n".join(shown_lines).strip() or "No error details were available."
        if len(shown) > 12_000:
            shown = shown[:12_000] + "\n... (shortened)"
        return detection_text, shown

    # -- success information ----------------------------------------------

    def _pages(
        self,
        description: str,
        func: Callable[..., Any],
        **kwargs: Any,
    ) -> list[Any]:
        items: list[Any] = []
        page = None
        while True:
            call_kwargs = dict(kwargs)
            if page:
                call_kwargs["page"] = page
            response = self.call(description, func, **call_kwargs)
            data = response.data
            page_items = getattr(data, "items", None)
            if page_items is None:
                items.extend(data or [])
                return items
            items.extend(page_items or [])
            headers = response.headers or {}
            page = (
                headers.get("opc-next-page")
                or headers.get("Opc-Next-Page")
                or headers.get("OPC-NEXT-PAGE")
            )
            if not page:
                return items

    def list_stack_resources(self) -> list[Any]:
        try:
            return self._pages(
                "list stack resources",
                self.client.list_stack_associated_resources,
                stack_id=self.stack.id,
            )
        except StopRequested:
            raise
        except Exception as exc:
            self.log.warning(
                "Could not read stack resources: %s", describe_exception(exc)
            )
            return []

    def list_job_resources(self, job_id: str) -> list[Any]:
        try:
            return self._pages(
                "list job resources",
                self.client.list_job_associated_resources,
                job_id=job_id,
            )
        except StopRequested:
            raise
        except Exception as exc:
            self.log.warning(
                "Could not read job resources: %s", describe_exception(exc)
            )
            return []

    @staticmethod
    def is_instance(resource: Any) -> bool:
        return "oci_core_instance" in str(
            getattr(resource, "resource_type", "") or ""
        ).lower()

    def get_stack_outputs(self) -> dict[str, Any]:
        """Best-effort read of the Terraform outputs. Never blocks success."""
        try:
            response = self.call(
                "read stack Terraform state",
                self.client.get_stack_tf_state,
                self.stack.id,
            )
        except StopRequested:
            raise
        except Exception as exc:
            self.log.warning(
                "Could not read stack outputs: %s", describe_exception(exc)
            )
            return {}

        try:
            raw = response.data
            if hasattr(raw, "content"):
                raw = raw.content
            if not raw:
                return {}
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            state = json.loads(raw)
            outputs = state.get("outputs") or {}
            return outputs if isinstance(outputs, dict) else {}
        except (ValueError, TypeError, AttributeError) as exc:
            self.log.warning("Could not parse stack outputs: %s", exc)
            return {}

    @staticmethod
    def attribute(attributes: dict[str, Any] | None, *names: str) -> str | None:
        lowered = {
            str(key).lower(): value for key, value in (attributes or {}).items()
        }
        for name in names:
            value = lowered.get(name.lower())
            if value not in (None, ""):
                return str(value)
        return None

    def instance_lines(self, resource: Any) -> list[str]:
        attributes = getattr(resource, "attributes", None) or {}
        display_name = (
            self.attribute(attributes, "display_name")
            or getattr(resource, "resource_name", None)
            or "instance"
        )
        lines = [f"• {display_name}"]

        for key in sorted(attributes, key=str):
            lower = str(key).lower()
            if not any(hint in lower for hint in SAFE_ATTRIBUTE_HINTS):
                continue
            value = str(attributes[key]).strip()
            if not value or value.lower() in ("null", "none"):
                continue
            lines.append(f"  {key}: {shorten(value)}")

        if getattr(resource, "resource_id", None):
            lines.append(f"  OCID: {resource.resource_id}")
        if getattr(resource, "region", None):
            lines.append(f"  Region: {resource.region}")

        return lines

    def output_lines(self, outputs: dict[str, Any]) -> list[str]:
        lines = []
        for name in sorted(outputs):
            lowered_name = str(name).lower()
            if any(hint in lowered_name for hint in UNSAFE_OUTPUT_HINTS):
                continue
            info = outputs[name]
            if not isinstance(info, dict) or info.get("sensitive"):
                continue
            value = info.get("value")
            if value is None:
                continue
            if not isinstance(value, str):
                try:
                    value = json.dumps(value, ensure_ascii=False)
                except (TypeError, ValueError):
                    value = str(value)
            lines.append(f"• {name} = {shorten(value)}")
            if len(lines) >= 25:
                break
        return lines

    def build_success_message(self, job) -> str:
        resources = self.list_stack_resources()
        instances = [r for r in resources if self.is_instance(r)]

        if not instances:
            instances = [
                r
                for r in self.list_job_resources(job.id)
                if self.is_instance(r)
            ]

        lines = [
            "✅ SUCCESS — your Oracle server has been created!",
            "",
            f"Stack: {self.stack.display_name}",
            f"Job: {job.id}",
            f"Attempts: {self.attempts}",
            "",
        ]

        if instances:
            lines.append("Instance details from the stack:")
            for resource in instances:
                lines.extend(self.instance_lines(resource))
                lines.append("")
        else:
            lines.append(
                "The Apply job succeeded, but I could not find an instance in the "
                "stack resources. Please check the OCI Console."
            )
            lines.append("")

        outputs = self.get_stack_outputs()
        output_lines = self.output_lines(outputs)
        if output_lines:
            lines.append("Stack outputs:")
            lines.extend(output_lines)
            lines.append("")

        lines.append(
            "If no public IP is shown above, that is normal at this stage. "
            "You can attach one later in the OCI Console."
        )
        if self.once:
            lines.append("")
            lines.append(
                "I will now disable this GitHub Actions workflow so it does not "
                "run again."
            )
        return "\n".join(lines).strip()

    def handle_success(self, job) -> int:
        message = self.build_success_message(job)
        write_result(message)
        sent = safe_send(self.telegram, message, "success")
        if not sent:
            self.log.error(
                "The server was created, but the Telegram success message could "
                "not be delivered. The details are saved in %s.",
                RESULT_FILE.name,
            )
        try:
            if self.once:
                self.log.info(
                    "The GitHub runner is temporary, so no %s file is needed.",
                    DONE_FILE.name,
                )
            else:
                DONE_FILE.write_text(
                    datetime.now().astimezone().isoformat(timespec="seconds"),
                    encoding="utf-8",
                )
                self.log.info(
                    "Wrote %s so the startup task will not run the hunt again.",
                    DONE_FILE.name,
                )
        except OSError as exc:
            self.log.warning("Could not write %s: %s", DONE_FILE, exc)
        self.log.info(
            "SUCCESS: apply job %s succeeded after %d attempt(s). Exiting.",
            job.id,
            self.attempts,
        )
        if self.once:
            if sent:
                disable_workflow_or_warn(self.github, self.telegram, "success")
            else:
                self.log.error(
                    "The success message was not delivered, so the GitHub "
                    "workflow is being left enabled. The next run can try to "
                    "notify you again."
                )
        return 0

    def fail(self, text: str) -> None:
        text = redact(text)
        write_result(text)
        safe_send(self.telegram, text, "failure")
        self.log.error("Stopped because of a non-retryable problem.")

    def report_problem(self, text: str) -> None:
        """Report a problem without ever stopping the schedule.

        The message is throttled to once every 6 hours so a broken setting does
        not flood Telegram, but the hunt keeps going either way.
        """
        text = redact(text)
        write_result(text)
        self.log.error(text)
        self.maybe_send_once_status(text)

    # -- main loop ---------------------------------------------------------

    def run(self) -> int:
        return self._run_with_errors(self._run)

    def run_once(self) -> int:
        action = self._run_loop if self.loop else self._run_once
        return self._run_with_errors(action)

    def _run_with_errors(self, action: Callable[[], int]) -> int:
        try:
            return action()
        except StopRequested:
            self.log.info(
                "Stopped by request. No Oracle job was canceled; any job that was "
                "already running will finish in Oracle Cloud on its own."
            )
            return 0
        except KeyboardInterrupt:
            self.log.info(
                "Stopped with Ctrl+C. No Oracle job was canceled; any job that was "
                "already running will finish in Oracle Cloud on its own."
            )
            return 0
        except RateLimited as exc:
            self.log.warning(
                "Oracle rate limit while trying to %s. Ending this run; the next "
                "scheduled run will try again.",
                exc,
            )
            if self.once:
                self.maybe_send_once_status(
                    "Oracle asked me to slow down (HTTP 429). I will check again "
                    "on the next scheduled run."
                )
            return 0
        except FatalOciError as exc:
            hint = (
                "The GitHub workflow stays enabled, so the next run will try "
                "again. Check the run log if this keeps happening."
                if self.once
                else "Check the log, then start the script again."
            )
            self.fail(
                "❌ OCI Hunter stopped because Oracle could not complete an API call.\n\n"
                f"{exc}\n\n"
                "This is usually a temporary Oracle problem or an internet problem. "
                f"{hint}"
            )
            return 1
        except oci.exceptions.ServiceError as exc:
            hint = (
                "This is not a capacity problem, so I did not retry this time. "
                "The GitHub workflow stays enabled and the hunt continues."
                if self.once
                else "This is not a capacity problem, so I did not retry."
            )
            self.fail(
                "❌ OCI Hunter stopped because Oracle rejected an API request.\n\n"
                f"{describe_exception(exc)}\n\n"
                "Common causes: wrong STACK_OCID, the stack is not in "
                "ap-hyderabad-1, or the API key does not have permission. "
                f"{hint}"
            )
            return 1
        except Exception as exc:
            self.log.exception("Unexpected error")
            hint = (
                "See the GitHub run log for the full traceback."
                if self.once
                else "See oci_hunter.log for the full traceback."
            )
            self.fail(
                "❌ OCI Hunter stopped because of an unexpected error.\n\n"
                f"{type(exc).__name__}: {exc}\n\n"
                f"{hint}"
            )
            return 1

    def _run(self) -> int:
        self.log.info("=" * 72)
        self.log.info(
            "OCI Hunter running. Stack '%s' (%s), region %s.",
            self.stack.display_name,
            self.stack.id,
            self.region,
        )

        while True:
            self.maybe_send_status()

            job = self.find_active_job()

            if job is None:
                self.attempts += 1
                self.log.info(
                    "Attempt %d: creating an APPLY job with AUTO_APPROVED plan.",
                    self.attempts,
                )
                try:
                    job = self.create_apply_job()
                except oci.exceptions.ServiceError as exc:
                    if self._is_already_running_error(exc):
                        self.attempts -= 1
                        self.log.warning(
                            "Another job started at the same time. "
                            "Waiting for it instead of creating a new one."
                        )
                        sleep_interruptible(30)
                        continue
                    raise
            else:
                self.log.info(
                    "Found existing job %s (state %s, operation %s). "
                    "Waiting for it instead of starting another one.",
                    job.id,
                    job.lifecycle_state,
                    job.operation,
                )
                if job.operation == "APPLY":
                    self.attempts += 1

            job = self.wait_for_job(job.id)
            self.log.info(
                "Job %s finished with state %s.", job.id, job.lifecycle_state
            )

            if job.operation != "APPLY":
                self.log.info(
                    "The finished job was not an APPLY job, so I will now create "
                    "the APPLY job I need."
                )
                continue

            if job.lifecycle_state == "SUCCEEDED":
                return self.handle_success(job)

            if job.lifecycle_state == "CANCELED":
                details = getattr(job, "cancellation_details", None)
                reason = getattr(details, "message", None) if details else None
                text = (
                    "⚠️ OCI Hunter stopped: the Apply job was canceled.\n\n"
                    f"Stack: {self.stack.display_name}\n"
                    f"Job: {job.id}\n"
                    f"Attempts: {self.attempts}\n"
                )
                if reason:
                    text += f"Reason: {reason}\n"
                text += (
                    "\nI did not retry a canceled job. Start the script again "
                    "if you want to keep trying."
                )
                self.fail(text)
                return 1

            detection_text, shown_error = self.failure_context(job)

            if is_capacity_error(detection_text):
                self.last_reason = "out of host capacity"
                delay = random.uniform(
                    CAPACITY_RETRY_MIN_SECONDS,
                    CAPACITY_RETRY_MAX_SECONDS,
                )
                next_time = datetime.now() + timedelta(seconds=delay)
                self.log.info(
                    "Capacity is full. Retrying in %.1f minutes (around %s).",
                    delay / 60,
                    next_time.strftime("%H:%M"),
                )
                self.maybe_send_status()
                sleep_interruptible(delay)
                continue

            self.fail(
                "❌ OCI Hunter stopped: the Apply job failed for a reason that "
                "is not host capacity.\n\n"
                f"Stack: {self.stack.display_name}\n"
                f"Job: {job.id}\n"
                f"State: {job.lifecycle_state}\n"
                f"Attempts: {self.attempts}\n\n"
                f"{shown_error}\n\n"
                "I did not retry. Fix the problem, then start the script again."
            )
            return 1

    ATTEMPT_SUCCESS = "success"
    ATTEMPT_RETRY = "retry"
    ATTEMPT_RATE_LIMITED = "rate_limited"
    ATTEMPT_FAILED = "failed"

    def stop_if_server_exists(self) -> bool:
        """Stop the hunt when the stack already contains a server.

        A run that finishes just after a success can leave one more scheduled
        run queued. That run must not create a second instance, so it checks the
        stack first and ends the schedule instead.
        """
        if not self.once:
            return False

        instance = None
        for resource in self.list_stack_resources():
            if not self.is_instance(resource):
                continue
            state = str(getattr(resource, "lifecycle_state", "") or "").upper()
            if state in ("TERMINATED", "TERMINATING", "DELETED", "DELETING"):
                continue
            instance = resource
            break
        if instance is None:
            return False

        name = getattr(instance, "display_name", None) or "unnamed"
        state = getattr(instance, "lifecycle_state", None) or "unknown"
        self.last_reason = "server already exists"
        self.log.info(
            "The stack already contains instance '%s' (state %s). There is "
            "nothing left to create, so the hunt is complete.",
            name,
            state,
        )
        text = (
            "✅ OCI Hunter: the stack already has a server, so the hunt is "
            "complete.\n\n"
            f"Stack: {self.stack.display_name}\n"
            f"Instance: {name}\n"
            f"State: {state}\n\n"
            "I am disabling the GitHub workflow so no extra instance is created."
        )
        write_result(text)
        safe_send(self.telegram, text, "already created")
        disable_workflow_or_warn(self.github, self.telegram, "an existing instance")
        return True

    def _attempt_once(self) -> str:
        """Make one APPLY attempt and return what happened.

        ``ATTEMPT_SUCCESS`` means the server exists. ``ATTEMPT_RETRY`` means the
        next attempt may work (capacity, a job already running, a canceled job).
        ``ATTEMPT_RATE_LIMITED`` means Oracle asked us to slow down.
        ``ATTEMPT_FAILED`` means the job failed for another reason; the hunt
        still continues, because only a created server should stop it.
        """
        try:
            self.last_reason = ""
            return self._attempt_once_inner()
        except RateLimited:
            self.last_reason = "Oracle rate limit (HTTP 429)"
            return self.ATTEMPT_RATE_LIMITED

    def _attempt_once_inner(self) -> str:
        if self.stop_if_server_exists():
            return self.ATTEMPT_SUCCESS

        wait_limit = JOB_WATCH_LIMIT_SECONDS if self.loop else None
        if wait_limit is not None and self._loop_deadline is not None:
            remaining = int(self._loop_deadline - time.monotonic())
            wait_limit = max(60, min(wait_limit, remaining))
        job = self.find_active_job()
        if job is not None:
            if not self.loop:
                self.last_reason = "waiting for an existing job"
                self.log.info(
                    "A job is already running on the stack (job %s, state %s, "
                    "operation %s). Skipping this run; the next scheduled run "
                    "will check again.",
                    job.id,
                    job.lifecycle_state,
                    job.operation,
                )
                return self.ATTEMPT_RETRY
            self.log.info(
                "A job is already running on the stack (job %s, state %s, "
                "operation %s). Waiting for it instead of starting another one.",
                job.id,
                job.lifecycle_state,
                job.operation,
            )
            self.last_reason = "waiting for an existing job"
            job = self.wait_for_job(job.id, wait_limit)
        else:
            self.attempts += 1
            self.log.info(
                "Attempt %d: creating an APPLY job with AUTO_APPROVED plan.",
                self.attempts,
            )
            try:
                job = self.create_apply_job()
            except oci.exceptions.ServiceError as exc:
                if self._is_already_running_error(exc):
                    self.attempts -= 1
                    self.log.info(
                        "Another job started at the same time. Skipping this "
                        "attempt; the next one will check again."
                    )
                    self.last_reason = "another job started at the same time"
                    return self.ATTEMPT_RETRY
                raise
            job = self.wait_for_job(job.id, wait_limit)

        self._last_job_id = job.id
        self._last_job_state = job.lifecycle_state

        if job.lifecycle_state not in TERMINAL_JOB_STATES:
            self.last_reason = "still waiting for the running APPLY job"
            self.log.info(
                "Job %s is still %s. The next attempt will check it again.",
                job.id,
                job.lifecycle_state,
            )
            return self.ATTEMPT_RETRY

        self.log.info(
            "Job %s finished with state %s.", job.id, job.lifecycle_state
        )

        if job.lifecycle_state == "SUCCEEDED":
            self.last_reason = "server created"
            self.handle_success(job)
            return self.ATTEMPT_SUCCESS

        if job.lifecycle_state == "CANCELED":
            self.last_reason = "apply job canceled"
            details = getattr(job, "cancellation_details", None)
            reason = getattr(details, "message", None) if details else None
            text = (
                "⚠️ OCI Hunter: the Apply job was canceled.\n\n"
                f"Stack: {self.stack.display_name}\n"
                f"Job: {job.id}\n"
                f"Attempts: {self.attempts}\n"
            )
            if reason:
                text += f"Reason: {reason}\n"
            text += (
                "\nI did not retry a canceled job. The hunt continues on the "
                "next attempt."
            )
            self.report_problem(text)
            return self.ATTEMPT_FAILED

        detection_text, shown_error = self.failure_context(job)

        if is_capacity_error(detection_text):
            self.last_reason = "out of host capacity"
            self.log.info(
                "Capacity is full. The next attempt will try again."
            )
            self.maybe_send_once_status(
                "The last attempt found no free A1 capacity. I am still "
                "hunting and will keep trying."
            )
            return self.ATTEMPT_RETRY

        self.report_problem(
            "❌ OCI Hunter: the Apply job failed for a reason that is not "
            "host capacity.\n\n"
            f"Stack: {self.stack.display_name}\n"
            f"Job: {job.id}\n"
            f"State: {job.lifecycle_state}\n"
            f"Attempts: {self.attempts}\n\n"
            f"{shown_error}\n\n"
            "I did not retry that job. The hunt continues on the next attempt."
        )
        self.last_reason = "apply job failed (not capacity)"
        return self.ATTEMPT_FAILED

    def _run_once(self) -> int:
        self.log.info("=" * 72)
        self.log.info(
            "OCI Hunter --once running. Stack '%s' (%s), region %s.",
            self.stack.display_name,
            self.stack.id,
            self.region,
        )
        self.log.info("This run will make at most one APPLY attempt.")

        outcome = self._attempt_once()
        if outcome == self.ATTEMPT_RATE_LIMITED:
            self.log.warning(
                "Oracle asked me to slow down (HTTP 429). Ending this run; the "
                "next scheduled run will try again."
            )
            self.maybe_send_once_status(
                "Oracle asked me to slow down (HTTP 429). I will check again "
                "on the next scheduled run."
            )
        return 0

    def _run_loop(self) -> int:
        deadline = time.monotonic() + self.loop_budget
        self._loop_deadline = deadline
        self._run_started_at = datetime.now(timezone.utc)
        self.log.info("=" * 72)
        self.log.info(
            "OCI Hunter --loop running. Stack '%s' (%s), region %s.",
            self.stack.display_name,
            self.stack.id,
            self.region,
        )
        self.log.info(
            "This run will keep trying every %d minutes for up to %d minutes. "
            "Only a created server stops the hunt.",
            self.loop_interval // 60,
            self.loop_budget // 60,
        )

        if self.github is not None and self.github.available:
            disabled = self.github.workflow_is_disabled()
            if disabled:
                self.log.info(
                    "The workflow is disabled (the server was already created), "
                    "so this run will not create anything."
                )
                return 0

        self.poll_telegram()

        while True:
            try:
                outcome = self._attempt_once()
            except StopRequested:
                raise
            except KeyboardInterrupt:
                raise
            except RateLimited:
                self.last_reason = "Oracle rate limit (HTTP 429)"
                outcome = self.ATTEMPT_RATE_LIMITED
            except FatalOciError as exc:
                self.last_reason = "Oracle API problem"
                self.report_problem(
                    "❌ OCI Hunter: Oracle could not complete an API call.\n\n"
                    f"{exc}\n\n"
                    "This is usually a temporary Oracle or internet problem. "
                    "The hunt continues on the next attempt."
                )
                outcome = self.ATTEMPT_FAILED
            except oci.exceptions.ServiceError as exc:
                self.last_reason = "Oracle rejected an API request"
                self.report_problem(
                    "❌ OCI Hunter: Oracle rejected an API request.\n\n"
                    f"{describe_exception(exc)}\n\n"
                    "Common causes: wrong STACK_OCID, the stack is in a "
                    "different region, or the API key does not have permission. "
                    "The hunt continues on the next attempt."
                )
                outcome = self.ATTEMPT_FAILED
            except Exception as exc:
                self.log.exception("Unexpected error")
                self.last_reason = "unexpected error"
                self.report_problem(
                    "❌ OCI Hunter: an unexpected error happened.\n\n"
                    f"{type(exc).__name__}: {exc}\n\n"
                    "See the GitHub run log for the full traceback. The hunt "
                    "continues on the next attempt."
                )
                outcome = self.ATTEMPT_FAILED

            if outcome == self.ATTEMPT_SUCCESS:
                self._record_attempt(self.last_reason or "server created")
                return 0

            self._record_attempt(self.last_reason or outcome)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.log.info(
                    "This run has used its %d-minute budget. Ending now; the "
                    "next run will continue the hunt.",
                    self.loop_budget // 60,
                )
                self.queue_next_run()
                return 0

            if outcome == self.ATTEMPT_RATE_LIMITED:
                wait = min(RATE_LIMIT_BACKOFF_SECONDS, remaining)
                self.log.warning(
                    "Oracle asked me to slow down (HTTP 429). Waiting %d "
                    "minute(s) before the next attempt.",
                    max(1, int(round(wait / 60))),
                )
                self.maybe_send_once_status(
                    "Oracle asked me to slow down (HTTP 429). I will wait and "
                    "then keep hunting."
                )
            else:
                wait = min(self.loop_interval, remaining)
                self.log.info(
                    "Waiting %d minute(s) before the next attempt (%d minute(s) "
                    "left in this run).",
                    max(1, int(round(wait / 60))),
                    max(1, int(round(remaining / 60))),
                )
            self._wait_between_attempts(wait)

    def queue_next_run(self) -> None:
        """Ask GitHub to start the next run so a missed schedule cannot stop us."""
        if self.github is None or not self.github.available:
            return
        if not self.github.dispatch_workflow():
            self.log.warning(
                "The next run could not be queued. The schedule will continue "
                "the hunt if GitHub fires it."
            )


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


def _fail_once(
    github: GitHubActions | None,
    telegram: Telegram | None,
    text: str,
) -> None:
    """Report a startup problem in GitHub mode.

    The workflow is deliberately left enabled so the next scheduled run tries
    again. Only a created server disables the schedule.
    """
    message = redact(text)
    write_result(message)
    if telegram is not None:
        safe_send(telegram, message, "startup failure")


def _env_seconds(name: str, default: int) -> int:
    """Read a positive number of seconds from the environment."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(float(raw))
    except ValueError:
        return default
    return value if value > 0 else default


def run_app(
    settings: Settings,
    once: bool = False,
    github: GitHubActions | None = None,
    loop: bool = False,
) -> int:
    logger = logging.getLogger(__name__)

    telegram = Telegram(settings.bot_token, settings.chat_id)
    try:
        telegram.validate()
    except StopRequested:
        raise
    except Exception as exc:
        logger.error("Telegram setup problem: %s", exc)
        if once:
            logger.error(
                "The GitHub workflow stays enabled, so the next run will try "
                "again. Check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in the "
                "repository secrets."
            )
        else:
            logger.error(
                "Check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env. "
                "Send a message to your bot first."
            )
        return 2

    try:
        config = load_oci_config(settings)
    except ConfigError as exc:
        logger.error("OCI configuration problem: %s", exc)
        if once:
            _fail_once(
                github,
                telegram,
                "❌ OCI Hunter could not start because the OCI settings are "
                "not usable.\n\n"
                f"{exc}\n\n"
                "Check the OCI_USER, OCI_FINGERPRINT, OCI_TENANCY, OCI_REGION "
                "and OCI_PRIVATE_KEY secrets. The workflow stays enabled, so "
                "the next run will try again.",
            )
        return 2

    try:
        stack, client = load_stack(config, settings, once=once)
    except StopRequested:
        raise
    except RateLimited:
        logger.warning(
            "Oracle rate limit while reading the stack. Ending this run; the "
            "next scheduled run will try again."
        )
        return 0
    except oci.exceptions.ServiceError as exc:
        message = (
            "❌ OCI Hunter could not start because the stack could not be read.\n\n"
            f"{describe_exception(exc)}\n\n"
            "Common causes: wrong STACK_OCID, the stack is in a different region "
            "than your OCI config (it should be ap-hyderabad-1), or your API key "
            "does not have permission."
        )
        logger.error("Could not read the stack: %s", describe_exception(exc))
        if once:
            message += (
                "\n\nThe workflow stays enabled, so the next run will try again."
            )
            _fail_once(github, telegram, message)
        else:
            safe_send(telegram, message, "startup failure")
            write_result(message)
        return 2
    except Exception as exc:
        message = (
            "❌ OCI Hunter could not start because the stack could not be read.\n\n"
            f"{type(exc).__name__}: {exc}"
        )
        logger.exception("Could not read the stack")
        if once:
            message += (
                "\n\nThe workflow stays enabled, so the next run will try again."
            )
            _fail_once(github, telegram, message)
        else:
            safe_send(telegram, message, "startup failure")
            write_result(message)
        return 2

    logger.info(
        "Stack found: '%s' (state %s).",
        stack.display_name,
        getattr(stack, "lifecycle_state", "unknown"),
    )

    if once:
        logger.info(
            "GitHub mode: no start message is sent. The hunt continues until a "
            "server exists."
        )
    else:
        try:
            telegram.send_message(
                "🔎 OCI Hunter is running.\n"
                f"Stack: {stack.display_name}\n"
                "I will retry \"Out of host capacity\" every 5 to 10 minutes and "
                "message you when the server is ready."
            )
            logger.info("Sent Telegram start message.")
        except StopRequested:
            raise
        except Exception as exc:
            logger.error("Could not send the Telegram start message: %s", exc)
            logger.error(
                "The bot token and chat were accepted, but the message could not be "
                "delivered. Make sure you have sent a message to the bot and that the "
                "bot is allowed to post in this chat."
            )
            return 2

    hunter = Hunter(
        settings=settings,
        client=client,
        stack=stack,
        telegram=telegram,
        region=str(config.get("region")),
        once=once,
        github=github,
        loop=loop,
        loop_interval=_env_seconds(
            "OCI_HUNTER_LOOP_INTERVAL_SECONDS", LOOP_INTERVAL_SECONDS
        ),
        loop_budget=_env_seconds("OCI_HUNTER_LOOP_SECONDS", LOOP_BUDGET_SECONDS),
    )
    return hunter.run_once() if once else hunter.run()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Keep creating APPLY jobs on an existing OCI Resource Manager stack "
            "until the server is created."
        )
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--loop",
        action="store_true",
        help=(
            "GitHub Actions mode: read settings from environment variables and "
            "keep hunting every 10 minutes for about 6 hours, then queue the "
            "next run. This is what the workflow uses."
        ),
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help=(
            "GitHub Actions mode: read settings from environment variables, "
            "make exactly one APPLY attempt, then exit. Useful for a quick test."
        ),
    )
    return parser.parse_args(argv)


def _keep_chain_alive(
    github: GitHubActions,
    loop: bool,
    wait_seconds: int = LOOP_INTERVAL_SECONDS,
) -> None:
    """Queue the next run after a startup problem.

    A run that cannot start still must not end the chain. Waiting first avoids a
    tight loop of failing runs when a setting is wrong.
    """
    logger = logging.getLogger(__name__)
    if not loop or not github.available:
        return
    if github.workflow_is_disabled():
        logger.info("The workflow is disabled, so the next run is not queued.")
        return
    logger.info(
        "Waiting %d minute(s) before queuing the next run so the hunt keeps "
        "going even though this run could not start.",
        max(1, wait_seconds // 60),
    )
    sleep_interruptible(wait_seconds)
    github.dispatch_workflow()


def run_once_from_environment(loop: bool = False) -> int:
    """GitHub Actions mode used by the workflow."""
    logger = logging.getLogger(__name__)
    github = GitHubActions()
    temp_dir = Path(tempfile.mkdtemp(prefix="oci_hunter_"))
    try:
        try:
            settings = load_settings_from_env(temp_dir)
        except ConfigError as exc:
            logger.error("Configuration problem: %s", exc)
            logger.error(
                "Fix the GitHub repository secrets, then run the workflow again."
            )
            _keep_chain_alive(github, loop)
            return 2

        # A restored cache may contain the marker from an earlier run. Only a
        # message sent by *this* run should cause the cache to be saved again.
        try:
            STATUS_SENT_MARKER.unlink(missing_ok=True)
        except OSError:
            pass

        result = run_app(settings, once=True, github=github, loop=loop)
        if result != 0:
            _keep_chain_alive(github, loop)
        return result
    except RateLimited:
        logger.warning(
            "Oracle rate limit. Ending this run; the next run will try again."
        )
        _keep_chain_alive(github, loop, RATE_LIMIT_BACKOFF_SECONDS)
        return 0
    except StopRequested:
        logger.info(
            "Stopped by request. No Oracle job was canceled; any job that was "
            "already running will finish in Oracle Cloud on its own."
        )
        return 0
    except KeyboardInterrupt:
        logger.info(
            "Stopped with Ctrl+C. No Oracle job was canceled; any job that was "
            "already running will finish in Oracle Cloud on its own."
        )
        return 0
    except Exception:
        logger.exception("Unexpected error in GitHub mode.")
        _keep_chain_alive(github, loop)
        return 1
    finally:
        # The private key and config file only exist for the duration of the run.
        shutil.rmtree(temp_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    setup_logging()
    logger = logging.getLogger(__name__)
    logger.info("OCI Hunter starting (Python %s).", sys.version.split()[0])

    if args.once or args.loop:
        logger.info(
            "GitHub Actions mode: environment settings, %s, no local .env, "
            "no lock file.",
            "continuous hunting inside this run" if args.loop else "one attempt",
        )
        return run_once_from_environment(loop=args.loop)

    try:
        check_stop()
    except StopRequested:
        logger.info("STOP file exists, so I will not start.")
        return 0

    if DONE_FILE.exists():
        logger.info(
            "DONE file found: a previous run already reported that the server "
            "was created. Delete %s if you want to hunt again.",
            DONE_FILE.name,
        )
        return 0

    try:
        settings = load_settings()
        register_secret(settings.bot_token)
    except ConfigError as exc:
        logger.error("Configuration problem: %s", exc)
        return 2

    lock = SingleInstance(LOCK_FILE)
    try:
        acquired = lock.acquire()
    except OSError as exc:
        logger.error("Could not create the lock file %s: %s", LOCK_FILE, exc)
        return 2
    if not acquired:
        logger.error(
            "Another copy of OCI Hunter is already running. This copy will exit."
        )
        return 0

    try:
        return run_app(settings)
    except StopRequested:
        logger.info(
            "Stopped by request. No Oracle job was canceled; any job that was "
            "already running will finish in Oracle Cloud on its own."
        )
        return 0
    except KeyboardInterrupt:
        logger.info(
            "Stopped with Ctrl+C. No Oracle job was canceled; any job that was "
            "already running will finish in Oracle Cloud on its own."
        )
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
