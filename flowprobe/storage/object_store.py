"""Object store client — uploads run artifacts to MinIO (local) or S3 (prod).

All storage configuration comes from environment variables (.env):

    STORAGE_BACKEND=minio|s3|disabled
    STORAGE_BUCKET=flowprobe-evidence
    STORAGE_ENDPOINT_URL=http://localhost:9000   # MinIO only; omit for S3

    MinIO credentials:  MINIO_ACCESS_KEY / MINIO_SECRET_KEY
    S3 credentials:     AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY

Public API
----------
upload_run_downloads(run_id) -> dict[str, str]
    Uploads every file in evidence/{run_id}/downloads/ and returns a dict
    mapping filename → presigned URL ready to embed in the report.
upload_run_evidence(run_id) -> dict[str, str]
    Uploads each step's screenshots + evidence.json and returns "{step_id}/{file}" → presigned URL.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from flowprobe.config import settings
from flowprobe.logger import get_logger

log = get_logger("object_store")


def _make_client() -> Any:
    """Return a boto3 S3 client. endpoint_url drives the target — blank = real AWS S3."""
    import boto3  # type: ignore
    from botocore.config import Config  # type: ignore

    return boto3.client(
        "s3",
        endpoint_url=settings.storage_endpoint_url or None,
        aws_access_key_id=settings.aws_access_key_id or None,
        aws_secret_access_key=settings.aws_secret_access_key or None,
        region_name=settings.aws_region or None,
        config=Config(signature_version="s3v4"),
    )


def _ensure_bucket(client: Any, bucket: str) -> None:
    try:
        client.head_bucket(Bucket=bucket)
    except Exception:
        try:
            client.create_bucket(Bucket=bucket)
            log.info("object_store: created bucket '%s'", bucket)
        except Exception as exc:
            raise RuntimeError(f"object_store: cannot access or create bucket '{bucket}': {exc}") from exc


def upload_run_downloads(run_id: str) -> dict[str, str]:
    """Upload all files in evidence/{run_id}/downloads/ to object storage.

    Returns a dict mapping filename → presigned URL:
        {"ExportedRequisitions.xlsx": "https://..."}

    Returns {} if STORAGE_BUCKET is not set or the downloads directory is empty.
    """
    if not settings.storage_bucket:
        log.info("object_store: STORAGE_BUCKET not set — skipping upload for run %s", run_id)
        return {}

    evidence_dir = Path(settings.evidence_output_dir)
    downloads_dir = evidence_dir / run_id / "downloads"

    if not downloads_dir.exists():
        log.info("object_store: no downloads dir for run %s — skipping upload", run_id)
        return {}

    files = [f for f in downloads_dir.iterdir() if f.is_file()]
    if not files:
        log.info("object_store: downloads dir empty for run %s — skipping upload", run_id)
        return {}

    client = _make_client()
    if client is None:
        return {}

    bucket = settings.storage_bucket
    expiry = settings.storage_presign_expiry_seconds

    _ensure_bucket(client, bucket)

    url_map: dict[str, str] = {}
    for file_path in files:
        s3_key = f"{run_id}/downloads/{file_path.name}"
        try:
            client.upload_file(str(file_path), bucket, s3_key)
            url = client.generate_presigned_url(
                "get_object",
                Params={"Bucket": bucket, "Key": s3_key},
                ExpiresIn=expiry,
            )
            url_map[file_path.name] = url
            log.info("object_store: uploaded %s → s3://%s/%s", file_path.name, bucket, s3_key)
        except Exception as exc:
            log.warning("object_store: upload failed for %s: %s", file_path.name, exc)

    return url_map


def upload_run_evidence(run_id: str) -> dict[str, str]:
    """Upload screenshots and per-step evidence.json for a run to object storage.

    Walks evidence/{run_id}/{step_id}/ (the downloads/ folder is handled by
    upload_run_downloads) and returns a dict mapping "{step_id}/{filename}" → presigned URL:
        {"eb29656b/eb29656b_Login page state.png": "https://..."}

    Returns {} if STORAGE_BUCKET is not set or the run has no evidence files.
    """
    if not settings.storage_bucket:
        log.info("object_store: STORAGE_BUCKET not set — skipping evidence upload for run %s", run_id)
        return {}

    run_dir = Path(settings.evidence_output_dir) / run_id
    if not run_dir.exists():
        return {}

    files = [
        f for step_dir in run_dir.iterdir()
        if step_dir.is_dir() and step_dir.name != "downloads"
        for f in step_dir.iterdir()
        if f.is_file() and (f.suffix.lower() == ".png" or f.name == "evidence.json")
    ]
    if not files:
        return {}

    client = _make_client()
    if client is None:
        return {}

    bucket = settings.storage_bucket
    expiry = settings.storage_presign_expiry_seconds
    _ensure_bucket(client, bucket)

    url_map: dict[str, str] = {}
    for file_path in files:
        rel = f"{file_path.parent.name}/{file_path.name}"
        s3_key = f"{run_id}/evidence/{rel}"
        content_type = "image/png" if file_path.suffix.lower() == ".png" else "application/json"
        try:
            client.upload_file(str(file_path), bucket, s3_key, ExtraArgs={"ContentType": content_type})
            url_map[rel] = client.generate_presigned_url(
                "get_object",
                Params={"Bucket": bucket, "Key": s3_key},
                ExpiresIn=expiry,
            )
        except Exception as exc:
            log.warning("object_store: evidence upload failed for %s: %s", rel, exc)

    log.info("object_store: uploaded %d/%d evidence files for run %s", len(url_map), len(files), run_id)
    return url_map
