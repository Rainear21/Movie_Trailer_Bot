# Discord Movie Trailer Bot

Posts new movie trailers to Discord servers as soon as they appear on official
studio YouTube channels and TMDB. Server admins set it up on a **web dashboard**:
they log in with Discord, pick a server, and choose the channel, a role to ping,
the studios to watch and the filters. Each server has its own settings.

The bot and the dashboard run together in one process (`python bot.py`).

```
bot.py        Discord bot, trailer checks, slash commands; starts the web server
web.py        Dashboard: Discord login, server list, settings pages
db.py         SQLite storage (settings, trailers seen, posts, logins)
sources.py    YouTube RSS + TMDB fetching
config.json   Check interval, limits, and the default settings for new servers
templates/    Dashboard HTML      static/   Dashboard CSS
```

## 1. Create the Discord application

1. Go to https://discord.com/developers/applications → **New Application**.
2. **Bot** tab → **Reset Token** → copy it (`DISCORD_TOKEN`).
3. **OAuth2** tab → copy the **Client ID** and **Reset Secret** (`DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`).
4. Still on **OAuth2** → **Redirects** → add `<PUBLIC_URL>/callback`, for example
   `http://localhost:8080/callback` for testing and `https://your-app.example.com/callback` once deployed.
   You can add both.
5. (Recommended) Get a free TMDB key at https://www.themoviedb.org/settings/api (`TMDB_API_KEY`).

## 2. Run it on your own computer (to try it out)

Copy `.env.example` to `.env`, fill it in, then:

- **Windows:** double-click `run.bat`
- **Linux / macOS:** `./run.sh`

Open http://localhost:8080, click **Add to Discord**, then **Open dashboard**.

## 3. Deploy it

You need a host that keeps a process running all the time and has **persistent
storage** for `/data`, where the database lives. Set the variables from `.env.example`
as environment variables on the host, and set `PUBLIC_URL` to the host's https address.

### Option A: Any Linux server with Docker (VPS, home server, Raspberry Pi)

`docker-compose.yml` runs the image that GitHub publishes from this repo, so the server
only needs two files: `docker-compose.yml` and your `.env`.

```bash
mkdir movie-trailer-bot && cd movie-trailer-bot
curl -O https://raw.githubusercontent.com/Rainear21/Movie_Trailer_Bot/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/Rainear21/Movie_Trailer_Bot/main/.env.example
nano .env               # fill in the Discord settings and PUBLIC_URL
docker compose up -d
docker compose logs -f
```

**To update:** run `docker compose pull && docker compose up -d`, or let
[HomeBot](#updating-with-homebot) do it. Settings are kept in the `trailerbot-data` volume.

The dashboard is served on port **8080**. Open that port on the server's firewall and
set `PUBLIC_URL` to the address people will use (for example `http://your-server-ip:8080`),
then add `<PUBLIC_URL>/callback` under OAuth2 → Redirects in the Discord Developer Portal.

#### Switching from the old build-from-GitHub setup

In the compose file on the server, delete the `build:` block (with its `context:` line), the
`pull_policy:` line and the old `image:` line, and put this in their place:

```yaml
    image: ghcr.io/rainear21/movie-trailer-bot:latest
```

Leave the rest as it is, and keep the file in the same folder: Docker names the data volume
after the folder. Then run `docker compose pull && docker compose up -d`.

#### Updating with HomeBot

1. HomeBot has to see the bot's compose file at its real path. If the bot's folder is not inside
   HomeBot's `STACK_DIR`, add a line such as `- /Movie_Discord_Bot:/Movie_Discord_Bot:ro` to the
   volumes in HomeBot's own compose file and run `docker compose up -d` there. This isn't needed
   for a server that HomeBot reaches over SSH.
2. In HomeBot, press **Find Containers** and add `trailerbot`.
3. Set its health URL to `http://<server's LAN address>:8080/ping`, so a bad update is rolled back.

If HomeBot can't read the image, it is still private. Make it public under the package's
settings on GitHub, or add a ghcr.io login in HomeBot (Settings, Private registries).

### Option B: Railway / Render / Fly.io

1. Push this folder to a GitHub repo. `.env` is git-ignored, so the secrets stay out.
2. Create a new service from the repo. These hosts detect the `Dockerfile` automatically.
3. Add the environment variables. `PORT` is usually provided by the host.
4. **Attach a volume mounted at `/data`.** Without it, settings reset on every deploy.
5. Copy the service's public URL into `PUBLIC_URL`, and add `<that URL>/callback`
   to the Discord redirects.

The service needs to stay running all the time, so avoid free tiers that sleep when idle.
The health check endpoint is `/healthz` (`/ping` works too).

## Slash commands

| Command | Who | What it does |
|---|---|---|
| `/trailer <movie>` | Everyone | Find any movie's official trailer (suggests titles as you type; needs TMDB) |
| `/trailers dashboard` | Everyone | Link to this server's dashboard page |
| `/trailers setchannel [channel]` | Manage Server | Quick setup without the dashboard |
| `/trailers stop` | Manage Server | Pause posting |
| `/trailers check` | Manage Server | Check for new trailers now (once every 5 minutes per server) |
| `/trailers help` | Everyone | List what the bot can do, and its version |
| `/trailers latest [count]` | Everyone | Recently posted trailers |
| `/trailers upcoming` | Everyone | Movies coming out in theaters this week (needs TMDB) |
| `/trailers top` | Everyone | This month's most hyped trailers in this server |
| `/watch <movie>` | Everyone | Where to stream, rent or buy a movie in the server's country (needs TMDB) |
| `/follow <name>` | Everyone | Get pinged when a trailer for a movie, franchise or studio is posted (e.g. `Dune`, `Star Wars`, `A24`) |
| `/unfollow <name>` | Everyone | Stop following something |
| `/following` | Everyone | See what you follow |

The first time the bot starts, slash commands can take a few minutes to show up in Discord.

## Movies only

Studio channels like Netflix also post TV series trailers. With **Movies only** turned on
in the dashboard (the default), the bot looks up each new YouTube trailer on TMDB and skips
it if it's a series. Without a TMDB key, it only catches titles that mention a season or series.

## Genres

Each server can pick genres to **only** post (e.g. Horror and Sci-Fi) and genres to
**never** post (e.g. Animation). Genres come from TMDB. When a server picks genres to
only post, trailers the bot can't match to a movie are skipped.

## Weekly releases

Servers can turn on a weekly post listing the movies opening in theaters over the next
7 days, with trailer links. They pick the day, time and time zone on the dashboard,
and the server's genre filters apply. Each server also picks its country, which decides whose
theatrical release dates are used; new servers start with `tmdb.region` from `config.json`.

## Follows

Members type `/follow Dune` (or a franchise or studio name). When a trailer whose title or
studio matches is posted in that server, they're mentioned under the post. Whole-word
matching is used, so `dune` matches "Dune: Part Three" but not "Dunes". Each person can
follow up to 25 things per server.

The **🔔 Follow** button under each trailer follows that one movie; pressing it again unfollows.
It matches by TMDB id, so differently written titles still count. It shows up in `/following` and
counts towards the 25.

## Release day reminders

On the day a followed movie comes out in the server's country, its followers are pinged in the
trailer channel at 10 AM server time (needs TMDB). This covers movies followed with the button and
typed follows that match the movie's title or studio. The wide theatrical date is used when there
is one, then limited, then digital. A button follow is removed after its reminder; typed follows
stay. Admins can turn reminders off on the dashboard.

## Hype votes

Members press **🔥 Hype** under a trailer to vote, and again to take the vote back. The button shows
the count. `/trailers top` shows this month's top 5, and last month's top 5 is posted at the start
of each month unless an admin turns that off. Votes are kept for 120 days.

## Where to watch

`/watch <movie>` lists the services that stream, rent or sell a movie in the server's country. The
data comes from JustWatch through TMDB, which requires the credit shown under each answer.

## Keyword filters

The "only post" and "never post" words match from the start of a word, ignoring case. So
`review` blocks "Review" and "Reviews" but not "Preview", and `trailer` also matches "Trailers".

## Owner page and uptime alerts

Log in to the dashboard as the bot's owner and an **Owner** link appears. It shows server
and member counts, posts, follows, the last trailer check, servers with posting problems,
top sources, studio feeds that failed on the last check, and every server the bot is in. You can also run a check from there. The
app owner (or team members) in the Developer Portal has access automatically; add more
people with `OWNER_IDS` in `.env`.

`/healthz` returns HTTP 503 when the bot is disconnected from Discord or trailer checks
have stopped working. To get an email when that happens, create a free HTTP monitor on
[UptimeRobot](https://uptimerobot.com) (or similar) pointing at `https://<your domain>/healthz`.

With `RESTART_WHEN_STUCK=1` (already set in `docker-compose.yml`), the bot exits when it has
been unhealthy for 15 minutes, and Docker's restart policy starts it again. Leave it off when
you run the bot by hand with `run.bat` or `run.sh`, since nothing would restart it.

## Backups

Once a day the bot saves a copy of its database to `/data/backups` and keeps the last 7.
These protect against a damaged database or a bad update. They live on the same volume as
the database, so copy that folder somewhere else now and then if you want protection against
losing the whole server. To restore, stop the bot and copy a backup over `/data/trailerbot.db`.

## Privacy and terms pages

The dashboard serves `/privacy` and `/terms`, linked in its footer. Discord asks for both
links when you verify a bot (needed past 75 servers). Read them and adjust the wording in
`templates/privacy.html` and `templates/terms.html` to fit you. Set `CONTACT` in `.env` to show
how people can reach you. When the bot is removed from a server, that server's settings,
follows, votes and post history are deleted.

## How it avoids spam

- When a studio channel is watched for the first time, the videos already on it
  are recorded but never posted.
- A server only gets trailers found **after** it picked its channel.
- Each trailer is posted at most once per server, even if YouTube and TMDB both list it.
- Trailers older than `max_age_days` (in `config.json`) are ignored.
- Only one trailer per movie is posted per server within `movie_cooldown_days` (7 by default,
  in `config.json`). This covers the same trailer uploaded to several channels, and a movie
  getting a teaser, trailer and international trailer at once: the bot posts the best one
  (a full official trailer over a teaser, newest first). If only a teaser was posted, the full
  trailer is still posted when it comes out. Movies are matched by their TMDB id
  when TMDB is set up, otherwise by the movie name in the video title. Set it to `0` to turn this off.

## Versions and updates

The bot's version is in `version.py`. It is shown on `/ping`, at the bottom of every dashboard
page and in `/trailers help`, so after an update you can check that the new version is running.
Raise it with every change: the last number for fixes, the middle one for new features.

Every push to `main` that passes the tests publishes `ghcr.io/rainear21/movie-trailer-bot:latest`
for Intel/AMD and ARM, plus a numbered tag such as `1.1.0.42` to pin. The fourth number is the
build number. It goes up by itself, so every build counts as a new version.

`requirements.txt` pins exact versions, so a build can't pick up an untested release.
GitHub runs the tests on every pull request and push to `main`, and Dependabot opens a pull
request once a month with newer versions.

## Running the tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

## Security notes

- Only people with **Manage Server** can change a server's settings. This is checked
  live against Discord on every page load and save, so removing someone's permission
  takes effect right away.
- Logins are stored server-side and last 7 days. Forms are protected against CSRF.
- Keep `.env` and `DISCORD_CLIENT_SECRET` private. If they leak, reset them in the Developer Portal.
