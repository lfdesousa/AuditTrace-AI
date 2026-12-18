"""B6 WEB-SEARCH-AUDITED: the services behind ``POST /v1/web/search``.

A search provider behind one interface, a bounded and address-checked page fetch, the
untrusted-data envelope, the read policy (a file in object storage, read through the shared
``runtime_config`` reader) and the per-user limiter. One class per file.
"""
