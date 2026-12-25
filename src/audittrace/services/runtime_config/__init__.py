"""A shared reader of small runtime-configuration objects held in the shared bucket.

One contract for every caller (B6 WEB-SEARCH-AUDITED ADDENDUM-1 section 4.1 and
ADDENDUM-2 section 3): a bounded, cached, ETag-checked read that turns every state of
the object into ONE closed outcome and carries a value only for ``valid``. The package
knows nothing of its callers: each one brings its key and its schema.
"""
