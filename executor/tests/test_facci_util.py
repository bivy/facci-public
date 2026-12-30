"""facci_util.site_setting: a site value, or the caller's default when the file, the key or the type is missing."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

RUNNER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNNER))
import facci_util  # noqa: E402


class SiteSettingTest(unittest.TestCase):
    def site(self, content) -> Path:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "site.json"
        if content is not None:
            path.write_text(json.dumps(content))
        self.enterContext(patch.object(facci_util, "SITE_FILE", path))
        return path

    def test_a_value_of_the_defaults_type_is_returned(self):
        self.site({"env_files": ["~/a.env"]})
        self.assertEqual(facci_util.site_setting("env_files", []), ["~/a.env"])

    def test_a_value_of_the_wrong_type_gives_the_default(self):
        self.site({"env_files": "~/a.env"})
        self.assertEqual(facci_util.site_setting("env_files", []), [])

    def test_a_missing_key_or_file_gives_the_default(self):
        self.site({})
        self.assertEqual(facci_util.site_setting("env_files", []), [])
        self.site(None)
        self.assertEqual(facci_util.site_setting("android_claims_tool", "emu_claim.sh"), "emu_claim.sh")


if __name__ == "__main__":
    unittest.main()
