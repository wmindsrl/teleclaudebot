"""Upload size and extension policy for Telegram file handlers."""

from pathlib import Path

from config import MAX_UPLOAD_BYTES

BLOCKED_EXTENSIONS = frozenset({
    ".exe", ".bat", ".cmd", ".com", ".msi", ".scr",
    ".ps1", ".vbs", ".js", ".jar",
    ".sh", ".bash", ".zsh",
    ".dll", ".so", ".dylib",
    ".deb", ".rpm", ".apk",
})


def validate_upload(filename: str | None, size_bytes: int | None) -> tuple[bool, str]:
    """Return (allowed, reason_if_denied)."""
    if not filename:
        return False, "Nome file mancante."

    name = Path(filename).name
    if not name or name in (".", ".."):
        return False, "Nome file non valido."

    if size_bytes is not None and size_bytes > MAX_UPLOAD_BYTES:
        limit_mb = MAX_UPLOAD_BYTES / (1024 * 1024)
        return False, f"File troppo grande (max {limit_mb:.0f} MB)."

    ext = Path(name).suffix.lower()
    if ext in BLOCKED_EXTENSIONS:
        return False, f"Tipo file non consentito ({ext})."

    return True, ""
