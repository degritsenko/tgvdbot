# tgvdbot

Telegram video downloader for **YouTube** (videos, Shorts and archived streams up to 720p), **X**, **Instagram**, **Threads** and **public Facebook Reels**. No playlists or ongoing streams.

Choose one standalone Compose file: cloud or local.

Up to 3 downloads run in parallel (`MAX_PARALLEL_DOWNLOADS`). Extra requests wait in memory.
Each user can have one request at a time, including queueing and delivery.
YouTube uses Deno and one download slot at a time. yt-dlp caches extraction data
in `downloads/.cache/yt-dlp`, not the downloaded videos.

## Cloud API (50 MB)

Create `.env` next to `docker-compose.yaml`:

```dotenv
TELEGRAM_BOT_TOKEN=your_bot_token
```

Run `docker compose up -d`.

**Optional:** Set `ALLOWED_USER_IDS=123456789,987654321` to allow only listed users in private chats.
By default, anyone can request content accessible through the bot's cookies.

## Cookies

Export in Netscape format from a dedicated account. Never commit cookies or `.env`.

| Platform | File | Required for |
|---|---|---|
| Instagram | `cookies/instagram.txt` | Stories and login-gated posts |
| Threads | `cookies/threads.txt` | Login-gated posts |
| YouTube | `cookies/youtube.txt` | Sign-in prompts |

After successful YouTube downloads, the bot saves updated cookies in the private
`youtube-session` volume. Replacing the read-only export with different contents
resets the working session. Revoked sessions still require a fresh export.

## Local Bot API (2000 MB)

Create `.env` next to `docker-compose.local.yaml` using credentials from [my.telegram.org](https://my.telegram.org/apps):

```dotenv
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_API_ID=your_api_id
TELEGRAM_API_HASH=your_api_hash
```

Run `docker compose -f docker-compose.local.yaml up -d`.

Keep port 8081 private and mount downloads at `/app/downloads` in both containers.
The bot logs download size and free disk space every 15 minutes.
Check with `docker compose -f docker-compose.local.yaml logs tgvdbot | grep storage`.
To check API storage separately, run `docker compose -f docker-compose.local.yaml exec telegram-bot-api du -sh /var/lib/telegram-bot-api`.
