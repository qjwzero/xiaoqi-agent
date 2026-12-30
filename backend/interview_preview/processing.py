"""Limits and temporary storage for asynchronous document processing."""

import logging
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)
SPOOL_ROOT = Path(tempfile.gettempdir()) / "xiaoqi-agent-images"
SPOOL_PREFIX = "parse-"
SPOOL_MAX_AGE = 24 * 60 * 60


@dataclass(frozen=True)
class ProcessingSettings:
    document_timeout: int = 1800
    image_budget: int = 1200
    image_timeout: int = 60
    image_concurrency: int = 3

    @classmethod
    def from_env(cls):
        defaults = cls()
        values = {}
        for name, field, maximum in [
            ("DOCUMENT_TIMEOUT_SECONDS", "document_timeout", 3600),
            ("IMAGE_PROCESS_TIMEOUT_SECONDS", "image_budget", 3600),
            ("IMAGE_SINGLE_TIMEOUT_SECONDS", "image_timeout", 600),
            ("IMAGE_PROCESS_CONCURRENCY", "image_concurrency", 10),
        ]:
            try:
                value = int(os.getenv(name) or getattr(defaults, field))
                if not 1 <= value <= maximum:
                    raise ValueError
            except ValueError:
                raise ValueError(f"{name} 须为 1 到 {maximum} 之间的整数。") from None
            values[field] = value
        return cls(**values)


def clean_image_spool():
    SPOOL_ROOT.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - SPOOL_MAX_AGE
    for path in SPOOL_ROOT.glob(f"{SPOOL_PREFIX}*"):
        try:
            if not path.is_symlink() and path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path)
        except OSError as exc:
            logger.warning("Image spool cleanup deferred (%s).", type(exc).__name__)
