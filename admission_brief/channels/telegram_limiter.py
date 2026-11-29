"""Rate limiter and resilient Telegram message dispatcher for Admission Briefing.
Protects against 429 Too Many Requests, implements per-chat interval and global throughput controls.
"""
from __future__ import annotations
import logging
import socket
import time
import urllib.error
from typing import Any, Optional

from admission_brief.channels.telegram import TelegramChannel, TelegramRateLimitError
from admission_brief.models import AdmissionBriefing
from admission_brief.push_engine import PersonalizedPush
from admission_brief.storage.db import AdmissionDatabase

logger = logging.getLogger(__name__)


class TelegramRateLimiter:
    """Enforces Telegram's official rate limits:
    - Global broadcast: <= 25 msgs/sec
    - Per individual chat: >= 1.0 sec interval
    """

    def __init__(self, max_global_rate: float = 25.0, min_chat_interval: float = 1.0):
        self.max_global_rate = max_global_rate
        self.min_global_interval = 1.0 / max_global_rate if max_global_rate > 0 else 0.04
        self.min_chat_interval = min_chat_interval
        self._last_global_send: float = 0.0
        self._last_chat_send: dict[str, float] = {}

    def wait_before_send(self, chat_id: str) -> None:
        now = time.time()
        # 1. Global throttle
        elapsed_global = now - self._last_global_send
        if elapsed_global < self.min_global_interval:
            time.sleep(self.min_global_interval - elapsed_global)

        # 2. Per-chat throttle
        now = time.time()
        last_chat = self._last_chat_send.get(chat_id, 0.0)
        elapsed_chat = now - last_chat
        if elapsed_chat < self.min_chat_interval:
            time.sleep(self.min_chat_interval - elapsed_chat)

        final_now = time.time()
        self._last_global_send = final_now
        self._last_chat_send[chat_id] = final_now


class SafeTelegramDispatcher:
    """Dispatches admission briefings with rate limits and 429 retry-after handling."""

    def __init__(
        self,
        rate_limiter: Optional[TelegramRateLimiter] = None,
        max_429_retries: int = 3,
    ):
        self.limiter = rate_limiter or TelegramRateLimiter()
        self.max_429_retries = max_429_retries

    def dispatch(
        self,
        channel: TelegramChannel,
        briefing: AdmissionBriefing,
        db: AdmissionDatabase,
        recipients: Optional[list[str]] = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Dispatches an admission briefing to matching subscribers in the database."""
        stats = {
            "total": 0,
            "success": 0,
            "skipped": 0,
            "failed": 0,
            "unknown": 0,
            "deactivated": 0,
            "errors": {},
            "dry_run": dry_run,
        }

        # Target recipients resolution
        if recipients is not None:
            target_chat_ids = [str(r).strip() for r in recipients if str(r).strip()]
        else:
            subscribers = db.list_subscribers(
                grade=briefing.target_grade,
                region=briefing.target_region,
                is_online_live=briefing.is_online_live,
                active_only=True,
            )
            target_chat_ids = [s.chat_id for s in subscribers]

        stats["total"] = len(target_chat_ids)

        for chat_id in target_chat_ids:
            # Explicit recipient lists still pass the platform SSOT authorization gate.
            platform_authorized = db.is_active_platform_subscriber(chat_id)
            if not dry_run and platform_authorized is False:
                stats["skipped"] += 1
                stats["errors"][chat_id] = "NOT_SUBSCRIBED"
                continue

            if dry_run:
                stats["skipped"] += 1
                continue

            # Check duplicate dispatch before claiming the atomic send slot.
            if db.has_dispatched(briefing.briefing_id, chat_id):
                stats["skipped"] += 1
                continue

            if not db.claim_dispatch_slot(briefing.briefing_id, chat_id):
                stats["skipped"] += 1
                continue

            # Rate limit guard
            self.limiter.wait_before_send(chat_id)

            attempt = 0
            while attempt <= self.max_429_retries:
                try:
                    # Silent push guard: disable notification for regular digests/recaps
                    channel.send(chat_id, briefing, disable_notification=briefing.silent)
                    # If PDF path exists, send document as well
                    if briefing.pdf_path:
                        try:
                            channel.send_document(
                                chat_id,
                                briefing.pdf_path,
                                caption=f"📄 [{briefing.headline}] 첨부 자료집",
                            )
                        except Exception as doc_err:
                            logger.warning("PDF attachment dispatch failed to %s: %s", chat_id, doc_err)

                    db.log_dispatch(briefing.briefing_id, chat_id, "SUCCESS")
                    stats["success"] += 1
                    break
                except TelegramRateLimitError as exc:
                    attempt += 1
                    if attempt > self.max_429_retries:
                        stats["failed"] += 1
                        stats["errors"][chat_id] = "429_EXCEEDED"
                        db.update_dispatch_status(briefing.briefing_id, chat_id, "FAILED")
                        break
                    time.sleep(exc.retry_after)
                    continue
                except urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        attempt += 1
                        if attempt > self.max_429_retries:
                            stats["failed"] += 1
                            stats["errors"][chat_id] = "429_EXCEEDED"
                            db.update_dispatch_status(briefing.briefing_id, chat_id, "FAILED")
                            break
                        time.sleep(float(exc.headers.get("Retry-After", "1")) if exc.headers else 1.0)
                        continue
                    elif exc.code in {400, 403}:
                        # Blocked or deactivated user
                        stats["deactivated"] += 1
                        db.update_dispatch_status(briefing.briefing_id, chat_id, "FAILED")
                        break
                    else:
                        stats["failed"] += 1
                        stats["errors"][chat_id] = f"HTTP_{exc.code}"
                        db.update_dispatch_status(briefing.briefing_id, chat_id, "FAILED")
                        break
                except (TimeoutError, socket.timeout, urllib.error.URLError, ConnectionError) as exc:
                    # The provider may have accepted the message; never retry an ambiguous send.
                    stats["unknown"] += 1
                    stats["errors"][chat_id] = str(exc)
                    db.update_dispatch_status(briefing.briefing_id, chat_id, "UNKNOWN")
                    break
                except Exception as exc:
                    stats["failed"] += 1
                    stats["errors"][chat_id] = str(exc)
                    db.update_dispatch_status(briefing.briefing_id, chat_id, "FAILED")
                    break

        return stats

    @staticmethod
    def _remember_message(db: AdmissionDatabase, chat_id: str, message_id: Any, push: PersonalizedPush) -> None:
        """Best-effort message->items mapping for multi-ACK; never fails a confirmed send."""
        if isinstance(message_id, bool) or not isinstance(message_id, (str, int)):
            return
        if not str(message_id).strip() or not push.item_ids:
            return
        try:
            db.save_push_message(chat_id, message_id, push.item_ids, push.stream)
        except Exception as exc:  # pragma: no cover - defensive; delivery already confirmed
            logger.warning("save_push_message failed for %s: %s", chat_id, exc)

    def dispatch_personalized(
        self,
        pushes: list[PersonalizedPush],
        db: AdmissionDatabase,
        channel: TelegramChannel,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Safely deliver pre-built personalized pushes.

        A dispatch-log claim is made before network I/O.  Only a confirmed send
        advances the claim to ``SENT`` and writes per-item history.  ``UNKNOWN``
        is terminal so an ambiguous network result is never automatically retried.
        """
        stats: dict[str, Any] = {
            "total": len(pushes), "success": 0, "sent": 0, "skipped": 0,
            "failed": 0, "unknown": 0, "dry_run": dry_run, "errors": {},
        }
        for push in pushes:
            chat_id = str(push.chat_id).strip()
            if not chat_id:
                stats["skipped"] += 1
                continue
            authorized = db.is_active_platform_subscriber(chat_id)
            if not dry_run and authorized is False:
                stats["skipped"] += 1
                stats["errors"][chat_id] = "NOT_SUBSCRIBED"
                continue
            if dry_run:
                stats["skipped"] += 1
                continue
            if not db.claim_dispatch_slot(push.briefing.briefing_id, chat_id):
                stats["skipped"] += 1
                continue

            self.limiter.wait_before_send(chat_id)
            attempt = 0
            while attempt <= self.max_429_retries:
                try:
                    message_id = channel.send(
                        chat_id,
                        push.briefing,
                        reply_markup=push.reply_markup,
                        disable_notification=push.briefing.silent,
                    )
                    if not db.update_dispatch_status(push.briefing.briefing_id, chat_id, "SENT"):
                        stats["failed"] += 1
                        stats["errors"][chat_id] = "DISPATCH_STATUS_UPDATE_FAILED"
                        break
                    for item_id in push.item_ids:
                        db.record_content_sent(chat_id, item_id, push.item_kind, push.stream)
                    self._remember_message(db, chat_id, message_id, push)
                    stats["success"] += 1
                    stats["sent"] += 1
                    break
                except TelegramRateLimitError as exc:
                    attempt += 1
                    if attempt > self.max_429_retries:
                        db.update_dispatch_status(push.briefing.briefing_id, chat_id, "FAILED")
                        stats["failed"] += 1
                        stats["errors"][chat_id] = "429_EXCEEDED"
                        break
                    time.sleep(exc.retry_after)
                except urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        attempt += 1
                        if attempt > self.max_429_retries:
                            db.update_dispatch_status(push.briefing.briefing_id, chat_id, "FAILED")
                            stats["failed"] += 1
                            stats["errors"][chat_id] = "429_EXCEEDED"
                            break
                        retry_after = 1.0
                        if exc.headers:
                            try:
                                retry_after = float(exc.headers.get("Retry-After", "1"))
                            except (TypeError, ValueError):
                                pass
                        time.sleep(retry_after)
                    else:
                        db.update_dispatch_status(push.briefing.briefing_id, chat_id, "FAILED")
                        if exc.code in {400, 403}:
                            stats["errors"][chat_id] = f"HTTP_{exc.code}"
                        else:
                            stats["errors"][chat_id] = f"HTTP_{exc.code}"
                        stats["failed"] += 1
                        break
                except (TimeoutError, socket.timeout, urllib.error.URLError, ConnectionError) as exc:
                    db.update_dispatch_status(push.briefing.briefing_id, chat_id, "UNKNOWN")
                    stats["unknown"] += 1
                    stats["errors"][chat_id] = str(exc)
                    break
                except Exception as exc:
                    db.update_dispatch_status(push.briefing.briefing_id, chat_id, "FAILED")
                    stats["failed"] += 1
                    stats["errors"][chat_id] = str(exc)
                    break
        return stats
