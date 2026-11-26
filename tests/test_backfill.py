"""Tests for backfill mode (connection checks, Google Doc parsing, state seeding, CLI)."""

from unittest.mock import MagicMock, patch
import pytest

from librus_collector.cli import main
from librus_collector.config import AppConfig
from librus_collector.formatter import parse_first_doc_item
from librus_collector.models import SchoolFeedItem, SchoolItemType
from librus_collector.state import SyncStateManager
from librus_collector.sync_engine import LibrusSyncEngine


SAMPLE_GOOGLE_DOC = """## [WIADOMOŚĆ / MESSAGE] Wycieczka klasowa
• Data / Date: 2026-11-20 14:30:00
• Od / From: Anna Nowak

### Treść / Content:
Szczegóły wycieczki w załączniku.

---

## [OGŁOSZENIE / ANNOUNCEMENT] Zebranie rodziców
• Data / Date: 2026-11-15 09:00:00
• Od / From: Dyrekcja

### Treść / Content:
Zapraszamy na zebranie.

---
"""


def _make_item(item_id: str, item_type: SchoolItemType, title: str, date_str: str) -> SchoolFeedItem:
    return SchoolFeedItem(
        id=SchoolFeedItem.make_id(item_type, item_id, timestamp=date_str),
        item_type=item_type,
        title=title,
        author="Teacher",
        date=date_str,
        content="Body",
    )


def _make_engine(tmp_path, doc_text=SAMPLE_GOOGLE_DOC, tg_configured=True, tg_ok=True):
    cfg = AppConfig(
        librus_login="user",
        librus_password="secret",
        google_doc_id="doc123",
        state_file_path=str(tmp_path / ".librus_state.json"),
        items_dir=str(tmp_path / "items"),
        local_export_path=str(tmp_path / "mirror.md"),
        telegram_bot_token="123:ABC" if tg_configured else "",
        telegram_chat_id="-100999" if tg_configured else "",
    )
    client = MagicMock()
    docs = MagicMock()
    docs.doc_id = "doc123"
    docs.is_google_configured = True
    docs.read_document_text.return_value = doc_text

    telegram = MagicMock()
    telegram.is_configured = tg_configured
    telegram.send_message.return_value = tg_ok

    state = SyncStateManager(cfg.state_file_path)
    engine = LibrusSyncEngine(
        config=cfg,
        librus_client=client,
        state_manager=state,
        docs_sync=docs,
        telegram_notifier=telegram,
    )
    return engine, client, docs, telegram, state


def test_parse_first_doc_item_standard():
    info = parse_first_doc_item(SAMPLE_GOOGLE_DOC)
    assert info is not None
    assert info["item_type"] == "MESSAGE"
    assert info["title"] == "Wycieczka klasowa"
    assert info["date"] == "2026-11-20 14:30:00"
    assert info["author"] == "Anna Nowak"


def test_parse_first_doc_item_empty():
    assert parse_first_doc_item("") is None
    assert parse_first_doc_item("   \n\n  ") is None


def test_parse_first_doc_item_skips_brak_and_dateless():
    doc = """## [ZADANIE DOMOWE / HOMEWORK] Zadanie domowe: Math
• Data / Date: brak
### Treść / Content:
Test
---
## [WYDARZENIE / EVENT] Terminarz: Sprawdzian
### Treść / Content:
Test
---
## [WIADOMOŚĆ / MESSAGE] Nieobecności nauczycieli
• Data / Date: 2026-11-23T12:47:05
### Treść / Content:
Info
---
"""
    info = parse_first_doc_item(doc)
    assert info is not None
    assert info["item_type"] == "MESSAGE"
    assert info["title"] == "Nieobecności nauczycieli"
    assert info["date"] == "2026-11-23T12:47:05"


def test_backfill_handles_dateless_items_in_doc(tmp_path):
    doc = """## [ZADANIE DOMOWE / HOMEWORK] Zadanie domowe: Math
• Data / Date: brak
---
## [WIADOMOŚĆ / MESSAGE] Last Synced
• Data / Date: 2026-11-23T12:47:05
---
"""
    engine, client, docs, telegram, state = _make_engine(tmp_path, doc_text=doc)
    existing_hw = _make_item("h1", SchoolItemType.HOMEWORK, "Zadanie domowe: Math", "brak")
    new_hw = _make_item("h2", SchoolItemType.HOMEWORK, "Zadanie domowe: Science", "brak")
    last_msg = _make_item("m1", SchoolItemType.MESSAGE, "Last Synced", "2026-11-23T12:47:05")
    new_msg = _make_item("m2", SchoolItemType.MESSAGE, "Brand New", "2026-11-25T09:00:00")
    client.collect_all.return_value = [existing_hw, new_hw, last_msg, new_msg]

    res = engine.run_backfill(dry_run=True)

    assert res.success is True
    assert res.last_doc_item_date == "2026-11-23T12:47:05"
    assert res.items_backfilled == 2  # existing_hw + last_msg
    assert res.items_pending_new == 2  # new_hw + new_msg
    assert res.pending_by_type == {"HOMEWORK": 1, "MESSAGE": 1}


def test_backfill_stops_on_librus_failure(tmp_path):
    engine, client, docs, telegram, state = _make_engine(tmp_path)
    client.login_sync.side_effect = RuntimeError("Bad credentials")

    res = engine.run_backfill()

    assert res.success is False
    assert res.librus_ok is False
    assert res.google_doc_ok is False
    assert res.telegram_ok is False
    assert "Librus connection failed" in res.error_message
    docs.read_document_text.assert_not_called()
    telegram.send_message.assert_not_called()
    assert not state.path.exists()


def test_backfill_stops_on_google_doc_failure(tmp_path):
    engine, client, docs, telegram, state = _make_engine(tmp_path)
    docs.read_document_text.side_effect = RuntimeError("403 Forbidden")

    res = engine.run_backfill()

    assert res.success is False
    assert res.librus_ok is True
    assert res.google_doc_ok is False
    assert res.telegram_ok is False
    assert "Google Doc connection failed" in res.error_message
    telegram.send_message.assert_not_called()
    assert not state.path.exists()


def test_backfill_stops_on_telegram_failure(tmp_path):
    engine, client, docs, telegram, state = _make_engine(tmp_path, tg_ok=False)

    res = engine.run_backfill()

    assert res.success is False
    assert res.librus_ok is True
    assert res.google_doc_ok is True
    assert res.telegram_ok is False
    assert "Telegram connection failed" in res.error_message
    client.collect_all.assert_not_called()
    assert not state.path.exists()


def test_backfill_success_seeds_state_and_reports_pending(tmp_path):
    engine, client, docs, telegram, state = _make_engine(tmp_path)

    old_msg = _make_item("101", SchoolItemType.MESSAGE, "Stara wiadomość", "2026-11-10 08:00:00")
    cutoff_msg = _make_item("102", SchoolItemType.MESSAGE, "Wycieczka klasowa", "2026-11-20 14:30:00")
    new_msg = _make_item("103", SchoolItemType.MESSAGE, "Nowa wiadomość", "2026-11-22 10:00:00")
    new_ann = _make_item("201", SchoolItemType.ANNOUNCEMENT, "Nowe ogłoszenie", "2026-11-25 12:00:00")
    client.collect_all.return_value = [old_msg, cutoff_msg, new_msg, new_ann]

    res = engine.run_backfill()

    assert res.success is True
    assert res.librus_ok is True
    assert res.google_doc_ok is True
    assert res.telegram_ok is True
    assert res.last_doc_item_title == "Wycieczka klasowa"
    assert res.last_doc_item_date == "2026-11-20 14:30:00"
    assert res.items_fetched == 4
    assert res.items_backfilled == 2
    assert res.items_pending_new == 2
    assert res.pending_by_type == {"ANNOUNCEMENT": 1, "MESSAGE": 1}

    # Verify state file contains old_msg and cutoff_msg, but NOT new_msg or new_ann
    reloaded = SyncStateManager(str(state.path))
    remaining = reloaded.filter_new([old_msg, cutoff_msg, new_msg, new_ann])
    assert [it.title for it in remaining] == ["Nowa wiadomość", "Nowe ogłoszenie"]

    # Backfill must not write to Google Doc or send individual items to Telegram
    docs.append_text.assert_not_called()
    telegram.send_items.assert_not_called()
    telegram.send_message.assert_called_once()


def test_backfill_dry_run_does_not_write_state(tmp_path):
    engine, client, docs, telegram, state = _make_engine(tmp_path)
    old_msg = _make_item("101", SchoolItemType.MESSAGE, "Stara", "2026-11-10 08:00:00")
    new_msg = _make_item("103", SchoolItemType.MESSAGE, "Nowa", "2026-11-22 10:00:00")
    client.collect_all.return_value = [old_msg, new_msg]

    res = engine.run_backfill(dry_run=True)

    assert res.success is True
    assert res.dry_run is True
    assert res.items_backfilled == 1
    assert res.items_pending_new == 1
    assert not state.path.exists()


def test_cli_backfill_success(capsys):
    with patch("librus_collector.cli.get_config") as mock_cfg, \
         patch("librus_collector.cli.LibrusSyncEngine") as mock_engine_cls:
        mock_cfg.return_value.state_file_path = ".librus_state.json"
        res = mock_engine_cls.return_value.run_backfill.return_value
        res.success = True
        res.librus_ok = True
        res.google_doc_ok = True
        res.telegram_ok = True
        res.last_doc_item_type = "MESSAGE"
        res.last_doc_item_title = "Wycieczka klasowa"
        res.last_doc_item_date = "2026-11-20 14:30:00"
        res.items_fetched = 146
        res.items_backfilled = 140
        res.items_pending_new = 6
        res.pending_by_type = {"MESSAGE": 5, "ANNOUNCEMENT": 1}
        res.dry_run = False

        with patch("sys.argv", ["librus-sync", "backfill"]):
            main()

        out = capsys.readouterr().out
        assert "Librus:     ✅ OK" in out
        assert "Google Doc: ✅ OK" in out
        assert "Telegram:   ✅ OK" in out
        assert "New items waiting for normal sync (`librus-sync run`): 6" in out


def test_cli_backfill_exits_on_failure(capsys):
    with patch("librus_collector.cli.get_config"), \
         patch("librus_collector.cli.LibrusSyncEngine") as mock_engine_cls:
        res = mock_engine_cls.return_value.run_backfill.return_value
        res.success = False
        res.librus_ok = True
        res.google_doc_ok = False
        res.telegram_ok = False
        res.error_message = "Google Doc connection failed: 403"

        with pytest.raises(SystemExit) as exc_info:
            with patch("sys.argv", ["librus-sync", "backfill"]):
                main()

        assert exc_info.value.code == 1
        out = capsys.readouterr().out
        assert "Backfill stopped" in out
