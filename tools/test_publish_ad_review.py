import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import publish_ad_review as module

class PublishScreeningRoomTests(unittest.TestCase):
    def test_catalog_has_one_hundred_unique_existing_assets(self):
        entries=json.loads((module.PAGE/'catalog.json').read_text())
        self.assertEqual(len(entries),100)
        self.assertEqual(len({x['id'] for x in entries}),100)
        for e in entries:
            self.assertTrue((module.MEDIA / (e['id']+'.mp4')).is_file())
            self.assertTrue((module.PAGE / e['thumb']).is_file())
    def test_publish_copies_player_and_videos(self):
        with tempfile.TemporaryDirectory() as d:
            module.publish(Path(d))
            site=Path(d)/'ad-review'
            self.assertTrue((site/'index.html').is_file())
            self.assertEqual(len(list((site/'videos').glob('*.mp4'))),100)
            self.assertEqual(len(json.loads((site/'catalog.json').read_text())),100)
    def test_missing_asset_fails_before_copy(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(module,'MEDIA',Path(d)/'missing'):
                with self.assertRaises(ValueError): module.publish(Path(d)/'out')

if __name__=='__main__':unittest.main()
