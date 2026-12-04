from telegram.ext import Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler, MessageHandler, filters

from app.bot.admin_handlers import (
    admin_command,
    admin_ops_callback,
    approve_command,
    broadcast_callback,
    broadcast_command,
    clear_welcome_video_command,
    restore_command,
    set_welcome_video_command,
    suspend_command,
)
from app.bot.handlers import (
    admin_review_callback,
    channel_gate_callback,
    chat_member_update,
    menu_callback,
    onboarding_callback,
    pair_select_callback,
    photo_input,
    session_discipline_callback,
    start,
    text_input,
)
from app.bot.preflight_handler import preflight_command
from app.bot.set_token_handler import set_token_command
from app.bot.spread_status_handler import spread_status_command
from app.core.config import get_settings

settings = get_settings()


def build_telegram_application() -> Application | None:
    if not settings.telegram_bot_token:
        return None

    application = Application.builder().token(settings.telegram_bot_token).updater(None).build()
    application.add_handler(ChatMemberHandler(chat_member_update, ChatMemberHandler.CHAT_MEMBER))
    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('admin', admin_command))
    application.add_handler(CommandHandler('broadcast', broadcast_command))
    application.add_handler(CommandHandler('approve', approve_command))
    application.add_handler(CommandHandler('suspend', suspend_command))
    application.add_handler(CommandHandler('restore', restore_command))
    application.add_handler(CommandHandler('set_welcome_video', set_welcome_video_command))
    application.add_handler(CommandHandler('clear_welcome_video', clear_welcome_video_command))
    application.add_handler(CommandHandler('hl_status', spread_status_command))
    application.add_handler(CommandHandler('spread_status', spread_status_command))
    application.add_handler(CommandHandler('preflight', preflight_command))
    application.add_handler(CommandHandler('set_token', set_token_command))
    application.add_handler(CallbackQueryHandler(broadcast_callback, pattern=r'^adminops:broadcast_(confirm|cancel):'))
    application.add_handler(CallbackQueryHandler(admin_ops_callback, pattern=r'^adminops:'))
    application.add_handler(CallbackQueryHandler(admin_review_callback, pattern=r'^admin:'))
    application.add_handler(CallbackQueryHandler(channel_gate_callback, pattern=r'^gate:'))
    application.add_handler(CallbackQueryHandler(session_discipline_callback, pattern=r'^discipline:'))
    application.add_handler(CallbackQueryHandler(onboarding_callback, pattern=r'^onboard:'))
    application.add_handler(CallbackQueryHandler(pair_select_callback, pattern=r'^pair:(select|scan):'))
    application.add_handler(CallbackQueryHandler(menu_callback, pattern=r'^menu:'))
    application.add_handler(MessageHandler(filters.PHOTO, photo_input))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_input))
    return application
