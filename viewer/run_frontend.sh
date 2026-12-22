#!/bin/bash
# The shared image forces Python protobuf for evaluations. Let Mesop use
# the faster native runtime when available, only in the viewer process.
unset PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION
exec gunicorn -w 12 -k sync main:me --bind :${PORT:-3000} --forwarded-allow-ips="*" --timeout 120
