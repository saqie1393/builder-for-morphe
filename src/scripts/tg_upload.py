# ---------------------------------------------------------
# Upload build outputs (APKs / root modules) to Telegram.
# Added to builder-for-morphe as a modification of uni-apks (GNU GPLv3).
# See the AUTHORS file in the root directory for details.
#
# Two modes:
#  - TG_API_ID + TG_API_HASH set (from https://my.telegram.org): the bot logs in over
#    MTProto with Telethon and can send files up to 2 GB.
#  - Otherwise: plain Bot API sendDocument, which Telegram limits to 50 MB per file.
#
# Run with: uv run --with "telethon>=1.40,<2" python -m src.scripts.tg_upload <dir>
# ---------------------------------------------------------

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

from curl_cffi import requests as curl_requests

from src.core.logger import abort, epr, pr, wpr

_BOT_API_LIMIT = 50 * 1024 * 1024
_MTPROTO_LIMIT = 2000 * 1024 * 1024
_EXTS = (".apk", ".apks", ".zip")


def _chat_target(chat: str) -> int | str:
    chat = chat.strip()
    return int(chat) if re.fullmatch(r"-?\d+", chat) else chat

def _mb(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB"

def _collect(directory: Path) -> list[Path]:
    return sorted(f for f in directory.iterdir() if f.is_file() and f.suffix in _EXTS)

def _caption(file: Path, tag: str) -> str:
    return f"{file.name}\n{tag}" if tag else file.name

def _release_url(file: Path, tag: str) -> str:
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if not repo or not tag:
        return ""
    return f"https://github.com/{repo}/releases/download/{quote(tag)}/{quote(file.name)}"

def _send_download_links(files: list[Path], token: str, chat: str, tag: str) -> bool:
    """For files the Bot API can't upload: one message with a GitHub download button per file."""
    buttons: list[list[dict[str, str]]] = []
    lines = [f"📦 {tag or 'New build'}: these files are larger than Telegram's 50 MB bot upload limit. Download them from GitHub:"]
    for f in files:
        url = _release_url(f, tag)
        lines.append(f"• {f.name} ({_mb(f.stat().st_size)})")
        if url:
            label = f.name if len(f.name) <= 48 else f"{f.name[:45]}..."
            buttons.append([{"text": f"⬇️ {label}", "url": url}])
    payload: dict[str, object] = {"chat_id": _chat_target(chat), "text": "\n".join(lines), "link_preview_options": {"is_disabled": True}}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    try:
        with curl_requests.Session() as session:
            resp = session.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=(5, 20))
        if resp.status_code == 200:
            pr(f"Sent download links for {len(files)} large file(s)")
            return True
        epr(f"Telegram API error {resp.status_code} while sending download links: {resp.text[:300]}")
    except Exception as exc:
        epr(f"Could not send download links: {exc}")
    return False

def _upload_bot_api(files: list[Path], token: str, chat: str, tag: str) -> tuple[int, int]:
    failed = skipped = 0
    too_big: list[Path] = []
    for f in files:
        size = f.stat().st_size
        if size > _BOT_API_LIMIT:
            wpr(f"'{f.name}' ({_mb(size)}) is over the Bot API 50 MB limit: sending a download link instead (TG_API_ID/TG_API_HASH allow direct uploads up to 2 GB)")
            too_big.append(f)
            skipped += 1
            continue

        pr(f"Sending '{f.name}' ({_mb(size)}) via Bot API")
        result = subprocess.run(
            ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
             "--form-string", f"chat_id={chat}", "--form-string", f"caption={_caption(f, tag)}",
             "-F", f"document=@{f}", f"https://api.telegram.org/bot{token}/sendDocument"],
            capture_output=True, text=True, check=False,
        )
        if result.stdout.strip() != "200":
            failed += 1
            epr(f"Failed to send '{f.name}' (HTTP {result.stdout.strip() or '?'}) {result.stderr.strip()}")
    if too_big and not _send_download_links(too_big, token, chat, tag):
        failed += len(too_big)
        skipped -= len(too_big)
    return failed, skipped

async def _upload_mtproto(files: list[Path], token: str, chat: str, api_id: int, api_hash: str, tag: str) -> tuple[int, int]:
    from telethon import TelegramClient, errors  # type: ignore[import-not-found]
    from telethon.sessions import StringSession  # type: ignore[import-not-found]

    failed = skipped = 0
    async with TelegramClient(StringSession(), api_id, api_hash) as client:  # type: ignore[misc]
        await client.start(bot_token=token)  # type: ignore[misc]
        target = await client.get_input_entity(_chat_target(chat))  # type: ignore[misc]
        for f in files:
            size = f.stat().st_size
            if size > _MTPROTO_LIMIT:
                wpr(f"Skipping '{f.name}' ({_mb(size)}): over Telegram's 2 GB limit")
                skipped += 1
                continue

            pr(f"Sending '{f.name}' ({_mb(size)}) via MTProto")
            for attempt in range(1, 4):
                try:
                    await client.send_file(target, f, caption=_caption(f, tag), force_document=True)  # type: ignore[misc]
                    break
                except errors.FloodWaitError as exc:  # type: ignore[misc]
                    wait = int(exc.seconds) + 1  # type: ignore[misc]
                    wpr(f"Telegram flood wait, sleeping {wait}s (attempt {attempt}/3)")
                    await asyncio.sleep(wait)
                except Exception as exc:
                    epr(f"Failed to send '{f.name}' (attempt {attempt}/3): {exc}")
                    await asyncio.sleep(5)
            else:
                failed += 1
    return failed, skipped

def main() -> None:
    if len(sys.argv) != 2:
        abort("Usage: tg_upload.py <directory>")

    token, chat = os.getenv("TG_TOKEN", ""), os.getenv("TG_CHAT", "")
    if not token or not chat:
        abort("TG_TOKEN and TG_CHAT must be set")

    directory = Path(sys.argv[1])
    files = _collect(directory) if directory.is_dir() else []
    if not files:
        wpr(f"No .apk, .apks or .zip files found in '{directory}'")
        return

    tag = os.getenv("TAG", "")
    api_id, api_hash = os.getenv("TG_API_ID", "").strip(), os.getenv("TG_API_HASH", "").strip()
    if api_id and api_hash:
        if not api_id.isdigit():
            abort("TG_API_ID must be a number")
        failed, skipped = asyncio.run(_upload_mtproto(files, token, chat, int(api_id), api_hash, tag))
    else:
        pr("TG_API_ID/TG_API_HASH not set: using the Bot API (files over 50 MB are posted as GitHub download links)")
        failed, skipped = _upload_bot_api(files, token, chat, tag)

    if failed:
        abort(f"{failed} file(s) failed to upload")
    sent = len(files) - failed - skipped
    if skipped:
        pr(f"Sent {sent} file(s) to Telegram, {skipped} large file(s) as download links")
    else:
        pr(f"All {sent} file(s) sent to Telegram")

if __name__ == "__main__":
    main()
