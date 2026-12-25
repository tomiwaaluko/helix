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
- Image definitions, for both images: the current ones are in
  <https://github.com/chainguard-images/images/tree/main/images/minio>

## GPL and other software in the images

The other packages carry their own licences, many of them GPL or LGPL. Each image records every
package in `/var/lib/db/sbom/<name>-<version>.spdx.json`, with its licence and, in
`downloadLocation`, the source archive it was built from. The main GPL programs:

| Program | Version | In | Licence | Source |
|---|---|---|---|---|
| `bash` | 5.3-r15 | both | GPL-3.0-or-later | [archive](https://tarballs.cgr.dev/g/0e7c34c3027d7f6da5723ac0c18a27c10a29ce56d560c36969b71020e9407623-b8c60bc9ca365f8261fa97900b6fa939f6ebc303.tar.gz) |
| `coreutils` | 9.12-r8 | both | GPL-3.0-or-later | [archive](https://tarballs.cgr.dev/g/077054b45202f7b086c37b629739f2f539cd448f76e8976f87deab0af54ae6b3-c0f8514d989184921d9b12a4d103a7b23abc5af8.tar.gz) |
| `busybox` | 1.38.0-r4 | `helix-minio-client` | GPL-2.0-only | [archive](https://github.com/vda-linux/busybox_mirror/archive/fc71374dfccd46448c62947269a35f1420d7ee28.tar.gz) |
| `apk-tools` | 2.14.13-r1 | `helix-minio-client` | GPL-2.0-only | [upstream archive](https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v2.14.13/apk-tools-v2.14.13.tar.gz) (the SBOM's own link is dead) |
| `git` | 2.98.0-r0 | `helix-minio-client` | GPL-2.0-or-later | [archive](https://tarballs.cgr.dev/p/13d95d86c3cf193d4f0417e059a08cc793fc772f803086b07d168643a0b50f40-dec13ab65fd1479d0d70a320aeac692fd289dcf2.tar.gz) |
| `wget` | 1.25.0-r21 | `helix-minio-client` | GPL-3.0 | [archive](https://tarballs.cgr.dev/g/2b09a31e0dc6829cfb076f5800ae30dbc127d3b10d77d0a650648ef36837fcae-abb989138731341e5cfd285d272b24afb60fd1a9.tar.gz) |

Patches that Chainguard applies are in its build recipes (<https://github.com/wolfi-dev/os>), not
in these archives. Licence texts: <https://www.gnu.org/licenses/old-licenses/gpl-2.0.html>,
<https://www.gnu.org/licenses/gpl-3.0.html> and
<https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html>.

## Changing a pin

It takes two PRs. `helm-lint.yml` fails unless every MinIO digest the chart pins is listed in
`mirror-images.yml`, and a digest has to be mirrored before anything points at it.

1. Add a matrix entry for the new digest to `.github/workflows/mirror-images.yml`, **keeping the
   current one**, and add its row and source links above. If the MinIO version is unchanged, give
   the new entry a different `version` (a `-2` suffix, say) so that the old tag does not move.
   Merge: the push to `master` mirrors it.
2. Once that run is green, point the chart (`values.yaml`), compose and the image list in
   `sandbox-rehearsal.yml` at the new digest, and remove the old matrix entry.

Every run overwrites the `agpl-notice` tag with this file, so **never remove a row or a source
link**: copies of the older digests stay published. The workflow also fails if this file does not
name the digest it is copying.
