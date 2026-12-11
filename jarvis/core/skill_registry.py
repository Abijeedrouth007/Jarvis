from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import Any

from jarvis.core.redactor import redact_secrets, redact_structure

SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
VALID_SKILL_MODES = frozenset({"daily", "pc", "shared", "all"})
VALID_SKILL_STATUSES = frozenset({"drafting", "pending", "active", "rejected", "disabled", "failed"})
DEFAULT_DRAFT_TTL_SECONDS = 120


def normalize_slug(raw: str) -> str:
    """Convert a human skill name into a safe lowercase slug matching SLUG_RE."""
    cleaned = re.sub(r"[^a-z0-9]+", "_", str(raw or "").strip().lower()).strip("_")
    cleaned = re.sub(r"_+", "_", cleaned)
    if cleaned and not cleaned[0].isalpha():
        cleaned = f"skill_{cleaned}"
    cleaned = cleaned[:40].rstrip("_")
    if not cleaned or not SLUG_RE.match(cleaned):
        raise ValueError(
            f"Invalid skill name {raw!r}. Use 2-40 lowercase letters, digits, or underscores starting with a letter."
        )
    return cleaned


@dataclass
class SkillManifest:
    slug: str
    name: str
    description: str
    version: int
    tier: int  # 1 = Composed Recipe, 2 = Sandboxed Python
    status: str = "pending"
    mode: str = "all"
    requires_confirm: bool = False
    allow_network: bool = False
    args_schema: dict[str, str] = field(default_factory=dict)
    steps: list[dict[str, Any]] = field(default_factory=list)
    summarize_prompt: str = ""
    test_report: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    error: str = ""
    last_runtime_error: str = ""
    failure_count: int = 0
    code_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "description": self.description,
            "version": int(self.version),
            "tier": int(self.tier),
            "status": self.status,
            "mode": self.mode,
            "requires_confirm": bool(self.requires_confirm),
            "allow_network": bool(self.allow_network),
            "args_schema": dict(self.args_schema),
            "steps": list(self.steps),
            "summarize_prompt": self.summarize_prompt,
            "test_report": dict(self.test_report),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "error": self.error,
            "last_runtime_error": self.last_runtime_error,
            "failure_count": int(self.failure_count),
            "code_sha256": self.code_sha256,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SkillManifest":
        return cls(
            slug=str(data.get("slug") or ""),
            name=str(data.get("name") or data.get("slug") or ""),
            description=str(data.get("description") or ""),
            version=int(data.get("version") or 1),
            tier=int(data.get("tier") or 1),
            status=str(data.get("status") or "pending"),
            mode=str(data.get("mode") or "all"),
            requires_confirm=bool(data.get("requires_confirm", False)),
            allow_network=bool(data.get("allow_network", False)),
            args_schema=dict(data.get("args_schema") or {}),
            steps=list(data.get("steps") or []),
            summarize_prompt=str(data.get("summarize_prompt") or ""),
            test_report=dict(data.get("test_report") or {}),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            error=str(data.get("error") or ""),
            last_runtime_error=str(data.get("last_runtime_error") or ""),
            failure_count=int(data.get("failure_count") or 0),
            code_sha256=str(data.get("code_sha256") or ""),
        )


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(redact_structure(payload), indent=2, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class SkillRegistry:
    """Thread-safe, atomic, versioned skill registry stored under data/skills/."""

    def __init__(
        self,
        base_dir: str | Path = Path("data") / "skills",
        *,
        draft_ttl_seconds: int = DEFAULT_DRAFT_TTL_SECONDS,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.index_path = self.base_dir / "registry.json"
        self.draft_ttl_seconds = max(10, int(draft_ttl_seconds))
        self._lock = threading.Lock()

    def _load_index_unlocked(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return {"version": 1, "skills": {}}
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("skills"), dict):
                return raw
        except (OSError, json.JSONDecodeError):
            pass
        return {"version": 1, "skills": {}}

    def _save_index_unlocked(self, index: dict[str, Any]) -> None:
        _atomic_write_json(self.index_path, index)

    def version_dir(self, slug: str, version: int) -> Path:
        safe_slug = normalize_slug(slug)
        return self.base_dir / safe_slug / f"v{int(version)}"

    def state_path(self, slug: str) -> Path:
        safe_slug = normalize_slug(slug)
        return self.base_dir / safe_slug / "state.json"

    def _load_manifest_unlocked(self, slug: str, version: int) -> SkillManifest | None:
        mpath = self.version_dir(slug, version) / "manifest.json"
        if not mpath.exists():
            return None
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return SkillManifest.from_dict(data)
        except (OSError, json.JSONDecodeError):
            return None
        return None

    def _save_manifest_unlocked(self, manifest: SkillManifest) -> None:
        vdir = self.version_dir(manifest.slug, manifest.version)
        vdir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(vdir / "manifest.json", manifest.to_dict())

    def expire_stale_drafts(self) -> list[str]:
        """Flip any 'drafting' entry older than draft_ttl_seconds to 'failed' so hangs never stay silent."""
        expired: list[str] = []
        cutoff = datetime.now() - timedelta(seconds=self.draft_ttl_seconds)
        with self._lock:
            index = self._load_index_unlocked()
            changed = False
            for slug, rec in index["skills"].items():
                pending_v = rec.get("pending_version")
                if not pending_v:
                    continue
                manifest = self._load_manifest_unlocked(slug, int(pending_v))
                if manifest is None or manifest.status != "drafting":
                    continue
                ts_str = manifest.updated_at or manifest.created_at
                try:
                    ts = datetime.fromisoformat(ts_str)
                except ValueError:
                    ts = cutoff - timedelta(seconds=1)
                if ts <= cutoff:
                    manifest.status = "failed"
                    manifest.error = (
                        f"Drafting timed out after {self.draft_ttl_seconds}s without completing."
                    )
                    manifest.updated_at = _now_iso()
                    self._save_manifest_unlocked(manifest)
                    rec["pending_status"] = "failed"
                    rec["updated_at"] = manifest.updated_at
                    expired.append(slug)
                    changed = True
            if changed:
                self._save_index_unlocked(index)
        return expired

    def begin_draft(self, slug: str, *, name: str = "", description: str = "", tier: int = 1) -> SkillManifest:
        """Reserve the next version number in 'drafting' status for background authoring."""
        safe_slug = normalize_slug(slug)
        now = _now_iso()
        with self._lock:
            index = self._load_index_unlocked()
            rec = index["skills"].setdefault(
                safe_slug,
                {
                    "slug": safe_slug,
                    "active_version": None,
                    "previous_versions": [],
                    "latest_version": 0,
                    "pending_version": None,
                    "pending_status": "",
                    "created_at": now,
                    "updated_at": now,
                },
            )
            next_v = int(rec.get("latest_version") or 0) + 1
            manifest = SkillManifest(
                slug=safe_slug,
                name=name or safe_slug.replace("_", " ").title(),
                description=description,
                version=next_v,
                tier=int(tier),
                status="drafting",
                created_at=now,
                updated_at=now,
            )
            self._save_manifest_unlocked(manifest)
            rec["latest_version"] = next_v
            rec["pending_version"] = next_v
            rec["pending_status"] = "drafting"
            rec["updated_at"] = now
            self._save_index_unlocked(index)
            return manifest

    def stage_version(
        self,
        *,
        slug: str,
        name: str,
        description: str,
        tier: int,
        mode: str = "all",
        requires_confirm: bool = False,
        allow_network: bool = False,
        args_schema: dict[str, str] | None = None,
        steps: list[dict[str, Any]] | None = None,
        summarize_prompt: str = "",
        skill_code: str = "",
        test_code: str = "",
        test_report: dict[str, Any] | None = None,
        version: int | None = None,
        status: str = "pending",
        error: str = "",
    ) -> SkillManifest:
        """Stage a complete skill version (Tier 1 or Tier 2) as 'pending' (or 'failed'). Never auto-activates."""
        safe_slug = normalize_slug(slug)
        norm_mode = str(mode or "all").strip().lower()
        if norm_mode not in VALID_SKILL_MODES:
            norm_mode = "all"
        if status not in {"pending", "failed"}:
            raise ValueError("Staged skills must have status 'pending' or 'failed'.")

        now = _now_iso()
        with self._lock:
            index = self._load_index_unlocked()
            rec = index["skills"].setdefault(
                safe_slug,
                {
                    "slug": safe_slug,
                    "active_version": None,
                    "previous_versions": [],
                    "latest_version": 0,
                    "pending_version": None,
                    "pending_status": "",
                    "created_at": now,
                    "updated_at": now,
                },
            )
            target_v = int(version) if version is not None else int(rec.get("latest_version") or 0) + 1
            manifest = SkillManifest(
                slug=safe_slug,
                name=name.strip() or safe_slug.replace("_", " ").title(),
                description=description.strip(),
                version=target_v,
                tier=int(tier),
                status=status,
                mode=norm_mode,
                requires_confirm=bool(requires_confirm),
                allow_network=bool(allow_network),
                args_schema=dict(args_schema or {}),
                steps=list(steps or []),
                summarize_prompt=str(summarize_prompt or "").strip(),
                test_report=dict(test_report or {}),
                created_at=now,
                updated_at=now,
                error=redact_secrets(error) if error else "",
            )
            vdir = self.version_dir(safe_slug, target_v)
            vdir.mkdir(parents=True, exist_ok=True)
            if int(tier) == 2 and skill_code:
                manifest.code_sha256 = hashlib.sha256(skill_code.encode("utf-8")).hexdigest()
                (vdir / "skill.py").write_text(skill_code, encoding="utf-8")
            if int(tier) == 2 and test_code:
                (vdir / "test_skill.py").write_text(test_code, encoding="utf-8")
            self._save_manifest_unlocked(manifest)

            rec["latest_version"] = max(int(rec.get("latest_version") or 0), target_v)
            rec["pending_version"] = target_v
            rec["pending_status"] = status
            rec["updated_at"] = now
            self._save_index_unlocked(index)
            return manifest

    def record_diagnostics_report(
        self,
        slug: str,
        version: int,
        report: dict[str, Any],
    ) -> SkillManifest | None:
        """Atomically merge diagnostics/fuzzing results into a skill version's manifest.json."""
        safe_slug = normalize_slug(slug)
        with self._lock:
            manifest = self._load_manifest_unlocked(safe_slug, int(version))
            if manifest is None:
                return None
            merged = dict(manifest.test_report or {})
            merged.update(redact_structure(dict(report or {})))
            manifest.test_report = merged
            manifest.updated_at = _now_iso()
            self._save_manifest_unlocked(manifest)
            return manifest

    def approve(
        self,
        slug: str,
        *,
        version: int | None = None,
        require_adversarial: bool = True,
        force: bool = False,
    ) -> tuple[bool, str, SkillManifest | None]:
        """Atomically promote a pending version to active. Enforces pre-approval adversarial gate."""
        self.expire_stale_drafts()
        safe_slug = normalize_slug(slug)
        with self._lock:
            index = self._load_index_unlocked()
            rec = index["skills"].get(safe_slug)
            if not rec:
                return False, f"Skill '{safe_slug}' was not found.", None

            pending_v = rec.get("pending_version")
            target_v = int(version) if version is not None else (int(pending_v) if pending_v else None)
            if target_v is None:
                active_v = rec.get("active_version")
                if active_v:
                    active_m = self._load_manifest_unlocked(safe_slug, int(active_v))
                    return False, f"Skill '{safe_slug}' v{active_v} is already active (nothing pending).", active_m
                return False, f"Skill '{safe_slug}' has no pending version to approve.", None

            manifest = self._load_manifest_unlocked(safe_slug, target_v)
            if manifest is None:
                return False, f"Manifest for '{safe_slug}' v{target_v} is missing.", None
            if manifest.status == "active":
                return False, f"Skill '{safe_slug}' v{target_v} is already active.", manifest
            if manifest.status != "pending":
                return (
                    False,
                    f"Skill '{safe_slug}' v{target_v} cannot be approved because its status is '{manifest.status}'.",
                    manifest,
                )

            if require_adversarial and not force:
                tr = manifest.test_report or {}
                if tr.get("adversarial_passed") is not True:
                    failures = tr.get("failures") or []
                    reason_hint = f" Failures: {'; '.join(str(f) for f in failures[:3])}." if failures else ""
                    return (
                        False,
                        f"Blocked: skill '{safe_slug}' v{target_v} has not passed pre-approval adversarial diagnostics.{reason_hint} "
                        f"Run 'skill diagnose {safe_slug}' first.",
                        manifest,
                    )

            prev_active = rec.get("active_version")
            if prev_active is not None and int(prev_active) != target_v:
                history = list(rec.get("previous_versions") or [])
                if int(prev_active) not in history:
                    history.append(int(prev_active))
                rec["previous_versions"] = history[-10:]

            manifest.status = "active"
            manifest.updated_at = _now_iso()
            self._save_manifest_unlocked(manifest)

            rec["active_version"] = target_v
            rec["pending_version"] = None
            rec["pending_status"] = ""
            rec["updated_at"] = manifest.updated_at
            self._save_index_unlocked(index)
            return True, f"Approved and activated skill '{safe_slug}' v{target_v}.", manifest

    def reject(self, slug: str) -> tuple[bool, str]:
        """Reject and clear the pending version of a skill."""
        self.expire_stale_drafts()
        safe_slug = normalize_slug(slug)
        with self._lock:
            index = self._load_index_unlocked()
            rec = index["skills"].get(safe_slug)
            if not rec or not rec.get("pending_version"):
                return False, f"Skill '{safe_slug}' has no pending version to reject."
            pv = int(rec["pending_version"])
            manifest = self._load_manifest_unlocked(safe_slug, pv)
            if manifest is not None:
                manifest.status = "rejected"
                manifest.updated_at = _now_iso()
                self._save_manifest_unlocked(manifest)
            rec["pending_version"] = None
            rec["pending_status"] = ""
            rec["updated_at"] = _now_iso()
            self._save_index_unlocked(index)
            return True, f"Rejected pending skill '{safe_slug}' v{pv}."

    def rollback(self, slug: str) -> tuple[bool, str, SkillManifest | None]:
        """Revert an active skill to its immediately preceding approved version."""
        safe_slug = normalize_slug(slug)
        with self._lock:
            index = self._load_index_unlocked()
            rec = index["skills"].get(safe_slug)
            if not rec:
                return False, f"Skill '{safe_slug}' was not found.", None
            history = list(rec.get("previous_versions") or [])
            if not history:
                return False, f"Skill '{safe_slug}' has no previous version to roll back to.", None

            prev_v = int(history.pop())
            prev_manifest = self._load_manifest_unlocked(safe_slug, prev_v)
            if prev_manifest is None:
                return False, f"Previous version v{prev_v} of '{safe_slug}' is missing on disk.", None

            cur_v = rec.get("active_version")
            if cur_v is not None:
                cur_manifest = self._load_manifest_unlocked(safe_slug, int(cur_v))
                if cur_manifest is not None:
                    cur_manifest.status = "disabled"
                    cur_manifest.updated_at = _now_iso()
                    self._save_manifest_unlocked(cur_manifest)

            prev_manifest.status = "active"
            prev_manifest.updated_at = _now_iso()
            self._save_manifest_unlocked(prev_manifest)

            rec["active_version"] = prev_v
            rec["previous_versions"] = history
            rec["updated_at"] = prev_manifest.updated_at
            self._save_index_unlocked(index)
            return True, f"Rolled back skill '{safe_slug}' to v{prev_v}.", prev_manifest

    def delete(self, slug: str) -> tuple[bool, str]:
        """Delete a skill from the registry and remove its directory."""
        safe_slug = normalize_slug(slug)
        with self._lock:
            index = self._load_index_unlocked()
            if safe_slug not in index["skills"]:
                return False, f"Skill '{safe_slug}' was not found."
            del index["skills"][safe_slug]
            self._save_index_unlocked(index)
            skill_root = self.base_dir / safe_slug
            if skill_root.exists():
                shutil.rmtree(skill_root, ignore_errors=True)
            return True, f"Deleted skill '{safe_slug}'."

    def get_active(self, slug: str) -> SkillManifest | None:
        safe_slug = normalize_slug(slug)
        with self._lock:
            index = self._load_index_unlocked()
            rec = index["skills"].get(safe_slug)
            if not rec or not rec.get("active_version"):
                return None
            return self._load_manifest_unlocked(safe_slug, int(rec["active_version"]))

    def get_pending(self, slug: str) -> SkillManifest | None:
        self.expire_stale_drafts()
        safe_slug = normalize_slug(slug)
        with self._lock:
            index = self._load_index_unlocked()
            rec = index["skills"].get(safe_slug)
            if not rec or not rec.get("pending_version"):
                return None
            return self._load_manifest_unlocked(safe_slug, int(rec["pending_version"]))

    def get_latest(self, slug: str) -> SkillManifest | None:
        self.expire_stale_drafts()
        safe_slug = normalize_slug(slug)
        with self._lock:
            index = self._load_index_unlocked()
            rec = index["skills"].get(safe_slug)
            if not rec:
                return None
            v = rec.get("pending_version") or rec.get("active_version") or rec.get("latest_version")
            if not v:
                return None
            return self._load_manifest_unlocked(safe_slug, int(v))

    def record_runtime_result(self, slug: str, *, ok: bool, error: str = "") -> None:
        """Persist runtime failure diagnostics on the active manifest so self-repair can inspect them."""
        safe_slug = normalize_slug(slug)
        with self._lock:
            index = self._load_index_unlocked()
            rec = index["skills"].get(safe_slug)
            if not rec or not rec.get("active_version"):
                return
            manifest = self._load_manifest_unlocked(safe_slug, int(rec["active_version"]))
            if manifest is None:
                return
            if ok:
                manifest.last_runtime_error = ""
            else:
                manifest.last_runtime_error = redact_secrets(error)[:400]
                manifest.failure_count = int(manifest.failure_count) + 1
            manifest.updated_at = _now_iso()
            self._save_manifest_unlocked(manifest)

    def _mode_compatible(self, skill_mode: str, active_mode: str) -> bool:
        norm_active = str(active_mode or "all").strip().lower()
        norm_skill = str(skill_mode or "all").strip().lower()
        if norm_active == "all" or norm_skill == "shared":
            return True
        return norm_skill == norm_active

    def list_skills(
        self,
        *,
        mode: str = "all",
        include_pending: bool = True,
    ) -> dict[str, list[SkillManifest]]:
        """Return {'active': [...], 'pending': [...]} filtered by Pattern A mode compatibility."""
        self.expire_stale_drafts()
        active_list: list[SkillManifest] = []
        pending_list: list[SkillManifest] = []
        with self._lock:
            index = self._load_index_unlocked()
            for slug in sorted(index["skills"].keys()):
                rec = index["skills"][slug]
                av = rec.get("active_version")
                if av:
                    am = self._load_manifest_unlocked(slug, int(av))
                    if am is not None and self._mode_compatible(am.mode, mode):
                        active_list.append(am)
                pv = rec.get("pending_version")
                if include_pending and pv:
                    pm = self._load_manifest_unlocked(slug, int(pv))
                    if pm is not None and pm.status in {"pending", "drafting", "failed"}:
                        if mode == "all" or self._mode_compatible(pm.mode, mode):
                            pending_list.append(pm)
        return {"active": active_list, "pending": pending_list}

    def build_prompt_summary(self, *, mode: str = "all", max_skills: int = 12) -> str:
        """Return a concise prompt snippet listing active learned skills for build_conversation_config."""
        listing = self.list_skills(mode=mode, include_pending=False)
        active = listing["active"][:max_skills]
        if not active:
            return ""
        items: list[str] = []
        for skill in active:
            args_hint = ", ".join(skill.args_schema.keys()) if skill.args_schema else "none"
            confirm_tag = " [confirm]" if skill.requires_confirm else ""
            items.append(f"{skill.slug} ({skill.description}; args: {args_hint}){confirm_tag}")
        return "Active learned skills (invoke via `manage_skills(action='run', name='<slug>', args=...)`): " + "; ".join(items) + "."
