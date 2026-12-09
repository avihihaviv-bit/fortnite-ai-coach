"""End-to-end: the app's real router, real provider HTTP code and real pipeline, with scripted servers (TEST DATA)."""

import json

import pytest

from fortnite_coach.ai.providers.http import HttpResponse
from fortnite_coach.app import create_app
from fortnite_coach.config.paths import AppPaths
from fortnite_coach.db.engine import Database
from fortnite_coach.i18n.translator import get_translator
from fortnite_coach.workers.task import wait_all
from tests.fake_gemini import FakeAPIError, FakeClient, segment_json

CATALOG = {"data": [{"id": "google/gemma-4-31b-it:free", "pricing": {"prompt": "0", "completion": "0"},
                     "context_length": 262144, "supported_parameters": ["response_format"],
                     "architecture": {"input_modalities": ["text", "image", "video"], "output_modalities": ["text"]}}]}


class Servers:
    """Answers like Groq / OpenRouter would. `script[host]` = list of (status, body) for chat calls."""

    def __init__(self, script):
        self.script = script
        self.chats = []

    def __call__(self, method, url, headers, body, timeout, stream=False):
        host = "groq" if "groq.com" in url else "openrouter"
        if method == "GET":
            if host == "groq":  # the key's own model list, like Groq answers it
                return HttpResponse(200, {}, json.dumps({"data": [
                    {"id": "meta-llama/llama-4-scout-17b-16e-instruct"}, {"id": "llama-3.3-70b-versatile"}]}).encode())
            return HttpResponse(200, {}, json.dumps(CATALOG).encode())
        payload = json.loads(body)
        self.chats.append((host, payload))
        status, text = self.script[host].pop(0) if self.script.get(host) else (200, segment_json("00:03"))
        if status != 200:
            return HttpResponse(status, {}, json.dumps({"error": {"message": text}}).encode())
        content = {"model": payload["model"], "choices": [{"message": {"content": text}}],
                   "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
        return HttpResponse(200, {}, json.dumps(content).encode())


@pytest.fixture
def make(qtbot, tmp_path):
    from fortnite_coach.ui.main_window import MainWindow

    made = []

    def build(gemini_responses, servers, keys):
        create_app([])
        paths = AppPaths(tmp_path / f"h{len(made)}").ensure()
        db = Database(paths.database).init()
        client = FakeClient(responses=gemini_responses)
        w = MainWindow(db, paths, recording_source="test", client_factory=lambda k, t: client, ai_transport=servers)
        qtbot.addWidget(w)
        w.set_language("en")
        for pid, key in keys.items():
            w.provider_keys.add(pid, key)
        made.append((w, db))
        return w, client

    yield build
    wait_all()
    for w, db in made:
        w._quitting = True
        db.close()
    get_translator().set_language("he")


def analyze(w, qtbot, video):
    from tests.test_ui_analysis import load

    page = load(w, qtbot, video)
    page.confirm = lambda *a: True
    assert page.analyze_block_reason() is None
    page.start_analysis()
    qtbot.waitUntil(lambda: page.job is not None and not page.job.running, timeout=90000)
    return page


def test_gemini_quota_used_up_video_goes_to_openrouter(make, qtbot, sample_video):
    from tests.test_ui_analysis import connect

    quota = FakeAPIError(429, "RESOURCE_EXHAUSTED: quota exceeded for requests per day TEST DATA")
    servers = Servers({})
    w, client = make([quota], servers, {"openrouter": "sk-or-v1-" + "T" * 40})
    connect(w, qtbot)
    page = analyze(w, qtbot, sample_video)
    assert page.job_error is None, page.job_error
    from fortnite_coach.db.repositories import report_repo

    rid = report_repo.list_reports(w.db, 1)[0].report_id
    cov = [c for c in report_repo.report_detail(w.db, rid).report.coverage if c.get("analyzed")]
    assert cov and cov[0]["by"] == "openrouter:google/gemma-4-31b-it:free" and cov[0]["mode"] == "video"
    host, payload = servers.chats[0]
    assert host == "openrouter" and payload["messages"][1]["content"][0]["type"] == "video_url"
    assert "Parts analyzed by a backup provider" in "\n".join(
        l.text() for l in w.pages["history"].report_holder.findChildren(type(w.pages["history"].empty.title)))


def test_only_groq_key_analyzes_from_still_frames(make, qtbot, sample_video):
    servers = Servers({"groq": [(200, segment_json("00:03"))]})
    w, client = make([], servers, {"groq": "gsk_" + "T" * 40})   # no Gemini key at all
    page = analyze(w, qtbot, sample_video)
    assert page.job_error is None, page.job_error
    from fortnite_coach.db.repositories import report_repo

    d = report_repo.report_detail(w.db, report_repo.list_reports(w.db, 1)[0].report_id)
    seg = [c for c in d.report.coverage if c.get("analyzed")][0]
    assert seg["by"].startswith("groq:") and seg["mode"] == "frames"
    host, payload = servers.chats[0]
    imgs = [p for p in payload["messages"][1]["content"] if p["type"] == "image_url"]
    assert host == "groq" and 1 <= len(imgs) <= 5
    assert "STILL FRAMES" in payload["messages"][0]["content"]
    assert not (d.report.stats or {}).get("shots_fired")   # no counting from stills
    assert client.generate_calls == []                     # nothing went to Gemini


def test_openrouter_rate_limited_then_groq_frames(make, qtbot, sample_video):
    servers = Servers({"openrouter": [(429, "Rate limit exceeded: free-models-per-min")],
                       "groq": [(200, segment_json("00:03"))]})
    w, client = make([], servers, {"openrouter": "sk-or-v1-" + "A" * 40, "groq": "gsk_" + "B" * 40})
    page = analyze(w, qtbot, sample_video)
    assert page.job_error is None
    assert [h for h, _ in servers.chats] == ["openrouter", "groq"]     # one try each, in order, no loop
    st = {s.id: s for s in w.router.status()}
    assert st["openrouter"].keys[0][1] == "cooldown" and st["groq"].requests_today == 1


def test_everything_down_reports_clearly(make, qtbot, sample_video):
    servers = Servers({"groq": [(401, "Invalid API Key")]})
    w, client = make([], servers, {"groq": "gsk_" + "C" * 40})
    page = analyze(w, qtbot, sample_video)
    assert page.job_error == "providers.err_all_auth"
    assert len(servers.chats) == 1                                     # an invalid key is not hammered


def test_providers_screen(make, qtbot):
    servers = Servers({"groq": [(200, "OK")]})
    w, client = make([], servers, {})
    w.navigate("providers")
    page = w.pages["providers"]
    page.render()
    groq = page.rows["groq"]
    assert "No key" in groq.pill.text()
    secret = "gsk_" + "Z" * 40
    groq.key_edit.setText(secret)
    groq.add_btn.click()
    assert groq.key_edit.text() == "" and secret not in page.grab().toImage().text("") and "Key saved" in groq.feedback.text()
    assert secret not in w.settings.model_dump_json()
    groq.test_btn.click()
    qtbot.waitUntil(lambda: not page.testing, timeout=10000)
    assert "Works:" in groq.feedback.text()
    assert "connection_test · groq" in page.log.text()
    # move Groq to the top = primary
    while w.router.order()[0] != "groq":
        page.move("groq", -1)
    assert w.settings.ai.order[0] == "groq" and page.rows["groq"].name.text().startswith("1.")
    groq.enabled.setChecked(False)
    assert "groq" in w.settings.ai.disabled and "groq" not in w.router.order()


def test_known_gemini_quota_skips_straight_to_backup(make, qtbot, sample_video):
    from fortnite_coach.ai.providers.base import Kind, ProviderError
    from tests.test_ui_analysis import connect

    servers = Servers({})
    w, client = make([], servers, {"openrouter": "sk-or-v1-" + "Q" * 40})
    connect(w, qtbot)
    w.router.observe("gemini", "main", w.settings.gemini.model, ProviderError(Kind.QUOTA, "per day TEST DATA"))
    page = analyze(w, qtbot, sample_video)
    assert page.job_error is None
    assert client.generate_calls == []           # no request wasted on a Gemini known to be out of quota
    assert servers.chats and servers.chats[0][0] == "openrouter"
