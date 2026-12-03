"""Generate the Czech and English CTU home pages from the archived originals."""
import re
import sys
from pathlib import Path

html = Path(sys.argv[1]) / "html"
style = """<style>
.text-right { text-align:right; padding:6px 12px 0 }
.text-right .button1 { position:static; margin:4px }
.llm-actions { display:flex; align-items:center; justify-content:center; margin:6vh 3vw 0 }
.llm-actions > * { flex:1 1 0; min-width:0; margin:0 6px }
.llm-actions .button { box-sizing:border-box; font-size:clamp(15px,2vw,20px); height:54px }
.llm-actions a .button { width:100%; margin:0 }
p { text-align:center; margin:5vh 0 0 }
#IMG { width:auto; height:auto; max-width:80vw; max-height:53vh }
</style>"""
action = "if(session){session.service('ALAutonomousLife').then(function(life){return life.switchFocus('fel-receptionist/behavior_1');});}"
button = f'<button id="fel-receptionist" class="button" onclick="{action}"><span>LLM</span></button>'
for page in (html / "index.html", html / "html/index_enu.html"):
    source = page.read_text(encoding="utf-8")
    match = re.search(r"<h1\b[^>]*>.*?</h1>\s*(?:<center>\s*)?(<a href=.*?enableButtons\(\);.*?</button>)\s*(?:</center>\s*)?(?=<p>)", source, re.S)
    if not match or 'id="fel-receptionist"' in source:
        raise ValueError(f"Expected original CTU home page at {page}")
    actions = '<div class="llm-actions">\n' + match[1] + '\n' + button + '\n</div>\n'
    page.write_text((source[:match.start()] + actions + source[match.end():]).replace("</head>", style + "\n</head>"), encoding="utf-8")
