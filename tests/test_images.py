"""Tests for image/PDF attachment handling: extraction, upload wiring, vision routing."""
import sys
import os
import base64

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.proxy import anthropic_api

_B64 = base64.b64encode(b"fake-image-bytes").decode()


def _img_block(mt="image/png"):
    return {"type": "image", "source": {"type": "base64", "media_type": mt, "data": _B64}}


def _pdf_block():
    return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": _B64}}


# ---- extraction ----

def test_extract_image_block():
    atts = anthropic_api._extract_attachments([_img_block(), {"type": "text", "text": "what's this?"}])
    assert len(atts) == 1
    assert atts[0]["kind"] == "image"
    assert atts[0]["media_type"] == "image/png"
    assert atts[0]["data"] == _B64
    assert atts[0]["filename"].endswith(".png")


def test_extract_pdf_block():
    atts = anthropic_api._extract_attachments([_pdf_block()])
    assert atts[0]["kind"] == "document"
    assert atts[0]["filename"].endswith(".pdf")


def test_extract_skips_url_source():
    block = {"type": "image", "source": {"type": "url", "url": "http://x/y.png"}}
    assert anthropic_api._extract_attachments([block]) == []


def test_anthropic_to_internal_preserves_attachments():
    data = {"messages": [{"role": "user", "content": [_img_block(), {"type": "text", "text": "describe"}]}]}
    messages, _ = anthropic_api.anthropic_to_internal(data)
    assert messages[0]["role"] == "user"
    assert messages[0]["content"] == "describe"
    assert "attachments" in messages[0]
    assert messages[0]["attachments"][0]["kind"] == "image"


# ---- end-to-end upload wiring ----

def test_run_turn_attaches_image_without_vision_routing():
    """
    Images attach to the ordinary `default` completion, exactly as chat.deepseek.com
    does. Forking to the vision model (fork_file_task + model_type="vision") made
    DeepSeek answer with an empty stream, so no image ever got a reply.
    """
    from src.api.models import ChatResponse, Choice, ChatMessage
    from src.deepbridge.core import turn as turn_core
    from tests.helpers import make_service

    captured = {}

    class MockSession:
        def upload_image(self, b64, media_type="image/png", filename="x"):
            captured["uploaded"] = {"media_type": media_type, "filename": filename}
            return {"file_id": "vfile_123", "status": "SUCCESS"}

    class MockClient:
        session = MockSession()
        def create_session(self): return "S1"
        def chat(self, prompt, chat_session_id=None, parent_message_id=None,
                 ref_file_ids=None, model_type="default", extra_headers=None, **kw):
            captured["chat"] = {"ref_file_ids": ref_file_ids, "model_type": model_type,
                                "extra_headers": extra_headers}
            return ChatResponse(id="1", message_id=1,
                choices=[Choice(message=ChatMessage(role="assistant", content="A red apple on a table."))])

    service = make_service(client=MockClient())

    messages = [{"role": "user", "content": "what is in this image?",
                 "attachments": [{"kind": "image", "media_type": "image/png",
                                  "data": _B64, "filename": "photo.png"}]}]
    text, calls = turn_core.run_turn(service, messages, None)

    assert captured["uploaded"]["media_type"] == "image/png"
    assert captured["chat"]["ref_file_ids"] == ["vfile_123"]
    assert captured["chat"]["model_type"] == "default", "must not route images to vision"
    assert not captured["chat"]["extra_headers"], "no HIF headers are needed"
    assert "apple" in text


def test_run_turn_pdf_attaches_on_default_model():
    from src.api.models import ChatResponse, Choice, ChatMessage
    from src.deepbridge.core import turn as turn_core
    from tests.helpers import make_service

    captured = {}

    class MockSession:
        def upload_image(self, b64, media_type="image/png", filename="x"):
            captured["media_type"] = media_type
            return {"file_id": "doc_9", "status": "SUCCESS"}

    class MockClient:
        session = MockSession()
        def create_session(self): return "S1"
        def chat(self, prompt, ref_file_ids=None, model_type="default", extra_headers=None, **kw):
            captured["model_type"] = model_type
            captured["ref"] = ref_file_ids
            return ChatResponse(id="1", message_id=1,
                choices=[Choice(message=ChatMessage(role="assistant", content="This PDF is an invoice."))])

    service = make_service(client=MockClient())

    messages = [{"role": "user", "content": "summarize this pdf",
                 "attachments": [{"kind": "document", "media_type": "application/pdf",
                                  "data": _B64, "filename": "doc.pdf"}]}]
    turn_core.run_turn(service, messages, None)
    assert captured["media_type"] == "application/pdf"
    assert captured["model_type"] == "default"
    assert captured["ref"] == ["doc_9"]


def test_run_turn_upload_failure_falls_back_to_text():
    from src.api.models import ChatResponse, Choice, ChatMessage
    from src.deepbridge.core import turn as turn_core
    from tests.helpers import make_service

    class MockSession:
        def upload_image(self, *a, **k): return {"error": "file parse timeout"}
        def get_hif_headers(self): return {}

    class MockClient:
        session = MockSession()
        def create_session(self): return "S1"
        def chat(self, prompt, ref_file_ids=None, model_type="default", **kw):
            assert ref_file_ids is None, "failed upload must not pass a ref id"
            return ChatResponse(id="1", message_id=1,
                choices=[Choice(message=ChatMessage(role="assistant", content="I couldn't see an image."))])

    service = make_service(client=MockClient())

    messages = [{"role": "user", "content": "what is this?",
                 "attachments": [{"kind": "image", "media_type": "image/png", "data": _B64, "filename": "x.png"}]}]
    text, calls = turn_core.run_turn(service, messages, None)
    assert text  # still returns a text answer, no crash


def test_image_mid_conversation_keeps_the_existing_session():
    """
    An image arriving mid-conversation attaches to the session already in use — the same
    thing the web UI does (verified against a live chat that answered a screenshot at
    parent_message_id=36). Starting a new session here would silently drop DeepSeek's
    server-side context for the turn.
    """
    from src.api.models import ChatResponse, Choice, ChatMessage
    from src.deepbridge.core import turn as turn_core
    from tests.helpers import make_service

    captured = {}

    class MockSession:
        def upload_image(self, b64, media_type="image/png", filename="x"):
            return {"file_id": "vfile_9", "status": "SUCCESS"}

    class MockClient:
        session = MockSession()
        def create_session(self):
            captured["created"] = captured.get("created", 0) + 1
            return f"S{captured['created']}"
        def chat(self, prompt, chat_session_id=None, parent_message_id=None,
                 ref_file_ids=None, model_type="default", **kw):
            captured["session"] = chat_session_id
            captured["parent"] = parent_message_id
            captured["model_type"] = model_type
            captured["ref"] = ref_file_ids
            return ChatResponse(id="1", message_id=7,
                choices=[Choice(message=ChatMessage(role="assistant", content="A permissions editor."))])

    service = make_service(client=MockClient())

    # Prior text-only turn establishes the session the next turn should resume.
    turn_core.run_turn(service, [{"role": "user", "content": "hello"}],
                       None, conversation_id="c1")
    established = captured["session"]
    created_before = captured["created"]

    turn_core.run_turn(service, [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "A permissions editor."},
        {"role": "user", "content": "what is this?",
         "attachments": [{"kind": "image", "media_type": "image/png",
                          "data": _B64, "filename": "p.png"}]},
    ], None, conversation_id="c1")

    assert captured["ref"] == ["vfile_9"], "the image must be attached"
    assert captured["model_type"] == "default", "images do not switch the model"
    assert captured["session"] == established, "the image turn must reuse the session"
    assert captured["created"] == created_before, "no extra session may be created"


if __name__ == "__main__":
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    for t in tests:
        try: t(); print(f"  PASS  {t.__name__}"); passed += 1
        except Exception: print(f"  FAIL  {t.__name__}"); traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
    sys.exit(0 if passed == len(tests) else 1)
