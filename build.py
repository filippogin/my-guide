#!/usr/bin/env python3
"""Build a personal TV guide (XMLTV) holding only the channels you watch.

  python3 build.py                      build data.xml and data.xml.gz
  python3 build.py events               refresh events.json, the list behind the numbered channels
  python3 build.py search "rai 1"       find a channel's name and id in the sources
  python3 build.py playlist list.m3u    print config entries for the channels in a playlist
                                            (add --group "Sport" to keep one group)

Settings are in config.json. Needs Python 3.9+ and nothing else.
"""
import argparse, copy, difflib, gzip, io, json, os, re, sys, unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

QUALITY = {"hd", "fhd", "uhd", "sd", "4k", "8k", "hevc", "h265", "h264", "1080p", "720p"}
# Entries the sources use to pad a channel that has nothing on. They are left out of the guide.
FILLER = re.compile(r"no (game|event) today|nessun evento|next game:|signing off|channel off air"
                    r"|programmes coming soon|end of transmission|no info available|no scheduled events|this is (tnt sports \d|ultra hd)|welcome to .*box office"
                    r"|^sendepause|^es folgt|momentan kein programm|^programminformation$", re.I)


def norm(name):
    """'IT: Rai 1 FHD' and 'Rai1' both become 'rai1'. Keeps '+', so timeshift channels stay apart."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"^\s*[\[(|]?(it|ita|uk|gb|eng|de|ger)\s*[\])|:-]+\s*", "", text)
    words = re.findall(r"[a-z0-9+]+", text)
    return "".join(w for w in words if w not in QUALITY) or "".join(words)


def parse_time(value):
    m = re.match(r"\s*(\d{12})(\d{2})?\s*([+-]\d{4})?", value or "")
    if not m:
        return None
    try:
        return datetime.strptime(m[1] + (m[2] or "00") + (m[3] or "+0000"), "%Y%m%d%H%M%S%z")
    except ValueError:
        return None


def open_source(source):
    """Return a readable stream for a URL or local file, unzipping .gz content."""
    if re.match(r"https?://", source):
        req = urllib.request.Request(source, headers={"User-Agent": "Mozilla/5.0 (my-guide)"})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
    else:
        with open(source, "rb") as f:
            data = f.read()
    if data[:2] == b"\x1f\x8b":
        return gzip.GzipFile(fileobj=io.BytesIO(data))
    return io.BytesIO(data)


def elements(source):
    """Yield the <channel> and <programme> elements of a source, freeing memory along the way."""
    root = None
    for event, el in ET.iterparse(open_source(source), events=("start", "end")):
        if root is None:
            root = el
        elif event == "end" and el.tag in ("channel", "programme"):
            yield el
            root.clear()


def display_names(channel):
    return [n.text.strip() for n in channel.findall("display-name") if n.text and n.text.strip()]


def slimmed(programmes):
    """Copy the programmes without pictures and minor details, which make up most of the file."""
    result = {}
    for start, p in programmes.items():
        result[start] = p = copy.deepcopy(p)
        for tag in ("icon", "date", "episode-num", "rating", "credits", "country"):
            for el in p.findall(tag):
                p.remove(el)
    return result


def with_subtitles(programmes):
    """Copy the programmes with the subtitle added to the title, for channels that name the match only there."""
    result = {}
    for start, p in programmes.items():
        result[start] = p = copy.deepcopy(p)
        title, subtitle = p.find("title"), p.find("sub-title")
        if title is not None and subtitle is not None and subtitle.text and subtitle.text not in (title.text or ""):
            title.text = f"{title.text}: {subtitle.text}"
            p.remove(subtitle)
    return result


def fill_gaps(programmes, now, latest, tz):
    """For match-only channels, announce the next match in the empty hours before it."""
    ends, previous = {}, now.replace(minute=0, second=0, microsecond=0)
    for start in sorted(programmes):
        p = programmes[start]
        if start > previous and start > now:
            title = f"Next: {p.findtext('title')} ({start.astimezone(tz):%a %d %b, %H:%M})"
            ends[previous] = (start, title)
        previous = max(previous, parse_time(p.get("stop")) or start)
    for start, (stop, title) in ends.items():
        el = ET.Element("programme", start=f"{start:%Y%m%d%H%M%S %z}", stop=f"{stop:%Y%m%d%H%M%S %z}")
        ET.SubElement(el, "title").text = title
        programmes[start] = el


def fetch_events(cfg, date, tz):
    offset = int(datetime(date.year, date.month, date.day, 12, tzinfo=tz).utcoffset().total_seconds() // 60)
    url = cfg["url"].format(date=date.isoformat(), offset=offset)
    result = []
    for t in json.load(open_source(url)).get("Tiles") or []:
        title = t.get("Title") or ""
        competition = (t.get("Competition") or {}).get("Title") or ""
        # These never get a number: always-on channels, multi-screen views, low-tier feeds,
        # second-language copies and studio shows.
        if (t.get("IsLinear") or t.get("IsMultiView") or t.get("FrameContract") in cfg.get("skip_contracts", [])
                or re.search(cfg.get("skip_titles", "$^"), f"{competition}: {title}")):
            continue
        result.append({"id": t.get("EventId") or t["Id"], "start": t["Start"], "end": t.get("End"),
                       "title": title.replace(" | ", ": "), "info": competition})
    return result


def iso(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def day_start(day, cfg, tz):
    return datetime(day.year, day.month, day.day, cfg["day_starts"], tzinfo=tz)


def current_day(cfg, now, tz):
    return (now.astimezone(tz) - timedelta(hours=cfg["day_starts"])).date()


def load_events(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def refresh_events(cfg, path):
    """Download the event lists for today and the next two days into events.json.

    An event withdrawn after its day began stays listed, so the numbers after it don't shift.
    """
    ev, tz = cfg["numbered"], ZoneInfo(cfg.get("timezone", "Europe/Rome"))
    today = current_day(ev, datetime.now(timezone.utc), tz)
    old = load_events(path)
    fetched = [e for n in range(4) for e in fetch_events(ev, today + timedelta(days=n), tz)]
    yesterday = (today - timedelta(days=1)).isoformat()
    result = {yesterday: old[yesterday]} if yesterday in old else {}
    for n in range(3):
        day = today + timedelta(days=n)
        first, last = day_start(day, ev, tz), day_start(day + timedelta(days=1), ev, tz)
        listing = {e["id"]: e for e in old.get(day.isoformat(), [])} if n == 0 else {}
        listing.update((e["id"], e) for e in fetched if first <= iso(e["start"]) < last)
        result[day.isoformat()] = sorted(listing.values(), key=lambda e: e["start"])
        print(day, len(result[day.isoformat()]), "events")
    if not result[today.isoformat()] and not result[(today + timedelta(days=1)).isoformat()]:
        sys.exit("ERROR: no events found. The previous list was left as it was.")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(path + ".tmp", path)


def numbered_events(cfg, path):
    """Return {number: {start: programme}}. Numbers follow start time, restart each morning and wrap."""
    numbers = {}
    for events in load_events(path).values():
        for k, e in enumerate(events):
            start = iso(e["start"])
            stop = iso(e["end"]) if e.get("end") else start + timedelta(hours=3)
            el = ET.Element("programme", start=f"{start:%Y%m%d%H%M%S %z}", stop=f"{stop:%Y%m%d%H%M%S %z}")
            ET.SubElement(el, "title").text = e["title"]
            ET.SubElement(el, "desc").text = e["info"]
            numbers.setdefault(k % cfg["count"] + 1, {})[start] = el
    for programmes in numbers.values():
        starts = sorted(programmes)
        for a, b in zip(starts, starts[1:]):
            if parse_time(programmes[a].get("stop")) > b:
                programmes[a].set("stop", f"{b:%Y%m%d%H%M%S %z}")
    return numbers


def published(path, earliest):
    """Read the programmes of the last published guide that are still to come, by channel id."""
    result = {}
    try:
        for el in elements(path):
            if el.tag == "programme" and not re.match(r"Next: ", el.findtext("title") or ""):
                if parse_time(el.get("stop")) > earliest:
                    result.setdefault(el.get("channel"), {})[parse_time(el.get("start"))] = copy.deepcopy(el)
    except (OSError, ET.ParseError, EOFError) as e:
        print(f"WARNING: could not read the last guide: {e}", file=sys.stderr)
    return result


COMMON = set("city united town live real club football league premier highlights match mini".split())


def sides(text):
    """The telling words of both teams in 'A vs B', 'A v B' or 'A - B', or None."""
    m = re.match(r"(?:.*: )?(.+?) (?:vs?\.?|-) (.+)", text or "")
    if m:
        a, b = ({w for w in re.findall(r"[^\W\d_]{4,}", x.lower()) if w not in COMMON} for x in m.groups())
        return (a, b) if a and b else None


def short(title):
    return re.sub(r"\W+", "", re.sub(r"\(.*?\)| - .*", "", title or "").lower())[:26]


def right_shift(programmes, hours, fixtures, last):
    """Find how many hours a source is off, for sources that get the time or even the day wrong.

    Every entry votes for a shift when it lands on the same title in the last guide, or on the same
    fixture on another channel. Returns None when the votes don't clearly agree.
    """
    known = {(short(p.findtext("title")), t) for t, p in last.items()}
    votes = {}
    for h in hours:
        votes[h] = 0
        for start, p in programmes.items():
            at, title = start + timedelta(hours=h), p.findtext("title")
            teams = sides(title)
            votes[h] += (len(short(title)) > 5 and (short(title), at) in known) or bool(teams and any(
                abs(at - t) <= timedelta(minutes=20) and teams[0] & words and teams[1] & words
                for t, words in fixtures))
    best, second = sorted(votes, key=votes.get, reverse=True)[:2]
    return best if votes[best] >= 2 and votes[best] >= 3 * votes[second] else None


def shifted(programmes, hours):
    result = {}
    for start, p in programmes.items():
        p = copy.deepcopy(p)
        for key in ("start", "stop"):
            if parse_time(p.get(key)):
                p.set(key, f"{parse_time(p.get(key)) + timedelta(hours=hours):%Y%m%d%H%M%S %z}")
        result[start + timedelta(hours=hours)] = p
    return result


def build(cfg, out):
    now = datetime.now(timezone.utc)
    earliest = now - timedelta(hours=cfg.get("keep_past_hours", 6))
    latest = now + timedelta(days=cfg.get("days", 7))
    wanted = cfg["channels"]
    if not wanted:
        sys.exit("No channels in config.json yet. Add the ones you watch and run this again.")
    done, seen, listed = {}, {}, {}
    skipped = set()
    last = published(os.path.join(out, "data.xml"), earliest)
    tz = ZoneInfo(cfg.get("timezone", "Europe/Rome"))

    for src in cfg["sources"]:
        source = src["url"]
        missing = [i for i in range(len(wanted)) if i not in done
                   and wanted[i].get("country", src["country"]) == src["country"]]
        if not missing:
            continue
        by_id, by_name = {}, {}
        for i in missing:
            if wanted[i].get("source_ids"):
                for sid in wanted[i]["source_ids"]:
                    by_id.setdefault(sid.lower(), []).append(i)
            else:
                by_name.setdefault(norm(wanted[i]["name"]), []).append(i)
        chan, matched, progs = {}, {}, {}
        try:
            for el in elements(source):
                if el.tag == "channel":
                    cid, names = el.get("id", ""), display_names(el)
                    for n in names:
                        seen.setdefault(norm(n), n)
                    hits = set(by_id.get(cid.lower(), []))
                    for n in names:
                        hits.update(by_name.get(norm(n), []))
                    if hits:
                        chan[cid], matched[cid] = copy.deepcopy(el), hits
                        for i in hits:
                            listed.setdefault(i, chan[cid])
                elif el.get("channel") in matched and not FILLER.search(el.findtext("title") or ""):
                    start, stop = parse_time(el.get("start")), parse_time(el.get("stop"))
                    if start and start < latest and (stop or start) > earliest:
                        progs.setdefault(el.get("channel"), {})[start] = copy.deepcopy(el)
        except (OSError, ET.ParseError, EOFError) as e:
            print(f"WARNING: skipped {source}: {e}", file=sys.stderr)
            skipped.add(src["country"])
            continue
        if src.get("shifts"):
            fixtures = [(t, set(re.findall(r"[^\W\d_]{4,}", text.lower())) - COMMON)
                        for _, programmes, _ in done.values() for t, p in programmes.items()
                        for text in [f"{p.findtext('title')} {p.findtext('sub-title') or ''}"]
                        if sides(p.findtext("title")) or sides(p.findtext("sub-title"))]
            for cid in list(progs):
                before = last.get(wanted[min(matched[cid])].get("tvg_id"), {})
                hours = right_shift(progs[cid], src["shifts"], fixtures, before)
                print(f"SHIFT    {cid}: {hours}")
                if hours is None:
                    del progs[cid]
                else:
                    progs[cid] = {t: p for t, p in shifted(progs[cid], hours).items()
                                  if parse_time(p.get("stop")) > earliest}
        # When several channels in a source share a name, take the one with the most programmes.
        for cid in sorted(progs, key=lambda c: -len(progs[c])):
            for i in matched[cid]:
                if i not in done:
                    done[i] = (chan[cid], progs[cid], source)

    # When a source is down, keep what the last guide already had for its channels.
    if skipped:
        for i, w in enumerate(wanted):
            if i not in done and w.get("country") in skipped and last.get(w.get("tvg_id")):
                channel = listed.get(i, ET.Element("channel", id=w["tvg_id"]))
                done[i] = (channel, last[w["tvg_id"]], "last guide")

    if cfg.get("numbered"):
        try:
            numbers = numbered_events(cfg["numbered"], cfg["state_path"])
        except (OSError, ValueError, KeyError) as e:
            print(f"WARNING: skipped the numbered events: {e!r}", file=sys.stderr)
            numbers = {}
        for i, w in enumerate(wanted):
            programmes = {s: p for s, p in numbers.get(w.get("number"), {}).items()
                          if parse_time(p.get("stop")) > earliest}
            if programmes:
                done[i] = (listed.get(i, ET.Element("channel", id=w["tvg_id"])), programmes, "events")

    with_programmes = len(done)
    if not done:
        sys.exit("ERROR: no programmes found for any channel. The previous guide was left as it was.")

    # Known channels with nothing scheduled stay in the guide, empty, so the app keeps its link to them.
    for i, channel in listed.items():
        done.setdefault(i, (channel, {}, ""))

    tv = ET.Element("tv", {"generator-info-name": "my-guide"})
    entries, used = [], set()
    for i, w in enumerate(wanted):
        if i not in done:
            continue
        channel, programmes, origin = done[i]
        if w.get("country") in cfg.get("slim_countries", []):
            programmes = slimmed(programmes)
        if w.get("subtitle_in_title") and origin != "last guide":
            programmes = with_subtitles(programmes)
        if w.get("matches_only"):
            fill_gaps(programmes, now, latest, tz)
        icon = w.get("logo") or next((x.get("src") for x in channel.findall("icon")), None)
        out_id = w.get("tvg_id") or channel.get("id")
        if out_id in used:
            continue
        used.add(out_id)
        entries.append((out_id, programmes))
        c = ET.SubElement(tv, "channel", id=out_id)
        for n in dict.fromkeys([w["name"], *w.get("aliases", [])]):
            ET.SubElement(c, "display-name").text = n
        if icon:
            ET.SubElement(c, "icon", src=icon)
        # Channels without an id in the playlist can only be linked by their exact name,
        # and some players read just the first name of an entry. Give each name its own entry.
        for k, exact in enumerate(w.get("exact_names", []), 1):
            entries.append((f"{out_id}.{k}", programmes))
            c = ET.SubElement(tv, "channel", id=f"{out_id}.{k}")
            ET.SubElement(c, "display-name").text = exact
            if icon:
                ET.SubElement(c, "icon", src=icon)
    for out_id, programmes in entries:
        for start in sorted(programmes):
            p = copy.deepcopy(programmes[start])
            p.set("channel", out_id)
            p.tail = None
            tv.append(p)
    ET.indent(tv)
    data = ET.tostring(tv, encoding="utf-8", xml_declaration=True)
    os.makedirs(out, exist_ok=True)
    for name, body in (("data.xml", data), ("data.xml.gz", gzip.compress(data, mtime=0))):
        path = os.path.join(out, name)
        with open(path + ".tmp", "wb") as f:
            f.write(body)
        os.replace(path + ".tmp", path)

    for i, w in enumerate(wanted):
        if i in done:
            count = len(done[i][1])
            print(f"OK       {w['name']}: {count} entries" if count else f"EMPTY    {w['name']}: nothing scheduled now")
        else:
            near = difflib.get_close_matches(norm(w["name"]), seen, n=3, cutoff=0.6)
            hint = f" Similar names: {', '.join(seen[n] for n in near)}" if near else ""
            print(f"MISSING  {w['name']}.{hint}")
    print(f"\n{with_programmes} of {len(wanted)} channels have programmes, written to {os.path.join(out, 'data.xml')}")


def search(cfg, text):
    for src in cfg["sources"]:
        source = src["url"]
        print(f"{src['country']}  {source}")
        try:
            for el in elements(source):
                if el.tag == "channel" and norm(text) in norm(" ".join(display_names(el)) + el.get("id", "")):
                    print(f"  {' / '.join(display_names(el))}   source_id: {el.get('id')}")
        except (OSError, ET.ParseError, EOFError) as e:
            print(f"  WARNING: could not read it: {e}")


def playlist(path, group):
    """Print names and ids only. Stream addresses often contain your login, so they are never printed."""
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = [l.strip() for l in f if l.startswith("#EXTINF")]
    result = []
    for line in lines:
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', line))
        if group and group.lower() not in attrs.get("group-title", "").lower():
            continue
        name = re.sub(r'[\w-]+="[^"]*"', "", line).partition(",")[2].strip()
        entry = {"name": name or attrs.get("tvg-name", "")}
        if attrs.get("tvg-id"):
            entry["tvg_id"] = attrs["tvg-id"]
        result.append(entry)
    print(json.dumps(result, indent=2, ensure_ascii=False))


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", nargs="?", choices=["build", "events", "search", "playlist"], default="build")
    p.add_argument("value", nargs="?")
    p.add_argument("--group")
    p.add_argument("--config", default=os.path.join(here, "config.json"))
    p.add_argument("--out", default=os.path.join(here, "public"))
    a = p.parse_args()
    if a.command in ("search", "playlist") and not a.value:
        p.error(f"{a.command} needs a value")
    if a.command == "playlist":
        return playlist(a.value, a.group)
    with open(a.config, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["state_path"] = os.path.join(os.path.dirname(os.path.abspath(a.config)), "events.json")
    if a.command == "events":
        return refresh_events(cfg, cfg["state_path"])
    search(cfg, a.value) if a.command == "search" else build(cfg, a.out)


if __name__ == "__main__":
    main()
