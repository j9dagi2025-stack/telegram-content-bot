import asyncio
import logging
from datetime import timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from auth_token import verify_access_payload
from config import ADMIN_IDS, CONTENT_BOT_TOKEN, MAIN_BOT_USERNAME, SUPPORT_URL
from mongo_db import content_items_col, now_utc, users_col

logging.basicConfig(level=logging.INFO)


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def parse_int(val: str) -> int | None:
    try:
        return int(val)
    except Exception:
        return None


def verify_access(user_id: int) -> tuple[bool, str, str | None]:
    doc = users_col.find_one({"user_id": user_id})
    if not doc:
        return False, "Aapka account Main Bot mein registered nahi hai.", None

    plan_key = doc.get("plan_key")
    status = doc.get("status", "none")
    revoked = int(doc.get("revoked", 0))
    expires_at = doc.get("expires_at")

    if revoked == 1:
        return False, "Aapka access admin ne revoke kar diya hai.", plan_key
    if status != "approved" or not expires_at:
        return False, "Aapka plan active nahi hai.", plan_key

    exp_dt = expires_at if getattr(expires_at, "tzinfo", None) else expires_at.replace(tzinfo=timezone.utc)
    if exp_dt <= now_utc():
        users_col.update_one({"user_id": user_id}, {"$set": {"status": "expired", "updated_at": now_utc()}})
        return False, "Aapka plan expire ho chuka hai.", plan_key

    return True, f"Plan: {plan_key}", plan_key


def main_bot_redirect_kb(plan_key: str | None = None) -> InlineKeyboardMarkup:
    suffix = f"?start=renew_{plan_key}" if plan_key else ""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💎 Renew / Buy Plan (Main Bot)", url=f"https://t.me/{MAIN_BOT_USERNAME}{suffix}")],
        [InlineKeyboardButton("🆘 Support", url=SUPPORT_URL)],
    ])


def categories_kb(plan_key: str) -> InlineKeyboardMarkup:
    cats = content_items_col.distinct("category", {"$or": [{"plan_key": plan_key}, {"plan_key": "all"}]})
    rows = [[InlineKeyboardButton(f"📂 {c}", callback_data=f"cat:{plan_key}:{c}")] for c in sorted(cats)]
    if not rows:
        rows = [[InlineKeyboardButton("📦 All Items", callback_data=f"cat:{plan_key}:__ALL__")]]
    return InlineKeyboardMarkup(rows)


async def send_protected_item(context: ContextTypes.DEFAULT_TYPE, chat_id: int, item: dict):
    ok, reason, plan_key = verify_access(chat_id)
    if not ok:
        await context.bot.send_message(
            chat_id,
            f"🔒 Access locked: {reason}",
            reply_markup=main_bot_redirect_kb(plan_key),
        )
        return

    ttl = int(item.get("ttl_seconds") or 120)
    cap = (
        f"📁 *{item.get('category', 'General')}* | `[{item.get('code', '')}]` *{item.get('title', 'Content')}*\n"
        f"⏳ Auto-delete: `{ttl}s`"
    )
    mtype = item.get("media_type", "video")
    fid = item.get("file_id")
    if not fid:
        return

    if mtype == "photo":
        msg = await context.bot.send_photo(chat_id, fid, caption=cap, parse_mode="Markdown", protect_content=True)
    elif mtype == "document":
        msg = await context.bot.send_document(chat_id, fid, caption=cap, parse_mode="Markdown", protect_content=True)
    else:
        msg = await context.bot.send_video(chat_id, fid, caption=cap, parse_mode="Markdown", protect_content=True)

    code = item.get("code", "")

    async def _expire_msg():
        await asyncio.sleep(ttl)
        try:
            await context.bot.delete_message(chat_id, msg.message_id)
        except Exception:
            pass
        still_ok, _, _ = verify_access(chat_id)
        if still_ok and code:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"🔄 Re-open [{code}]", callback_data=f"open_code:{code}")]])
            try:
                await context.bot.send_message(chat_id, f"🗑️ `[{code}]` delete ho gaya.", parse_mode="Markdown", reply_markup=kb)
            except Exception:
                pass

    asyncio.create_task(_expire_msg())


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    args = context.args or []

    if args:
        ok_tok, msg_tok = verify_access_payload(args[0], user.id)
        if not ok_tok:
            await update.message.reply_text(f"🔒 Link invalid/expired: {msg_tok}", reply_markup=main_bot_redirect_kb())
            return

    ok, info, plan_key = verify_access(user.id)
    if not ok:
        await update.message.reply_text(f"⛔ Access denied: {info}", reply_markup=main_bot_redirect_kb(plan_key))
        return

    await update.message.reply_text(f"✅ Verified ({info})\nCategory chunein:", reply_markup=categories_kb(plan_key or "all"))


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    data = q.data

    ok, reason, plan_key = verify_access(uid)
    if not ok:
        await q.edit_message_text(f"🔒 {reason}", reply_markup=main_bot_redirect_kb(plan_key))
        return

    if data.startswith("cat:"):
        _, pkey, cat = data.split(":", 2)
        query = {"$or": [{"plan_key": pkey}, {"plan_key": "all"}]}
        if cat != "__ALL__":
            query["category"] = cat
        items = list(content_items_col.find(query).sort("code", 1))
        if not items:
            await q.edit_message_text("📂 Is category mein koi item nahi hai.")
            return
        btns = [[InlineKeyboardButton(f"[{it.get('code')}] {it.get('title')}", callback_data=f"open_code:{it.get('code')}")] for it in items]
        btns.append([InlineKeyboardButton("⬅️ Categories", callback_data="back_cats")])
        await q.edit_message_text(f"📂 *{cat}* — Content chunein:", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(btns))
    elif data == "back_cats":
        await q.edit_message_text("Category chunein:", reply_markup=categories_kb(plan_key or "all"))
    elif data.startswith("open_code:"):
        code = data.split(":", 1)[1]
        item = content_items_col.find_one({"code": code, "$or": [{"plan_key": plan_key}, {"plan_key": "all"}]})
        if item:
            await send_protected_item(context, uid, item)


async def addcontent_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or len(context.args) < 5:
        return
    ttl = parse_int(context.args[3])
    if not ttl:
        return
    context.user_data["pending_content"] = {
        "plan_key": context.args[0].lower(),
        "category": context.args[1],
        "code": context.args[2],
        "ttl_seconds": ttl,
        "title": " ".join(context.args[4:]),
    }
    await update.message.reply_text("📤 Ab video/photo/document bhejein (file_id save hoga).")


async def addfileid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or len(context.args) < 7:
        return
    ttl = parse_int(context.args[3])
    if not ttl:
        return
    code = context.args[2]
    content_items_col.update_one(
        {"code": code},
        {"$set": {
            "plan_key": context.args[0].lower(), "category": context.args[1],
            "code": code, "ttl_seconds": ttl, "media_type": context.args[4].lower(),
            "file_id": context.args[5], "title": " ".join(context.args[6:]), "updated_at": now_utc(),
        }},
        upsert=True,
    )
    await update.message.reply_text(f"✅ Saved `[{code}]`.", parse_mode="Markdown")


async def updatecontent_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or len(context.args) < 5:
        return
    ttl = parse_int(context.args[3])
    if not ttl:
        return
    res = content_items_col.update_one(
        {"code": context.args[0]},
        {"$set": {"plan_key": context.args[1].lower(), "category": context.args[2], "ttl_seconds": ttl, "title": " ".join(context.args[4:]), "updated_at": now_utc()}},
    )
    await update.message.reply_text("✅ Updated." if res.matched_count else "Code nahi mila.")


async def delcontent_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not context.args:
        return
    res = content_items_col.delete_one({"code": context.args[0]})
    await update.message.reply_text("🗑️ Deleted." if res.deleted_count else "Code nahi mila.")


async def listcontent_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    q = {"plan_key": context.args[0].lower()} if context.args else {}
    rows = list(content_items_col.find(q).sort("code", 1).limit(30))
    await update.message.reply_text(
        "\n".join(f"`[{r.get('code')}]` {r.get('plan_key')}/{r.get('category')} TTL:{r.get('ttl_seconds')}s — {r.get('title')}" for r in rows) or "Empty.",
        parse_mode="Markdown",
    )


async def save_media_file_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    pending = context.user_data.pop("pending_content", None)
    if not pending:
        return
    msg = update.message
    if msg.video:
        mtype, fid = "video", msg.video.file_id
    elif msg.photo:
        mtype, fid = "photo", msg.photo[-1].file_id
    elif msg.document:
        mtype, fid = "document", msg.document.file_id
    else:
        return
    content_items_col.update_one(
        {"code": pending["code"]},
        {"$set": {**pending, "media_type": mtype, "file_id": fid, "updated_at": now_utc()}},
        upsert=True,
    )
    await msg.reply_text(f"✅ Saved `[{pending['code']}]`.", parse_mode="Markdown")


def main():
    app = ApplicationBuilder().token(CONTENT_BOT_TOKEN).build()
    for name, fn in [
        ("start", start_cmd), ("addcontent", addcontent_cmd), ("addfileid", addfileid_cmd),
        ("updatecontent", updatecontent_cmd), ("delcontent", delcontent_cmd), ("listcontent", listcontent_cmd),
    ]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.VIDEO | filters.PHOTO | filters.Document.ALL, save_media_file_id))
    app.run_polling()


if __name__ == "__main__":
    main()
