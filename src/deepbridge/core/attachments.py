"""
Upload image/document attachments to DeepSeek and collect the ref_file_ids for a turn.

Images are forked to DeepSeek's vision model (true multimodal understanding) and require
the signed x-hif-* headers on the completion request; documents (PDFs) go through the
normal model with OCR text extraction. Upload failures are logged and skipped rather than
failing the turn — a turn that proceeds text-only is far better than an error.
"""
import logging
from typing import Any, Dict, List, Tuple

logger = logging.getLogger(__name__)


def upload_attachments(client, new_turns) -> Tuple[List[str], str, Dict[str, str]]:
    """
    Upload every attachment on `new_turns`.

    Returns (ref_file_ids, model_type, extra_headers) ready to pass to the chat call.
    """
    attachments: List[Dict[str, Any]] = []
    for m in new_turns:
        attachments.extend(m.get("attachments") or [])
    if not attachments:
        return [], "default", {}

    ref_ids: List[str] = []
    any_vision = False
    for att in attachments:
        is_image = att.get("kind") == "image"
        try:
            result = client.session.upload_image(
                att["data"],
                media_type=att.get("media_type", "image/png"),
                filename=att.get("filename", "upload.bin"),
                vision=is_image,
            )
        except Exception as e:
            logger.warning("attachment upload raised: %s", e)
            continue
        if not isinstance(result, dict) or result.get("error"):
            logger.warning("attachment upload failed: %s", (result or {}).get("error"))
            continue
        ref_ids.append(result["file_id"])
        if result.get("vision"):
            any_vision = True
        logger.info("attachment uploaded: %s (vision=%s)",
                    result["file_id"], result.get("vision"))

    if not ref_ids:
        return [], "default", {}

    extra_headers: Dict[str, str] = {}
    if any_vision:
        try:
            extra_headers = client.session.get_hif_headers() or {}
        except Exception as e:
            logger.warning("HIF header fetch failed: %s", e)
    return ref_ids, ("vision" if any_vision else "default"), extra_headers
