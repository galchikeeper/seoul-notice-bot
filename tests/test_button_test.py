import json, os
import bot
import slack as SL


def test_button_test_sends_one_payload_and_no_state(monkeypatch, tmp_path):
    sent = []

    class Fake:
        def send_payload(self, p):
            sent.append(p)
            return True

        def send_text(self, t):
            raise AssertionError("요약 글은 보내지 않는다")

        def send_notice(self, c):
            raise AssertionError("공고 카드는 보내지 않는다")

    monkeypatch.setattr(SL, "from_env", lambda: Fake())
    monkeypatch.setattr(bot, "save_state", lambda *a, **k: (_ for _ in ()).throw(AssertionError("상태 저장 금지")), raising=False)
    monkeypatch.setenv("SLACK_TEST", "1")
    monkeypatch.setenv("PAGE_ONLY", "1")
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setenv("GITHUB_REPOSITORY", "galchikeeper/seoul-notice-bot")
    monkeypatch.delenv("PAGES_BASE", raising=False)
    assert bot.main() == 0
    assert len(sent) == 1
    p = sent[0]
    btn = p["blocks"][1]["elements"][0]
    assert btn["url"].startswith("https://galchikeeper.github.io/seoul-notice-bot/?v=")
    assert btn["text"]["text"] == "한 페이지로 보기"
    assert "🧪 시험" in p["blocks"][0]["text"]["text"]


def test_slack_test_alone_unchanged(monkeypatch):
    monkeypatch.setenv("SLACK_TEST", "1")
    monkeypatch.delenv("PAGE_ONLY", raising=False)
    monkeypatch.setenv("DRY_RUN", "1")
    assert bot.main() == 0   # 예전처럼 dry_run 이면 안 보냄
