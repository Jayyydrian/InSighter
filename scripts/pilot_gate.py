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
from typing import Callable
from ctypes import wintypes

REPO_ROOT = Path(__file__).resolve().parents[1]
IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png"})
PARTICIPANT_CODE = re.compile(r"P-[A-F0-9]{8}", re.ASCII)
SHA256 = re.compile(r"[a-fA-F0-9]{64}", re.ASCII)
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
    output: str,
    current_name: str,
    current_sid: str,
    principal_sid_lookup: Callable[[str], str | None] | None = None,
    path_prefix: str | None = None,
) -> tuple[bool, bool]:
    principals: list[tuple[str, tuple[str, ...]]] = []
    for line in output.splitlines():
        normalized_line = line.strip()
        if path_prefix and normalized_line.casefold().startswith(
            path_prefix.casefold()
        ):
            normalized_line = normalized_line[len(path_prefix) :].lstrip(" :")
        principal, separator, permissions = normalized_line.rpartition(":")
        if not separator:
            continue
        permission_tokens = tuple(re.findall(r"\(([^()]*)\)", permissions))
        if permission_tokens:
            principals.append(
                (principal.strip().strip('"').lstrip("*"), permission_tokens)
            )
    if not principals:
        return False, False

    for principal, _ in principals:
        normalized = principal.casefold()
        if normalized == current_name.casefold() or normalized == current_sid.casefold():
            continue
        resolved_sid = (
            principal_sid_lookup(principal)
            if principal_sid_lookup is not None
            else None
        )
        if resolved_sid is None:
            return False, False
        if resolved_sid.casefold() != current_sid.casefold():
            return False, True

    has_read_grant = any(
        "DENY" not in tokens
        and any(right in tokens for right in ("F", "M", "RX", "R"))
        for _, tokens in principals
    )
    return has_read_grant, True


def _account_sid(account_name: str) -> str | None:
    if os.name != "nt":
        return None
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        lookup = advapi32.LookupAccountNameW
        lookup.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPVOID,
            wintypes.LPDWORD,
            wintypes.LPWSTR,
            wintypes.LPDWORD,
            wintypes.LPDWORD,
        ]
        lookup.restype = wintypes.BOOL
        sid_size = wintypes.DWORD(0)
        domain_size = wintypes.DWORD(0)
        use = wintypes.DWORD(0)
        lookup(
            None,
            account_name,
            None,
            ctypes.byref(sid_size),
            None,
            ctypes.byref(domain_size),
            ctypes.byref(use),
        )
        if ctypes.get_last_error() != 122 or sid_size.value == 0:
            return None
        sid_buffer = ctypes.create_string_buffer(sid_size.value)
        domain_buffer = ctypes.create_unicode_buffer(max(domain_size.value, 1))
        if not lookup(
            None,
            account_name,
            sid_buffer,
            ctypes.byref(sid_size),
            domain_buffer,
            ctypes.byref(domain_size),
            ctypes.byref(use),
        ):
            return None
        convert_sid = advapi32.ConvertSidToStringSidW
        convert_sid.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
        convert_sid.restype = wintypes.BOOL
        sid_string = wintypes.LPWSTR()
        if not convert_sid(sid_buffer, ctypes.byref(sid_string)):
            return None
        try:
            return sid_string.value
        finally:
            kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
            kernel32.LocalFree.restype = wintypes.HLOCAL
            kernel32.LocalFree(sid_string)
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def _data_acl_status(path: Path) -> str:
    if os.name != "nt":
        return "unverified"
    try:
        identity = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if identity.returncode != 0:
            return "unverified"
        parsed_identity = _parse_whoami(identity.stdout)
        if parsed_identity is None:
            return "unverified"
        acl = subprocess.run(
            ["icacls", str(path), "/C"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if (
            acl.returncode != 0
            or "access is denied" in (acl.stdout + acl.stderr).casefold()
        ):
            return "unverified"
        allowed, parsed = _parse_icacls(
            acl.stdout,
            parsed_identity[0],
            parsed_identity[1],
            principal_sid_lookup=_account_sid,
            path_prefix=str(path),
        )
        if not parsed:
            return "unverified"
        return "restricted" if allowed else "not_restricted"
    except (OSError, subprocess.SubprocessError):
        return "unverified"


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
    evaluator_path: Path,
    model_root: Path,
    errors: Counter[str],
) -> None:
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

    approved_evaluator = authorization.get("approved_evaluator_sha256")
    try:
        actual_evaluator = _sha256_file(evaluator_path)
    except OSError:
        actual_evaluator = None
    if (
        not isinstance(approved_evaluator, str)
        or SHA256.fullmatch(approved_evaluator) is None
        or actual_evaluator is None
        or approved_evaluator.casefold() != actual_evaluator
    ):
        errors["evaluator_hash_mismatch"] += 1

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
    if authorization is not None:
        _check_authorization(
            authorization,
            repo / "scripts" / "face_eval.py",
            models,
            errors,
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
    acl_status = _data_acl_status(data) if acl_check is None else acl_check(data)
    if acl_status == "unverified":
        errors["data_acl_unverified"] += 1
    elif acl_status != "restricted":
        errors["data_acl_not_restricted"] += 1
    return dict(counts), dict(sorted(errors.items()))


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        raise ValueError("invalid_arguments")


def main(argv: list[str] | None = None) -> int:
    parser = _ArgumentParser(add_help=False)
    parser.add_argument("--control-folder", required=True, type=Path)
    parser.add_argument("--data-folder", required=True, type=Path)
    parser.add_argument("--output-folder", required=True, type=Path)
    parser.add_argument("--model-root", required=True, type=Path)
    try:
        args = parser.parse_args(argv)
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
