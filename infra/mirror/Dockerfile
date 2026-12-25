# The `agpl-notice` tag published beside each mirrored MinIO image. The mirrored images are
# byte-for-byte copies, so the notice cannot go inside them.
FROM scratch
COPY NOTICE.md COPYING.AGPL-3.0 /
LABEL org.opencontainers.image.source="https://github.com/tomiwaaluko/helix" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later" \
      org.opencontainers.image.description="AGPLv3 notice and source links for the mirrored MinIO images"
