import asyncio
import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from pyrogram.enums import ChatType, MessageMediaType, StickerType
from pyrogram.file_id import FileId, FileType
from pyrogram.types import Chat, Message, Sticker

from tgc.pyro import crawl
from tgc.pyro.config import Config

CHAT = -1001


def sticker_msg(id: int, sticker_id: int) -> Message:
    file_id = FileId(file_type=FileType.STICKER, dc_id=2, media_id=sticker_id, access_hash=0, file_reference=b"").encode()
    sticker = Sticker(file_id=file_id, file_unique_id=f"uid{sticker_id}", type=StickerType.REGULAR, width=8, height=8,
                      is_animated=False, is_video=False, mime_type="image/webp", file_name="sticker.webp", file_size=9)
    return Message(id=id, date=datetime(2026, 1, 1), sticker=sticker, media=MessageMediaType.STICKER)


def text_msg(id: int) -> Message:
    msg = Message(id=id, date=datetime(2026, 1, 1))
    msg.text = type("Text", (str,), {"entities": None})(f"post {id}")
    return msg


class FakeClient:
    """
    Serves messages and media from memory, and records what was asked of it
    """
    def __init__(self, msgs: list[Message], fail_from: int | None = None):
        self.msgs = {m.id: m for m in msgs}
        self.fail_from = fail_from
        self.batches, self.downloads = [], []
        self.active = self.max_active = 0

    async def get_chat(self, chat_id):
        return Chat(id=chat_id, type=ChatType.CHANNEL, title="Test")

    async def get_messages(self, chat_id, ids, replies):
        ids = list(ids)
        self.batches.append(ids[0])
        if self.fail_from is not None and ids[0] >= self.fail_from:
            raise TimeoutError("fake")
        return [self.msgs.get(i) or Message(id=i, empty=True) for i in ids]

    def guess_extension(self, mime_type):
        return ".webp"

    async def handle_download(self, packet):
        _, directory, name, *_ = packet
        self.downloads.append(name)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0.01)
        self.active -= 1
        buf = io.BytesIO()
        Image.new("RGB", (8, 8)).save(buf, "WEBP")
        fp = Path(directory) / name
        fp.write_bytes(buf.getvalue())
        return str(fp)


class TestCrawl(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)

    def crawl(self, app: FakeClient, **kwargs) -> bool:
        cfg = Config(api_id=1, api_hash="", bot_token="", exports=[], concurrency=4)
        with patch.object(crawl, "app", app, create=True), patch.object(crawl, "cfg", cfg, create=True):
            return asyncio.run(crawl.process_chat(CHAT, self.path, {}, **kwargs))

    def posts(self) -> list[dict]:
        return json.loads((self.path / "posts.json").read_text())

    def test_incremental_only_fetches_the_end(self):
        msgs = [text_msg(i) for i in range(1, 1001)]
        self.assertTrue(self.crawl(FakeClient(msgs)))

        app = FakeClient(msgs + [text_msg(1001)])
        self.assertTrue(self.crawl(app))
        self.assertEqual(app.batches, [981])
        self.assertEqual([p["id"] for p in self.posts()], list(range(1, 1002)))

    def test_failed_fetch_keeps_existing_posts(self):
        msgs = [text_msg(i) for i in range(1, 501)]
        self.crawl(FakeClient(msgs))
        before = (self.path / "posts.json").read_bytes()

        for kwargs in ({"full": True}, {"full": False}):
            self.assertFalse(self.crawl(FakeClient(msgs, fail_from=201), **kwargs))
            self.assertEqual((self.path / "posts.json").read_bytes(), before)

    def test_failed_first_crawl_resumes(self):
        msgs = [text_msg(i) for i in range(1, 501)]
        self.assertFalse(self.crawl(FakeClient(msgs, fail_from=201)))
        self.assertEqual(len(self.posts()), 200)

        app = FakeClient(msgs)
        self.assertTrue(self.crawl(app))
        self.assertNotIn(1, app.batches)
        self.assertEqual([p["id"] for p in self.posts()], list(range(1, 501)))

    def test_stickers_download_once_and_concurrently(self):
        app = FakeClient([sticker_msg(i, i % 10) for i in range(1, 41)])
        self.crawl(app)
        self.assertEqual(len(app.downloads), 10)
        self.assertEqual(app.max_active, 4)

        posts = self.posts()
        self.assertEqual([p["id"] for p in posts], list(range(1, 41)))
        for p in posts:
            self.assertEqual(p["files"][0]["url"], f"media/sticker_uid{p['id'] % 10}.webp")
            self.assertEqual(p["files"][0]["thumb"], p["files"][0]["url"])

    def test_stickers_from_older_versions_are_kept(self):
        media = self.path / "media"
        media.mkdir()
        (media / "1.webp").write_bytes(b"old")
        app = FakeClient([sticker_msg(1, 1)])
        self.crawl(app)
        self.assertEqual(app.downloads, [])
        self.assertEqual(self.posts()[0]["files"][0]["url"], "media/1.webp")


if __name__ == "__main__":
    unittest.main()
