"""`/orchestrator`: the chat's model leads, others do the work."""

import html

from telegram import Update
from telegram.ext import ContextTypes

from ...engines import workers


async def orchestrator_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    bot = context.bot_data["settings"].bot_id
    wanted = (context.args or [""])[0].lower()
    if wanted in ("on", "off"):
        workers.switch(bot, wanted == "on")
    lines = [f"🎼 <b>Orchestrator</b>: {'on' if workers.is_on(bot) else 'off'}"]
    if wanted == "on":
        lines.append(
            "The model in this chat talks to you and gives the work to others. "
            "Choose who leads with /model."
        )
    elif not wanted:
        lines.append("Change it with <code>/orchestrator on</code> or <code>off</code>.")
    lines += ["", "<b>Workers</b>"]
    lines += [html.escape(workers.describe(s)) for s in workers.everyone(bot)] or ["none"]
    await update.message.reply_text("\n".join(lines)[:4000], parse_mode="HTML")
