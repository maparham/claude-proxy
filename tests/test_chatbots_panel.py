"""The loader and panel scripts (chatbots/static): links only for URLs the bot crawled, and no innerHTML."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "src" / "claude_proxy" / "chatbots" / "static"

HARNESS = r"""
global.document = {
  createTextNode: (t) => ({ text: t }),
  createElement: (tag) => ({ tag, textContent: "", setAttribute() {} }),
};
const { linkify } = require(process.argv[2]);
const [text, allowed] = JSON.parse(process.argv[3]);
console.log(JSON.stringify(linkify(text, allowed).map(n => n.tag
  ? { a: n.href, target: n.target, rel: n.rel, label: n.textContent } : { t: n.text })));
"""
A = "https://shithole.at/posts/a/"


def run(tmp_path, text, allowed):
    if not shutil.which("node"):
        pytest.skip("no node here")
    h = tmp_path / "h.js"
    h.write_text(HARNESS)
    out = subprocess.run(["node", str(h), str(STATIC / "panel.js"), json.dumps([text, allowed])],
                         capture_output=True, text=True, timeout=30, check=True).stdout
    return json.loads(out)


def links(nodes):
    return [n for n in nodes if "a" in n]


def joined(nodes):
    return "".join(n.get("t", "") or n.get("label", "") for n in nodes)


def test_links_only_crawled_urls(tmp_path):
    n = run(tmp_path, f"see {A}", [A])
    assert [(x["a"], x["target"], x["rel"]) for x in links(n)] == [(A, "_blank", "noopener noreferrer")]
    n = run(tmp_path, f"see {A}.", [A])   # sentence punctuation is not part of the URL
    assert links(n)[0]["a"] == A and joined(n) == f"see {A}."
    for tail in ("»", "،", "؟", "؛"):
        n = run(tmp_path, f"ببینید {A}{tail}", [A])
        assert [x["a"] for x in links(n)] == [A] and joined(n) == f"ببینید {A}{tail}"
    n = run(tmp_path, f"[the post]({A})", [A])
    assert [(x["a"], x["label"]) for x in links(n)] == [(A, "the post")]
    for bad in ("[click](javascript:alert(1))", "<img src=x onerror=alert(1)>", "https://shithole.at.evil.com/",
                f"{A}evil", f"[x](https://evil.com/)"):
        n = run(tmp_path, bad, [A])
        assert links(n) == [] and joined(n) == bad
    # the prompt HTML-escapes "&" in a page URL; the model may repeat it as "&amp;"
    q = "https://shithole.at/search?a=1&b=2"
    for text in (f"go to {q}", f"go to {q.replace('&', '&amp;')}", f"[s]({q.replace('&', '&amp;')})"):
        n = run(tmp_path, text, [q])
        assert [x["a"] for x in links(n)] == [q]


def test_no_innerhtml():
    for name in ("panel.js", "loader.js"):
        assert "innerHTML" not in (STATIC / name).read_text()


def test_slots_and_contract_strings():
    assert "/*BOT*/null" in (STATIC / "loader.js").read_text()
    html = (STATIC / "panel.html").read_text()
    assert "/*CFG*/" in html and 'style="' not in html
    js = (STATIC / "panel.js").read_text()
    for line in ("The assistant is resting right now — try again later.",
                 "Der Assistent macht gerade eine Pause — bitte später noch einmal versuchen.",
                 "دستیار الان در دسترس نیست؛ کمی بعد دوباره امتحان کنید.",
                 "Busy — try again in a moment.", "Gerade ausgelastet — gleich noch einmal versuchen.",
                 "الان شلوغ است؛ چند لحظه دیگر دوباره امتحان کنید.", 'action: "chatbot"'):
        assert line in js


def test_messages_pick_their_own_direction():
    js = (STATIC / "panel.js").read_text()
    body = js[js.index("function addMsg"):js.index("function showBot")]
    assert 'd.dir = "auto"' in body


def test_loader_sends_the_page_without_its_query():
    js = (STATIC / "loader.js").read_text()
    assert "location.search" not in js and "location.href" not in js
    assert 'encodeURIComponent(location.origin + location.pathname)' in js
