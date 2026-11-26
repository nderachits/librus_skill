"""Synchronization engine coordinating Librus data collection, deduplication, and Google Docs delivery."""

from collections import Counter
from datetime import datetime, timezone
import logging
from typing import Any, Dict, List, Optional

from librus_collector.config import AppConfig, get_config
from librus_collector.formatter import (
    assemble_full_document,
    extract_doc_item_titles,
    format_batch_for_doc,
    parse_first_doc_item,
)
from librus_collector.google_docs import GoogleDocsSync
from librus_collector.item_store import ItemStore
from librus_collector.librus_client import LibrusClient
from librus_collector.models import BackfillResult, SchoolItemType, SyncResult, parse_item_datetime
from librus_collector.state import SyncStateManager
from librus_collector.telegram_notifier import TelegramNotifier

logger = logging.getLogger(__name__)


class LibrusSyncEngine:
    """Orchestrates an end-to-end sync operation."""

    def __init__(
        self,
        config: Optional[AppConfig] = None,
        librus_client: Optional[LibrusClient] = None,
        state_manager: Optional[SyncStateManager] = None,
        docs_sync: Optional[GoogleDocsSync] = None,
        item_store: Optional[ItemStore] = None,
        telegram_notifier: Optional[TelegramNotifier] = None,
    ):
        self.config = config or get_config()
        self.state_manager = state_manager or SyncStateManager(self.config.state_file_path)
        self.item_store = item_store or ItemStore(self.config.items_dir)
        self.docs_sync = docs_sync or GoogleDocsSync(
            doc_id=self.config.google_doc_id,
            service_account_file=self.config.google_service_account_file,
            client_secrets_file=self.config.google_client_secrets_file,
            token_file=self.config.google_token_file,
            local_fallback_file=self.config.local_export_path,
            insert_position=self.config.insert_position,
        )
        self.telegram_notifier = telegram_notifier or TelegramNotifier(
            bot_token=self.config.telegram_bot_token,
            chat_id=self.config.telegram_chat_id,
        )
        self.librus_client = librus_client

    def _get_client(self) -> LibrusClient:
        if self.librus_client is not None:
            return self.librus_client
        self.config.validate_librus_credentials()
        self.librus_client = LibrusClient(
            login=self.config.librus_login,
            password=self.config.librus_password,
        )
        return self.librus_client

    def run_sync(self, force: bool = False, rebuild: bool = False) -> SyncResult:
        """
        Execute one sync cycle:
        1. Query Librus for announcements, messages, and events.
        2. Identify unseen items using state manager (or all items if force=True).
        3. Fetch full content bodies and save items to structured ItemStore.
        4. Format and deliver items to Google Doc and local mirror.
        5. Persist updated sync state.
        """
        start_time = datetime.now(timezone.utc)
        logger.info("Starting Librus synchronization cycle at %s", start_time.isoformat())

        try:
            client = self._get_client()

            # Fetch all items from Librus
            all_items = client.collect_all(limit_messages=self.config.fetch_messages_limit)
            logger.info("Collected %d total items from Librus", len(all_items))

            # Filter for new items (or all items if forced)
            new_items = all_items if force else self.state_manager.filter_new(all_items)
            # Ensure items are ordered newest first regardless of type
            new_items.sort(key=lambda it: it.sort_datetime, reverse=True)

            if not new_items and not rebuild:
                logger.info("No new items to sync. State is up to date.")
                return SyncResult(
                    timestamp=start_time,
                    success=True,
                    items_found=len(all_items),
                    items_new=0,
                    items_synced=0,
                    doc_id=self.docs_sync.doc_id,
                    target_type="google_doc" if self.docs_sync.is_google_configured else "local_file",
                )

            # Populate full body content for any newly identified messages
            for item in new_items:
                if item.item_type == SchoolItemType.MESSAGE:
                    try:
                        client.populate_message_content(item)
                    except Exception as e:
                        logger.warning("Could not fetch full body for message %s: %s", item.id, e)

            # Save items into structured ItemStore (Option 3: individual .md files with YAML frontmatter)
            if new_items:
                self.item_store.save_items(new_items)
                logger.info("Persisted %d items into structured storage at %s", len(new_items), self.item_store.items_dir)

            if rebuild:
                # Assemble entire document from all stored items
                all_stored = self.item_store.load_all_items(sort_by="date", reverse=True)
                formatted_text = assemble_full_document(
                    all_stored,
                    group_by_type=self.config.group_by_type,
                    assemble_time=start_time,
                )
                append_res = self.docs_sync.append_text(formatted_text, rewrite=True)
            else:
                # Format incremental batch
                formatted_text = format_batch_for_doc(new_items, batch_time=start_time)
                append_res = self.docs_sync.append_text(formatted_text, rewrite=force)

            target_type = append_res.get("target", "unknown")

            # Deliver new items to Telegram if configured
            telegram_sent = 0
            if new_items and self.telegram_notifier.is_configured:
                # In force resync mode, only send items that were not already previously recorded in state
                items_to_notify = (
                    [it for it in new_items if it.canonical_id not in self.state_manager.synced_ids]
                    if force
                    else new_items
                )
                if items_to_notify:
                    telegram_sent = self.telegram_notifier.send_items(items_to_notify)
                    logger.info("Dispatched %d new items to Telegram (%s)", telegram_sent, self.telegram_notifier.chat_id)

            # Persist state (reset history if forced)
            self.state_manager.mark_synced(new_items, reset=force)
            logger.info("Successfully synced %d new items to %s", len(new_items), target_type)

            return SyncResult(
                timestamp=start_time,
                success=True,
                items_found=len(all_items),
                items_new=len(new_items),
                items_synced=len(new_items),
                telegram_sent=telegram_sent,
                doc_id=self.docs_sync.doc_id,
                target_type=target_type,
                item_ids_synced=[item.id for item in new_items],
            )

        except Exception as e:
            logger.exception("Synchronization failed: %s", e)
            return SyncResult(
                timestamp=start_time,
                success=False,
                error_message=str(e),
                doc_id=self.docs_sync.doc_id,
            )

    def run_backfill(
        self,
        limit_messages: Optional[int] = None,
        dry_run: bool = False,
    ) -> BackfillResult:
        """
        Execute backfill mode:
        1. Verify all three connections: Librus, Google Doc, and Telegram (sends a small notice).
           Stops immediately if any connection fails.
        2. Read the first (newest) item in the Google Doc to determine when the last sync occurred.
        3. Fetch items from Librus API and record everything up to that last synced item into
           local state JSON (without writing to Google Doc or sending items to Telegram).
        4. Report how many newer items remain for the next normal sync.
        """
        start_time = datetime.now(timezone.utc)
        res = BackfillResult(
            timestamp=start_time,
            success=False,
            doc_id=self.docs_sync.doc_id,
            dry_run=dry_run,
        )

        # ── Step 1a: Check Librus connection ──
        try:
            client = self._get_client()
            client.login_sync()
            res.librus_ok = True
            logger.info("Backfill check: Librus connection OK.")
        except Exception as e:
            res.error_message = f"Librus connection failed: {e}"
            logger.error(res.error_message)
            return res

        # ── Step 1b: Check Google Doc connection & read content ──
        try:
            doc_text = self.docs_sync.read_document_text()
            res.google_doc_ok = True
            logger.info("Backfill check: Google Doc connection OK (doc_id=%s).", self.docs_sync.doc_id)
        except Exception as e:
            res.error_message = f"Google Doc connection failed: {e}"
            logger.error(res.error_message)
            return res

        # ── Step 1c: Check Telegram connection (send small backfill message) ──
        if not self.telegram_notifier.is_configured:
            res.error_message = (
                "Telegram is not configured. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env."
            )
            logger.error(res.error_message)
            return res

        mode_note = " (dry-run)" if dry_run else ""
        tg_msg = (
            f"🔄 <b>Librus Collector</b>: Backfill mode{mode_note} started — "
            "all connections verified. Syncing local state from Google Doc."
        )
        if not self.telegram_notifier.send_message(tg_msg):
            res.error_message = "Telegram connection failed: could not deliver backfill notice."
            logger.error(res.error_message)
            return res
        res.telegram_ok = True
        logger.info("Backfill check: Telegram connection OK.")

        # ── Step 2: Parse first Google Doc item to determine last sync cutoff ──
        first_item = parse_first_doc_item(doc_text)
        if not first_item or not first_item.get("date"):
            res.error_message = (
                "Could not determine the last synced item date from the Google Doc "
                "(the document may be empty or missing a 'Data / Date:' field)."
            )
            logger.error(res.error_message)
            return res

        cutoff_dt = parse_item_datetime(first_item["date"])
        if cutoff_dt is None:
            res.error_message = (
                f"Could not parse date '{first_item['date']}' from the first Google Doc item."
            )
            logger.error(res.error_message)
            return res

        res.last_doc_item_title = first_item.get("title")
        res.last_doc_item_type = first_item.get("item_type")
        res.last_doc_item_date = first_item.get("date")
        res.cutoff_timestamp = cutoff_dt.isoformat()

        # ── Step 3: Load data from Librus API and populate local state up to cutoff ──
        fetch_limit = limit_messages or max(500, self.config.fetch_messages_limit)
        try:
            all_items = client.collect_all(limit_messages=fetch_limit)
        except Exception as e:
            res.error_message = f"Failed to collect items from Librus: {e}"
            logger.error(res.error_message)
            return res

        res.items_fetched = len(all_items)

        first_title_norm = (first_item.get("title") or "").strip().lower()
        first_date_norm = (first_item.get("date") or "").strip()
        doc_titles = extract_doc_item_titles(doc_text)

        backfilled_items = []
        pending_new_items = []

        for item in all_items:
            item_title_norm = item.title.strip().lower()
            item_parsed_dt = parse_item_datetime(item.date)
            same_as_first_doc_item = (
                bool(first_title_norm)
                and item_title_norm == first_title_norm
                and item.date.strip() == first_date_norm
            )
            if item_parsed_dt is None:
                # Dateless items (e.g. 'brak' homework or events without a date):
                # treat as backfilled if their title already exists in the Google Doc.
                if item_title_norm in doc_titles:
                    backfilled_items.append(item)
                else:
                    pending_new_items.append(item)
            elif same_as_first_doc_item or item_parsed_dt <= cutoff_dt:
                backfilled_items.append(item)
            else:
                pending_new_items.append(item)

        if not dry_run and backfilled_items:
            self.state_manager.mark_synced(backfilled_items)

        # Filter pending items against state (in case some were already recorded)
        if not dry_run:
            pending_new_items = self.state_manager.filter_new(pending_new_items)
        else:
            backfilled_ids = {it.id for it in backfilled_items} | {it.canonical_id for it in backfilled_items}
            pending_new_items = [
                it for it in self.state_manager.filter_new(pending_new_items)
                if it.id not in backfilled_ids and it.canonical_id not in backfilled_ids
            ]

        counts = Counter(it.item_type.value for it in pending_new_items)

        res.items_backfilled = len(backfilled_items)
        res.items_pending_new = len(pending_new_items)
        res.pending_by_type = dict(sorted(counts.items()))
        res.success = True

        logger.info(
            "Backfill completed%s: %d fetched, %d marked in state (<= %s), %d new items pending normal sync.",
            mode_note,
            res.items_fetched,
            res.items_backfilled,
            res.last_doc_item_date,
            res.items_pending_new,
        )
        return res

    def assemble(self, group_by_type: Optional[bool] = None) -> Dict[str, Any]:
        """
        Assemble all items stored in ItemStore into a single cohesive document
        and update Google Doc and local mirror.
        """
        use_group = self.config.group_by_type if group_by_type is None else group_by_type
        items = self.item_store.load_all_items(sort_by="date", reverse=True)
        formatted_text = assemble_full_document(items, group_by_type=use_group)
        res = self.docs_sync.append_text(formatted_text, rewrite=True)
        res["total_items_assembled"] = len(items)
        return res
