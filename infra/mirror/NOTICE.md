# Mirrored MinIO images: notice and source

`ghcr.io/tomiwaaluko/helix-minio` and `ghcr.io/tomiwaaluko/helix-minio-client` are unmodified
copies of Chainguard's public images, with the same multi-arch index digest. They are kept so
the digests pinned by the Helm chart and compose file keep resolving: free-tier Chainguard
publishes only moving tags. Helix does not build or change these images, and is not affiliated
with MinIO, Inc. or Chainguard.

## Licence

The MinIO server (`minio`) and client (`mc`) are licensed under the GNU Affero General Public
License, version 3 or later. The full text is in `COPYING.AGPL-3.0`, next to this file and at
the root of each package's `agpl-notice` image. Online:
<https://www.gnu.org/licenses/agpl-3.0.html>. There is no warranty (sections 15 and 16).

## What is in each image, and its source

| Image | Index digest | Programs |
|---|---|---|
| `helix-minio` | `sha256:c993248207127cc1e7d551822093bfc1c23b11b23fa27dea9b97544de95571b7` | `minio` 0.20261221.000929-r0 (RELEASE.2026-12-21T00-09-29Z), `mc` 0.20250813.083541-r30 |
| `helix-minio-client` | `sha256:683c16c80ccf9d4dfc137a6746edf533eafcc38e82145d69410cc153c47dfd0a` | `mc` 0.20250813.083541-r30 (RELEASE.2025-08-13T08-35-41Z) |

Corresponding source:

- `minio`: <https://github.com/chainguard-forks/minio/tree/5202b624ab7ae8aea72f1eb8ec60040f5a176ab4>
- `mc`: <https://github.com/minio/mc/tree/7394ce0dd2a80935aded936b09fa12cbb3cb8096>
- Build recipes: <https://github.com/wolfi-dev/os/blob/main/minio.yaml> and
  <https://github.com/wolfi-dev/os/blob/main/mc.yaml>. The exact recipe commit recorded in the
  images is not in a public repository.
- Image definitions: <https://github.com/chainguard-images/images/tree/main/images/minio> and
  <https://github.com/chainguard-images/images/tree/main/images/minio-client>

The other packages in these images carry their own licences. Each image lists every package,
its version and licence under `/var/lib/db/sbom/`.

## Changing a pin

Update the digest and version in `.github/workflows/mirror-images.yml` and in the table above,
merge (or run the workflow), and only then point the chart and compose at the new digest. The
workflow fails if this file does not name the digest it is copying.
