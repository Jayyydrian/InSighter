#!/usr/bin/env python3
"""Fail-closed pre-run authorization gate for the face pilot."""

from __future__ import annotations

import argparse
import csv
from collections import Counter
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from datetime import date
from typing import Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png"})
PARTICIPANT_CODE = re.compile(r"P-[A-F0-9]{8}", re.ASCII)
SHA256 = re.compile(r"[a-fA-F0-9]{64}", re.ASCII)
GIT_COMMIT = re.compile(r"[a-fA-F0-9]{40}", re.ASCII)
FIXED_SOURCE_FILES = frozenset(
    {
        "scripts/face_eval.py",
        "desktop_app/face_camera.py",
        "requirements-face.lock.txt",
    }
)
APPROVAL_DOCUMENTS = {
    "approval_document_sha256": "partner-approval.pdf",
    "dpo_review_document_sha256": "dpo-review.pdf",
}
REQUIRED_MODEL_FILES = frozenset(
    {
        "models/buffalo_l/.face_auth_manifest.json",
        "models/buffalo_l/1k3d68.onnx",
        "models/buffalo_l/2d106det.onnx",
        "models/buffalo_l/det_10g.onnx",
        "models/buffalo_l/genderage.onnx",
        "models/buffalo_l/w600k_r50.onnx",
        "models/auraface/glintr100.onnx",
        "models/yunet/face_detection_yunet_2026may.onnx",
    }
)
SYNC_DIRECTORY_NAMES = frozenset(
    {
        "onedrive",
        "dropbox",
        "google drive",
        "googledrive",
        "box",
        "icloud drive",
        "nextcloud",
        "pcloud",
        "mega",
        "sync.com",
        "resilio sync",
    }
)
SYNC_ROOT_ENV_NAMES = (
    "OneDrive",
    "OneDriveCommercial",
    "OneDriveConsumer",
    "Dropbox",
    "GoogleDrive",
    "BOX_SYNC_ROOT",
    "MEGA",
    "Nextcloud",
    "pCloud",
)


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _placeholder(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return True
    normalized = value.strip().casefold()
    return (
        normalized.startswith("<")
        or normalized.endswith(">")
        or normalized in {"todo", "tbd", "placeholder", "example"}
        or "replace_me" in normalized
        or "to be completed" in normalized
    )


def _record_error(errors: Counter[str], category: str, count: int = 1) -> None:
    if count > 0:
        errors[category] += count


def _read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file_handle:
        for block in iter(lambda: file_handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _sha256_lf(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _source_file_paths(repo: Path) -> tuple[set[str], bool]:
    face_auth = repo / "face_auth"
    if not face_auth.is_dir() or face_auth.is_symlink():
        return set(FIXED_SOURCE_FILES), False
    entries = list(face_auth.iterdir())
    if any(entry.is_symlink() or not entry.is_file() or entry.suffix != ".py" for entry in entries):
        return set(FIXED_SOURCE_FILES), False
    return set(FIXED_SOURCE_FILES).union(
        entry.relative_to(repo).as_posix() for entry in entries
    ), True


def _git_output(
    command: Sequence[str],
    *,
    cwd: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> str | None:
    try:
        result = runner(
            list(command),
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _check_source_manifest(
    authorization: dict[str, object],
    repo: Path,
    errors: Counter[str],
    *,
    git_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> None:
    if git_runner is None:
        git_runner = subprocess.run
    expected_commit = authorization.get("approved_git_commit")
    current_commit = _git_output(
        ("git", "rev-parse", "HEAD"), cwd=repo, runner=git_runner
    )
    if (
        not isinstance(expected_commit, str)
        or GIT_COMMIT.fullmatch(expected_commit) is None
        or current_commit is None
        or expected_commit.casefold() != current_commit.casefold()
    ):
        errors["git_commit_mismatch"] += 1

    required_paths, valid_layout = _source_file_paths(repo)
    if not valid_layout:
        errors["source_manifest_invalid"] += 1
    recorded = authorization.get("approved_source_files")
    if not isinstance(recorded, list):
        errors["source_manifest_invalid"] += 1
        return

    recorded_hashes: dict[str, str] = {}
    for entry in recorded:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"path", "sha256"}
            or not isinstance(entry.get("path"), str)
            or not isinstance(entry.get("sha256"), str)
            or SHA256.fullmatch(entry["sha256"]) is None
        ):
            errors["source_manifest_invalid"] += 1
            continue
        relative = Path(entry["path"])
        relative_name = relative.as_posix()
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or relative_name in recorded_hashes
        ):
            errors["source_manifest_invalid"] += 1
            continue
        recorded_hashes[relative_name] = entry["sha256"].casefold()

    if set(recorded_hashes) != required_paths:
        errors["source_manifest_mismatch"] += 1

    if required_paths:
        tracked = _git_output(
            ("git", "ls-files", "--error-unmatch", "--", *sorted(required_paths)),
            cwd=repo,
            runner=git_runner,
        )
        if tracked is None:
            errors["source_files_untracked"] += 1
        status = _git_output(
            (
                "git",
                "status",
                "--porcelain",
                "--untracked-files=no",
                "--",
                *sorted(required_paths),
            ),
            cwd=repo,
            runner=git_runner,
        )
        if status is None:
            errors["source_status_unverified"] += 1
        elif status:
            errors["source_files_modified"] += 1

    for relative_name in sorted(required_paths & set(recorded_hashes)):
        source_path = repo / Path(relative_name)
        if source_path.is_symlink() or not source_path.is_file():
            errors["source_file_hash_mismatch"] += 1
            continue
        try:
            actual_hash = _sha256_lf(source_path)
        except OSError:
            errors["source_file_hash_mismatch"] += 1
            continue
        if actual_hash != recorded_hashes[relative_name]:
            errors["source_file_hash_mismatch"] += 1


def _check_approval_documents(
    authorization: dict[str, object], control: Path, errors: Counter[str]
) -> None:
    for field, filename in APPROVAL_DOCUMENTS.items():
        expected = authorization.get(field)
        try:
            actual = _sha256_file(control / filename)
        except OSError:
            actual = None
        if (
            not isinstance(expected, str)
            or SHA256.fullmatch(expected) is None
            or actual is None
            or expected.casefold() != actual
        ):
            errors["approval_document_hash_mismatch"] += 1


def _is_sync_root(path: Path) -> bool:
    if any(part.casefold() in SYNC_DIRECTORY_NAMES for part in path.parts):
        return True
    for variable_name in SYNC_ROOT_ENV_NAMES:
        root_value = os.environ.get(variable_name)
        if root_value:
            try:
                root = Path(root_value).expanduser().resolve()
            except (OSError, RuntimeError):
                continue
            if _is_within(path, root):
                return True
    return False


def _drive_is_removable(path: Path) -> bool | None:
    if os.name != "nt":
        return None
    drive = path.drive
    if not drive:
        return None
    try:
        drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive + "\\")
    except (AttributeError, OSError):
        return None
    if drive_type in (0, 1):
        return None
    return drive_type == 2


def _parse_whoami(output: str) -> tuple[str, str] | None:
    try:
        row = next(csv.reader(io.StringIO(output)))
    except (StopIteration, csv.Error):
        return None
    if len(row) < 2 or not row[0].strip() or not row[1].strip():
        return None
    return row[0].strip(), row[1].strip()


def _parse_icacls(
    output: str, expected_principal: str
) -> tuple[str, dict[str, int]]:
    entries: list[tuple[str, tuple[str, ...]]] = []
    counts: Counter[str] = Counter()
    for line in output.splitlines():
        normalized_line = line.strip()
        if not normalized_line:
            continue
        if "access is denied" in normalized_line.casefold():
            return "UNVERIFIED", {}
        if "(" not in normalized_line:
            continue
        prefix, separator, _ = normalized_line.partition("(")
        principal_prefix, principal_separator, _ = prefix.rpartition(":")
        if not principal_separator:
            return "UNVERIFIED", {}
        principal = principal_prefix.split()[-1].strip().strip('"').lstrip("*")
        permissions = "(" + normalized_line.partition("(")[2]
        tokens = tuple(re.findall(r"\(([^()]*)\)", permissions))
        if not principal or not tokens or "".join(
            f"({token})" for token in tokens
        ) != permissions:
            return "UNVERIFIED", {}
        entries.append((principal, tokens))

    if not entries:
        return "UNVERIFIED", {}

    counts["entries"] = len(entries)
    counts["principals"] = len({principal.casefold() for principal, _ in entries})
    counts["inherited"] = sum(
        "I" in tokens for _, tokens in entries
    )
    normalized_expected = expected_principal.casefold()
    forbidden_principals = {
        "everyone",
        "builtin\\users",
        "users",
        "nt authority\\authenticated users",
        "authenticated users",
        "s-1-1-0",
        "s-1-5-32-545",
        "s-1-5-11",
    }
    counts["unexpected"] = sum(
        principal.casefold() != normalized_expected
        or principal.casefold() in forbidden_principals
        for principal, _ in entries
    )
    has_read_grant = any(
        any(right in tokens for right in ("F", "M", "RX", "R"))
        for principal, tokens in entries
        if principal.casefold() == normalized_expected
    )
    if counts["inherited"] or counts["unexpected"] or not has_read_grant:
        return "FAIL", dict(counts)
    return "PASS", dict(counts)


def _data_acl_check(
    path: Path, expected_principal: str | None = None
) -> tuple[str, dict[str, int]]:
    if os.name != "nt":
        return "UNVERIFIED", {}
    try:
        identity = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if identity.returncode != 0:
            return "UNVERIFIED", {}
        parsed_identity = _parse_whoami(identity.stdout)
        if parsed_identity is None:
            return "UNVERIFIED", {}
        principal = expected_principal or parsed_identity[0]
        if principal.casefold() != parsed_identity[0].casefold():
            return "FAIL", {"entries": 0, "principals": 0, "inherited": 0, "unexpected": 1}
        acl = subprocess.run(
            ["icacls", str(path), "/T", "/C"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if (
            acl.returncode != 0
            or "access is denied" in (acl.stdout + acl.stderr).casefold()
        ):
            return "UNVERIFIED", {}
        return _parse_icacls(acl.stdout, principal)
    except (OSError, subprocess.SubprocessError):
        return "UNVERIFIED", {}


def _data_acl_status(path: Path) -> str:
    status, _ = _data_acl_check(path)
    return status


def _load_authorization(control: Path, errors: Counter[str]) -> dict[str, object] | None:
    try:
        value = _read_json(control / "authorization.json")
    except (OSError, UnicodeError, json.JSONDecodeError):
        errors["invalid_authorization"] += 1
        return None
    if not isinstance(value, dict):
        errors["invalid_authorization"] += 1
        return None
    return value


def _check_authorization(
    authorization: dict[str, object],
    repo: Path,
    control: Path,
    model_root: Path,
    errors: Counter[str],
    *,
    git_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str | None:
    if authorization.get("status") != "active":
        errors["authorization_not_active"] += 1

    required_approval_fields = (
        authorization.get("protocol_version") == "0.1",
        not _placeholder(authorization.get("partner_approval_reference")),
        not _placeholder(authorization.get("dpo_review_reference")),
        not _placeholder(authorization.get("approval_date")),
    )
    if not all(required_approval_fields):
        errors["approval_references_incomplete"] += 1
    approval_date = authorization.get("approval_date")
    if isinstance(approval_date, str) and not _placeholder(approval_date):
        try:
            date.fromisoformat(approval_date)
        except ValueError:
            errors["approval_date_invalid"] += 1

    retention_until = authorization.get("retention_until")
    try:
        if not isinstance(retention_until, str) or date.fromisoformat(
            retention_until
        ) <= date.today():
            errors["retention_expired_or_invalid"] += 1
    except ValueError:
        errors["retention_expired_or_invalid"] += 1

    _check_source_manifest(authorization, repo, errors, git_runner=git_runner)
    _check_approval_documents(authorization, control, errors)
    expected_principal = authorization.get("expected_principal")
    if expected_principal is not None and (
        not isinstance(expected_principal, str) or _placeholder(expected_principal)
    ):
        errors["expected_principal_invalid"] += 1
        expected_principal = None

    recorded_hashes = authorization.get("model_root_files")
    if not isinstance(recorded_hashes, dict) or not REQUIRED_MODEL_FILES.issubset(
        recorded_hashes
    ):
        errors["model_hash_manifest_invalid"] += 1
        return
    for relative_name, expected_hash in recorded_hashes.items():
        if not isinstance(relative_name, str) or not isinstance(expected_hash, str):
            errors["model_hash_mismatch"] += 1
            continue
        relative_path = Path(relative_name)
        if (
            relative_path.is_absolute()
            or ".." in relative_path.parts
            or SHA256.fullmatch(expected_hash) is None
        ):
            errors["model_hash_mismatch"] += 1
            continue
        try:
            unresolved_model_path = model_root / relative_path
            model_path = unresolved_model_path.resolve(strict=True)
            if (
                not _is_within(model_path, model_root)
                or not model_path.is_file()
                or unresolved_model_path.is_symlink()
                or _sha256_file(model_path) != expected_hash.casefold()
            ):
                errors["model_hash_mismatch"] += 1
        except (OSError, RuntimeError):
            errors["model_hash_mismatch"] += 1
    return expected_principal


def _check_consent(
    control: Path,
    participant_codes: set[str],
    errors: Counter[str],
) -> None:
    try:
        register = _read_json(control / "consent-register.json")
    except (OSError, UnicodeError, json.JSONDecodeError):
        errors["invalid_consent_register"] += 1
        return
    if not isinstance(register, dict) or not isinstance(
        register.get("participants"), list
    ):
        errors["invalid_consent_register"] += 1
        return

    registered: set[str] = set()
    for entry in register["participants"]:
        if not isinstance(entry, dict) or set(entry) != {
            "code",
            "consent_date",
            "form_version",
            "withdrawn",
        }:
            errors["invalid_consent_register"] += 1
            continue
        code = entry.get("code")
        consent_date = entry.get("consent_date")
        form_version = entry.get("form_version")
        if (
            not isinstance(code, str)
            or PARTICIPANT_CODE.fullmatch(code) is None
            or code in registered
            or _placeholder(form_version)
            or not isinstance(entry.get("withdrawn"), bool)
        ):
            errors["invalid_consent_register"] += 1
            continue
        try:
            if not isinstance(consent_date, str):
                raise ValueError
            date.fromisoformat(consent_date)
        except ValueError:
            errors["invalid_consent_register"] += 1
            continue
        registered.add(code)
        if entry["withdrawn"]:
            errors["withdrawn_consent"] += 1
    _record_error(
        errors,
        "missing_consent_entry",
        len(participant_codes - registered),
    )
    _record_error(
        errors,
        "consent_entry_without_folder",
        len(registered - participant_codes),
    )


def _check_session_manifest(
    control: Path,
    image_names: dict[str, set[str]],
    errors: Counter[str],
) -> None:
    try:
        manifest = _read_json(control / "sessions.json")
    except (OSError, UnicodeError, json.JSONDecodeError):
        errors["invalid_session_manifest"] += 1
        return
    if not isinstance(manifest, dict) or set(manifest) != set(image_names):
        errors["invalid_session_manifest"] += 1
        return
    for code, filenames in image_names.items():
        session_map = manifest.get(code)
        if (
            not isinstance(session_map, dict)
            or set(session_map) != filenames
            or any(_placeholder(label) for label in session_map.values())
        ):
            errors["invalid_session_manifest"] += 1
            continue
        if len(set(session_map.values())) < 2:
            errors["insufficient_sessions_per_participant"] += 1


def evaluate_gate(
    control_folder: Path,
    data_folder: Path,
    output_folder: Path,
    model_root: Path,
    *,
    repo_root: Path = REPO_ROOT,
    acl_check: Callable[[Path], str] | None = None,
    removable_check: Callable[[Path], bool | None] | None = None,
    git_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[dict[str, int], dict[str, int]]:
    errors: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    try:
        repo = repo_root.resolve(strict=True)
        control = control_folder.resolve(strict=True)
        data = data_folder.resolve(strict=True)
        output = output_folder.resolve(strict=False)
        models = model_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return {}, {"invalid_location": 1}

    for name, path in (("control", control), ("data", data)):
        if not path.is_dir() or _is_within(path, repo):
            errors[f"invalid_{name}_location"] += 1
    if _is_within(data, control) or _is_within(control, data):
        errors["control_data_not_separate"] += 1
    if _is_within(control, repo):
        errors["invalid_control_location"] += 1
    if _is_within(data, repo):
        errors["invalid_data_location"] += 1
    if _is_sync_root(data):
        errors["synced_data_location"] += 1
    removable = (
        _drive_is_removable(data) if removable_check is None else removable_check(data)
    )
    if removable is None:
        errors["drive_type_unverified"] += 1
    elif removable:
        errors["removable_data_drive"] += 1

    if (
        not output.is_dir()
        or _is_within(output, repo)
        or _is_within(output, data)
        or _is_within(output, control)
    ):
        errors["invalid_output_location"] += 1
    if (
        not models.is_dir()
        or _is_within(models, repo)
        or _is_within(models, data)
    ):
        errors["invalid_model_root"] += 1

    authorization = _load_authorization(control, errors)
    expected_principal = None
    if authorization is not None:
        expected_principal = _check_authorization(
            authorization,
            repo,
            control,
            models,
            errors,
            git_runner=git_runner,
        )

    participant_codes: set[str] = set()
    image_names: dict[str, set[str]] = {}
    if data.is_dir():
        try:
            data_entries = list(data.iterdir())
        except OSError:
            errors["data_unreadable"] += 1
            data_entries = []
        for entry in data_entries:
            if entry.is_symlink() or not entry.is_dir():
                errors["non_image_file"] += 1
                continue
            code = entry.name
            if PARTICIPANT_CODE.fullmatch(code) is None or code in participant_codes:
                errors["invalid_participant_code"] += 1
                continue
            participant_codes.add(code)
            names: set[str] = set()
            try:
                children = list(entry.iterdir())
            except OSError:
                errors["data_unreadable"] += 1
                children = []
            for child in children:
                if child.is_symlink() or not child.is_file():
                    errors["non_image_file"] += 1
                    continue
                if child.suffix.casefold() not in IMAGE_SUFFIXES:
                    errors["non_image_file"] += 1
                    continue
                names.add(child.name)
            image_names[code] = names
            counts["photos"] += len(names)
    counts["participants"] = len(participant_codes)

    _check_consent(control, participant_codes, errors)
    _check_session_manifest(control, image_names, errors)
    if acl_check is None:
        acl_status, _ = _data_acl_check(data, expected_principal)
    else:
        acl_status = acl_check(data)
    if acl_status.casefold() == "unverified":
        errors["data_acl_unverified"] += 1
    elif acl_status.casefold() not in {"restricted", "pass"}:
        errors["data_acl_not_restricted"] += 1
    return dict(counts), dict(sorted(errors.items()))


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        raise ValueError("invalid_arguments")


def main(argv: list[str] | None = None) -> int:
    parser = _ArgumentParser(add_help=False)
    parser.add_argument("--control-folder", type=Path)
    parser.add_argument("--data-folder", type=Path)
    parser.add_argument("--output-folder", type=Path)
    parser.add_argument("--model-root", type=Path)
    parser.add_argument("--check-acl", type=Path)
    try:
        args = parser.parse_args(argv)
        if args.check_acl is not None:
            status, counts = _data_acl_check(args.check_acl)
            print(
                status
                + "".join(
                    f" {name}={counts.get(name, 0)}"
                    for name in ("entries", "principals", "inherited", "unexpected")
                )
            )
            return {"PASS": 0, "FAIL": 1, "UNVERIFIED": 2}[status]
        if any(
            value is None
            for value in (
                args.control_folder,
                args.data_folder,
                args.output_folder,
                args.model_root,
            )
        ):
            raise ValueError("invalid_arguments")
        counts, errors = evaluate_gate(
            args.control_folder,
            args.data_folder,
            args.output_folder,
            args.model_root,
            repo_root=REPO_ROOT,
        )
    except ValueError:
        counts, errors = {}, {"invalid_arguments": 1}
    print(
        json.dumps(
            {"counts": counts, "errors": errors},
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0 if not errors else 2


if __name__ == "__main__":
    raise SystemExit(main())
