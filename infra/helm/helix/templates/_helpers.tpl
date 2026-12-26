{{/*
Expand the name of the chart.
*/}}
{{- define "helix.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
Truncate at 63 chars because some Kubernetes name fields are limited to this.
*/}}
{{- define "helix.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart label value (name-version).
*/}}
{{- define "helix.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels applied to every resource.
*/}}
{{- define "helix.labels" -}}
helm.sh/chart: {{ include "helix.chart" . }}
{{ include "helix.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels (stable across upgrades — do NOT add mutable fields here).
*/}}
{{- define "helix.selectorLabels" -}}
app.kubernetes.io/name: {{ include "helix.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Name of the shared secrets object.
*/}}
{{- define "helix.secretName" -}}
{{- include "helix.fullname" . }}-secrets
{{- end }}

{{/*
Derive the DATABASE_URL from values.
*/}}
{{- define "helix.databaseURL" -}}
{{- printf "postgres://helix:%s@%s-postgresql:5432/%s?sslmode=disable" .Values.secrets.postgresPassword (include "helix.fullname" .) .Values.postgresql.database }}
{{- end }}

{{/*
Fill every empty generated password in .Values.secrets: reuse the value in the release
Secret when there is one (upgrades), else generate it. Values are set on .Values so every
template that renders in this run sees the same password. Safe to call more than once.
*/}}
{{- define "helix.ensureSecrets" -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace (include "helix.secretName" .) | default dict }}
{{- $data := get $existing "data" | default dict }}
{{- range $field, $key := dict "natsOrchestratorPassword" "NATS_ORCHESTRATOR_PASSWORD" "natsWorkerPassword" "NATS_WORKER_PASSWORD" "redisPassword" "REDIS_PASSWORD" "minioAppPassword" "S3_SECRET_KEY" }}
{{- if not (get $.Values.secrets $field) }}
{{- $prev := get $data $key | default "" | b64dec }}
{{- if and (eq $field "minioAppPassword") (eq $prev $.Values.secrets.minioRootPassword) }}
{{- /* pre-S4.5b releases stored the root password under S3_SECRET_KEY */}}
{{- $prev = "" }}
{{- end }}
{{- $_ := set $.Values.secrets $field (default (randAlphaNum 32) $prev) }}
{{- end }}
{{- if not (regexMatch "^[A-Za-z0-9._~-]{8,}$" (get $.Values.secrets $field)) }}
{{- fail (printf "secrets.%s must be at least 8 characters from A-Z a-z 0-9 . _ ~ -" $field) }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Derive a role's NATS_URL from values: include "helix.natsURL" (list . "worker").
*/}}
{{- define "helix.natsURL" -}}
{{- $ctx := index . 0 }}{{- $role := index . 1 }}
{{- include "helix.ensureSecrets" $ctx }}
{{- $user := get $ctx.Values.nats.users $role }}
{{- $password := get $ctx.Values.secrets (printf "nats%sPassword" (title $role)) }}
{{- printf "nats://%s:%s@%s-nats:%d" $user $password (include "helix.fullname" $ctx) ($ctx.Values.nats.port | int) }}
{{- end }}

{{/*
Derive the REDIS_URL (with the requirepass password) from values.
*/}}
{{- define "helix.redisURL" -}}
{{- include "helix.ensureSecrets" . }}
{{- printf "redis://:%s@%s-redis:%d/0" .Values.secrets.redisPassword (include "helix.fullname" .) (.Values.redis.port | int) }}
{{- end }}

{{/*
Pod annotation that rolls a pod when the shared Secret changes.
*/}}
{{- define "helix.secretChecksum" -}}
checksum/secrets: {{ include (print .Template.BasePath "/secrets.yaml") . | sha256sum }}
{{- end }}

{{/*
Ingress rules admitting the listed components of this release:
include "helix.fromComponents" (list . "worker" "worker-finetune").
*/}}
{{- define "helix.fromComponents" -}}
{{- $ctx := index . 0 }}
{{- range $c := rest . }}
- podSelector:
    matchLabels:
      {{- include "helix.selectorLabels" $ctx | nindent 6 }}
      app.kubernetes.io/component: {{ $c }}
{{- end }}
{{- end }}

{{/*
Derive the ClickHouse native URL from values.
*/}}
{{- define "helix.clickhouseURL" -}}
{{- printf "clickhouse://%s-clickhouse:%d?database=%s" (include "helix.fullname" .) (.Values.clickhouse.nativePort | int) .Values.clickhouse.database }}
{{- end }}

{{/*
Derive the ClickHouse HTTP URL from values.
*/}}
{{- define "helix.clickhouseHTTPURL" -}}
{{- printf "http://%s-clickhouse:%d" (include "helix.fullname" .) (.Values.clickhouse.port | int) }}
{{- end }}

{{/*
Derive the Qdrant URL from values.
*/}}
{{- define "helix.qdrantURL" -}}
{{- printf "http://%s-qdrant:%d" (include "helix.fullname" .) (.Values.qdrant.port | int) }}
{{- end }}

{{/*
Derive the MinIO S3 endpoint from values.
*/}}
{{- define "helix.s3Endpoint" -}}
{{- printf "http://%s-minio:%d" (include "helix.fullname" .) (.Values.minio.apiPort | int) }}
{{- end }}

{{/*
nats-server config: per-role users with allow-list permissions (S4.2). Command-line flags
(port, JetStream store, monitor port) stay on the StatefulSet args.
The orchestrator ensures the HELIX_TASKS stream and publishes dispatch subjects
(internal/dispatch). Workers create a durable pull consumer per pool, request messages with
CONSUMER.MSG.NEXT, ack them, and delete the push consumer older workers left behind
(worker/helix/runtime/remote_engine.py). Both need _INBOX.> for JetStream API replies and
pulled messages.
*/}}
{{- define "helix.natsConfig" -}}
{{- include "helix.ensureSecrets" . }}
authorization {
  users = [
    {
      user: {{ .Values.nats.users.orchestrator | quote }}
      password: {{ .Values.secrets.natsOrchestratorPassword | quote }}
      permissions: {
        publish: {
          allow: [
            "helix.tasks.dispatch.*",
            "$JS.API.INFO",
            "$JS.API.STREAM.CREATE.HELIX_TASKS",
            "$JS.API.STREAM.UPDATE.HELIX_TASKS",
            "$JS.API.STREAM.INFO.HELIX_TASKS",
            "$JS.API.CONSUMER.LIST.HELIX_TASKS"
          ]
        }
        subscribe: { allow: ["_INBOX.>"] }
      }
    }
    {
      user: {{ .Values.nats.users.worker | quote }}
      password: {{ .Values.secrets.natsWorkerPassword | quote }}
      permissions: {
        publish: {
          allow: [
            "$JS.API.INFO",
            "$JS.API.STREAM.NAMES",
            "$JS.API.STREAM.INFO.HELIX_TASKS",
            "$JS.API.CONSUMER.INFO.HELIX_TASKS.*",
            "$JS.API.CONSUMER.CREATE.HELIX_TASKS",
            "$JS.API.CONSUMER.CREATE.HELIX_TASKS.>",
            "$JS.API.CONSUMER.DURABLE.CREATE.HELIX_TASKS.*",
            "$JS.API.CONSUMER.MSG.NEXT.HELIX_TASKS.*",
            {{ printf "$JS.API.CONSUMER.DELETE.HELIX_TASKS.worker-%s" .Values.worker.pool | quote }},
            {{ printf "$JS.API.CONSUMER.DELETE.HELIX_TASKS.worker-%s" .Values.worker.finetune.pool | quote }},
            "$JS.ACK.HELIX_TASKS.>",
            "$JS.FC.HELIX_TASKS.>"
          ]
        }
        subscribe: { allow: ["_INBOX.>"] }
      }
    }
  ]
}
{{- end }}

{{/*
Init container that hands a data volume to the component's non-root user. The datastores used
to run as root; fsGroup only changes the group, and hostPath/local-path volumes ignore it, so
without this an upgraded release cannot write its own files. It changes only what has another
owner, so it also repairs files written by a release rolled back in between.
include "helix.fixOwnership" (dict "image" i "pullPolicy" p "context" sc "volume" v "path" m)
where sc is the component's podSecurityContext.
*/}}
{{- define "helix.fixOwnership" -}}
- name: fix-ownership
  image: {{ .image | quote }}
  imagePullPolicy: {{ .pullPolicy }}
  securityContext:
    runAsUser: 0
    runAsGroup: 0
    runAsNonRoot: false
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    capabilities:
      drop: ["ALL"]
      # DAC_OVERRIDE reaches into directories that belong to another user.
      add: ["CHOWN", "DAC_OVERRIDE"]
  command:
    - sh
    - -c
    - find "$1" \( ! -user "$2" -o ! -group "$3" \) -exec chown -h "$2:$3" {} +
    - sh
    - {{ .path | quote }}
    - {{ .context.runAsUser | quote }}
    - {{ .context.runAsGroup | default .context.runAsUser | quote }}
  volumeMounts:
    - name: {{ .volume }}
      mountPath: {{ .path }}
{{- end }}

{{/*
With secrets.rejectDevDefaults (values-prod.yaml), refuse to render with an empty value or the
public dev default for any credential that ships with one.
*/}}
{{- define "helix.rejectDevSecrets" -}}
{{- if .Values.secrets.rejectDevDefaults }}
{{- $bad := list }}
{{- range $field, $dev := dict "apiToken" "dev-token" "grpcToken" "dev-grpc-token" "postgresPassword" "helix" "minioRootPassword" "helixhelix" }}
{{- $value := get $.Values.secrets $field | default "" | toString }}
{{- if or (eq $value "") (eq $value $dev) }}
{{- $bad = append $bad (printf "secrets.%s" $field) }}
{{- end }}
{{- end }}
{{- if $bad }}
{{- fail (printf "set real values for %s: secrets.rejectDevDefaults is on (values-prod.yaml). See infra/helm/README.md." (join ", " $bad)) }}
{{- end }}
{{- end }}
{{- end }}

{{/*
MinIO policy for the application user (S4.5b): object read/write and listing on the
configured buckets; ListAllMyBuckets because the worker lists buckets at startup. No
bucket creation or deletion, no admin.
*/}}
{{- define "helix.minioAppPolicy" -}}
{{- $buckets := list }}
{{- $objects := list }}
{{- range .Values.minio.buckets }}
{{- $buckets = append $buckets (printf "arn:aws:s3:::%s" .) }}
{{- $objects = append $objects (printf "arn:aws:s3:::%s/*" .) }}
{{- end }}
{{- dict "Version" "2012-10-17" "Statement" (list
  (dict "Effect" "Allow" "Action" (list "s3:ListAllMyBuckets") "Resource" (list "arn:aws:s3:::*"))
  (dict "Effect" "Allow" "Action" (list "s3:GetBucketLocation" "s3:ListBucket" "s3:ListBucketMultipartUploads") "Resource" $buckets)
  (dict "Effect" "Allow" "Action" (list "s3:GetObject" "s3:PutObject" "s3:AbortMultipartUpload" "s3:ListMultipartUploadParts") "Resource" $objects)
  (dict "Effect" "Allow" "Action" (list "s3:PutObjectTagging") "Resource" (list (printf "arn:aws:s3:::%s/????/??/??/*.bin" .Values.minio.bucket)))
) | toJson }}
{{- end }}
