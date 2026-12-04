"""IMAGES-AUDITED: the building blocks of ``POST /v1/images/generations``.

One concern per module (``routes/images.py`` composes them): the closed failure set and
the one exception that carries it (``errors``), route resolution (``route``), request
validation (``request``), the bounded upstream call (``upstream``), the pure digest of the
upstream body (``image_digest`` / ``response_digest``) and the metric (``metric``).
"""
