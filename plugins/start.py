import json
import asyncio
import time
import re
from urllib.parse import quote as url_quote, unquote
from pyrogram import Client, filters, enums
from freeflow import handle_free_deeplink, start_free_claim, buy_rows, price_label
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import (
    ReplyKeyboardMarkup, 
    KeyboardButton, 
    InlineKeyboardMarkup, 
    InlineKeyboardButton, 
    ForceReply,
    WebAppInfo,
    CallbackQuery,
    ReplyKeyboardRemove
)
from pyrogram.enums import ParseMode

# Required Database functions
from database.db import (
    record_delivered,
    remove_delivered_by_chat_ids,
    story_channel,
    get_story_by_title,
    get_story_by_key,
    deduct_wallet_if_enough,
    send_log, 
    is_user_registered, 
    register_user, 
    get_user_purchases, 
    get_user_wallet,
    update_user_wallet,
    add_user_purchase,
    is_story_unlocked,
    get_exact_episode_range,
    add_wallet_balance,
    get_referred_users_count,
    users_col
)
# 🎧 Stream button under every audio/video file (watch/ folder). If it ever fails, delivery works exactly as before.
try:
    from watch.watch import stream_markup, describe_media
except Exception:
    def stream_markup(story, msg):
        return None

    def describe_media(msg, index=0):
        return None

# A button that is answered too late (or twice) raises QUERY_ID_INVALID. That must never crash a handler or skip its work
# (for example "Clean chat" used to stop before deleting anything). Every callback_query.answer() in every plugin is safe now.
try:
    from pyrogram.types import CallbackQuery as _CQ
    from pyrogram.errors import QueryIdInvalid as _QueryIdInvalid
    if not getattr(_CQ, "_safe_answer_patched", False):
        _orig_cq_answer = _CQ.answer

        async def _safe_cq_answer(self, *args, **kwargs):
            try:
                return await _orig_cq_answer(self, *args, **kwargs)
            except _QueryIdInvalid:
                return None

        _CQ.answer = _safe_cq_answer
        _CQ._safe_answer_patched = True
except Exception as _cq_err:
    print(f"Could not enable safe callback answers: {_cq_err}")

# Story card templates (rich table look / classic look, changeable with /template)
from cards import send_card, notify_owned, send_success, mention
from style import sc
from lang import needs_choice, PENDING as LANG_PENDING
from reactions import fire as react_fire          # random emoji reactions

# Config file imports
from config import (
    BOT_USERNAME, 
    WEB_APP_URL, 
    CHANNEL_ID, 
    DELIVERY_STICKER_ID, 
    SEARCH_RANGE_STICKER_ID
)

REFER_BONUS = 1.0  # ₹1.00 Per Referral

# Storage Dictionaries
START_RANGE_WAITING = {}
USER_ACTIVE_STORY = {}
USER_PAGINATION_PAGE = {}
USER_ACCOUNT_PAGINATION = {}

# Storage Set for Delivery Stop Control
STOP_DELIVERY_USERS = set()


# ------------------ Story key helpers (title kabhi link / button me nahi jaata) ------------------
def _story_key(story, fallback_title=""):
    """The key used in links and callbacks: the random story_id (the old title fallback is used only if there is no id)."""
    sid = (story or {}).get("story_id")
    if sid:
        return str(sid)
    title = fallback_title or (story or {}).get("title", "")
    return title.strip().split("\n")[0].replace(" ", "_")[:40]


def _delivery_link_for(story, fallback_title=""):
    return f"https://t.me/{BOT_USERNAME}?start=get_{_story_key(story, fallback_title)}"

# 1. Main Menu Keyboard Layout
MAIN_MENU = ReplyKeyboardMarkup(
    [
        [KeyboardButton("🚀 ᴏᴘᴇɴ ᴍɪɴɪ ᴀᴘᴘ", style=enums.ButtonStyle.PRIMARY)],
        [KeyboardButton("🔎 sᴇᴀʀᴄʜ sᴛᴏʀʏ", style=enums.ButtonStyle.PRIMARY)],
        [KeyboardButton("📻 ᴘᴏᴄᴋᴇᴛ ғᴍ", style=enums.ButtonStyle.PRIMARY), KeyboardButton("📚 ᴘʀᴀᴛɪʟɪᴘɪ ғᴍ", style=enums.ButtonStyle.PRIMARY)],
        [KeyboardButton("🔙 ʙᴀᴄᴋ ᴛᴏ ᴍᴇɴᴜ", style=enums.ButtonStyle.PRIMARY)]
    ],
    resize_keyboard=True
)

# Custom Filter for WebApp Data
async def web_app_filter(_, __, message):
    return bool(message.web_app_data)

filter_webapp = filters.create(web_app_filter)

# ------------------ Dynamic Stop Delivery Callback Handler ------------------
@Client.on_callback_query(filters.regex("^stop_delivery$"))
async def stop_delivery_handler(client, callback_query):
    user_id = callback_query.from_user.id
    STOP_DELIVERY_USERS.add(user_id)
    await callback_query.answer("🛑 sᴛᴏᴘᴘɪɴɢ ᴅᴇʟɪᴠᴇʀʏ... ᴘʟᴇᴀsᴇ ᴡᴀɪᴛ!", show_alert=True)

# ------------------ Global Close Callback Handler ------------------
@Client.on_callback_query(filters.regex("^close_message$"))
async def close_message_handler(client, callback_query):
    try:
        await callback_query.message.delete()
    except Exception:
        pass
    await callback_query.answer()

# ------------------ Helper: Extract Episode Number ------------------
def extract_episode_number(text: str) -> int:
    if not text:
        return None
    
    patterns = [
        r'(?:episode|ep|episodes)\s*[-:]?\s*(\d+)',
        r'#\s*(\d+)',
        r'(?:part|pt)\s*[-:]?\s*(\d+)',
        r'\bep\s*(\d+)\b',
        r'\b(\d+)\b'
    ]
    
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                continue
    return None

# ------------------ Helper: Extract Text from Message ------------------
def get_message_searchable_text(msg) -> str:
    if not msg:
        return ""
    
    combined_texts = []
    
    if msg.caption:
        combined_texts.append(msg.caption)
    if msg.text:
        combined_texts.append(msg.text)
        
    if msg.audio:
        if msg.audio.title:
            combined_texts.append(msg.audio.title)
        if msg.audio.file_name:
            combined_texts.append(msg.audio.file_name)
        if msg.audio.performer:
            combined_texts.append(msg.audio.performer)

    if msg.document and msg.document.file_name:
        combined_texts.append(msg.document.file_name)

    if msg.video and msg.video.file_name:
        combined_texts.append(msg.video.file_name)

    if msg.voice and msg.caption:
        combined_texts.append(msg.caption)

    return " | ".join(combined_texts)

# ------------------ Helper: Dynamic Reply Keyboard Grid Generator with Pagination (10/10) ------------------
def build_custom_range_reply_keyboard(custom_ranges, page=0, per_page=10):
    total_ranges = len(custom_ranges)
    start_idx = page * per_page
    end_idx = start_idx + per_page
    current_page_ranges = custom_ranges[start_idx:end_idx]

    keyboard_rows = []
    current_row = []

    for r in current_page_ranges:
        btn_text = f"Files {r['name']}"
        current_row.append(KeyboardButton(btn_text))
        
        if len(current_row) == 2:
            keyboard_rows.append(current_row)
            current_row = []

    if current_row:
        keyboard_rows.append(current_row)

    nav_row = []
    if page > 0:
        nav_row.append(KeyboardButton("◀️ ʙᴀᴄᴋ", style=enums.ButtonStyle.PRIMARY))
    if total_ranges > 0:
        nav_row.append(KeyboardButton("👁️‍🗨️ ᴠɪᴇᴡ ᴀʟʟ", style=enums.ButtonStyle.PRIMARY))
    if end_idx < total_ranges:
        nav_row.append(KeyboardButton("ɴᴇxᴛ ▶️", style=enums.ButtonStyle.PRIMARY))

    if nav_row:
        keyboard_rows.append(nav_row)

    keyboard_rows.append([KeyboardButton("📦 ғᴜʟʟ ᴅᴇʟɪᴠᴇʀʏ (ᴀʟʟ ғɪʟᴇs)", style=enums.ButtonStyle.PRIMARY)])
    keyboard_rows.append([KeyboardButton("❌ ᴄᴀɴᴄᴇʟ", style=enums.ButtonStyle.DANGER)])

    return ReplyKeyboardMarkup(
        keyboard=keyboard_rows,
        resize_keyboard=True,
        one_time_keyboard=False  
    )

# ------------------ Helper: Smart File Delivery Function ------------------
async def send_story_files_start(client, user_id, story, first_id, last_id, clean_title, custom_range_text="", target_start_ep=None, target_end_ep=None):
    sent_messages_obj = []
    sent_message_ids = []
    success_count = 0

    if user_id in STOP_DELIVERY_USERS:
        STOP_DELIVERY_USERS.remove(user_id)

    chosen_sticker = SEARCH_RANGE_STICKER_ID if target_start_ep is not None else DELIVERY_STICKER_ID

    stop_reply_keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("🛑 sᴛᴏᴘ ᴅᴇʟɪᴠᴇʀʏ", style=enums.ButtonStyle.PRIMARY)]],
        resize_keyboard=True
    )

    try:
        status_sticker = await client.send_sticker(
            chat_id=user_id,
            sticker=chosen_sticker,
            reply_markup=stop_reply_keyboard
        )
    except Exception:
        status_sticker = None

    progress_msg = await client.send_message(
        chat_id=user_id,
        text=f"📦 <b>ᴅᴇʟɪᴠᴇʀɪɴɢ ғɪʟᴇs...</b>\n\n"
             f"📖 <b>sᴛᴏʀʏ:</b> {clean_title}\n"
             f"⏳ <i>ᴘʟᴇᴀsᴇ ᴡᴀɪᴛ, ғɪʟᴇs ᴀʀᴇ ʙᴇɪɴɢ sᴇɴᴛ...</i>\n\n"
             f"<i>ᴘʀᴇss '🛑 sᴛᴏᴘ ᴅᴇʟɪᴠᴇʀʏ' ʙᴇʟᴏᴡ ᴛᴏ ᴄᴀɴᴄᴇʟ.</i>",
        reply_markup=stop_reply_keyboard
    )

    is_stopped_by_user = False
    delivered_items = []          # audio/video files delivered now: saved for the Stream player
    _fetched = {}                 # message_id -> message (None = empty)

    async def _get_story_msg(mid):
        """
        One Telegram call fetches the next 100 messages. (The old code asked for every file separately, so many
        users at once triggered "Waiting for 30 seconds ... channels.GetMessages" flood waits in the logs.)
        """
        if mid not in _fetched:
            ids = list(range(mid, min(mid + 99, last_id) + 1))
            res = []
            while True:
                try:
                    res = await client.get_messages(chat_id=story_channel(story), message_ids=ids)
                    break
                except FloodWait as e:
                    await asyncio.sleep(e.value + 1)
                except Exception as e:
                    print(f"Error fetching msgs {ids[0]}-{ids[-1]}: {e}")
                    break
            if not isinstance(res, list):
                res = [res]
            for m in res:
                if m is not None and not getattr(m, "empty", False):
                    _fetched[m.id] = m
            for i in ids:
                _fetched.setdefault(i, None)
        return _fetched.get(mid)

    for msg_id in range(first_id, last_id + 1):
        if user_id in STOP_DELIVERY_USERS:
            is_stopped_by_user = True
            STOP_DELIVERY_USERS.remove(user_id)
            break

        msg = await _get_story_msg(msg_id)

        if not msg or msg.empty:
            continue

        searchable_text = get_message_searchable_text(msg)
        ep_num = extract_episode_number(searchable_text)

        if target_start_ep is not None and target_end_ep is not None:
            if ep_num is None or not (target_start_ep <= ep_num <= target_end_ep):
                continue

        while True:
            try:
                sent_msg = await client.copy_message(
                    chat_id=user_id,
                    from_chat_id=story_channel(story),
                    message_id=msg.id,
                    protect_content=True,
                    reply_markup=stream_markup(story, msg)
                )
                sent_messages_obj.append(sent_msg)
                sent_message_ids.append(sent_msg.id)
                success_count += 1
                _item = describe_media(msg, len(delivered_items) + 1)
                if _item:
                    _item["chat_msg_id"] = sent_msg.id          # the file's message in the user's chat (Clean removes it again)
                    delivered_items.append(_item)

                if success_count % 3 == 0:
                    try:
                        await progress_msg.edit_text(
                            f"📦 <b>ᴅᴇʟɪᴠᴇʀɪɴɢ ғɪʟᴇs...</b>\n\n"
                            f"📖 <b>sᴛᴏʀʏ:</b> {clean_title}\n"
                            f"📊 <b>ᴅᴇʟɪᴠᴇʀᴇᴅ:</b> {success_count} Files\n\n"
                            f"<i>ᴘʀᴇss '🛑 sᴛᴏᴘ ᴅᴇʟɪᴠᴇʀʏ' ʙᴇʟᴏᴡ ᴛᴏ ᴄᴀɴᴄᴇʟ.</i>"
                        )
                    except Exception:
                        pass
                break

            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
            except Exception as e:
                print(f"Error copying msg {msg.id}: {e}")
                break

        await asyncio.sleep(1.8)

    if delivered_items:                                   # the Stream player shows exactly these files for this user
        try:
            await record_delivered(user_id, str(story.get("story_id") or story.get("_id")), delivered_items)
        except Exception as e:
            print(f"Could not save delivered files for the Stream player: {e}")

    try:
        if status_sticker: await status_sticker.delete()
        await progress_msg.delete()
    except Exception:
        pass

    if is_stopped_by_user:
        if sent_message_ids:
            first_sent_id = sent_message_ids[0]
            last_sent_id = sent_message_ids[-1]
            encoded_title = _story_key(story, clean_title)
            
            clean_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🧹 ᴄʟᴇᴀɴ / ᴅᴇʟᴇᴛᴇ ᴀʟʟ ғɪʟᴇs", style=enums.ButtonStyle.PRIMARY, callback_data=f"rangechatclean_{first_sent_id}_{last_sent_id}")],
                [InlineKeyboardButton("🔄 ʀᴇɢᴇɴᴇʀᴀᴛᴇ ғɪʟᴇ", style=enums.ButtonStyle.PRIMARY, callback_data=f"regenerate_{encoded_title}")]
            ])
        else:
            clean_kb = ReplyKeyboardRemove()

        await client.send_message(
            chat_id=user_id,
            text=f"🛑 <b>ᴅᴇʟɪᴠᴇʀʏ sᴛᴏᴘᴘᴇᴅ ʙʏ ᴜsᴇʀ!</b>\n\n"
                 f"📖 <b>sᴛᴏʀʏ:</b> {clean_title}\n"
                 f"📦 <b>ᴅᴇʟɪᴠᴇʀᴇᴅ:</b> {success_count} Files",
            reply_markup=clean_kb
        )
        return

    if success_count == 0:
        return await client.send_message(
            chat_id=user_id,
            text=f"❌ <b>ɴᴏ ᴍᴀᴛᴄʜɪɴɢ ғɪʟᴇs ғᴏᴜɴᴅ!</b>\n\n"
                 f"No files available for range <b>{custom_range_text}</b>.",
            reply_markup=MAIN_MENU
        )

    ep_range = get_exact_episode_range(sent_messages_obj) if sent_messages_obj else "Files Range"
    encoded_title = _story_key(story, clean_title)
    
    if sent_message_ids:
        first_sent_id = sent_message_ids[0]
        last_sent_id = sent_message_ids[-1]
        
        clean_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🧹 ᴄʟᴇᴀɴ / ᴅᴇʟᴇᴛᴇ ᴀʟʟ ғɪʟᴇs", style=enums.ButtonStyle.PRIMARY, callback_data=f"rangechatclean_{first_sent_id}_{last_sent_id}")],
            [InlineKeyboardButton("🔄 ʀᴇɢᴇɴᴇʀᴀᴛᴇ ғɪʟᴇ", style=enums.ButtonStyle.PRIMARY, callback_data=f"regenerate_{encoded_title}")]
        ])
    else:
        clean_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 ʀᴇɢᴇɴᴇʀᴀᴛᴇ ғɪʟᴇ", style=enums.ButtonStyle.PRIMARY, callback_data=f"regenerate_{encoded_title}")]
        ])

    await client.send_message(
        chat_id=user_id,
        text=f"🎉 <b>ғɪʟᴇs ᴅᴇʟɪᴠᴇʀᴇᴅ sᴜᴄᴄᴇssғᴜʟʟʏ!</b>\n\n"
             f"📖 <b>sᴛᴏʀʏ:</b> {clean_title}\n"
             f"🎧 <b>ʀᴀɴɢᴇ:</b> {ep_range} {custom_range_text}\n"
             f"📦 <b>ᴅᴇʟɪᴠᴇʀᴇᴅ:</b> {success_count} Files\n\n"
             f"<i>Click below to clean messages or regenerate files:</i>",
        reply_markup=clean_kb
    )

# ------------------ Regenerate File Callback Handler ------------------
@Client.on_callback_query(filters.regex(r"^regenerate_"))
async def regenerate_file_handler(client, callback_query):
    user_id = callback_query.from_user.id
    try:
        encoded_title = callback_query.data.split("regenerate_")[1]

        story = await get_story_by_key(encoded_title)
        if not story:
            return await callback_query.answer("❌ Story not found in database!", show_alert=True)

        clean_title = story['title'].strip().split("\n")[0]
        custom_ranges = story.get('custom_ranges', [])

        USER_ACTIVE_STORY[user_id] = story
        USER_PAGINATION_PAGE[user_id] = 0

        await callback_query.answer("🔄 Regenerating files...")

        if custom_ranges:
            reply_kb = build_custom_range_reply_keyboard(custom_ranges, page=0)
            await client.send_message(
                chat_id=user_id,
                text=f"📖 <b>sᴛᴏʀʏ:</b> {clean_title}\n\n"
                     f"<i>Please select the range or option to deliver files again:</i>",
                reply_markup=reply_kb
            )
        else:
            first_id = story.get('first_msg_id')
            last_id = story.get('last_msg_id')
            await send_story_files_start(client, user_id, story, first_id, last_id, clean_title)

    except Exception as e:
        print(f"Regenerate Error: {e}")
        await callback_query.answer("❌ Error regenerating files!", show_alert=True)

# ------------------ Range-Based Clean Chat Callback Handler ------------------
@Client.on_callback_query(filters.regex(r"^rangechatclean_"))
async def range_clean_chat_handler(client, callback_query):
    try:
        user_id = callback_query.from_user.id
        data_parts = callback_query.data.split("_")
        
        start_id = int(data_parts[1])
        end_id = int(data_parts[2])

        await callback_query.answer("🧹 Cleaning files... Please wait!")

        msg_ids_to_delete = list(range(start_id, end_id + 1))
        msg_ids_to_delete.append(callback_query.message.id)

        chunk_size = 100
        for i in range(0, len(msg_ids_to_delete), chunk_size):
            batch = msg_ids_to_delete[i:i + chunk_size]
            try:
                await client.delete_messages(chat_id=user_id, message_ids=batch)
                await asyncio.sleep(0.5)
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
            except Exception as e:
                print(f"Error deleting batch: {e}")

        try:
            await remove_delivered_by_chat_ids(user_id, start_id, end_id)     # the Stream player forgets these files too
        except Exception as e:
            print(f"Could not clear the Stream playlist: {e}")

        try:
            await client.send_message(
                chat_id=user_id, 
                text="✅ <b>Your delivered files and chat cleared successfully!</b> 🗑️"
            )
        except Exception:
            pass

    except Exception as e:
        print(f"Clean chat error: {e}")
        await callback_query.answer("❌ Files already deleted!", show_alert=True)

# ------------------ Mini App Web Data Receiver ------------------
@Client.on_message(filters.service & filter_webapp & filters.private)
async def web_app_data_handler(client, message):
    react_fire(client, message, "story")          # the user ordered a story from the mini app
    try:
        data = json.loads(message.web_app_data.data)
        action = data.get("action")
        story_title = data.get("story_id") or data.get("id") or data.get("title")
        price = float(data.get("price", 0))
        
        if action in ["view_demo", "demo", "get_demo"]:
            story = await get_story_by_key(story_title)
            if not story or not story.get("demo_enabled"):
                return await message.reply_text("⚠️ <b>Demo not available for this story!</b>")

            demo_ids = story.get("demo_msg_ids", [])
            if not demo_ids:
                return await message.reply_text("❌ <b>Demo files not found!</b>")

            user_id = message.from_user.id
            sent_messages = []

            header_msg = await message.reply_text(
                f"🎬 <b>ᴅᴇᴍᴏ / ᴘʀᴇᴠɪᴇᴡ ғᴏᴏᴛᴀɢᴇ:</b> <code>{story['title']}</code>\n\n"
                f"⏰ <i>This demo will automatically delete in 10 minutes!</i>"
            )
            sent_messages.append(header_msg)

            for msg_id in demo_ids:
                try:
                    copied_msg = await client.copy_message(
                        chat_id=user_id,
                        from_chat_id=story_channel(story),
                        message_id=msg_id,
                        caption=f"🎧 <b>Demo Sample</b> - {story['title']}",
                        protect_content=True
                    )
                    sent_messages.append(copied_msg)
                    await asyncio.sleep(1.5)
                except FloodWait as e:
                    await asyncio.sleep(e.value + 1)
                except Exception as e:
                    print(f"Error copying demo msg {msg_id}: {e}")

            async def auto_delete_task(messages_list):
                await asyncio.sleep(600)
                for msg in messages_list:
                    try:
                        await msg.delete()
                    except Exception:
                        pass

            asyncio.create_task(auto_delete_task(sent_messages))
            return

        elif action == "buy_story":
            story = await get_story_by_key(story_title)
            if not story:
                return await message.reply_text("❌ <b>sᴛᴏʀʏ ɴᴏᴛ ғᴏᴜɴᴅ.</b>")

            price = float(story.get("price", 0) or 0)  # price database se
            clean_title = story['title'].strip().split("\n")[0]
            encoded_title = _story_key(story, clean_title)
            wallet_bal = await get_user_wallet(message.from_user.id)
            
            inline_buttons = []
            
            if story.get('demo_enabled', False):
                inline_buttons.append([InlineKeyboardButton("🎬 ᴅᴇᴍᴏ / ᴘʀᴇᴠɪᴇᴡ", style=enums.ButtonStyle.PRIMARY, callback_data=f"viewdemo_{encoded_title}")])

            inline_buttons.extend(buy_rows(encoded_title, price, wallet_bal))
            
            btn = InlineKeyboardMarkup(inline_buttons)
            photo_url = story.get('photo', 'https://picsum.photos/400/200')

            values = {
                "story": clean_title,
                "status": story.get('status', 'Completed'),
                "platform": story.get('category', 'Pocket FM'),
                "genre": story.get('genre', 'Drama'),
                "episodes": story.get('episodes', 'N/A'),
                "id": story.get('story_id') or "",
                "price": price_label(price),
                "wallet": f"₹{wallet_bal}",
            }
            await send_card(
                client, message.chat.id, "card", values, photo=photo_url, markup=btn, reply_to=message,
                heading="🛒 Order initiated from Mini App", footer="Select payment method to complete purchase:"
            )
    except Exception as e:
        print(f"WebApp Data Error: {e}")

# ------------------ View Demo Callback Handler ------------------
@Client.on_callback_query(filters.regex(r"^viewdemo_"))
async def view_demo_callback(client: Client, callback_query: CallbackQuery):
    try:
        encoded_title = callback_query.data.split("viewdemo_")[1]

        story = await get_story_by_key(encoded_title)
        if not story or not story.get("demo_enabled"):
            return await callback_query.answer("⚠️ Demo is not available for this story!", show_alert=True)
            
        demo_ids = story.get("demo_msg_ids", [])
        if not demo_ids:
            return await callback_query.answer("❌ No Demo files available!", show_alert=True)
            
        await callback_query.answer("🎬 Sending Demo files... Please check your chat!")
        
        user_id = callback_query.from_user.id
        sent_messages = []
        
        header_msg = await client.send_message(
            chat_id=user_id,
            text=f"🎬 <b>ᴅᴇᴍᴏ / ᴘʀᴇᴠɪᴇᴡ ғᴏᴏᴛᴀɢᴇ:</b> <code>{story['title']}</code>\n\n"
                 f"⏰ <i>This demo preview will automatically delete in 10 minutes!</i>"
        )
        sent_messages.append(header_msg)
        
        for msg_id in demo_ids:
            try:
                copied_msg = await client.copy_message(
                    chat_id=user_id,
                    from_chat_id=story_channel(story),
                    message_id=msg_id,
                    caption=f"🎧 <b>Demo Sample</b> - {story['title']}",
                    protect_content=True
                )
                sent_messages.append(copied_msg)
                await asyncio.sleep(1.5)
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
            except Exception as e:
                print(f"Error copying demo msg {msg_id}: {e}")

        async def auto_delete_task(messages_list):
            await asyncio.sleep(600)
            for msg in messages_list:
                try:
                    await msg.delete()
                except Exception:
                    pass
                    
        asyncio.create_task(auto_delete_task(sent_messages))

    except Exception as e:
        print(f"Error in view_demo_callback: {e}")
        await callback_query.answer("❌ Failed to send Demo files!", show_alert=True)

# ------------------ Wallet Payment Callback Handler ------------------
@Client.on_callback_query(filters.regex(r"^walletpay[_:]"))
async def process_wallet_payment(client, callback_query):
    try:
        data = callback_query.data
        if data.startswith("walletpay:"):
            key = data[len("walletpay:"):]
        else:
            # purana format: walletpay_<title>_<price>
            parts = data.split("_")
            key = "_".join(parts[1:-1])

        story = await get_story_by_key(key)
        if not story:
            return await callback_query.answer("❌ Story not found!", show_alert=True)

        user_id = callback_query.from_user.id
        # Price hamesha database se, button me likhe price par bharosa nahi
        price = float(story.get("price", 0) or 0)
        if price <= 0:
            await callback_query.answer("🎁 Free story!")
            await start_free_claim(client, user_id, story)
            return

        clean_title = story['title'].strip().split("\n")[0]
        story_id = story.get("story_id")
        delivery_link = _delivery_link_for(story, clean_title)

        # Never charge twice for a story the user already owns
        if await is_story_unlocked(user_id, clean_title, story_id):
            await notify_owned(client, callback_query.from_user, story, callback=callback_query)
            return

        # Atomic deduction: balance kam ho to kuch nahi katta, double-click par double nahi katta
        new_balance = await deduct_wallet_if_enough(user_id, price)
        if new_balance is None:
            current_balance = await get_user_wallet(user_id)
            return await callback_query.answer(
                f"❌ Insufficient Balance!\nRequired: ₹{price:g}\nAvailable: ₹{current_balance}\n\nPlease top-up your wallet.",
                show_alert=True
            )

        try:
            await add_user_purchase(user_id, clean_title, story_link=delivery_link, story_id=story_id)
        except Exception as db_err:
            await add_wallet_balance(user_id, price)  # the purchase was not saved, so give the money back
            print(f"Wallet purchase save failed, refunded: {db_err}")
            return await callback_query.answer("❌ Something went wrong. Your money was returned to your wallet. Please try again.", show_alert=True)

        await callback_query.answer("🎉 Purchase successful! Story unlocked.", show_alert=True)
        
        # Message for the admin's log channel: wallet purchases are approved automatically.
        try:
            await send_log(
                client,
                f"✅ <b>[WALLET · AUTO APPROVED] {sc('Story bought')}</b>\n\n"
                f"👤 <b>User:</b> {mention(user_id, callback_query.from_user.first_name)} (<code>{user_id}</code>)\n"
                f"📖 <b>Story:</b> {clean_title}\n"
                f"💸 <b>Deducted:</b> ₹{price:g}\n"
                f"👛 <b>Balance left:</b> ₹{new_balance}"
            )
        except Exception as log_err:
            print(f"Wallet purchase log failed: {log_err}")

        # Congratulations card (3 looks, Hindi + English boxes). If it fails the old message below is used.
        if await send_success(client, user_id, story=story, paid=f"₹{price:g}", method="Wallet",
                              balance=f"₹{new_balance}", link=delivery_link, user=callback_query.from_user):
            try:
                await callback_query.message.delete()      # the old story card still has Buy buttons
            except Exception:
                pass
            return

        success_text = (
            f"✅ <b>ᴘᴜʀᴄʜᴀsᴇ sᴜᴄᴄᴇssғᴜʟ!</b>\n\n"
            f"📖 <b>sᴛᴏʀʏ:</b> {clean_title}\n"
            f"💸 <b>ᴅᴇᴅᴜᴄᴛᴇᴅ:</b> ₹{price:g}\n"
            f"👛 <b>ʀᴇᴍᴀɪɴɪɴɢ ʙᴀʟᴀɴᴄᴇ:</b> ₹{new_balance}\n\n"
            f"👇 Click below to access your story files:"
        )
        
        access_btn = InlineKeyboardMarkup([
            [InlineKeyboardButton("📂 ɢᴇᴛ ғɪʟᴇs (Unlocked)", style=enums.ButtonStyle.PRIMARY, url=delivery_link)]
        ])
        
        try:
            await callback_query.message.edit_text(success_text, reply_markup=access_btn)
        except Exception:
            # photo message ho to caption edit karo
            try:
                await callback_query.message.edit_caption(success_text, reply_markup=access_btn)
            except Exception:
                await callback_query.message.reply_text(success_text, reply_markup=access_btn)

    except Exception as e:
        print(f"Error processing wallet payment: {e}")
        await callback_query.answer("❌ Error processing wallet payment!", show_alert=True)

# ------------------ Cart Checkout & Payment Handler ------------------
@Client.on_callback_query(filters.regex(r"^cartpay_(.*)"))
async def process_cart_payment(client, callback_query):
    try:
        data_parts = callback_query.data.split("_")
        
        if len(data_parts) < 3:
            return await callback_query.answer("❌ Your cart is empty or invalid!", show_alert=True)

        keys = [k for k in data_parts[2:] if k]
        if not keys:
            return await callback_query.answer("❌ Your cart is empty!", show_alert=True)

        user_id = callback_query.from_user.id

        # Stories + total price database se (button ke total par bharosa nahi)
        to_buy = []
        seen_ids = set()
        for key in keys:
            story = await get_story_by_key(key)
            if not story or str(story["_id"]) in seen_ids:
                continue
            seen_ids.add(str(story["_id"]))
            clean_title = story['title'].strip().split("\n")[0]
            if await is_story_unlocked(user_id, clean_title, story.get("story_id")):
                continue  # do not charge again for a story already owned
            to_buy.append((story, clean_title))

        if not to_buy:
            return await callback_query.answer("❌ No new stories to buy in this cart!", show_alert=True)

        total_price = round(sum(float(s.get("price", 0) or 0) for s, _ in to_buy), 2)

        new_balance = await deduct_wallet_if_enough(user_id, total_price)
        if new_balance is None:
            current_balance = await get_user_wallet(user_id)
            return await callback_query.answer(
                f"❌ Insufficient Balance!\nRequired: ₹{total_price:g}\nAvailable: ₹{current_balance}\n\nPlease add money to your wallet.",
                show_alert=True
            )

        purchased_list_text = ""
        try:
            for story, clean_title in to_buy:
                await add_user_purchase(
                    user_id, clean_title,
                    story_link=_delivery_link_for(story, clean_title),
                    story_id=story.get("story_id")
                )
                purchased_list_text += f"• {clean_title}\n"
        except Exception as db_err:
            await add_wallet_balance(user_id, total_price)  # give the money back
            print(f"Cart purchase save failed, refunded: {db_err}")
            return await callback_query.answer("❌ Something went wrong. Your money was returned to your wallet. Please try again.", show_alert=True)

        await callback_query.answer("🎉 Cart checkout successful! All stories unlocked.", show_alert=True)

        try:
            await send_log(
                client,
                f"✅ <b>[CART · WALLET · AUTO APPROVED] {sc('Stories bought')}</b>\n\n"
                f"👤 <b>User:</b> {mention(user_id, callback_query.from_user.first_name)} (<code>{user_id}</code>)\n"
                f"📚 <b>Stories:</b>\n{purchased_list_text}"
                f"💸 <b>Deducted:</b> ₹{total_price:g}\n"
                f"👛 <b>Balance left:</b> ₹{new_balance}"
            )
        except Exception as log_err:
            print(f"Cart purchase log failed: {log_err}")

        if await send_success(client, user_id, titles=[t for _, t in to_buy], paid=f"₹{total_price:g}", method="Wallet (cart)",
                              balance=f"₹{new_balance}", user=callback_query.from_user):
            try:
                await callback_query.message.delete()
            except Exception:
                pass
            return

        success_text = (
            f"✅ <b>ᴄᴀʀᴛ ᴄʜᴇᴄᴋᴏᴜᴛ sᴜᴄᴄᴇssғᴜʟ!</b>\n\n"
            f"📚 <b>Unlocked Stories:</b>\n{purchased_list_text}\n"
            f"💸 <b>Total Deducted:</b> ₹{total_price:g}\n"
            f"👛 <b>Remaining Balance:</b> ₹{new_balance}\n\n"
            f"👇 Click below to view your account/purchases and get files:"
        )
        
        access_btn = InlineKeyboardMarkup([
            [InlineKeyboardButton("👤 ᴍʏ ᴀᴄᴄᴏᴜɴᴛ & ғɪʟᴇs", callback_data="open_account_cb", style=enums.ButtonStyle.PRIMARY)]
        ])
        
        await callback_query.message.edit_text(success_text, reply_markup=access_btn)

    except Exception as e:
        print(f"Error processing cart checkout: {e}")
        await callback_query.answer("❌ Error processing cart checkout!", show_alert=True)

# ------------------ Process Start Custom Range Input Text ------------------
@Client.on_message(filters.private & filters.text, group=4)
async def process_start_range_input(client, message):
    user_id = message.from_user.id
    if user_id not in START_RANGE_WAITING:
        return message.continue_propagation()
        
    text = message.text.strip()
    if "-" not in text:
        return await message.reply_text("❌ <b>ɪɴᴠᴀʟɪᴅ ғᴏʀᴍᴀᴛ!</b> Please enter in format e.g., <code>1-5</code>")
        
    try:
        start_ep, end_ep = map(int, text.split("-"))
    except ValueError:
        return await message.reply_text("❌ <b>ɴᴜᴍʙᴇʀs ᴏɴʟ🇾!</b> Enter numbers like <code>1-5</code>.")
        
    data = START_RANGE_WAITING.get(user_id)
    story = data['story']
    
    db_first = story['first_msg_id']
    db_last = story['last_msg_id']
    
    if start_ep < 1 or start_ep > end_ep:
        return await message.reply_text("❌ <b>ɪɴᴠᴀʟɪᴅ ʀᴀɴɢᴇ!</b> Start number cannot be less than 1 or greater than end number.")

    START_RANGE_WAITING.pop(user_id, None)
    react_fire(client, message, "range")          # a valid file range was typed

    clean_title = story['title'].strip().split("\n")[0]
    
    await send_story_files_start(
        client=client, 
        user_id=user_id, 
        story=story, 
        first_id=db_first, 
        last_id=db_last, 
        clean_title=clean_title, 
        custom_range_text=f"(Episodes {start_ep} - {end_ep})",
        target_start_ep=start_ep,
        target_end_ep=end_ep
    )

# ------------------ Reply Keyboard Action & Pagination Handler ------------------
@Client.on_message(filters.private & filters.text, group=2)
async def handle_range_reply_buttons(client, message):
    user_id = message.from_user.id
    text = message.text.strip()

    if re.search(r"(?i)(stop delivery|sᴛᴏᴘ ᴅᴇʟɪᴠᴇʀʏ|🛑)", text):
        STOP_DELIVERY_USERS.add(user_id)
        return

    if user_id not in USER_ACTIVE_STORY:
        return message.continue_propagation()

    story = USER_ACTIVE_STORY[user_id]
    clean_title = story['title'].strip().split("\n")[0]
    custom_ranges = story.get('custom_ranges', [])
    current_page = USER_PAGINATION_PAGE.get(user_id, 0)

    if text.lower() in ["❌ cancel", "❌ ᴄᴀɴᴄᴇʟ"]:
        USER_ACTIVE_STORY.pop(user_id, None)
        USER_PAGINATION_PAGE.pop(user_id, None)
        return await message.reply_text(
            "❌ <b>ᴘʀᴏᴄᴇss ᴄᴀɴᴄᴇʟʟᴇᴅ.</b>", 
            reply_markup=MAIN_MENU
        )

    elif text == "ɴᴇxᴛ ▶️":
        new_page = current_page + 1
        USER_PAGINATION_PAGE[user_id] = new_page
        reply_kb = build_custom_range_reply_keyboard(custom_ranges, page=new_page)
        return await message.reply_text("📖 <b>sᴇʟᴇᴄᴛ ғɪʟᴇs (ɴᴇxᴛ ᴘᴀɢᴇ):</b>", reply_markup=reply_kb)

    elif text == "◀️ ʙᴀᴄᴋ":
        new_page = max(0, current_page - 1)
        USER_PAGINATION_PAGE[user_id] = new_page
        reply_kb = build_custom_range_reply_keyboard(custom_ranges, page=new_page)
        return await message.reply_text("📖 <b>sᴇʟᴇᴄᴛ ғɪʟᴇs (ᴘʀᴇᴠɪᴏᴜs ᴘᴀɢᴇ):</b>", reply_markup=reply_kb)

    elif text in ["👁️‍🗨️ ᴠɪᴇᴡ ᴀʟʟ", "View All"]:
        USER_PAGINATION_PAGE.pop(user_id, None)
        reply_kb = build_custom_range_reply_keyboard(custom_ranges, page=0, per_page=len(custom_ranges))
        return await message.reply_text("👁️‍🗨️ <b>Aʟʟ Aᴠᴀɪʟᴀʙʟᴇ Fɪʟᴇ Rᴀɴɢes:</b>", reply_markup=reply_kb)

    elif re.search(r"(?i)(full delivery|all files|📦)", text):
        react_fire(client, message, "range")
        USER_ACTIVE_STORY.pop(user_id, None)
        USER_PAGINATION_PAGE.pop(user_id, None)
        await send_story_files_start(
            client=client,
            user_id=user_id,
            story=story,
            first_id=story['first_msg_id'],
            last_id=story['last_msg_id'],
            clean_title=clean_title
        )

    elif text.startswith("Files "):
        range_name = text.replace("Files ", "").strip()
        target_range = next((r for r in custom_ranges if r['name'] == range_name), None)
        
        if target_range:
            react_fire(client, message, "range")
            USER_ACTIVE_STORY.pop(user_id, None)
            USER_PAGINATION_PAGE.pop(user_id, None)
            await send_story_files_start(
                client=client,
                user_id=user_id,
                story=story,
                first_id=target_range['first_id'],
                last_id=target_range['last_id'],
                clean_title=clean_title,
                custom_range_text=f"({range_name})"
            )
        else:
            return message.continue_propagation()
    else:
        return message.continue_propagation()

# ------------------ Start & Deep-Link Batch Delivery Handler ------------------
@Client.on_message(filters.command("start") & filters.private)
async def start_handler(client, message):
    user = message.from_user
    args = message.text.split(maxsplit=1)

    # Language: a user who has not chosen one yet picks it first. When he taps a language, plugins/language.py
    # calls this handler again with the same message, so registration, referral, deep links and the menu all run as before.
    if await needs_choice(user.id):
        from plugins.language import ask_language
        LANG_PENDING[user.id] = message
        return await ask_language(client, message)

    react_fire(client, message, "start")          # random emoji reaction on the user's /start
    
    try:
        registered = await is_user_registered(user.id)
        
        if len(args) > 1 and args[1].startswith("ref_"):
            try:
                referrer_id = int(args[1].split("_")[1])
                
                if referrer_id == user.id:
                    await message.reply_text(
                        "⚠️ <b>Self-referrals are not allowed!</b>\n"
                        "<i>Share your link with friends to earn rewards.</i>"
                    )
                elif not registered:
                    await register_user(user.id, user.first_name, user.username)
                    await users_col.update_one({"user_id": user.id}, {"$set": {"referred_by": referrer_id}})
                    
                    new_bal = await add_wallet_balance(referrer_id, REFER_BONUS)
                    
                    try:
                        await client.send_message(
                            chat_id=referrer_id,
                            text=f"🎉 <b>ɴᴇᴡ ʀᴇғᴇʀʀᴀʟ ᴀʟᴇʀᴛ!</b>\n\n"
                                 f"👤 <b>{user.first_name}</b> (<code>{user.id}</code>) joined via your link!\n"
                                 f"💰 Bonus received: <b>₹{REFER_BONUS:.2f}</b>\n"
                                 f"👛 New Balance: <b>₹{new_bal}</b>"
                        )
                    except Exception:
                        pass
                        
                    try:
                        log_text = (
                            f"<b>🆕 ɴᴇᴡ ᴜsᴇʀ ʀᴇɢɪsᴛᴇʀᴇᴅ (ᴠɪᴀ ʀᴇғᴇʀʀᴀʟ)!</b>\n"
                            f"<b>ɴᴀᴍᴇ:</b> {user.first_name}\n"
                            f"<b>ᴜsᴇʀ ɪᴅ:</b> <code>{user.id}</code>\n"
                            f"<b>ᴜsᴇʀɴᴀᴍᴇ:</b> @{user.username if user.username else 'None'}\n"
                            f"<b>ʀᴇғᴇʀʀᴇᴅ ʙʏ:</b> <code>{referrer_id}</code>"
                        )
                        await send_log(client, log_text)
                    except Exception:
                        pass
                else:
                    await message.reply_text(
                        "⚠️ <b>You are already a registered user!</b>\n"
                        "<i>Referral bonus applies to new users only.</i>"
                    )
            except Exception as ref_err:
                print(f"Referral processing error: {ref_err}")

        elif not registered:
            await register_user(user.id, user.first_name, user.username)
            try:
                log_text = (
                    f"<b>🆕 ɴᴇᴡ ᴜsᴇʀ ʀᴇɢɪsᴛᴇʀᴇᴅ!</b>\n"
                    f"<b>ɴᴀᴍᴇ:</b> {user.first_name}\n"
                    f"<b>ᴜsᴇʀ ɪᴅ:</b> <code>{user.id}</code>\n"
                    f"<b>ᴜsᴇʀɴᴀᴍᴇ:</b> @{user.username if user.username else 'None'}"
                )
                await send_log(client, log_text)
            except Exception as e:
                print(f"Log Error: {e}")
                
    except Exception as db_err:
        print(f"Database Error in /start registration: {db_err}")

    # Free story claim / ad-gate verify deep links
    if len(args) > 1 and args[1].startswith(("free_", "verify_")):
        return await handle_free_deeplink(client, message, args[1])

    # Deep-Link Logic for Demo Section
    if len(args) > 1 and args[1].startswith("demo_"):
        raw_param = args[1]
        try:
            demo_target = raw_param[len("demo_"):]
        except Exception:
            return await message.reply_text("❌ <b>ɪɴᴠᴀʟɪᴅ ᴏʀ ᴄᴏʀʀᴜᴘᴛᴇᴅ ᴅᴇᴍᴏ ʟɪɴᴋ!</b>")

        story = await get_story_by_key(demo_target)
        if not story or not story.get("demo_enabled"):
            return await message.reply_text("⚠️ <b>Demo is not available for this story!</b>")

        demo_ids = story.get("demo_msg_ids", [])
        if not demo_ids:
            return await message.reply_text("❌ <b>Demo files not found for this story!</b>")

        sent_messages = []
        header_msg = await message.reply_text(
            f"🎬 <b>ᴅᴇᴍᴏ / ᴘʀᴇᴠɪᴇᴡ ғᴏᴏᴛᴀɢᴇ:</b> <code>{story['title']}</code>\n\n"
            f"⏰ <i>This demo preview will automatically delete in 10 minutes!</i>"
        )
        sent_messages.append(header_msg)

        for msg_id in demo_ids:
            try:
                copied_msg = await client.copy_message(
                    chat_id=user.id,
                    from_chat_id=story_channel(story),
                    message_id=msg_id,
                    caption=f"🎧 <b>Demo Sample</b> - {story['title']}",
                    protect_content=True
                )
                sent_messages.append(copied_msg)
                await asyncio.sleep(1.5)
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
            except Exception as e:
                print(f"Error copying demo msg {msg_id}: {e}")

        async def auto_delete_task(messages_list):
            await asyncio.sleep(600)
            for msg in messages_list:
                try:
                    await msg.delete()
                except Exception:
                    pass

        asyncio.create_task(auto_delete_task(sent_messages))
        return

    # Deep-Link Logic for Cart Section
    if len(args) > 1 and args[1].startswith("cart_"):
        raw_param = args[1]
        try:
            titles_param = raw_param.replace("cart_", "")
            decoded_param = unquote(titles_param)
            raw_titles = decoded_param.split("__")
            
            valid_encoded_list = []
            cart_summary_text = ""
            total_price = 0.0

            for raw_t in raw_titles:
                clean_t = raw_t.strip()
                if clean_t:
                    story = await get_story_by_key(clean_t)
                    if story:
                        story_title = story.get("title", "").strip().splitlines()[0]
                        price = float(story.get('price', 0))
                        total_price += price
                        enc_t = _story_key(story, story_title)
                        valid_encoded_list.append(enc_t)
                        cart_summary_text += f"• <b>{story_title}</b> — ₹{price}\n"

            if not valid_encoded_list:
                return await message.reply_text(
                    "<b>❌ YOUR CART IS EMPTY OR STORIES NOT FOUND!</b>\n\n"
                    "Please add stories to your cart again from the store Mini App.",
                    parse_mode=ParseMode.HTML
                )

            wallet_bal = await get_user_wallet(user.id)
            callback_data_str = f"cartpay_{total_price}_" + "_".join(valid_encoded_list)
            
            btn = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"💳 ᴘᴀʏ ᴛᴏᴛᴀʟ (₹{total_price})", style=enums.ButtonStyle.PRIMARY, callback_data=callback_data_str)],
                [InlineKeyboardButton(f"👛 ᴘᴀʏ ᴠɪᴀ ᴡᴀʟʟᴇᴛ (Bal: ₹{wallet_bal})", style=enums.ButtonStyle.PRIMARY, callback_data=callback_data_str)]
            ])

            caption_text = (
                f"🛒 <b>ᴘʀᴇᴍɪᴜᴍ ᴄᴀʀᴛ ᴄʜᴇᴄᴋᴏᴜᴛ sᴇᴄᴛɪᴏɴ</b>\n\n"
                f"📦 <b>Items in Cart:</b>\n{cart_summary_text}\n"
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"💰 <b>Total Amount:</b> ₹{total_price}\n"
                f"👛 <b>Your Wallet Balance:</b> ₹{wallet_bal}\n"
                f"━━━━━━━━━━━━━━━━━━━\n\n"
                f"👇 <b>Click below to complete your checkout:</b>"
            )
            return await message.reply_text(caption_text, reply_markup=btn, parse_mode=ParseMode.HTML)
            
        except Exception as e:
            print(f"Error in cart deep-link: {e}")
            return await message.reply_text("<b>❌ An error occurred while opening your cart.</b>", parse_mode=ParseMode.HTML)

    # Deep-Link Logic for Single Delivery
    if len(args) > 1 and args[1].startswith("get_"):
        raw_param = args[1]
        try:
            encoded_title = raw_param[len("get_"):]
            new_range = None                       # get_<story>__new_<first>_<last>: only the files added by the latest update
            if "__new_" in encoded_title:
                encoded_title, _, _rng = encoded_title.partition("__new_")
                try:
                    _a, _b = _rng.split("_")
                    new_range = (int(_a), int(_b))
                except Exception:
                    new_range = None
            story_title = encoded_title
        except Exception:
            return await message.reply_text("❌ <b>ɪɴᴠᴀʟɪᴅ ᴏʀ ᴄᴏʀʀᴜᴘᴛᴇᴅ ʟɪɴᴋ!</b>")

        story = await get_story_by_key(story_title)
        if not story:
            return await message.reply_text("❌ <b>sᴛᴏʀʏ ɴᴏᴛ ғᴏᴜɴᴅ ɪɴ ᴅᴀᴛᴀʙᴀsᴇ!</b>")

        clean_title = story['title'].strip().split("\n")[0]
        encoded_title = _story_key(story, clean_title)

        unlocked = await is_story_unlocked(user.id, clean_title, story.get("story_id"))
        if not unlocked and float(story.get("price", 0) or 0) <= 0:
            await start_free_claim(client, user.id, story)
            return
        if not unlocked:
            buy_btn = InlineKeyboardMarkup([
                [InlineKeyboardButton("🛒 ʙᴜʏ ɴᴏᴡ", callback_data=f"buy:{encoded_title}")]
            ])
            return await message.reply_text(
                f"🔒 <b>ᴀᴄᴄᴇss ᴅᴇɴɪᴇᴅ!</b>\n\n"
                f"You haven't purchased <b>{clean_title}</b> yet.\n"
                f"Please buy it first to unlock access.",
                reply_markup=buy_btn
            )

        first_id = story.get('first_msg_id')
        last_id = story.get('last_msg_id')

        if not first_id or not last_id:
            return await message.reply_text("⚠️ <b>ɴᴏ ғɪʟᴇs ᴀssᴏᴄɪᴀᴛᴇᴅ ᴡɪᴛʜ ᴛʜɪs sᴛᴏʀʏ!</b>\nPlease contact support.")

        # "New episodes" button of the update notice: only the files that were added (it must lie inside the story)
        if new_range:
            try:
                nf, nl = int(new_range[0]), int(new_range[1])
                if int(first_id) <= nf <= nl <= int(last_id):
                    await send_story_files_start(client, user.id, story, nf, nl, clean_title)
                    return
            except Exception:
                pass                              # a wrong range: the normal menu below is shown

        custom_ranges = story.get('custom_ranges', [])

        USER_ACTIVE_STORY[user.id] = story
        USER_PAGINATION_PAGE[user.id] = 0

        if custom_ranges:
            reply_kb = build_custom_range_reply_keyboard(custom_ranges, page=0)
            return await message.reply_text(
                f"<b>sᴇʟᴇᴄᴛ ғɪʟᴇs:</b>\n\n"
                f"Which part would you like to receive?\n"
                f"Please use the keyboard options below.",
                reply_markup=reply_kb
            )

        await send_story_files_start(client, user.id, story, first_id, last_id, clean_title)
        return

    if len(args) > 1 and args[1].startswith("story_"):
        raw_param = args[1]
        story_title = raw_param[len("story_"):]
        story = await get_story_by_key(story_title)
        
        if story:
            clean_title = story['title'].strip().split("\n")[0]
            encoded_title = _story_key(story, clean_title)
            photo_url = story.get('photo', 'https://picsum.photos/400/200')
            wallet_bal = await get_user_wallet(user.id)
            
            miniapp_direct_url = f"{WEB_APP_URL}?tgWebAppStartParam={raw_param}"
            
            buttons = [
                [
                    InlineKeyboardButton(
                        "🚀 ᴏᴘᴇɴ ᴅɪʀᴇᴄᴛ sᴛᴏʀʏ ᴍɪɴɪ ᴀᴘᴘ", style=enums.ButtonStyle.PRIMARY, 
                        web_app=WebAppInfo(url=miniapp_direct_url)
                    )
                ]
            ]
            
            if story.get('demo_enabled', False):
                buttons.append([InlineKeyboardButton("🎬 ᴅᴇᴍᴏ / ᴘʀᴇᴠɪᴇᴡ", style=enums.ButtonStyle.PRIMARY, callback_data=f"viewdemo_{encoded_title}")])

            buttons.extend(buy_rows(encoded_title, story.get('price', 0), wallet_bal))
            
            btn = InlineKeyboardMarkup(buttons)
            
            values = {
                "story": clean_title,
                "status": story.get('status', 'Completed'),
                "platform": story.get('category', 'Pocket FM'),
                "genre": story.get('genre', 'Drama'),
                "episodes": story.get('episodes', 'N/A'),
                "id": story.get('story_id') or "",
                "price": price_label(story.get('price', 0)),
                "wallet": f"₹{wallet_bal}",
            }
            return await send_card(
                client, message.chat.id, "card", values, photo=photo_url, markup=btn, reply_to=message,
                footer="Choose an option below to view or purchase:"
            )
        else:
            return await message.reply_text("❌ <b>ᴛʜɪs sᴛᴏʀʏ ɪs ɴᴏᴛ ᴀᴠᴀɪʟᴀʙʟᴇ.</b>", reply_markup=MAIN_MENU)

    # Normal /start Welcome Message
    sent_msg = await message.reply_text("Pʟᴇᴀsᴇ Wᴀɪᴛ...")
    await asyncio.sleep(0.5)

    welcome_text = (
        f"<b>━━━━━━━━━━━━━━━━━━━━━━</b>\n"
        f"🌟 <b>sᴛᴏʀʏ sᴇʟʟᴇʀ ʙᴏᴛ</b> 🌟\n"
        f"<b>━━━━━━━━━━━━━━━━━━━━━━</b>\n\n"
        f"<b>ʜᴇʟʟᴏ {user.first_name}! 👋</b>\n\n"
        f"ᴡᴇʟᴄᴏᴍᴇ ᴛᴏ ᴏᴜʀ ʙᴏᴛ. ᴄʟɪᴄᴋ ᴛʜᴇ ʙᴜᴛᴛᴏɴs ʙᴇʟᴏᴡ ᴛᴏ ᴏᴘᴇɴ ᴛʜᴇ ᴍᴀʀᴋᴇᴛ, ᴄʜᴇᴄᴋ ʏᴏᴜʀ ᴡᴀʟʟᴇᴛ, ᴏʀ ᴠɪᴇᴡ ʏᴏᴜʀ ᴀᴄᴄᴏᴜɴᴛ:"
    )

    start_inline_kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "ᴏᴘᴇɴ ᴍᴀʀᴋᴇᴛ / sᴛᴏʀᴇ", 
                callback_data="open_market_cb", 
                style=enums.ButtonStyle.PRIMARY,
                icon_custom_emoji_id=6271714414752174368
            )
        ],
        [
            InlineKeyboardButton(
                "ᴍʏ ᴡᴀʟʟᴇᴛ", 
                callback_data="open_wallet_cb", 
                style=enums.ButtonStyle.PRIMARY,
                icon_custom_emoji_id=6305404262776050872
            ),
            InlineKeyboardButton(
                "ᴍʏ ᴀᴄᴄᴏᴜɴᴛ", 
                callback_data="open_account_cb", 
                style=enums.ButtonStyle.PRIMARY,
                icon_custom_emoji_id=6258072469043680391
            )
        ],
        [
            InlineKeyboardButton(
                "ʀᴇғᴇʀ & ᴇᴀʀɴ", 
                callback_data="open_refer_cb", 
                style=enums.ButtonStyle.PRIMARY,
                icon_custom_emoji_id=6305039783261378335
            )
        ],
        [
            InlineKeyboardButton(
                "ᴜᴘᴅᴀᴛᴇs", 
                url="https://t.me/freestoryhubMR", 
                style=enums.ButtonStyle.PRIMARY,
                icon_custom_emoji_id=5424818078833715060
            ),
            InlineKeyboardButton(
                "sᴜᴘᴘᴏʀᴛ", 
                url="https://t.me/pratilipifm0900", 
                style=enums.ButtonStyle.PRIMARY,
                icon_custom_emoji_id=6305082483826233985
            )
        ],
        [InlineKeyboardButton("🌐 ʟᴀɴɢᴜᴀɢᴇ / भाषा", callback_data="open_language_cb", style=enums.ButtonStyle.PRIMARY)]
    ])

    await sent_msg.edit_text(welcome_text, reply_markup=start_inline_kb)

# ------------------ Open Market Callback Handler ------------------
@Client.on_callback_query(filters.regex("^open_market_cb$"))
async def open_market_callback(client, callback_query):
    await callback_query.answer("🛒 Market Opened!")
    
    try:
        await callback_query.message.delete()
    except Exception as e:
        print(f"Error deleting welcome msg: {e}")

    await client.send_message(
        chat_id=callback_query.from_user.id,
        text="🛒 <b>ᴍᴀʀᴋᴇᴛ & sᴇᴀʀᴄʜ ᴍᴇɴᴜ</b>\n\n"
             "👇 Select a platform or search for your favorite story using the keyboard below:",
        reply_markup=MAIN_MENU
    )

# ------------------ Helper: Account Details & Pagination Renderer ------------------
async def send_or_edit_account_details(client, user, message_or_cb, page=0, is_callback=False):
    purchases = await get_user_purchases(user.id)
    balance = await get_user_wallet(user.id)
    
    acc_text = (
        f"<b>👤 ᴀᴄᴄᴏᴜɴᴛ ᴅᴇᴛᴀɪʟs:</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"<b>ɴᴀᴍᴇ:</b> {user.first_name}\n"
        f"<b>ᴜsᴇʀ ɪᴅ:</b> <code>{user.id}</code>\n"
        f"<b>ᴜsᴇʀɴᴀᴍᴇ:</b> @{user.username if user.username else 'N/A'}\n"
        f"<b>👛 ᴡᴀʟʟᴇᴛ ʙᴀʟᴀɴᴄᴇ:</b> ₹{balance}\n"
        f"<b>sᴛᴀᴛᴜs:</b> ᴀᴄᴛɪᴠᴇ ᴜsᴇʀ ⚡\n"
        f"━━━━━━━━━━━━━━━━━━━\n\n"
    )
    
    buttons = []
    
    if not purchases:
        acc_text += "❌ <b>ʏᴏᴜ ʜᴀᴠᴇɴ'ᴛ ᴘᴜʀᴄʜᴀsᴇᴅ ᴀɴʏ sᴛᴏʀɪᴇs ʏᴇᴛ.</b>"
    else:
        total_purchases = len(purchases)
        per_page = 10
        total_pages = (total_purchases + per_page - 1) // per_page
        
        page = max(0, min(page, total_pages - 1))
        USER_ACCOUNT_PAGINATION[user.id] = page

        start_idx = page * per_page
        end_idx = start_idx + per_page
        current_page_items = purchases[start_idx:end_idx]

        acc_text += f"📖 <b>ʏᴏᴜʀ ᴘᴜʀᴄʜᴀsᴇᴅ sᴛᴏʀɪᴇs ({total_purchases}):</b>\n"
        acc_text += f"<i>Page {page + 1} of {total_pages}</i>\n\n"
        
        for item in current_page_items:
            story_title = item.get('story_title', '')
            clean_title = story_title.strip().split("\n")[0]
            sid = item.get('story_id')
            if not sid:
                _doc = await get_story_by_title(clean_title)
                sid = _doc.get('story_id') if _doc else None
            delivery_link = (
                f"https://t.me/{BOT_USERNAME}?start=get_{sid}" if sid
                else f"https://t.me/{BOT_USERNAME}?start=get_{clean_title.replace(' ', '_')[:40]}"
            )
            
            acc_text += f"• <b>{clean_title}</b>\n"
            buttons.append([InlineKeyboardButton(f"🚀 ᴀᴄᴄᴇss {clean_title}", url=delivery_link)])

        nav_buttons = []
        if page > 0:
            nav_buttons.append(InlineKeyboardButton("◀️ ʙᴀᴄᴋ", style=enums.ButtonStyle.PRIMARY, callback_data=f"accpage_{page - 1}"))
        if end_idx < total_purchases:
            nav_buttons.append(InlineKeyboardButton("ɴᴇxᴛ ▶️", style=enums.ButtonStyle.PRIMARY, callback_data=f"accpage_{page + 1}"))

        if nav_buttons:
            buttons.append(nav_buttons)

    buttons.append([InlineKeyboardButton("❌ ᴄʟᴏsᴇ", callback_data="close_message", style=enums.ButtonStyle.DANGER)])
    reply_markup = InlineKeyboardMarkup(buttons)

    if is_callback:
        try:
            await message_or_cb.message.edit_text(acc_text, reply_markup=reply_markup)
        except MessageNotModified:
            pass
        except Exception:
            await message_or_cb.message.reply_text(acc_text, reply_markup=reply_markup)
    else:
        await message_or_cb.reply_text(acc_text, reply_markup=reply_markup)

# ------------------ Account Pagination Callback Handler ------------------
@Client.on_callback_query(filters.regex(r"^accpage_"))
async def account_pagination_cb(client, callback_query):
    user = callback_query.from_user
    try:
        page = int(callback_query.data.split("_")[1])
        await send_or_edit_account_details(client, user, callback_query, page=page, is_callback=True)
    except Exception as e:
        print(f"Error in account_pagination_cb: {e}")
    await callback_query.answer()

# ------------------ Callback Handlers for Start Inline Buttons ------------------

@Client.on_callback_query(filters.regex("^open_wallet_cb$"))
async def cb_wallet_handler(client, callback_query):
    user_id = callback_query.from_user.id
    balance = await get_user_wallet(user_id)
    
    text = (
        f"<b>👛 ʏᴏᴜʀ ᴡᴀʟʟᴇᴛ ᴅᴇᴛᴀɪʟs</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"<b>💳 ᴄᴜʀʀᴇɴᴛ ʙᴀʟᴀɴᴄᴇ:</b> ₹{balance}\n"
        f"━━━━━━━━━━━━━━━━━━━\n\n"
        f"💡 <i>Use wallet balance for 1-click instant purchases.</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ ᴀᴅᴅ ᴍᴏɴᴇʏ / ᴛᴏᴘ-ᴜᴘ", callback_data="add_wallet_funds", style=enums.ButtonStyle.PRIMARY)],
        [InlineKeyboardButton("❌ ᴄʟᴏsᴇ", callback_data="close_message", style=enums.ButtonStyle.DANGER)]
    ])
    await callback_query.message.reply_text(text, reply_markup=kb)
    await callback_query.answer()

@Client.on_callback_query(filters.regex("^open_account_cb$"))
async def cb_account_handler(client, callback_query):
    user = callback_query.from_user
    await send_or_edit_account_details(client, user, callback_query, page=0, is_callback=True)
    await callback_query.answer()

@Client.on_callback_query(filters.regex("^open_refer_cb$"))
async def cb_refer_handler(client, callback_query):
    user_id = callback_query.from_user.id
    refer_link = f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}"
    wallet = await get_user_wallet(user_id)
    total_refs = await get_referred_users_count(user_id)
    
    text = (
        f"🎁 <b><u>ʀᴇғᴇʀ & ᴇᴀʀɴ ᴘʀᴏɢʀᴀᴍ</u></b>\n\n"
        f"Share the bot with your friends and earn <b>₹1.00</b> directly into your wallet for every new user!\n\n"
        f"📊 <b>Your Details:</b>\n"
        f"👥 <b>Total Referred:</b> {total_refs} Users\n"
        f"👛 <b>Wallet Balance:</b> ₹{wallet}\n\n"
        f"🔗 <b>Your Personal Referral Link:</b>\n"
        f"<code>{refer_link}</code>"
    )
    
    share_text = url_quote("✨ Listen to your favorite audio stories and podcasts easily! Join now:")
    share_url = f"https://t.me/share/url?url={url_quote(refer_link)}&text={share_text}"
    
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 sʜᴀʀᴇ ᴡɪᴛʜ ғʀɪᴇɴᴅs", style=enums.ButtonStyle.PRIMARY, url=share_url)],
        [InlineKeyboardButton("❌ ᴄʟᴏsᴇ", callback_data="close_message", style=enums.ButtonStyle.DANGER)]
    ])
    await callback_query.message.reply_text(text, reply_markup=kb, disable_web_page_preview=True)
    await callback_query.answer()

# ------------------ Wallet System Handlers ------------------

@Client.on_message(filters.regex("^(💼 ᴍʏ ᴡᴀʟʟᴇᴛ|💼 My Wallet)$") & filters.private)
async def wallet_handler(client, message):
    user_id = message.from_user.id
    balance = await get_user_wallet(user_id)
    
    text = (
        f"<b>👛 ʏᴏᴜʀ ᴡᴀʟʟᴇᴛ ᴅᴇᴛᴀɪʟs</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"<b>💳 ᴄᴜʀʀᴇɴᴛ ʙᴀʟᴀɴᴄᴇ:</b> ₹{balance}\n"
        f"━━━━━━━━━━━━━━━━━━━\n\n"
        f"💡 <i>Use wallet balance for 1-click instant purchases inside Mini App or Bot.</i>"
    )
    
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ ᴀᴅᴅ ᴍᴏɴᴇʏ / ᴛᴏᴘ-ᴜᴘ", callback_data="add_wallet_funds", style=enums.ButtonStyle.PRIMARY)]
    ])
    
    await message.reply_text(text, reply_markup=kb)

@Client.on_callback_query(filters.regex("^add_wallet_funds$"))
async def add_funds_callback(client, callback_query):
    text = (
        "<b>➕ ᴀᴅᴅ ᴍᴏɴᴇʏ ᴛᴏ ᴡᴀʟʟᴇᴛ</b>\n\n"
        "Contact admin or send payment screenshot to top-up your wallet balance automatically."
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 ᴄᴏɴᴛᴀᴄᴛ ᴀᴅᴍɪɴ ғᴏʀ ᴛᴏᴘᴜᴘ", url="https://t.me/kaluu_help_bot", style=enums.ButtonStyle.PRIMARY)]
    ])
    await callback_query.message.edit_text(text, reply_markup=kb)

# ------------------ Refer & Earn Keyboard Handler ------------------

@Client.on_message(filters.regex("^(🎁 ʀᴇғᴇʀ & ᴇᴀʀɴ|🎁 Refer & Earn)$") & filters.private)
async def refer_earn_handler(client, message):
    user_id = message.from_user.id
    refer_link = f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}"
    
    wallet = await get_user_wallet(user_id)
    total_refs = await get_referred_users_count(user_id)
    
    text = (
        f"🎁 <b><u>ʀᴇғᴇʀ & ᴇᴀʀɴ ᴘʀᴏɢʀᴀᴍ</u></b>\n\n"
        f"Share the bot with your friends and earn <b>₹1.00</b> directly into your wallet for every new user!\n\n"
        f"📊 <b>Your Details:</b>\n"
        f"👥 <b>Total Referred:</b> {total_refs} Users\n"
        f"👛 <b>Wallet Balance:</b> ₹{wallet}\n\n"
        f"🔗 <b>Your Personal Referral Link:</b>\n"
        f"<code>{refer_link}</code>"
    )
    
    share_text = url_quote("✨ Listen to your favorite audio stories and podcasts easily! Join now:")
    share_url = f"https://t.me/share/url?url={url_quote(refer_link)}&text={share_text}"
    
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 sʜᴀʀᴇ ᴡɪᴛʜ ғʀɪᴇɴᴅs", style=enums.ButtonStyle.PRIMARY, url=share_url)],
        [InlineKeyboardButton("❌ ᴄʟᴏsᴇ", callback_data="close_message", style=enums.ButtonStyle.DANGER)]
    ])
    
    await message.reply_text(text, reply_markup=kb, disable_web_page_preview=True)

# ------------------ Dynamic Button Handlers ------------------

@Client.on_message(filters.regex("^(🚀 ᴏᴘᴇɴ ᴍɪɴɪ ᴀᴘᴘ|🚀 Open Mini App)$") & filters.private)
async def open_miniapp_handler(client, message):
    text = (
        "🚀 <b>ᴍɪɴɪ sᴛᴏʀᴇ ᴀᴘᴘ</b>\n\n"
        "ᴄʟɪᴄᴋ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ᴏᴘᴇɴ ᴏᴜʀ ᴏғғɪᴄɪᴀʟ ᴍɪɴɪ ᴀᴘᴘ ᴀɴᴅ ᴇxᴘʟᴏʀᴇ ᴀʟʟ sᴛᴏʀɪᴇs!"
    )
    btn = InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 ʟᴀᴜɴᴄʜ ᴍɪɴɪ ᴀᴘᴘ", style=enums.ButtonStyle.PRIMARY, web_app=WebAppInfo(url=WEB_APP_URL))],
        [InlineKeyboardButton("❌ ᴄʟᴏsᴇ", callback_data="close_message", style=enums.ButtonStyle.DANGER)]
    ])
    await message.reply_text(text, reply_markup=btn)

@Client.on_message(filters.regex("^(📢 ᴜᴘᴅᴀᴛᴇs ᴄʜᴀɴɴᴇʟ|📢 Updates Channel)$") & filters.private)
async def updates_handler(client, message):
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 ᴊᴏɪɴ ᴄʜᴀɴɴᴇʟ", url="https://t.me/freestoryhubMR", style=enums.ButtonStyle.PRIMARY)],
        [InlineKeyboardButton("❌ ᴄʟᴏsᴇ", callback_data="close_message", style=enums.ButtonStyle.DANGER)]
    ])
    await message.reply_text("<b>📢 ᴜᴘᴅᴀᴛᴇs ᴄʜᴀɴɴᴇʟ:</b>\n\nᴊᴏɪɴ ᴏᴜʀ ᴄʜᴀɴɴᴇʟ ғᴏʀ ᴛʜᴇ ʟᴀᴛᴇsᴛ ᴜᴘᴅᴀᴛᴇs ᴀɴᴅ ɴᴇᴡ sᴛᴏʀɪᴇs!", reply_markup=kb)

@Client.on_message(filters.regex("^(👤 ᴍʏ ᴀᴄᴄᴏᴜɴᴛ|👤 My Account)$") & filters.private)
async def account_handler(client, message):
    user = message.from_user
    await send_or_edit_account_details(client, user, message, page=0, is_callback=False)

@Client.on_message(filters.regex("^(📞 sᴜᴘᴘᴏʀᴛ|📞 Support)$") & filters.private)
async def support_handler(client, message):
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ", url="https://t.me/pratilipifm0900", style=enums.ButtonStyle.PRIMARY)],
        [InlineKeyboardButton("❌ ᴄʟᴏsᴇ", callback_data="close_message", style=enums.ButtonStyle.DANGER)]
    ])
    await message.reply_text("<b>📞 ᴄᴜsᴛᴏᴍᴇʀ sᴜᴘᴘᴏʀᴛ:</b>\n\nɪғ ʏᴏᴜ ғᴀᴄᴇ ᴀɴʏ ɪssᴜᴇs, ғᴇᴇʟ ғʀᴇᴇ ᴛᴏ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.", reply_markup=kb)
