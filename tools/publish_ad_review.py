#!/usr/bin/env python3
"""Publish the self-contained review page and its locally generated MP4s."""
from __future__ import annotations
import argparse
import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / 'public' / 'ad-review'
MEDIA = ROOT / 'artifacts' / 'drive-ad-drafts'

def publish(out: Path):
    entries = json.loads((PAGE / 'catalog.json').read_text(encoding='utf-8'))
    if len(entries) != 100 or len({x['id'] for x in entries}) != 100:
        raise ValueError('Expected 100 unique video entries')
    for entry in entries:
        if not re.fullmatch(r'ad-\d{3}', entry['id']):
            raise ValueError(f"Invalid video id: {entry['id']}")
        if entry['video'] != f"videos/{entry['id']}.mp4" or not (MEDIA / f"{entry['id']}.mp4").is_file():
            raise ValueError(f"Missing or unsafe video: {entry['id']}")
        if not re.fullmatch(r'thumbs/[a-z0-9_]+\.jpg', entry['thumb']) or not (PAGE / entry['thumb']).is_file():
            raise ValueError(f"Missing thumbnail: {entry['id']}")
    target = out / 'ad-review'
    target.mkdir(parents=True, exist_ok=True)
    for name in ('index.html','style.css','app.js','catalog.json'):
        shutil.copy2(PAGE / name, target / name)
    shutil.copytree(PAGE / 'thumbs', target / 'thumbs', dirs_exist_ok=True)
    (target / 'videos').mkdir(exist_ok=True)
    for entry in entries:
        shutil.copy2(MEDIA / f"{entry['id']}.mp4", target / entry['video'])
    print(f'Published {len(entries)} draft videos to {target}')

if __name__ == '__main__':
    ap = argparse.ArgumentParser(); ap.add_argument('--out', type=Path, required=True)
    publish(ap.parse_args().out)
