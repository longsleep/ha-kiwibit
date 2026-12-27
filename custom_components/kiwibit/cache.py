"""Video files made on demand: playable copies of cloud recordings, small copies for sharing.

They are in Home Assistant's cache directory, which backups leave out, and stay a day at most. The copies of a
recording go together with it when the archive deletes it.
"""

from __future__ import annotations

from collections.abc import Iterable
import logging
from pathlib import Path
import re
import shutil
import time

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Directory -> how many files are kept.
CLIPS = "clips"
SHARE = "share"
KEEP = {CLIPS: 30, SHARE: 10}
MAX_AGE_S = 24 * 3600
# The ids come from the cloud. The views make copies for these only, and only these may become a path here.
_SAFE = re.compile(r"[A-Za-z0-9_-]{1,80}")


def cache_file(hass: HomeAssistant, kind: str, trace_id: str) -> Path:
    return Path(hass.config.cache_path(DOMAIN, kind, f"{trace_id}.mp4"))


# The functions below access files: call them in the executor.
def make_dir(target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)


def prune(hass: HomeAssistant) -> None:
    """Delete what is too old or too much, and what a crash left behind."""
    limit = time.time() - MAX_AGE_S
    for kind, keep in KEEP.items():
        found = []
        for path in Path(hass.config.cache_path(DOMAIN, kind)).glob("*.mp4"):
            try:
                changed = path.stat().st_mtime
            except FileNotFoundError:
                continue
            if changed < limit:
                path.unlink(missing_ok=True)
            elif not path.name.endswith(".part.mp4"):
                found.append((changed, path))
        for _, path in sorted(found, reverse=True)[keep:]:
            path.unlink(missing_ok=True)


def forget(hass: HomeAssistant, trace_ids: Iterable[str]) -> None:
    """Delete the copies of these recordings."""
    for trace_id in filter(_SAFE.fullmatch, trace_ids):
        for kind in KEEP:
            try:
                cache_file(hass, kind, trace_id).unlink(missing_ok=True)
            except OSError as err:  # goes by its age later
                _LOGGER.debug("Copy of %s not deleted: %s", trace_id, err)


def clear(hass: HomeAssistant) -> None:
    shutil.rmtree(hass.config.cache_path(DOMAIN), ignore_errors=True)
