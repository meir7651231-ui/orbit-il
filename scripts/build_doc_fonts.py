"""Build the fonts of the PDF documents from the bundled Heebo web fonts.

    .venv/bin/python scripts/build_doc_fonts.py

The dashboard ships Heebo as two variable subset files (Hebrew, Latin). WeasyPrint can use them,
but a PDF whose Hebrew letters and whose digits and punctuation come from two different fonts
gives scrambled text when it is copied or searched. So the documents use one static font per
weight, holding both subsets: app/static/fonts/HeeboDoc-{Regular,Medium,Bold}.ttf. Heebo is under
the SIL Open Font License 1.1 with no reserved font name (app/static/fonts/Heebo-LICENSE.txt);
the merged files are a modified version under the same licence.

Needs only fontTools, which is installed with WeasyPrint. Run it again only if the Heebo files change.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from fontTools.merge import Merger
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

FONTS = Path(__file__).resolve().parents[1] / "app" / "static" / "fonts"
WEIGHTS = {"Regular": 400, "Medium": 500, "Bold": 700}


def build() -> None:
    for style, weight in WEIGHTS.items():
        with tempfile.TemporaryDirectory() as tmp:
            parts = []
            for subset in ("hebrew", "latin"):
                font = TTFont(FONTS / f"heebo-{subset}-wght-normal.woff2")
                static = instancer.instantiateVariableFont(font, {"wght": weight})
                static.flavor = None
                path = Path(tmp) / f"{subset}.ttf"
                static.save(path)
                parts.append(str(path))
            merged = Merger().merge(parts)
            for record in merged["name"].names:
                if record.nameID in (1, 16):
                    record.string = "Heebo Doc"
                elif record.nameID in (2, 17):
                    record.string = style
                elif record.nameID == 4:
                    record.string = f"Heebo Doc {style}"
                elif record.nameID == 6:
                    record.string = f"HeeboDoc-{style}"
            merged["OS/2"].usWeightClass = weight
            out = FONTS / f"HeeboDoc-{style}.ttf"
            merged.save(out)
            print(out.name, out.stat().st_size, "bytes,", len(merged.getBestCmap()), "characters")


if __name__ == "__main__":
    build()
