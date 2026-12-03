import copy
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from desktop.adapter import Adapter, DesktopError
from desktop.media import canonical_url, legacy_media_key, media_key, normalize_formats, public_formats
from desktop.results import ResultCatalog
from desktop.session import Session


def test_canonical_douyin_modal_short_and_source_identity():
    assert canonical_url("https://www.douyin.com/video/111/search/test?aid=2abc&modal_id=222") == "https://www.douyin.com/video/222"
    assert canonical_url("https://www.douyin.com/search/test?modal_id=222") == "https://www.douyin.com/video/222"
    assert canonical_url("https://www.douyin.com.evil.test/video/111?modal_id=222").startswith("https://www.douyin.com.evil.test/")
    assert canonical_url("https://youtu.be/example?t=30") == "https://www.youtube.com/watch?v=example"
    first = SimpleNamespace(source="PVVideoClient", title="2026-10-25-02-10-59 PVVideoClient-unknowtitle",
        identifier="2026-10-25-02-10-59 PVVideoClient-unknowtitle", _desktop_url="https://www.douyin.com/video/222", _desktop_single=True)
    second = copy.deepcopy(first)
    second.source, second.title, second.identifier = "DouyinVideoClient", "真实标题", "222"
    assert media_key(first) == media_key(second)


def test_format_resources_refresh_without_exposing_signed_urls():
    resources = [{"format_id": "high", "url": "https://cdn.test/a?signature=old", "width": 1080, "height": 1920, "ext": "mp4"},
        {"format_id": "low", "url": "https://cdn.test/b", "width": 720, "height": 1280, "ext": "mp4"}]
    formats = normalize_formats(resources)
    assert [f["label"] for f in formats] == ["1080p-MP4", "720p-MP4"]
    refreshed = normalize_formats([{**r, "url": "https://other.test/new?signature=new"} for r in reversed(resources)])
    assert [f["id"] for f in formats] == [f["id"] for f in refreshed]
    public = json.dumps(public_formats(formats))
    assert "signature" not in public and "cdn.test" not in public and '"url"' not in public


def test_intermediate_generation_jobs_are_not_download_options(tmp_path):
    adapter = Adapter(tmp_path, common=False)
    raw = {"api": {"mediaItems": [{"type": "video", "mediaQuality": "1080p", "mediaUrl": "https://jobs.test/high"},
        {"type": "video", "mediaQuality": "720p", "mediaUrl": "https://jobs.test/low"}]}}
    info = adapter.new_info(source="YouTubeVideoClient", title="真实视频标题", identifier="video-id", raw_data=raw,
        download_url="https://cdn.test/actual.mp4")
    adapter.parser.deadline = 0
    adapter.parser.enrich([info], "https://www.youtube.com/watch?v=video-id")
    formats = info._desktop_formats
    assert len(formats) == 1
    assert formats[0]["url"] == "https://cdn.test/actual.mp4"


@pytest.mark.parametrize(("url", "use_cached_title"), [
    ("https://douyin.com/video/123", True),
    ("https://www.douyin.com/video/123", True),
    ("https://v.douyin.com/short", True),
    ("https://WWW.DOUYIN.COM:443/video/123", True),
    ("https://www.douyin.com./video/123", True),
    ("https://www.douyin.com.example.test/video/123", False),
    ("https://notdouyin.com/video/123", False),
    ("https://example.test/douyin.com/video/123", False),
    ("https://example.test/?next=https://www.douyin.com/video/123", False),
    ("https://douyin.com@example.test/video/123", False),
    ("https://example.test/#douyin.com", False),
    ("https://example.test/video/123", False),
])
def test_title_fallback_uses_cached_html_only_for_douyin_hosts(tmp_path, monkeypatch, url, use_cached_title):
    adapter = Adapter(tmp_path, common=False)
    info = adapter.new_info(source="WebMediaGrabber", title="", identifier="asset", raw_data={},
        download_url="https://cdn.test/sample.mp4")
    info._desktop_formats = [{"resolution": 720}]
    parser = adapter.parser
    parser.deadline = time.monotonic() + 30
    parser.page_html = '<meta property="og:title" content="Cached title">'
    requested_urls = []

    def get_page(requested_url, **kwargs):
        requested_urls.append(requested_url)
        return SimpleNamespace(text='<meta property="og:title" content="Fetched title">')

    monkeypatch.setattr(parser, "get", get_page)
    parser.enrich([info], url)

    assert info.title == ("Cached title" if use_cached_title else "Fetched title")
    assert requested_urls == ([] if use_cached_title else [url])


def test_cache_expires_evicts_and_reuses_opaque_objects(tmp_path, monkeypatch):
    import desktop.adapter
    now, calls = [0], []
    opaque = SimpleNamespace(identifier="asset", title="Title", source="fixture")
    class FakeAdapter:
        def __init__(self, output, report, common=True):
            pass
        def parse(self, url):
            calls.append(url)
            return [opaque]
        def summary(self, infos):
            assert infos[0] is opaque
            return {"items": []}
        def download(self, infos, *args):
            assert infos[0] is opaque
            return {"status": "done", "files": [{"kind": "video", "item_key": media_key(opaque)}], "errors": []}
    monkeypatch.setattr(desktop.adapter, "Adapter", FakeAdapter)
    session = Session(capacity=2, clock=lambda: now[0])
    command = {"action": "parse", "url": "https://example.test/a", "output": str(tmp_path)}
    events = []
    report = lambda event, **values: events.append({"event": event, **values})
    assert not session.execute(command, report)["cache_hit"]
    session.execute({**command, "action": "download", "options": {"video": True}}, report)
    assert len(calls) == 1
    assert next(e for e in reversed(events) if e["event"] == "parsed")["cache_hit"]
    now[0] = 601
    session.execute(command, report)
    assert len(calls) == 2
    for name in ("b", "c"):
        session.execute({**command, "url": "https://example.test/" + name}, report)
    session.execute(command, report)
    assert calls.count(command["url"]) == 3


def test_format_selection_is_part_of_the_download_record():
    catalog = ResultCatalog()
    formats = public_formats(normalize_formats([{"id": "high", "url": "https://cdn.test/high", "height": 1080},
        {"id": "low", "url": "https://cdn.test/low", "height": 720}]))
    rows = catalog.replace_summary("https://example.test/a", [{"index": 0, "item_key": "asset", "title": "视频标题", "formats": formats}])
    row = rows[0]
    row["format_id"] = formats[1]["id"]
    plan = catalog.plan([row])[0]
    assert plan["format_ids"] == {"asset": formats[1]["id"]}
    catalog.replace_summary(row["url"], [{"index": 0, "item_key": "asset", "title": "新标题", "formats": formats}])
    assert catalog.rows[0]["format_id"] == formats[1]["id"]
    job = {"id": "job", "status": "done", "result_ids": [catalog.rows[0]["id"]],
        "files": [{"kind": "video", "item_key": "asset", "format_id": formats[0]["id"], "path": "high.mp4"}]}
    catalog.link_job(job)
    catalog.sync_job(job)
    assert catalog.rows[0]["status"] != "done"


def test_expired_cached_video_refresh_keeps_already_saved_cover(tmp_path, monkeypatch):
    import desktop.adapter
    calls, requested = [], []
    class FakeAdapter:
        def __init__(self, *args, **kwargs):
            pass
        def parse(self, url):
            calls.append(url)
            return [SimpleNamespace(identifier="asset", title="Title", source="fixture")]
        def summary(self, infos):
            return {"items": []}
        def download(self, infos, options, *args):
            requested.append(options.copy())
            if len(calls) == 1:
                return {"status": "partial", "files": [{"kind": "cover", "path": "cover.jpg", "item_key": media_key(infos[0])}], "errors": ["视频：地址失效"]}
            return {"status": "done", "files": [{"kind": "video", "path": "video.mp4", "item_key": media_key(infos[0])}], "errors": []}
    monkeypatch.setattr(desktop.adapter, "Adapter", FakeAdapter)
    session = Session()
    command = {"action": "parse", "url": "https://example.test/a", "output": str(tmp_path)}
    report = lambda *args, **kwargs: None
    session.execute(command, report)
    result = session.execute({**command, "action": "download", "options": {"video": True, "cover": True}}, report)
    assert len(calls) == 2
    assert result["status"] == "done"
    assert [f["kind"] for f in result["files"]] == ["cover", "video"]
    assert requested[-1] == {"video": True, "cover": False}


def test_video_and_separate_audio_are_fetched_once(tmp_path, media_server, monkeypatch):
    server, _ = media_server
    adapter = Adapter(tmp_path, common=False)
    infos = adapter.parse(server + "/sample.mp4")
    infos[0].audio_download_url = server + "/audio.m4a"
    infos[0].audio_ext = "m4a"
    # Model DASH: a separate audio track belongs to a video-only resource.
    infos[0]._desktop_formats[0]["has_audio"] = False
    original, calls = adapter.fetch_media, []
    def fetch(info, target, audio_only=False):
        if audio_only:
            calls.append(info.audio_download_url)
        return original(info, target, audio_only)
    monkeypatch.setattr(adapter, "fetch_media", fetch)
    result = adapter.download(infos, {"video": True, "audio": True})
    assert result["status"] == "done", result["errors"]
    assert len(calls) == 1
    assert {f["kind"] for f in result["files"]} == {"video", "audio"}


def test_legacy_part_selection_survives_reordering(tmp_path, media_server, monkeypatch):
    import desktop.adapter
    server, _ = media_server
    adapter = Adapter(tmp_path, common=False)
    first = adapter.parse(server + "/sample.mp4")[0]
    first.identifier, first.title = "part-one", "第一部分"
    second = copy.deepcopy(first)
    second.identifier, second.title = "part-two", "第二部分"
    old_key = legacy_media_key(second, 1)
    monkeypatch.setattr(adapter, "parse", lambda url: [second, first])
    monkeypatch.setattr(desktop.adapter, "Adapter", lambda *args, **kwargs: adapter)
    command = {"action": "download", "url": server + "/sample.mp4", "output": str(tmp_path), "common": False,
        "identity_version": 1, "item_keys": [old_key], "indices": [1], "options": {"video": True}}
    session = Session()
    result = session.execute(command, lambda *args, **kwargs: None)
    assert result["status"] == "done", result["errors"]
    assert Path(result["files"][0]["path"]).stem == "第二部分"
    with pytest.raises(DesktopError, match="重新提取"):
        session.execute({**command, "item_keys": ["ambiguous-old-key"]}, lambda *args, **kwargs: None)


@pytest.fixture(scope="module")
def variant_server(media_server):
    server, directory = media_server
    for name, size in (("low", "320:180"), ("high", "640:360")):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(directory / "sample.mp4"),
            "-vf", "scale=" + size, "-r", "25", "-c:v", "mpeg2video", "-c:a", "aac", "-f", "hls", "-hls_time", "1",
            str(directory / (name + ".m3u8"))], check=True, capture_output=True)
    (directory / "master.m3u8").write_text("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\nhigh.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=320x180\nlow.m3u8\n")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(directory / "sample.mp4"),
        "-map", "0:v", "-map", "0:v", "-map", "0:a", "-s:v:0", "320x180", "-s:v:1", "640x360", "-c:v", "mpeg4",
        "-b:v:0", "300k", "-b:v:1", "800k", "-c:a", "aac", "-f", "dash", (directory / "manifest.mpd").as_posix()], check=True, capture_output=True)
    return server, directory


@pytest.mark.parametrize("path", ["master.m3u8", "manifest.mpd"])
def test_real_selected_hls_and_dash_resolution(tmp_path, variant_server, path):
    server, _ = variant_server
    adapter = Adapter(tmp_path, common=False)
    infos = adapter.parse(server + "/" + path)
    item = adapter.summary(infos)["items"][0]
    assert [f["resolution"] for f in item["formats"]] == [360, 180]
    selected = item["formats"][1]["id"]
    result = adapter.download(infos, {"video": True}, item_keys=[item["item_key"]], format_ids={item["item_key"]: selected})
    assert result["status"] == "done", result["errors"]
    output = Path(result["files"][0]["path"])
    probe = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)]))
    video = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (320, 180)
    assert any(s["codec_type"] == "audio" for s in probe["streams"])
    assert result["files"][0]["format_id"] == selected
    with pytest.raises(DesktopError, match="画质"):
        adapter.download(infos, {"video": True}, format_ids={item["item_key"]: "expired-format"})


@pytest.mark.parametrize("second_video_succeeds", [True, False])
def test_cached_parts_retry_only_missing_files(tmp_path, media_server, monkeypatch, second_video_succeeds):
    url = media_server[0] + "/sample.mp4"
    adapter = Adapter(tmp_path, common=False)
    first = adapter.parse(url)[0]
    second = copy.deepcopy(first)
    first.identifier, second.identifier = "part-1", "part-2"
    second.audio_download_url = first.audio_download_url = media_server[0] + "/audio.m4a"
    first.audio_ext = second.audio_ext = "m4a"
    second._desktop_formats[0]["has_audio"] = False
    keys = [media_key(first), media_key(second)]
    formats = {key: first._desktop_formats[0]["id"] for key in keys}
    parses = iter(([first, second], [second, first]))
    monkeypatch.setattr(adapter, "parse", lambda url: next(parses))
    session = Session()
    session.adapters[False] = adapter
    command = dict(action="parse", common=False, url=url, output=str(tmp_path))
    events = []
    report = lambda event, **values: events.append((event, values))
    session.execute(command, report)

    download = adapter.download
    calls = []
    def track(infos, options, indices, item_keys, format_ids, **kwargs):
        calls.append((item_keys, {k for k in options if options[k]}, format_ids))
        return download(infos, options, indices, item_keys, format_ids, **kwargs)
    monkeypatch.setattr(adapter, "download", track)
    fetch = adapter.fetch_media
    def expired(info, target, audio_only=False):
        if info.identifier == "part-2" and (len(calls) == 1 or (not audio_only and not second_video_succeeds)):
            raise DesktopError("expired")
        return fetch(info, target, audio_only)
    monkeypatch.setattr(adapter, "fetch_media", expired)
    result = session.execute(dict(command, action="download", options={"video": True, "audio": True},
                                  indices=[0, 1], format_ids=formats, save_mode="by_work"), report)
    assert calls[1:] == [([keys[1]], {"audio", "video"}, formats)]
    assert result["status"] == ("done" if second_video_succeeds else "partial"), result["errors"]
    pairs = [(f["item_key"], f["kind"]) for f in result["files"]]
    expected = [(keys[0], "video"), (keys[0], "audio"), (keys[1], "audio")]
    if second_video_succeeds:
        expected.append((keys[1], "video"))
    assert sorted(pairs) == sorted(expected)
    assert all(Path(f["path"]).stat().st_size for f in result["files"])
    assert all(f["format_id"] == formats[f["item_key"]] for f in result["files"] if f["kind"] == "video")
    folders = [v["folder"] for e, v in events if e == "destination" and v["item_key"] == keys[1]]
    assert len(folders) == 2 and folders[0] == folders[1]
    adapter.close()
