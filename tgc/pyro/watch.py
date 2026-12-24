import asyncio
import json
import traceback
from pathlib import Path

from hypy_utils import json_stringify, printc
from pyrogram import filters, idle
from pyrogram.handlers import DeletedMessagesHandler, EditedMessageHandler, MessageHandler
from pyrogram.types import Message

from . import crawl
from .grouper import group_msgs

# Seconds to wait for more changes before saving, so that all parts of an album arrive together
SETTLE_TIME = 3

# Number of message IDs to re-check at a time, which leaves room for whole albums within the limit of 200
SCAN_SIZE = 150


async def update_posts(chat_id: int, path: Path, export: dict, ids: set[int], msgs: list[Message] = ()):
    """
    Bring the posts that contain the given messages up to date

    :param ids: IDs of the messages that were added, edited or deleted
    :param msgs: Messages that are already known. The others are fetched.
    """
    posts: list[dict] = json.loads((path / "posts.json").read_text(encoding="utf-8"))
    groups = {str(m.media_group_id) for m in msgs if m.media_group_id}

    # An album is one post made of several messages, so all of them are needed to rebuild it
    old, rest = [], []
    for p in posts:
        changed = crawl.get_post_ids(p) & ids or str(p.get('media_group_id')) in groups
        (old if changed else rest).append(p)

    found = {m.id: m for m in msgs}
    missing = sorted(ids.union(*map(crawl.get_post_ids, old)) - found.keys())
    for i in range(0, len(missing), 200):
        fetched = await crawl.app.get_messages(chat_id, missing[i:i + 200], replies=0)
        found.update({m.id: m for m in fetched if not m.empty})

    if not found and len(old) > 20:
        printc(f"&eTelegram returned none of {len(old)} known posts, keeping them")
        return

    msgs = [found[i] for i in sorted(found)]
    results = await crawl.process_messages(msgs, path, export)
    if msgs:
        await crawl.download_custom_emojis(msgs, results, path)
    new = json.loads(json_stringify(group_msgs(results, lookup_posts=rest)))

    if new != old:
        crawl.save_posts(sorted(rest + new, key=lambda p: p['id']), path, export)
        printc(f"&aSaved {len(new)} posts (previously {len(old)})")


class Watcher:
    """
    Keeps one export up to date
    """
    def __init__(self, export: dict):
        self.export = export
        self.chat_id = int(export["chat_id"])
        self.path = Path(export["path"])
        self.scan_minutes: float = export.get('scan_minutes', 10)
        # Changed messages by ID, or None if the message has to be fetched
        self.changes: dict[int, Message | None] = {}
        self.has_changes = asyncio.Event()
        # Only one task can update posts.json at a time
        self.lock = asyncio.Lock()

    async def on_message(self, _, msg: Message):
        self.changes[msg.id] = msg
        self.has_changes.set()

    async def on_deleted(self, _, msgs: list[Message]):
        self.changes.update({m.id: None for m in msgs})
        self.has_changes.set()

    def listen(self):
        chat = filters.chat(self.chat_id)
        crawl.app.add_handler(MessageHandler(self.on_message, chat))
        crawl.app.add_handler(EditedMessageHandler(self.on_message, chat))
        crawl.app.add_handler(DeletedMessagesHandler(self.on_deleted, chat))

    async def update(self, ids: set[int], msgs: list[Message] = ()):
        try:
            async with self.lock:
                await update_posts(self.chat_id, self.path, self.export, ids, msgs)
        except Exception:
            # Keep watching. The scan picks up whatever was missed here.
            traceback.print_exc()

    async def save_changes(self):
        while True:
            await self.has_changes.wait()
            await asyncio.sleep(SETTLE_TIME)
            self.has_changes.clear()
            changes, self.changes = self.changes, {}
            await self.update(set(changes), [m for m in changes.values() if m])

    async def scan(self):
        """
        Re-check all posts from new to old, a few at a time to stay below Telegram's rate limit. This finds
        changes that were made while offline, or that Telegram didn't report.
        """
        while True:
            posts = json.loads((self.path / "posts.json").read_text(encoding="utf-8"))
            last = max((max(crawl.get_post_ids(p)) for p in posts), default=0)
            # Start past the last known post, in case a new one was missed
            for end in range(last + SCAN_SIZE // 2, 0, -SCAN_SIZE):
                await asyncio.sleep(self.scan_minutes * 60)
                await self.update(set(range(max(1, end - SCAN_SIZE + 1), end + 1)))


async def watch(full: bool = False, overlap: int | None = None) -> bool:
    watchers = [Watcher(e) for e in crawl.cfg.exports]

    # Listen before crawling, so that nothing gets lost in between
    for w in watchers:
        w.listen()
    if not await crawl.run_app(full=full, overlap=overlap):
        return False

    printc("&aWatching for changes...")
    tasks = [asyncio.create_task(idle())]
    for w in watchers:
        tasks.append(asyncio.create_task(w.save_changes()))
        if w.scan_minutes:
            tasks.append(asyncio.create_task(w.scan()))

    # Only idle() ends by itself, when asked to stop. Any other task that ends has failed.
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in pending:
        t.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    for t in done:
        t.result()
    return True
