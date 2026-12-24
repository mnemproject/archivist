"""`design_namespaces`: a whole namespace design, approved once and built one chain write at a time.

`docs/design/design-namespaces-toolbox.md` is the note. `contract` is the one seam to mnem-core, `facts` reads the
chain and the ledger, `plan` turns a request into ordered steps, `steps` holds every write, `job` runs them (resume,
undo) and `reply` builds the one answer. The tools a console calls are in `tools/design.py`."""
