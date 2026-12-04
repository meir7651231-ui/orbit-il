# SYNTHETIC fixtures

Every file here was WRITTEN FOR THE TESTS. None is a real bill, and none was copied from a
real person's or a real building's bill. The suppliers' names are public company names; every
number, address, meter and customer is invented.

The layouts are guesses at what such bills print. Extraction is therefore UNVERIFIED against
real bills of the Israel Electric Corporation, of water corporations and of gas suppliers
until the owner supplies real samples (see docs/wp10-handoff.md, "adding a supplier's layout").

`*.txt` is the text as pypdf returns it from a right-to-left PDF: the pieces inside a line are
often in visual order (value before label, dates swapped). The PDFs the tests post are built
on the fly from `bills.py` in this directory's parent (`tests/intake/samples.py`).
