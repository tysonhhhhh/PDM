import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List


class PDMStorage:
    def __init__(
        self,
        web_base: Path,
        db_file: Path,
        users_file: Path,
        projects_dir: Path,
        submissions_dir: Path,
    ) -> None:
        self.web_base = web_base
        self.db_file = db_file
        self.users_file = users_file
        self.projects_dir = projects_dir
        self.submissions_dir = submissions_dir
        self.db_lock = threading.Lock()
        self.file_lock = threading.Lock()

    def _db_conn(self) -> sqlite3.Connection:
        self.web_base.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_file)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self) -> None:
        with self.db_lock:
            with self._db_conn() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        username TEXT PRIMARY KEY,
                        password_hash TEXT NOT NULL,
                        role TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS project_status (
                        project TEXT PRIMARY KEY,
                        data_json TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS submission_meta (
                        project TEXT NOT NULL,
                        sub_id TEXT NOT NULL,
                        data_json TEXT NOT NULL,
                        PRIMARY KEY (project, sub_id)
                    )
                    """
                )
                conn.commit()

    def load_users(self) -> Dict[str, Dict[str, Any]]:
        self.init_db()
        with self._db_conn() as conn:
            rows = conn.execute("SELECT username, password_hash, role FROM users").fetchall()
            if rows:
                return {
                    r["username"]: {"password_hash": r["password_hash"], "role": r["role"]}
                    for r in rows
                }

        if self.users_file.exists():
            try:
                users = json.loads(self.users_file.read_text(encoding="utf-8"))
            except Exception:
                users = {}
            if users:
                with self.db_lock:
                    with self._db_conn() as conn:
                        for username, rec in users.items():
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO users(username, password_hash, role)
                                VALUES (?, ?, ?)
                                """,
                                (username, rec.get("password_hash", ""), rec.get("role", "")),
                            )
                        conn.commit()
                return users
        return {}

    def upsert_user(self, username: str, password_hash: str, role: str) -> None:
        self.init_db()
        with self.db_lock:
            with self._db_conn() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO users(username, password_hash, role)
                    VALUES (?, ?, ?)
                    """,
                    (username, password_hash, role),
                )
                conn.commit()

    def set_user_password(self, username: str, password_hash: str) -> bool:
        self.init_db()
        with self.db_lock:
            with self._db_conn() as conn:
                cur = conn.execute(
                    "UPDATE users SET password_hash=? WHERE username=?",
                    (password_hash, username),
                )
                conn.commit()
                return cur.rowcount > 0

    def set_user_role(self, username: str, role: str) -> bool:
        self.init_db()
        with self.db_lock:
            with self._db_conn() as conn:
                cur = conn.execute(
                    "UPDATE users SET role=? WHERE username=?",
                    (role, username),
                )
                conn.commit()
                return cur.rowcount > 0

    def list_projects(self) -> List[str]:
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        return [
            p.name
            for p in sorted(
                [x for x in self.projects_dir.iterdir() if x.is_dir()],
                key=lambda x: x.name.lower(),
            )
        ]

    def _status_path(self, project: str) -> Path:
        return self.projects_dir / project / "_STATUS.json"

    def read_status(self, project: str) -> Dict[str, Any]:
        self.init_db()
        with self._db_conn() as conn:
            row = conn.execute(
                "SELECT data_json FROM project_status WHERE project=?",
                (project,),
            ).fetchone()
        if row:
            try:
                return json.loads(row["data_json"])
            except Exception:
                pass

        status_path = self._status_path(project)
        if not status_path.exists():
            return {"state": "InWork", "note": ""}

        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception:
            return {"state": "Unknown", "error": "STATUS corrupt", "note": ""}

        with self.db_lock:
            with self._db_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO project_status(project, data_json)
                    VALUES (?, ?)
                    ON CONFLICT(project) DO UPDATE SET data_json = excluded.data_json
                    """,
                    (project, json.dumps(data)),
                )
                conn.commit()
        return data

    def write_status(self, project: str, data: Dict[str, Any]) -> None:
        self.init_db()
        with self.db_lock:
            with self._db_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO project_status(project, data_json)
                    VALUES (?, ?)
                    ON CONFLICT(project) DO UPDATE SET data_json = excluded.data_json
                    """,
                    (project, json.dumps(data)),
                )
                conn.commit()

        status_path = self._status_path(project)
        temp_path = status_path.with_suffix(".json.tmp")
        with self.file_lock:
            temp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(temp_path, status_path)

    def write_status_preserve_note(self, project: str, data: Dict[str, Any]) -> None:
        existing = self.read_status(project)
        if "note" not in data and "note" in existing:
            data["note"] = existing["note"]
        self.write_status(project, data)

    def _meta_path(self, project: str, sub_id: str) -> Path:
        return self.submissions_dir / project / sub_id / "meta.json"

    def save_submission_meta(self, project: str, sub_id: str, meta: Dict[str, Any]) -> None:
        self.init_db()
        with self.db_lock:
            with self._db_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO submission_meta(project, sub_id, data_json)
                    VALUES (?, ?, ?)
                    ON CONFLICT(project, sub_id) DO UPDATE SET data_json = excluded.data_json
                    """,
                    (project, sub_id, json.dumps(meta)),
                )
                conn.commit()

    def get_submission_meta(self, project: str, sub_id: str) -> Dict[str, Any]:
        self.init_db()
        with self._db_conn() as conn:
            row = conn.execute(
                "SELECT data_json FROM submission_meta WHERE project=? AND sub_id=?",
                (project, sub_id),
            ).fetchone()
        if row:
            try:
                return json.loads(row["data_json"])
            except Exception:
                return {}

        meta_path = self._meta_path(project, sub_id)
        if meta_path.exists():
            try:
                return json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def list_submission_meta(self, project: str) -> List[Dict[str, Any]]:
        self.init_db()
        with self._db_conn() as conn:
            rows = conn.execute(
                "SELECT sub_id, data_json FROM submission_meta WHERE project=? ORDER BY sub_id DESC",
                (project,),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        if rows:
            for row in rows:
                try:
                    meta = json.loads(row["data_json"])
                except Exception:
                    continue
                out.append({"id": row["sub_id"], "meta": meta})
            return out

        root = self.submissions_dir / project
        if root.exists():
            for d in sorted([x for x in root.iterdir() if x.is_dir()], reverse=True):
                meta_path = d / "meta.json"
                if not meta_path.exists():
                    continue
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                out.append({"id": d.name, "meta": meta})
                self.save_submission_meta(project, d.name, meta)
        return out

    def list_submission_summaries(self, project: str) -> List[Dict[str, Any]]:
        summaries: List[Dict[str, Any]] = []
        for row in self.list_submission_meta(project):
            meta = row["meta"]
            summaries.append(
                {
                    "id": row["id"],
                    "submittedBy": meta.get("submittedBy", ""),
                    "submittedAt": meta.get("submittedAt", ""),
                    "reviewStatus": meta.get("reviewStatus", ""),
                    "reviewReason": meta.get("reviewReason", ""),
                    "reviewedAt": meta.get("reviewedAt", ""),
                    "reviewedBy": meta.get("reviewedBy", ""),
                }
            )
        return summaries

    def submission_zip_name(self, project: str, sub_id: str) -> str:
        if not sub_id:
            return "-"
        meta = self.get_submission_meta(project, sub_id)
        if not meta:
            return "-"
        filename = (meta.get("filename") or "").strip()
        if filename:
            return filename
        files = meta.get("files") or []
        if isinstance(files, list) and files:
            return str(files[0])
        return "upload.zip"

    def update_submission_review(
        self,
        project: str,
        sub_id: str,
        review_status: str,
        review_reason: str,
        reviewed_by: str,
        reviewed_at: str,
    ) -> None:
        if not sub_id:
            return
        meta = self.get_submission_meta(project, sub_id)
        if not meta:
            return
        meta["reviewStatus"] = review_status
        meta["reviewReason"] = review_reason
        meta["reviewedBy"] = reviewed_by
        meta["reviewedAt"] = reviewed_at
        self.save_submission_meta(project, sub_id, meta)
