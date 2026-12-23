from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from precut.online import _extension_for, _strip_html, search_online
from precut.util import PreCutError


class OnlineProviderTests(unittest.TestCase):
    def test_strip_html_and_extension(self) -> None:
        self.assertEqual(_strip_html("<p>hello <b>world</b></p>"), "hello world")
        self.assertEqual(_extension_for({"url": "https://x.test/clip.webm?x=1", "mime": "video/mp4"}), ".webm")
        self.assertEqual(_extension_for({"url": "https://x.test/download", "mime": "video/mp4"}), ".mp4")

    def test_archive_search_maps_metadata_and_license(self) -> None:
        def fake_json(url: str, **kwargs):
            if "advancedsearch" in url:
                return {"response": {"docs": [{"identifier": "demo-ocean", "title": "Ocean Demo", "description": "<p>Waves <b>rolling</b></p>", "creator": "Museum", "licenseurl": "https://creativecommons.org/publicdomain/mark/1.0/"}]}}
            if "metadata/demo-ocean" in url:
                return {
                    "metadata": {"title": "Ocean Demo", "description": "Waves"},
                    "files": [
                        {"name": "small.webm", "format": "WebM", "size": "2500000", "length": "12.5"},
                        {"name": "huge.mp4", "format": "h.264", "size": "900000000", "length": "120"},
                    ],
                }
            raise AssertionError(url)

        with patch("precut.online._http_json", side_effect=fake_json):
            results = search_online("ocean waves", provider="archive", limit=2)
        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["provider"], "archive")
        self.assertEqual(item["identifier"], "demo-ocean")
        self.assertEqual(item["title"], "Ocean Demo")
        self.assertIn("Waves rolling", item["description"])
        self.assertTrue(item["url"].endswith("/demo-ocean/small.webm"))
        self.assertEqual(item["page_url"], "https://archive.org/details/demo-ocean")
        self.assertIn("creativecommons", item["license"]["url"])
        self.assertEqual(item["query"], "ocean waves")
        self.assertTrue(item["tags"])

    def test_wikimedia_search_filters_out_non_video_files(self) -> None:
        fake = {
            "query": {
                "pages": [
                    {
                        "pageid": 1,
                        "title": "File:Ocean.webm",
                        "imageinfo": [
                            {
                                "url": "https://upload.wikimedia.org/ocean.webm",
                                "mime": "video/webm",
                                "size": 1234,
                                "width": 640,
                                "height": 360,
                                "duration": 12.5,
                                "extmetadata": {
                                    "LicenseShortName": {"value": "CC BY 4.0"},
                                    "Artist": {"value": "<a>Author</a>"},
                                    "ImageDescription": {"value": "<p>Ocean waves</p>"},
                                },
                            }
                        ],
                    },
                    {"pageid": 2, "title": "File:Photo.jpg", "imageinfo": [{"url": "https://img", "mime": "image/jpeg"}]},
                ]
            }
        }
        with patch("precut.online._http_json", return_value=fake):
            results = search_online("ocean", provider="wikimedia", limit=3)
        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["title"], "Ocean.webm")
        self.assertEqual(item["author"], "Author")
        self.assertEqual(item["duration"], 12.5)
        self.assertIn("CC BY 4.0", item["license"]["name"])
        self.assertIn("commons.wikimedia.org/wiki/File", item["page_url"])

    def test_pexels_requires_key_and_maps_mp4_files(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PEXELS_API_KEY", None)
            with self.assertRaises(PreCutError):
                search_online("coffee", provider="pexels", limit=2)
        fake = {
            "videos": [
                {
                    "id": 77,
                    "url": "https://www.pexels.com/video/coffee-77/",
                    "image": "https://img.test/77.jpg",
                    "duration": 8,
                    "width": 1920,
                    "height": 1080,
                    "alt": "coffee cup steam",
                    "user": {"name": "Maker"},
                    "video_files": [
                        {"file_type": "video/mp4", "quality": "hd", "width": 1280, "height": 720, "link": "https://videos.test/77.mp4"},
                        {"file_type": "video/mp4", "quality": "sd", "width": 640, "height": 360, "link": "https://videos.test/77-sd.mp4"},
                    ],
                }
            ]
        }
        with patch.dict(os.environ, {"PEXELS_API_KEY": "dummy"}), patch("precut.online._http_json", return_value=fake):
            results = search_online("coffee", provider="pexels", limit=2)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider"], "pexels")
        self.assertEqual(results[0]["url"], "https://videos.test/77.mp4")
        self.assertEqual(results[0]["license"]["type"], "pexels")
        self.assertIn("coffee", results[0]["description"])

    def test_empty_query_and_unknown_provider_rejected(self) -> None:
        with self.assertRaises(PreCutError):
            search_online("   ", provider="archive")
        with self.assertRaises(PreCutError):
            search_online("ocean", provider="unknown")


if __name__ == "__main__":
    unittest.main()

