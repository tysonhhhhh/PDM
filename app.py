import io
import json
import os
import re
import shutil
import threading
import zipfile
import hashlib
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Optional

from flask import Flask, request, session, redirect, url_for, abort, send_file, render_template_string, flash
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
from flask import render_template
from storage import PDMStorage


APP_NAME = "PDM Lite (Flask)"
def env_path(var_name: str, default: str) -> Path:
    return Path(os.getenv(var_name, default))

BASE = env_path("PDM_BASE", "/var/www/pdm/PDM/PDM")
WEB_BASE = env_path("PDM_WEB_BASE", "/var/www/pdm/PDM/PDM_Web")
BROWSE_ROOT = env_path("PDM_BROWSE_ROOT", "/home/weldmatic/RM2000")
LOGS_DIR = env_path("PDM_LOG_DIR", str(WEB_BASE / "_Logs"))

PROJECTS_DIR = BASE / "Projects"
RELEASED_DIR = BASE / "Released"
SUBMISSIONS_DIR = BASE / "Submissions"

DB_FILE = WEB_BASE / "pdm.db"
WEB_LOG = LOGS_DIR / "pdm_web.log"

MAX_UPLOAD_MB = 500  # adjust if needed for SolidWorks zips
ALLOWED_UPLOAD_EXT = {".zip"}
PROJECT_REF_SEP = "::"

app = Flask(__name__)
app.secret_key = os.getenv("PDM_SECRET_KEY", "CHANGE_THIS_TO_A_LONG_RANDOM_SECRET")  # IMPORTANT
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    TEMPLATES_AUTO_RELOAD=True,
)
app.jinja_env.auto_reload = True

IO_LOCK = threading.Lock()
STORE = PDMStorage(
    web_base=WEB_BASE,
    db_file=DB_FILE,
    projects_dir=PROJECTS_DIR,
    submissions_dir=SUBMISSIONS_DIR,
)

FS_ROOTS = {
    "Projects": PROJECTS_DIR,
    "Released": RELEASED_DIR,
    "Submissions": SUBMISSIONS_DIR,
    "Logs": LOGS_DIR,
}

@app.after_request
def add_no_cache_headers(resp):
    # Ensure browser refresh fetches latest HTML instead of cached pages.
    if (resp.mimetype or "").startswith("text/html"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


# -----------------------
# Logging
# -----------------------
def log(msg: str) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{datetime.now().isoformat(timespec='seconds')} {msg}\n"
    with IO_LOCK:
        with WEB_LOG.open("a", encoding="utf-8") as f:
            f.write(line)


# -----------------------
# Users / Auth
# -----------------------
def load_users() -> Dict[str, Dict[str, Any]]:
    return STORE.load_users()

def upsert_user(username: str, password_hash: str, role: str) -> None:
    STORE.upsert_user(username, password_hash, role)

def set_user_password(username: str, password_hash: str) -> bool:
    return STORE.set_user_password(username, password_hash)

def set_user_role(username: str, role: str) -> bool:
    return STORE.set_user_role(username, role)

def current_user() -> Optional[str]:
    return session.get("user")

def current_role() -> Optional[str]:
    return session.get("role")

def require_login():
    if not current_user():
        return redirect(url_for("login"))

def require_engineer():
    if not current_user():
        return redirect(url_for("login"))
    if current_role() not in ("engineer", "approver"):
        abort(403)

def require_approver():
    if not current_user():
        return redirect(url_for("login"))
    if current_role() != "approver":
        abort(403)

def require_creator():
    if not current_user():
        return redirect(url_for("login"))
    if current_role() != "engineer":
        abort(403)

def require_admin():
    if not current_user():
        return redirect(url_for("login"))
    if current_role() != "admin":
        abort(403)


# -----------------------
# Helpers
# -----------------------
def safe_project_name(name: str) -> str:
    # Prevent path traversal and weird names
    name = name.strip()
    if not name or name.startswith(".") or "/" in name or "\\" in name:
        raise ValueError("Invalid project name")
    return name

def list_projects():
    role = current_role()
    user = current_user()
    projects: list[str] = []

    # Engineers only see their own project folder.
    if role == "engineer" and user:
        root = PROJECTS_DIR / user
        if not root.exists() or not root.is_dir():
            return []
        return [
            p.name
            for p in sorted(
                [x for x in root.iterdir() if x.is_dir()],
                key=lambda x: x.name.lower(),
            )
        ]

    # Approvers/admins can see all engineer project folders and legacy flat folders.
    if not PROJECTS_DIR.exists() or not PROJECTS_DIR.is_dir():
        return []

    for entry in sorted([x for x in PROJECTS_DIR.iterdir() if x.is_dir()], key=lambda x: x.name.lower()):
        # Legacy: direct project folder under PROJECTS_DIR
        status_file = entry / "_STATUS.json"
        if status_file.exists():
            projects.append(entry.name)
            continue

        # New layout: engineer folder containing project folders.
        for child in sorted([x for x in entry.iterdir() if x.is_dir()], key=lambda x: x.name.lower()):
            projects.append(f"{entry.name}{PROJECT_REF_SEP}{child.name}")

    # Keep project identifiers unique for routing/status.
    return sorted(set(projects), key=lambda n: n.lower())

def split_project_ref(project: str) -> tuple[str, str]:
    if PROJECT_REF_SEP in project:
        owner, name = project.split(PROJECT_REF_SEP, 1)
        return owner.strip(), name.strip()
    return "", project.strip()

def project_ref(owner: str, name: str) -> str:
    owner = (owner or "").strip()
    name = (name or "").strip()
    if owner:
        return f"{owner}{PROJECT_REF_SEP}{name}"
    return name

def normalize_project_ref(project: str) -> str:
    owner, name = split_project_ref(project)
    name = safe_project_name(name)
    if owner:
        owner = safe_project_name(owner).lower()
        return project_ref(owner, name)

    role = current_role()
    user = (current_user() or "").strip().lower()
    if role == "engineer" and user:
        return project_ref(user, name)
    return name

def project_display_name(project: str, status_rec: Dict[str, Any], role: str) -> str:
    owner, name = split_project_ref(project)
    if role == "approver" and status_rec.get("state") == "Submitted":
        submitted_by = (status_rec.get("submittedBy") or owner or "").strip()
        if submitted_by:
            return f"{name}-{submitted_by}"
    return name

def project_owner_name(project: str, status_rec: Dict[str, Any]) -> str:
    owner, _ = split_project_ref(project)
    if owner:
        return owner
    return (status_rec.get("submittedBy") or "").strip()

def list_folders_under(root: Path):
    if not root.exists() or not root.is_dir():
        return [""]

    folders = [""]
    for path in sorted([x for x in root.rglob("*") if x.is_dir()], key=lambda x: str(x).lower()):
        rel = path.relative_to(root).as_posix()
        folders.append(rel)
    return folders

def list_files_under(root: Path):
    if not root.exists() or not root.is_dir():
        return []

    files = []
    for path in sorted([x for x in root.rglob("*") if x.is_file()], key=lambda x: str(x).lower()):
        files.append(path.relative_to(root).as_posix())
    return files

def list_submission_summaries(project: str):
    return STORE.list_submission_summaries(normalize_project_ref(project))

def submission_zip_name(project: str, sub_id: str) -> str:
    return STORE.submission_zip_name(normalize_project_ref(project), sub_id)

def build_home_update_token(role: str, tab: str) -> str:
    all_projects = list_projects()
    status_map = {p: read_status(p) for p in all_projects}
    if role == "approver":
        if tab == "history":
            projects = [p for p in all_projects if status_map[p].get("state") in ("Approved", "Rejected")]
        else:
            projects = [p for p in all_projects if status_map[p].get("state") == "Submitted"]
    else:
        if tab == "history":
            projects = [p for p in all_projects if status_map[p].get("state") == "Approved"]
        else:
            projects = [p for p in all_projects if status_map[p].get("state") != "Approved"]

    payload = {"role": role, "tab": tab, "projects": []}
    for p in sorted(projects):
        st = status_map.get(p, {})
        payload["projects"].append({
            "project": p,
            "state": st.get("state", ""),
            "latestSubmissionId": st.get("latestSubmissionId", ""),
            "submittedAt": st.get("submittedAt", ""),
            "approvedAt": st.get("approvedAt", ""),
            "rejectedAt": st.get("rejectedAt", ""),
        })
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()



def submission_root(project: str) -> Path:
    return SUBMISSIONS_DIR / normalize_project_ref(project)

def project_path_any(project: str) -> Path:
    owner, name = split_project_ref(project)
    if owner:
        return PROJECTS_DIR / owner / name

    # Legacy location support.
    legacy = PROJECTS_DIR / project
    if legacy.exists():
        return legacy

    if PROJECTS_DIR.exists() and PROJECTS_DIR.is_dir():
        for owner_dir in [x for x in PROJECTS_DIR.iterdir() if x.is_dir()]:
            candidate = owner_dir / project
            if candidate.exists():
                return candidate
    return legacy

def project_path(project: str) -> Path:
    owner, name = split_project_ref(project)
    role = current_role()
    user = (current_user() or "").strip().lower()

    if role == "engineer" and user:
        if owner and owner != user:
            return PROJECTS_DIR / "__forbidden__" / name
        return PROJECTS_DIR / user / name
    return project_path_any(project)

def save_submission_meta(project: str, sub_id: str, meta: Dict[str, Any]) -> None:
    STORE.save_submission_meta(normalize_project_ref(project), sub_id, meta)

def get_submission_meta(project: str, sub_id: str) -> Dict[str, Any]:
    return STORE.get_submission_meta(normalize_project_ref(project), sub_id)

def list_submission_meta(project: str) -> list[dict]:
    return STORE.list_submission_meta(normalize_project_ref(project))

def read_status(project: str) -> Dict[str, Any]:
    return STORE.read_status(normalize_project_ref(project))

def write_status(project: str, data: Dict[str, Any]) -> None:
    STORE.write_status(normalize_project_ref(project), data)

def write_status_preserve_note(project: str, data: Dict[str, Any]) -> None:
    STORE.write_status_preserve_note(normalize_project_ref(project), data)

def zip_folder_to_memory(folder: Path) -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path in folder.rglob("*"):
            if path.is_file():
                rel = path.relative_to(folder)
                # Skip status file if you want; keep it for traceability
                z.write(path, arcname=str(rel))
    buf.seek(0)
    return buf

def safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """
    Protect against Zip Slip: never allow file paths escaping dest_dir.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as z:
        for member in z.infolist():
            member_name = member.filename
            # normalize
            target = (dest_dir / member_name).resolve()
            if not str(target).startswith(str(dest_dir.resolve())):
                raise ValueError(f"Unsafe zip entry: {member_name}")
        z.extractall(dest_dir)

def copy_tree_overwrite(src: Path, dst: Path) -> None:
    """
    Copy src contents into dst, overwriting existing files.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.rglob("*"):
        rel = item.relative_to(src)
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)

def files_equal(path_a: Path, path_b: Path) -> bool:
    if not path_a.exists() or not path_b.exists():
        return False
    if path_a.stat().st_size != path_b.stat().st_size:
        return False
    with path_a.open("rb") as fa, path_b.open("rb") as fb:
        while True:
            chunk_a = fa.read(1024 * 1024)
            chunk_b = fb.read(1024 * 1024)
            if chunk_a != chunk_b:
                return False
            if not chunk_a:
                return True

def versioned_target_path(path: Path, major: int = 1, minor: int = 0, patch: int = 0) -> Path:
    if path.suffix:
        stem = path.name[: -len(path.suffix)]
        suffix = path.suffix
    else:
        stem = path.name
        suffix = ""

    m = re.match(r"^(?P<base>.+)-(?P<maj>\d+)\.(?P<min>\d+)\.(?P<pat>\d+)$", stem)
    if m:
        base_stem = m.group("base")
        start_major = int(m.group("maj"))
        start_minor = int(m.group("min"))
        start_patch = int(m.group("pat")) + 1
    else:
        base_stem = stem
        start_major = major
        start_minor = minor
        start_patch = patch

    version_re = re.compile(rf"^{re.escape(base_stem)}-(\d+)\.(\d+)\.(\d+)$")
    max_seen = None
    for entry in path.parent.iterdir():
        if not entry.is_file():
            continue
        if suffix and entry.suffix != suffix:
            continue
        entry_stem = entry.name[: -len(entry.suffix)] if entry.suffix else entry.name
        vm = version_re.match(entry_stem)
        if not vm:
            continue
        v = (int(vm.group(1)), int(vm.group(2)), int(vm.group(3)))
        if max_seen is None or v > max_seen:
            max_seen = v

    if max_seen is not None:
        major_v, minor_v, patch_v = max_seen
        start_major, start_minor, start_patch = major_v, minor_v, patch_v + 1

    while True:
        candidate = path.parent / f"{base_stem}-{start_major}.{start_minor}.{start_patch}{suffix}"
        if not candidate.exists():
            return candidate
        start_patch += 1

def copy_tree_with_version_for_changed(src: Path, dst: Path, changed_dir: Optional[Path] = None) -> Dict[str, Any]:
    """
    Copy submission files into the original project folder:
    - new files -> copied as original name
    - existing files -> current file is versioned (e.g. -1.0.0),
      then new file is written to the original file path/name
    - this keeps a version trail even when re-upload content is identical
    """
    dst.mkdir(parents=True, exist_ok=True)
    if changed_dir:
        changed_dir.mkdir(parents=True, exist_ok=True)
    counts: Dict[str, Any] = {"added": 0, "versioned": 0, "unchanged": 0, "operations": []}
    for item in src.rglob("*"):
        rel = item.relative_to(src)
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.is_file():
            same_content = files_equal(item, target)
            versioned_target = versioned_target_path(target)
            shutil.copy2(target, versioned_target)
            shutil.copy2(item, target)
            if changed_dir:
                changed_target = changed_dir / rel
                changed_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, changed_target)
            counts["versioned"] += 1
            counts["operations"].append({
                "type": "versioned_same" if same_content else "versioned",
                "target": str(target),
                "backup": str(versioned_target),
            })
        else:
            shutil.copy2(item, target)
            if changed_dir:
                changed_target = changed_dir / rel
                changed_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, changed_target)
            counts["added"] += 1
            counts["operations"].append({
                "type": "added",
                "target": str(target),
            })
    if changed_dir and counts["added"] == 0 and counts["versioned"] == 0:
        try:
            shutil.rmtree(changed_dir)
        except Exception:
            pass
    return counts

def tail_log(path: Path, max_chars=5000) -> str:
    if not path.exists():
        return ""
    txt = path.read_text(encoding="utf-8", errors="ignore")
    return txt[-max_chars:]

def read_web_log(max_chars: int = 5000) -> str:
    candidates = [
        WEB_LOG,
        BASE / "_Logs" / "pdm_web.log",
        Path(r"D:\RM2000") / "_Logs" / "pdm_web.log",
        Path(r"D:\PDM_Web") / "_Logs" / "pdm_web.log",
    ]
    seen = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        txt = tail_log(path, max_chars=max_chars)
        if txt:
            return txt
    return ""

def estimate_upload_size(file_storage) -> int:
    try:
        file_storage.stream.seek(0, os.SEEK_END)
        size = file_storage.stream.tell()
        file_storage.stream.seek(0)
        return max(size, 0)
    except Exception:
        return 0

def unique_name(name: str, seen: set) -> str:
    if name not in seen:
        seen.add(name)
        return name
    stem = Path(name).stem
    suffix = Path(name).suffix
    i = 1
    while True:
        candidate = f"{stem}_{i}{suffix}"
        if candidate not in seen:
            seen.add(candidate)
            return candidate
        i += 1

def unique_rel_name(rel_path: str, seen: set) -> str:
    rel_path = rel_path.replace("\\", "/").strip("/")
    p = Path(rel_path)
    parent = "" if str(p.parent) == "." else p.parent.as_posix()
    base = p.name or "file"
    stem = Path(base).stem
    suffix = Path(base).suffix

    candidate = rel_path or base
    if candidate not in seen:
        seen.add(candidate)
        return candidate

    i = 1
    while True:
        next_base = f"{stem}_{i}{suffix}"
        next_rel = f"{parent}/{next_base}" if parent else next_base
        if next_rel not in seen:
            seen.add(next_rel)
            return next_rel
        i += 1

def sanitize_relative_path(raw_path: str) -> str:
    rel = (raw_path or "").replace("\\", "/").strip()
    if not rel:
        return ""
    rel = rel.lstrip("/")
    p = Path(rel)
    if p.is_absolute():
        raise ValueError("Invalid path")
    for part in p.parts:
        if part in ("", ".", ".."):
            raise ValueError("Invalid path")
    return p.as_posix()

def collect_submission_addresses(zip_path: Path) -> Dict[str, Any]:
    files = []
    folders = set()
    with zipfile.ZipFile(zip_path, "r") as z:
        for name in z.namelist():
            norm = name.replace("\\", "/").strip("/")
            if not norm or norm.endswith("/"):
                continue
            files.append(norm)
            parts = norm.split("/")
            for i in range(1, len(parts)):
                folders.add("/".join(parts[:i]))
    files = sorted(set(files))
    return {
        "files": files,
        "folders": sorted(folders),
    }

def resolve_download_target(rel_path: str) -> Path:
    root = BROWSE_ROOT.resolve()
    if rel_path == "":
        return root

    rel = Path(rel_path)
    if rel.is_absolute():
        raise ValueError("Invalid download path")

    target = (root / rel).resolve()
    if not str(target).startswith(str(root)):
        raise ValueError("Invalid download path")
    if not target.exists():
        raise FileNotFoundError("Path not found")
    return target

def remember_download_paths(project: str, paths: list[str]) -> None:
    rec = session.get("last_download_paths")
    if not isinstance(rec, dict):
        rec = {}
    rec[project] = {
        "paths": paths,
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    session["last_download_paths"] = rec
    session.modified = True

def recall_download_paths(project: str) -> list[str]:
    rec = session.get("last_download_paths")
    if not isinstance(rec, dict):
        return []
    entry = rec.get(project)
    if not isinstance(entry, dict):
        return []
    paths = entry.get("paths")
    if not isinstance(paths, list):
        return []
    cleaned = []
    for p in paths:
        if not isinstance(p, str):
            continue
        try:
            cleaned.append(sanitize_relative_path(p))
        except ValueError:
            continue
    return cleaned

def allowed_fs_roots(role: str) -> Dict[str, Path]:
    if role == "admin":
        keys = ("Projects", "Released", "Submissions", "Logs")
    elif role == "approver":
        keys = ("Projects", "Released", "Submissions")
    else:
        keys = ("Projects", "Released")
    roots = {k: FS_ROOTS[k] for k in keys}
    if role == "engineer" and current_user():
        roots["Projects"] = PROJECTS_DIR / current_user()
    return roots

def resolve_fs_path(root: Path, rel_path: str) -> Path:
    if not rel_path:
        return root
    rel = Path(rel_path)
    if rel.is_absolute():
        raise ValueError("Invalid path")
    target = (root / rel).resolve()
    if not str(target).startswith(str(root.resolve())):
        raise ValueError("Invalid path")
    return target

def format_size(num_bytes: int) -> str:
    size = float(max(num_bytes, 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024

def build_breadcrumbs(rel_path: str) -> list[dict]:
    parts = [p for p in Path(rel_path).parts if p not in ("", ".")]
    crumbs = []
    acc = []
    for part in parts:
        acc.append(part)
        crumbs.append({"name": part, "path": Path(*acc).as_posix()})
    return crumbs

def apply_reject(project: str, reason: str, sub_id: str = "") -> None:
    st = {
        "state": "Rejected",
        "rejectedBy": current_user(),
        "rejectedAt": datetime.now().isoformat(timespec="seconds"),
        "reason": reason,
    }
    if sub_id:
        st["rejectedSubmissionId"] = sub_id
    write_status_preserve_note(project, st)
    log(f"REJECT project={project} by={current_user()} reason={reason} sub={sub_id or 'latest'}")

def update_submission_review(project: str, sub_id: str, review_status: str, review_reason: str = "") -> None:
    if not sub_id:
        return
    meta = get_submission_meta(project, sub_id)
    if not meta:
        meta_path = submission_root(project) / sub_id / "meta.json"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
    if not meta:
        return
    meta["reviewStatus"] = review_status
    meta["reviewReason"] = review_reason
    meta["reviewedBy"] = current_user()
    meta["reviewedAt"] = datetime.now().isoformat(timespec="seconds")
    save_submission_meta(project, sub_id, meta)
    meta_path = submission_root(project) / sub_id / "meta.json"
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")



# -----------------------
# Routes
# -----------------------
@app.get("/login")
@app.post("/login")
def login():
    if request.method == "POST":
        users = load_users()
        u = (request.form.get("username") or "").strip().lower()
        p = request.form.get("password") or ""
        rec = users.get(u)
        if rec and check_password_hash(rec.get("password_hash",""), p):
            session["user"] = u
            session["role"] = rec.get("role")
            log(f"LOGIN user={u} role={session['role']}")
            if session["role"] == "admin":
                return redirect(url_for("admin_users"))
            return redirect(url_for("home"))
        flash("Invalid username or password")
    return render_template("login.html", app_name=APP_NAME, user=current_user(), role=current_role(),
                                  )

@app.get("/logout")
def logout():
    u = current_user()
    session.clear()
    log(f"LOGOUT user={u}")
    return redirect(url_for("login"))

@app.post("/role")
def switch_role():
    resp = require_login()
    if resp:
        return resp
    if current_role() == "admin":
        flash("Admin role cannot be switched here.")
        return redirect(url_for("admin_users"))
    new_role = (request.form.get("role") or "").strip().lower()
    if new_role not in ("engineer", "approver"):
        flash("Invalid role selection.")
        return redirect(url_for("home"))
    session["role"] = new_role
    log(f"SWITCH_ROLE user={current_user()} role={new_role}")
    return redirect(url_for("home"))

@app.get("/admin/users")
def admin_users():
    resp = require_admin()
    if resp:
        return resp
    view = (request.args.get("view") or "users").strip().lower()
    return render_admin_page(view)

@app.get("/admin/projects")
def admin_projects():
    resp = require_admin()
    if resp:
        return resp
    return render_admin_page("projects")

def render_admin_page(view: str):
    users = load_users()
    rows = [
        {
            "username": u,
            "role": rec.get("role", ""),
            "password_hash": rec.get("password_hash", ""),
        }
        for u, rec in sorted(users.items())
    ]
    grouped_users = {
        "engineer": [r for r in rows if r["role"] == "engineer"],
        "approver": [r for r in rows if r["role"] == "approver"],
        "admin": [r for r in rows if r["role"] == "admin"],
    }
    if view not in ("users", "projects"):
        view = "users"
    all_projects = list_projects()
    status_map = {p: read_status(p) for p in all_projects}
    ongoing_projects = []
    for p in sorted(all_projects):
        st = status_map.get(p, {})
        state = st.get("state", "InWork")
        if state == "Approved":
            continue
        owner, project_name = split_project_ref(p)
        owner_name = owner or st.get("submittedBy", "")
        ongoing_projects.append(
            {
                "project": project_name,
                "owner": owner_name,
                "state": state,
                "by": st.get("submittedBy", ""),
                "at": st.get("submittedAt", ""),
            }
        )
    return render_template(
        "admin_users.html",
        app_name=APP_NAME,
        user=current_user(),
        role=current_role(),
        users=rows,
        grouped_users=grouped_users,
        admin_view=view,
        ongoing_projects=ongoing_projects,
        admin_title="Admin - Ongoing Projects" if view == "projects" else "Admin - User Management",
    )

@app.post("/admin/users")
def admin_create_user():
    resp = require_admin()
    if resp:
        return resp
    username = (request.form.get("username") or "").strip().lower()
    password = (request.form.get("password") or "").strip()
    role = (request.form.get("role") or "").strip().lower()
    if not username or not password:
        flash("Username and password are required.")
        return redirect(url_for("admin_users"))
    if role not in ("engineer", "approver", "admin"):
        flash("Invalid role.")
        return redirect(url_for("admin_users"))
    users = load_users()
    if username in users:
        flash(f"User {username} already exists.")
        return redirect(url_for("admin_users"))
    upsert_user(username, generate_password_hash(password), role)
    log(f"ADMIN_CREATE_USER by={current_user()} user={username} role={role}")
    flash(f"User {username} created.")
    return redirect(url_for("admin_users"))

@app.post("/admin/users/password/<username>")
def admin_update_password(username):
    resp = require_admin()
    if resp:
        return resp
    try:
        username = safe_project_name(username).lower()
    except ValueError:
        abort(400)
    new_password = (request.form.get("new_password") or "").strip()
    if not new_password:
        flash("New password is required.")
        return redirect(url_for("admin_users"))
    if not set_user_password(username, generate_password_hash(new_password)):
        flash(f"User {username} not found.")
        return redirect(url_for("admin_users"))
    log(f"ADMIN_UPDATE_PASSWORD by={current_user()} user={username}")
    flash(f"Password updated for {username}.")
    return redirect(url_for("admin_users"))

@app.post("/admin/users/role/<username>")
def admin_update_role(username):
    resp = require_admin()
    if resp:
        return resp
    try:
        username = safe_project_name(username).lower()
    except ValueError:
        abort(400)
    new_role = (request.form.get("new_role") or "").strip().lower()
    group = (request.form.get("group") or new_role or "engineer").strip().lower()
    if group not in ("engineer", "approver", "admin"):
        group = "engineer"
    if new_role not in ("engineer", "approver", "admin"):
        flash("Invalid role.")
        return redirect(url_for("admin_users", group=group))
    if not set_user_role(username, new_role):
        flash(f"User {username} not found.")
        return redirect(url_for("admin_users", group=group))
    log(f"ADMIN_UPDATE_ROLE by={current_user()} user={username} role={new_role}")
    flash(f"Role updated for {username}.")
    return redirect(url_for("admin_users", group=group))

@app.get("/")
def home():
    if not current_user():
        return redirect(url_for("login"))

    role = current_role()
    if role == "admin":
        return redirect(url_for("admin_users"))
    tab = (request.args.get("tab") or "current").strip().lower()
    if tab not in ("current", "history"):
        tab = "current"

    all_projects = list_projects()
    status = {p: read_status(p) for p in all_projects}
    if role == "approver":
        projects_current = [p for p in all_projects if status[p].get("state") == "Submitted"]
        projects_history = [p for p in all_projects if status[p].get("state") in ("Approved", "Rejected")]
        projects = projects_history if tab == "history" else projects_current
    else:
        projects_current = [p for p in all_projects if status[p].get("state") != "Approved"]
        projects_history = [p for p in all_projects if status[p].get("state") == "Approved"]
        projects = projects_history if tab == "history" else projects_current

    submission_summaries = {p: list_submission_summaries(p) for p in projects}
    history_zip_names = {}
    project_labels = {p: project_display_name(p, status.get(p, {}), role or "") for p in projects}
    project_owners = {p: project_owner_name(p, status.get(p, {})) for p in projects}
    if tab == "history" and role != "approver":
        for p in projects:
            st = status.get(p, {})
            sub_id = st.get("latestSubmissionId") or st.get("approvedFromSubmissionId") or ""
            history_zip_names[p] = submission_zip_name(p, sub_id)

    log_text = read_web_log()
    update_token = build_home_update_token(role, tab)
    return render_template(
            "home.html",
            app_name=APP_NAME,
            user=current_user(),
            role=role,
            projects=projects,
            status=status,
            project_labels=project_labels,
            project_owners=project_owners,
            submission_summaries=submission_summaries,
            history_zip_names=history_zip_names,
            active_tab=tab,
            update_token=update_token,
            current_count=len(projects_current),
            history_count=len(projects_history),
            engineer_folder=str(PROJECTS_DIR / (current_user() or "")),
            log_text=log_text
    )

@app.get("/home_update_token")
def home_update_token():
    resp = require_login()
    if resp:
        return resp
    role = current_role() or ""
    tab = (request.args.get("tab") or "current").strip().lower()
    if tab not in ("current", "history"):
        tab = "current"
    return {"token": build_home_update_token(role, tab)}

@app.post("/projects")
def create_project():
    resp = require_creator()
    if resp:
        return resp

    raw_name = request.form.get("project_name") or ""
    try:
        project = safe_project_name(raw_name)
    except ValueError:
        flash("Invalid project name")
        return redirect(url_for("home"))

    owner = current_user() or ""
    owner_root = PROJECTS_DIR / owner
    owner_root.mkdir(parents=True, exist_ok=True)
    dst = owner_root / project
    if dst.exists():
        flash(f"Project {project} already exists.")
        return redirect(url_for("home"))

    dst.mkdir(parents=True, exist_ok=False)
    write_status(project, {"state": "InWork", "note": ""})
    log(f"CREATE_PROJECT project={project} by={current_user()}")
    flash(f"Project {project} created.")
    return redirect(url_for("home"))


@app.get("/download/<project>")
def download_project(project):
    resp = require_engineer()
    if resp:
        return resp
    try:
        project = safe_project_name(project)
    except ValueError:
        abort(400)

    project_folder = project_path(project)
    if not project_folder.exists():
        abort(404)

    rel_paths = [p.strip() for p in request.args.getlist("path") if p and p.strip()]
    if len(rel_paths) > 1:
        files = []
        seen = set()
        resolved_paths = []
        for rel_path in rel_paths:
            if rel_path in seen:
                continue
            seen.add(rel_path)
            try:
                target = resolve_download_target(rel_path)
            except ValueError:
                abort(400)
            except FileNotFoundError:
                abort(404)
            if not target.is_file():
                abort(400)
            files.append((rel_path, target))
            resolved_paths.append(str(target))

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for rel_path, target in files:
                z.write(target, arcname=rel_path)
        buf.seek(0)

        filename = f"{project}_files_download_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
        remember_download_paths(project, rel_paths)
        log(
            f"DOWNLOAD_MULTI_FILE_ZIP project={project} by={current_user()} "
            f"root={BROWSE_ROOT} requested={json.dumps(rel_paths)} resolved={json.dumps(resolved_paths)} "
            f"count={len(files)} size(bytes)={buf.getbuffer().nbytes}"
        )
        return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=filename)

    rel_path = (request.args.get("path") or request.args.get("folder") or "").strip()
    try:
        target = resolve_download_target(rel_path)
    except ValueError:
        abort(400)
    except FileNotFoundError:
        abort(404)

    if target.is_file():
        buf = io.BytesIO()
        arcname = rel_path or target.name
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(target, arcname=arcname)
        buf.seek(0)
        filename = f"{project}_{Path(arcname).name}_download_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
        remember_download_paths(project, [rel_path or arcname])
        log(
            f"DOWNLOAD_FILE_ZIP project={project} by={current_user()} "
            f"root={BROWSE_ROOT} requested={rel_path} resolved={target} arcname={arcname} "
            f"size(bytes)={buf.getbuffer().nbytes}"
        )
        return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=filename)

    # Create zip in memory
    buf = zip_folder_to_memory(target)
    suffix = "_root" if rel_path == "" else "_" + Path(rel_path).name
    filename = f"{project}{suffix}_download_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
    remember_download_paths(project, [rel_path])
    log(
        f"DOWNLOAD_ZIP project={project} by={current_user()} "
        f"root={BROWSE_ROOT} requested={rel_path or '/'} resolved={target} "
        f"size(bytes)={buf.getbuffer().nbytes}"
    )
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=filename)

@app.get("/file_picker/<project>")
def file_picker(project):
    resp = require_engineer()
    if resp:
        return resp
    try:
        project = safe_project_name(project)
    except ValueError:
        abort(400)

    if not BROWSE_ROOT.exists():
        abort(404)

    files = list_files_under(BROWSE_ROOT)

    return render_template(
        "file_picker.html",
        app_name=APP_NAME,
        user=current_user(),
        role=current_role(),
        project=project,
        browse_root=str(BROWSE_ROOT),
        files=files,
    )

@app.get("/folder_picker/<project>")
def folder_picker(project):
    resp = require_engineer()
    if resp:
        return resp
    try:
        project = safe_project_name(project)
    except ValueError:
        abort(400)

    if not BROWSE_ROOT.exists():
        abort(404)

    folders = list_folders_under(BROWSE_ROOT)

    return render_template(
        "folder_picker.html",
        app_name=APP_NAME,
        user=current_user(),
        role=current_role(),
        project=project,
        browse_root=str(BROWSE_ROOT),
        folders=folders,
    )

@app.post("/submit/<project>")
def submit_project(project):
    resp = require_engineer()
    if resp:
        return resp
    try:
        project = safe_project_name(project)
    except ValueError:
        abort(400)

    files = request.files.getlist("upload_files")
    files = [f for f in files if f and f.filename]
    legacy_file = request.files.get("zipfile")
    if not files and legacy_file and legacy_file.filename:
        files = [legacy_file]

    if not files:
        flash("No file uploaded")
        return redirect(url_for("home"))

    cleaned_files = []
    total_size = 0
    for f in files:
        cleaned_name = secure_filename(f.filename or "")
        if not cleaned_name:
            continue
        sz = estimate_upload_size(f)
        cleaned_files.append((f, cleaned_name, sz))
        total_size += sz

    if not cleaned_files:
        flash("No file uploaded")
        return redirect(url_for("home"))

    upload_target_paths: list[str] = []
    raw_targets = (request.form.get("upload_target_paths") or "").strip()
    if raw_targets:
        try:
            parsed_targets = json.loads(raw_targets)
            if isinstance(parsed_targets, list):
                for raw in parsed_targets:
                    if not isinstance(raw, str):
                        continue
                    try:
                        cleaned = sanitize_relative_path(raw)
                    except ValueError:
                        continue
                    upload_target_paths.append(cleaned)
        except Exception:
            upload_target_paths = []
    if not upload_target_paths:
        upload_target_paths = recall_download_paths(project)
        if upload_target_paths:
            log(
                f"SUBMIT_PATHS_FALLBACK project={project} id=pending "
                f"fromSession={json.dumps(upload_target_paths)}"
            )

    submit_note = (request.form.get("submit_note") or "").strip()
    if not submit_note:
        submit_note = (read_status(project).get("note") or "").strip()
    if not submit_note:
        flash("Submission brief is required. Please add a note before submitting.")
        return redirect(url_for("home"))

    if total_size > MAX_UPLOAD_MB * 1024 * 1024:
        flash(f"File too large. Max {MAX_UPLOAD_MB}MB")
        return redirect(url_for("home"))

    # Store submission
    submit_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dest_dir = submission_root(project) / submit_id
    dest_dir.mkdir(parents=True, exist_ok=True)

    zip_path = dest_dir / "upload.zip"
    used_mapped_targets = False
    if len(cleaned_files) == 1 and Path(cleaned_files[0][1]).suffix.lower() in ALLOWED_UPLOAD_EXT:
        cleaned_files[0][0].save(zip_path)
        log(f"SUBMIT_PATHS project={project} id={submit_id} mode=zip_passthrough")
    else:
        archive_names: list[str] = []
        if upload_target_paths:
            if len(upload_target_paths) == len(cleaned_files):
                used_mapped_targets = True
                for idx, (_, cleaned_name, _) in enumerate(cleaned_files):
                    t = upload_target_paths[idx]
                    if t and Path(t).suffix:
                        archive_names.append(t)
                    elif t:
                        archive_names.append(f"{t}/{cleaned_name}")
                    else:
                        archive_names.append(cleaned_name)
            elif len(upload_target_paths) == 1:
                used_mapped_targets = True
                t = upload_target_paths[0]
                if t and Path(t).suffix and len(cleaned_files) == 1:
                    archive_names.append(t)
                else:
                    folder = "" if (not t or Path(t).suffix) else t
                    base_parent = Path(t).parent.as_posix() if (t and Path(t).suffix) else folder
                    for _, cleaned_name, _ in cleaned_files:
                        archive_names.append(f"{base_parent}/{cleaned_name}" if base_parent else cleaned_name)

        if not archive_names or len(archive_names) != len(cleaned_files):
            archive_names = [cleaned_name for _, cleaned_name, _ in cleaned_files]

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            seen = set()
            stored_paths = []
            for idx, (uploaded, cleaned_name, _) in enumerate(cleaned_files):
                target_name = archive_names[idx] if idx < len(archive_names) else cleaned_name
                stored_name = unique_rel_name(target_name, seen)
                stored_paths.append(stored_name)
                uploaded.stream.seek(0)
                z.writestr(stored_name, uploaded.stream.read())
        log(
            f"SUBMIT_PATHS project={project} id={submit_id} "
            f"mappedToBrowseRoot={used_mapped_targets} browseRoot={BROWSE_ROOT} "
            f"mapped={json.dumps(stored_paths)}"
        )

    meta = {
        "project": project,
        "submittedBy": current_user(),
        "submittedAt": datetime.now().isoformat(timespec="seconds"),
        "submitNote": submit_note,
        "filename": cleaned_files[0][1] if len(cleaned_files) == 1 else "multiple_files.zip",
        "files": [name for _, name, _ in cleaned_files],
        "sizeBytes": total_size,
        "uploadTargetPaths": upload_target_paths,
        "uploadMappedToBrowseRoot": used_mapped_targets,
        "uploadMappedRoot": str(BROWSE_ROOT) if used_mapped_targets else "",
    }
    addresses = collect_submission_addresses(zip_path)
    meta["submittedFileAddresses"] = addresses["files"]
    meta["submittedFolderAddresses"] = addresses["folders"]
    save_submission_meta(project, submit_id, meta)
    (dest_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # Update status
    write_status_preserve_note(project, {
        "state": "Submitted",
        "submittedBy": meta["submittedBy"],
        "submittedAt": meta["submittedAt"],
        "latestSubmissionId": submit_id,
        "submittedNote": submit_note,
        "note": "",
        "submittedFileAddresses": addresses["files"],
        "submittedFolderAddresses": addresses["folders"],
    })

    log(f"SUBMIT project={project} by={meta['submittedBy']} id={submit_id} files={len(cleaned_files)} size={total_size} noteLen={len(submit_note)}")
    flash(f"Submitted {project} successfully (id={submit_id}).")
    return redirect(url_for("home"))

@app.get("/submissions/<project>")
def list_submissions(project):
    resp = require_approver()
    if resp:
        return resp
    try:
        project = safe_project_name(project)
    except ValueError:
        abort(400)
    sub_filter = (request.args.get("sub_id") or "").strip()
    if sub_filter:
        try:
            sub_filter = safe_project_name(sub_filter)
        except ValueError:
            abort(400)

    root = submission_root(project)
    status_rec = read_status(project)
    owner_name = project_owner_name(project, status_rec)
    project_name = split_project_ref(project)[1]
    subs = []
    for row in list_submission_meta(project):
        sub_id = row["id"]
        if sub_filter and sub_id != sub_filter:
            continue
        zip_path = submission_root(project) / sub_id / "upload.zip"
        if not zip_path.exists():
            continue
        meta = row["meta"]
        subs.append({
            "id": sub_id,
            "submittedAt": meta.get("submittedAt",""),
            "submittedBy": meta.get("submittedBy",""),
            "meta": json.dumps(meta, indent=2)
        })

    return render_template(
        "submissions.html",
        app_name=APP_NAME,
        user=current_user(),
        role=current_role(),
        project=project,
        project_name=project_name,
        owner_name=owner_name,
        folder=str(root),
        subs=subs,
        sub_filter=sub_filter
    )

@app.get("/fs")
def fs_browser():
    resp = require_login()
    if resp:
        return resp
    role = current_role() or ""
    roots = allowed_fs_roots(role)
    root_key = (request.args.get("root") or "").strip() or next(iter(roots.keys()))
    if root_key not in roots:
        abort(403)
    rel = (request.args.get("path") or "").strip().replace("\\", "/")
    try:
        root_path = roots[root_key]
        target = resolve_fs_path(root_path, rel)
    except ValueError:
        abort(400)
    if not target.exists():
        abort(404)
    if not target.is_dir():
        abort(400)

    parent_rel = ""
    if rel:
        parent_rel = Path(rel).parent.as_posix()
        if parent_rel == ".":
            parent_rel = ""

    folders = []
    files = []
    for path in target.rglob("*"):
        rel_child = path.relative_to(target).as_posix()
        if path.is_dir():
            folders.append(rel_child)
        elif path.is_file():
            files.append(rel_child)

    folders = sorted(set(folders), key=str.lower)
    files = sorted(set(files), key=str.lower)
    if "" not in folders:
        folders.insert(0, "")

    return render_template(
        "filesystem.html",
        app_name=APP_NAME,
        user=current_user(),
        role=role,
        roots=roots,
        root_key=root_key,
        root_path=str(root_path),
        rel=rel,
        parent_rel=parent_rel,
        breadcrumbs=build_breadcrumbs(rel),
        base_rel=rel,
        folders=folders,
        files=files,
    )

@app.get("/fs_download")
def fs_download():
    resp = require_login()
    if resp:
        return resp
    role = current_role() or ""
    roots = allowed_fs_roots(role)
    root_key = (request.args.get("root") or "").strip()
    rel = (request.args.get("path") or "").strip().replace("\\", "/")
    if root_key not in roots:
        abort(403)
    try:
        target = resolve_fs_path(roots[root_key], rel)
    except ValueError:
        abort(400)
    if not target.exists() or not target.is_file():
        abort(404)
    return send_file(target, as_attachment=True, download_name=target.name)


@app.get("/download_submission/<project>/<sub_id>")
def download_submission(project, sub_id):
    resp = require_approver()
    if resp:
        return resp
    try:
        project = safe_project_name(project)
        sub_id = safe_project_name(sub_id)
    except ValueError:
        abort(400)

    zip_path = submission_root(project) / sub_id / "upload.zip"
    if not zip_path.exists():
        abort(404)

    log(f"DOWNLOAD_SUBMISSION project={project} sub={sub_id} by={current_user()}")
    return send_file(zip_path, mimetype="application/zip", as_attachment=True,
                     download_name=f"{project}_submission_{sub_id}.zip")

@app.post("/reject/<project>")
def reject_project(project):
    resp = require_approver()
    if resp:
        return resp
    try:
        project = safe_project_name(project)
    except ValueError:
        abort(400)

    sub_id = (request.form.get("sub_id") or "").strip()
    if sub_id:
        try:
            sub_id = safe_project_name(sub_id)
        except ValueError:
            abort(400)
        sub_dir = submission_root(project) / sub_id
        if not sub_dir.exists() or not sub_dir.is_dir():
            flash("Submission files missing.")
            return redirect(url_for("home", tab="current"))

    reason = (request.form.get("reason") or "Rejected").strip()
    apply_reject(project, reason, sub_id)
    update_submission_review(project, sub_id, "Rejected", reason)
    flash(f"Rejected {project}: {reason}")
    return redirect(url_for("home", tab="current"))

@app.get("/reject_reason/<project>/<sub_id>")
@app.post("/reject_reason/<project>/<sub_id>")
def reject_reason_popup(project, sub_id):
    resp = require_approver()
    if resp:
        return resp
    try:
        project = safe_project_name(project)
        sub_id = safe_project_name(sub_id)
    except ValueError:
        abort(400)

    sub_dir = submission_root(project) / sub_id
    if not sub_dir.exists() or not sub_dir.is_dir():
        abort(404)

    error = ""
    if request.method == "POST":
        reason = (request.form.get("reason") or "").strip()
        if not reason:
            error = "Reject reason is required."
        else:
            apply_reject(project, reason, sub_id)
            return render_template(
                "reject_reason.html",
                app_name=APP_NAME,
                user=current_user(),
                role=current_role(),
                project=project,
                project_name=split_project_ref(project)[1],
                owner_name=project_owner_name(project, read_status(project)),
                sub_id=sub_id,
                error="",
                done=True,
            )

    return render_template(
        "reject_reason.html",
        app_name=APP_NAME,
        user=current_user(),
        role=current_role(),
        project=project,
        project_name=split_project_ref(project)[1],
        owner_name=project_owner_name(project, read_status(project)),
        sub_id=sub_id,
        error=error,
        done=False,
    )

@app.post("/approve/<project>")
def approve_project(project):
    resp = require_approver()
    if resp:
        return resp
    try:
        project = safe_project_name(project)
    except ValueError:
        abort(400)

    tag = (request.form.get("tag") or "").strip()
    if not tag:
        tag = "REV_" + datetime.now().strftime("%Y%m%d_%H%M")

    st = read_status(project)
    sub_id = (request.form.get("sub_id") or "").strip()
    if sub_id:
        try:
            sub_id = safe_project_name(sub_id)
        except ValueError:
            abort(400)
    else:
        sub_id = st.get("latestSubmissionId")
    if not sub_id:
        flash("No submission found to approve.")
        return redirect(url_for("home"))

    sub_dir = submission_root(project) / sub_id
    zip_path = sub_dir / "upload.zip"
    meta_path = sub_dir / "meta.json"
    if not zip_path.exists() or not meta_path.exists():
        flash("Submission files missing.")
        return redirect(url_for("home"))

    # Extract into a temp folder (safe)
    tmp_dir = sub_dir / "_extracted_tmp"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        safe_extract_zip(zip_path, tmp_dir)
    except Exception as e:
        log(f"APPROVE_EXTRACT_FAIL project={project} sub={sub_id} err={e}")
        flash(f"ZIP extract failed: {e}")
        return redirect(url_for("home"))

    # Publish changed files back to original source root when mapped from download paths.
    sub_meta = {}
    try:
        sub_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        sub_meta = {}
    use_browse_root = bool(sub_meta.get("uploadMappedToBrowseRoot"))
    mapped_root = str(sub_meta.get("uploadMappedRoot") or "").strip()
    if mapped_root and Path(mapped_root).resolve() == BROWSE_ROOT.resolve():
        use_browse_root = True
    if use_browse_root:
        dst_projects = BROWSE_ROOT
        dst_projects.mkdir(parents=True, exist_ok=True)
    else:
        dst_projects = project_path(project)
    dst_release = RELEASED_DIR / f"{project}_{tag}"

    try:
        # 1) copy new files normally; changed files become versioned files in same folder
        changed_folder = dst_projects / "_ChangedFiles" / f"{sub_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        publish_counts = copy_tree_with_version_for_changed(tmp_dir, dst_projects, changed_folder)
        for op in publish_counts.get("operations", []):
            if op.get("type") == "versioned":
                log(
                    "APPROVE_FILE_DEST "
                    f"project={project} sub={sub_id} target={op.get('target')} backup={op.get('backup')}"
                )
            else:
                log(
                    "APPROVE_FILE_DEST "
                    f"project={project} sub={sub_id} type={op.get('type')} target={op.get('target')}"
                )

        # 2) snapshot to Released
        if dst_release.exists():
            shutil.rmtree(dst_release)
        shutil.copytree(dst_projects, dst_release)

        # 3) mark Released read-only (best effort)
        for f in dst_release.rglob("*"):
            if f.is_file():
                try:
                    os.chmod(f, 0o444)
                except Exception:
                    pass

        # Update status
        approved = {
            "state": "Approved",
            "approvedBy": current_user(),
            "approvedAt": datetime.now().isoformat(timespec="seconds"),
            "releaseTag": tag,
            "approvedFromSubmissionId": sub_id
        }
        write_status_preserve_note(project, approved)
        update_submission_review(project, sub_id, "Approved", "")

        log(
            f"APPROVE project={project} tag={tag} by={current_user()} fromSub={sub_id} "
            f"added={publish_counts['added']} versioned={publish_counts['versioned']} "
            f"unchanged={publish_counts['unchanged']} publishRoot={dst_projects} changedFolder={changed_folder}"
        )
        flash(f"Approved & published {project} as {tag}.")
        return redirect(url_for("home", tab="history"))

    except Exception as e:
        log(f"APPROVE_FAIL project={project} tag={tag} by={current_user()} err={e}")
        flash(f"Approve failed: {e}")
        return redirect(url_for("home"))

    finally:
        # cleanup tmp
        try:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
        except Exception:
            pass

@app.post("/note/<project>")
def update_note(project):
    resp = require_login()
    if resp:
        return resp
    try:
        project = safe_project_name(project)
    except ValueError:
        abort(400)

    note = (request.form.get("note") or "").strip()
    st = read_status(project)
    st["note"] = note
    write_status(project, st)
    log(f"NOTE project={project} by={current_user()} len={len(note)}")
    flash("Note updated.")
    return redirect(url_for("home"))


if __name__ == "__main__":
    host = os.getenv("PDM_HOST", "0.0.0.0")
    port = int(os.getenv("PDM_PORT", "5000"))
    threads = int(os.getenv("PDM_THREADS", "8"))
    use_waitress = os.getenv("PDM_USE_WAITRESS", "1") == "1"

    if use_waitress:
        try:
            from waitress import serve
            serve(app, host=host, port=port, threads=threads)
        except Exception:
            app.run(host=host, port=port, debug=False, threaded=True)
    else:
        app.run(host=host, port=port, debug=False, threaded=True)
