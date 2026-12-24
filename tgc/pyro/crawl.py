import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path

from PIL import Image
from hypy_utils import printc, json_stringify, write
from hypy_utils.dict_utils import remove_keys
from pyrogram import Client
from pyrogram.file_id import FileId
from pyrogram.types import User, Chat, Message, Sticker

from .config import load_config, Config
from .consts import HTML
from .convert import convert_text, convert_media_dict
from .download_media import download_media, has_media, guess_ext, download_media_urlsafe, run_locked
from .grouper import group_msgs
from ..convert_export import remove_nones
from ..convert_media_types import tgs_to_apng
from ..dice_helper import download_dice_animation
from ..image_opt import create_webp_thumbnail, optimize_post_images
from ..rich_message import rich_blocks_to_html
from ..rss.posts_to_feed import posts_to_feed, FeedMeta


def effective_text(msg: Message) -> str | None:
    """
    Get effective text of a message in HTML
    """
    if msg.text:
        return convert_text(msg.text, msg.text.entities)
    if msg.caption:
        return convert_text(msg.caption, msg.caption.entities)
    if getattr(msg, 'dice', None):
        return None
    if getattr(msg, 'poll', None):
        q = msg.poll.question
        if hasattr(q, 'text'):
            entities = getattr(q, 'entities', None) or getattr(msg.poll, 'question_entities', None)
            return convert_text(q.text, entities)
        entities = getattr(msg.poll, 'question_entities', None)
        return convert_text(str(q), entities)
    if getattr(msg, 'game', None):
        return f"🎮 <b>{msg.game.title}</b>"
    if getattr(msg, 'giveaway', None):
        return f"🎁 <b>Giveaway</b>: {msg.giveaway.quantity} prizes"
    if getattr(msg, 'giveaway_winners', None):
        return f"🏆 <b>Giveaway Winners</b>: {msg.giveaway_winners.winner_count} winners"
    if getattr(msg, 'story', None):
        if getattr(msg.story, 'caption', None):
            return convert_text(msg.story.caption, getattr(msg.story, 'caption_entities', None))
        return "📖 <i>Story</i>"
    if getattr(msg, 'checklist', None):
        return f"☑️ <b>Checklist</b>: {msg.checklist.title}"
    if getattr(msg, 'service', None):
        return str(msg.service).split(".")[-1].replace("_", " ").capitalize()
    return None


def get_user_name(user: User) -> str:
    name = user.first_name or ""
    if user.last_name:
        name += " " + user.last_name
    return name


def get_forward_info(msg: Message) -> dict | None:
    if hasattr(msg, "forward_origin"):
        origin = msg.forward_origin
        if origin is None:
            return None
        sender_user = getattr(origin, "sender_user", None)
        if sender_user:
            return {
                "name": get_user_name(sender_user),
                "url": f'https://t.me/{sender_user.username}' if sender_user.username else None,
            }
        chat = getattr(origin, "chat", getattr(origin, "sender_chat", None))
        if chat:
            return {"name": chat.title}
        sender_name = getattr(origin, "sender_user_name", None)
        if sender_name:
            return {"name": sender_name}
        return None

    if getattr(msg, "forward_from", None):
        return {
            "name": get_user_name(msg.forward_from),
            "url": f'https://t.me/{msg.forward_from.username}' if msg.forward_from.username else None,
        }
    if getattr(msg, "forward_from_chat", None):
        return {"name": msg.forward_from_chat.title}
    if getattr(msg, "forward_sender_name", None):
        return {"name": msg.forward_sender_name}
    return None


async def process_message(msg: Message, path: Path, export: dict) -> dict:
    media_path = path / "media"

    reactions = None
    if getattr(msg, 'reactions', None) and getattr(msg.reactions, 'reactions', None):
        reactions = [
            {"emoji": r.emoji, "custom_emoji_id": r.custom_emoji_id, "count": r.count}
            for r in msg.reactions.reactions
        ]

    quote = None
    if getattr(msg, 'quote', None):
        quote = {
            "text": convert_text(msg.quote.text, msg.quote.entities) if msg.quote.text else None,
            "position": getattr(msg.quote, 'position', None),
        }

    m = {
        "id": msg.id,
        "date": msg.date,
        "type": 'service' if msg.service else None,
        "text": effective_text(msg),
        "author": msg.author_signature,
        "views": msg.views,
        "forwards": msg.forwards,
        "forwarded_from": get_forward_info(msg),
        "media_group_id": msg.media_group_id,
        "reply_id": msg.reply_to_message_id,
        "quote": quote,
        "reactions": reactions,
        "show_caption_above_media": msg.show_caption_above_media if getattr(msg, 'show_caption_above_media', None) else None,
        "has_media_spoiler": msg.has_media_spoiler if getattr(msg, 'has_media_spoiler', None) else None,
        "file": convert_media_dict(msg)
    }

    # Download file
    f = m.get('file')

    # Rich message
    if getattr(msg, 'rich_message', None) and getattr(msg.rich_message, 'blocks', None):
        rich_html = await rich_blocks_to_html(msg.rich_message.blocks, app, msg.id, path, media_path)
        if rich_html:
            m['text'] = rich_html

    # Dice animation
    if getattr(msg, 'dice', None):
        dice_apng = await download_dice_animation(app, msg.dice.emoji, msg.dice.value, media_path)
        if dice_apng:
            if not f:
                f = m['file'] = {}
            f['url'] = str(dice_apng.relative_to(path))
            f['media_type'] = 'dice'
            f['emoji'] = msg.dice.emoji
            f['value'] = msg.dice.value

    async def dl_media():
        try:
            fp, name = await download_media_urlsafe(app, msg, directory=media_path,
                                                    max_file_size=int((export.get('size_limit_mb') or 0) * 1000_000))
        except Exception as e:
            print(f"Warning: Failed to download media for message #{msg.id}: {e}")
            return

        if fp is None:
            return
        f['original_name'] = name

        # Convert tgs sticker
        if fp.suffix == '.tgs':
            fp = Path(await run_locked(fp, tgs_to_apng, fp))

        f['url'] = str(fp.absolute().relative_to(path.absolute()))
        f['size'] = f.pop('file_size', None)

        # Photos get a thumbnail made from the full image below, and static stickers are small enough
        # to be their own thumbnail, so neither needs the one from Telegram
        if f.get('media_type') == 'photo' or (f.get('media_type') == 'sticker' and fp.suffix == '.webp'):
            f.pop('thumbs', None)
            if f['media_type'] == 'sticker':
                f['thumb'] = f['url']

        # Download the largest thumbnail
        if f.get('thumbs'):
            try:
                thumb: dict = max(f['thumbs'], key=lambda x: x['file_size'])
                ext = guess_ext(app, FileId.decode(thumb['file_id']).file_type, None)
                fp = await download_media(app, thumb['file_id'], directory=media_path,
                                          fname=fp.with_suffix(fp.suffix + f'_thumb{ext}').name)
                webp_thumb = await run_locked(fp, create_webp_thumbnail, fp)
                f['thumb'] = str((webp_thumb or fp).absolute().relative_to(path.absolute()))
                del f['thumbs']
            except Exception as e:
                print(f"Warning: Failed to download thumbnail for message #{msg.id}: {e}")

    if has_media(msg):
        await dl_media()

    # Move photo to its own key
    if f and f.get('url'):
        mt = f.get('media_type')
        if mt == 'photo' or (not mt and (f.get('mime_type') or "").startswith("image")):
            img = m['image'] = m.pop('file')
            full_img_path = path / img['url']
            if full_img_path.is_file():
                # Read image size
                try:
                    with Image.open(full_img_path) as im:
                        img['width'], img['height'] = im.size
                except OSError as e:
                    # Image documents can be in a format Pillow can't read (e.g. HEIC, SVG)
                    print(f"Warning: Failed to read image size for message #{msg.id}: {e}")

                # Create WebP thumbnail
                thumb_path = await run_locked(full_img_path, create_webp_thumbnail, full_img_path)
                if thumb_path:
                    img['thumb'] = str(thumb_path.relative_to(path))

    return remove_keys(remove_nones(m), {'file_id', 'file_unique_id', 'raw'})


async def process_messages(msgs: list[Message], path: Path, export: dict) -> list[dict]:
    """
    Process messages concurrently, keeping their order
    """
    slots = asyncio.Semaphore(cfg.concurrency)

    async def process(msg: Message) -> dict:
        async with slots:
            return await process_message(msg, path, export)

    async with asyncio.TaskGroup() as tg:
        tasks = [tg.create_task(process(m)) for m in msgs]
    return [t.result() for t in tasks]


async def download_custom_emojis(msgs: list[Message], results: list[dict], path: Path):
    print("Downloading custom emojis...")
    # List custom emoji ids
    ids = {r.custom_emoji_id for msg in msgs if getattr(msg, 'reactions', None) and getattr(msg.reactions, 'reactions', None) for r in msg.reactions.reactions if r.custom_emoji_id}
    for r in results:
        for txt in [r.get('text'), (r.get('quote') or {}).get('text')]:
            if txt and isinstance(txt, str):
                ids.update(re.findall(r'emoji-src="emoji/(\d+)"', txt))
    ids = sorted(ids)

    # Query stickers 200 ids at a time
    stickers: list[Sticker] = []
    for i in range(0, len(ids), 200):
        stickers += await app.get_custom_emoji_stickers(ids[i:i + 200])

    # Download stickers
    async def download(s: Sticker) -> tuple[str, str]:
        ext = guess_ext(app, FileId.decode(s.file_id).file_type, s.mime_type)
        fp = await download_media(app, s, path / "emoji", f'{s.custom_emoji_id}{ext}')
        return s.custom_emoji_id, str(fp.absolute().relative_to(path.absolute()))

    # Telegram leaves out emojis that no longer exist, so match them by their own id
    paths = dict(await asyncio.gather(*[download(s) for s in stickers]))

    # Replace sticker paths
    def replace(txt: str) -> str:
        return re.sub(r'emoji-src="emoji/(\d+)"',
                      lambda m: f'emoji-src="{paths[m[1]]}"' if m[1] in paths else m[0], txt)

    for r in results:
        if isinstance(r.get('text'), str):
            r['text'] = replace(r['text'])
        if isinstance(r.get('quote'), dict) and isinstance(r['quote'].get('text'), str):
            r['quote']['text'] = replace(r['quote']['text'])


def write_atomic(fp: Path, data: str):
    """
    Write a file in one step, so that a web server never reads a half-written one
    """
    fp = fp.resolve()
    tmp = fp.with_name(fp.name + '.tmp')
    write(tmp, data)
    os.replace(tmp, fp)


def get_post_ids(p: dict) -> set[int]:
    """
    Get all message IDs associated with a post (including media group items)
    """
    ids = {p['id']}
    for item in (p.get('images') or []) + (p.get('files') or []):
        url = item.get('url', '')
        stem = Path(url).stem
        if stem.isdigit():
            ids.add(int(stem))
    return ids


def save_posts(posts: list[dict], path: Path, export: dict):
    write_atomic(path / "posts.json", json_stringify(posts, indent=2))
    write_atomic(path / "index.html", HTML.replace("$$POSTS_DATA$$", json_stringify(posts)))

    if 'rss' in export:
        print("Exporting RSS feed...")
        posts_to_feed(path, FeedMeta(**export['rss']))


async def process_chat(chat_id: int, path: Path, export: dict, full: bool = False, overlap: int | None = None) -> bool:
    """
    Crawl a chat and save its posts

    :return: Whether every message could be fetched
    """
    chat: Chat = await app.get_chat(chat_id)
    printc(f"&aChat obtained. Chat name: {chat.title} | Type: {chat.type} | ID: {chat.id}")

    is_full = full or export.get('full', False)
    overlap_count = overlap if overlap is not None else export.get('overlap', 20)

    existing_posts: list[dict] = []
    posts_file = path / "posts.json"
    if not is_full and posts_file.is_file():
        try:
            with open(posts_file, "r", encoding="utf-8") as f:
                existing_posts = json.load(f)
        except Exception as e:
            print(f"Warning: Failed to load existing {posts_file} ({e}), performing full crawl...")
            existing_posts = []

    preserved_posts: list[dict] = []
    if existing_posts:
        # Determine overlap cutoff point
        idx = max(0, len(existing_posts) - overlap_count)
        # Avoid splitting a media group across preserved and target posts
        while idx > 0 and existing_posts[idx].get('media_group_id') and existing_posts[idx]['media_group_id'] == existing_posts[idx - 1].get('media_group_id'):
            idx -= 1

        preserved_posts = existing_posts[:idx]
        target_posts = existing_posts[idx:]
        start_idx = min(min(get_post_ids(p)) for p in target_posts)
        printc(f"&bIncremental crawl mode: Preserving {len(preserved_posts)} older posts, re-checking from post ID #{start_idx} (overlap: {len(target_posts)} posts)")
    else:
        start_idx = 1
        if is_full:
            printc("&eFull crawl mode: crawling from message ID #1...")
        else:
            printc("&eNo existing posts found: starting initial crawl from message ID #1...")

    # Crawl 200 messages each request
    print(f"Crawling channel posts (starting from ID #{start_idx})...")
    msgs = []
    curr_idx = start_idx
    batch_size = 200
    complete = True

    while True:
        end_idx = curr_idx + batch_size
        try:
            additional_msgs = await app.get_messages(chat.id, range(curr_idx, end_idx), replies=0)
        except Exception as e:
            printc(f"&cError fetching message batch {curr_idx}..{end_idx - 1}: {e!r}")
            complete = False
            break

        additional_msgs = [m for m in additional_msgs if not m.empty]
        msgs += additional_msgs
        print(f"> {len(msgs)} total messages... (up to ID #{end_idx - 1})")

        if not additional_msgs:
            print("> All messages in batch are empty, we're done.")
            break

        # In incremental mode, if the batch messages stopped well before the end of the batch,
        # we have reached the end of the channel and can stop early without waiting for another empty batch.
        max_batch_id = max(m.id for m in additional_msgs)
        if not is_full and (end_idx - 1) - max_batch_id > 20:
            print(f"> Reached end of channel (last message ID: #{max_batch_id}).")
            break

        curr_idx = end_idx

    # Saving a partial crawl over an existing backup would drop every post that wasn't fetched. A first
    # crawl has nothing to lose, and the next run continues from where it stopped.
    if not complete and (posts_file.is_file() or not msgs):
        printc(f"&cCrawl incomplete, leaving {posts_file} as it was")
        return False

    results = await process_messages(msgs, path, export)
    await download_custom_emojis(msgs, results, path)

    # Group new messages, resolving replies using preserved posts
    new_posts = group_msgs(results, lookup_posts=preserved_posts)

    # Merge preserved posts with new posts
    new_post_ids = {p['id'] for p in new_posts}
    final_posts = [p for p in preserved_posts if p['id'] not in new_post_ids] + new_posts
    final_posts.sort(key=lambda x: x['id'])

    optimize_post_images(final_posts, path)

    save_posts(final_posts, path, export)

    printc(f"&aDone! Saved to {path / 'posts.json'} ({len(final_posts)} total posts)")
    return complete


async def run_app(full: bool = False, overlap: int | None = None) -> bool:
    me: User = await app.get_me()
    printc(f"&aLogin success! ID: {me.id} | is_bot: {me.is_bot}")
    results = [await process_chat(int(export["chat_id"]), Path(export["path"]), export, full=full, overlap=overlap)
               for export in cfg.exports]
    return all(results)


cfg: Config
app: Client


def run():
    global app, cfg
    parser = argparse.ArgumentParser("Telegram Channel Message to Public API Crawler")
    parser.add_argument("config", help="Config path", nargs="?", default="config.toml")
    parser.add_argument("--full", action="store_true", help="Perform a full crawl from the beginning instead of incremental")
    parser.add_argument("--overlap", type=int, default=None, help="Number of recent posts to overlap during incremental crawl (default: 20)")
    parser.add_argument("--watch", action="store_true", help="Keep running after the crawl, and save new posts, edits and deletions as they happen")
    args = parser.parse_args()
    cfg = load_config(args.config)

    app = Client("Bot", cfg.api_id or 2048, cfg.api_hash or "b18441a1ff607e10a989891a5462e627",
                 max_concurrent_transmissions=cfg.concurrency,
                 # These cost extra requests: one per sticker set for a name that tg-blog doesn't use, and one
                 # per live reply for a message that is already in the backup
                 fetch_stickers=False, fetch_replies=False,
                 **(dict(bot_token=cfg.bot_token) if cfg.bot_token else {}))

    async def main():
        async with app:
            if args.watch:
                from .watch import watch
                return await watch(full=args.full, overlap=args.overlap)
            return await run_app(full=args.full, overlap=args.overlap)

    # Let cron or systemd notice an incomplete crawl
    if not asyncio.run(main()):
        sys.exit(1)
