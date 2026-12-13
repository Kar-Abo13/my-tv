#!/usr/bin/env python3
"""Rebuilds playlist.m3u and guide.xml from channels.json. Standard library only."""
import gzip, json, os, re, sys, urllib.request
from datetime import datetime, timedelta, timezone
import xml.etree.ElementTree as ET

STREAMS_API = "https://iptv-org.github.io/api/streams.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
NOW = datetime.now(timezone.utc)

def log(*a):
    print(*a, flush=True)

def http_get(url, headers=None, timeout=60, limit=None):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if r.status != 200:
            raise RuntimeError("HTTP %s" % r.status)
        return r.read(limit) if limit else r.read()

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default

def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()

def parse_time(s):
    s = (s or "").strip()
    try:
        return datetime.strptime(s, "%Y%m%d%H%M%S %z")
    except Exception:
        try:
            return datetime.strptime(s[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        except Exception:
            return None

def stream_ok(url, ua=None, ref=None):
    h = {}
    if ua:
        h["User-Agent"] = ua
    if ref:
        h["Referer"] = ref
    try:
        body = http_get(url, h, timeout=15, limit=4096).decode("utf-8", "ignore")
        return body.lstrip().startswith("#EXTM3U")
    except Exception:
        return False

def quality_score(q):
    m = re.match(r"(\d+)", q or "")
    n = int(m.group(1)) if m else 0
    return n if n <= 1080 else 0

def api_candidates(streams, iptv_id):
    if not iptv_id:
        return []
    found = [s for s in streams if s.get("channel") == iptv_id and s.get("url")]
    found.sort(key=lambda s: (bool(s.get("label")), -quality_score(s.get("quality"))))
    return [{"url": s["url"], "ua": s.get("user_agent"), "ref": s.get("referrer")} for s in found]

def pick_stream(cands, st):
    cur = next((c for c in cands if c["url"] == st.get("url")), cands[0])
    if stream_ok(cur["url"], cur.get("ua"), cur.get("ref")):
        return cur, 0, "confirmed"
    fails = st.get("fails", 0) + 1
    if fails >= 3:
        for c in cands:
            if c["url"] != cur["url"] and stream_ok(c["url"], c.get("ua"), c.get("ref")):
                return c, 0, "switched"
    return cur, fails, "unconfirmed (%d)" % fails

def find_match(aliases, index):
    for a in aliases:
        for n, el in index:
            if n == a:
                return el
    for a in aliases:
        for n, el in index:
            if n.startswith(a + " "):
                return el
    return None

def build_guide(channels, sources):
    got, chans, progs, names = {}, [], [], []
    horizon = NOW + timedelta(days=7)
    for src in sources:
        pending = [ch for ch in channels if ch["tvg_id"] not in got]
        if not pending:
            break
        try:
            data = http_get(src, timeout=120)
            if src.endswith(".gz") or data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            root = ET.fromstring(data)
        except Exception as e:
            log("guide source failed:", src, e)
            continue
        index = []
        for c in root.findall("channel"):
            cid = c.get("id", "")
            index.append((norm(cid), c))
            first = c.find("display-name")
            if first is not None:
                names.append("%s | %s | %s" % (src.rsplit("/", 1)[-1], cid, (first.text or "").strip()))
            for dn in c.findall("display-name"):
                index.append((norm(dn.text), c))
        mapping = {}
        for ch in pending:
            el = find_match([norm(a) for a in ch.get("epg_names", [])], index)
            if el is not None and el.get("id") not in mapping:
                mapping[el.get("id")] = ch
        for sid, ch in mapping.items():
            c = ET.Element("channel", {"id": ch["tvg_id"]})
            ET.SubElement(c, "display-name").text = ch["name"]
            chans.append(c)
            got[ch["tvg_id"]] = src
        for p in root.findall("programme"):
            ch = mapping.get(p.get("channel"))
            if ch is None:
                continue
            start, stop = parse_time(p.get("start")), parse_time(p.get("stop"))
            if stop and stop < NOW - timedelta(hours=12):
                continue
            if start and start > horizon:
                continue
            p.set("channel", ch["tvg_id"])
            progs.append(p)
    return chans, progs, got, names

def main():
    cfg = load_json("channels.json", None)
    if not cfg:
        sys.exit("channels.json is missing")
    channels = cfg["channels"]
    state = load_json("state.json", {})
    try:
        streams = json.loads(http_get(STREAMS_API, timeout=180))
    except Exception as e:
        log("could not load the iptv-org stream list:", e)
        streams = []

    repo = os.environ.get("GITHUB_REPOSITORY", "USER/REPO")
    guide_url = "https://raw.githubusercontent.com/%s/main/guide.xml" % repo
    lines = ['#EXTM3U x-tvg-url="%s"' % guide_url]
    new_state, report, problems, cand_lines = {}, [], [], []

    for ch in channels:
        name = ch["name"]
        cands = [{"url": u} for u in ch["streams"]] + api_candidates(streams, ch.get("iptv_id"))
        seen, unique = set(), []
        for c in cands:
            if c["url"] not in seen:
                seen.add(c["url"])
                unique.append(c)
        cfg_first = ch["streams"][0]
        cand_lines.append("== " + name)
        for c in unique:
            cand_lines.append("   %s %s" % ("[yours]" if c["url"] in ch["streams"] else "[iptv-org]", c["url"]))
        st = state.get(name, {})
        if st.get("cfg") != cfg_first:
            st = {}
        pick, fails, mode = pick_stream(unique, st)
        new_state[name] = {"url": pick["url"], "fails": fails, "cfg": cfg_first}
        report.append("%-22s %-16s %s" % (name, mode, pick["url"]))
        lines.append('#EXTINF:-1 tvg-id="%s" tvg-logo="%s" group-title="%s",%s'
                     % (ch["tvg_id"], ch.get("logo", ""), ch.get("group", ""), name))
        if pick.get("ua"):
            lines.append("#EXTVLCOPT:http-user-agent=" + pick["ua"])
        if pick.get("ref"):
            lines.append("#EXTVLCOPT:http-referrer=" + pick["ref"])
        lines.append(pick["url"])

    with open("playlist.m3u", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    chans, progs, got, names = build_guide(channels, cfg.get("epg_sources", []))
    if got:
        tv = ET.Element("tv", {"generator-info-name": "my-tv"})
        for e in chans + progs:
            tv.append(e)
        ET.ElementTree(tv).write("guide.xml", encoding="utf-8", xml_declaration=True)
    else:
        problems.append("Guide: no channel matched in any source, keeping the old guide")
    for ch in channels:
        report.append("guide: %-22s %s" % (ch["name"], "ok" if ch["tvg_id"] in got else "NO MATCH"))
    with open("guide-channels.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(sorted(set(names))) + "\n")

    with open("state.json", "w", encoding="utf-8") as f:
        json.dump(new_state, f, indent=2)
    with open("status.txt", "w", encoding="utf-8") as f:
        f.write("Last run: %s UTC\n" % NOW.strftime("%Y-%m-%d %H:%M"))
        f.write("\n".join(report) + "\n")
    with open("candidates.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(cand_lines) + "\n")
    log("\n".join(report))
    if problems:
        with open("problems.txt", "w", encoding="utf-8") as f:
            f.write("\n".join(problems) + "\n")

main()
