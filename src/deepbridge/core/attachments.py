"""
Upload image/document attachments to DeepSeek and collect the ref_file_ids for a turn.

Files are attached exactly as uploaded, on whatever session the conversation is already
using — the same thing chat.deepseek.com does. Upload failures are logged and skipped
rather than failing the turn: a turn that proceeds text-only is far better than an error.

There is deliberately no "vision mode" here. Routing images through DeepSeek's vision
fork (fork_file_task + model_type="vision") is what broke image support outright: the
completion came back as a bare ready+close with no content, so every uploaded image
produced an empty reply. Captured traffic from the real web UI shows it forks nothing and
sends model_type=null, which answers image questions correctly — including on a session
that has already run many text turns.
"""
import logging
from typing import Any, Dict, List, Tuple

logger = logging.getLogger(__name__)


def upload_attachments(client, new_turns) -> Tuple[List[str], str, Dict[str, str]]:
    """
    Upload every attachment on `new_turns`.

    Returns (ref_file_ids, model_type, extra_headers) ready to pass to the chat call.
    `model_type` is always "default" and `extra_headers` always empty; both are kept so
    the call sites stay uniform with the non-attachment path.
    """
    attachments: List[Dict[str, Any]] = []
    for m in new_turns:
        attachments.extend(m.get("attachments") or [])
    if not attachments:
        return [], "default", {}

    ref_ids: List[str] = []
    for att in attachments:
        try:
            result = client.session.upload_image(
                att["data"],
                media_type=att.get("media_type", "image/png"),
                filename=att.get("filename", "upload.bin"),
            )
        except Exception as e:
            logger.warning("attachment upload raised: %s", e)
            continue
        if not isinstance(result, dict) or result.get("error"):
            logger.warning("attachment upload failed: %s", (result or {}).get("error"))
            continue
        ref_ids.append(result["file_id"])
        logger.info("attachment uploaded: %s (status=%s)",
                    result["file_id"], result.get("status"))

    return ref_ids, "default", {}
