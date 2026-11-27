import os
import asyncio
import logging
from datetime import timedelta, datetime, timezone, time
from zoneinfo import ZoneInfo
from logging.handlers import RotatingFileHandler

from telethon import TelegramClient, events
from telethon.tl.functions.messages import SendVoteRequest
from telethon.tl.functions.updates import GetStateRequest

LOG_DIR = "/app/logs"
os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(
            f"{LOG_DIR}/bot.log", maxBytes=5 * 1024 * 1024, backupCount=3
        ),
    ],
)
log = logging.getLogger(__name__)

logging.getLogger("telethon").setLevel(logging.WARNING)

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
CHAT_ID = int(os.environ["CHAT_ID"])
TOPIC_IDS = (
    {int(t) for t in os.environ["TOPIC_ID"].split(",")}
    if os.environ.get("TOPIC_ID")
    else None
)
POLL_AUTHOR_IDS = (
    {int(a) for a in os.environ["POLL_AUTHOR_ID"].split(",")}
    if os.environ.get("POLL_AUTHOR_ID")
    else None
)

SESSION_PATH = "/app/data/bot"

# Polls drop Tuesdays at 16:00 Prague time. Around then, start from a fresh
# connection and ping often so a dead socket is caught in seconds rather than
# waiting for Telethon's 60s keepalive.
WARMUP_TZ = ZoneInfo("Europe/Prague")
WARMUP_WEEKDAY = 1  # Tuesday
WARMUP_START = time(15, 55)
WARMUP_END = time(16, 10)
WARMUP_PING_INTERVAL = 10
WARMUP_PING_TIMEOUT = 5

client = TelegramClient(SESSION_PATH, API_ID, API_HASH)

# Held while we deliberately reconnect, so main() doesn't treat it as fatal.
reconnect_lock = asyncio.Lock()


@client.on(events.NewMessage(chats=CHAT_ID))
async def handle_poll(event):
    log.debug("New message in chat %d, msg_id=%d", event.chat_id, event.message.id)

    if TOPIC_IDS is not None:
        reply_to = event.message.reply_to
        if not reply_to or getattr(reply_to, "forum_topic", False) is False:
            log.debug("Skipping — not in target topic")
            return
        thread_id = reply_to.reply_to_top_id or reply_to.reply_to_msg_id
        if thread_id not in TOPIC_IDS:
            log.debug("Skipping — topic %s not in %s", thread_id, TOPIC_IDS)
            return

    poll = event.message.poll
    if poll is None:
        log.debug("Skipping — not a poll")
        return

    author_id = getattr(event.message.from_id, "user_id", None)
    if POLL_AUTHOR_IDS is not None and author_id not in POLL_AUTHOR_IDS:
        log.info("Skipping poll — author %s not in %s", author_id, POLL_AUTHOR_IDS)
        return

    target = next(
        (a for a in poll.poll.answers if "иду" in a.text.text.lower()),
        None,
    )
    if target is None:
        log.debug("Skipping — no 'иду' option in poll: %s", poll.poll.question)
        return

    log.info("Poll detected: %s — voting for %r", poll.poll.question, target.text.text)

    # Measure server-side delivery lag: how long between Telegram stamping the
    # poll message and us actually processing it. message.date is UTC, 1s res.
    lag = (datetime.now(timezone.utc) - event.message.date).total_seconds()
    log.info("Delivery lag (poll date -> handler): %.2fs", lag)

    t0 = datetime.now(timezone.utc)
    try:
        await client(SendVoteRequest(
            peer=event.chat_id,
            msg_id=event.message.id,
            options=[target.option],
        ))
        vote_ms = (datetime.now(timezone.utc) - t0).total_seconds() * 1000
        log.info("Voted successfully (SendVote round-trip %.0fms)", vote_ms)
    except Exception:
        log.exception("Failed to vote")
        return

    # Fire-and-forget the reminder so it never sits in the vote critical path.
    # Awaiting it here would delay the next poll's handler when updates are
    # dispatched sequentially (e.g. two polls posted back-to-back).
    asyncio.create_task(schedule_reminder(poll.poll.question))


async def schedule_reminder(question):
    try:
        await client.send_message(
            "me",
            f"Voted on poll: {question}",
            schedule=timedelta(minutes=1),
        )
        log.info("Scheduled reminder to Saved Messages in 1 min")
    except Exception:
        log.exception("Failed to schedule reminder")


def next_warmup_window(now):
    for days in range(8):
        day = (now + timedelta(days=days)).date()
        if day.weekday() != WARMUP_WEEKDAY:
            continue
        start = datetime.combine(day, WARMUP_START, WARMUP_TZ)
        end = datetime.combine(day, WARMUP_END, WARMUP_TZ)
        if end > now:
            return start, end


async def reconnect():
    async with reconnect_lock:
        # Same low-level reconnect Telethon uses when switching DCs; the
        # public disconnect() would also close the session and stop handlers.
        await client._disconnect()
        await client.connect()
        # Tell Telegram we want updates on the new connection.
        await client(GetStateRequest())


async def ping():
    t0 = datetime.now(timezone.utc)
    await asyncio.wait_for(client(GetStateRequest()), WARMUP_PING_TIMEOUT)
    return (datetime.now(timezone.utc) - t0).total_seconds() * 1000


async def warmup_window(end):
    log.info("Warm-up: forcing a fresh connection until %s", end.strftime("%H:%M"))
    t0 = datetime.now(timezone.utc)
    await reconnect()
    log.info("Warm-up: reconnected in %.0fms",
             (datetime.now(timezone.utc) - t0).total_seconds() * 1000)

    pings, worst = 0, 0.0
    while datetime.now(WARMUP_TZ) < end:
        await asyncio.sleep(WARMUP_PING_INTERVAL)
        try:
            rtt = await ping()
            pings += 1
            worst = max(worst, rtt)
            log.debug("Warm-up ping %.0fms", rtt)
        except Exception:
            log.warning("Warm-up ping failed, reconnecting", exc_info=True)
            await reconnect()
    log.info("Warm-up done: %d pings, worst %.0fms", pings, worst)


async def warmup_loop():
    while True:
        try:
            start, end = next_warmup_window(datetime.now(WARMUP_TZ))
            log.info("Next warm-up at %s", start.isoformat())
            # Sleep in short steps against the wall clock so host sleep or
            # clock drift can't make us overshoot the window.
            while (left := (start - datetime.now(WARMUP_TZ)).total_seconds()) > 0:
                await asyncio.sleep(min(left, 60))
            await warmup_window(end)
        except Exception:
            log.exception("Warm-up failed")
            await asyncio.sleep(60)


async def main():
    log.debug("Starting client...")
    await client.start()
    me = await client.get_me()
    log.info("Logged in as %s (id=%d)", me.first_name, me.id)
    topic_info = f", topics {TOPIC_IDS}" if TOPIC_IDS else ""
    log.info("Listening for polls in chat %d%s", CHAT_ID, topic_info)
    log.debug("Config: API_ID=%s, CHAT_ID=%s, TOPIC_IDS=%s, POLL_AUTHOR_IDS=%s", API_ID, CHAT_ID, TOPIC_IDS, POLL_AUTHOR_IDS)
    await client(GetStateRequest())
    asyncio.create_task(warmup_loop())

    # Not run_until_disconnected(): it fully disconnects on any disconnect,
    # including our deliberate warm-up reconnects.
    while True:
        try:
            await client.disconnected
        except Exception:
            log.exception("Connection lost")
        if not reconnect_lock.locked():
            break
        async with reconnect_lock:
            pass

    # Exit so Docker's restart policy brings us back with a clean client.
    log.warning("Disconnected, exiting")
    await client.disconnect()


client.loop.run_until_complete(main())
