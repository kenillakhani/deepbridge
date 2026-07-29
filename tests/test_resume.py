"""
Tests for session resume — the mechanism behind `claude --resume`.

Claude Code reuses its `metadata.user_id` session id across restarts (verified against real
~/.claude/projects/*.jsonl transcripts: `sessionId` is stable for the life of a session).
The proxy persists `session id -> (deepseek chat, parent_message_id)` in SQLite, so a
returning session continues its existing DeepSeek chat — with all the server-side context
DeepSeek has cached — instead of starting a new one.

These tests cover the persistence contract by constructing a NEW tracker over the SAME store,
which is exactly what a proxy restart does.
"""
import sys
import os
import json
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.proxy.conversation import ConversationTracker
from src.proxy.store import ConversationStore, ConversationRecord


def _tmp_db():
    d = tempfile.mkdtemp()
    return os.path.join(d, "conv.db")


def _turn(tracker, key, messages, system=""):
    """Plan + commit one turn, mimicking what run_turn does."""
    plan = tracker.plan_turn(messages, system, conversation_id=key)
    session = plan.prior_session_id or f"ds-{key}"
    # Pretend DeepSeek replied with an incrementing message id.
    parent = (plan.prior_parent_id or 0) + 2
    tracker.commit(plan, session, parent)
    return plan, session, parent


def test_mapping_survives_a_restart():
    """A new tracker over the same store must resume, not start a fresh DeepSeek chat."""
    db = _tmp_db()
    t1 = ConversationTracker(store=ConversationStore(db))
    msgs = [{"role": "user", "content": "remember X"}]
    plan1, session1, parent1 = _turn(t1, "SESS-1", msgs)
    assert plan1.is_new_session is True
    t1.close()

    # --- proxy restart ---
    t2 = ConversationTracker(store=ConversationStore(db))
    msgs2 = msgs + [{"role": "assistant", "content": "ok"},
                    {"role": "user", "content": "what was X?"}]
    plan2 = t2.plan_turn(msgs2, "", conversation_id="SESS-1")
    assert plan2.is_new_session is False, "resume failed — would open a new DeepSeek chat"
    assert plan2.prior_session_id == session1
    assert plan2.prior_parent_id == parent1
    # Only the turns DeepSeek has not seen are replayed.
    assert len(plan2.new_turns) == 2


def test_resume_sends_only_new_turns():
    db = _tmp_db()
    t = ConversationTracker(store=ConversationStore(db))
    msgs = [{"role": "user", "content": "one"}]
    _turn(t, "S", msgs)
    msgs += [{"role": "assistant", "content": "a"}, {"role": "user", "content": "two"}]
    plan = t.plan_turn(msgs, "", conversation_id="S")
    assert [m["content"] for m in plan.new_turns] == ["a", "two"]


def test_distinct_sessions_do_not_share_a_deepseek_chat():
    db = _tmp_db()
    t = ConversationTracker(store=ConversationStore(db))
    _, s_a, _ = _turn(t, "SESS-A", [{"role": "user", "content": "hello A"}])
    _, s_b, _ = _turn(t, "SESS-B", [{"role": "user", "content": "hello B"}])
    assert s_a != s_b
    pa = t.plan_turn([{"role": "user", "content": "hello A"}], "", conversation_id="SESS-A")
    pb = t.plan_turn([{"role": "user", "content": "hello B"}], "", conversation_id="SESS-B")
    assert pa.prior_session_id == s_a and pb.prior_session_id == s_b


def test_parent_message_id_round_trips_as_int():
    """DeepSeek validates parent_message_id as a u32 — a stringified id 422s the next turn."""
    db = _tmp_db()
    store = ConversationStore(db)
    store.upsert(ConversationRecord(key="cid:X", ds_session_id="ds-1",
                                    parent_message_id=4242, last_used=time.time()))
    reloaded = ConversationStore(db).load_all()["cid:X"]
    assert reloaded.parent_message_id == 4242
    assert isinstance(reloaded.parent_message_id, int)


def test_ttl_default_is_long_enough_for_next_day_resume():
    """
    Regression: the default TTL was 1 hour, so a session resumed the next morning had its
    mapping evicted and lost the whole DeepSeek conversation.
    """
    t = ConversationTracker()
    assert t._ttl >= 7 * 24 * 3600, "TTL too short for realistic resume"


def test_stale_mapping_is_evicted_and_deleted_from_store():
    db = _tmp_db()
    store = ConversationStore(db)
    store.upsert(ConversationRecord(key="cid:OLD", ds_session_id="ds-old",
                                    parent_message_id=2, last_used=time.time() - 10_000))
    t = ConversationTracker(ttl=100.0, store=store)
    # Planning any turn triggers eviction of entries older than the TTL.
    t.plan_turn([{"role": "user", "content": "hi"}], "", conversation_id="NEW")
    assert "cid:OLD" not in t._convs
    assert "cid:OLD" not in ConversationStore(db).load_all()


def test_forget_drops_a_mapping():
    db = _tmp_db()
    t = ConversationTracker(store=ConversationStore(db))
    _turn(t, "S-FORGET", [{"role": "user", "content": "hi"}])
    assert t.forget("cid:S-FORGET") is True
    assert t.forget("cid:S-FORGET") is False        # idempotent
    # Gone from the durable store too, so a restart does not resurrect it.
    assert "cid:S-FORGET" not in ConversationStore(db).load_all()
    # The next turn therefore opens a FRESH DeepSeek chat.
    plan = t.plan_turn([{"role": "user", "content": "hi"}], "", conversation_id="S-FORGET")
    assert plan.is_new_session is True


def test_list_conversations_reports_the_mapping():
    db = _tmp_db()
    t = ConversationTracker(store=ConversationStore(db))
    _, session, parent = _turn(t, "S-LIST", [{"role": "user", "content": "hi"}])
    rows = t.list_conversations()
    row = next(r for r in rows if r["key"] == "cid:S-LIST")
    assert row["ds_session_id"] == session
    assert row["parent_message_id"] == parent
    assert row["idle_seconds"] < 5


def test_json_export_import_round_trip():
    """JSON export/import must preserve the mapping (backup / move between machines)."""
    db = _tmp_db()
    store = ConversationStore(db)
    store.upsert(ConversationRecord(key="cid:E1", ds_session_id="ds-e1",
                                    parent_message_id=8, sent_signatures=["user:abc"],
                                    last_used=time.time()))
    path = os.path.join(os.path.dirname(db), "export.json")
    assert store.export_json(path) == 1

    payload = json.load(open(path))
    assert payload["version"] == 1
    assert payload["conversations"][0]["ds_session_id"] == "ds-e1"

    fresh = ConversationStore(_tmp_db())
    assert fresh.import_json(path) == 1
    rec = fresh.load_all()["cid:E1"]
    assert rec.ds_session_id == "ds-e1"
    assert rec.parent_message_id == 8
    assert rec.sent_signatures == ["user:abc"]


def test_prune_removes_only_old_rows():
    db = _tmp_db()
    store = ConversationStore(db)
    now = time.time()
    store.upsert(ConversationRecord(key="cid:new", ds_session_id="a", last_used=now))
    store.upsert(ConversationRecord(key="cid:old", ds_session_id="b",
                                    last_used=now - 40 * 86400))
    assert store.prune(30 * 86400) == 1
    remaining = store.load_all()
    assert "cid:new" in remaining and "cid:old" not in remaining


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    passed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {t.__name__}: {e}")
    print(f"\n{passed}/{len(tests)} passed")
