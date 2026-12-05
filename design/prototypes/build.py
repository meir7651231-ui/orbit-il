"""Assemble all.html: the elevator shell with the six screen prototypes embedded."""
import json, os

here = os.path.dirname(os.path.abspath(__file__))
screens = ["home", "bank", "units", "calls", "debt", "chat"]
pages = {s: open(os.path.join(here, s + ".html"), encoding="utf-8").read() for s in screens}
js = json.dumps(pages, ensure_ascii=False).replace("<", "\\u003c")
js = js.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
shell = open(os.path.join(here, "shell.html"), encoding="utf-8").read()
out = shell.replace("/*SRC*/{}", js, 1)
open(os.path.join(here, "all.html"), "w", encoding="utf-8").write(out)
print(len(out))
