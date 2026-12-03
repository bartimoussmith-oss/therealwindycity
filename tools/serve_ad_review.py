#!/usr/bin/env python3
"""Local preview server with byte-range support for browser video seeking."""
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import argparse
import os
import re
import shutil

class RangeHandler(SimpleHTTPRequestHandler):
    def send_head(self):
        header = self.headers.get('Range')
        path = self.translate_path(self.path)
        if not header or not os.path.isfile(path):
            return super().send_head()
        m = re.fullmatch(r'bytes=(\d*)-(\d*)', header.strip())
        if not m or (not m.group(1) and not m.group(2)):
            self.send_error(416, 'Unsupported range'); return None
        length = os.path.getsize(path)
        if m.group(1):
            first = int(m.group(1)); last = min(int(m.group(2)) if m.group(2) else length - 1, length - 1)
        else:
            suffix = int(m.group(2)); first = max(0, length - suffix); last = length - 1
        if first >= length or last < first:
            self.send_response(416); self.send_header('Content-Range', f'bytes */{length}'); self.end_headers(); return None
        f = open(path, 'rb'); f.seek(first)
        self._range_remaining = last - first + 1
        self.send_response(206); self.send_header('Content-Type', self.guess_type(path)); self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Range', f'bytes {first}-{last}/{length}'); self.send_header('Content-Length', str(self._range_remaining)); self.end_headers()
        return f
    def copyfile(self, source, outputfile):
        remaining = getattr(self, '_range_remaining', None)
        if remaining is None: return shutil.copyfileobj(source, outputfile)
        try:
            while remaining:
                data = source.read(min(65536, remaining))
                if not data: break
                outputfile.write(data); remaining -= len(data)
        finally:
            del self._range_remaining

if __name__ == '__main__':
    ap = argparse.ArgumentParser(); ap.add_argument('--directory', default='.cache/screening/ad-review'); ap.add_argument('--port', type=int, default=8000)
    a = ap.parse_args()
    folder = str(Path(a.directory).resolve())
    handler = lambda *args, **kwargs: RangeHandler(*args, directory=folder, **kwargs)
    ThreadingHTTPServer(('0.0.0.0', a.port), handler).serve_forever()
