# tests/test_progress.py — Resumability and key-mapping tracker
# Author: David Malko

"""Offline tests for ProgressTracker: key mapping, items, dry-run, damage."""

import json

import pytest

from jira_tool.progress import ProgressTracker, RestoreError


def test_key_mapping(tmp_path):
    p = ProgressTracker(str(tmp_path))
    assert p.get_cloud_key("OLD-1") is None
    assert not p.is_issue_created("OLD-1")

    p.map_key("OLD-1", "NEW-1")
    assert p.get_cloud_key("OLD-1") == "NEW-1"
    assert p.is_issue_created("OLD-1")


def test_key_mapping_persists(tmp_path):
    p1 = ProgressTracker(str(tmp_path))
    p1.map_key("OLD-1", "NEW-1")

    # New tracker on the same dir should reload the mapping.
    p2 = ProgressTracker(str(tmp_path))
    assert p2.get_cloud_key("OLD-1") == "NEW-1"


def test_item_tracking(tmp_path):
    p = ProgressTracker(str(tmp_path))
    assert not p.is_item_done("links", "L1")
    p.mark_item_done("links", "L1")
    assert p.is_item_done("links", "L1")
    # Different phase, same id is independent.
    assert not p.is_item_done("comments", "L1")


def test_items_persist_once(tmp_path):
    p1 = ProgressTracker(str(tmp_path))
    p1.mark_item_done("links", "L1")
    p1.mark_item_done("links", "L1")
    p2 = ProgressTracker(str(tmp_path))
    assert p2.is_item_done("links", "L1")
    p2.mark_item_done("links", "L2")
    saved = json.loads((tmp_path / "restore_progress.json").read_text())
    assert saved["items"] == {"links": ["L1", "L2"]}


@pytest.mark.parametrize("name", ["key_mapping.json", "restore_progress.json"])
def test_damaged_state_is_not_silently_replaced(tmp_path, name):
    (tmp_path / name).write_text('{"OLD-1": "NE')
    with pytest.raises(RestoreError, match=name):
        ProgressTracker(str(tmp_path))


def test_damaged_user_cache_only_costs_new_lookups(tmp_path):
    (tmp_path / "user_cache.json").write_text("{")
    assert ProgressTracker(str(tmp_path)).get_cached_user("e@x.com") == (False, None)


def test_user_cache(tmp_path):
    p = ProgressTracker(str(tmp_path))
    found, acct = p.get_cached_user("e@x.com")
    assert found is False and acct is None

    p.cache_user("e@x.com", "acct-123")
    found, acct = p.get_cached_user("e@x.com")
    assert found is True and acct == "acct-123"

    # A cached "not found" (None) is still a cache hit.
    p.cache_user("missing@x.com", None)
    found, acct = p.get_cached_user("missing@x.com")
    assert found is True and acct is None


def test_dry_run_does_not_persist(tmp_path):
    p = ProgressTracker(str(tmp_path), dry_run=True)
    p.map_key("OLD-1", "NEW-1")
    p.mark_item_done("links", "L1")

    # Nothing should have been written to disk in dry-run mode.
    assert not (tmp_path / "key_mapping.json").exists()
    assert not (tmp_path / "restore_progress.json").exists()
