"""The runtime model catalogue (I3, APERTUS-ENABLE-AND-SHOWCASE ADDENDUM-2 and -3).

One JSON object in the shared bucket names the models this service offers. It is read
through the shipped runtime-config reader and held by one module-level layer
(:mod:`.catalogue`), which the chat route, ``GET /v1/models`` and the admin route read.
"""
