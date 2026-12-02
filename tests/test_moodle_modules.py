"""Tests for Moodle modules: course resolution, reading, and file downloads."""

from __future__ import annotations

import io
import json
import os
import time

import httpx
import pytest
from docx import Document
from pptx import Presentation
from pypdf import PdfWriter

from moodle_cli import (
    assignments,
    calendar,
    client,
    courses,
    deadlines,
    formatting,
    grades,
    messages,
    reading,
    search,
)
from moodle_cli.config import AuthError


def _mock_courses(moodle_api):
    def handler(request: httpx.Request):
        body = request.content.decode()
        if "core_webservice_get_site_info" in body:
            return httpx.Response(200, json={"userid": 10})
        if "core_course_get_enrolled_courses_by_timeline_classification" in body:
            return httpx.Response(
                200,
                json={
                    "courses": [
                        {"id": 101, "fullname": "Data Structures", "shortname": "Data Structures-59-2027/1 - 27001"},
                        {"id": 102, "fullname": "Computer Networks", "shortname": "Computer Networks-592-2027/2 - 27002"},
                    ]
                },
            )
        if "core_course_get_contents" in body:
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "Week 1: Intro",
                        "summary": "",
                        "modules": [
                            {
                                "id": 500,
                                "modname": "resource",
                                "name": "Lecture 1",
                                "url": "https://moodle.runi.ac.il/2027/mod/resource/view.php?id=500",
                                "contents": [
                                    {
                                        "filename": "lecture1.txt",
                                        "fileurl": "https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/mod_resource/content/1/lecture1.txt",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            )
        return httpx.Response(404)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=handler)


def test_resolve_course_by_id_number_and_name(configured_site, moodle_api):
    _mock_courses(moodle_api)
    assert courses.resolve_course("101")["name"] == "Data Structures"
    assert courses.resolve_course("592")["id"] == 102
    assert courses.resolve_course("networks")["id"] == 102

    with pytest.raises(ValueError, match="No course matching"):
        courses.resolve_course("Quantum Physics")


def test_download_file_and_course_files(configured_site, moodle_api, tmp_path):
    _mock_courses(moodle_api)
    file_url = "https://moodle.runi.ac.il/2027/pluginfile.php/1/mod_resource/content/1/lecture1.txt"
    ws_url = "https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/mod_resource/content/1/lecture1.txt"
    moodle_api.get(ws_url).mock(
        return_value=httpx.Response(200, content=b"Hello lecture 1", headers={"content-type": "text/plain"})
    )

    out_file = tmp_path / "custom.txt"
    res = reading.download_file(file_url, dest=out_file)
    assert res["skipped"] is False
    assert res["bytes"] == 15
    assert out_file.read_bytes() == b"Hello lecture 1"

    # Second call without overwrite skips
    res2 = reading.download_file(file_url, dest=out_file)
    assert res2["skipped"] is True

    # Download entire course
    course_dir = tmp_path / "course_dl"
    summary = reading.download_course_files(101, dest_dir=course_dir)
    assert len(summary["downloaded"]) == 1
    assert not summary["errors"]
    saved = course_dir / "Week 1_ Intro" / "lecture1.txt"
    assert saved.read_bytes() == b"Hello lecture 1"


def test_download_rejects_foreign_host(configured_site):
    with pytest.raises(ValueError, match="configured Moodle site"):
        reading.download_file("https://evil.example.com/pluginfile.php/1/secret.pdf")


def test_formatting_sanitize_html_and_file_list():
    assert formatting.sanitize_filename("CON.pdf") == "_CON.pdf"
    assert formatting.sanitize_filename("nul") == "_nul"
    assert formatting.sanitize_filename("normal\u202ename.pdf") == "normalname.pdf"
    long_heb = "א" * 150 + ".pdf"
    sanitized = formatting.sanitize_filename(long_heb)
    assert len(sanitized.encode("utf-8")) <= formatting.MAX_FILENAME_BYTES
    assert sanitized.endswith(".pdf")

    html_in = "<style>body{color:red}</style><script>alert(1)</script><p>Hello &amp; <b>world</b></p>"
    assert formatting.html_to_text(html_in) == "Hello & world"

    # Missing fileurl or filename is safely skipped
    files = formatting.file_list(
        [
            {
                "files": [
                    {"filename": "ok.pdf", "fileurl": "https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/ok.pdf"},
                    {"filename": "structure"},
                    {"fileurl": "https://moodle.runi.ac.il/2027/pluginfile.php/1/noname"},
                ]
            }
        ]
    )
    assert files == [{"filename": "ok.pdf", "url": "https://moodle.runi.ac.il/2027/pluginfile.php/1/ok.pdf"}]


def test_client_500_retry_non_json_and_error_codes(configured_site, moodle_api, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)
    calls = {"n": 0}

    def retry_handler(request: httpx.Request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, json={"userid": 7})

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=retry_handler)
    assert client.call("core_webservice_get_site_info")["userid"] == 7
    assert calls["n"] == 2

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(
        return_value=httpx.Response(200, text="<html>Maintenance</html>")
    )
    with pytest.raises(client.MoodleError, match="non-JSON"):
        client.call("core_webservice_get_site_info")

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(
        return_value=httpx.Response(200, json={"exception": "moodle_exception", "errorcode": "invalidtoken", "message": "Invalid token"})
    )
    with pytest.raises(AuthError, match="invalidtoken"):
        client.call("core_webservice_get_site_info")

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(
        return_value=httpx.Response(200, json={"exception": "moodle_exception", "errorcode": "accessexception", "message": "No access"})
    )
    with pytest.raises(client.MoodleError, match="accessexception"):
        client.call("core_enrol_get_enrolled_users")


def test_reading_formats_security_and_error_redaction(configured_site, moodle_api, tmp_path):
    base_file = "https://moodle.runi.ac.il/2027/pluginfile.php/1/mod_resource/content/1"
    ws_base = "https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/mod_resource/content/1"

    # Negative offset rejected
    with pytest.raises(ValueError, match="offset"):
        reading.read_content(f"{base_file}/a.txt", offset=-1)

    # Path traversal rejected
    with pytest.raises(ValueError, match="configured Moodle site"):
        reading.read_content("https://moodle.runi.ac.il/2027/../2026/pluginfile.php/1/a.txt")

    # Page URL without ?id= rejected cleanly
    with pytest.raises(ValueError, match="numeric"):
        reading.read_content("https://moodle.runi.ac.il/2027/mod/page/view.php")

    # Cross-origin redirect rejected without following
    evil = moodle_api.get("https://evil.example/steal").mock(return_value=httpx.Response(200, content=b"evil"))
    moodle_api.get(f"{ws_base}/redir.txt").mock(
        return_value=httpx.Response(302, headers={"location": "https://evil.example/steal"})
    )
    with pytest.raises(ValueError, match="cross-origin"):
        reading.read_content(f"{base_file}/redir.txt")
    assert evil.call_count == 0

    # HTTP 404 error must NEVER leak wstoken
    moodle_api.get(f"{ws_base}/missing.txt").mock(return_value=httpx.Response(404))
    with pytest.raises(client.MoodleError) as exc_info:
        reading.read_content(f"{base_file}/missing.txt")
    assert "tok2027secretvalue" not in str(exc_info.value)

    # Streaming size cap aborts before reading past MAX_READ_BYTES
    moodle_api.get(f"{ws_base}/huge.txt").mock(
        return_value=httpx.Response(200, content=b"x" * 10, headers={"content-type": "text/plain", "content-length": str(reading.MAX_READ_BYTES + 1)})
    )
    with pytest.raises(ValueError, match="25 MB"):
        reading.read_content(f"{base_file}/huge.txt")

    # PDF, DOCX, PPTX, and ipynb extraction
    pdf_buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(pdf_buf)
    moodle_api.get(f"{ws_base}/sample.pdf").mock(
        return_value=httpx.Response(200, content=pdf_buf.getvalue(), headers={"content-type": "application/pdf"})
    )
    assert "--- page 1 ---" in reading.read_content(f"{base_file}/sample.pdf")["text"]

    docx_buf = io.BytesIO()
    doc = Document()
    doc.add_paragraph("Hello DOCX world")
    doc.save(docx_buf)
    moodle_api.get(f"{ws_base}/sample.docx").mock(
        return_value=httpx.Response(200, content=docx_buf.getvalue(), headers={"content-type": reading.DOCX})
    )
    assert "Hello DOCX world" in reading.read_content(f"{base_file}/sample.docx")["text"]

    pptx_buf = io.BytesIO()
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    tb = slide.shapes.add_textbox(0, 0, 1000000, 1000000)
    tb.text_frame.text = "Hello PPTX slide"
    prs.save(pptx_buf)
    moodle_api.get(f"{ws_base}/sample.pptx").mock(
        return_value=httpx.Response(200, content=pptx_buf.getvalue(), headers={"content-type": reading.PPTX})
    )
    assert "Hello PPTX slide" in reading.read_content(f"{base_file}/sample.pptx")["text"]

    nb_bytes = json.dumps({"cells": [{"cell_type": "code", "source": ["print(42)"]}]}).encode()
    moodle_api.get(f"{ws_base}/lab.ipynb").mock(
        return_value=httpx.Response(200, content=nb_bytes, headers={"content-type": "application/json"})
    )
    assert "print(42)" in reading.read_content(f"{base_file}/lab.ipynb")["text"]

    # Symlink destination refused
    if hasattr(os, "symlink"):
        real = tmp_path / "real.txt"
        real.write_text("orig", encoding="utf-8")
        link = tmp_path / "link.txt"
        link.symlink_to(real)
        with pytest.raises(ValueError, match="symlink"):
            reading.download_file(f"{base_file}/sample.pdf", dest=link, overwrite=True)


def test_download_course_deduplicates_filenames(configured_site, moodle_api, tmp_path):
    def handler(request: httpx.Request):
        body = request.content.decode()
        if "core_course_get_contents" in body:
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "Week 1",
                        "summary": "",
                        "modules": [
                            {
                                "id": 1,
                                "modname": "resource",
                                "name": "Part A",
                                "contents": [{"filename": "slides.pdf", "fileurl": "https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/a/slides.pdf"}],
                            },
                            {
                                "id": 2,
                                "modname": "resource",
                                "name": "Part B",
                                "contents": [{"filename": "slides.pdf", "fileurl": "https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/b/slides.pdf"}],
                            },
                        ],
                    }
                ],
            )
        return httpx.Response(404)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=handler)
    moodle_api.get("https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/a/slides.pdf").mock(
        return_value=httpx.Response(200, content=b"AAA", headers={"content-type": "application/pdf"})
    )
    moodle_api.get("https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/b/slides.pdf").mock(
        return_value=httpx.Response(200, content=b"BBB", headers={"content-type": "application/pdf"})
    )

    res = reading.download_course_files(101, dest_dir=tmp_path)
    assert len(res["downloaded"]) == 2
    assert (tmp_path / "Week 1" / "slides.pdf").read_bytes() == b"AAA"
    assert (tmp_path / "Week 1" / "slides (2).pdf").read_bytes() == b"BBB"


def test_unique_target_handles_long_colliding_utf8_names_and_atomic_no_overwrite(tmp_path, monkeypatch):
    # Two colliding >200-byte Hebrew filenames must terminate immediately and fit under 200 bytes
    used: set[tuple] = set()
    p1 = reading._unique_target(tmp_path, "א" * 120 + " 1.pdf", used)
    p2 = reading._unique_target(tmp_path, "א" * 120 + " 2.pdf", used)
    assert p1 != p2
    assert len(p1.name.encode("utf-8")) <= formatting.MAX_FILENAME_BYTES
    assert len(p2.name.encode("utf-8")) <= formatting.MAX_FILENAME_BYTES
    assert p2.name.endswith(" (2).pdf")

    # _publish_temp_file with overwrite=False must not overwrite even if os.link is unavailable
    existing = tmp_path / "dest.txt"
    existing.write_bytes(b"ORIGINAL")
    tmp_src = tmp_path / "incoming.part"
    tmp_src.write_bytes(b"NEW")
    monkeypatch.setattr(os, "link", lambda s, d: (_ for _ in ()).throw(OSError("no hardlinks")))
    skipped = reading._publish_temp_file(tmp_src, existing, overwrite=False)
    assert skipped is True
    assert existing.read_bytes() == b"ORIGINAL"
    assert not tmp_src.exists()

    # Case-insensitive section directory collision protection (macOS/Windows)
    used_ci: set[tuple[str, str]] = set()
    c1 = reading._unique_target(tmp_path / "Week 1", "slides.pdf", used_ci)
    c2 = reading._unique_target(tmp_path / "week 1", "slides.pdf", used_ci)
    assert c1.name == "slides.pdf" and c2.name == "slides (2).pdf"

    # KeyboardInterrupt during POSIX O_EXCL fallback cleans up the partial destination file
    if os.name != "nt":
        dest_int = tmp_path / "interrupted.bin"
        tmp_int = tmp_path / "interrupted.part"
        tmp_int.write_bytes(b"DATA")
        monkeypatch.setattr("shutil.copyfileobj", lambda src, dst: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            reading._publish_temp_file(tmp_int, dest_int, overwrite=False)
        assert not dest_int.exists()
        assert not tmp_int.exists()


def test_assignments_deadlines_calendar_grades_messages_search(configured_site, moodle_api):
    future_ts = int(time.time()) + 86400 * 3
    now_ts = int(time.time())

    def handler(request: httpx.Request):
        body = request.content.decode()
        if "core_webservice_get_site_info" in body:
            return httpx.Response(200, json={"userid": 10})
        if "core_course_get_enrolled_courses_by_timeline_classification" in body:
            return httpx.Response(
                200,
                json={"courses": [{"id": 101, "fullname": "Cloud &amp; SE", "shortname": "Cloud-3961-2027/1 - 101"}]},
            )
        if "mod_assign_get_assignments" in body:
            return httpx.Response(
                200,
                json={
                    "courses": [
                        {
                            "id": 101,
                            "fullname": "Cloud &amp; SE",
                            "assignments": [
                                {"id": 50, "cmid": 500, "name": "HW &amp; 1", "duedate": future_ts, "cutoffdate": 0, "timemodified": now_ts, "teamsubmission": 0}
                            ],
                        }
                    ]
                },
            )
        if "mod_assign_get_submission_status" in body:
            return httpx.Response(200, json={"lastattempt": {"submission": {"status": "reopened", "timemodified": 0}}})
        if "core_calendar_get_action_events_by_timesort" in body:
            return httpx.Response(
                200,
                json={"events": [{"id": 1, "name": "HW &amp; 1", "modulename": "assign", "course": None, "timesort": future_ts}], "lastid": 1},
            )
        if "core_calendar_get_calendar_events" in body:
            return httpx.Response(
                200,
                json={"events": [{"name": "Exam &amp; Review", "courseid": 101, "eventtype": "due", "timestart": future_ts, "timeduration": 0}]},
            )
        if "gradereport_user_get_grade_items" in body:
            return httpx.Response(200, json={"usergrades": []})
        if "mod_forum_get_forums_by_courses" in body:
            return httpx.Response(200, json=[{"id": 9, "course": 101, "type": "news", "name": "News", "numdiscussions": 1}])
        if "mod_forum_get_forum_discussions" in body:
            return httpx.Response(200, json={"discussions": [{"discussion": 77, "timemodified": now_ts, "created": now_ts, "numreplies": 1, "pinned": False}]})
        if "core_enrol_get_enrolled_users" in body:
            return httpx.Response(
                200,
                json=[
                    {"id": 99, "fullname": "Prof X", "roles": [{"shortname": "editingteacher"}]},
                    {"id": 100, "fullname": "TA Y", "roles": [{"shortname": "noneditingteacher"}]},
                ],
            )
        if "mod_forum_get_discussion_posts" in body:
            return httpx.Response(
                200,
                json={
                    "posts": [
                        {"id": 1, "parentid": 0, "author": {"id": 99, "fullname": "Prof X"}, "timecreated": None, "subject": "Hidden", "message": "x", "urls": {"view": "https://moodle.runi.ac.il/2027/p/1"}},
                        {"id": 2, "parentid": 0, "author": {"id": 99, "fullname": "Prof X"}, "timecreated": now_ts, "subject": "Update", "message": "<p>Hello</p>", "urls": {"view": "https://moodle.runi.ac.il/2027/p/2"}},
                    ]
                },
            )
        if "core_message_get_conversations" in body:
            return httpx.Response(200, json={"conversations": []})
        if "core_search_get_results" in body:
            return httpx.Response(200, json={"totalcount": 1, "results": [{"title": "HW 1", "componentname": "mod_assign", "areaname": "activity", "coursefullname": "Cloud", "content": "desc"}]})
        return httpx.Response(404)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=handler)

    # Assignments: reopened counts as pending, missing intro handled cleanly
    pending = assignments.list_assignments(status="pending")
    assert len(pending) == 1 and pending[0]["name"] == "HW & 1"
    detail = assignments.get_assignment(50)
    assert detail["description"] == ""

    # Deadlines: null course handled cleanly
    dl = deadlines.upcoming_deadlines()
    assert len(dl) == 1 and dl[0]["name"] == "HW & 1" and dl[0]["course"] == ""

    # Calendar
    cal = calendar.calendar_events()
    assert len(cal) == 1 and cal[0]["name"] == "Exam & Review" and cal[0]["course"] == "Cloud & SE"

    # Grades: empty usergrades doesn't crash
    assert grades.get_grades(101) == {"course_id": 101, "total": None, "items": []}

    # Messages: null timecreated skipped, valid staff post returned
    msgs = messages.staff_messages(days=7)
    assert len(msgs) == 1 and msgs[0]["subject"] == "Update"

    # Course staff includes noneditingteacher as TA
    staff = courses.get_course_staff(101)
    assert any(s["name"] == "TA Y" and s["role"] == "TA" for s in staff)

    # Search validation & results
    with pytest.raises(ValueError, match="empty"):
        search.search("   ")
    with pytest.raises(ValueError, match="page"):
        search.search("hw", page=-1)
    assert search.search("hw")["total"] == 1


def test_reading_site_year_prefers_longest_prefix_and_default_year():
    from moodle_cli.config import Config, save_config

    save_config(
        Config(
            base_url="https://moodle.uni.edu",
            default_year=2027,
            tokens={2025: "tok_root_old", 2026: "tok_nested", 2027: "tok_root_new"},
            site_urls={
                2025: "https://moodle.uni.edu",
                2026: "https://moodle.uni.edu/moodle",
                2027: "https://moodle.uni.edu",
            },
        )
    )
    # Nested /moodle/ path beats root / even though 2027 is default_year
    assert reading._site_year("https://moodle.uni.edu/moodle/pluginfile.php/1/a.pdf") == 2026
    # On tied root /, default_year (2027) beats older year (2025)
    assert reading._site_year("https://moodle.uni.edu/pluginfile.php/1/a.pdf") == 2027
    # Explicit preferred_year overrides default_year
    assert reading._site_year("https://moodle.uni.edu/pluginfile.php/1/a.pdf", preferred_year=2025) == 2025


def test_new_assignments_isolates_state_per_site_url(monkeypatch, moodle_api, tmp_path):
    from moodle_cli.config import save_token

    now_ts = int(time.time())
    future_ts = now_ts + 86400 * 3
    assign_payload = {
        "courses": [
            {
                "id": 101,
                "fullname": "CS",
                "assignments": [
                    {"id": 50, "cmid": 500, "name": "HW 1", "duedate": future_ts, "cutoffdate": 0, "timemodified": now_ts, "teamsubmission": 0}
                ],
            }
        ]
    }
    moodle_api.post("https://moodle.alpha.edu/webservice/rest/server.php").mock(
        return_value=httpx.Response(200, json=assign_payload)
    )
    moodle_api.post("https://moodle.beta.edu/webservice/rest/server.php").mock(
        return_value=httpx.Response(200, json=assign_payload)
    )

    monkeypatch.setenv("MOODLE_CLI_CONFIG", str(tmp_path / "alpha.json"))
    save_token(2027, "tok_alpha", site_url="https://moodle.alpha.edu")
    first_alpha = assignments.new_assignments(year=2027)
    assert first_alpha["first_run"] is True

    # Separate university config sharing the same MOODLE_CLI_DATA_DIR must still get its own first_run baseline
    monkeypatch.setenv("MOODLE_CLI_CONFIG", str(tmp_path / "beta.json"))
    save_token(2027, "tok_beta", site_url="https://moodle.beta.edu")
    first_beta = assignments.new_assignments(year=2027)
    assert first_beta["first_run"] is True

    # Separate account config on the SAME site and year sharing MOODLE_CLI_DATA_DIR must also get its own baseline
    monkeypatch.setenv("MOODLE_CLI_CONFIG", str(tmp_path / "alpha_second_account.json"))
    save_token(2027, "tok_alpha_2", site_url="https://moodle.alpha.edu")
    first_alpha_2 = assignments.new_assignments(year=2027)
    assert first_alpha_2["first_run"] is True


def test_client_flatten_nested_and_upload_draft_file(configured_site, moodle_api, tmp_path):
    flat = client._flatten(
        {
            "courseids": [5, 7],
            "plugindata": {
                "files_filemanager": 999,
                "onlinetext_editor": {"text": "<p>hi</p>", "format": 1, "itemid": 0},
            },
        }
    )
    assert flat == {
        "courseids[0]": 5,
        "courseids[1]": 7,
        "plugindata[files_filemanager]": 999,
        "plugindata[onlinetext_editor][text]": "<p>hi</p>",
        "plugindata[onlinetext_editor][format]": 1,
        "plugindata[onlinetext_editor][itemid]": 0,
    }

    from moodle_cli.config import get_site

    sample = tmp_path / "hw1.pdf"
    sample.write_bytes(b"%PDF-1.4\nhello")
    site = get_site()

    # Happy path
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/upload.php").mock(
        return_value=httpx.Response(200, json=[{"filename": "hw1.pdf", "itemid": 424242, "filepath": "/"}])
    )
    uploaded = client.upload_draft_file(site, sample, itemid=0)
    assert uploaded["itemid"] == 424242

    # Redirect rejected without leaking token
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/upload.php").mock(
        return_value=httpx.Response(302, headers={"location": "https://evil.example/steal"})
    )
    with pytest.raises(client.MoodleError, match="redirected"):
        client.upload_draft_file(site, sample)

    # invalidtoken raises AuthError
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/upload.php").mock(
        return_value=httpx.Response(200, json={"errorcode": "invalidtoken", "error": "Invalid token"})
    )
    with pytest.raises(AuthError):
        client.upload_draft_file(site, sample)

    # Per-file list error is surfaced and bare token echoes are redacted
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/upload.php").mock(
        return_value=httpx.Response(
            200, json=[{"errortype": "fileexists", "error": f"Bad upload for {site.token}"}]
        )
    )
    with pytest.raises(client.MoodleError) as exc_info:
        client.upload_draft_file(site, sample)
    assert "fileexists" in str(exc_info.value)
    assert site.token not in str(exc_info.value)

    # Invalid/zero or mismatched draft itemid raises MoodleError
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/upload.php").mock(
        return_value=httpx.Response(200, json=[{"filename": "hw1.pdf", "itemid": 0}])
    )
    with pytest.raises(client.MoodleError, match="invalid draft itemid"):
        client.upload_draft_file(site, sample)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/upload.php").mock(
        return_value=httpx.Response(200, json=[{"filename": "hw1.pdf", "itemid": 999}])
    )
    with pytest.raises(client.MoodleError, match="expected 424242"):
        client.upload_draft_file(site, sample, itemid=424242)

    # Explicit filename overrides path.name (symlink name preservation)
    captured_filename: list[bytes] = []

    def capture_upload(request: httpx.Request):
        captured_filename.append(request.content)
        return httpx.Response(200, json=[{"filename": "alias.pdf", "itemid": 424242}])

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/upload.php").mock(side_effect=capture_upload)
    client.upload_draft_file(site, sample, filename="alias.pdf")
    assert b'filename="alias.pdf"' in captured_filename[0]


def test_submit_assignment_files_text_draft_finalize_and_validation(configured_site, moodle_api, tmp_path):
    now_ts = int(time.time())
    future_ts = now_ts + 86400 * 5
    f1 = tmp_path / "report.pdf"
    f2 = tmp_path / "code.py"
    f1.write_bytes(b"%PDF-1.4 data")
    f2.write_text("print('ok')\n", encoding="utf-8")

    state = {
        "submissiondrafts": 1,
        "requiresubmissionstatement": 1,
        "status": "new",
        "canedit": True,
        "cansubmit": True,
        "locked": False,
        "submissionsenabled": True,
        "maxfiles": "2",
        "maxbytes": "100",
        "upload_itemids": [],
        "saved_bodies": [],
        "submitted_for_grading": [],
        "save_response": [],
        "draft_files": [],
        "saved_files": [],
        "saved_text": "",
        "teamsubmission": 0,
    }

    def rest_handler(request: httpx.Request):
        body = request.content.decode()
        if "mod_assign_get_assignments" in body:
            return httpx.Response(
                200,
                json={
                    "courses": [
                        {
                            "id": 101,
                            "fullname": "Algorithms",
                            "assignments": [
                                {
                                    "id": 50,
                                    "cmid": 500,
                                    "name": "HW 1",
                                    "duedate": future_ts,
                                    "cutoffdate": 0,
                                    "teamsubmission": state["teamsubmission"],
                                    "submissiondrafts": state["submissiondrafts"],
                                    "requiresubmissionstatement": state["requiresubmissionstatement"],
                                    "configs": [
                                        {"plugin": "file", "subtype": "assignsubmission", "name": "enabled", "value": "1"},
                                        {"plugin": "file", "subtype": "assignsubmission", "name": "maxfilesubmissions", "value": state["maxfiles"]},
                                        {"plugin": "file", "subtype": "assignsubmission", "name": "maxsubmissionsizebytes", "value": state["maxbytes"]},
                                        {"plugin": "onlinetext", "subtype": "assignsubmission", "name": "enabled", "value": "1"},
                                    ],
                                }
                            ],
                        }
                    ]
                },
            )
        if "mod_assign_get_submission_status" in body:
            plugins_list = []
            if state["status"] != "new":
                plugins_list.append(
                    {
                        "fileareas": [
                            {
                                "files": [
                                    {
                                        "filename": fn,
                                        "fileurl": f"https://moodle.runi.ac.il/2027/f/{fn}",
                                        **({"filesize": sz} if sz is not None else {}),
                                    }
                                    for fn, sz in state["saved_files"]
                                ]
                            }
                        ]
                    }
                )
                if state["saved_text"]:
                    plugins_list.append({"editorfields": [{"text": state["saved_text"]}]})
            sub_obj = {
                "status": state["status"],
                "timemodified": now_ts,
                "plugins": plugins_list,
            }
            sub_key = "teamsubmission" if state["teamsubmission"] else "submission"
            return httpx.Response(
                200,
                json={
                    "lastattempt": {
                        "canedit": state["canedit"],
                        "cansubmit": state["cansubmit"],
                        "locked": state["locked"],
                        "submissionsenabled": state["submissionsenabled"],
                        sub_key: sub_obj,
                    }
                },
            )
        if "mod_assign_save_submission" in body:
            from urllib.parse import parse_qs

            state["saved_bodies"].append(body)
            if not state["save_response"]:
                state["status"] = "draft" if state["submissiondrafts"] else "submitted"
                state["saved_files"] = list(state["draft_files"])
                parsed = parse_qs(body)
                if "plugindata[onlinetext_editor][text]" in parsed:
                    state["saved_text"] = parsed["plugindata[onlinetext_editor][text]"][0]
            return httpx.Response(200, json=state["save_response"])
        if "mod_assign_submit_for_grading" in body:
            state["submitted_for_grading"].append(body)
            state["status"] = "submitted"
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    def upload_handler(request: httpx.Request):
        body_bytes = request.content
        assert b'name="itemid"\r\n\r\n' in body_bytes
        after_id = body_bytes.split(b'name="itemid"\r\n\r\n', 1)[1].split(b"\r\n", 1)[0].decode()
        state["upload_itemids"].append(int(after_id))
        if b'filename="' in body_bytes:
            fn = body_bytes.split(b'filename="', 1)[1].split(b'"', 1)[0].decode()
            entry = (fn, None)
            if int(after_id) == 0:
                state["draft_files"] = [entry]
            elif all(existing_fn != fn for existing_fn, _ in state["draft_files"]):
                state["draft_files"].append(entry)
            return httpx.Response(200, json=[{"filename": fn, "itemid": 777001, "filepath": "/"}])
        return httpx.Response(200, json=[{"filename": "uploaded", "itemid": 777001, "filepath": "/"}])

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=rest_handler)
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/upload.php").mock(side_effect=upload_handler)

    # Validation: requires --accept-statement when finalizing
    with pytest.raises(ValueError, match="--accept-statement"):
        assignments.prepare_submission(50, files=[f1])

    # Validation: duplicate filename, size limit, count limit
    sub_dir = tmp_path / "dup"
    sub_dir.mkdir()
    dup_f1 = sub_dir / "report.pdf"
    dup_f1.write_bytes(b"abc")
    with pytest.raises(ValueError, match="Duplicate filename"):
        assignments.prepare_submission(50, files=[f1, dup_f1], draft=True)

    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 101)
    with pytest.raises(ValueError, match="exceeding"):
        assignments.prepare_submission(50, files=[big], draft=True)

    f3 = tmp_path / "extra.txt"
    f3.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="Too many files"):
        assignments.prepare_submission(50, files=[f1, f2, f3], draft=True)

    # Save as draft with 2 files + online text (reuses returned itemid 777001 on 2nd upload)
    draft_res = assignments.submit_assignment(50, files=[f1, f2], text="Hello <world>\nLine 2", draft=True)
    assert draft_res["status"] == "draft"
    assert draft_res["finalized"] is False
    assert state["upload_itemids"] == [0, 777001]
    assert len(state["submitted_for_grading"]) == 0
    assert "plugindata%5Bfiles_filemanager%5D=777001" in state["saved_bodies"][0]
    assert "Hello+%26lt%3Bworld%26gt%3B%3Cbr%3ELine+2" in state["saved_bodies"][0]

    # Finalize existing draft with --accept-statement
    fin_res = assignments.submit_assignment(50, finalize_draft=True, accept_statement=True)
    assert fin_res["status"] == "submitted"
    assert fin_res["finalized"] is True
    assert len(state["submitted_for_grading"]) == 1
    assert "acceptsubmissionstatement=1" in state["submitted_for_grading"][0]

    # Unlisted warning from mod_assign_save_submission fails closed and NEVER calls submit_for_grading
    state["status"] = "draft"
    state["submitted_for_grading"].clear()
    state["save_response"] = [{"warningcode": "filetypenotallowed", "message": "File type not allowed"}]
    with pytest.raises(client.MoodleError, match="filetypenotallowed"):
        assignments.submit_assignment(50, files=[f1], accept_statement=True)
    assert state["submitted_for_grading"] == []

    # --draft rejected when assignment has submissiondrafts=0; immediate submit still enforces --accept-statement
    state["save_response"] = []
    state["submissiondrafts"] = 0
    with pytest.raises(ValueError, match="does not support saving drafts"):
        assignments.prepare_submission(50, files=[f1], draft=True)
    with pytest.raises(ValueError, match="--accept-statement"):
        assignments.prepare_submission(50, files=[f1], draft=False, accept_statement=False)
    imm_res = assignments.submit_assignment(50, files=[f1], accept_statement=True)
    assert imm_res["status"] == "submitted"
    assert imm_res["finalized"] is True

    # Concurrency guard: changed expected_state aborts before uploading
    uploads_before = len(state["upload_itemids"])
    with pytest.raises(ValueError, match="changed while waiting for confirmation"):
        assignments.submit_assignment(
            50,
            files=[f1],
            accept_statement=True,
            expected_state={"status": "new", "timemodified": 0, "files": [], "text_sha256": ""},
        )
    assert len(state["upload_itemids"]) == uploads_before

    # Post-submit status mismatch raises MoodleError
    state["submissiondrafts"] = 1
    state["status"] = "new"
    orig_rest = rest_handler

    def stuck_draft_rest(request: httpx.Request):
        body = request.content.decode()
        if "mod_assign_submit_for_grading" in body:
            # Server returns empty warnings but leaves status in draft
            return httpx.Response(200, json=[])
        return orig_rest(request)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=stuck_draft_rest)
    with pytest.raises(client.MoodleError, match="expected 'submitted'"):
        assignments.submit_assignment(50, files=[f1], accept_statement=True)

    # HTTP 500 on mod_assign_save_submission is NOT retried
    save_attempts = 0

    def fail_500_save(request: httpx.Request):
        nonlocal save_attempts
        body = request.content.decode()
        if "mod_assign_save_submission" in body:
            save_attempts += 1
            return httpx.Response(500)
        return orig_rest(request)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=fail_500_save)
    with pytest.raises(httpx.HTTPStatusError):
        assignments.submit_assignment(50, files=[f1], draft=True)
    assert save_attempts == 1

    # Missing uploaded attachment in save-and-finalize aborts BEFORE mod_assign_submit_for_grading
    state["submitted_for_grading"].clear()

    def drop_file_rest(request: httpx.Request):
        body = request.content.decode()
        if "mod_assign_save_submission" in body:
            state["status"] = "draft"
            state["saved_files"] = [("report.pdf", f1.stat().st_size)]  # intentionally omit code.py
            return httpx.Response(200, json=[])
        return orig_rest(request)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=drop_file_rest)
    with pytest.raises(client.MoodleError, match="Skipped finalizing"):
        assignments.submit_assignment(50, files=[f1, f2], accept_statement=True)
    assert state["submitted_for_grading"] == []

    # Stale same-name attachment with mismatched filesize aborts before finalizing
    def wrong_size_rest(request: httpx.Request):
        body = request.content.decode()
        if "mod_assign_save_submission" in body:
            state["status"] = "draft"
            state["saved_files"] = [("report.pdf", 999)]  # wrong size
            return httpx.Response(200, json=[])
        return orig_rest(request)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=wrong_size_rest)
    with pytest.raises(client.MoodleError, match="size 999 != expected"):
        assignments.submit_assignment(50, files=[f1], accept_statement=True)
    assert state["submitted_for_grading"] == []

    # Missing online text in text-only submission aborts before finalizing
    def drop_text_rest(request: httpx.Request):
        body = request.content.decode()
        if "mod_assign_save_submission" in body:
            state["status"] = "draft"
            state["saved_text"] = ""
            return httpx.Response(200, json=[])
        return orig_rest(request)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=drop_text_rest)
    with pytest.raises(client.MoodleError, match="online text was empty"):
        assignments.submit_assignment(50, text="My answer", accept_statement=True)
    assert state["submitted_for_grading"] == []

    # Stale non-empty online text ("Prior answer") aborts before finalizing
    def stale_text_rest(request: httpx.Request):
        body = request.content.decode()
        if "mod_assign_save_submission" in body:
            state["status"] = "draft"
            state["saved_text"] = "<p>Prior answer</p>"
            return httpx.Response(200, json=[])
        return orig_rest(request)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=stale_text_rest)
    with pytest.raises(client.MoodleError, match="different from the submitted text"):
        assignments.submit_assignment(50, text="Updated answer", accept_statement=True)
    assert state["submitted_for_grading"] == []

    # Draft changing during upload is caught even when expected_state is None (--yes path)
    state["status"] = "new"
    state["saved_files"] = []
    state["saved_text"] = ""

    def mutate_during_upload(request: httpx.Request):
        resp = upload_handler(request)
        state["status"] = "draft"
        state["saved_files"] = [("teammate.pdf", 12)]
        return resp

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=orig_rest)
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/upload.php").mock(side_effect=mutate_during_upload)
    saves_before = len(state["saved_bodies"])
    with pytest.raises(ValueError, match="changed during file upload"):
        assignments.submit_assignment(50, files=[f1], draft=True)
    assert len(state["saved_bodies"]) == saves_before

    # Warning code echoing site token is redacted; partial save/finalize failure explains --finalize-draft
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/upload.php").mock(side_effect=upload_handler)
    from moodle_cli.config import get_site

    tok = get_site().token

    def fail_finalize_rest(request: httpx.Request):
        body = request.content.decode()
        if "mod_assign_submit_for_grading" in body:
            return httpx.Response(200, json=[{"warningcode": f"err_{tok}", "message": "failed"}])
        return orig_rest(request)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=fail_finalize_rest)
    with pytest.raises(client.MoodleError) as fin_exc:
        assignments.submit_assignment(50, files=[f1], accept_statement=True)
    assert "--finalize-draft" in str(fin_exc.value)
    assert tok not in str(fin_exc.value)

    # Team submission staying in draft returns finalized=False with warning, and image_page* files are preserved
    img_page = tmp_path / "image_page1.png"
    img_page.write_bytes(b"\x89PNG\r\n\x1a\n")
    state["teamsubmission"] = 1
    state["status"] = "new"
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=stuck_draft_rest)
    team_res = assignments.submit_assignment(50, files=[img_page], accept_statement=True)
    assert team_res["status"] == "draft"
    assert team_res["finalized"] is False
    assert any(f["filename"] == "image_page1.png" for f in team_res["files"])
    assert any("other group members" in w for w in team_res["warnings"])


def test_assignment_feedback_files_filter_editpdf_junk_and_discover_tomagrade(moodle_api):
    from moodle_cli.config import save_token

    save_token(2027, "tok2027secretvalue", private_token="priv2027secretvalue")

    def rest_handler(request: httpx.Request):
        body = request.content.decode()
        if "core_webservice_get_site_info" in body:
            return httpx.Response(200, json={"userid": 22329})
        if "tool_mobile_get_autologin_key" in body:
            assert "MoodleMobile" in request.headers.get("user-agent", "")
            return httpx.Response(
                200,
                json={
                    "key": "autologinkey123",
                    "autologinurl": "https://moodle.runi.ac.il/2027/admin/tool/mobile/autologin.php",
                },
            )
        if "mod_assign_get_assignments" in body:
            return httpx.Response(
                200,
                json={
                    "courses": [
                        {
                            "id": 102,
                            "fullname": "Computer Networks",
                            "assignments": [
                                {"id": 10, "cmid": 50001, "name": "EditPDF HW", "duedate": 0, "cutoffdate": 0},
                                {"id": 11, "cmid": 53001, "name": "TomaGrade HW", "duedate": 0, "cutoffdate": 0},
                            ],
                        }
                    ]
                },
            )
        if "mod_assign_get_submission_status" in body and "assignid=10" in body:
            return httpx.Response(
                200,
                json={
                    "lastattempt": {"submission": {"status": "submitted", "timemodified": 0, "plugins": []}, "gradingstatus": "graded"},
                    "feedback": {
                        "gradefordisplay": "95.00 / 100.00",
                        "plugins": [
                            {
                                "type": "editpdf",
                                "fileareas": [
                                    {"area": "download", "files": [{"filename": "graded.pdf", "fileurl": "https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/assignfeedback_editpdf/download/1/graded.pdf"}]},
                                    {"area": "combined", "files": [{"filename": "combined.pdf", "fileurl": "https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/assignfeedback_editpdf/combined/1/combined.pdf"}]},
                                    {"area": "stamps", "files": [{"filename": "tick.png", "fileurl": "https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/assignfeedback_editpdf/stamps/1/tick.png"}]},
                                ],
                            }
                        ],
                    },
                },
            )
        if "mod_assign_get_submission_status" in body and "assignid=11" in body:
            return httpx.Response(
                200,
                json={
                    "lastattempt": {"submission": {"status": "submitted", "timemodified": 0, "plugins": []}, "gradingstatus": "graded"},
                    "feedback": {
                        "gradefordisplay": "97.00 / 100.00",
                        "plugins": [
                            {
                                "type": "editpdf",
                                "fileareas": [
                                    {"area": "download", "files": []},
                                    {"area": "combined", "files": [{"filename": "combined.pdf", "fileurl": "https://moodle.runi.ac.il/2027/webservice/pluginfile.php/1/assignfeedback_editpdf/combined/2/combined.pdf"}]},
                                ],
                            },
                            {"type": "file", "fileareas": [{"area": "feedback_files", "files": []}]},
                        ],
                    },
                },
            )
        return httpx.Response(404)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=rest_handler)
    moodle_api.post("https://moodle.runi.ac.il/2027/admin/tool/mobile/autologin.php").mock(
        return_value=httpx.Response(
            303,
            headers={
                "location": "https://moodle.runi.ac.il/2027/my/",
                "set-cookie": "MoodleSession2027=websess123; Path=/",
            },
        )
    )
    moodle_api.get("https://moodle.runi.ac.il/2027/mod/assign/view.php?id=50001").mock(
        return_value=httpx.Response(
            200,
            text=(
                '<html><body>'
                '<a href="https://[::1:badport/broken">bad</a>'
                '<a href="https://moodle.runi.ac.il/2027/plagiarism/tomagrade/getfile.php?cmid=50001&amp;userid=22329">'
                'Press here to view the graded submission</a>'
                '</body></html>'
            ),
        )
    )
    moodle_api.get("https://moodle.runi.ac.il/2027/mod/assign/view.php?id=53001").mock(
        return_value=httpx.Response(
            200,
            text=(
                '<html><body><table><tr><th>Feedback files</th>'
                '<td><a href="https://moodle.runi.ac.il/2027/plagiarism/tomagrade/getfile.php?cmid=53001&amp;userid=22329">'
                'Press here to view the graded submission</a></td></tr></table></body></html>'
            ),
        )
    )

    # 1. EditPDF keeps download/graded.pdf, strips combined.pdf/stamps, merges TomaGrade, and skips malformed anchors
    a10 = assignments.get_assignment(10)
    assert [f["filename"] for f in a10["feedback_files"]] == ["graded.pdf", "Graded submission (TomaGrade)"]

    # 2. TomaGrade assignment discovers the getfile.php link via web session
    a11 = assignments.get_assignment(11)
    assert a11["feedback_files"] == [
        {
            "filename": "Graded submission (TomaGrade)",
            "url": "https://moodle.runi.ac.il/2027/plagiarism/tomagrade/getfile.php?cmid=53001&userid=22329",
        }
    ]


def test_download_and_read_tomagrade_web_session_file(moodle_api, tmp_path):
    from moodle_cli.config import save_token

    save_token(2027, "tok2027secretvalue", private_token="priv2027secretvalue")

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    pdf_buf = io.BytesIO()
    writer.write(pdf_buf)
    pdf_bytes = pdf_buf.getvalue()

    def rest_handler(request: httpx.Request):
        body = request.content.decode()
        if "core_webservice_get_site_info" in body:
            return httpx.Response(200, json={"userid": 22329})
        if "tool_mobile_get_autologin_key" in body:
            return httpx.Response(
                200,
                json={
                    "key": "autologinkey123",
                    "autologinurl": "https://moodle.runi.ac.il/2027/admin/tool/mobile/autologin.php",
                },
            )
        return httpx.Response(404)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=rest_handler)
    moodle_api.post("https://moodle.runi.ac.il/2027/admin/tool/mobile/autologin.php").mock(
        return_value=httpx.Response(
            303,
            headers={
                "location": "https://moodle.runi.ac.il/2027/my/",
                "set-cookie": "MoodleSession2027=websess123; Path=/",
            },
        )
    )

    toma_url = "https://moodle.runi.ac.il/2027/plagiarism/tomagrade/getfile.php?cmid=53001&userid=22329"
    cdn_url = "https://files.tomagrade.example/signed/ex1_graded.pdf?sig=abc"

    def cdn_handler(request: httpx.Request):
        # MoodleSession cookie must never be forwarded off-origin
        assert "MoodleSession" not in request.headers.get("cookie", "")
        return httpx.Response(
            200,
            content=pdf_bytes,
            headers={
                "content-type": "application/pdf",
                "content-disposition": 'attachment; filename="Ex1_graded_97.pdf"',
            },
        )

    moodle_api.get(toma_url).mock(
        return_value=httpx.Response(302, headers={"location": cdn_url})
    )
    moodle_api.get(cdn_url).mock(side_effect=cdn_handler)

    res = reading.download_file(toma_url, dest=tmp_path)
    assert res["skipped"] is False
    assert res["filename"] == "Ex1_graded_97.pdf"
    assert (tmp_path / "Ex1_graded_97.pdf").read_bytes() == pdf_bytes

    read_res = reading.read_content(toma_url)
    assert read_res["name"] == "Ex1_graded_97.pdf"
    assert "--- page 1 ---" in read_res["text"]


def test_tomagrade_download_requires_private_token(configured_site):
    toma_url = "https://moodle.runi.ac.il/2027/plagiarism/tomagrade/getfile.php?cmid=53001&userid=22329"
    with pytest.raises(AuthError, match="mdl auth login"):
        reading.download_file(toma_url)


def test_websession_security_boundaries_refresh_and_content_disposition(moodle_api, tmp_path):
    from moodle_cli import websession
    from moodle_cli.config import get_site, save_token

    save_token(2027, "tok2027secretvalue", private_token="priv2027secretvalue")
    site = get_site(2027)
    toma_url = "https://moodle.runi.ac.il/2027/plagiarism/tomagrade/getfile.php?cmid=53001&userid=22329"

    # 1. Content-Disposition parsing: boundary, RFC 5987 charset, control chars, traversal
    assert reading._filename_from_content_disposition('attachment; x-filename="wrong.pdf"; filename="right.pdf"') == "right.pdf"
    assert reading._filename_from_content_disposition("attachment; filename*=UTF-8''ex1%20%D7%A6%D7%99%D7%95%D7%9F.pdf") == "ex1 ציון.pdf"
    assert reading._filename_from_content_disposition("attachment; filename*=ISO-8859-1''caf%E9.pdf") == "café.pdf"
    assert reading._filename_from_content_disposition("attachment; filename*=UTF-8''..%2F..%2Fevil%0d%0aname.pdf") == "evilname.pdf"

    # 2. Failed autologin (redirect to /login/ even with MoodleSession cookie) raises AuthError and does not cache
    def rest_handler(request: httpx.Request):
        body = request.content.decode()
        if "core_webservice_get_site_info" in body:
            return httpx.Response(200, json={"userid": 22329})
        if "tool_mobile_get_autologin_key" in body:
            return httpx.Response(
                200,
                json={
                    "key": "k1",
                    "autologinurl": "https://moodle.runi.ac.il/2027/admin/tool/mobile/autologin.php",
                },
            )
        return httpx.Response(404)

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=rest_handler)
    moodle_api.post("https://moodle.runi.ac.il/2027/admin/tool/mobile/autologin.php").mock(
        return_value=httpx.Response(
            303,
            headers={
                "location": "https://moodle.runi.ac.il/2027/login/index.php",
                "set-cookie": "MoodleSession2027=anon_sess; Path=/",
            },
        )
    )
    with pytest.raises(AuthError, match="did not establish"):
        websession.get_web_session_cookies(site)
    assert websession._load_cached_cookies(site) is None

    # 3. Untrusted autologinurl (wrong site path / off-origin) is rejected
    def untrusted_autologin_rest(request: httpx.Request):
        if "core_webservice_get_site_info" in request.content.decode():
            return httpx.Response(200, json={"userid": 22329})
        return httpx.Response(
            200,
            json={"key": "k2", "autologinurl": "https://evil.example/admin/tool/mobile/autologin.php"},
        )

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=untrusted_autologin_rest)
    with pytest.raises(ValueError, match="untrusted Moodle autologin URL"):
        websession.get_web_session_cookies(site)

    # 4. Stale cached cookie triggers single refresh on SSO redirect, and same-host different-port + bounce-back
    #    never receive MoodleSession cookies (nor Set-Cookie from the redirect response)
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=rest_handler)
    moodle_api.post("https://moodle.runi.ac.il/2027/admin/tool/mobile/autologin.php").mock(
        return_value=httpx.Response(
            303,
            headers={
                "location": "https://moodle.runi.ac.il/2027/my/",
                "set-cookie": "MoodleSession2027=fresh_sess; Path=/",
            },
        )
    )
    websession._save_cached_cookies(site, {"MoodleSession2027": "stale_sess"})
    other_port_url = "https://moodle.runi.ac.il:8443/signed/report.pdf"
    bounce_url = "https://moodle.runi.ac.il/2027/bounce-target.pdf"

    def toma_handler(request: httpx.Request):
        if "stale_sess" in request.headers.get("cookie", ""):
            return httpx.Response(303, headers={"location": "https://auth.runi.ac.il/saml/sso"})
        assert "fresh_sess" in request.headers.get("cookie", "")
        return httpx.Response(
            302,
            headers={
                "location": other_port_url,
                "set-cookie": "MoodleSession2027=rotated_sess; Path=/",
            },
        )

    def other_port_handler(request: httpx.Request):
        assert "MoodleSession" not in request.headers.get("cookie", "")
        return httpx.Response(302, headers={"location": bounce_url})

    def bounce_handler(request: httpx.Request):
        assert "MoodleSession" not in request.headers.get("cookie", "")
        return httpx.Response(200, content=b"PDFDATA", headers={"content-type": "text/plain"})

    moodle_api.get(toma_url).mock(side_effect=toma_handler)
    moodle_api.get(other_port_url).mock(side_effect=other_port_handler)
    moodle_api.get(bounce_url).mock(side_effect=bounce_handler)

    dl = reading.download_file(toma_url, dest=tmp_path)
    assert (tmp_path / dl["filename"]).read_bytes() == b"PDFDATA"

    # 5. External 403 does NOT evict the healthy cached Moodle session
    ext_403_url = "https://cdn.tomagrade.example/expired-sig.pdf"
    moodle_api.get(toma_url).mock(return_value=httpx.Response(302, headers={"location": ext_403_url}))
    moodle_api.get(ext_403_url).mock(return_value=httpx.Response(403))
    with pytest.raises(AuthError, match="HTTP 403"):
        reading.download_file(toma_url, dest=tmp_path / "x.pdf")
    assert websession._load_cached_cookies(site) == {"MoodleSession2027": "fresh_sess"}

    # 6. HTTP 200 JSON error on getfile.php without Content-Disposition raises MoodleError (not saved as .json)
    moodle_api.get(toma_url).mock(
        return_value=httpx.Response(
            200,
            json={"error": "File not found", "errorcode": "filenotfound"},
            headers={"content-type": "application/json"},
        )
    )
    with pytest.raises(client.MoodleError, match="File not found"):
        reading.download_file(toma_url, dest=tmp_path)

    # 7. Insecure http:// redirect is refused
    moodle_api.get(toma_url).mock(
        return_value=httpx.Response(302, headers={"location": "http://cdn.tomagrade.example/file.pdf"})
    )
    with pytest.raises(ValueError, match="insecure redirect"):
        reading.download_file(toma_url, dest=tmp_path / "insecure.pdf")

    # 8. HTTP 200 non-login HTML error page (even with a "Log in" link) is rejected WITHOUT evicting healthy session
    existing_pdf = tmp_path / "existing.pdf"
    existing_pdf.write_bytes(b"%PDF-orig")
    moodle_api.get(toma_url).mock(
        return_value=httpx.Response(
            200,
            text='<html><body>File not found. <a href="/2027/login/index.php">Log in</a></body></html>',
            headers={"content-type": "text/html"},
        )
    )
    with pytest.raises(client.MoodleError, match="HTML page"):
        reading.read_content(toma_url)
    assert websession._load_cached_cookies(site) == {"MoodleSession2027": "fresh_sess"}
    with pytest.raises(client.MoodleError, match="HTML page"):
        reading.download_file(toma_url, dest=existing_pdf, overwrite=True)
    assert existing_pdf.read_bytes() == b"%PDF-orig"
    assert websession._load_cached_cookies(site) == {"MoodleSession2027": "fresh_sess"}

    # 9. Autologin redirecting to /my/ without setting a MoodleSession cookie itself fails (no anonymous caching)
    websession.clear_cached_session(site)
    moodle_api.post("https://moodle.runi.ac.il/2027/admin/tool/mobile/autologin.php").mock(
        return_value=httpx.Response(303, headers={"location": "https://moodle.runi.ac.il/2027/my/"})
    )
    with pytest.raises(AuthError, match="did not establish"):
        websession.get_web_session_cookies(site)
    assert websession._load_cached_cookies(site) is None

    # 10. autologinkeygenerationlockout returns a friendly rate-limit message
    def lockout_rest(request: httpx.Request):
        if "core_webservice_get_site_info" in request.content.decode():
            return httpx.Response(200, json={"userid": 22329})
        return httpx.Response(
            200,
            json={"exception": "moodle_exception", "errorcode": "autologinkeygenerationlockout", "message": "lockout"},
        )

    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=lockout_rest)
    with pytest.raises(client.MoodleError, match="rate-limits"):
        websession.get_web_session_cookies(site)

    # 11. clear_web_sessions(year) is scoped to the active config profile and year
    other_profile_file = tmp_path / "data" / "state" / "web_session_otherprofile_2027_abcdef.json"
    other_profile_file.parent.mkdir(parents=True, exist_ok=True)
    other_profile_file.write_text('{"cookies": {"MoodleSession2027": "other"}}', encoding="utf-8")
    websession._save_cached_cookies(site, {"MoodleSession2027": "mine"})
    my_file = websession._session_state_file(site)
    assert my_file.exists()
    websession.clear_web_sessions(2027)
    assert not my_file.exists()
    assert other_profile_file.exists()

    # 12. Duplicate-path MoodleSession cookies (e.g. / and /2027/) do not raise CookieConflict and prefer /2027/
    moodle_api.post("https://moodle.runi.ac.il/2027/webservice/rest/server.php").mock(side_effect=rest_handler)
    moodle_api.post("https://moodle.runi.ac.il/2027/admin/tool/mobile/autologin.php").mock(
        return_value=httpx.Response(
            303,
            headers=[
                ("location", "https://moodle.runi.ac.il/2027/my/"),
                ("set-cookie", "MoodleSession2027=root_sess; Path=/"),
                ("set-cookie", "MoodleSession2027=year_sess; Path=/2027/"),
            ],
        )
    )
    assert websession.get_web_session_cookies(site) == {"MoodleSession2027": "year_sess"}

    # 13. HTTP 200 login HTML on a cached session clears cache, refreshes once, and succeeds on retry
    websession._save_cached_cookies(site, {"MoodleSession2027": "expired_sess"})

    def html_then_file_handler(request: httpx.Request):
        if "expired_sess" in request.headers.get("cookie", ""):
            return httpx.Response(
                200,
                text='<html><body><form action="/2027/login/index.php"><input type="password" name="password"></form></body></html>',
                headers={"content-type": "text/html"},
            )
        assert "year_sess" in request.headers.get("cookie", "")
        return httpx.Response(200, content=b"RECOVERED", headers={"content-type": "text/plain"})

    moodle_api.get(toma_url).mock(side_effect=html_then_file_handler)
    recovered = reading.read_content(toma_url)
    assert recovered["text"] == "RECOVERED"

    # 14. fetch_web_html also refreshes once when a cached session returns an HTTP 200 login form
    websession._save_cached_cookies(site, {"MoodleSession2027": "expired_sess"})
    assign_page = "https://moodle.runi.ac.il/2027/mod/assign/view.php?id=53001"

    def html_page_handler(request: httpx.Request):
        if "expired_sess" in request.headers.get("cookie", ""):
            return httpx.Response(200, text='<form action="/2027/login/index.php"><input name="logintoken"></form>')
        assert "year_sess" in request.headers.get("cookie", "")
        return httpx.Response(200, text="<html><body>Assignment OK</body></html>")

    moodle_api.get(assign_page).mock(side_effect=html_page_handler)
    assert "Assignment OK" in websession.fetch_web_html(site, assign_page)

    # 15. Confirmed login HTML or auth redirect on a fresh session clears the rejected cookie and raises AuthError
    websession.clear_cached_session(site)
    moodle_api.get(assign_page).mock(
        return_value=httpx.Response(200, text='<form action="/2027/login/index.php"><input name="logintoken"></form>')
    )
    with pytest.raises(AuthError, match="rejected"):
        websession.fetch_web_html(site, assign_page)
    assert websession._load_cached_cookies(site) is None

    moodle_api.get(toma_url).mock(
        return_value=httpx.Response(303, headers={"location": "https://moodle.runi.ac.il/2027/login/index.php"})
    )
    with pytest.raises(AuthError, match="rejected"):
        reading.download_file(toma_url, dest=tmp_path / "rej.pdf")
    assert websession._load_cached_cookies(site) is None

    # 16. Explicit .json attachment on web feedback route is preserved byte-for-byte
    raw_json_bytes = b'{"error":false,"score":97}\n'
    moodle_api.get(toma_url).mock(
        return_value=httpx.Response(
            200,
            content=raw_json_bytes,
            headers={
                "content-type": "application/json",
                "content-disposition": 'attachment; filename="grading_report.json"',
            },
        )
    )
    json_dl = reading.download_file(toma_url, dest=tmp_path)
    assert json_dl["filename"] == "grading_report.json"
    assert (tmp_path / "grading_report.json").read_bytes() == raw_json_bytes
