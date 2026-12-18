"""Football Radar – daily fixtures from football-data.org to Discord."""
from __future__ import annotations
import argparse
from collections import defaultdict
from datetime import datetime, date, time as clock, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
import unicodedata
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
API = "https://api.football-data.org/v4"
UTC = timezone.utc

class RadarError(Exception):
    pass

def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))

def get_settings():
    c = load_json(ROOT / "config.json")
    if not 0 <= int(c["min_score"]) <= 100:
        raise RadarError("min_score mora biti od 0 do 100.")
    if not 1 <= int(c["max_matches_per_day"]) <= 15:
        raise RadarError("max_matches_per_day mora biti od 1 do 15.")
    return c

def get_local_secrets():
    p = ROOT / ".secrets.json"
    local = load_json(p) if p.exists() else {}
    return local if isinstance(local, dict) else {}

def secret_value(key, local=None):
    local = get_local_secrets() if local is None else local
    return str(os.environ.get(key, "") or local.get(key, "") or "").strip()

def get_secrets():
    local = get_local_secrets()
    return secret_value("FOOTBALL_DATA_TOKEN", local), secret_value("DISCORD_WEBHOOK_URL", local)

def get_bot_settings():
    local = get_local_secrets()
    return secret_value("DISCORD_BOT_TOKEN", local), secret_value("DISCORD_CHANNEL_ID", local)

def valid_channel_id(value):
    return bool(re.fullmatch(r"[0-9]{17,22}", str(value)))

def valid_webhook(url):
    try:
        u = urlsplit(url)
        return (u.scheme == "https" and u.hostname in {"discord.com", "discordapp.com"}
                and u.port is None and not u.username and not u.password and not u.query and not u.fragment
                and bool(re.fullmatch(r"/api/(?:v\d+/)?webhooks/\d+/[A-Za-z0-9_.-]+", u.path)))
    except ValueError:
        return False

def progress(text):
    print(text, flush=True)

def request_json(url, headers=None, data=None, label="API", retries=2, timeout=25):
    for attempt in range(retries + 1):
        try:
            h = {"User-Agent": "FootballRadar/1.0", "Accept": "application/json"}
            h.update(headers or {})
            if data is not None:
                h["Content-Type"] = "application/json"
            req = Request(url, headers=h, data=json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None)
            with urlopen(req, timeout=timeout) as response:
                raw = response.read()
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            status = exc.code
            if status in (429, 500, 502, 503, 504) and attempt < retries:
                try:
                    wait = float(exc.headers.get("Retry-After", "65" if status == 429 else "5"))
                except (ValueError, TypeError):
                    wait = 65 if status == 429 else 5
                wait=min(120, max(1, wait))
                progress(f"[Čekanje] {label}: HTTP {status}; ponovni pokušaj za {wait:.0f} s.")
                time.sleep(wait)
                continue
            code=None
            try:
                body=json.loads(exc.read(4096))
                if isinstance(body,dict) and isinstance(body.get("code"),int):
                    code=body["code"]
            except (OSError,ValueError,TypeError):
                pass
            hints={50001:"Missing Access — bot nije član servera ili ne vidi kanal.",
                   50013:"Missing Permissions — bot nema potrebnu dozvolu.",
                   10003:"Unknown Channel — proveri ID kanala.",
                   10004:"Unknown Guild — proveri server.",
                   50035:"Invalid Form Body — Discord nije prihvatio format.",
                   20001:"Ovaj API endpoint nije dostupan botovima."}
            detail=f" Discord code {code}: {hints.get(code,'Proveri podešavanja.')}" if code is not None else ""
            if status==401:
                detail+=" Proveri token."
            elif status==403 and code is None:
                detail+=" Pristup odbijen; proveri članstvo/permissions ili mrežu."
            elif status==429:
                detail+=" Prekoračen limit zahteva; sačekaj pa pokušaj."
            raise RadarError(f"{label}: HTTP {status}.{detail}") from None
        except (URLError, TimeoutError, OSError, ValueError):
            if attempt < retries:
                progress(f"[Čekanje] {label}: mrežna greška; ponovni pokušaj.")
                time.sleep(2 ** (attempt + 1))
                continue
            raise RadarError(f"{label}: mrežna greška ili neispravan odgovor.") from None

class FootballAPI:
    def __init__(self, token):
        self.token = token
        self.calls = []
    def get(self, endpoint, **params):
        # Free tier: 10 calls/minute, keep the window below the limit.
        now = time.monotonic()
        self.calls = [x for x in self.calls if now - x < 61]
        if len(self.calls) >= 9:
            wait=max(0, 61 - (now - self.calls[0]))
            progress(f"[Čekanje] API limit: {wait:.0f} s.")
            time.sleep(wait)
            self.calls = [x for x in self.calls if time.monotonic() - x < 61]
        self.calls.append(time.monotonic())
        url = API + endpoint + ("?" + urlencode(params) if params else "")
        label="Fudbalski API "+endpoint
        progress(f"[Preuzimam] {label} ...")
        result=request_json(url, {"X-Auth-Token": self.token}, label=label, retries=1)
        progress(f"[OK] {label}")
        return result

def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    parts = [w for w in s.split() if w not in {"fc", "cf", "afc", "sc", "ac", "club"}]
    # Preserve AC Milan vs Inter; "milan" alias handles it.
    return " ".join(parts)

class Ratings:
    def __init__(self, config):
        self.c = config
        self.aliases = {norm(k): norm(v) for k,v in config["aliases"].items()}
        self.edited = {self.canon(n): int(r) for r,names in config["club_groups"].items() for n in names}
        self.rivals = {frozenset(self.canon(n) for n in pair) for pair in config["rivalries"]}
    def canon(self, name):
        n = norm(name)
        return self.aliases.get(n, n)
    def names(self, team):
        return {self.canon(team.get(key)) for key in ("shortName", "name", "tla") if team.get(key)}
    def prior(self, team):
        scores = [self.edited[n] for n in self.names(team) if n in self.edited]
        return max(scores) if scores else None
    def derby(self, h, a):
        return any(frozenset((x,y)) in self.rivals for x in self.names(h) for y in self.names(a))

def parse_dt(m):
    return datetime.fromisoformat(m["utcDate"].replace("Z","+00:00")).astimezone(UTC)

def team_name(t):
    return t.get("shortName") or t.get("name") or "TBD"

def fixture_list(raw, local_now, tz, include_live=False):
    statuses = {"TIMED", "SCHEDULED"}
    if include_live:
        statuses |= {"IN_PLAY", "PAUSED", "LIVE"}
    seen = set()
    result = []
    for m in raw:
        if m.get("status") not in statuses or not m.get("homeTeam",{}).get("id") or not m.get("awayTeam",{}).get("id"):
            continue
        try:
            dt = parse_dt(m).astimezone(tz)
        except (KeyError, ValueError, TypeError):
            continue
        if dt.date() not in {local_now.date(), local_now.date()+timedelta(days=1)}:
            continue
        if m.get("status") == "TIMED" and dt < local_now:
            continue
        key = m.get("id") or (dt, m["homeTeam"]["id"], m["awayTeam"]["id"])
        if key in seen:
            continue
        seen.add(key)
        result.append(m)
    return result

def standings_map(data, code):
    output = {}
    for section in data.get("standings", []):
        if section.get("type") != "TOTAL":
            continue
        rows = section.get("table") or []
        for row in rows:
            tid = row.get("team", {}).get("id")
            pos = row.get("position")
            played = row.get("playedGames") or 0
            if tid and isinstance(pos, int) and pos > 0:
                output[tid] = {"position": pos, "size": len(rows), "played": played, "points": row.get("points"), "code": code}
    return output

def form_map(matches, cutoff):
    games = defaultdict(list)
    for m in matches:
        if m.get("status") != "FINISHED":
            continue
        try:
            dt = parse_dt(m)
            if dt >= cutoff:
                continue
            home, away = m["homeTeam"]["id"], m["awayTeam"]["id"]
            winner = m["score"]["winner"]
            if winner not in {"HOME_TEAM","AWAY_TEAM","DRAW"}:
                continue
            games[home].append((dt, 3 if winner == "HOME_TEAM" else 1 if winner == "DRAW" else 0))
            games[away].append((dt, 3 if winner == "AWAY_TEAM" else 1 if winner == "DRAW" else 0))
        except (KeyError, TypeError, ValueError):
            continue
    return {team: [p for _,p in sorted(ds, reverse=True)[:5]] for team,ds in games.items()}

def team_strength(t, code, tables, ratings):
    prior = ratings.prior(t)
    row = tables.get(code, {}).get(t["id"])
    if row is None:
        # Cross-competition fixtures: use domestic table if available.
        row = next((tab[t["id"]] for c,tab in tables.items() if c in ratings.c["league_strength"] and t["id"] in tab), None)
    league = row["code"] if row else code
    base = ratings.c["league_strength"].get(league, 73)
    if row and row["size"] > 1 and row["played"] >= 3:
        quantile = 1 - (row["position"]-1)/(row["size"]-1)
        current = base - 31 + 32 * quantile + 9
        strength = (.55 * current + .45 * prior) if prior is not None else current
    else:
        strength = prior if prior is not None else base-11
    return max(30, min(100, strength)), row

def evaluate(m, ratings, tables, forms):
    c = ratings.c
    code = m.get("competition", {}).get("code", "")
    h, a = m["homeTeam"], m["awayTeam"]
    hs, hr = team_strength(h,code,tables,ratings)
    az, ar = team_strength(a,code,tables,ratings)
    competition = c["competition_weights"].get(code, 10)
    strength = round(30 * ((hs+az)/2*.65 + min(hs,az)*.35)/100)
    derby = ratings.derby(h,a)
    if derby:
        interest = 20
    else:
        # Two strong, relatively even teams are interesting even without a historical derby.
        interest = round(18 * (min(hs, az)/100) * max(.35, 1-abs(hs-az)/65))
    stage = m.get("stage", "")
    importance = {"FINAL":15, "SEMI_FINALS":14, "QUARTER_FINALS":13, "ROUND_OF_16":11, "LAST_16":11,
                  "LAST_32":8, "PLAYOFFS":10, "LEAGUE_STAGE":8, "GROUP_STAGE":7}.get(stage, 5)
    reasons = []
    if derby:
        reasons.append("Derbi")
    if stage in {"FINAL","SEMI_FINALS","QUARTER_FINALS","ROUND_OF_16","LAST_16","LAST_32","PLAYOFFS"}:
        reasons.append({"FINAL":"Finale","SEMI_FINALS":"Polufinale","QUARTER_FINALS":"Četvrtfinale","ROUND_OF_16":"Osmina finala","LAST_16":"Osmina finala","LAST_32":"Nokaut faza","PLAYOFFS":"Plej-of"}[stage])
    if hr and ar and hr["code"] == ar["code"] and code in c["league_strength"] and min(hr["played"],ar["played"]) >= 3:
        if max(hr["position"], ar["position"]) <= 4:
            importance = max(importance, 13)
            reasons.append(f"#{hr['position']} protiv #{ar['position']} na tabeli")
        elif max(hr["position"], ar["position"]) <= 7:
            importance = max(importance, 10)
            reasons.append("Borba u gornjem delu tabele")
        elif hr["size"] >= 12 and min(hr["position"], ar["position"]) >= hr["size"]-3 and min(hr["played"],ar["played"]) >= hr["size"]//2:
            importance = max(importance, 10)
            reasons.append("Borba za opstanak")
    if min(hs,az)>=80:
        reasons.append("Dva jaka tima")
    def form(team):
        p = forms.get(team["id"], [])
        return sum(p)/(len(p)*3) if len(p)>=3 else .5
    form_points = round(10*(form(h)+form(a))/2)
    if min(len(forms.get(h["id"],[])), len(forms.get(a["id"],[])))>=3 and min(form(h),form(a))>=.66:
        reasons.append("Oba tima u dobroj formi")
    score = max(0,min(100, competition+strength+interest+importance+form_points))
    return score, reasons or ["Kvalitet takmičenja i timova"], (competition,strength,interest,importance,form_points)

def collect(api, current, tz, config):
    today = current.date()
    start = datetime.combine(today, clock.min, tzinfo=tz).astimezone(UTC).date()
    end = datetime.combine(today+timedelta(days=2), clock.min, tzinfo=tz).astimezone(UTC).date()+timedelta(days=1)
    raw = api.get("/matches", dateFrom=str(start), dateTo=str(end)).get("matches")
    if not isinstance(raw, list):
        raise RadarError("API nije vratio listu utakmica.")
    matches = fixture_list(raw,current,tz,config["include_in_progress"])
    ratings = Ratings(config)
    tables = {}
    notes = []
    codes = sorted({m.get("competition", {}).get("code") for m in matches} & set(config["league_strength"]))
    for code in codes:
        try:
            tables[code] = standings_map(api.get(f"/competitions/{code}/standings"),code)
        except RadarError:
            notes.append(f"Tabela nedostupna: {code}")
    forms = {}
    if matches:
        try:
            history = api.get("/matches", dateFrom=str(start-timedelta(days=35)),dateTo=str(current.astimezone(UTC).date()+timedelta(days=1)),status="FINISHED")
            forms = form_map(history.get("matches",[]),current.astimezone(UTC))
        except RadarError:
            notes.append("Forma nije dostupna; korišćena je neutralna ocena.")
    return matches, ratings, tables, forms, notes

def rank_day(matches, day, tz, config, ratings, tables, forms):
    ranked=[]
    for m in matches:
        dt=parse_dt(m).astimezone(tz)
        if dt.date()!=day:
            continue
        score,reasons,parts=evaluate(m,ratings,tables,forms)
        if score>=int(config["min_score"]):
            ranked.append((score,dt,m,reasons,parts))
    ranked.sort(key=lambda item:(-item[0],item[1],team_name(item[2]["homeTeam"])))
    return ranked[:int(config["max_matches_per_day"])]

def render(matches, current, tz, config, ratings, tables, forms, notes):
    days = [current.date(),current.date()+timedelta(days=1)]
    embeds = []
    for idx,d in enumerate(days):
        ranked=rank_day(matches,d,tz,config,ratings,tables,forms)
        fields=[]
        for s,dt,m,rs,parts in ranked[:int(config["max_matches_per_day"])]:
            indicator="🔥" if s>=85 else "⭐"
            h,a=team_name(m["homeTeam"]),team_name(m["awayTeam"])
            league=m.get("competition",{}).get("name") or "Fudbal"
            kickoff=dt.strftime("%H:%M") if m.get("status")!="SCHEDULED" else "Termin nepotvrđen"
            if m.get("status") in {"IN_PLAY","PAUSED","LIVE"}:
                kickoff="U toku"
            name=f"{indicator} {h} – {a} | {s}/100"
            value=f"**{league}** · {kickoff}\n"+ " · ".join(rs)
            fields.append({"name":name[:256],"value":value[:1024],"inline":False})
        description=f"Odabrano po kvalitetu, od {config['min_score']}/100."
        if not fields:
            description=f"Nema potvrđenih mečeva sa ocenom {config['min_score']} ili više u dostupnim takmičenjima."
        embeds.append({"title":f"{'⚽ DANAS' if idx==0 else '📅 SUTRA'} • {d.strftime('%d.%m.%Y.')}",
                       "description":description,"color":0x39B980 if idx==0 else 0x5578EB,"fields":fields,
                       "footer":{"text":"Football Radar • Vreme u Srbiji • Ocena je procena, ne prognoza rezultata"}})
    if notes:
        embeds[-1]["footer"]["text"] += " • Deo podataka nije dostupan"
    return {"username":config["username"][:80],"allowed_mentions":{"parse":[]},"embeds":embeds}

def discord_text(value):
    # Prevent formatting/mention injection from third-party names.
    special=set("\\*_~`|<>")
    return "".join("\\"+ch if ch in special else ch for ch in str(value))

def render_event_messages(matches, current, tz, config, ratings, tables, forms, notes, existing=None):
    """Discord Components V2: a native button beside every match."""
    messages=[]
    existing=existing or {}
    for idx,day in enumerate((current.date(),current.date()+timedelta(days=1))):
        title=f"{'⚽ DANAS' if idx==0 else '📅 SUTRA'} • {day.strftime('%d.%m.%Y.')}"
        ranked=rank_day(matches,day,tz,config,ratings,tables,forms)
        # 10 match sections x 3 components + header/footer/container <40.
        # Split larger configured limits without losing matches.
        chunks=[ranked[i:i+10] for i in range(0,len(ranked),10)] or [[]]
        for page, rows in enumerate(chunks):
            heading=title + (f" ({page+1}/{len(chunks)})" if len(chunks)>1 else "")
            comps=[{"type":10,"content":f"## {heading}\nNajbolje utakmice • min. {config['min_score']}/100"}]
            for score,dt,m,reasons,_ in rows:
                ident=str(m.get("id") or "")
                h=discord_text(team_name(m["homeTeam"]))
                a=discord_text(team_name(m["awayTeam"]))
                league=discord_text(m.get("competition",{}).get("name") or "Fudbal")
                stamp=f"<t:{int(dt.timestamp())}:t>" if m.get("status")!="SCHEDULED" else "Termin nepotvrđen"
                if m.get("status") in {"IN_PLAY","PAUSED","LIVE"}:
                    stamp="U toku"
                info=f"**{'🔥' if score>=85 else '⭐'} {h} – {a}** · **{score}/100**\n{league} · {stamp}\n-# " + " · ".join(reasons)
                if ident in existing:
                    btn={"type":2,"style":5,"label":"Otvori event","url":existing[ident]}
                else:
                    active=bool(re.fullmatch(r"[0-9]{1,15}",ident)) and m.get("status")=="TIMED" and dt>current
                    btn={"type":2,"style":3 if active else 2,"label":"Dodaj u event" if active else "Nedostupno",
                         "custom_id":f"fr:event:{ident}" if ident else f"fr:disabled:{len(comps)}",
                         "disabled":not active}
                comps.append({"type":9,"components":[{"type":10,"content":info[:1500]}],"accessory":btn})
            if not rows:
                comps.append({"type":10,"content":"Nema utakmica koje ispunjavaju trenutni prag."})
            footer="-# Football Radar • Event kreiraš jednim klikom • Termin se proverava pre kreiranja."
            if notes:
                footer+=" Deo podataka nije dostupan."
            comps.append({"type":10,"content":footer})
            messages.append({"flags":32768,"allowed_mentions":{"parse":[]},"components":[
                {"type":17,"accent_color":0x39B980 if idx==0 else 0x5578EB,"components":comps}
            ]})
    return messages

def discord_bot_request(bot_token, endpoint, data=None, *, label="Discord bot", timeout=25):
    # With no body, GET; with a JSON body, POST.
    progress(f"[Provera] {label} ...")
    result=request_json("https://discord.com/api/v10"+endpoint,
                        headers={"Authorization":"Bot "+bot_token,"User-Agent":"DiscordBot (https://discord.com, 2.0)"},data=data,label=label,retries=0,timeout=timeout)
    progress(f"[OK] {label}")
    return result

def known_events(bot_token, channel_id):
    channel=discord_bot_request(bot_token,f"/channels/{channel_id}",label="Discord – pristup kanalu")
    guild=channel.get("guild_id")
    if not valid_channel_id(guild):
        raise RadarError("Kanal mora biti tekstualni kanal na Discord serveru.")
    events=discord_bot_request(bot_token,f"/guilds/{guild}/scheduled-events",label="Discord – lista zakazanih eventova")
    result={}
    if isinstance(events,list):
        for event in events:
            m=re.search(r"Football Radar match ID: ([0-9]{1,15})", event.get("description") or "")
            if m and event.get("status") in (1,2) and valid_channel_id(event.get("id")):
                result[m.group(1)]=f"https://discord.com/events/{guild}/{event['id']}"
    return result

def print_payload(payload):
    for e in payload["embeds"]:
        print("\n"+e["title"])
        print(e["description"])
        for f in e["fields"]:
            print(f["name"]+"\n  "+f["value"].replace("\n"," | "))

def demo(config, current, tz):
    def m(id, hn, an, code, name, day, hour):
        dt=datetime.combine(current.date()+timedelta(days=day),clock(hour),tzinfo=tz).astimezone(UTC)
        return {"id":id,"utcDate":dt.isoformat(),"status":"TIMED","stage":"REGULAR_SEASON",
                "competition":{"code":code,"name":name},
                "homeTeam":{"id":id*10,"shortName":hn},"awayTeam":{"id":id*10+1,"shortName":an}}
    matches=[m(1,"Real Madrid","Barcelona","PD","La Liga",0,21),
             m(2,"Liverpool","Manchester United","PL","Premier League",0,18),
             m(3,"Bayern München","Borussia Dortmund","BL1","Bundesliga",1,18),
             m(4,"Unlisted Team A","Unlisted Team B","ELC","Championship",1,20)]
    return render(matches,current,tz,config,Ratings(config),{}, {}, [])

def check_connections():
    """Read-only test; no posts or events."""
    token, webhook = get_secrets()
    bot, channel_id = get_bot_settings()
    failures=[]
    progress("=== Football Radar – PROVERA KONEKCIJE (bez slanja poruka) ===")
    if not token:
        failures.append("Nedostaje Football-data.org token.")
    else:
        try:
            progress("[Provera] Fudbalski API ...")
            result=request_json(API+"/matches", {"X-Auth-Token":token},label="Fudbalski API",retries=0,timeout=12)
            if not isinstance(result.get("matches"),list):
                raise RadarError("Fudbalski API nije vratio listu utakmica.")
            progress("[OK] Fudbalski API.")
        except RadarError as e:
            failures.append(str(e))
            progress("[GREŠKA] "+str(e))
    if bot or channel_id:
        if not bot or not valid_channel_id(channel_id):
            failures.append("Bot token ili Channel ID nisu ispravno uneti.")
        else:
            try:
                me=discord_bot_request(bot,"/users/@me",label="Discord – bot token",timeout=12)
                if me.get("bot") is not True:
                    raise RadarError("Token nije Discord bot token.")
                channel=discord_bot_request(bot,f"/channels/{channel_id}",label="Discord – pristup kanalu",timeout=12)
                guild=channel.get("guild_id")
                if not valid_channel_id(guild):
                    raise RadarError("Izaberi tekstualni kanal na serveru.")
                progress("[OK] Kanal: #"+str(channel.get("name","(bez naziva)")))
                discord_bot_request(bot,f"/guilds/{guild}/scheduled-events",label="Discord – lista eventova",timeout=12)
                progress("Napomena: slanje poruke se dodatno proverava pokretanjem SEND_NOW.bat.")
            except RadarError as e:
                failures.append(str(e))
                progress("[GREŠKA] "+str(e))
    elif valid_webhook(webhook):
        try:
            progress("[Provera] Discord webhook ...")
            request_json(webhook,label="Discord webhook",retries=0,timeout=12)
            progress("[OK] Webhook. Event dugmad zahtevaju bot režim.")
        except RadarError as e:
            failures.append(str(e))
            progress("[GREŠKA] "+str(e))
    else:
        failures.append("Nedostaje Discord bot + Channel ID ili webhook.")
    if failures:
        progress("\nPROVERA NIJE USPELA:")
        for failure in failures:
            progress(" - "+failure)
        return 1
    progress("\nPROVERA USPELA. Sada pokreni SEND_NOW.bat.")
    return 0

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    action=parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--preview",action="store_true",help="Live fixtures, no Discord message")
    action.add_argument("--send",action="store_true",help="Send today's and tomorrow's fixtures")
    action.add_argument("--demo",action="store_true",help="Example only, no internet")
    action.add_argument("--check",action="store_true",help="Check API and Discord access without posting")
    args=parser.parse_args()
    if args.check:
        sys.exit(check_connections())
    progress("=== Football Radar v2.3 ===")
    progress("[Pokretanje] Učitavam podešavanja ...")
    config=get_settings()
    tz=ZoneInfo(config["timezone"])
    current=datetime.now(tz)
    if args.demo:
        print("DEMO — izmišljeni raspored, bez mrežnih zahteva.")
        print_payload(demo(config,current,tz))
        return
    token, webhook=get_secrets()
    if not token:
        raise RadarError("Nedostaje FOOTBALL_DATA_TOKEN. Pokreni SETUP.bat ili dodaj GitHub secret.")
    bot_token, channel_id=get_bot_settings()
    bot_mode=bool(bot_token and valid_channel_id(channel_id))
    if args.send and (bot_token or channel_id) and not bot_mode:
        raise RadarError("Za event režim su potrebni Discord bot token i ID kanala.")
    if args.send and not bot_mode and not valid_webhook(webhook):
        raise RadarError("Nedostaje Discord bot token + ID kanala ili webhook URL. Pokreni SETUP.bat.")
    progress("[Rad] Preuzimam utakmice, tabele i formu. Ovo može potrajati.")
    matches,ratings,tables,forms,notes=collect(FootballAPI(token),current,tz,config)
    progress("[Rad] Rangiram utakmice ...")
    payload=render(matches,current,tz,config,ratings,tables,forms,notes)
    print_payload(payload)
    for note in notes:
        print("Napomena:",note)
    if args.send:
        if bot_mode:
            existing=known_events(bot_token,channel_id)
            for msg in render_event_messages(matches,current,tz,config,ratings,tables,forms,notes,existing):
                discord_bot_request(bot_token,f"/channels/{channel_id}/messages",msg,label="Discord – slanje poruke")
            print("\nObaveštenja sa event dugmadima poslata na Discord.")
        else:
            request_json(webhook,data=payload,label="Discord",retries=0)
            print("\nObaveštenje poslato na Discord (webhook režim, bez event dugmadi).")

if __name__=="__main__":
    try:
        main()
    except (RadarError, OSError, ValueError, KeyError) as e:
        # Avoid exposing credentials in tracebacks.
        print("Greška:", str(e) if isinstance(e,RadarError) else type(e).__name__, file=sys.stderr)
        sys.exit(1)
