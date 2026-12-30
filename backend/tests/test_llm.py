"""AI key states and odd model answers, without a network."""

import httpx
import pytest

from app import llm
from app.agents import Cluster, F, model_fix_file, read_fixes

URL = httpx.Request("POST", "https://model.example")
BAD_KEY = httpx.Response(400, request=URL, json={"error": {
    "code": 400, "message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT"}})
# The quota's name comes after a long message, as in Gemini's real answers.
DAILY = httpx.Response(429, request=URL, json={"error": {"code": 429, "message": "You exceeded your current quota. " + "x" * 600,
                                                         "details": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}})
MINUTE = httpx.Response(429, request=URL, json={"error": {"code": 429, "message": "You exceeded your current quota. Retry in 30s.",
                                                          "details": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]}})
BUSY = httpx.Response(503, request=URL, text="high demand")


def _answer(text):
    return httpx.Response(200, request=URL, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})


@pytest.fixture()
def model(monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.db import init_db, session_scope

    try:
        init_db()
    except OperationalError:
        pytest.skip("no database")
    with session_scope() as s:
        s.query(llm.LLMCall).delete()
        s.query(llm.LLMCache).delete()

    class Model:
        answers: list = []
        calls: list = []
        slept: list = []

    m = Model()
    m.answers, m.calls, m.slept = [], [], []

    def post(url, **k):
        m.calls.append(url)
        return m.answers.pop(0) if len(m.answers) > 1 else m.answers[0]

    monkeypatch.setattr(llm, "_post", post)
    monkeypatch.setattr(llm.time, "sleep", m.slept.append)
    monkeypatch.setattr(llm.Gemini, "skip_until", {})
    monkeypatch.setattr(llm.Gemini, "demoted_until", {})
    monkeypatch.setattr(llm, "_PROVIDERS", [llm.Gemini("gemini", "a,b", "key", True, llm._Pacer(0))])
    return m


def test_no_key(model, monkeypatch):
    monkeypatch.setattr(llm, "_PROVIDERS", [])
    with pytest.raises(llm.LLMUnavailable) as exc:
        llm.complete_json("s", "p")
    assert exc.value.reason == "no_key" and llm.status()["state"] == "no_key"


def test_a_rejected_key_fails_at_once_and_says_so(model):
    model.answers = [BAD_KEY]
    with pytest.raises(llm.LLMUnavailable, match="rejected the API key") as exc:
        llm.complete_json("s", "p")
    assert exc.value.reason == "bad_key" and len(model.calls) == 1 and model.slept == []
    assert llm.status()["state"] == "bad_key"


def test_used_up_daily_quota_is_not_waited_for(model):
    model.answers = [DAILY]
    with pytest.raises(llm.LLMUnavailable) as exc:
        llm.complete_json("s", "p")
    assert exc.value.reason == "quota" and len(model.calls) == 2 and model.slept == []  # each model once
    assert llm.status()["state"] == "quota"


@pytest.mark.parametrize("trouble", [MINUTE, BUSY])
def test_busy_models_are_tried_again_later(model, trouble):
    model.answers = [trouble, trouble, _answer('{"fixes": []}')]
    assert llm.complete_json("s", "p").data == {"fixes": []}
    assert model.slept == [20]
    assert llm.status()["state"] == "ready"
    model.answers = [trouble]
    with pytest.raises(llm.LLMUnavailable) as exc:
        llm.complete_json("s", "another prompt")
    assert exc.value.reason == "busy" and llm.status()["state"] == "busy"


def test_an_unusable_answer_goes_to_the_next_model_and_is_not_cached(model):
    good = '{"fixes": [{"root_cause_id": 1, "edits": []}]}'
    model.answers = [_answer('{"fixes": null}'), _answer("Sorry, } I cannot {"), _answer(good)]
    first = llm.complete_json("s", "p", check=read_fixes)
    assert first.data["fixes"][0]["root_cause_id"] == 1 and not first.cached
    assert llm.complete_json("s", "p", check=read_fixes).cached


def test_read_fixes_keeps_what_is_usable():
    fixes = read_fixes({"fixes": [
        "text", None, {"root_cause_id": None},
        {"root_cause_id": "7", "confidence": "high", "explanation": ["x"], "edits": ["x", {"find": 3, "replace": "y"}]},
        {"root_cause_id": 8, "confidence": 0.9, "explanation": " why ", "edits": [{"find": "a", "replace": "b", "z": 1}]},
        {"root_cause_id": 9, "edits": None, "needs_human": "false", "fixed_by": "8"},
    ]})
    assert fixes[7] == {"explanation": None, "question": None, "needs_human": True, "fixed_by": None,
                        "confidence": 0.0, "edits": []}
    assert fixes[8]["edits"] == [{"find": "a", "replace": "b"}] and fixes[8]["explanation"] == "why"
    assert fixes[9]["needs_human"] is False and fixes[9]["fixed_by"] == 8
    for bad in ({}, {"fixes": None}, {"fixes": {}}, {"fixes": ["x"]}):
        with pytest.raises(ValueError):
            read_fixes(bad)
    assert read_fixes({"fixes": []}) == {}


def test_models_that_hang_do_not_hold_the_worker(model, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(llm.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(llm, "_PROVIDERS", [llm.Gemini("gemini", "a,b,c,d,e", "key", True, llm._Pacer(0))])

    def hang(url, **k):
        model.calls.append(url)
        now[0] += 45
        raise httpx.ReadTimeout("no answer")

    monkeypatch.setattr(llm, "_post", hang)
    with pytest.raises(llm.LLMUnavailable) as exc:
        llm.complete_json("s", "p")
    assert exc.value.reason == "busy" and len(model.calls) == 3 and now[0] == 135


def _question(first_id, pages=("/",)):
    """Two root causes of one file, as a run would ask about them: new ids and other pages every time."""
    def found(rule, line):
        return [F(page, rule, "violation", "initial", "critical", "help", ["x"], "<i>", None, {"src": f"src/A.jsx:{line}:1"})
                for page in pages]
    return [(first_id, Cluster("k1", "image-alt", "src/A.jsx", found("image-alt", 1))),
            (first_id + 1, Cluster("k2", "control-name", "src/A.jsx", found("link-name", 2)))]


def test_the_same_code_is_asked_about_once(model):
    """Every run gives root causes new database ids; that must not cost a new answer."""
    sources = {"src/A.jsx": "a\nb\n"}
    model.answers = [_answer('{"fixes": [{"root_cause_id": 2, "edits": [{"find": "a", "replace": "x"}]}, '
                             '{"root_cause_id": 1, "edits": [], "fixed_by": 2}, {"root_cause_id": 99, "edits": []}]}')]
    fixes, info = model_fix_file("src/A.jsx", _question(500), sources)
    assert not info["cached"] and set(fixes) == {500, 501}
    # 1 and 2 are places in the question, sorted by family: control-name first.
    assert fixes[500]["edits"] and fixes[501]["fixed_by"] == 500

    again, info = model_fix_file("src/A.jsx", _question(900, pages=("/", "/b")), sources, only_remembered=True)
    assert info["cached"] and set(again) == {900, 901} and len(model.calls) == 1
    with pytest.raises(llm.LLMUnavailable):  # other code: nobody is asked, nothing is made up
        model_fix_file("src/A.jsx", _question(900), {"src/A.jsx": "changed"}, only_remembered=True)
    assert len(model.calls) == 1


def test_an_answer_that_trickles_is_given_up(monkeypatch):
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Trickle(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200)
            self.send_header("content-length", "40" if self.path == "/slow" else "2")
            self.end_headers()
            try:
                for _ in range(40 if self.path == "/slow" else 2):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Trickle)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(llm, "ANSWER_LIMIT_S", 0.5)
    assert llm._post(url + "/ok", timeout=5).text == "xx"
    started = time.monotonic()
    with pytest.raises(httpx.ReadTimeout):
        llm._post(url + "/slow", timeout=5)
    assert time.monotonic() - started < 2
    server.shutdown()
