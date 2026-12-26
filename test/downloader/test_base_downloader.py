from unittest.mock import MagicMock, patch

import pytest
import requests.exceptions

from downloader.base import BaseDownloader
from downloader.eonet import EONETDownloader
from downloader.gdacs import GDACSDownloader
from downloader.openmeteo_flood import OpenMeteoFloodDownloader
from downloader.usgs_earthquake import USGSEarthquakeDownloader
from downloader.usgs_nwis import USGSNWISDownloader
from model import ReverseGeocodeConfig
from test.downloader.conftest import MockLogger


def test_cannot_instantiate_base_directly():
    with pytest.raises(TypeError):
        # noinspection PyAbstractClass
        BaseDownloader(logger=MockLogger())


def test_create_session_has_retry():
    session = BaseDownloader._create_session()

    assert "https://" in session.adapters
    assert "http://" in session.adapters


def test_create_session_identifies_the_client():
    """The session sends a descriptive User-Agent instead of the default python-requests one."""
    session = BaseDownloader._create_session()

    assert session.headers["User-Agent"] == "GEO_Download/1.0"


def test_downloader_takes_reverse_geocode_settings_from_config():
    """The configured reverse-geocode settings decide the downloader's lookup file."""
    config = ReverseGeocodeConfig(file="data/custom_lookup.csv", request_delay_seconds=3.0)

    downloader = USGSEarthquakeDownloader(logger=MockLogger(), reverse_geocode_config=config)

    assert downloader.reverse_geocode_config is config
    assert downloader.reverse_geocode_file == "data/custom_lookup.csv"


def test_explicit_reverse_geocode_file_overrides_config():
    """A per-source reverse_geocode_file param still wins over the shared config file."""
    config = ReverseGeocodeConfig(file="data/custom_lookup.csv")

    downloader = USGSEarthquakeDownloader(
        logger=MockLogger(), reverse_geocode_config=config, reverse_geocode_file="data/source_lookup.csv"
    )

    assert downloader.reverse_geocode_config is config
    assert downloader.reverse_geocode_file == "data/source_lookup.csv"


def test_close_releases_the_http_session():
    """close() closes the requests session so a long-lived caller leaks no sockets."""
    downloader = USGSEarthquakeDownloader(logger=MockLogger())
    downloader.session = MagicMock()

    downloader.close()

    downloader.session.close.assert_called_once_with()


def test_context_manager_closes_the_http_session():
    """Leaving a with block closes the session even when the body raises."""
    downloader = USGSEarthquakeDownloader(logger=MockLogger())
    downloader.session = MagicMock()

    with pytest.raises(RuntimeError, match="boom"), downloader:
        raise RuntimeError("boom")

    downloader.session.close.assert_called_once_with()


def test_get_json_success():
    logger = MockLogger()
    downloader = USGSEarthquakeDownloader(logger=logger)

    mock_response = MagicMock()
    mock_response.json.return_value = {"key": "value"}
    mock_response.raise_for_status = MagicMock()

    with patch.object(downloader.session, "get", return_value=mock_response):
        result = downloader._get_json("https://example.com/api")

    assert result == {"key": "value"}


def test_get_json_error():
    logger = MockLogger()
    downloader = USGSEarthquakeDownloader(logger=logger)

    with patch.object(downloader.session, "get", side_effect=requests.exceptions.ConnectionError("Connection error")):
        result = downloader._get_json("https://example.com/api")

    assert result is None
    assert any("Failed to fetch" in msg for _, msg in logger.messages)


def test_logger_name():
    logger = MockLogger()
    eq_downloader = USGSEarthquakeDownloader(logger=logger)
    gdacs_downloader = GDACSDownloader(logger=logger)
    eonet_downloader = EONETDownloader(logger=logger)
    flood_downloader = OpenMeteoFloodDownloader(logger=logger)
    nwis_downloader = USGSNWISDownloader(logger=logger)

    assert eq_downloader.logger is logger
    assert gdacs_downloader.logger is logger
    assert eonet_downloader.logger is logger
    assert flood_downloader.logger is logger
    assert nwis_downloader.logger is logger
