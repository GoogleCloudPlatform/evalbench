#!/bin/bash
# evalbench_service/entrypoint.sh

if [[ -n "$KUBERNETES_SERVICE_HOST" ]]; then
    if [[ -n "${UV_CACHE_DIR:-}" && -d "$UV_CACHE_DIR" && -w "$UV_CACHE_DIR" ]] && command -v uv >/dev/null 2>&1; then
        echo "Pruning unreachable uv cache entries in $UV_CACHE_DIR..."
        timeout 60 uv cache prune --no-progress || echo "Warning: uv cache prune did not complete; continuing startup."
    fi
    echo "GKE detected. Starting supervisord for evalbench server..."
    exec /usr/bin/supervisord -c /evalbench/supervisord_evalbench.conf
elif [[ "$CLOUD_RUN" == "True" ]]; then
    echo "Cloud Run detected. Starting supervisord for frontend and precompute..."
    # The updater shares memory with the viewer. Limit concurrent summaries
    # and checkpoint smaller batches to reduce work lost on restart.
    export PRECOMPUTE_WORKERS="${PRECOMPUTE_WORKERS:-2}"
    export PRECOMPUTE_BATCH_SIZE="${PRECOMPUTE_BATCH_SIZE:-8}"
    exec /usr/bin/supervisord -c /evalbench/supervisord_cloudrun.conf
else
    echo "Nothing detected. Starting combined supervisord for server, frontend, and precompute..."
    export PRECOMPUTE_INTERVAL=30
    exec /usr/bin/supervisord -c /evalbench/supervisord_combined.conf
fi
