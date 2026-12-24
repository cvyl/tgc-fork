import asyncio
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from pyrogram.enums import MessageMediaType
from pyrogram.file_id import FileId, FileType, ThumbnailSource
from pyrogram.types import Message, Photo

from test_crawl import CHAT, FakeClient, text_msg
from tgc.pyro import crawl, watch
from tgc.pyro.config import Config


def photo_msg(id: int, group: int | None = None, caption: str | None = None) -> Message:
    file_id = FileId(file_type=FileType.PHOTO, dc_id=2, media_id=id, access_hash=0, file_reference=b"",
                     thumbnail_source=ThumbnailSource.THUMBNAIL, thumbnail_file_type=FileType.PHOTO,
                     thumbnail_size="x", volume_id=0, local_id=0).encode()
    photo = Photo(file_id=file_id, file_unique_id=f"p{id}", width=8, height=8, file_size=9, date=datetime(2026, 1, 1))
    msg = Message(id=id, date=datetime(2026, 1, 1), photo=photo, media=MessageMediaType.PHOTO, media_group_id=group)
    if caption:
        msg.caption = type("Text", (str,), {"entities": None})(caption)
    return msg


def edited(msg: Message, text: str) -> Message:
    msg.text = type("Text", (str,), {"entities": None})(text)
    return msg


class TestWatch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        msgs = [text_msg(1), text_msg(2)] + [photo_msg(i, 77, "album" if i == 3 else None) for i in (3, 4, 5)]
        self.app = FakeClient(msgs)
        cfg = Config(api_id=1, api_hash="", bot_token="", exports=[])
        for name, value in (("app", self.app), ("cfg", cfg)):
            p = patch.object(crawl, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        await crawl.process_chat(CHAT, self.path, {})
        self.app.batches.clear()

    async def update(self, ids: set[int], msgs=()):
        await watch.update_posts(CHAT, self.path, {}, ids, msgs)

    def posts(self) -> dict[int, dict]:
        return {p["id"]: p for p in json.loads((self.path / "posts.json").read_text())}

    async def test_new_post_needs_no_request(self):
        await self.update({6}, [text_msg(6)])
        self.assertEqual(list(self.posts()), [1, 2, 3, 6])
        self.assertEqual(self.app.batches, [])

    async def test_edit_replaces_post(self):
        await self.update({1}, [edited(text_msg(1), "changed")])
        self.assertEqual(self.posts()[1]["text"], "changed")
        self.assertEqual(list(self.posts()), [1, 2, 3])

    async def test_edited_caption_keeps_whole_album(self):
        await self.update({3}, [photo_msg(3, 77, "changed")])
        album = self.posts()[3]
        self.assertEqual(album["text"], "changed")
        self.assertEqual([i["url"] for i in album["images"]], [f"media/{i}.jpg" for i in (3, 4, 5)])

    async def test_late_album_part_joins_album(self):
        self.app.msgs[6] = photo_msg(6, 77)
        await self.update({6}, [self.app.msgs[6]])
        self.assertEqual(list(self.posts()), [1, 2, 3])
        self.assertEqual(len(self.posts()[3]["images"]), 4)

    async def test_deletions(self):
        del self.app.msgs[2], self.app.msgs[4]
        await self.update({2, 4})
        self.assertEqual(list(self.posts()), [1, 3])
        self.assertEqual([i["url"] for i in self.posts()[3]["images"]], ["media/3.jpg", "media/5.jpg"])

    async def test_unchanged_posts_are_not_written(self):
        before = (self.path / "posts.json").stat().st_mtime_ns
        await self.update(set(range(1, 100)))
        self.assertEqual((self.path / "posts.json").stat().st_mtime_ns, before)

    async def test_empty_response_does_not_wipe_posts(self):
        self.app.msgs = {i: text_msg(i) for i in range(1, 51)}
        await crawl.process_chat(CHAT, self.path, {}, full=True)
        self.app.msgs = {}
        await self.update(set(range(1, 51)))
        self.assertEqual(len(self.posts()), 50)

    async def test_live_changes_and_scan(self):
        w = watch.Watcher({"chat_id": CHAT, "path": str(self.path), "scan_minutes": 0.05 / 60})
        self.app.msgs[1] = edited(text_msg(1), "missed edit")
        with patch.object(watch, "SETTLE_TIME", 0.01):
            tasks = [asyncio.create_task(w.save_changes()), asyncio.create_task(w.scan())]
            for i in (6, 7):
                self.app.msgs[i] = photo_msg(i, 88)
                await w.on_message(None, self.app.msgs[i])
            await asyncio.sleep(0.5)
            for t in tasks:
                self.assertFalse(t.done())
                t.cancel()
        posts = self.posts()
        self.assertEqual(posts[1]["text"], "missed edit")
        self.assertEqual(len(posts[6]["images"]), 2)
        self.assertEqual(list(posts), [1, 2, 3, 6])


if __name__ == "__main__":
    unittest.main()
