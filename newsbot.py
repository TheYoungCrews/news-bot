#!/usr/bin/env python3
"""Lotus news bot: reads crypto news feeds, asks an LLM which stories matter, posts those to Slack.

One posting run, start to finish (see posting_run):
  1. fetch every enabled feed in feeds.json and keep items not seen before
  2. send them to the LLM in batches, with scope.md (the editorial rules), the last
     10 posted titles and the team's recent thumbs up/down as context
  3. apply the checks the model can't be trusted with: commentary/regulatory-chatter
     downgrade, same-story dedup, a daily post budget, a per-run cap
  4. post what's left as a headline + link card, remember everything in state/seen.json

Each run also reads reactions on the bot's recent posts. Those verdicts go back into
step 2 on every later run, which is how the filter learns from the team without a
code change. state/seen.json persists between runs on the bot-state branch (see
.github/workflows/newsbot.yml, which encrypts it).

Standard library only, so the GitHub Actions job needs no installs.

Environment:
  SLACK_BOT_TOKEN     xoxb- bot token (chat:write, reactions:read). With SLACK_CHANNEL_ID the bot
                      posts as itself and reads team reactions on its posts
  SLACK_CHANNEL_ID    channel to post in, e.g. C0123ABCD (the bot must be invited)
  SLACK_WEBHOOK_URL   fallback: incoming webhook, posts only, cannot read reactions
  SCOPE_PRIVATE       extra editorial context appended to scope.md at runtime, for things
                      that shouldn't sit in a public repo (company plans, partner names)
  LLM_API_KEY         API key for an OpenAI-compatible chat endpoint (Gemini by default)
  LLM_BASE_URL        default https://generativelanguage.googleapis.com/v1beta/openai/
                      Claude: https://api.anthropic.com/v1   xAI: https://api.x.ai/v1
  LLM_MODEL           comma-separated, tried in order. default gemini-flash-latest,gemini-2.5-flash
  LLM_API_STYLE       openai or anthropic. Detected from LLM_BASE_URL, override only if needed
  LLM_MAX_TOKENS      reply budget, default 2500 (thinking models need room before the JSON)
  CONTACT_EMAIL       optional, added to the User-Agent (SEC asks bots to identify themselves)
  MAX_POSTS_PER_RUN   default 2
  MAX_POSTS_PER_DAY   default 8 (rolling 24h), MAX_POSTS_PER_WEEKEND_DAY default 3
  MAX_PRIORITY        highest priority number allowed through, default 2 (3 = marginal, never posts)
  DOWNGRADE_COMMENTARY "false" to stop downgrading "X says"/"proposes"/"weighs a plan"
                      headlines to priority 3, default true
  DUPE_THRESHOLD      title-overlap cut for same-story detection, default 0.42
  MAX_AGE_HOURS       ignore items older than this, default 36
  ALERT_USER          Slack member ID to tag when something breaks, e.g. U01234567
  START_POSTING_AT    ISO date/time (ET) before which the bot reads feeds but posts nothing
  PAUSED              "true" to stop the bot posting at all (kill switch, no code change)
  UNFURL              "true" to let Slack unfurl links itself, default false (we build the card)
  PREVIEW             card (default) or plain, to post the bare headline + link line
  IMAGE_STYLE         large (default) or thumb
  CARD_COLOR          left bar colour, default #2FFAE2
  WEEKLY_REVIEW       "1" to run the Monday recap instead of the normal posting run
                      (same as --weekly-review); read-only, posts no stories
"""
import argparse, hashlib, html, json, os, re, sys, time, traceback, urllib.error, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit, urlunsplit

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(ROOT, "state", "seen.json")
EASTERN = timezone(timedelta(hours=-4))     # the team's clock, for the weekend rule
SEEN_TTL = 14 * 86400
POSTED_TTL = 7 * 86400
FEEDBACK_WINDOW = 3 * 86400   # keep checking a post for reactions this long
FEEDBACK_TTL = 90 * 86400     # remember the team's verdicts this long
UP = {"+1", "thumbsup", "white_check_mark", "heavy_check_mark", "fire", "100", "eyes", "firecracker"}
DOWN = {"-1", "thumbsdown", "x", "no_entry", "no_entry_sign", "wastebasket"}
LLM_ALERT_AFTER = 3        # consecutive failed runs before a Slack warning
FEED_ALERT_AFTER = 24      # consecutive failed runs (about 6h at one run per 15 min) before a Slack warning
ALERT_COOLDOWN = 12 * 3600 # don't repeat the same warning more often than this
BATCH = 40

def log(*a): print(*a, file=sys.stderr, flush=True)
def env(k, d=None): return os.environ.get(k) or d
def env_flag(k, d=""): return env(k, d).lower() in ("1", "true", "yes")
def now(): return time.time()

# ---------- fetching and parsing ----------

def user_agent():
    ua = "LotusNewsBot/1.0"
    if env("CONTACT_EMAIL"): ua += f" ({env('CONTACT_EMAIL')})"
    return ua

def http(url, data=None, headers=None, timeout=30):
    h = {"User-Agent": user_agent(), "Accept": "*/*"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()

def local(tag): return tag.rsplit("}", 1)[-1] if "}" in tag else tag

def child_text(el, *names):
    for c in el:
        if local(c.tag) in names and (c.text or "").strip():
            return c.text.strip()
    return ""

def strip_html(s, limit=400):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = html.unescape(re.sub(r"\s+", " ", s)).strip()
    return s[:limit]

def parse_date(s):
    if not s: return None
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None: d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()

def canonical(url):
    p = urlsplit(url.strip())
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), "", ""))

def parse_feed(raw, feed):
    root = ET.fromstring(raw)
    nodes = [e for e in root.iter() if local(e.tag) in ("item", "entry")]
    items = []
    for n in nodes:
        title = strip_html(child_text(n, "title"), 300)
        link = ""
        for c in n:
            if local(c.tag) == "link":
                link = (c.text or "").strip() or c.attrib.get("href", "")
                if c.attrib.get("rel", "alternate") == "alternate" and link: break
        link = link or child_text(n, "guid", "id")
        if not title or not link.startswith("http"): continue
        ts = parse_date(child_text(n, "pubDate", "published", "updated", "date"))
        cats = [(c.text or c.attrib.get("term", "")).strip() for c in n if local(c.tag) == "category"]
        summary = strip_html(child_text(n, "description", "summary", "content", "encoded"))
        image = ""
        for c in n:
            u = c.attrib.get("url", "")
            if local(c.tag) in ("thumbnail", "content", "enclosure") and u.startswith("http"):
                is_img = (c.attrib.get("medium") == "image"
                          or c.attrib.get("type", "").startswith("image")
                          or re.search(r"\.(jpe?g|png|webp)", u, re.I))
                if is_img:
                    image = u
                    break
        items.append({
            "id": hashlib.sha1(canonical(link).encode()).hexdigest()[:16],
            "source": feed["name"], "kind": feed.get("kind", "news"),
            "title": title, "url": link, "ts": ts,
            "categories": [c for c in cats if c][:6], "summary": summary, "image": image,
        })
    return items

def load_feeds():
    with open(os.path.join(ROOT, "feeds.json")) as f:
        return [x for x in json.load(f)["feeds"] if x.get("enabled", True)]

def load_scope():
    """scope.md, plus SCOPE_PRIVATE when set. scope.md is public, so anything about the
    company that shouldn't be (roadmap, partner names) lives in that secret instead."""
    with open(os.path.join(ROOT, "scope.md")) as f:
        scope = f.read().rstrip()
    private = (env("SCOPE_PRIVATE") or "").strip()
    return scope + "\n\n" + private if private else scope

# ---------- state ----------

def new_state():
    return {"seen": {}, "posted": [], "llm_failures": 0, "feed_failures": {}, "alerts": {}}

def load_state():
    try:
        with open(STATE_PATH) as f: return json.load(f)
    except FileNotFoundError:
        return None

def save_state(st):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    t = now()
    st["seen"] = {k: v for k, v in st["seen"].items() if t - v < SEEN_TTL}
    st["posted"] = [p for p in st["posted"] if t - p["at"] < POSTED_TTL]
    with open(STATE_PATH, "w") as f: json.dump(st, f, indent=1, sort_keys=True)

# ---------- LLM filter ----------

PROMPT = """Filter crypto news for a company Slack channel per this scope.

<scope>
{scope}
</scope>

Already posted (don't repost, even reworded or from another outlet):
<already_posted>
{posted}
</already_posted>

Candidates, one JSON object per line:
<candidates>
{candidates}
</candidates>

Rules:
- Decide every candidate.
- Same story in several candidates: post one only -- the fullest outlet piece, or the primary source (regulator/protocol) if none covered it yet.
- priority 1 = major, 2 = clearly relevant, 3 = marginal. Only 1-2 post; channel fits ~5-8/day, so be strict.
- Skip anything continuing an <already_posted> thread unless it adds a material new fact.
- JSON only, no prose:
{{"decisions": [{{"id": "c1", "title_starts": "first four words", "post": true, "priority": 1, "duplicate": false, "reason": "under 12 words"}}]}}
"""

PROMPT_TOKEN_BUDGET = 5500   # len(prompt)//4 estimate; Groq's tightest model caps at 7000 TPM

def llm_config():
    """Which provider, key and models to use. Any OpenAI-compatible endpoint works
    (Groq, Gemini, xAI, OpenRouter), plus Anthropic's native Messages API."""
    base = env("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/").rstrip("/")
    return {
        "base": base,
        "key": env("LLM_API_KEY"),
        "models": [m.strip() for m in env("LLM_MODEL", "gemini-flash-latest,gemini-2.5-flash").split(",") if m.strip()],
        "style": env("LLM_API_STYLE", "anthropic" if "api.anthropic.com" in base else "openai"),
        "max_tokens": int(env("LLM_MAX_TOKENS", "2500")),   # also counts against Groq's tokens-per-minute limit
    }

def llm_request(cfg, model, prompt, timeout):
    """Send one prompt to one model. Returns (reply text, raw response); HTTP errors raise."""
    if cfg["style"] == "anthropic":
        url = cfg["base"] + "/messages"
        headers = {"Content-Type": "application/json", "x-api-key": cfg["key"],
                   "anthropic-version": "2023-06-01"}
        pick = lambda r: r["content"][0]["text"]
    else:
        url = cfg["base"] + "/chat/completions"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {cfg['key']}"}
        def pick(r):
            m = r["choices"][0].get("message", {})
            return m.get("content") or m.get("reasoning") or ""
    payload = {"model": model, "max_tokens": cfg["max_tokens"], "temperature": 0,
               "messages": [{"role": "user", "content": prompt}]}
    if cfg["style"] != "anthropic" and ("gpt-oss" in model or "reasoning" in model):
        payload["reasoning_effort"] = "low"   # these models think in tokens we pay for
    resp = json.loads(http(url, data=json.dumps(payload).encode(), headers=headers, timeout=timeout))
    return (pick(resp) or "").strip(), resp

def llm_decide(cands, scope, bad, good, posted_titles):
    """Ask the model to judge every candidate. Returns {candidate id: decision dict}.

    Candidates go in batches of LLM_BATCH. Each model in LLM_MODEL is tried in order,
    with backoff on rate limits; a candidate the model skips is asked about once more."""
    cfg = llm_config()
    if not cfg["key"]: raise RuntimeError("LLM_API_KEY is not set")
    batch = int(env("LLM_BATCH", "12"))
    bad, good, posted_titles = list(bad), list(good), list(posted_titles)   # local, trimmable copies
    warned = False

    def ask(chunk):
        nonlocal warned
        lines = "\n".join(json.dumps({"id": c["cid"], "source": c["source"],
                                      "title": c["title"], "categories": c["categories"],
                                      "summary": c["summary"][:200]}, ensure_ascii=False) for c in chunk)
        while True:
            prompt = PROMPT.format(scope=scope + feedback_text(bad, good),
                                    posted="\n".join(posted_titles) or "(none)", candidates=lines)
            est_tokens = len(prompt) // 4
            if est_tokens <= PROMPT_TOKEN_BUDGET or not (bad or good or len(posted_titles) > 1):
                break
            if not warned:
                log(f"prompt ~{est_tokens} tokens, over the {PROMPT_TOKEN_BUDGET} budget -- "
                    f"dropping oldest feedback/posted-title context")
                warned = True
            if bad: bad.pop()
            elif good: good.pop()
            elif len(posted_titles) > 1: posted_titles.pop(0)
        text, last_err = None, None
        for model in cfg["models"]:
            for attempt in range(3):
                try:
                    text, resp = llm_request(cfg, model, prompt, timeout=120)
                    if not text:   # 200 with no usable content: show what came back
                        last_err = f"{model}: empty reply {json.dumps(resp)[:300]}"
                        text = None
                    break
                except urllib.error.HTTPError as e:
                    last_err = f"{model}: HTTP {e.code} {e.read()[:200]!r}"
                    if e.code in (429, 500, 502, 503, 504): time.sleep(15 * (attempt + 1)); continue
                    break
                except Exception as e:
                    last_err = f"{model}: {e}"; time.sleep(3)
            if text: break
            log("model failed:", last_err)
        if not text:
            raise RuntimeError(f"{last_err or 'LLM returned nothing'}{available_models(cfg)}")
        parsed = extract_json(text)
        if parsed is None:
            raise RuntimeError(f"no JSON in the reply (model may have run out of tokens thinking): ...{text[-300:]}")
        out = {}
        for d in parsed.get("decisions", []):
            cid = str(d.get("id"))
            c = next((x for x in chunk if x["cid"] == cid), None)
            if not c: continue
            echo = (d.get("title_starts") or "").strip().lower()[:18]
            if echo and echo not in c["title"].lower():   # model mixed up which item it was judging
                log(f"dropping mismatched decision for {cid}: {echo!r} is not in {c['title'][:50]!r}")
                continue
            out[cid] = d
        return out

    decisions = {}
    for i in range(0, len(cands), batch):
        if i: time.sleep(float(env("LLM_PACE_SECONDS", "5")))   # stay under the free tier's per-minute budget
        chunk = cands[i:i + batch]
        got = ask(chunk)
        missing = [c for c in chunk if c["cid"] not in got]
        if missing:                      # models sometimes answer for only part of a batch
            log(f"retrying {len(missing)} candidates the model skipped")
            time.sleep(float(env("LLM_PACE_SECONDS", "5")))
            got.update(ask(missing))
            still = [c["cid"] for c in chunk if c["cid"] not in got]
            if still: log(f"no decision after retry, leaving unposted: {', '.join(still)}")
        decisions.update(got)
    return decisions

STOP = {"the","and","for","with","from","that","this","says","after","into","over","amid",
        "what","will","plans","could","more","than","its","their","about","ahead","without"}

def title_words(t):
    return {w for w in re.findall(r"[a-z0-9]{4,}", (t or "").lower()) if w not in STOP}

def title_overlap(a, b):
    """Rough same-story test: shared significant words over the shorter title."""
    wa, wb = title_words(a), title_words(b)
    if not wa or not wb: return 0.0
    return len(wa & wb) / min(len(wa), len(wb))

# Attribution ("X says", "analysts say") and regulatory chatter ("proposes", "weighs a
# plan", "presses EU") -- the two patterns the team keeps thumbing down. scope.md has
# asked the model to skip these twice already (2026-09-26, 2026-09-27) and they kept
# posting anyway, so this is a code-level backstop, not just another wording pass.
# Deliberately excludes "claims" (ambiguous: "exploit recovery claims" is a noun, not
# the verb) and "push/pushes" (an up-voted real story used it: "European central banks
# push to expand...").
COMMENTARY_RX = re.compile(
    r"\b(says?|said|tells?|told|warns?|argues?|believes?|predicts?|sees|thinks?|"
    r"suggests?|analysts?\s+say)\b", re.I)
REGULATORY_CHATTER_RX = re.compile(
    r"\b(propos(es|al)|weighs?|considers?|urges?|presses?|plans?\s+to|"
    r"could\s+(be|see|face)|may\s+(be|see|face))\b", re.I)

def looks_like_commentary_or_chatter(title):
    """True for a headline built on attribution/opinion or non-final regulatory
    language, rather than a reported fact. Backtested against 48 real feedback rows:
    catches 9/9 of the matching down-voted posts, 1 false positive (a single +1 that
    used "says" for what the team otherwise liked) and zero other up-voted posts."""
    t = title or ""
    return bool(COMMENTARY_RX.search(t) or REGULATORY_CHATTER_RX.search(t))

def stem(w):
    """Crude singular form -- just enough to match 'Stablecoins' against 'stablecoin'."""
    w = w.lower()
    return w[:-1] if w.endswith("s") and len(w) > 4 else w

def capitalized_entities(t):
    """Stems of capitalized words in a title -- candidate proper nouns (Fed, Stablecoins)."""
    return {stem(w) for w in re.findall(r"\b[A-Z][a-zA-Z]+\b", t or "")}

def shared_capitalized_entities(a, b):
    """Capitalized-word stems from either title that appear, in any case, in both."""
    wa = {stem(w) for w in re.findall(r"[a-zA-Z0-9]+", a or "")}
    wb = {stem(w) for w in re.findall(r"[a-zA-Z0-9]+", b or "")}
    return (capitalized_entities(a) | capitalized_entities(b)) & wa & wb

def same_calendar_day(ts_a, ts_b):
    to_day = lambda ts: datetime.fromtimestamp(ts, timezone.utc).astimezone(EASTERN).date()
    return to_day(ts_a) == to_day(ts_b)

def is_duplicate(a_title, a_ts, b_title, b_ts, threshold):
    """Same-story test: either enough shared significant words, or published the same
    day while sharing 2+ capitalized entities. The second check catches phrasing that
    word-overlap alone misses -- sentence case vs title case, singular vs plural -- like
    the 9/25 Fed/stablecoin duplicate that scored only 0.29 against a 0.42 threshold."""
    if title_overlap(a_title, b_title) >= threshold:
        return True
    return same_calendar_day(a_ts, b_ts) and len(shared_capitalized_entities(a_title, b_title)) >= 2

def extract_json_object(text, predicate=lambda o: True):
    """Pull the first balanced {...} satisfying predicate out of a reply that may be
    wrapped in prose or fences."""
    for start in [m.start() for m in re.finditer(r"\{", text or "")]:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if esc: esc = False
                elif c == "\\": esc = True
                elif c == '"': in_str = False
                continue
            if c == '"': in_str = True
            elif c == "{": depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                    except Exception:
                        break
                    if isinstance(obj, dict) and predicate(obj): return obj
                    break
    return None

def extract_json(text):
    """Pull the decisions object out of a reply that may be wrapped in prose or fences."""
    return extract_json_object(text, lambda o: "decisions" in o)

def available_models(cfg):
    """On failure, ask the provider which models this key can use, to put in the log."""
    if cfg["style"] == "anthropic": return ""
    try:
        raw = http(cfg["base"] + "/models", timeout=30, headers={"Authorization": f"Bearer {cfg['key']}"})
        ids = [m.get("id") for m in json.loads(raw).get("data", []) if m.get("id")]
        return "  | models this key can use: " + ", ".join(sorted(ids)[:60])
    except Exception as e:
        return f"  | could not list models: {e}"

def stub_decide(cands, scope, bad, good, posted_titles):
    """Keyword stand-in for plumbing tests only. Not the real filter."""
    rx = re.compile(r"lend|credit|vault|stablecoin|tokeniz|sec |exemption|acquir|shut|wind.?down|exploit|hack|raise", re.I)
    return {c["cid"]: {"post": bool(rx.search(c["title"])), "priority": 2, "duplicate": False, "reason": "stub"} for c in cands}

def categorize_titles(titles):
    """Bucket the week's post titles into 5-7 named categories for the weekly review.

    Titles only, no scope.md -- this has to stay far under Groq's 8,000 TPM limit even
    on a week with dozens of posts. Returns {category: [index,...]} or None on any
    failure, so the review posts without categories rather than not posting at all.
    """
    cfg = llm_config()
    if not cfg["key"]: return None
    numbered = "\n".join(f"{i}: {title}" for i, title in enumerate(titles))
    prompt = ("Group these news headlines into 5 to 7 named categories.\n\n"
              f"{numbered}\n\n"
              'JSON only, no prose: {"Category Name": [0, 2, 5], "Another Category": [1, 3]}')
    for model in cfg["models"]:
        try:
            text, _ = llm_request(cfg, model, prompt, timeout=60)
            cats = extract_json_object(text, lambda o: len(o) > 0)
            if cats: return cats
        except Exception as e:
            log(f"categorization via {model} failed, trying next: {e}")
    log("categorization failed on every model, posting the weekly review without categories")
    return None

# ---------- Slack ----------

def slack_escape(s): return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def preview_card(c):
    """Build the link preview ourselves from the feed's own title, summary and image.

    Slack's own unfurling depends on the publisher answering Slackbot; The Defiant
    (Cloudflare) returns 403, so its links would never get a card. The feed already
    carries everything a card needs, so we build it and keep unfurling off.
    """
    if env("PREVIEW", "card").lower() == "plain": return None
    card = {"color": env("CARD_COLOR", "#2FFAE2"),
            "title": c["title"], "title_link": c["url"],
            "footer": c["source"], "fallback": f"{c['title']} - {c['source']}"}
    if c.get("summary"): card["text"] = c["summary"][:280]
    if c.get("image"):
        card["thumb_url" if env("IMAGE_STYLE", "large").lower() == "thumb" else "image_url"] = c["image"]
    return card

def should_alert(state, key, t):
    """True the first time a problem shows up, then at most once every ALERT_COOLDOWN.

    Without this a broken key alerts once and then goes quiet forever, which looks
    exactly like a bot that is working.
    """
    last = state.setdefault("alerts", {}).get(key, 0)
    if t - last < ALERT_COOLDOWN: return False
    state["alerts"][key] = t
    return True

def alert(msg):
    """Post a human-readable problem report, tagging whoever owns the bot."""
    who = env("ALERT_USER")                      # a Slack member ID, e.g. U01234567
    run = ""
    if env("GITHUB_RUN_ID"):
        run = (f" | <{env('GITHUB_SERVER_URL', 'https://github.com')}/{env('GITHUB_REPOSITORY')}"
               f"/actions/runs/{env('GITHUB_RUN_ID')}|run log>")
    head = f"<@{who}> " if who else ""
    try:
        slack_post(f":warning: {head}the news bot needs a look. {msg}{run}")
    except Exception as e:
        log(f"could not post alert: {e}")

SLACK_ERRORS = []   # bot-token failures this run, reported once via alert()

def slack_ready():
    return bool((env("SLACK_BOT_TOKEN") and env("SLACK_CHANNEL_ID")) or env("SLACK_WEBHOOK_URL"))

def slack_api(method, payload=None, params=None):
    url = "https://slack.com/api/" + method
    if params: url += "?" + urlencode(params)
    headers = {"Authorization": "Bearer " + env("SLACK_BOT_TOKEN", "")}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json; charset=utf-8"
    r = json.loads(http(url, data=data, headers=headers, timeout=20))
    if not r.get("ok"):
        extra = f" (needs {r['needed']}; token has {r.get('provided') or 'none'})" if r.get("needed") else ""
        raise RuntimeError(f"Slack {method}: {r.get('error')}{extra}")
    return r

def slack_post(text, card=None):
    """Post a message. Returns (channel, ts) when posting as the bot, (None, None) via webhook."""
    unfurl = env("UNFURL", "false").lower() == "true"
    payload = {"text": text, "unfurl_links": unfurl, "unfurl_media": unfurl}
    if card: payload["attachments"] = [card]
    if env("SLACK_BOT_TOKEN") and env("SLACK_CHANNEL_ID"):
        try:
            r = slack_api("chat.postMessage", {**payload, "channel": env("SLACK_CHANNEL_ID")})
            time.sleep(1.1)
            return r["channel"], r["ts"]
        except Exception as e:
            # a bad scope or a bot missing from the channel must not go quiet: fall back and report
            SLACK_ERRORS.append(str(e))
            if not env("SLACK_WEBHOOK_URL"): raise
            log(f"bot token post failed ({e}), using the webhook instead")
    url = env("SLACK_WEBHOOK_URL")
    if not url: raise RuntimeError("no Slack destination: set SLACK_BOT_TOKEN + SLACK_CHANNEL_ID, or SLACK_WEBHOOK_URL")
    http(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, timeout=20)
    time.sleep(1.1)  # Slack allows about 1 message per second
    return None, None

def test_post():
    """Repost the last story we sent, to prove the Slack wiring. Touches no state.
    Trigger: run the workflow with dry_run off and backfill_hours set to "test"."""
    last = ((load_state() or {}).get("posted") or [None])[-1]
    c = ({"title": last["title"], "url": last["url"], "source": last["source"]} if last else
         {"title": "Lotus Newswire test post", "url": "https://github.com/TheYoungCrews/news-bot", "source": "test"})
    try:
        ch, ts = slack_post(f":test_tube: test · <{c['url']}|{slack_escape(c['title'])}> · {slack_escape(c['source'])}",
                            card=preview_card(c))
    except Exception as e:
        log(f"TEST POST FAILED on every route: {e}")
        return 1
    if ch:
        log(f"TEST POST OK via the bot token, channel {ch}. Reactions will be read.")
        return 0
    if SLACK_ERRORS:
        log(f"TEST POST went out via the webhook because the bot token was rejected: {SLACK_ERRORS[0]}")
        return 1
    log("TEST POST OK via the webhook (no bot token set, so reactions will not be read)")
    return 0

def repost_story(match):
    """Repost an already-posted story to the channel this run resolves to (real card, not a
    test post) -- for pushing a good pick into a channel it didn't originally go to, like the
    first story into #news right after a TARGET switch. Matches by title substring, most
    recent first. Updates that story's ch/ts so feedback tracking follows the new message.

    state.posted only keeps title/source/url, not image/summary, so this re-fetches the
    source feed and looks the story up by URL to rebuild the full card. Falls back to a
    bare title/link card if the feed fetch fails or the item has aged out of it.
    """
    state = load_state()
    hit = next((p for p in reversed((state or {}).get("posted", [])) if match.lower() in p["title"].lower()), None)
    if not hit:
        log(f"no posted story matching {match!r}")
        return 1
    c = {"title": hit["title"], "url": hit["url"], "source": hit["source"]}
    with open(os.path.join(ROOT, "feeds.json")) as f:
        feed_cfg = next((x for x in json.load(f)["feeds"] if x["name"] == hit["source"]), None)
    if feed_cfg:
        try:
            fresh = next((it for it in parse_feed(http(feed_cfg["url"]), feed_cfg) if canonical(it["url"]) == canonical(hit["url"])), None)
            if fresh: c = fresh
            else: log("story not found in the current feed, reposting without image/summary")
        except Exception as e:
            log(f"could not refresh the card, reposting without image/summary: {e}")
    try:
        ch, ts = slack_post(f"<{c['url']}|{slack_escape(c['title'])}> · {slack_escape(c['source'])}", card=preview_card(c))
    except Exception as e:
        log(f"repost failed: {e}")
        return 1
    if ch:
        hit["ch"], hit["ts"] = ch, ts
        save_state(state)
    log(f"reposted: {hit['title']} -> channel {ch or '(webhook)'}")
    return 0

def delete_story(match):
    """Delete a previously-posted story's Slack message and clear its ch/ts, e.g. to clean up
    before a --repost. Only works for bot-token posts (webhook posts have no ts to delete)."""
    state = load_state()
    hit = next((p for p in reversed((state or {}).get("posted", [])) if match.lower() in p["title"].lower()), None)
    if not hit or not hit.get("ch") or not hit.get("ts"):
        log(f"no deletable (bot-token) posted story matching {match!r}")
        return 1
    try:
        slack_api("chat.delete", {"channel": hit["ch"], "ts": hit["ts"]})
    except Exception as e:
        log(f"delete failed: {e}")
        return 1
    log(f"deleted: {hit['title']}")
    hit["ch"] = hit["ts"] = None
    save_state(state)
    return 0

def post_url(url):
    """Find a specific story by URL in the live feeds and post it right now, bypassing the
    LLM filter -- for a story that needs to be in the channel immediately. Marks it seen and
    posted like a normal pick, so the regular pipeline won't post or judge it again."""
    target = canonical(url)
    hit = None
    for feed in load_feeds():
        try:
            items = parse_feed(http(feed["url"]), feed)
        except Exception as e:
            log(f"{feed['name']}: fetch failed: {e}")
            continue
        hit = next((it for it in items if canonical(it["url"]) == target), None)
        if hit: break
    if not hit:
        log(f"story not found in any feed: {url}")
        return 1
    try:
        ch, ts = slack_post(f"<{hit['url']}|{slack_escape(hit['title'])}> · {slack_escape(hit['source'])}", card=preview_card(hit))
    except Exception as e:
        log(f"post failed: {e}")
        return 1
    state = load_state() or new_state()
    t = now()
    state["seen"][hit["id"]] = t
    state["posted"].append({"title": hit["title"], "source": hit["source"], "url": hit["url"], "at": t, "ch": ch, "ts": ts})
    save_state(state)
    log(f"posted: {hit['title']} -> channel {ch or '(webhook)'}")
    return 0

def collect_feedback(state, t):
    """Read the team's thumbs up/down on our recent posts and remember the verdicts.

    One unreadable message (deleted, etc.) used to abort the whole run via a bare
    `break`, silently losing feedback on every post after it forever. Now a bad message
    is skipped, not fatal -- only 3 reaction-read failures in a row give up for this run.
    """
    fb = state.setdefault("feedback", {})
    if env("SLACK_BOT_TOKEN"):
        consecutive_failures = 0
        skipped = 0
        gone = []
        for p in state["posted"]:
            if not p.get("ts") or t - p["at"] > FEEDBACK_WINDOW: continue
            try:
                r = slack_api("reactions.get", params={"channel": p["ch"], "timestamp": p["ts"]})
            except Exception as e:
                consecutive_failures += 1
                skipped += 1
                if "message_not_found" in str(e):
                    gone.append(p)   # the message itself is gone, stop retrying it forever
                else:
                    log(f"could not read reactions for {p['title']!r}, skipping: {e}")
                if consecutive_failures >= 3:
                    log(f"3 consecutive reaction-read failures, giving up on feedback this run "
                        f"({skipped} post(s) skipped)")
                    break
                continue
            consecutive_failures = 0
            up = down = 0
            for rx in r.get("message", {}).get("reactions", []):
                name = rx["name"].split("::")[0]          # "+1::skin-tone-3" -> "+1"
                if name in UP: up += rx["count"]
                elif name in DOWN: down += rx["count"]
            if up or down:
                fb[p["url"]] = {"title": p["title"], "source": p["source"], "up": up, "down": down, "at": p["at"]}
        for p in gone:
            log(f"message gone (message_not_found), dropping from state.posted: {p['title']}")
            state["posted"].remove(p)
    for k in [k for k, v in fb.items() if t - v["at"] > FEEDBACK_TTL]: del fb[k]

def feedback_rows(state):
    """Recent team verdicts, newest first. Capped so this can't grow into the token budget."""
    fb = sorted(state.get("feedback", {}).values(), key=lambda v: -v["at"])
    bad = [v for v in fb if v["down"] > v["up"]][:8]
    good = [v for v in fb if v["up"] > v["down"]][:4]
    return bad, good

def feedback_text(bad, good):
    """Render feedback rows as scope text, appended so the filter learns from them every run."""
    if not bad and not good: return ""
    out = ["", "", "## Team feedback (newest first, outranks examples above)"]
    if bad:
        out.append("DOWN, skip like these:")
        out += [f"- {v['title']} ({v['source']})" for v in bad]
    if good:
        out.append("UP, post like these:")
        out += [f"- {v['title']} ({v['source']})" for v in good]
    return "\n".join(out)

def weekly_review():
    """Post a Monday-morning recap of the last 7 days' posts and reactions into #news, so
    the team can see their thumbs up/down does something. Read-only: never touches
    state["seen"], never posts a story, and always exits 0 -- a crashing report is worse
    than no report. Posts via chat.postMessage with the bot token, never the webhook, so
    this itself never shows up as something to react to."""
    if not (env("SLACK_BOT_TOKEN") and env("SLACK_CHANNEL_ID")):
        log("weekly review needs SLACK_BOT_TOKEN + SLACK_CHANNEL_ID, skipping")
        return 0
    state = load_state() or {}
    t = now()
    week = [p for p in state.get("posted", []) if t - p["at"] <= 7 * 86400]
    fb = state.get("feedback", {})
    weekend = datetime.fromtimestamp(t, timezone.utc).astimezone(EASTERN).weekday() >= 5
    day_cap = env("MAX_POSTS_PER_WEEKEND_DAY", "3") if weekend else env("MAX_POSTS_PER_DAY", "8")

    if not week:
        text = f":bar_chart: *Weekly review* -- no posts in the last 7 days (cap: {day_cap}/day)."
    else:
        by_day = {}
        for p in week:
            d = datetime.fromtimestamp(p["at"], timezone.utc).astimezone(EASTERN).date()
            by_day[d] = by_day.get(d, 0) + 1
        per_day = ", ".join(f"{d.strftime('%a %m/%d')}: {c}" for d, c in sorted(by_day.items()))

        rated = [p for p in week if p["url"] in fb]
        unrated = [p for p in week if p["url"] not in fb]
        up = sum(1 for p in rated if fb[p["url"]]["up"] > fb[p["url"]]["down"])
        down = sum(1 for p in rated if fb[p["url"]]["down"] > fb[p["url"]]["up"])
        top = sorted((p for p in rated if fb[p["url"]]["up"] > 0), key=lambda p: -fb[p["url"]]["up"])[:3]
        webhook_only = [p for p in week if not p.get("ts")]

        lines = [
            f":bar_chart: *Weekly review* -- {len(week)} posts over the last 7 days (cap: {day_cap}/day)",
            f"Per day: {per_day}",
            f"Reactions: {len(rated)}/{len(week)} got a reaction ({up} up, {down} down)",
        ]
        if webhook_only:
            lines.append(f":warning: {len(webhook_only)} post(s) went out via the webhook, "
                         f"so reactions on them were never tracked")

        categories = categorize_titles([p["title"] for p in week])
        if categories:
            lines += ["", "*Categories:*"]
            lines += [f"- {name}: {len(idx)}" for name, idx in categories.items()]

        if top:
            lines += ["", "*Top keeps:*"]
            lines += [f"- <{p['url']}|{slack_escape(p['title'])}> (+{fb[p['url']]['up']})" for p in top]

        # also the input for the weekly scope.md review, since the state file itself is encrypted
        downs = sorted((p for p in rated if fb[p["url"]]["down"] > fb[p["url"]]["up"]),
                       key=lambda p: -fb[p["url"]]["down"])[:5]
        if downs:
            lines += ["", "*Thumbs down (fed back to the filter as stories to skip):*"]
            lines += [f"- {slack_escape(p['title'])} ({p['source']}, -{fb[p['url']]['down']})" for p in downs]

        head = "\n".join(lines)
        text = head
        if unrated:
            header = "\n\n*No reaction yet -- react :+1: or :-1::*"
            more_note_budget = 60   # room for "- _(+N more -- see the channel for the rest)_"
            budget = 2000 - len(head) - len(header) - more_note_budget
            rows, shown = [], 0
            for p in unrated:
                row = f"\n- <{p['url']}|{slack_escape(p['title'])}>"
                if sum(len(r) for r in rows) + len(row) > budget: break
                rows.append(row); shown += 1
            more = len(unrated) - shown
            if more: rows.append(f"\n- _(+{more} more -- see the channel for the rest)_")
            text = head + header + "".join(rows)

    try:
        slack_api("chat.postMessage", {"channel": env("SLACK_CHANNEL_ID"), "text": text[:2000]})
    except Exception as e:
        log(f"weekly review post failed: {e}")
    return 0

# ---------- the posting run ----------

def holding_until_start():
    """True while START_POSTING_AT (ET) is in the future: read feeds, post nothing.
    Used once, to let the bot learn what's already out there before going live."""
    start_at = env("START_POSTING_AT")           # e.g. 2026-09-21T08:00
    if not start_at: return False
    try:
        when = datetime.fromisoformat(start_at)
    except ValueError:
        log(f"START_POSTING_AT is not a date I understand: {start_at!r}")
        return False
    if when.tzinfo is None: when = when.replace(tzinfo=EASTERN)
    holding = now() < when.timestamp()
    if holding: log(f"holding until {start_at}: reading feeds, posting nothing")
    return holding

def fetch_items(feeds, state, t, alerts, feeds_dir=None):
    """Every item from every feed. A failing feed is logged and counted, never fatal;
    it raises a Slack alert once it has failed FEED_ALERT_AFTER runs in a row."""
    items = []
    for feed in feeds:
        try:
            if feeds_dir:   # local testing: read <slug>.xml fixtures instead of fetching
                slug = re.sub(r"[^a-z0-9]+", "", feed["name"].lower())
                with open(os.path.join(feeds_dir, slug + ".xml"), "rb") as f: raw = f.read()
            else:
                raw = http(feed["url"])
            got = parse_feed(raw, feed)
            items += got
            state["feed_failures"][feed["name"]] = 0
            log(f"{feed['name']}: {len(got)} items")
        except Exception as e:
            n = state["feed_failures"].get(feed["name"], 0) + 1
            state["feed_failures"][feed["name"]] = n
            log(f"{feed['name']}: FAILED ({n} runs) {e}")
            if n >= FEED_ALERT_AFTER and should_alert(state, "feed:" + feed["name"], t):
                alerts.append(f"The {feed['name']} feed has failed {n} runs in a row. "
                              f"Other sources are still posting. Error: {str(e)[:140]}")
    return items

def new_candidates(items, state, t, first_run, backfill_hours=0):
    """Items worth showing the LLM: fresh and not seen before. Everything else is marked
    seen so it's never considered again. On the very first run nothing is a candidate,
    so the bot doesn't dump the feeds' whole backlog into the channel."""
    window = backfill_hours * 3600 if backfill_hours else float(env("MAX_AGE_HOURS", "36")) * 3600
    uniq = {}
    for it in items: uniq.setdefault(it["id"], it)
    cands = []
    for it in uniq.values():
        fresh = it["ts"] is not None and t - it["ts"] <= window
        if first_run or not fresh:
            state["seen"].setdefault(it["id"], t)
        elif backfill_hours or it["id"] not in state["seen"]:
            cands.append(it)
    cands.sort(key=lambda c: c["ts"])
    for i, c in enumerate(cands): c["cid"] = f"c{i+1}"
    if first_run:
        log(f"Remembered {len(uniq)} existing items, posting nothing this run.")
    log(f"{len(cands)} new candidates")
    return cands

def ask_llm(cands, state, scope, t, alerts, stub=False):
    """The LLM's verdict on each candidate, or None if the filter failed this run.
    Three failed runs in a row raise a Slack alert, since nothing posts meanwhile."""
    posted_titles = [f"- {p['title']} ({p['source']})" for p in state["posted"][-10:]]
    bad, good = feedback_rows(state)
    try:
        decisions = (stub_decide if stub else llm_decide)(cands, scope, bad, good, posted_titles)
        state["llm_failures"] = 0
        return decisions
    except Exception as e:
        state["llm_failures"] += 1
        log(f"LLM filter FAILED ({state['llm_failures']} runs): {e}")
        if state["llm_failures"] >= LLM_ALERT_AFTER and should_alert(state, "llm", t):
            alerts.append(f"The filter has failed {LLM_ALERT_AFTER} runs in a row, so nothing is posting "
                          f"and stories are queueing up. Usually a bad or rate-limited model key. "
                          f"Error: {str(e)[:160]}")
        return None

def keep_approved(cands, decisions, state, t, dry_run=False):
    """Candidates the model said to post, at priority MAX_PRIORITY or better, after the
    commentary backstop. Sorted most important first. Rejects are marked seen."""
    downgrade = env_flag("DOWNGRADE_COMMENTARY", "true")
    max_priority = int(env("MAX_PRIORITY", "2"))
    keeps = []
    for c in cands:
        d = decisions.get(c["cid"], {})
        keep = bool(d.get("post")) and not d.get("duplicate")
        if dry_run:
            log(f"[{'POST' if keep else 'skip'}] p{d.get('priority','-')} {c['source']}: {c['title']}  -- {d.get('reason','')}")
        pr = int(d.get("priority") or 2)
        if keep and downgrade and looks_like_commentary_or_chatter(c["title"]):
            log(f"commentary/regulatory-chatter language, downgrading to priority 3: {c['title']}")
            pr = 3
        if keep and pr > max_priority:
            log(f"priority {pr}, below the bar: {c['title']}")
            keep = False
        if keep: keeps.append((pr, c))
        else: state["seen"][c["id"]] = t
    keeps.sort(key=lambda x: (x[0], x[1]["ts"]))
    return [c for _, c in keeps]

def drop_repeats(picks, state, t):
    """Drop the same story told twice: within this run (the model only sees one batch
    at a time, so it can't catch cross-batch twins) and against the last week's posts."""
    threshold = float(env("DUPE_THRESHOLD", "0.42"))
    kept = []
    for c in picks:
        twin = next((k for k in kept if is_duplicate(c["title"], c["ts"], k["title"], k["ts"], threshold)), None)
        if twin:
            log(f"same story as {twin['source']}'s, dropping: {c['title']}")
            state["seen"][c["id"]] = t
            continue
        kept.append(c)
    fresh = []
    for c in kept:
        if any(is_duplicate(c["title"], c["ts"], p["title"], p["at"], threshold) for p in state["posted"]):
            log(f"already covered this week, dropping: {c['title']}")
            state["seen"][c["id"]] = t
            continue
        fresh.append(c)
    return fresh

def fit_budget(picks, state, t):
    """Trim to the daily budget (smaller at weekends) and the per-run cap. Stories cut
    here stay unseen, so a later run posts them if they still rank."""
    # test and prod share state, so only count posts that went to *this* run's channel;
    # otherwise test-channel activity (or vice versa) eats prod's budget
    weekend = datetime.fromtimestamp(t, timezone.utc).astimezone(EASTERN).weekday() >= 5
    day_cap = int(env("MAX_POSTS_PER_WEEKEND_DAY", "3") if weekend else env("MAX_POSTS_PER_DAY", "8"))
    this_channel = env("SLACK_CHANNEL_ID")
    posted_today = sum(1 for p in state["posted"] if t - p["at"] < 86400 and p.get("ch") == this_channel)
    room = max(0, day_cap - posted_today)
    if room < len(picks):
        log(f"daily budget: {posted_today}/{day_cap} posted in the last 24h, room for {room}")
    picks = picks[:room]
    cap = int(env("MAX_POSTS_PER_RUN", "2"))
    for c in picks[cap:]:
        log(f"over cap, held for next run: {c['title']}")
    return sorted(picks[:cap], key=lambda c: c["ts"])

def post_picks(picks, state, t):
    """Post each story and record it. Returns how many failed (they retry next run)."""
    failed = 0
    for c in picks:
        try:
            ch, ts = slack_post(f"<{c['url']}|{slack_escape(c['title'])}> · {slack_escape(c['source'])}",
                                card=preview_card(c))
            state["seen"][c["id"]] = t
            state["posted"].append({"title": c["title"], "source": c["source"], "url": c["url"],
                                    "at": t, "ch": ch, "ts": ts})
            log(f"posted: {c['title']}")
        except Exception as e:
            failed += 1
            log(f"Slack post failed, will retry next run: {c['title']} ({e})")
    return failed

def posting_run(a):
    """The normal 15-minute run. Returns the process exit code."""
    holding = holding_until_start() if not a.dry_run else False
    if not a.dry_run and not slack_ready():
        # nowhere to post yet: don't burn model calls on items we can't deliver
        log("no Slack destination is set, skipping this run")
        return 0

    feeds, scope = load_feeds(), load_scope()
    state = load_state()
    first_run = (state is None and not a.backfill_hours) or holding
    state = state or new_state()
    alerts, t = [], now()

    items = fetch_items(feeds, state, t, alerts, a.feeds_dir)
    cands = new_candidates(items, state, t, first_run, a.backfill_hours)
    if not a.dry_run: collect_feedback(state, t)

    picks = []
    if cands:
        decisions = ask_llm(cands, state, scope, t, alerts, stub=a.stub_llm)
        if decisions is not None:
            picks = keep_approved(cands, decisions, state, t, a.dry_run)
            picks = drop_repeats(picks, state, t)
            picks = fit_budget(picks, state, t)

    if a.dry_run:
        log(f"{len(picks)} would post, {len(cands) - len(picks)} filtered out or held.")
        return 0

    failed = post_picks(picks, state, t)
    if SLACK_ERRORS and should_alert(state, "slack-token", t):
        alerts.append(f"Slack rejected the bot token (`{SLACK_ERRORS[0][:100]}`), so posts are going through "
                      f"the webhook and team reactions are not being read. Usually a missing scope that needs "
                      f"admin approval, or the bot is not in the channel.")
    for msg in alerts:
        alert(msg)
    save_state(state)
    return 1 if state["llm_failures"] or failed else 0

# ---------- entry point ----------

def parse_args():
    ap = argparse.ArgumentParser(description="Post filtered crypto news to Slack.")
    ap.add_argument("--dry-run", action="store_true", help="print picks, do not post or save state")
    ap.add_argument("--backfill-hours", type=float, default=0, help="evaluate items from the last N hours even if already seen")
    ap.add_argument("--stub-llm", action="store_true", help="keyword stand-in for testing plumbing")
    ap.add_argument("--feeds-dir", help="read <slug>.xml fixtures from this folder instead of fetching")
    ap.add_argument("--repost", help="repost an already-posted story (matched by title substring) to this run's channel")
    ap.add_argument("--delete", help="delete a previously-posted story's Slack message (matched by title substring)")
    ap.add_argument("--post-url", help="find this exact story URL in the live feeds and post it now, bypassing the LLM filter")
    ap.add_argument("--weekly-review", action="store_true",
                     help="post the Monday recap of the week's posts and reactions; read-only, posts no stories")
    a = ap.parse_args()
    if a.backfill_hours and not a.dry_run:
        sys.exit("--backfill-hours only works with --dry-run (it would repost stories already in the channel)")
    return a

def _run():
    a = parse_args()
    if a.weekly_review or env_flag("WEEKLY_REVIEW"):
        return weekly_review()
    if env_flag("PAUSED"):
        # kill switch: set the PAUSED repo variable to stop posting without touching code
        log("PAUSED is set, doing nothing this run")
        return 0
    if env("BACKFILL_HOURS", "").strip().lower() == "test" and not a.dry_run:
        return test_post()
    if a.delete:
        return delete_story(a.delete)
    if a.post_url:
        return post_url(a.post_url)
    if a.repost:
        return repost_story(a.repost)
    return posting_run(a)

def main():
    """Never let a crash be silent: GitHub turns the run red, Slack gets a name to tag."""
    try:
        return _run()
    except SystemExit:
        raise
    except Exception as e:
        log(traceback.format_exc())
        alert(f"The run crashed before posting anything: `{type(e).__name__}: {str(e)[:200]}`")
        return 1

if __name__ == "__main__":
    sys.exit(main())
