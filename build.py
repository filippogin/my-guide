#!/usr/bin/env python3
"""Build a personal TV guide (XMLTV) holding only the channels you watch.

  python3 build.py                      build data.xml and data.xml.gz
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
                    r"|programmes coming soon|this is (tnt sports \d|ultra hd)|welcome to .*box office", re.I)


def norm(name):
    """'IT: Rai 1 FHD' and 'Rai1' both become 'rai1'. Keeps '+', so timeshift channels stay apart."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"^\s*[\[(|]?(it|ita|uk|gb|eng)\s*[\])|:-]+\s*", "", text)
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


def build(cfg, out):
    now = datetime.now(timezone.utc)
    earliest = now - timedelta(hours=cfg.get("keep_past_hours", 6))
    latest = now + timedelta(days=cfg.get("days", 7))
    wanted = cfg["channels"]
    if not wanted:
        sys.exit("No channels in config.json yet. Add the ones you watch and run this again.")
    done, seen, listed = {}, {}, {}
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
            continue
        # When several channels in a source share a name, take the one with the most programmes.
        for cid in sorted(progs, key=lambda c: -len(progs[c])):
            for i in matched[cid]:
                if i not in done:
                    done[i] = (chan[cid], progs[cid], source)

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
        channel, programmes, _ = done[i]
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
    p.add_argument("command", nargs="?", choices=["build", "search", "playlist"], default="build")
    p.add_argument("value", nargs="?")
    p.add_argument("--group")
    p.add_argument("--config", default=os.path.join(here, "config.json"))
    p.add_argument("--out", default=os.path.join(here, "public"))
    a = p.parse_args()
    if a.command != "build" and not a.value:
        p.error(f"{a.command} needs a value")
    if a.command == "playlist":
        return playlist(a.value, a.group)
    with open(a.config, encoding="utf-8") as f:
        cfg = json.load(f)
    search(cfg, a.value) if a.command == "search" else build(cfg, a.out)


if __name__ == "__main__":
    main()
