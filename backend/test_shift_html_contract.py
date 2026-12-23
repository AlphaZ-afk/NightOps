"""Static regression for the shift report's font declaration.

The original Georgia declaration and the generic serif fallback both render
without executing HTML. The guarded worker separately requires the exact
one-declaration change before it may reach this Docker test.
"""
from pathlib import Path
import re


def test_shift_report_keeps_georgia_preference_and_original_structure():
    html=(Path(__file__).parent/'shift.html').read_text(encoding='utf-8')
    css=re.search(r'em\{font-family:Georgia(?:,\s*serif)?;color:#bcdbff\}',html)
    assert css is not None
    assert html.count('<style>')==1
    assert html.count('</style>')==1
    assert '<script>' in html and '</script>' in html
