from __future__ import annotations

from typing import Any, Dict

from celery import current_app
from celery.utils.log import get_task_logger
from core.settings import settings
from meilisearch import Client as MeiliClient
from minio import Minio
from minio.error import S3Error


logger = get_task_logger(__name__)


def _get_minio_client() -> Minio:
    if not settings.MINIO_ENDPOINT or not settings.MINIO_ACCESS_KEY or not settings.MINIO_SECRET_KEY:
        raise RuntimeError("MinIO settings are not configured")
    return Minio(
        endpoint=settings.MINIO_ENDPOINT,
        access_key=settings.MINIO_ACCESS_KEY,
        secret_key=settings.MINIO_SECRET_KEY,
        secure=settings.MINIO_SECURE,
    )


def _get_meili_client() -> MeiliClient:
    if not settings.MEILI_URL:
        raise RuntimeError("MEILI_URL is not configured")
    return MeiliClient(settings.MEILI_URL, settings.MEILI_API_KEY)


@current_app.task(bind=True, max_retries=3)
def process_file(self, file_id: str) -> Dict[str, Any]:
    """Fetch a text file from MinIO and index its content into Meilisearch.

    Assumes the object name in MinIO equals the provided file_id and that the
    file is textual (UTF-8). If decoding fails, undecodable bytes are replaced.
    """

    logger.info("Starting file indexing task", extra={"file_id": file_id})

    try:
        # MinIO: fetch object
        minio_client = _get_minio_client()
        bucket_name = settings.MINIO_BUCKET

        if not minio_client.bucket_exists(bucket_name):
            raise RuntimeError(f"MinIO bucket not found: {bucket_name}")

        try:
            response = minio_client.get_object(bucket_name, file_id)
            try:
                data_bytes = response.read()
            finally:
                response.close()
                response.release_conn()
        except S3Error as s3_err:
            logger.error("Failed to fetch object from MinIO", extra={"file_id": file_id, "error": str(s3_err)})
            raise

        text_content = data_bytes.decode("utf-8", errors="replace")

        # Meilisearch: index document
        meili_client = _get_meili_client()
        index_name = settings.MEILI_INDEX

        try:
            index = meili_client.get_index(index_name)
        except Exception:
            meili_client.create_index(index_name, {"primaryKey": "id"})
            index = meili_client.index(index_name)

        document = {
            "id": file_id,
            "content": text_content,
        }

        task_info = index.add_documents([document])

        logger.info("Indexed document into Meilisearch", extra={"file_id": file_id, "task": task_info})
        return {"status": "ok", "meili_task": task_info}

    except Exception as exc:  # noqa: BLE001
        logger.error("File indexing task failed", extra={"file_id": file_id, "error": str(exc)})
        raise self.retry(exc=exc, countdown=60 * (2**self.request.retries))

