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

def _upload_bot_api(files: list[Path], token: str, chat: str, tag: str) -> tuple[int, int]:
    failed = skipped = 0
    for f in files:
        size = f.stat().st_size
        if size > _BOT_API_LIMIT:
            wpr(f"Skipping '{f.name}' ({_mb(size)}): over the Bot API 50 MB limit. Set TG_API_ID and TG_API_HASH to send files up to 2 GB")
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
        wpr("TG_API_ID/TG_API_HASH not set: using Bot API, files over 50 MB will be skipped")
        failed, skipped = _upload_bot_api(files, token, chat, tag)

    if failed:
        abort(f"{failed} file(s) failed to upload")
    sent = len(files) - failed - skipped
    if skipped:
        wpr(f"Sent {sent} file(s) to Telegram, skipped {skipped} (too large)")
    else:
        pr(f"All {sent} file(s) sent to Telegram")

if __name__ == "__main__":
    main()
