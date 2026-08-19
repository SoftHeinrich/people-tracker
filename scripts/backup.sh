#!/usr/bin/env bash
# Back up the parts of the store that a pull cannot rebuild.
#
# Excluded on purpose: cache/ and runs/ — hundreds of MB of HTTP responses and run
# snapshots that any pull refetches or regenerates. Included: the watchlist (hand-verified
# identities and the evidence they were accepted on, which nothing can reconstruct),
# papers.jsonl (rebuildable, but only by hours of traffic against seven live APIs),
# quarantine.jsonl (your adjudications) and state.json (the fetch cursors).
set -euo pipefail

DATA_DIR="${TRACKER_DATA_DIR:-/srv/people_tracker/data}"
BACKUP_DIR="${TRACKER_BACKUP_DIR:-/srv/backups/people_tracker}"
KEEP_DAYS="${TRACKER_BACKUP_KEEP_DAYS:-30}"

mkdir -p "$BACKUP_DIR"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
archive="$BACKUP_DIR/people_tracker-$stamp.tar.gz"

files=()
for name in researchers.json papers.jsonl quarantine.jsonl state.json classifications.jsonl tool_audit.jsonl; do
    [[ -f "$DATA_DIR/$name" ]] && files+=("$name")
done

if [[ ${#files[@]} -eq 0 ]]; then
    echo "nothing to back up in $DATA_DIR" >&2
    exit 1
fi

# Write to a temp name and rename, so a half-written archive is never mistaken for a
# good one — the same discipline the store itself uses.
tar -czf "$archive.part" -C "$DATA_DIR" "${files[@]}"
mv "$archive.part" "$archive"

find "$BACKUP_DIR" -name 'people_tracker-*.tar.gz' -mtime "+$KEEP_DAYS" -delete

echo "$archive ($(du -h "$archive" | cut -f1))"
