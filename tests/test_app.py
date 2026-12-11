"""Checks that run on every push, so a broken version never reaches Home Assistant's store.

Jellyfin is replaced by small fakes that answer like the real API.
"""
import asyncio
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import collector
import db
import images
import importer
import main
import progress
from config import Settings
from jellyfin import as_video, channel_id, in_video_folder, set_channel, to_item

T = 10_000_000


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


ENDPOINTS = [
    "meta", "now", "latest", "summary", "timeline?bucket=day", "timeline?bucket=week", "timeline?bucket=month",
    "top?kind=series", "top?kind=movies", "top?kind=people", "top?kind=channels", "top?kind=videos",
    "genres", "heatmap", "tech", "recent", "insights", "progress", "progress?user=u2", "compare", "wrapped",
    "detail?kind=series&key=ser0&start=0", "detail?kind=movie&key=mov2&start=0",
    "detail?kind=person&key=Ida%20Lund&start=0", f"detail?kind=channel&key={channel_id('Kodehjørnet')}&start=0", "export.csv",
]


@pytest.mark.parametrize("path", ENDPOINTS)
def test_endpoint_answers(client, path):
    r = client.get(f"/api/{path}")
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("rng", [0, 7, 30, 365])
def test_every_range_works_for_every_user(client, rng):
    start = 0 if not rng else int(datetime.now().timestamp()) - rng * 86400
    for user in ("", "u1", "u2"):
        for path in ("summary", "insights", "top?kind=series", "tech"):
            sep = "&" if "?" in path else "?"
            assert client.get(f"/api/{path}{sep}start={start}&user={user}").status_code == 200


def test_page_and_assets(client):
    assert "Videostatistik" in client.get("/").text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200


def test_summary_has_all_kinds(client):
    s = client.get("/api/summary?start=0").json()
    assert s["movies"] and s["episodes"] and s["videos"] and s["channels"]


def test_progress_lists_unseen_episodes(client):
    d = client.get("/api/detail?kind=series&key=ser0&start=0").json()
    assert d["progress"]["seen"] < d["progress"]["total"]
    assert any(not e["seen"] for e in d["list"])


# --- collector --------------------------------------------------------------

class FakeSessions:
    def __init__(self, playing, extra=None):
        self.playing, self.extra, self.pos, self.on, self.method = playing, extra or {}, 0, True, "DirectPlay"

    async def sessions(self):
        if not self.on:
            return []
        s = {"Id": "s", "UserId": "tu", "UserName": "Test", "Client": "Web", "DeviceName": "PC", "NowPlayingItem": self.playing,
             "PlayState": {"PositionTicks": int(self.pos * T), "PlayMethod": self.method}}
        if self.method == "Transcode":
            s["TranscodingInfo"] = {"IsVideoDirect": False, "TranscodeReasons": ["VideoCodecNotSupported"]}
        return [s]

    async def item(self, item_id, user_id):
        return self.extra.get(item_id, self.playing if item_id == self.playing["Id"] else None)

    async def image(self, item_id):
        return None


def run_play(fake, polls, transcode_at=None):
    c = collector.Collector(Settings(poll_interval=10), fake)
    now = [1_700_000_000.0]
    real = collector.time.time
    collector.time.time = lambda: now[0]
    try:
        async def go():
            for i in range(polls):
                fake.pos = i * 10
                if i == transcode_at:
                    fake.method = "Transcode"
                await c.poll()
                now[0] += 10
            fake.on = False
            await c.poll()
            await asyncio.sleep(0.05)
        asyncio.run(go())
    finally:
        collector.time.time = real


def test_collector_records_episode_with_series_data():
    ep = {"Id": "tep1", "Type": "Episode", "Name": "Pilot", "SeriesId": "tser1", "SeriesName": "Testserien",
          "ParentIndexNumber": 1, "IndexNumber": 1, "RunTimeTicks": 300 * T}
    series = {"Id": "tser1", "Genres": ["Drama"], "People": [{"Id": "a1", "Name": "Hovedrolle", "Type": "Actor"}]}
    run_play(FakeSessions(ep, {"tser1": series}), 31, transcode_at=10)
    play = db.query("SELECT * FROM plays WHERE item_id = 'tep1'")[0]
    assert play["counted"] and play["completed"] and play["play_method"] == "Transcode"
    item = db.query("SELECT * FROM items WHERE item_id = 'tep1'")[0]
    assert "Drama" in item["genres"] and "Hovedrolle" in item["people"]


def test_short_peek_is_not_stored():
    movie = {"Id": "tpeek", "Type": "Movie", "Name": "Trailer-agtig", "RunTimeTicks": 6000 * T}
    run_play(FakeSessions(movie), 4)
    assert not db.query("SELECT 1 FROM plays WHERE item_id = 'tpeek'")


def test_youtube_movie_becomes_channel_video():
    yt = {"Id": "tyt1", "Type": "Movie", "Name": "Repair", "RunTimeTicks": 300 * T, "ParentId": "tf1",
          "Path": "/mnt/Youtube/Buy it Fix it/Repair [FWFSQx4Q1Mo].webm", "Studios": [{"Name": "Buy it Fix it"}]}
    run_play(FakeSessions(yt, {"tf1": {"Id": "tf1", "Type": "Folder", "Name": "Buy it Fix it"}}), 31)
    item = db.query("SELECT * FROM items WHERE item_id = 'tyt1'")[0]
    assert item["type"] == "Video" and item["series_name"] == "Buy it Fix it"


def test_channel_sources_in_order():
    base = {"Id": "v", "Type": "Video", "Name": "x", "RunTimeTicks": 1}
    folder = {"Id": "f", "Type": "Folder", "Name": "Mappe"}
    library = {"Id": "l", "Type": "CollectionFolder", "Name": "YouTube"}

    def channel(raw, parent):
        return set_channel(to_item(raw), raw, parent)["series_name"]

    assert channel({**base, "ChannelId": "c", "ChannelName": "Plugin", "Studios": [{"Name": "S"}]}, folder) == "Plugin"
    assert channel({**base, "Studios": [{"Name": "Studio"}]}, folder) == "Studio"
    assert channel(base, folder) == "Mappe"
    assert channel(base, library) == "YouTube"


def test_same_channel_name_is_one_channel_whatever_the_source():
    """Regression: videos fetched before Jellyfin had read the .nfo were grouped by folder, later ones by
    <studio>, and "The Proper People" showed up as two channels."""
    folder = {"Id": "f9", "Type": "Folder", "Name": "The Proper People [UCabc12345]"}
    library = {"Id": "lib", "Type": "CollectionFolder", "Name": "YouTube"}
    no_studio = {"Id": "v1", "Type": "Video", "Name": "a", "RunTimeTicks": 1}
    with_studio = {**no_studio, "Id": "v2", "Studios": [{"Name": "The Proper People", "Id": "st1"}]}
    other_case = {**no_studio, "Id": "v3", "Studios": [{"Name": "the  proper people"}]}
    movie_in_yt = {"Id": "v4", "Type": "Movie", "Name": "b", "RunTimeTicks": 1,
                   "Path": "/mnt/Youtube/The Proper People/b.webm", "Studios": [{"Name": "The Proper People"}]}
    ids = {
        set_channel(to_item(no_studio), no_studio, folder)["series_id"],
        set_channel(to_item(with_studio), with_studio, library)["series_id"],
        set_channel(to_item(other_case), other_case, library)["series_id"],
        as_video(to_item(movie_in_yt), movie_in_yt, ["Youtube"])["series_id"],
    }
    assert len(ids) == 1
    assert set_channel(to_item(no_studio), no_studio, folder)["series_name"] == "The Proper People"
    assert set_channel(to_item(no_studio), no_studio, library)["series_id"] not in ids  # another channel


def test_existing_split_channels_are_merged_on_start():
    # rows as a database from before 0.4.1 has them: one channel under two ids
    for item_id, sid in (("tsplit1", "folder123"), ("tsplit2", "st456")):
        db.execute("INSERT INTO items (item_id, type, name, series_id, series_name) VALUES (?, 'Video', ?, ?, 'Kiun B')",
                   [item_id, item_id, sid])
    with db._lock:
        assert db.regroup_channels(db.connect()) == 2
        assert db.regroup_channels(db.connect()) == 0  # nothing left to do
        db.connect().commit()
    rows = db.query("SELECT DISTINCT series_id FROM items WHERE item_id IN ('tsplit1', 'tsplit2')")
    assert len(rows) == 1 and rows[0]["series_id"] == channel_id("Kiun B")


def test_video_folder_matching():
    assert in_video_folder(r"\\Nas\video\Youtube\Kanal\x.mkv", ["youtube"])
    assert not in_video_folder("/mnt/Film/YouTube Story/x.mkv", ["Youtube"])
    assert not in_video_folder("/mnt/Film/Youtube.mkv", ["Youtube"])
    assert in_video_folder("/data/media/yt/a/x.mkv", ["media/yt"])


# --- images -----------------------------------------------------------------

class FakeImages:
    def __init__(self):
        self.gone = False

    async def image(self, item_id):
        if self.gone:
            return None
        return type("R", (), {"content": b"img-" + item_id.encode(), "headers": {"content-type": "image/webp"}})()


def test_image_survives_deletion():
    fake = FakeImages()
    assert asyncio.run(images.get(fake, "timg1")).read_bytes() == b"img-timg1"
    fake.gone = True
    assert asyncio.run(images.get(fake, "timg1")).name == "timg1.webp"
    assert asyncio.run(images.get(None, "timg1")) is not None  # Jellyfin not configured at all


# --- import from Playback Reporting ---------------------------------------

class FakeReporting:
    rows = [
        {"DateCreated": "2024-03-01 20:15:33.1234567", "UserId": "tu", "ItemId": "timp1", "ItemType": "Movie",
         "ItemName": "Gammel film", "PlaybackMethod": "Transcode (v:h264 a:direct)", "ClientName": "Web",
         "DeviceName": "PC", "PlayDuration": "5000"},
        {"DateCreated": "2024-03-02T21:00:00.0000000Z", "UserId": "tu", "ItemId": "tgone", "ItemType": "Episode",
         "ItemName": "Slettet Serie - s02e05 - Finalen", "PlaybackMethod": "DirectPlay", "ClientName": "TV",
         "DeviceName": "TV", "PlayDuration": "2400"},
        {"DateCreated": "2024-03-03 20:00:00", "UserId": "tu", "ItemId": "timp1", "ItemType": "Movie",
         "ItemName": "Gammel film", "PlaybackMethod": "DirectPlay", "ClientName": "Web", "DeviceName": "PC",
         "PlayDuration": "15"},
    ]

    async def playback_reporting(self, sql):
        return self.rows

    async def users(self):
        return [{"Id": "tu", "Name": "Test"}]

    async def items(self, ids):
        known = {"timp1": {"Id": "timp1", "Type": "Movie", "Name": "Gammel film", "RunTimeTicks": 5400 * T}}
        return [known[i] for i in ids if i in known]

    async def image(self, item_id):
        return None


def test_import_is_idempotent_and_keeps_deleted_items():
    imp = importer.Importer(Settings(), FakeReporting())
    asyncio.run(imp.run())
    assert importer.status["error"] is None
    assert importer.status["imported"] == 2 and importer.status["skipped"] == 1  # the 15 s play is too short
    asyncio.run(imp.run())
    assert importer.status["imported"] == 0
    gone = db.query("SELECT * FROM items WHERE item_id = 'tgone'")[0]
    assert (gone["series_name"], gone["season_number"], gone["episode_number"]) == ("Slettet Serie", 2, 5)
    movie = db.query("SELECT * FROM plays WHERE item_id = 'timp1' AND source = 'playback_reporting'")[0]
    assert movie["play_method"] == "Transcode" and movie["video_codec"] == "h264"


def test_import_without_plugin():
    class NoPlugin(FakeReporting):
        async def playback_reporting(self, sql):
            return None
    asyncio.run(importer.Importer(Settings(), NoPlugin()).run())
    assert importer.status["available"] is False and importer.status["error"] is None


# --- series progress ------------------------------------------------------

class FakeEpisodes:
    async def episodes(self, series_id, user):
        if series_id != "tprog":
            return None
        ep = lambda i, s, e, **kw: {"Id": i, "ParentIndexNumber": s, "IndexNumber": e, "Name": f"E{e}",
                                    "RunTimeTicks": 1800 * T, "UserData": {"Played": False}, **kw}
        return [ep("tp0", 0, 1), ep("tp1", 1, 1), ep("tp2", 1, 2, UserData={"Played": user == "tu"}),
                ep("tp3", 1, 3), ep("tp4", 1, 4, LocationType="Virtual")]

    async def items(self, ids):
        return [{"Id": "tprog", "Name": "Fremdrift", "Status": "Continuing"}]


def test_progress_counts_jellyfin_marks_and_skips_specials():
    db.upsert_item({"item_id": "tp1", "type": "Episode", "name": "E1", "series_id": "tprog", "series_name": "Fremdrift",
                    "genres": [], "studios": [], "people": []})
    db.insert_play({"item_id": "tp1", "user_id": "tu", "user_name": "Test", "started_at": 1000, "ended_at": 2000,
                    "watched": 1800, "counted": 1, "completed": 1})
    asyncio.run(progress.Refresher(FakeEpisodes()).refresh_stale())
    p = progress.series_progress("tu", "tprog")[0]
    assert (p["seen"], p["total"]) == (2, 3)  # own play + Jellyfin mark; special and virtual left out
    assert p["next"]["key"] == "tp3"


# --- Home Assistant -----------------------------------------------------------

import ha  # noqa: E402


class FakeHA:
    def __init__(self):
        self.states, self.services, self.events = {}, [], []

    async def set_state(self, entity_id, state, attributes):
        self.states[entity_id] = (str(state), attributes)

    async def call_service(self, service, data):
        self.services.append((service, data))

    async def fire_event(self, event_type, data):
        self.events.append((event_type, data))


def test_sensors_are_published_and_only_resent_when_changed():
    fake = FakeHA()
    pub = ha.SensorPublisher(fake, None)
    assert asyncio.run(pub.publish()) == len(fake.states)
    for name in ("watch_time_today", "watch_time_week", "now_playing", "transcoding", "continue_watching", "last_watched"):
        assert f"{ha.PREFIX}_{name}" in fake.states, name
    assert f"{ha.PREFIX}_watch_time_today_christian" in fake.states  # one per user
    assert int(fake.states[f"{ha.PREFIX}_continue_watching"][0]) >= 1
    assert asyncio.run(pub.publish()) == 0  # nothing changed


def test_slug_handles_danish_letters():
    assert ha.slug("Gæst Øster Ål") == "gaest_oester_aal"


def _series(series_id, episodes, seen, when):
    db.execute("DELETE FROM series_episodes WHERE series_id = ?", [series_id])
    for i, item_id in enumerate(episodes, 1):
        db.execute("INSERT INTO series_episodes VALUES (?,?,?,?,?,?)", [item_id, series_id, 1, i, f"E{i}", 1800])
    for item_id in seen:
        db.insert_play({"item_id": item_id, "user_id": "tu", "user_name": "Test", "started_at": when, "ended_at": when + 1800,
                        "watched": 1800, "counted": 1, "completed": 1})


class FakeNewEpisodes:
    def __init__(self):
        self.items = []

    async def recent_episodes(self, limit=100):
        return self.items


def test_new_episode_of_followed_series_is_announced_once():
    long_ago = int(time.time()) - 400 * 86400
    _series("tfol", ["tf1", "tf2"], ["tf1", "tf2"], long_ago)          # caught up, a year ago
    _series("tnofol", ["tn1", "tn2", "tn3"], ["tn1"], long_ago)       # gave up after one episode
    db.execute("DELETE FROM meta WHERE key = 'new_episodes_since'")
    fake, jf = FakeHA(), FakeNewEpisodes()
    watcher = ha.EpisodeWatcher(fake, jf, "")
    jf.items = [{"Id": "told-before", "SeriesId": "tfol", "DateCreated": "2020-01-01T00:00:00.0000000Z"}]
    assert asyncio.run(watcher.check()) == 0  # first run only sets the starting point
    added = datetime.fromtimestamp(time.time() + 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
    jf.items = [
        {"Id": "tf3", "SeriesId": "tfol", "SeriesName": "Fulgt", "Name": "Ny", "ParentIndexNumber": 1, "IndexNumber": 3,
         "DateCreated": added},
        {"Id": "tn4", "SeriesId": "tnofol", "SeriesName": "Opgivet", "Name": "Ny", "ParentIndexNumber": 1,
         "IndexNumber": 4, "DateCreated": added},
    ]
    assert asyncio.run(watcher.check()) == 1
    (event, data), = fake.events
    assert event == ha.EVENT and data["series"] == "Fulgt" and data["users"] == ["Test"]
    assert data["episodes"][0]["episode"] == "S01E03"
    (service, payload), = fake.services
    assert service == "persistent_notification.create" and "Nyt afsnit af Fulgt" in payload["title"]
    assert asyncio.run(watcher.check()) == 0 and len(fake.events) == 1  # not twice


def test_notify_service_is_used_when_set():
    fake = FakeHA()
    asyncio.run(ha.EpisodeWatcher(fake, None, "mobile_app_telefon")._announce(
        "s", [{"Id": "x", "SeriesName": "Serie", "Name": "A", "ParentIndexNumber": 2, "IndexNumber": 1}], ["Test"]))
    assert fake.services[0][0] == "notify.mobile_app_telefon"


def test_boolean_options_can_be_turned_off(tmp_path, monkeypatch):
    import config
    (tmp_path / "options.json").write_text('{"ha_sensors": false, "notify_new_episodes": false}', encoding="utf-8")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    s = config.load_settings()
    assert s.ha_sensors is False and s.notify_new_episodes is False


def test_home_assistant_api_calls():
    import httpx
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.headers["Authorization"], request.content))
        return httpx.Response(401 if request.url.path.endswith("/forbidden") else 200, json={})

    client = ha.HomeAssistant("http://supervisor/core/api", "tok")
    client.client = httpx.AsyncClient(base_url="http://supervisor/core/api", transport=httpx.MockTransport(handler),
                                      headers={"Authorization": "Bearer tok"})

    async def go():
        await client.set_state("sensor.x", 5, {"unit_of_measurement": "min"})
        await client.call_service("notify.mobile_app_phone", {"message": "hej"})
        await client.fire_event(ha.EVENT, {"series": "S"})
        with pytest.raises(PermissionError):
            await client.call_service("notify.forbidden", {})
    asyncio.run(go())
    assert [s[1] for s in seen[:3]] == ["/core/api/states/sensor.x", "/core/api/services/notify/mobile_app_phone",
                                        f"/core/api/events/{ha.EVENT}"]
    assert all(s[2] == "Bearer tok" for s in seen)
    assert b'"state":"5"' in seen[0][3].replace(b" ", b"")


# --- channel table --------------------------------------------------------------

def _video(item_id, channel, youtube_id=None):
    it = {"item_id": item_id, "type": "Video", "name": item_id, "series_name": channel, "genres": [], "studios": [],
          "people": []}
    if youtube_id:
        it["channel_youtube_id"] = youtube_id
    db.upsert_item(it)
    return db.query("SELECT series_id, series_name FROM items WHERE item_id = ?", [item_id])[0]


def test_merged_channel_catches_later_videos_under_either_name(client):
    a = _video("tm1", "Jim's Garage")
    b = _video("tm2", "Jims Garage")
    assert a["series_id"] != b["series_id"]
    r = client.post(f"/api/channels/{b['series_id']}/merge", json={"into": a["series_id"]})
    assert r.status_code == 200, r.text
    assert _video("tm2", "Jims Garage") == a  # the old item, fetched again
    assert _video("tm3", "JIMS GARAGE") == a  # a new video under the merged-away name
    names = {c["name"]: c for c in client.get("/api/channels").json()}
    assert names["Jim's Garage"]["videos"] == 3 and "jims garage" in names["Jim's Garage"]["aliases"]


def test_renamed_channel_keeps_its_name_for_new_videos(client):
    old = _video("tr1", "Old Name Channel")
    assert client.post(f"/api/channels/{old['series_id']}/rename", json={"name": "Nyt Navn"}).status_code == 200
    assert _video("tr2", "Old Name Channel") == {"series_id": old["series_id"], "series_name": "Nyt Navn"}
    assert db.query("SELECT series_name FROM items WHERE item_id = 'tr1'")[0]["series_name"] == "Nyt Navn"
    d = client.get(f"/api/detail?kind=channel&key={old['series_id']}&start=0")  # no plays: 404 is fine
    assert d.status_code in (200, 404)


def test_rename_to_another_channels_name_is_refused(client):
    a, b = _video("tx1", "Kanal Alfa"), _video("tx2", "Kanal Beta")
    r = client.post(f"/api/channels/{b['series_id']}/rename", json={"name": "kanal alfa"})
    assert r.status_code == 400 and "Slå dem sammen" in r.json()["detail"]
    assert client.post(f"/api/channels/{a['series_id']}/merge", json={"into": a["series_id"]}).status_code == 400
    assert client.post("/api/channels/nope/merge", json={"into": a["series_id"]}).status_code == 400


def test_youtube_id_keeps_a_renamed_channel_together():
    first = _video("ty1", "Gammelt YT-navn", "UC" + "a" * 22)
    later = _video("ty2", "Helt Nyt YT-navn", "UC" + "a" * 22)
    assert first == later


def test_youtube_id_is_read_from_the_folder_name():
    raw = {"Id": "v", "Type": "Video", "Name": "x", "RunTimeTicks": 1}
    folder = {"Id": "f", "Type": "Folder", "Name": "Some Channel [UC" + "b" * 22 + "]"}
    v = set_channel(to_item(raw), raw, folder)
    assert v["channel_youtube_id"] == "UC" + "b" * 22 and v["series_name"] == "Some Channel"


def test_channel_overview_suggests_and_forgets_dismissed_pairs(client):
    a, b = _video("ts1", "CMsports"), _video("ts2", "CM4sports")
    o = client.get("/api/channel-overview?start=0").json()
    pair = next(s for s in o["suggestions"] if {s["keep"]["id"], s["merge"]["id"]} == {a["series_id"], b["series_id"]})
    r = client.post(f"/api/channels/{pair['merge']['id']}/not-same", json={"into": pair["keep"]["id"]})
    assert r.status_code == 200, r.text
    o = client.get("/api/channel-overview?start=0").json()
    assert not any({s["keep"]["id"], s["merge"]["id"]} == {a["series_id"], b["series_id"]} for s in o["suggestions"])
    assert any(c["id"] == a["series_id"] for c in o["channels"])
