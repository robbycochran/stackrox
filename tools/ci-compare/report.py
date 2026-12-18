"""Build a self-contained report. Never interpolate log strings as HTML."""
import json
from pathlib import Path


def render(data):
    raw = json.dumps(data, allow_nan=False, separators=(',', ':')).replace('<', r'\u003c')
    return Path(__file__).with_name('report.html').read_text(encoding='utf-8').replace('__RUN_DATA__', raw)
