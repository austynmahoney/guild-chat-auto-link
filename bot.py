"""Discord bot: turns [Item Name] in bridged WoW guild chat into Wowhead item embeds.

Run:   DISCORD_TOKEN=... python bot.py
Wowhead search is the default; set ITEM_SEARCH_PROVIDER=blizzard to use Battle.net.
Test:  python bot.py --test "Chris: [Murloc Scale Belt]"   (no Discord needed)
"""

import asyncio
import html
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import aiohttp

# Wowhead site section: "forever", "classic", "tbc", ... or "" for retail.
WOWHEAD_VERSION = os.environ.get("WOWHEAD_VERSION", "forever").strip("/")
# Comma-separated channel IDs to watch. Empty = every channel the bot can see.


def _int_env(name: str, default: int = 0) -> int:
    """Read an integer setting, using the default when it is unset or invalid."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"Ignoring invalid {name}={raw!r}; using {default}", flush=True)
        return default


def _channel_ids() -> set[int]:
    result: set[int] = set()
    for value in os.environ.get("CHANNEL_IDS", "").replace(" ", "").split(","):
        if not value:
            continue
        try:
            channel_id = int(value)
        except ValueError:
            print(f"Ignoring invalid channel ID {value!r}", flush=True)
            continue
        if channel_id > 0:
            result.add(channel_id)
    return result


CHANNEL_IDS = _channel_ids()
# Where to post the embeds. Default is a reply in the same channel; set one of
# these when that is blocked (WoW guild-chat-linked channels reject bot posts).
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
OUTPUT_CHANNEL_ID = _int_env("OUTPUT_CHANNEL_ID")
MAX_ITEMS_PER_MESSAGE = max(_int_env("MAX_ITEMS_PER_MESSAGE", 5), 1)
CACHE_FILE = os.environ.get("CACHE_FILE", "item_cache.json")
MISS_TTL = 6 * 3600  # re-check unknown names after this long (new items get added)
METADATA_RETRY_TTL = 15 * 60
MAX_REQUEST_ATTEMPTS = 3

# Blizzard Battle.net API settings (used for item name -> ID lookup)
BLIZZARD_CLIENT_ID = os.environ.get("BLIZZARD_CLIENT_ID", "").strip()
BLIZZARD_CLIENT_SECRET = os.environ.get("BLIZZARD_CLIENT_SECRET", "").strip()
BLIZZARD_REGION = os.environ.get("BLIZZARD_REGION", "us").strip()
BLIZZARD_NAMESPACE = os.environ.get("BLIZZARD_NAMESPACE", "static-us").strip()
ITEM_SEARCH_PROVIDER = os.environ.get("ITEM_SEARCH_PROVIDER", "wowhead").strip().lower()
if ITEM_SEARCH_PROVIDER not in {"blizzard", "wowhead"}:
    sys.exit("Invalid ITEM_SEARCH_PROVIDER, must be 'blizzard' or 'wowhead'")

PREFIX = f"/{WOWHEAD_VERSION}" if WOWHEAD_VERSION else ""
SEARCH_URL = f"https://www.wowhead.com{PREFIX}/search/suggestions-template?q={{q}}"
TOOLTIP_URL = f"https://nether.wowhead.com{PREFIX}/tooltip/item/{{id}}"
ITEM_URL = f"https://www.wowhead.com{PREFIX}/item={{id}}"
ICON_URL = "https://wow.zamimg.com/images/wow/icons/large/{icon}.jpg"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; guild-chat-auto-link)"}
ITEM_TYPE = 3  # Wowhead's type id for items

BRACKET_RE = re.compile(r"\[([^\[\]\n]{3,80})\]")
QUALITY_COLORS = {
    0: 0x9D9D9D, 1: 0xFFFFFF, 2: 0x1EFF00, 3: 0x0070DD,
    4: 0xA335EE, 5: 0xFF8000, 6: 0xE6CC80, 7: 0x00CCFF,
}


def tooltip_to_text(tooltip_html: str, name: str) -> str:
    """Flatten Wowhead's tooltip HTML into Discord markdown."""
    t = re.sub(r"<!--.*?-->", "", tooltip_html, flags=re.S)
    for coin, suffix in (("gold", "g"), ("silver", "s"), ("copper", "c")):
        t = re.sub(rf'<span class="money{coin}">(\d+)</span>', rf"\1{suffix}", t)
    t = re.sub(r"</td>\s*<th[^>]*>", " · ", t)          # "Waist · Leather"
    t = re.sub(r"<br\s*/?>|</tr>|</?table[^>]*>|</?div[^>]*>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    lines = [html.unescape(line).strip(" ·\xa0") for line in t.split("\n")]
    lines = [line for line in lines if line]
    if lines and lines[0].lower() == name.lower():
        lines = lines[1:]
    for i, line in enumerate(lines):
        if re.fullmatch(r"Item Level\s+\d+", line, re.IGNORECASE):
            lines[i] = f"**{line}**"
            continue
        label = re.match(
            r"^(Use|Equip|Chance on hit|Socket Bonus|Set|Sell Price):\s*(.*)$",
            line,
            re.IGNORECASE,
        )
        if label:
            lines[i] = f"**{label.group(1)}:** {label.group(2)}"
    return "\n".join(lines)[:2000]


def _retry_delay(response: aiohttp.ClientResponse | None, attempt: int) -> float:
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(float(retry_after), 30.0)
            except ValueError:
                pass
    return min(0.5 * (2 ** (attempt - 1)), 8.0)


async def _request_json(
    session: aiohttp.ClientSession,
    semaphore: asyncio.Semaphore,
    url: str,
    *,
    headers: dict[str, str],
    params: dict | None = None,
):
    for attempt in range(1, MAX_REQUEST_ATTEMPTS + 1):
        try:
            async with semaphore:
                async with session.get(
                    url, headers=headers, params=params, timeout=aiohttp.ClientTimeout(total=15)
                ) as response:
                    if response.status == 200:
                        try:
                            return await response.json(content_type=None)
                        except (json.JSONDecodeError, aiohttp.ContentTypeError):
                            return None
                    if response.status not in (429, 500, 502, 503, 504) or attempt == MAX_REQUEST_ATTEMPTS:
                        return None
                    delay = _retry_delay(response, attempt)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt == MAX_REQUEST_ATTEMPTS:
                return None
            delay = _retry_delay(None, attempt)
        await asyncio.sleep(delay)
    return None


class ItemSearchProvider(Protocol):
    cache_namespace: str

    async def search(self, name: str) -> dict | None:
        """Return an exact match, a miss marker, or None when the lookup fails."""
        ...


class WowheadItemSearch:
    cache_namespace = "wowhead"

    def __init__(self, session: aiohttp.ClientSession, semaphore: asyncio.Semaphore):
        self.session = session
        self.sem = semaphore

    async def search(self, name: str) -> dict | None:
        url = SEARCH_URL.format(q=quote(name.strip()))
        data = await _request_json(self.session, self.sem, url, headers=HEADERS)
        if not isinstance(data, dict):
            return None

        key = name.strip().lower()
        results = data.get("results", [])
        if not isinstance(results, list):
            return None
        for result in results:
            if not isinstance(result, dict):
                continue
            item_name = result.get("name", "")
            item_id = result.get("id")
            if (
                result.get("type") == ITEM_TYPE
                and isinstance(item_name, str)
                and item_name.lower() == key
                and item_id
            ):
                return {"id": item_id, "name": item_name}
        return {"miss": True}


class BlizzardItemSearch:
    cache_namespace = "blizzard"

    def __init__(self, session: aiohttp.ClientSession, semaphore: asyncio.Semaphore):
        self.session = session
        self.sem = semaphore
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()

    async def _get_token(self) -> str | None:
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        async with self._token_lock:
            if self._token and time.time() < self._token_expires_at - 60:
                return self._token
            if not BLIZZARD_CLIENT_ID or not BLIZZARD_CLIENT_SECRET:
                print("Missing BLIZZARD_CLIENT_ID or BLIZZARD_CLIENT_SECRET", flush=True)
                return None

            headers = {
                "Authorization": aiohttp.encode_basic_auth(BLIZZARD_CLIENT_ID, BLIZZARD_CLIENT_SECRET)
            }
            for attempt in range(1, MAX_REQUEST_ATTEMPTS + 1):
                try:
                    async with self.sem:
                        async with self.session.post(
                            "https://oauth.battle.net/token",
                            data={"grant_type": "client_credentials"},
                            headers=headers,
                            timeout=aiohttp.ClientTimeout(total=15),
                        ) as response:
                            if response.status == 200:
                                try:
                                    data = await response.json()
                                except (json.JSONDecodeError, aiohttp.ContentTypeError, ValueError):
                                    return None
                                if not isinstance(data, dict):
                                    return None
                                access_token = data.get("access_token")
                                if not access_token:
                                    return None
                                try:
                                    expires_in = int(data.get("expires_in", 86400))
                                except (TypeError, ValueError):
                                    expires_in = 86400
                                self._token = access_token
                                self._token_expires_at = time.time() + max(expires_in, 60)
                                return self._token
                            if response.status not in (429, 500, 502, 503, 504) or attempt == MAX_REQUEST_ATTEMPTS:
                                print(f"Battle.net token error: HTTP {response.status}", flush=True)
                                return None
                            delay = _retry_delay(response, attempt)
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    if attempt == MAX_REQUEST_ATTEMPTS:
                        print("Battle.net token error: network timeout or connection failure", flush=True)
                        return None
                    delay = _retry_delay(None, attempt)
                await asyncio.sleep(delay)
            return None

    async def search(self, name: str) -> dict | None:
        token = await self._get_token()
        if not token:
            return None

        url = f"https://{BLIZZARD_REGION}.api.blizzard.com/data/wow/search/item"
        params = {
            "namespace": BLIZZARD_NAMESPACE,
            "locale": "en_US",
            "name.en_US": name.strip(),
            "_page": 1,
            "_pageSize": 100,
        }
        headers = {"Authorization": f"Bearer {token}"}
        for attempt in range(1, MAX_REQUEST_ATTEMPTS + 1):
            unauthorized = False
            try:
                async with self.sem:
                    async with self.session.get(
                        url, params=params, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
                    ) as response:
                        if response.status == 401:
                            unauthorized = True
                        elif response.status == 200:
                            try:
                                data = await response.json()
                            except (json.JSONDecodeError, aiohttp.ContentTypeError, ValueError):
                                return None
                            if not isinstance(data, dict):
                                return None
                            break
                        elif response.status not in (429, 500, 502, 503, 504) or attempt == MAX_REQUEST_ATTEMPTS:
                            print(f"Battle.net search error: HTTP {response.status}", flush=True)
                            return None
                        else:
                            delay = _retry_delay(response, attempt)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                if attempt == MAX_REQUEST_ATTEMPTS:
                    print("Battle.net search error: network timeout or connection failure", flush=True)
                    return None
                delay = _retry_delay(None, attempt)

            if unauthorized:
                if token == self._token:
                    self._token = None
                    self._token_expires_at = 0
                if attempt == 1:
                    token = await self._get_token()
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                        continue
                print("Battle.net search error: HTTP 401", flush=True)
                return None
            await asyncio.sleep(delay)
        else:
            return None

        key = name.strip().lower()
        results = data.get("results", [])
        if not isinstance(results, list):
            return None
        for result in results:
            if not isinstance(result, dict):
                continue
            item_data = result.get("data", {})
            if not isinstance(item_data, dict):
                continue
            item_names = item_data.get("name", {})
            item_name = item_names.get("en_US", "") if isinstance(item_names, dict) else ""
            item_id = item_data.get("id")
            if isinstance(item_name, str) and item_name.lower() == key and item_id:
                return {"id": item_id, "name": item_name}
        return {"miss": True}


class ItemResolver:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        semaphore: asyncio.Semaphore,
        item_search: ItemSearchProvider,
    ):
        self.session = session
        self.sem = semaphore
        self.item_search = item_search
        self.cache: dict[str, dict] = {}
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.cache = loaded
        except (OSError, ValueError):
            pass
        self.cache = {
            str(key).lower(): value
            for key, value in self.cache.items()
            if isinstance(key, str) and isinstance(value, dict)
        }

    def _save(self):
        try:
            cache_path = Path(CACHE_FILE)
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = cache_path.with_name(cache_path.name + ".tmp")
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(self.cache, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, cache_path)
        except (OSError, TypeError, ValueError) as e:
            print(f"Could not save item cache: {e}", flush=True)

    async def _get_json(self, url: str):
        return await _request_json(self.session, self.sem, url, headers=HEADERS)

    async def resolve(self, name: str) -> dict | None:
        """Exact (case-insensitive) item name -> {id, name, quality, icon, text}, or None."""
        key = f"{self.item_search.cache_namespace}:{name.strip().lower()}"
        hit = self.cache.get(key)
        if hit and hit.get("id"):
            missing_metadata = not hit.get("icon") or not hit.get("text")
            if not missing_metadata or time.time() - hit.get("at", 0) < METADATA_RETRY_TTL:
                return hit
        elif hit and time.time() - hit.get("at", 0) < MISS_TTL:
            return None

        match = await self.item_search.search(name)
        if match is None:
            return None  # lookup failed; don't cache so we retry next time
        if match.get("miss"):
            self.cache[key] = {"at": time.time()}
            self._save()
            return None

        item = {"id": match["id"], "name": match["name"], "quality": 1, "icon": None, "text": ""}
        tip = await self._get_json(TOOLTIP_URL.format(id=item["id"]))
        if tip:
            item["quality"] = tip.get("quality", item["quality"])
            item["icon"] = tip.get("icon") or item["icon"]
            item["text"] = tooltip_to_text(tip.get("tooltip", ""), item["name"])
        item["at"] = time.time()
        self.cache[key] = item
        self._save()
        return item

    async def resolve_message(self, text: str) -> list[dict]:
        names = list(dict.fromkeys(BRACKET_RE.findall(text)))[:MAX_ITEMS_PER_MESSAGE]
        found = await asyncio.gather(*(self.resolve(n) for n in names))
        seen, items = set(), []
        for item in found:
            if item and item["id"] not in seen:
                seen.add(item["id"])
                items.append(item)
        return items


def create_item_resolver(session: aiohttp.ClientSession) -> ItemResolver:
    semaphore = asyncio.Semaphore(3)
    if ITEM_SEARCH_PROVIDER == "blizzard":
        item_search = BlizzardItemSearch(session, semaphore)
    else:
        item_search = WowheadItemSearch(session, semaphore)
    return ItemResolver(session, semaphore, item_search)


def run_bot():
    import discord

    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    resolver: ItemResolver | None = None

    def make_embed(item: dict) -> "discord.Embed":
        embed = discord.Embed(
            title=item["name"],
            url=ITEM_URL.format(id=item["id"]),
            description=item["text"] or None,
            color=QUALITY_COLORS.get(item["quality"], 0xFFFFFF),
        )
        if item.get("icon"):
            embed.set_thumbnail(url=ICON_URL.format(icon=item["icon"]))
        return embed

    @client.event
    async def on_ready():
        nonlocal resolver
        if resolver is None:
            resolver = create_item_resolver(aiohttp.ClientSession())
        print(f"Logged in as {client.user}; using {ITEM_SEARCH_PROVIDER} item search; watching "
              f"{'channels ' + str(sorted(CHANNEL_IDS)) if CHANNEL_IDS else 'all channels'}", flush=True)

    @client.event
    async def on_message(message: "discord.Message"):
        # The guild-chat bridge posts as a bot/webhook, so only skip ourselves.
        if message.author.id == client.user.id or resolver is None:
            return
        if CHANNEL_IDS and message.channel.id not in CHANNEL_IDS:
            return
        text = "\n".join([message.content or ""] + [e.description or "" for e in message.embeds])
        if "[" not in text:
            return
        try:
            items = await resolver.resolve_message(text)
            if not items:
                return
            embeds = [make_embed(i) for i in items]
            # Discord blocks bots from posting in WoW guild-chat-linked channels
            # (error 20062), so a webhook or a separate channel can be used instead.
            if WEBHOOK_URL:
                hook = discord.Webhook.from_url(WEBHOOK_URL, session=resolver.session)
                await hook.send(embeds=embeds, username="Wowhead")
            elif OUTPUT_CHANNEL_ID:
                out = client.get_channel(OUTPUT_CHANNEL_ID) or await client.fetch_channel(OUTPUT_CHANNEL_ID)
                await out.send(content=message.jump_url, embeds=embeds)
            else:
                await message.reply(embeds=embeds, mention_author=False)
        except Exception as e:  # never let one bad message kill the bot
            print(f"error handling message {message.id}: {e!r}", flush=True)

    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        sys.exit("Set DISCORD_TOKEN (see README.md)")
    client.run(token)


async def run_test(text: str):
    async with aiohttp.ClientSession() as session:
        items = await create_item_resolver(session).resolve_message(text)
        if not items:
            print("(no items matched - bot would stay silent)")
        for i in items:
            print(f"== {i['name']}  (quality {i['quality']})\n   {ITEM_URL.format(id=i['id'])}\n   "
                  f"{ICON_URL.format(icon=i['icon'])}\n{i['text']}\n")


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--test":
        asyncio.run(run_test(" ".join(sys.argv[2:])))
    else:
        run_bot()
