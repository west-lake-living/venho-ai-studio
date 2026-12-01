from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import yaml

from growth_engine.adapters.outbound.legacy.generator_adapter import LegacyGeneratorAdapter, _topic_key
from growth_engine.adapters.outbound.legacy.topic_ideas import SeasonalTopicIdeas
from growth_engine.application.dto import DraftRequest

REPO_ROOT = Path(__file__).resolve().parents[4]
CONFIG = REPO_ROOT / "config/projects"
FRIDAY = int(datetime(2026, 12, 18, 2, tzinfo=timezone.utc).timestamp() * 1000)
LANE = {"id": "west_lake_life", "name": "Ho Tay dau tuan", "topics": ["ho tay", "chao tuan moi"]}


class Client:
    def __init__(self, *ideas: str) -> None:
        self.ideas, self.sent = list(ideas), []

    def __call__(self, **kwargs) -> str:
        self.sent.append(json.loads(kwargs["contents"]))
        return json.dumps(self.ideas)


def _ideas(client, recent=(), config_root=CONFIG):
    return SeasonalTopicIdeas(config_root=config_root, client_fn=client).ideas(
        project="venho_hotel", lane=LANE, at_ms=FRIDAY, recent_topic_keys=recent, tone_examples=LANE["topics"]
    )


def test_request_names_season_and_day_without_the_lane_weekday():
    client = Client("Cốc cà phê nóng nhìn sương mù tan trên hồ")
    assert _ideas(client) == ["Cốc cà phê nóng nhìn sương mù tan trên hồ"]
    sent = client.sent[0]
    assert sent["post_date"] == "2026-12-18" and "đông về và áo ấm" in sent["seasonal_hooks_this_month"]
    assert "thứ Sáu" in sent["lane"] and "dau tuan" not in sent["lane"]
    assert sent["tone_examples"] == ["ho tay"]


def test_topics_used_by_either_engine_or_wrong_for_the_day_are_dropped():
    used = _topic_key("west_lake_life", "Chiếc áo khoác dày buổi đạp xe đêm đông")
    client = Client(
        "Áo khoác dày cho buổi đạp xe đêm đông",  # Growth Engine, key lost its "đ"
        "Ngắm xe hoa cúc họa mi đầu mùa trên đường Thanh Niên",  # legacy, 11/2026
        "Nhịp phố chậm rãi ngày đầu tuần se lạnh",  # Friday post
        "Ánh đèn Giáng sinh phản chiếu mặt nước buổi tối",
    )
    assert _ideas(client, [used]) == ["Ánh đèn Giáng sinh phản chiếu mặt nước buổi tối"]


def test_legacy_topics_stop_counting_after_120_days(tmp_path):
    folder = tmp_path / "venho_hotel/growth_engine"
    folder.mkdir(parents=True)
    path = folder / "pre_cutover_topics.yaml"
    idea = "Ánh đèn Giáng sinh phản chiếu mặt nước"
    for posted, expected in (("2026-08-20", []), ("2026-08-19", [idea])):
        path.write_text(f"topics:\n  - {{posted_on: {posted}, topic: \"{idea}\"}}\n", encoding="utf-8")
        assert _ideas(Client(idea), config_root=tmp_path) == expected


def test_failures_return_nothing(monkeypatch, tmp_path):
    def boom(**_):
        raise RuntimeError("quota")

    assert _ideas(boom) == []
    folder = tmp_path / "venho_hotel/growth_engine"
    folder.mkdir(parents=True)
    (folder / "pre_cutover_topics.yaml").write_text("topics: [broken]", encoding="utf-8")
    assert _ideas(Client("Một ý tưởng hợp lệ cho bài"), config_root=tmp_path) == []
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert not SeasonalTopicIdeas(config_root=CONFIG).available


def _adapter(client):
    return LegacyGeneratorAdapter(
        repo_root=REPO_ROOT, generator_fn=lambda *_: {}, image_provider=object(),
        topic_ideas=None if client is None else SeasonalTopicIdeas(config_root=CONFIG, client_fn=client),
    )


def _request(**facts):
    return DraftRequest("venho_hotel", "slot-1", "regular", FRIDAY, facts)


def test_generator_prefers_an_idea_and_falls_back_to_curated_topics():
    lanes = {"monday": LANE}
    idea = "Ánh đèn Giáng sinh phản chiếu mặt nước buổi tối"
    assert _adapter(Client(idea))._lane_topic(_request(), lanes, "monday") == ("monday", idea)
    assert _adapter(Client())._lane_topic(_request(), lanes, "monday") == ("monday", "ho tay")
    client = Client(idea)
    assert _adapter(client)._lane_topic(_request(topic="rieng"), lanes, "monday") == ("monday", "rieng")
    assert client.sent == []


def test_topics_that_need_fresh_news_are_paused():
    lanes = yaml.safe_load((CONFIG / "venho_hotel/content/content_pillars.yaml").read_text(encoding="utf-8"))["lanes"]
    lane = lanes["wednesday"]
    assert len(lane["paused_topics"]) == 4 and set(lane["paused_topics"]) <= set(lane["topics"])
    left = LegacyGeneratorAdapter._lane_topics(lane)
    assert len(left) == 4 and not set(left) & set(lane["paused_topics"])


def test_the_idea_reaches_the_writer_as_an_angle():
    idea = "Ánh đèn Giáng sinh phản chiếu mặt nước buổi tối"
    sent = []

    def write(request, prompt, config):
        sent.append((request, prompt))
        return {"title": "t", "hook": "h", "body": "b", "cta": "c", "hashtags": ["#hotay"]}

    adapter = LegacyGeneratorAdapter(
        repo_root=REPO_ROOT, generator_fn=write, image_provider=type("Off", (), {"enabled": False})(),
        topic_ideas=SeasonalTopicIdeas(config_root=CONFIG, client_fn=Client(idea)),
    )
    try:
        package = adapter.draft(_request())
    finally:
        adapter.close()
    request, prompt = sent[0]
    assert request.topic == idea and package.topic_key == _topic_key(package.pillar, idea)
    assert "an angle to write about, not a source" in prompt.final_prompt


def test_client_failure_is_logged_without_its_message(caplog):
    class Quota(RuntimeError):
        code = 429

    def boom(**_):
        raise Quota("private detail")

    assert _ideas(boom) == []
    assert "error_class=Quota code=429" in caplog.text
    assert "private detail" not in caplog.text


def test_echoed_question_is_cut_and_invented_amenities_are_dropped():
    client = Client(
        "Sống bên Hồ Tây hôm nay là cốc cà phê nóng giữa sương sớm",
        "Chờ hoàng hôn từ ban công phòng đôi",
        "Bữa sáng ấm áp phục vụ tận phòng",
        "Ánh đèn Giáng sinh phản chiếu mặt nước buổi tối",
    )
    assert _ideas(client) == [
        "Cốc cà phê nóng giữa sương sớm",
        "Ánh đèn Giáng sinh phản chiếu mặt nước buổi tối",
    ]
