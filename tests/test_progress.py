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


@pytest.mark.parametrize("empty", ['""', "null"])
def test_mapping_without_a_key_counts_as_not_created(tmp_path, empty):
    """1.5.1 wrote an empty key if the answer to the creation had none."""
    (tmp_path / "key_mapping.json").write_text(f'{{"OLD-1": {empty}, "OLD-2": "NEW-2"}}')
    p = ProgressTracker(str(tmp_path))
    assert not p.is_issue_created("OLD-1") and p.is_issue_created("OLD-2")
    assert p.key_mapping == {"OLD-2": "NEW-2"} and p.target_project == "NEW"
    p.map_key("OLD-3", "")
    assert not p.is_issue_created("OLD-3")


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


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("damaged", ['{"OLD-1": "NE', "[]", "null"])
@pytest.mark.parametrize("name", ["key_mapping.json", "restore_progress.json"])
def test_damaged_state_is_not_silently_replaced(tmp_path, name, damaged, dry_run):
    (tmp_path / name).write_text(damaged)
    with pytest.raises(RestoreError, match=name):
        ProgressTracker(str(tmp_path), dry_run=dry_run)


def test_unconfirmed_item_stays_on_record_until_it_is_settled(tmp_path):
    p = ProgressTracker(str(tmp_path))
    p.mark_unconfirmed("issues", "OLD-1", 41)
    p.mark_unconfirmed("comments", "C1")
    p.mark_unconfirmed("comments", "C2")

    p = ProgressTracker(str(tmp_path))
    assert p.unconfirmed("issues") == {"OLD-1": 41}
    assert p.is_unconfirmed("comments", "C1") and p.is_unconfirmed("comments", "C2")
    assert not p.is_unconfirmed("links", "C1")
    p.map_key("OLD-1", "NEW-42")
    p.mark_item_done("comments", "C1")
    p.clear_unconfirmed("comments", "C2")

    p = ProgressTracker(str(tmp_path))
    assert p.unconfirmed("issues") == p.unconfirmed("comments") == {}
    assert p.is_item_done("comments", "C1") and not p.is_item_done("comments", "C2")


def test_mapped_issue_is_settled_even_if_the_other_file_says_no(tmp_path):
    """The two files are written one after the other, and the program can end in between."""
    p = ProgressTracker(str(tmp_path))
    p.mark_unconfirmed("issues", "OLD-1", 41)
    p.mark_unconfirmed("issues", "OLD-2", 41)
    (tmp_path / "key_mapping.json").write_text('{"OLD-1": "NEW-42"}')
    assert ProgressTracker(str(tmp_path)).unconfirmed("issues") == {"OLD-2": 41}


@pytest.mark.parametrize("change", [
    lambda p: p.map_key("OLD-1", "NEW-1"),
    lambda p: p.mark_item_done("links", "L1"),
    lambda p: p.mark_unconfirmed("links", "L1"),
    lambda p: p.cache_user("e@x.com", "acct-123"),
])
def test_state_that_can_not_be_saved_stops_the_restore(tmp_path, monkeypatch, change):
    def refuse(data, path):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr("jira_tool.progress.save_json", refuse)
    with pytest.raises(RestoreError, match="Permission denied"):
        change(ProgressTracker(str(tmp_path)))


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


def test_dry_run_knows_what_is_done_and_leaves_the_record_alone(tmp_path):
    p = ProgressTracker(str(tmp_path))
    p.map_key("OLD-1", "NEW-1")
    p.mark_item_done("links", "L1")
    p.cache_user("e@x.com", "acct-123")
    before = {path: path.read_bytes() for path in tmp_path.iterdir()}

    p = ProgressTracker(str(tmp_path), dry_run=True)
    assert p.is_issue_created("OLD-1") and p.is_item_done("links", "L1")
    assert p.get_cached_user("e@x.com") == (True, "acct-123")
    p.map_key("OLD-2", "NEW-2")
    p.mark_item_done("links", "L2")
    p.mark_unconfirmed("links", "L3")
    p.clear_unconfirmed("links", "L3")
    p.cache_user("f@x.com", None)
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == before
