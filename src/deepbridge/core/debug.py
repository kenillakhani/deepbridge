"""
Optional request/response dumps for troubleshooting (DEEPSEEK_DEBUG=1).

Dumps hold the COMPLETE prompt sent to DeepSeek — your source code, CLAUDE.md, tool output —
so they are both bulky and sensitive. Two consequences are handled here: the auth header is
redacted from captured request metadata, and files are rotated so a long debugging session
cannot fill the disk.
"""
import json
import logging
import os
import threading

logger = logging.getLogger(__name__)


class DebugDumper:
    """Writes numbered dumps under `directory`, keeping at most `keep` of each kind."""

    def __init__(self, directory: str, keep: int = 200, enabled: bool = False):
        self._dir = directory
        self._keep = keep
        self.enabled = enabled
        self._lock = threading.Lock()
        self._seq = {"turn_": 0, "meta_": 0}

    def _next_path(self, prefix: str, ext: str) -> str:
        with self._lock:
            self._seq[prefix] = self._seq.get(prefix, 0) + 1
            n = self._seq[prefix]
        os.makedirs(self._dir, exist_ok=True)
        return os.path.join(self._dir, f"{prefix}{n:03d}.{ext}")

    def _rotate(self, prefix: str) -> None:
        """Keep only the newest `keep` files for one prefix."""
        try:
            names = sorted(n for n in os.listdir(self._dir) if n.startswith(prefix))
            for stale in (names[:-self._keep] if len(names) > self._keep else []):
                try:
                    os.remove(os.path.join(self._dir, stale))
                except OSError:
                    pass
        except OSError:
            pass

    def dump_turn(self, messages, tools, plan, prompt, raw, calls) -> None:
        """Record one translated turn: what we sent DeepSeek and what it replied."""
        if not self.enabled:
            return
        try:
            tool_names = [(t.get("function", t) or {}).get("name") for t in (tools or [])]
            path = self._next_path("turn_", "txt")
            with open(path, "w") as f:
                f.write(f"=== is_new_session={plan.is_new_session} tools={tool_names}\n")
                f.write(f"=== incoming roles: {[m.get('role') for m in messages]}\n")
                f.write(f"=== parsed tool calls: {[(c.name, c.arguments) for c in calls]}\n")
                f.write(f"\n===== PROMPT SENT TO DEEPSEEK ({len(prompt)} chars) =====\n")
                f.write(prompt)
                f.write(f"\n\n===== RAW DEEPSEEK REPLY ({len(raw)} chars) =====\n")
                f.write(raw)
            logger.info("DEBUG dump -> %s (prompt=%d raw=%d calls=%d)",
                        path, len(prompt), len(raw), len(calls))
            self._rotate("turn_")
        except Exception as e:
            logger.warning("debug dump failed: %s", e)

    def dump_request_meta(self, data, headers, query) -> None:
        """
        Record the client's request identity (model, metadata, headers, image blocks).

        This is how the stable conversation key was originally identified — Claude Code's
        `metadata.user_id` carries the session id that makes resume work.
        """
        if not self.enabled:
            return
        try:
            safe_headers = {
                k: ("<redacted>" if k.lower() in ("authorization", "x-api-key") else v)
                for k, v in headers.items()
            }
            image_blocks = []
            for m in data.get("messages", []):
                content = m.get("content")
                if not isinstance(content, list):
                    continue
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "image":
                        src = b.get("source", {}) or {}
                        image_blocks.append({
                            "source_type": src.get("type"),
                            "media_type": src.get("media_type"),
                            "data_len": len(src.get("data", "")) if src.get("data") else 0,
                            "url": src.get("url"),
                            "file_id": src.get("file_id"),
                        })
            info = {
                "model": data.get("model"),
                "metadata": data.get("metadata"),
                "query": query,
                "headers": safe_headers,
                "n_messages": len(data.get("messages", [])),
                "system_type": type(data.get("system")).__name__,
                "image_blocks": image_blocks,
            }
            if image_blocks:
                logger.info("IMAGE request: %d image block(s) %s", len(image_blocks),
                            [(b["source_type"], b["media_type"]) for b in image_blocks])
            path = self._next_path("meta_", "json")
            with open(path, "w") as f:
                json.dump(info, f, indent=2)
            logger.info("DEBUG meta -> %s (model=%s)", path, data.get("model"))
            self._rotate("meta_")
        except Exception as e:
            logger.warning("debug meta failed: %s", e)
