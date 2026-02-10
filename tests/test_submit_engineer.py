import io
import json
import os
import importlib
import sys
import zipfile
from pathlib import Path

from werkzeug.security import generate_password_hash


def load_app(tmp_path: Path):
    project_root = Path(__file__).resolve().parents[1]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    pdm_base = tmp_path / "PDM"
    web_base = tmp_path / "PDM_Web"

    os.environ["PDM_BASE"] = str(pdm_base)
    os.environ["PDM_WEB_BASE"] = str(web_base)

    import app as app_module
    app_module = importlib.reload(app_module)

    app_module.app.config.update(TESTING=True, SECRET_KEY="test-secret")

    # Create users.json
    web_base.mkdir(parents=True, exist_ok=True)
    users = {
        "eng": {
            "password_hash": generate_password_hash("pw"),
            "role": "engineer",
        }
        ,
        "appr": {
            "password_hash": generate_password_hash("pw"),
            "role": "approver",
        },
        "admin": {
            "password_hash": generate_password_hash("pw"),
            "role": "admin",
        }
    }
    app_module.USERS_FILE.write_text(json.dumps(users, indent=2), encoding="utf-8")

    return app_module

def login_client(app_module):
    client = app_module.app.test_client()
    resp = client.post(
        "/login",
        data={"username": "eng", "password": "pw"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    return client

def login_approver_client(app_module):
    client = app_module.app.test_client()
    resp = client.post(
        "/login",
        data={"username": "appr", "password": "pw"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    return client

def login_admin_client(app_module):
    client = app_module.app.test_client()
    resp = client.post(
        "/login",
        data={"username": "admin", "password": "pw"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    return client

def make_zip_bytes(filename: str, content: str) -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(filename, content)
    buf.seek(0)
    return buf

def test_engineer_can_submit_zip(tmp_path):
    app_module = load_app(tmp_path)

    project = "WidgetA"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    buf = make_zip_bytes("part.txt", "hello")
    client = login_client(app_module)

    resp = client.post(
        f"/submit/{project}",
        data={"zipfile": (buf, "upload.zip"), "submit_note": "Updated part geometry"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Submitted WidgetA successfully" in resp.data

    status_path = app_module.PROJECTS_DIR / project / "_STATUS.json"
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert status["state"] == "Submitted"
    assert status["latestSubmissionId"]
    assert status.get("note", "") == ""
    assert status.get("submittedNote", "") == "Updated part geometry"
    assert status.get("submittedFileAddresses", []) == ["part.txt"]
    assert status.get("submittedFolderAddresses", []) == []

    sub_root = app_module.SUBMISSIONS_DIR / project
    sub_id = status["latestSubmissionId"]
    assert (sub_root / sub_id / "upload.zip").exists()
    assert (sub_root / sub_id / "meta.json").exists()
    meta = json.loads((sub_root / sub_id / "meta.json").read_text(encoding="utf-8"))
    assert meta["submitNote"] == "Updated part geometry"
    assert meta.get("submittedFileAddresses", []) == ["part.txt"]
    assert meta.get("submittedFolderAddresses", []) == []

def test_engineer_can_download_selected_folder_as_zip(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetDL"
    root = app_module.PROJECTS_DIR / project
    (root / "cad").mkdir(parents=True, exist_ok=True)
    (root / "cad" / "part.txt").write_text("hello", encoding="utf-8")
    (root / "root.txt").write_text("root", encoding="utf-8")

    client = login_client(app_module)
    resp = client.get(f"/download/{project}?path=cad")
    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"

    buf = io.BytesIO(resp.data)
    with zipfile.ZipFile(buf, "r") as z:
        names = z.namelist()
    assert "part.txt" in names
    assert "root.txt" not in names

def test_engineer_can_download_selected_single_file(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetFileDL"
    root = app_module.PROJECTS_DIR / project
    root.mkdir(parents=True, exist_ok=True)
    payload = "single-file-content"
    (root / "only.txt").write_text(payload, encoding="utf-8")

    client = login_client(app_module)
    resp = client.get(f"/download/{project}?path=only.txt")
    assert resp.status_code == 200
    assert resp.data.decode("utf-8") == payload
    assert "attachment;" in resp.headers.get("Content-Disposition", "")
    assert "only.txt" in resp.headers.get("Content-Disposition", "")

def test_engineer_can_download_multiple_selected_files_as_one_zip(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetMultiFileDL"
    root = app_module.PROJECTS_DIR / project
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "a.txt").write_text("A", encoding="utf-8")
    (root / "docs" / "b.txt").write_text("B", encoding="utf-8")

    client = login_client(app_module)
    resp = client.get(f"/download/{project}?path=docs/a.txt&path=docs/b.txt")
    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"

    buf = io.BytesIO(resp.data)
    with zipfile.ZipFile(buf, "r") as z:
        names = sorted(z.namelist())
        assert names == ["docs/a.txt", "docs/b.txt"]
        assert z.read("docs/a.txt").decode("utf-8") == "A"
        assert z.read("docs/b.txt").decode("utf-8") == "B"

def test_download_rejects_folder_traversal(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetDL2"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = login_client(app_module)
    resp = client.get(f"/download/{project}?path=..%2F..")
    assert resp.status_code == 400

def test_engineer_can_submit_single_non_zip_file(tmp_path):
    app_module = load_app(tmp_path)

    project = "WidgetB"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = login_client(app_module)
    resp = client.post(
        f"/submit/{project}",
        data={"upload_files": (io.BytesIO(b"plain text"), "notes.txt"), "submit_note": "Added notes file"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Submitted WidgetB successfully" in resp.data

    status_path = app_module.PROJECTS_DIR / project / "_STATUS.json"
    status = json.loads(status_path.read_text(encoding="utf-8"))
    sub_id = status["latestSubmissionId"]

    sub_root = app_module.SUBMISSIONS_DIR / project
    zip_path = sub_root / sub_id / "upload.zip"
    assert zip_path.exists()
    with zipfile.ZipFile(zip_path, "r") as z:
        assert "notes.txt" in z.namelist()
        assert z.read("notes.txt") == b"plain text"

def test_engineer_can_submit_multiple_files_as_zip(tmp_path):
    app_module = load_app(tmp_path)

    project = "WidgetB2"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = login_client(app_module)
    resp = client.post(
        f"/submit/{project}",
        data={
            "upload_files": [
                (io.BytesIO(b"A"), "a.txt"),
                (io.BytesIO(b"B"), "b.txt"),
            ],
            "submit_note": "Uploaded two files"
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Submitted WidgetB2 successfully" in resp.data

    status_path = app_module.PROJECTS_DIR / project / "_STATUS.json"
    status = json.loads(status_path.read_text(encoding="utf-8"))
    sub_id = status["latestSubmissionId"]

    zip_path = app_module.SUBMISSIONS_DIR / project / sub_id / "upload.zip"
    assert zip_path.exists()
    with zipfile.ZipFile(zip_path, "r") as z:
        assert sorted(z.namelist()) == ["a.txt", "b.txt"]

def test_engineer_rejects_oversized_zip(tmp_path):
    app_module = load_app(tmp_path)
    app_module.MAX_UPLOAD_MB = 0

    project = "WidgetC"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    buf = make_zip_bytes("big.txt", "x")
    client = login_client(app_module)
    resp = client.post(
        f"/submit/{project}",
        data={"zipfile": (buf, "upload.zip"), "submit_note": "Oversize test"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"File too large. Max 0MB" in resp.data

    status_path = app_module.PROJECTS_DIR / project / "_STATUS.json"
    assert not status_path.exists()

    sub_root = app_module.SUBMISSIONS_DIR / project
    assert not sub_root.exists()

def test_submit_requires_login(tmp_path):
    app_module = load_app(tmp_path)

    project = "WidgetD"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = app_module.app.test_client()
    resp = client.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("a.txt", "x"), "upload.zip"), "submit_note": "Auth required test"},
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "/login" in resp.headers.get("Location", "")

def test_submit_invalid_project_name(tmp_path):
    app_module = load_app(tmp_path)
    client = login_client(app_module)

    resp = client.post(
        "/submit/.bad",
        data={"zipfile": (make_zip_bytes("a.txt", "x"), "upload.zip"), "submit_note": "Bad project test"},
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert resp.status_code == 400

def test_submit_missing_file(tmp_path):
    app_module = load_app(tmp_path)

    project = "WidgetE"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = login_client(app_module)
    resp = client.post(
        f"/submit/{project}",
        data={},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"No file uploaded" in resp.data

def test_submit_empty_filename(tmp_path):
    app_module = load_app(tmp_path)

    project = "WidgetF"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = login_client(app_module)
    resp = client.post(
        f"/submit/{project}",
        data={"zipfile": (io.BytesIO(b"zipdata"), "")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"No file uploaded" in resp.data

def test_submit_requires_non_empty_brief(tmp_path):
    app_module = load_app(tmp_path)

    project = "WidgetNoteReq"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = login_client(app_module)
    resp = client.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("a.txt", "x"), "upload.zip"), "submit_note": "   "},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Submission brief is required. Please add a note before submitting." in resp.data

    status_path = app_module.PROJECTS_DIR / project / "_STATUS.json"
    assert not status_path.exists()

def test_engineer_can_create_project_and_gets_one_row(tmp_path):
    app_module = load_app(tmp_path)
    client = login_client(app_module)

    resp = client.post(
        "/projects",
        data={"project_name": "WidgetNew"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Project WidgetNew created." in resp.data

    project_dir = app_module.PROJECTS_DIR / "WidgetNew"
    assert project_dir.exists()
    assert project_dir.is_dir()
    assert resp.data.count(b"<b>WidgetNew</b>") == 1

def test_create_project_rejects_duplicate_name(tmp_path):
    app_module = load_app(tmp_path)
    client = login_client(app_module)
    (app_module.PROJECTS_DIR / "WidgetDup").mkdir(parents=True, exist_ok=True)

    resp = client.post(
        "/projects",
        data={"project_name": "WidgetDup"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Project WidgetDup already exists." in resp.data

def test_create_project_forbids_approver(tmp_path):
    app_module = load_app(tmp_path)
    client = login_approver_client(app_module)

    resp = client.post(
        "/projects",
        data={"project_name": "WidgetNo"},
        follow_redirects=False,
    )
    assert resp.status_code == 403

def test_approver_routes_require_login(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetG"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = app_module.app.test_client()
    resp = client.get(f"/submissions/{project}", follow_redirects=False)
    assert resp.status_code == 302
    assert "/login" in resp.headers.get("Location", "")

    resp = client.post(f"/approve/{project}", data={"tag": "REV_X"}, follow_redirects=False)
    assert resp.status_code == 302
    assert "/login" in resp.headers.get("Location", "")

    resp = client.post(f"/reject/{project}", data={"reason": "Nope"}, follow_redirects=False)
    assert resp.status_code == 302
    assert "/login" in resp.headers.get("Location", "")

def test_approver_routes_forbid_engineer(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetH"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = login_client(app_module)
    resp = client.get(f"/submissions/{project}")
    assert resp.status_code == 403

    resp = client.post(f"/approve/{project}", data={"tag": "REV_X"})
    assert resp.status_code == 403

    resp = client.post(f"/reject/{project}", data={"reason": "Nope"})
    assert resp.status_code == 403

def test_approver_can_view_submissions(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetI"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = login_approver_client(app_module)
    resp = client.get(f"/submissions/{project}")
    assert resp.status_code == 200

def test_approver_actions_when_no_submission(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetJ"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    client = login_approver_client(app_module)
    resp = client.post(f"/approve/{project}", data={"tag": "REV_X"}, follow_redirects=True)
    assert resp.status_code == 200
    assert b"No submission found to approve." in resp.data

    resp = client.post(f"/reject/{project}", data={"reason": "Nope"}, follow_redirects=True)
    assert resp.status_code == 200
    assert b"Rejected WidgetJ: Nope" in resp.data

def test_full_approve_flow_publishes_release(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetK"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    # Engineer submits a ZIP
    eng = login_client(app_module)
    buf = make_zip_bytes("part.txt", "approved")
    resp = eng.post(
        f"/submit/{project}",
        data={"zipfile": (buf, "upload.zip"), "submit_note": "Ready for approval"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200

    # Approver publishes
    appr = login_approver_client(app_module)
    resp = appr.post(
        f"/approve/{project}",
        data={"tag": "REV_X"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Approved &amp; published WidgetK as REV_X." in resp.data

    status_path = app_module.PROJECTS_DIR / project / "_STATUS.json"
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert status["state"] == "Approved"
    assert status["releaseTag"] == "REV_X"

    # Project updated
    assert (app_module.PROJECTS_DIR / project / "part.txt").exists()

    # Released snapshot created
    released = app_module.RELEASED_DIR / f"{project}_REV_X"
    assert released.exists()
    assert (released / "part.txt").exists()

def test_approve_redirects_to_history_tab(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetHist"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    eng = login_client(app_module)
    resp = eng.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("part.txt", "approved"), "upload.zip"), "submit_note": "for history"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200

    appr = login_approver_client(app_module)
    resp = appr.post(
        f"/approve/{project}",
        data={"tag": "REV_H"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "/?tab=history" in resp.headers.get("Location", "")

def test_home_tabs_split_current_and_history(tmp_path):
    app_module = load_app(tmp_path)
    current_project = "WidgetCur"
    history_project = "WidgetDone"
    (app_module.PROJECTS_DIR / current_project).mkdir(parents=True, exist_ok=True)
    (app_module.PROJECTS_DIR / history_project).mkdir(parents=True, exist_ok=True)
    app_module.write_status(history_project, {"state": "Approved", "note": ""})

    client = login_client(app_module)

    resp = client.get("/?tab=current")
    assert resp.status_code == 200
    assert b"WidgetCur" in resp.data
    assert b"WidgetDone" not in resp.data

    resp = client.get("/?tab=history")
    assert resp.status_code == 200
    assert b"WidgetDone" in resp.data
    assert b"WidgetCur" not in resp.data

def test_engineer_rejected_project_stays_in_current_tab(tmp_path):
    app_module = load_app(tmp_path)
    current_project = "WidgetCur2"
    rejected_project = "WidgetRejected2"
    (app_module.PROJECTS_DIR / current_project).mkdir(parents=True, exist_ok=True)
    (app_module.PROJECTS_DIR / rejected_project).mkdir(parents=True, exist_ok=True)
    app_module.write_status(rejected_project, {"state": "Rejected", "reason": "bad", "note": ""})

    client = login_client(app_module)

    resp = client.get("/?tab=current")
    assert resp.status_code == 200
    assert b"WidgetCur2" in resp.data
    assert b"WidgetRejected2" in resp.data

    resp = client.get("/?tab=history")
    assert resp.status_code == 200
    assert b"WidgetRejected2" not in resp.data
    assert b"WidgetCur2" not in resp.data

def test_approver_history_tab_shows_approved_and_rejected_with_reason(tmp_path):
    app_module = load_app(tmp_path)
    submitted_project = "WidgetSub"
    approved_project = "WidgetApp"
    rejected_project = "WidgetRej"
    (app_module.PROJECTS_DIR / submitted_project).mkdir(parents=True, exist_ok=True)
    (app_module.PROJECTS_DIR / approved_project).mkdir(parents=True, exist_ok=True)
    (app_module.PROJECTS_DIR / rejected_project).mkdir(parents=True, exist_ok=True)

    app_module.write_status(approved_project, {"state": "Approved", "note": ""})
    app_module.write_status(rejected_project, {"state": "Rejected", "reason": "bad format", "note": ""})
    app_module.write_status(submitted_project, {"state": "Submitted", "note": ""})

    appr = login_approver_client(app_module)

    resp = appr.get("/?tab=current")
    assert resp.status_code == 200
    assert b"WidgetSub" in resp.data
    assert b"WidgetApp" not in resp.data
    assert b"WidgetRej" not in resp.data

    resp = appr.get("/?tab=history")
    assert resp.status_code == 200
    assert b"WidgetSub" not in resp.data
    assert b"WidgetApp" in resp.data
    assert b"WidgetRej" in resp.data
    assert b"bad format" in resp.data

def test_approver_home_lists_all_submissions_per_project(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetSubList"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    eng = login_client(app_module)
    resp = eng.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("a.txt", "1"), "upload.zip"), "submit_note": "first"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    first_status = json.loads((app_module.PROJECTS_DIR / project / "_STATUS.json").read_text(encoding="utf-8"))
    first_id = first_status["latestSubmissionId"]

    resp = eng.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("b.txt", "2"), "upload.zip"), "submit_note": "second"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    second_status = json.loads((app_module.PROJECTS_DIR / project / "_STATUS.json").read_text(encoding="utf-8"))
    second_id = second_status["latestSubmissionId"]

    appr = login_approver_client(app_module)
    resp = appr.get("/")
    assert resp.status_code == 200
    assert first_id.encode("utf-8") in resp.data
    assert second_id.encode("utf-8") in resp.data
    assert b"eng |" in resp.data

def test_approver_can_view_only_selected_submission(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetSubFilter"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    eng = login_client(app_module)
    resp = eng.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("a.txt", "1"), "upload.zip"), "submit_note": "first"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    first_id = json.loads((app_module.PROJECTS_DIR / project / "_STATUS.json").read_text(encoding="utf-8"))["latestSubmissionId"]

    resp = eng.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("b.txt", "2"), "upload.zip"), "submit_note": "second"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    second_id = json.loads((app_module.PROJECTS_DIR / project / "_STATUS.json").read_text(encoding="utf-8"))["latestSubmissionId"]

    appr = login_approver_client(app_module)
    resp = appr.get(f"/submissions/{project}?sub_id={first_id}")
    assert resp.status_code == 200
    assert first_id.encode("utf-8") in resp.data
    assert second_id.encode("utf-8") not in resp.data

def test_approver_can_approve_selected_submission_id(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetApproveOne"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    eng = login_client(app_module)
    resp = eng.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("first.txt", "A"), "upload.zip"), "submit_note": "first"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    first_id = json.loads((app_module.PROJECTS_DIR / project / "_STATUS.json").read_text(encoding="utf-8"))["latestSubmissionId"]

    resp = eng.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("second.txt", "B"), "upload.zip"), "submit_note": "second"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    second_id = json.loads((app_module.PROJECTS_DIR / project / "_STATUS.json").read_text(encoding="utf-8"))["latestSubmissionId"]
    assert first_id != second_id

    appr = login_approver_client(app_module)
    resp = appr.post(
        f"/approve/{project}",
        data={"tag": "REV_ONE", "sub_id": first_id},
        follow_redirects=True,
    )
    assert resp.status_code == 200

    assert (app_module.PROJECTS_DIR / project / "first.txt").exists()
    assert not (app_module.PROJECTS_DIR / project / "second.txt").exists()

def test_approver_reject_popup_requires_reason_and_rejects_selected_submission(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetRejectPopup"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    eng = login_client(app_module)
    resp = eng.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("one.txt", "1"), "upload.zip"), "submit_note": "for reject popup"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    sub_id = json.loads((app_module.PROJECTS_DIR / project / "_STATUS.json").read_text(encoding="utf-8"))["latestSubmissionId"]

    appr = login_approver_client(app_module)
    resp = appr.get(f"/reject_reason/{project}/{sub_id}")
    assert resp.status_code == 200
    assert b"Reject Submission" in resp.data

    resp = appr.post(
        f"/reject_reason/{project}/{sub_id}",
        data={"reason": "Needs rework"},
        follow_redirects=False,
    )
    assert resp.status_code == 200
    assert b"Rejected successfully" in resp.data

    status = json.loads((app_module.PROJECTS_DIR / project / "_STATUS.json").read_text(encoding="utf-8"))
    assert status["state"] == "Rejected"
    assert status["reason"] == "Needs rework"
    assert status["rejectedSubmissionId"] == sub_id

def test_reject_reason_is_tracked_per_submission(tmp_path):
    app_module = load_app(tmp_path)
    project = "WidgetPerSubmissionReason"
    (app_module.PROJECTS_DIR / project).mkdir(parents=True, exist_ok=True)

    eng = login_client(app_module)
    eng.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("a.txt", "1"), "upload.zip"), "submit_note": "first"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    first_id = json.loads((app_module.PROJECTS_DIR / project / "_STATUS.json").read_text(encoding="utf-8"))["latestSubmissionId"]

    appr = login_approver_client(app_module)
    appr.post(
        f"/reject/{project}",
        data={"sub_id": first_id, "reason": "reason one"},
        follow_redirects=True,
    )

    eng = login_client(app_module)
    eng.post(
        f"/submit/{project}",
        data={"zipfile": (make_zip_bytes("b.txt", "2"), "upload.zip"), "submit_note": "second"},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    second_id = json.loads((app_module.PROJECTS_DIR / project / "_STATUS.json").read_text(encoding="utf-8"))["latestSubmissionId"]

    appr = login_approver_client(app_module)
    appr.post(
        f"/reject/{project}",
        data={"sub_id": second_id, "reason": "reason two"},
        follow_redirects=True,
    )

    first_meta = json.loads((app_module.SUBMISSIONS_DIR / project / first_id / "meta.json").read_text(encoding="utf-8"))
    second_meta = json.loads((app_module.SUBMISSIONS_DIR / project / second_id / "meta.json").read_text(encoding="utf-8"))
    assert first_meta.get("reviewStatus") == "Rejected"
    assert first_meta.get("reviewReason") == "reason one"
    assert second_meta.get("reviewStatus") == "Rejected"
    assert second_meta.get("reviewReason") == "reason two"

def test_admin_can_create_user_and_update_password(tmp_path):
    app_module = load_app(tmp_path)
    admin = login_admin_client(app_module)

    resp = admin.post(
        "/admin/users",
        data={"username": "neweng", "password": "pw1", "role": "engineer"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"User neweng created." in resp.data

    resp = admin.post(
        "/admin/users/password/neweng",
        data={"new_password": "pw2"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Password updated for neweng." in resp.data

    # login with the updated password works
    client = app_module.app.test_client()
    resp = client.post(
        "/login",
        data={"username": "neweng", "password": "pw2"},
        follow_redirects=True,
    )
    assert resp.status_code == 200

def test_admin_routes_forbid_non_admin(tmp_path):
    app_module = load_app(tmp_path)
    eng = login_client(app_module)
    resp = eng.get("/admin/users")
    assert resp.status_code == 403
