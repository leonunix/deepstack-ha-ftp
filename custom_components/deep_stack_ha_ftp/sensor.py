"""Poll an FTP directory and send camera images to DeepStack."""

from collections import Counter
from contextlib import suppress
from datetime import datetime, timedelta
from ftplib import FTP, all_errors as FTP_ERRORS
from hashlib import sha256
import logging
from pathlib import Path, PurePosixPath
import re
from time import time_ns
from uuid import uuid4

from homeassistant.components.sensor import PLATFORM_SCHEMA
from homeassistant.const import CONF_NAME
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity import Entity
from PIL import Image, ImageDraw
import requests
import voluptuous as vol

_LOGGER = logging.getLogger(__name__)

CONF_DEEPSTACK_URL = "deepstack_url"
CONF_FTP_SERVER_ADDR = "ftp_server_addr"
CONF_FTP_USER = "ftp_user"
CONF_FTP_PASSWD = "ftp_passwd"
CONF_FTP_PATH = "ftp_path"
CONF_SAVE_FILE_FOLDER = "save_file_folder"

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_NAME): cv.string,
        vol.Required(CONF_DEEPSTACK_URL): cv.string,
        vol.Required(CONF_FTP_SERVER_ADDR): cv.string,
        vol.Required(CONF_FTP_USER): cv.string,
        vol.Required(CONF_FTP_PASSWD): cv.string,
        vol.Required(CONF_FTP_PATH): cv.string,
        vol.Required(CONF_SAVE_FILE_FOLDER): cv.string,
    }
)

OBJECT_DETECTED = ("person", "cat")
JPEG_SUFFIXES = {".jpg", ".jpeg"}
SAVED_IMAGE = re.compile(r"deepstack_(\d{14})(?:_[0-9a-f]{32})?\.jpg")
NETWORK_TIMEOUT = 10


class DeepStackImageDecodeError(ValueError):
    """Indicate that DeepStack could not decode a queued image."""


def setup_platform(hass, config, add_entities, discovery_info=None):
    """Set up the sensor from YAML."""
    cache_directory = Path(hass.config.path("ftp", "deepstack"))
    sensor_key = sha256(config[CONF_NAME].encode()).hexdigest()
    queue_directory = cache_directory / sensor_key
    queue_directory.mkdir(parents=True, exist_ok=True)
    save_directory = Path(hass.config.path(config[CONF_SAVE_FILE_FOLDER]))
    save_directory.mkdir(parents=True, exist_ok=True)

    # Older versions used one shared queue and did not record the source sensor.
    for image in sorted(cache_directory.glob("*.jpg")):
        if image.is_file():
            with suppress(FileNotFoundError):
                image.rename(queue_directory / f"{time_ns()}_{uuid4().hex}.jpg")

    add_entities([DeepstackSensor(config, queue_directory, save_directory)])


class DeepstackSensor(Entity):
    """Report whether the latest poll found a person or cat."""

    def __init__(self, config, queue_directory, save_directory):
        self._attr_name = self._attr_unique_id = config[CONF_NAME]
        self._attr_state = False
        self._attr_extra_state_attributes = {"person": 0, "cat": 0, "image": ""}
        self._detection_url = (
            config[CONF_DEEPSTACK_URL].rstrip("/") + "/v1/vision/detection"
        )
        self._ftp_server_addr = config[CONF_FTP_SERVER_ADDR]
        self._ftp_user = config[CONF_FTP_USER]
        self._ftp_passwd = config[CONF_FTP_PASSWD]
        self._ftp_path = config[CONF_FTP_PATH]
        self._queue_directory = queue_directory
        self._save_directory = save_directory
        self._configured_save_directory = Path(config[CONF_SAVE_FILE_FOLDER])

    def update(self):
        """Download snapshots, process queued images, and publish the poll results."""
        poll_ok = True
        try:
            self._download_images()
        except FTP_ERRORS as err:
            _LOGGER.warning("Unable to fetch images from FTP: %s", err)
            poll_ok = False

        counts = Counter()
        latest_image = ""
        for image in sorted(self._queue_directory.glob("*.jpg")):
            try:
                predictions = self._detect(image)
                matches = Counter(
                    item["label"]
                    for item in predictions
                    if item["label"] in OBJECT_DETECTED
                )
                if matches:
                    saved_image = self._save_image(image, predictions)
                image.unlink(missing_ok=True)
            except DeepStackImageDecodeError as err:
                try:
                    image.unlink(missing_ok=True)
                except OSError as delete_err:
                    poll_ok = False
                    _LOGGER.warning(
                        "Unable to delete corrupt queued image %s: %s",
                        image.name,
                        delete_err,
                    )
                else:
                    _LOGGER.info("Deleted corrupt queued image %s: %s", image.name, err)
                continue
            except (OSError, ValueError, KeyError, TypeError) as err:
                _LOGGER.warning("Unable to process queued image %s: %s", image.name, err)
                poll_ok = False
                continue
            if matches:
                counts.update(matches)
                latest_image = str(self._configured_save_directory / saved_image)

        self._attr_state = bool(counts)
        self._attr_available = poll_ok or self._attr_state
        self._attr_extra_state_attributes = {
            "person": counts["person"],
            "cat": counts["cat"],
            "image": latest_image,
        }
        self._delete_old_images()

    def _download_images(self):
        with FTP(timeout=NETWORK_TIMEOUT) as ftp:
            ftp.connect(self._ftp_server_addr)
            ftp.login(self._ftp_user, self._ftp_passwd)
            ftp.cwd(self._ftp_path)

            for remote_name in ftp.nlst():
                if PurePosixPath(remote_name).suffix.lower() not in JPEG_SUFFIXES:
                    continue
                self._queue_image(ftp, remote_name)

    def _queue_image(self, ftp, remote_name):
        image = self._queue_directory / f"{time_ns()}_{uuid4().hex}.jpg"
        partial = image.with_suffix(".part")
        try:
            with partial.open("wb") as output:
                ftp.retrbinary(f"RETR {remote_name}", output.write)
            partial.replace(image)
        finally:
            partial.unlink(missing_ok=True)

        # Once the download is queued, a DeepStack outage cannot lose the snapshot.
        ftp.delete(remote_name)

    def _detect(self, image):
        with image.open("rb") as snapshot:
            response = requests.post(
                self._detection_url,
                files={"image": (image.name, snapshot, "image/jpeg")},
                data={"min_confidence": "0.4"},
                timeout=NETWORK_TIMEOUT,
            )
        response.raise_for_status()
        result = response.json()
        if (
            not isinstance(result, dict)
            or result.get("success") is not True
            or not isinstance(result.get("predictions"), list)
        ):
            error = result.get("error") if isinstance(result, dict) else None
            if isinstance(error, str) and error:
                if (
                    result.get("success") is False
                    and error.strip().strip('"') == "Premature end of buffer"
                ):
                    raise DeepStackImageDecodeError("Premature end of buffer")
                raise ValueError(
                    f"DeepStack did not return successful detection results: {error[:200]!r}"
                )
            raise ValueError("DeepStack did not return successful detection results")
        return result["predictions"]

    def _save_image(self, image, predictions):
        self._save_directory.mkdir(parents=True, exist_ok=True)
        name = f"deepstack_{datetime.now():%Y%m%d%H%M%S}_{uuid4().hex}.jpg"
        output = self._save_directory / name
        partial = output.with_suffix(".part")
        try:
            with Image.open(image) as source, source.convert("RGB") as annotated:
                draw = ImageDraw.Draw(annotated)
                for item in predictions:
                    x0, y0, x1, y1 = (
                        int(item[key]) for key in ("x_min", "y_min", "x_max", "y_max")
                    )
                    confidence = float(item["confidence"])
                    label = f"{item['label']} ({confidence:.2%})"
                    draw.rectangle((x0, y0, x1, y1), outline="orange", width=2)
                    draw.text((x0, max(0, y0 - 12)), label, fill="orange")
                annotated.save(partial, format="JPEG")
            partial.replace(output)
        finally:
            partial.unlink(missing_ok=True)
        return name

    def _delete_old_images(self):
        cutoff = datetime.now() - timedelta(days=7)
        for image in self._save_directory.glob("deepstack_*.jpg"):
            match = SAVED_IMAGE.fullmatch(image.name)
            if match is None or not image.is_file():
                continue
            try:
                if datetime.strptime(match[1], "%Y%m%d%H%M%S") < cutoff:
                    image.unlink(missing_ok=True)
            except ValueError:
                continue
            except OSError as err:
                _LOGGER.warning("Unable to delete old image %s: %s", image, err)
