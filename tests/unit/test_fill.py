import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from jobapply import fill as fill_module
from jobapply.fill import FieldInfo, FillReport, Profile, discover, fill, fill_page, plan

FORM = (Path(__file__).resolve().parent.parent / "fixtures" / "apply_form.html").read_bytes()
FILL_SOURCE = Path(fill_module.__file__).read_text(encoding="utf-8")

PROFILE = Profile(
    first_name="Jane",
    last_name="Doe",
    email="jane@example.com",
    phone="555-0100",
    linkedin="https://linkedin.example/jane",
)


class _Server:
    def __init__(self) -> None:
        self.posts = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(FORM)))
                self.end_headers()
                self.wfile.write(FORM)

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.posts += 1
                body = b"<html><body>received</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}/"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def server():
    srv = _Server()
    srv.start()
    yield srv
    srv.stop()


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "my-resume.pdf"
    path.write_bytes(b"%PDF-1.4\n%fake\n")
    return str(path)


@pytest.fixture
def page(server):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        pg = browser.new_page()
        pg.goto(server.url)
        yield pg
        browser.close()


FULL = Profile(
    first_name="A",
    last_name="B",
    email="e",
    phone="p",
    linkedin="l",
    github="g",
    website="w",
    location="c",
)


def _field(
    label="", name="", type="text", tag="input", placeholder="", visible=True, editable=True
) -> FieldInfo:
    return FieldInfo(
        selector="#x",
        tag=tag,
        type=type,
        name=name,
        label=label,
        placeholder=placeholder,
        visible=visible,
        editable=editable,
    )


# ---- plan（純函式）----


def test_plan_matches_each_keyword_group():
    full = FULL
    cases = {
        "Given Name": "A",
        "Surname": "B",
        "Email Address": "e",
        "Mobile": "p",
        "LinkedIn": "l",
        "GitHub": "g",
        "Portfolio": "w",
        "City": "c",
        "Full Name": "A B",
    }
    for label, expected in cases.items():
        actions, skipped = plan(full, [_field(label=label)], None)
        assert [a.value for a in actions] == [expected], label
        assert skipped == []


def test_plan_name_with_underscore_or_dash_is_normalized():
    actions, _ = plan(PROFILE, [_field(name="first-name"), _field(name="last_name")], None)
    assert [a.value for a in actions] == ["Jane", "Doe"]


def test_plan_exact_name_is_full_name_but_first_and_last_are_not_searched_as_name():
    actions, _ = plan(
        PROFILE,
        [_field(label="First Name", name="first_name"), _field(label="Name"), _field(name="name")],
        None,
    )
    assert [a.value for a in actions] == ["Jane", "Jane Doe", "Jane Doe"]


def test_plan_last_name_not_taken_by_name_rule():
    actions, _ = plan(PROFILE, [_field(label="Last Name")], None)
    assert [a.value for a in actions] == ["Doe"]


def test_plan_unknown_and_empty_profile_fields_are_skipped():
    actions, skipped = plan(
        PROFILE, [_field(label="Favourite colour"), _field(name="github"), _field(name="zzz")], None
    )
    assert actions == []
    assert skipped == ["Favourite colour", "github", "zzz"]


def test_plan_untouched_types_are_neither_filled_nor_skipped():
    fields = [
        _field(label="Email", type=t)
        for t in ("submit", "button", "hidden", "checkbox", "radio", "password")
    ]
    assert plan(PROFILE, fields, "/x.pdf") == ([], [])


def test_plan_select_is_not_filled():
    actions, skipped = plan(PROFILE, [_field(label="Location", tag="select", type="")], None)
    assert actions == []
    assert skipped == ["Location"]


def test_plan_file_resume_uses_pdf_path_and_cv_word():
    fields = [_field(label="Resume/CV", type="file"), _field(name="cv_file", type="file")]
    actions, skipped = plan(PROFILE, fields, "/tmp/r.pdf")
    assert [(a.kind, a.value) for a in actions] == [("file", "/tmp/r.pdf")] * 2
    assert skipped == []


def test_plan_file_without_pdf_or_not_resume_is_skipped():
    actions, skipped = plan(
        PROFILE,
        [_field(label="Resume", type="file"), _field(label="Cover photo", type="file")],
        None,
    )
    assert actions == []
    assert skipped == ["Resume", "Cover photo"]
    actions, skipped = plan(PROFILE, [_field(label="Cover photo", type="file")], "/r.pdf")
    assert actions == [] and skipped == ["Cover photo"]


@pytest.mark.parametrize(
    ("label", "name"),
    [
        ("Emergency contact phone", "emergency_phone"),
        ("Reference email", "reference_email"),
        ("Ethnicity", "ethnicity"),
        ("Relocation assistance needed?", "relocation"),
        ("Country code", "phone_country_code"),
        ("Mobile (we will text, not email)", "mobile"),
        ("Company name", "name"),
        ("Username", "username"),
        ("Preferred name", "preferred_name"),
        ("Manager's email", "mgr_email"),
    ],
)
def test_row15_unrelated_fields_produce_no_action(label, name):
    actions, skipped = plan(FULL, [_field(label=label, name=name)], None)
    assert actions == []
    assert skipped == [label]


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("First Name", "A"),
        ("Last name *", "B"),
        ("Email Address", "e"),
        ("Confirm email", "e"),
        ("Phone number", "p"),
        ("LinkedIn Profile URL", "l"),
        ("GitHub", "g"),
        ("Personal website", "w"),
        ("City", "c"),
        ("Current location", "c"),
        ("Full name", "A B"),
        ("Name", "A B"),
    ],
)
def test_row16_normal_fields_still_match(label, expected):
    actions, skipped = plan(FULL, [_field(label=label)], None)
    assert [a.value for a in actions] == [expected]
    assert skipped == []


def test_row16_resume_cv_file_still_matches():
    actions, _ = plan(FULL, [_field(label="Resume/CV", type="file")], "/r.pdf")
    assert [(a.kind, a.value) for a in actions] == [("file", "/r.pdf")]


def test_plan_label_wins_then_name_then_placeholder():
    fields = [
        _field(label="City", name="email"),
        _field(name="github", placeholder="your email"),
        _field(placeholder="Your email"),
    ]
    actions, _ = plan(FULL, fields, None)
    assert [a.value for a in actions] == ["c", "g", "e"]


def test_plan_invisible_not_touched_not_listed_and_readonly_is_skipped():
    fields = [
        _field(label="Email", visible=False),
        _field(label="Phone", editable=False),
        _field(label="Resume", type="file", editable=False),
    ]
    actions, skipped = plan(FULL, fields, "/r.pdf")
    assert actions == []
    assert skipped == ["Phone", "Resume"]


def test_plan_only_text_like_inputs_get_text():
    fields = [
        _field(label="Phone", type="number"),
        _field(label="Email", tag="textarea", type=""),
        _field(label="City", type="date"),
    ]
    actions, skipped = plan(FULL, fields, None)
    assert [a.value for a in actions] == ["e"]
    assert skipped == ["Phone", "City"]


# ---- discover ----


def test_discover_reads_labels_names_types_and_selectors_are_unique(page):
    fields = discover(page)
    by_name = {f.name: f for f in fields if f.type not in ("hidden", "checkbox")}
    assert by_name["first_name"].label == "First Name"
    assert by_name["legal"].label == "Full Name"  # 包住它的 label
    assert by_name["phone"].label == "Phone"  # aria-label
    assert by_name["referral"].placeholder == "How did you hear about us?"
    assert by_name["referral"].label == ""
    assert by_name["resume"].type == "file"
    assert all(f.editable for f in fields)
    visible = {f.name: f.visible for f in fields if f.type == "text" and f.label == ""}
    assert visible == {"referral": True, "website": False, "email": False}
    assert len({f.selector for f in fields}) == len(fields)
    for f in fields:
        assert page.locator(f.selector).count() == 1


# ---- 真瀏覽器 ----


def test_row1_fill_never_submits(server, pdf):
    report = fill(server.url, PROFILE, pdf, headless=True)
    assert server.posts == 0
    assert report.submitted is False
    assert isinstance(report, FillReport)


def test_row2_submit_during_automation_is_intercepted(server, pdf, page):
    def during(pg):
        pg.evaluate("document.querySelector('form').requestSubmit()")
        pg.wait_for_timeout(300)

    fill_page(page, PROFILE, pdf, during=during)
    assert server.posts == 0
    assert page.input_value("input[name=first_name]") == "Jane"  # 還在原頁面


def _press_release(page):
    """模擬使用者按提示列上的「解除保護」（Playwright 的點擊是可信事件）。"""
    page.click("[data-jobapply-release]")
    page.wait_for_timeout(100)  # 讓頁面通知 Python 端的事件被處理


def _submit_via(page, how):
    """模擬使用者與網站送出表單，並等導覽完成。"""
    with page.expect_navigation():
        page.evaluate(f"document.querySelector('form').{how}()")


def test_row4_guard_stays_after_fill_raises_and_user_can_release(server, pdf, page):
    def during(pg):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        fill_page(page, PROFILE, pdf, during=during)
    page.evaluate("document.querySelector('form').requestSubmit()")
    page.evaluate("document.querySelector('form').submit()")
    page.wait_for_timeout(300)
    assert server.posts == 0
    _press_release(page)
    _submit_via(page, "requestSubmit")
    assert server.posts == 1


def test_row5_each_field_gets_its_own_value(server, pdf):
    seen = {}

    def on_ready(pg):
        for name in ("first_name", "last_name", "legal", "email", "phone", "linkedin"):
            visible = ":not([type=hidden]):not([type=checkbox])"
            seen[name] = pg.input_value(f"input[name={name}]{visible}")

    fill(server.url, PROFILE, pdf, headless=True, on_ready=on_ready)
    assert seen == {
        "first_name": "Jane",
        "last_name": "Doe",
        "legal": "Jane Doe",
        "email": "jane@example.com",
        "phone": "555-0100",
        "linkedin": "https://linkedin.example/jane",
    }


def test_row6_hidden_and_checkbox_untouched(server, pdf):
    seen = {}

    def on_ready(pg):
        seen["token"] = pg.input_value("input[name=token]")
        seen["hidden_email"] = pg.input_value("input[type=hidden][name=email]")
        seen["phone_updates"] = pg.is_checked("input[type=checkbox][name=phone]")
        seen["agree"] = pg.is_checked("input[name=agree]")
        seen["email"] = pg.input_value("input[type=email]")
        seen["phone"] = pg.input_value("input[type=tel]")

    report = fill(server.url, PROFILE, pdf, headless=True, on_ready=on_ready)
    assert seen == {
        "token": "secret-token",
        "hidden_email": "keep-me",
        "phone_updates": False,
        "agree": False,
        "email": "jane@example.com",
        "phone": "555-0100",
    }
    assert "token" not in report.skipped and "agree" not in report.skipped
    assert "Phone updates" not in report.skipped


def test_row7_unknown_field_left_empty_and_reported(server, pdf):
    seen = {}

    def on_ready(pg):
        seen["referral"] = pg.input_value("input[name=referral]")

    report = fill(server.url, PROFILE, pdf, headless=True, on_ready=on_ready)
    assert seen["referral"] == ""
    assert "How did you hear about us?" in report.skipped


def test_row8_uploads_given_pdf(server, pdf):
    seen = {}

    def on_ready(pg):
        seen["name"] = pg.evaluate("document.querySelector('input[type=file]').files[0].name")

    report = fill(server.url, PROFILE, pdf, headless=True, on_ready=on_ready)
    assert seen["name"] == "my-resume.pdf"
    assert any(a.kind == "file" and a.value == pdf for a in report.filled)


def test_row8_no_pdf_means_no_upload_and_skipped(server):
    seen = {}

    def on_ready(pg):
        seen["count"] = pg.evaluate("document.querySelector('input[type=file]').files.length")

    report = fill(server.url, PROFILE, None, headless=True, on_ready=on_ready)
    assert seen["count"] == 0
    assert "Resume/CV" in report.skipped


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/", "javascript:alert(1)"])
def test_row9_only_http_urls_and_no_browser_started(url, monkeypatch):
    def boom():
        raise AssertionError("browser must not start")

    monkeypatch.setattr(fill_module, "sync_playwright", boom)
    with pytest.raises(ValueError):
        fill(url, PROFILE, None, headless=True)


def test_screenshot_is_written(server, pdf, tmp_path):
    shot = tmp_path / "shot.png"
    report = fill(server.url, PROFILE, pdf, headless=True, screenshot=str(shot))
    assert report.screenshot == str(shot)
    assert shot.stat().st_size > 0


# ---- 靜態：fill.py 裡不能有送出動作 ----


def test_source_has_no_submit_actions():
    forbidden_words = (
        "requestSubmit",
        ".submit(",
        'press("Enter")',
        "press('Enter')",
        "click(",
        "dispatch_event",
        ".keyboard",
        ".tap(",
        ".press(",
    )
    for forbidden in forbidden_words:
        assert forbidden not in FILL_SOURCE, forbidden


# ---- 新增的風險列（真瀏覽器）----

_SUBMIT_ON_UPLOAD = (
    "document.querySelector('input[type=file]')"
    ".addEventListener('change', e => e.target.form.submit())"
)
_FETCH_ON_UPLOAD = (
    "document.querySelector('input[type=file]')"
    ".addEventListener('change', e => fetch('/submit', {method: 'POST', body: 'x'}))"
)


def test_row10_upload_triggered_form_submit_is_stopped(server, pdf, page):
    page.evaluate(_SUBMIT_ON_UPLOAD)
    fill_page(page, PROFILE, pdf)
    page.wait_for_timeout(400)
    assert server.posts == 0


def test_row11_fetch_post_is_aborted_and_reported(server, pdf, page):
    page.evaluate(_FETCH_ON_UPLOAD)
    report = fill_page(page, PROFILE, pdf)
    page.wait_for_timeout(400)
    assert server.posts == 0
    assert any(r.startswith("POST ") and "/submit" in r for r in report.blocked_requests)


def test_row13_nested_fill_page_has_one_banner_and_one_release_clears_all(server, pdf, page):
    fill_page(page, PROFILE, pdf, during=lambda p: fill_page(p, PROFILE, pdf))
    assert page.locator("[data-jobapply-banner]").count() == 1
    assert page.locator("[data-jobapply-release]").count() == 1
    _press_release(page)
    _submit_via(page, "requestSubmit")
    assert server.posts == 1


def test_row19_delayed_form_submit_by_site_is_stopped(server, pdf, page):
    page.evaluate(
        "document.querySelector('input[type=file]').addEventListener('change',"
        " e => setTimeout(() => e.target.form.submit(), 1000))"
    )
    fill_page(page, PROFILE, pdf)
    page.wait_for_timeout(1500)
    assert server.posts == 0


def test_row20_delayed_fetch_post_by_site_is_stopped(server, pdf, page):
    page.evaluate(
        "document.querySelector('input[type=file]').addEventListener('change',"
        " e => setTimeout(() => fetch('/submit', {method: 'POST', body: 'x'}), 1000))"
    )
    report = fill_page(page, PROFILE, pdf)
    page.wait_for_timeout(1500)
    assert server.posts == 0
    assert report.released is False


@pytest.mark.parametrize("how", ["requestSubmit", "submit"])
def test_row21_user_can_submit_after_pressing_release(server, pdf, page, how):
    fill_page(page, PROFILE, pdf)
    _press_release(page)
    _submit_via(page, how)
    assert server.posts == 1


def test_row21_fill_reports_released_when_user_presses_in_on_ready(server, pdf):
    report = fill(server.url, PROFILE, pdf, headless=True, on_ready=_press_release)
    assert report.released is True


def test_row21_release_replaces_banner_text_and_lets_fetch_through(server, pdf, page):
    fill_page(page, PROFILE, pdf)
    _press_release(page)
    banner = page.inner_text("[data-jobapply-banner]")
    assert banner == "保護已解除。請確認履歷檔有附上（沒有的話自己重新選一次），再按網站的送出鍵。"
    status = page.evaluate("fetch('/submit', {method: 'POST', body: 'x'}).then(r => r.status)")
    assert status == 200
    assert server.posts == 1


def test_row22_without_release_nothing_gets_through(server, pdf, page):
    report = fill_page(page, PROFILE, pdf)
    page.evaluate("document.querySelector('form').requestSubmit()")
    page.evaluate("document.querySelector('form').submit()")
    outcome = page.evaluate(
        "fetch('/submit', {method: 'POST', body: 'x'}).then(() => 'sent', () => 'blocked')"
    )
    page.wait_for_timeout(300)
    assert outcome == "blocked"
    assert server.posts == 0
    assert report.released is False


def test_row22_fill_reports_not_released_when_on_ready_does_nothing(server, pdf):
    seen = {}

    def on_ready(pg):
        pg.evaluate("fetch('/submit', {method: 'POST', body: 'x'}).catch(() => 0)")
        pg.wait_for_timeout(300)
        seen["posts"] = server.posts

    report = fill(server.url, PROFILE, pdf, headless=True, on_ready=on_ready)
    assert report.released is False
    assert seen["posts"] == 0
    assert any(r.startswith("POST ") and "/submit" in r for r in report.blocked_requests)


def test_row23_site_script_cannot_release_the_guard(server, pdf, page):
    fill_page(page, PROFILE, pdf)
    page.evaluate("document.querySelector('[data-jobapply-release]').click()")
    page.evaluate("document.querySelector('form').submit()")
    page.wait_for_timeout(300)
    assert server.posts == 0
    assert page.locator("[data-jobapply-banner]").count() == 1
    assert "解除保護" in page.inner_text("[data-jobapply-banner]")


def test_row24_second_document_is_guarded_until_user_releases(server, pdf, page):
    fill_page(page, PROFILE, pdf)
    page.goto(server.url)
    assert page.locator("[data-jobapply-banner]").count() == 1
    page.evaluate("document.querySelector('form').submit()")
    page.wait_for_timeout(300)
    assert server.posts == 0
    _press_release(page)
    _submit_via(page, "submit")
    assert server.posts == 1


def test_row24_after_release_new_documents_are_not_guarded_again(server, pdf, page):
    fill_page(page, PROFILE, pdf)
    _press_release(page)
    page.goto(server.url)
    assert page.locator("[data-jobapply-banner]").count() == 0


def test_row25_popup_form_posted_through_other_window_prototype_is_blocked(server, pdf, page):
    def during(pg):
        pg.evaluate(
            """() => {
              const form = document.createElement('form');
              form.target = '_blank'; form.method = 'post'; form.action = '/submit';
              document.body.appendChild(form);
              const frame = document.createElement('iframe');
              document.body.appendChild(frame);
              frame.contentWindow.HTMLFormElement.prototype.submit.call(form);
            }"""
        )
        pg.wait_for_timeout(500)

    report = fill_page(page, PROFILE, pdf, during=during)
    assert server.posts == 0
    assert any(r.startswith("POST ") for r in report.blocked_requests)


def test_banner_is_outside_the_form_and_styled_on_top(server, pdf, page):
    fill_page(page, PROFILE, pdf)
    info = page.evaluate(
        """() => {
          const b = document.querySelector('[data-jobapply-banner]');
          const s = getComputedStyle(b);
          return [b.closest('form') === null, b.parentElement === document.documentElement,
                  s.position, s.zIndex, b.textContent,
                  document.querySelector('[data-jobapply-release]').type];
        }"""
    )
    assert info == [
        True,
        True,
        "fixed",
        "2147483647",
        "履歷小幫手已填好欄位，還沒有送出任何東西。"
        "請檢查內容；確認後按「解除保護」，再自己按網站的送出鍵。解除保護",
        "button",
    ]


def test_row14_cleanup_error_does_not_mask_original_error(server, pdf, page):
    class Boom(Exception):
        pass

    def during(pg):
        pg.close()
        raise Boom

    with pytest.raises(Boom):
        fill_page(page, PROFILE, pdf, during=during)


def test_row17_offscreen_and_display_none_fields_are_not_filled(server, pdf, page):
    profile = PROFILE.model_copy(update={"website": "https://jane.example"})
    started = time.monotonic()
    report = fill_page(page, profile, pdf)
    assert time.monotonic() - started < 5
    assert page.input_value("input[name=website]") == ""
    assert page.input_value("input[type=text][name=email]") == ""
    assert "website" not in report.skipped and "email" not in report.skipped


@pytest.mark.parametrize(
    ("label", "tag"),
    [
        ("Describe your experience building mobile apps", "textarea"),
        ("Tell us about a GitHub project you are proud of", "textarea"),
        ("What city would you like to relocate to?", "input"),
        ("Type your full legal name as signature", "input"),
        ("How did you hear about us? (LinkedIn, Indeed)", "input"),
        ("Desired work location", "input"),
        ("Preferred name", "input"),
        ("Preferred first name", "input"),
    ],
)
def test_row26_open_ended_questions_produce_no_action(label, tag):
    actions, skipped = plan(FULL, [_field(label=label, tag=tag, type="")], None)
    assert actions == []
    assert skipped == [label]


@pytest.mark.parametrize(
    "word",
    ["signature", "sign", "hear", "heard", "desired", "relocate", "relocation"]
    + ["describe", "why", "how", "what"],
)
def test_row26_each_new_excluded_word_blocks_a_short_label(word):
    actions, skipped = plan(FULL, [_field(label=f"{word} email")], None)
    assert actions == []
    assert skipped == [f"{word} email"]


@pytest.mark.parametrize(
    ("label", "expected"), [("Preferred phone", "p"), ("Preferred email", "e")]
)
def test_row26_preferred_phone_and_email_still_match(label, expected):
    actions, _ = plan(FULL, [_field(label=label)], None)
    assert [a.value for a in actions] == [expected]


def test_row26_textarea_limit_is_tighter_than_input_limit():
    four_words = "email address we use"
    actions, _ = plan(FULL, [_field(label=four_words, tag="textarea", type="")], None)
    assert actions == []
    actions, _ = plan(FULL, [_field(label=four_words)], None)
    assert [a.value for a in actions] == ["e"]
    actions, _ = plan(FULL, [_field(label="your email", tag="textarea", type="")], None)
    assert [a.value for a in actions] == ["e"]


def test_row27_hidden_file_input_is_still_uploaded(server, pdf, page):
    page.evaluate("document.querySelector('input[type=file]').style.display = 'none'")
    fill_page(page, PROFILE, pdf)
    assert page.evaluate("document.querySelector('input[type=file]').files.length") == 1


def test_row27_plan_keeps_invisible_file_but_not_invisible_text():
    fields = [
        _field(label="Resume", type="file", visible=False),
        _field(label="Email", visible=False),
    ]
    actions, skipped = plan(FULL, fields, "/r.pdf")
    assert [a.kind for a in actions] == ["file"]
    assert skipped == []


def test_row28_field_after_scrolling_is_still_filled(server, pdf, page):
    page.evaluate(
        "document.body.style.paddingBottom = '5000px';"
        " window.scrollTo(0, document.documentElement.scrollHeight)"
    )
    fill_page(page, PROFILE, pdf)
    assert page.input_value("input[name=first_name]") == "Jane"


def test_row18_readonly_field_is_skipped_and_others_still_filled(server, pdf, page):
    page.evaluate("document.querySelector('input[type=tel]').setAttribute('readonly', '')")
    report = fill_page(page, PROFILE, pdf)
    assert page.input_value("input[name=first_name]") == "Jane"
    assert "Phone" in report.skipped
    assert page.input_value("input[type=tel]") == ""


def test_row18_field_vanishing_after_discover_does_not_abort(server, pdf, page, monkeypatch):
    real_discover = fill_module.discover

    def discover_then_remove_email(pg):
        fields = real_discover(pg)
        pg.evaluate("document.querySelector('input[type=email]').remove()")
        return fields

    monkeypatch.setattr(fill_module, "discover", discover_then_remove_email)
    report = fill_page(page, PROFILE, pdf)
    assert any(s.startswith("Email") for s in report.skipped)
    assert page.input_value("input[name=first_name]") == "Jane"
    assert page.input_value("input[name=phone][type=tel]") == "555-0100"
    assert all(a.label != "Email" for a in report.filled)


_SUBMIT_BUTTON_ON_TOP = """() => {
  const b = document.querySelector('button[type=submit]');
  const r = b.getBoundingClientRect();
  return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2) === b;
}"""


def test_final1_banner_does_not_cover_the_page(server, pdf, page):
    assert page.evaluate(_SUBMIT_BUTTON_ON_TOP) is True
    fill_page(page, PROFILE, pdf)
    assert page.evaluate(_SUBMIT_BUTTON_ON_TOP) is True
    top = page.evaluate(
        "document.querySelector('input[name=first_name]').getBoundingClientRect().top"
    )
    height = page.evaluate("document.querySelector('[data-jobapply-banner]').offsetHeight")
    assert top >= height


def test_final1_released_banner_asks_to_check_resume_then_disappears(server, pdf, page):
    page.evaluate("document.documentElement.style.paddingTop = '3px'")
    fill_page(page, PROFILE, pdf)
    assert page.evaluate("document.documentElement.style.paddingTop") != "3px"
    _press_release(page)
    assert "請確認履歷檔有附上" in page.inner_text("[data-jobapply-banner]")
    page.wait_for_timeout(6500)
    assert page.locator("[data-jobapply-banner]").count() == 0  # observer 沒有把它插回來
    assert page.evaluate("document.documentElement.style.paddingTop") == "3px"


def test_final2_removed_banner_comes_back_and_still_releases(server, pdf, page):
    fill_page(page, PROFILE, pdf)
    page.evaluate("document.querySelector('[data-jobapply-banner]').remove()")
    page.wait_for_timeout(200)
    assert page.locator("[data-jobapply-release]").count() == 1
    _press_release(page)
    _submit_via(page, "requestSubmit")
    assert server.posts == 1


@pytest.mark.parametrize(
    "label",
    [
        "Cover letter (if not included in your resume)",
        "Cover Letter",
        "Autofill from resume",
        "Cover letter or resume",
    ],
)
def test_final3_file_fields_for_other_documents_are_not_uploaded(label):
    actions, skipped = plan(FULL, [_field(label=label, type="file")], "/r.pdf")
    assert actions == []
    assert skipped == [label]


@pytest.mark.parametrize("label", ["Resume/CV", "Resume", "Upload your CV", "Attach resume"])
def test_final3_resume_file_fields_are_uploaded(label):
    actions, _ = plan(FULL, [_field(label=label, type="file")], "/r.pdf")
    assert [(a.kind, a.value) for a in actions] == [("file", "/r.pdf")]


@pytest.mark.parametrize(
    "label",
    ["Resume for the company", "Resume what", "Please upload your very latest resume now"],
)
def test_final3_file_fields_also_get_excluded_words_and_word_limit(label):
    actions, skipped = plan(FULL, [_field(label=label, type="file")], "/r.pdf")
    assert actions == []
    assert skipped == [label]


@pytest.mark.parametrize(
    ("label", "tag", "expected"),
    [
        ("Your current city of residence today", "input", []),
        ("Your current city of residence", "input", ["c"]),
        ("your email address", "textarea", ["e"]),
    ],
)
def test_final4_word_limits(label, tag, expected):
    actions, _ = plan(FULL, [_field(label=label, tag=tag, type="")], None)
    assert [a.value for a in actions] == expected


def test_final4_filling_again_after_release_puts_the_guard_back(server, pdf, page):
    fill_page(page, PROFILE, pdf)
    _press_release(page)
    page.evaluate("document.querySelector('input[type=file]').value = ''")
    page.evaluate(_SUBMIT_ON_UPLOAD)
    report = fill_page(page, PROFILE, pdf)
    page.wait_for_timeout(400)
    assert server.posts == 0
    assert page.locator("[data-jobapply-banner]").count() == 1
    assert report.released is False
    _press_release(page)
    _submit_via(page, "requestSubmit")
    assert server.posts == 1


def test_final4_web_worker_fetch_is_blocked(server, pdf, page):
    fill_page(page, PROFILE, pdf)
    page.evaluate(
        """() => {
          const src = `fetch('${location.origin}/submit', {method: 'POST', body: 'x'})`
            + `.catch(() => 0)`;
          new Worker(URL.createObjectURL(new Blob([src])));
        }"""
    )
    page.wait_for_timeout(700)
    assert server.posts == 0


def test_final5_blocked_requests_do_not_keep_query_or_fragment(server, pdf, page):
    fill_page(page, PROFILE, pdf)
    page.evaluate("fetch('/submit?token=abc#frag', {method: 'POST', body: 'x'}).catch(() => 0)")
    page.wait_for_timeout(300)
    report = fill_page(page, PROFILE, pdf)
    assert len(report.blocked_requests) == 1
    entry = report.blocked_requests[0]
    assert entry == f"POST {server.url}submit"
    assert "token" not in entry and "frag" not in entry


def test_discover_marker_attributes_are_cleaned_up(server, pdf, page):
    fill_page(page, PROFILE, pdf)
    assert page.locator("[data-jobapply-idx]").count() == 0
