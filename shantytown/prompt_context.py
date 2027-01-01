"""Plain retrieval envelope shared by the Python and generated JS adapters."""

# Configured prompt hooks also print diagnostics. Require a complete retrieval
# header and body instead of treating every JSON parse failure as a note.
HEADER = (r'^[A-Za-z][A-Za-z0-9_.-]* found [0-9]+ relevant files?'
          r'(?: \([^\r\n]*\))? \[injection_id: [A-Za-z0-9_.:-]+\]:\r?\n\s*\S')
MAX_BYTES = 65536
