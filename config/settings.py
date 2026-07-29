import os
from dotenv import load_dotenv

load_dotenv()


class Settings:
    # DeepSeek web login (used for the one-time browser auto-login).
    DEEPSEEK_EMAIL = os.getenv("DEEPSEEK_EMAIL")
    DEEPSEEK_PASSWORD = os.getenv("DEEPSEEK_PASSWORD")

    # Browser / login timeouts (seconds).
    BROWSER_LAUNCH_TIMEOUT = int(os.getenv("BROWSER_LAUNCH_TIMEOUT", 30))
    CHALLENGE_TIMEOUT = int(os.getenv("CHALLENGE_TIMEOUT", 120))
    LOGIN_TIMEOUT = int(os.getenv("LOGIN_TIMEOUT", 90))

    # User-agent for the persistent Chromium profile.
    DEFAULT_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )

    # --- Conversation / resume ---
    # How long a Claude Code session -> DeepSeek chat mapping is retained. This is what
    # makes `claude --resume` work: a returning session id resumes its existing DeepSeek
    # chat (with all server-side context) instead of starting a new one.
    #
    # Default 30 days, NOT one hour. Claude Code sessions are resumed days later — the
    # earlier 1h TTL silently evicted the mapping overnight, so a next-morning resume
    # abandoned the DeepSeek chat and lost the whole conversation's context.
    CONVERSATION_TTL_SECONDS = float(
        os.getenv("CONVERSATION_TTL_SECONDS", 30 * 24 * 3600))
    # Cap on retained conversations (LRU-evicted beyond this).
    MAX_CONVERSATIONS = int(os.getenv("MAX_CONVERSATIONS", 2000))

    # Port the proxy listens on.
    PROXY_PORT = int(os.getenv("PROXY_PORT", 5051))

    # Interface to bind. Defaults to LOOPBACK, not 0.0.0.0: this endpoint drives a
    # logged-in DeepSeek account and has no authentication, so binding all interfaces
    # exposed the account to every device on the LAN. Set PROXY_HOST=0.0.0.0 deliberately
    # (e.g. to reach it from a container) and put your own auth in front of it.
    PROXY_HOST = os.getenv("PROXY_HOST", "127.0.0.1")

    # Reject request bodies larger than this (bytes). Claude Code legitimately sends
    # 100-200KB system prompts, so the cap is generous — it exists to stop a runaway or
    # malformed client from exhausting memory, since the whole body is buffered.
    MAX_REQUEST_BYTES = int(os.getenv("MAX_REQUEST_BYTES", 32 * 1024 * 1024))

    # Number of waitress worker threads.
    SERVER_THREADS = int(os.getenv("SERVER_THREADS", 8))

    # Keep at most this many debug dumps per kind (turn_*/meta_*) when DEEPSEEK_DEBUG=1.
    # Dumps contain full prompts, so they are both large and sensitive; unbounded growth
    # filled data/debug indefinitely.
    DEBUG_KEEP_FILES = int(os.getenv("DEBUG_KEEP_FILES", 200))


settings = Settings()
