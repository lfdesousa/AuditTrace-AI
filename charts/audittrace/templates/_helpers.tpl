{{- define "audittrace.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "audittrace.fullname" -}}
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

{{- define "audittrace.labels" -}}
helm.sh/chart: {{ include "audittrace.name" . }}
app.kubernetes.io/name: {{ include "audittrace.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "audittrace.selectorLabels" -}}
app.kubernetes.io/name: {{ include "audittrace.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Production-secret hygiene gate.

When .Values.global.productionMode is true, refuse to render the chart if
any `secrets.*` field still matches a known dev default. The throwaway
values live in test fixtures + this repository's CI workflow and must not
reach a production cluster.

Add a new entry whenever a new dev default is introduced; the tuple is
(field dotted path, known-dev value).

Called from templates/NOTES.txt so it evaluates on every `helm template`,
`helm install`, and `helm upgrade`.
*/}}
{{- define "audittrace.assertProductionSecrets" -}}
{{- if .Values.global.productionMode -}}
  {{- $dev := dict
      "secrets.postgres.password"    "test-pg-pass"
      "secrets.postgres.appPassword" "test-pg-pass"
      "secrets.summariser.password"  "test-summariser-pw"
      "secrets.chromadb.token"       "test-chroma-token"
      "secrets.redis.password"       "test-redis-pass"
      "secrets.minio.secretKey"      "test-minio-key"
      "secrets.keycloak.adminPassword" "admin"
  -}}
  {{- $violations := list -}}
  {{- if eq (default "" .Values.secrets.postgres.password) (get $dev "secrets.postgres.password") -}}
    {{- $violations = append $violations "secrets.postgres.password" -}}
  {{- end -}}
  {{- if eq (default "" .Values.secrets.postgres.appPassword) (get $dev "secrets.postgres.appPassword") -}}
    {{- $violations = append $violations "secrets.postgres.appPassword" -}}
  {{- end -}}
  {{- if eq (default "" .Values.secrets.summariser.password) (get $dev "secrets.summariser.password") -}}
    {{- $violations = append $violations "secrets.summariser.password" -}}
  {{- end -}}
  {{- if eq (default "" .Values.secrets.chromadb.token) (get $dev "secrets.chromadb.token") -}}
    {{- $violations = append $violations "secrets.chromadb.token" -}}
  {{- end -}}
  {{- if eq (default "" .Values.secrets.redis.password) (get $dev "secrets.redis.password") -}}
    {{- $violations = append $violations "secrets.redis.password" -}}
  {{- end -}}
  {{- if eq (default "" .Values.secrets.minio.secretKey) (get $dev "secrets.minio.secretKey") -}}
    {{- $violations = append $violations "secrets.minio.secretKey" -}}
  {{- end -}}
  {{- if eq (default "" .Values.secrets.keycloak.adminPassword) (get $dev "secrets.keycloak.adminPassword") -}}
    {{- $violations = append $violations "secrets.keycloak.adminPassword" -}}
  {{- end -}}
  {{- if gt (len $violations) 0 -}}
    {{- fail (printf "global.productionMode=true but the following credentials still match known dev defaults: %s — rotate them via Vault / SOPS / Sealed Secrets before deploying. See values.yaml SECURITY NOTICE." (join ", " $violations)) -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/*
Construct the PostgreSQL connection URL for the app role.
*/}}
{{- define "audittrace.postgresAppUrl" -}}
postgresql+psycopg2://audittrace_app:{{ .Values.secrets.postgres.appPassword }}@{{ .Release.Name }}-postgresql:5432/{{ .Values.postgresql.auth.database }}
{{- end }}

{{/*
PostgreSQL URL for the DEDICATED summariser role (ADR-026 §RLS posture,
ADR-030 §Summariser). When manageRole is on, we provision an
`audittrace_summariser` role with LOGIN NOSUPERUSER BYPASSRLS and
minimum grants (SELECT on interactions, SELECT+INSERT+UPDATE on
sessions, no tool_calls). The URL here must match the role the Job
creates in templates/postgres/job-summariser-role.yaml.

Falls back to the generic Bitnami `audittrace` owner role when
manageRole is disabled — in that mode the operator is responsible
for granting BYPASSRLS manually (or accepting the summariser will
not cross users).
*/}}
{{- define "audittrace.postgresOwnerUrl" -}}
{{- if .Values.memoryServer.summariser.manageRole -}}
postgresql+psycopg2://{{ .Values.memoryServer.summariser.roleName }}:{{ .Values.secrets.summariser.password }}@{{ .Release.Name }}-postgresql:5432/{{ .Values.postgresql.auth.database }}
{{- else -}}
postgresql+psycopg2://{{ .Values.postgresql.auth.username }}:{{ .Values.secrets.postgres.password }}@{{ .Release.Name }}-postgresql:5432/{{ .Values.postgresql.auth.database }}
{{- end -}}
{{- end }}

{{/*
Internal Keycloak issuer URL.
*/}}
{{- define "audittrace.keycloakIssuer" -}}
http://{{ .Release.Name }}-keycloak:8080/realms/audittrace
{{- end }}

{{/*
Keycloak JWKS URL.
*/}}
{{- define "audittrace.keycloakJwksUrl" -}}
http://{{ .Release.Name }}-keycloak:8080/realms/audittrace/protocol/openid-connect/certs
{{- end }}

{{/*
Internal Keycloak token endpoint URL (M3-WU-3b — the BFF's RFC 8693
token-exchange target). In-cluster, mirrors keycloakIssuer/keycloakJwksUrl
above — never the external front door (D1).
*/}}
{{- define "audittrace.keycloakTokenUrl" -}}
http://{{ .Release.Name }}-keycloak:8080/realms/audittrace/protocol/openid-connect/token
{{- end }}

{{/*
Accepted token issuers for the memory-server JWT validator (JSON list).
ALWAYS includes the issuer derived from keycloak.hostnameUrl — tokens
carry iss=<hostnameUrl>/realms/audittrace — MERGED with the explicit
keycloak.externalIssuers list, deduped. This guarantees hostnameUrl and
the accepted-issuer set can never drift: previously externalIssuers had
to be hand-synced with hostnameUrl, and overriding hostnameUrl alone
(e.g. to a :9443 operator-tunnel port) produced a 401 because the token's
iss was not in externalIssuers. 2026-05-28 burn (cloud Tier-0 login).
*/}}
{{- define "audittrace.keycloakIssuerExtras" -}}
{{- $extras := .Values.keycloak.externalIssuers | default (list) -}}
{{- with .Values.keycloak.hostnameUrl -}}
{{- $extras = append $extras (printf "%s/realms/audittrace" (trimSuffix "/" .)) -}}
{{- end -}}
{{- $extras | uniq | toJson -}}
{{- end }}

{{/*
FLEET-ROUTE-ENABLE (2026-08-06, #229 follow-up) — computes
AUDITTRACE_MODEL_ROUTES (rendered by templates/memory-server/deployment.yaml).

Starts from the operator-provided memoryServer.modelRoutes map (default:
{}), then — only when externalLLM.enabled AND externalLLM.mistral.enabled
are both true — fills in a `mistral` key that routes through the
in-cluster `<release>-llm-mistral` ExternalName Service on
externalLLM.mistral.port, mirroring how AUDITTRACE_LLAMA_URL /
_EMBED_URL / _SUMMARIZER_URL address their upstreams (NOT a
host.docker.internal bypass). An operator-set
memoryServer.modelRoutes.mistral value always wins over the computed
default (it is left as written).

With externalLLM.mistral.enabled=false (the default) this renders `{}`
— byte-identical to pre-FLEET-ROUTE-ENABLE behaviour (G3
additive/default-safe).

PER-ROUTE UPSTREAM KEY: with memoryServer.llmApiKey.enabled AND vault.enabled
the computed `mistral` route takes the object form naming the reserved
AUDITTRACE_ROUTE_KEY_MISTRAL (exported from the llm/api-key block), so it keeps
the shared key; otherwise it stays a URL string. Qwen has no equivalent branch: it is the
default fall-through upstream (AUDITTRACE_LLAMA_URL) and must never get
a redundant modelRoutes entry.
*/}}
{{- define "audittrace.modelRoutes" -}}
{{- (include "audittrace.modelRoutePlan" . | fromJson).routes | toJson -}}
{{- end -}}

{{/*
PER-ROUTE UPSTREAM KEY -- the ONE place that reads
memoryServer.modelRoutes / modelRouteKeys. Validates, then returns JSON:
  routes         what AUDITTRACE_MODEL_ROUTES carries (null entries dropped)
  exports        {ENV: {vaultPath, vaultKey}} for keys an ENABLED operator route names
  mistralExport  true when the computed Mistral route names the reserved variable
  egress         {host: [ports]} of ENABLED https routes, minus host+port pairs
                 already in egress.serviceEntries
*/}}
{{- define "audittrace.modelRoutePlan" -}}
{{- $reserved := "AUDITTRACE_ROUTE_KEY_MISTRAL" -}}
{{- $envRe := "^AUDITTRACE_ROUTE_KEY_[A-Z0-9_]{1,48}$" -}}
{{- $routes := dict -}}{{- $named := dict -}}{{- $live := dict -}}{{- $egress := dict -}}{{- $names := dict -}}
{{- $known := dict -}}
{{- range .Values.egress.serviceEntries -}}{{- $e := . -}}{{- range $e.hosts -}}{{- $h := toString . -}}{{- range $e.ports -}}{{- $_ := set $known (printf "%s:%d" $h (int .number)) true -}}{{- end -}}{{- end -}}{{- end -}}
{{- range $prefix, $route := (.Values.memoryServer.modelRoutes | default dict) -}}
{{- if not (kindIs "invalid" $route) -}}
  {{- if not $prefix -}}{{- fail "memoryServer.modelRoutes: an empty route prefix is not allowed" -}}{{- end -}}
  {{- $url := $route -}}{{- $on := true -}}
  {{- if kindIs "map" $route -}}
    {{- range $k, $_ := $route -}}{{- if not (has $k (list "base_url" "api_key_env" "enabled")) -}}{{- fail (printf "memoryServer.modelRoutes[%q]: unknown field %q" $prefix $k) -}}{{- end -}}{{- end -}}
    {{- $url = get $route "base_url" -}}
    {{- if hasKey $route "enabled" -}}
      {{- if not (kindIs "bool" $route.enabled) -}}{{- fail (printf "memoryServer.modelRoutes[%q]: enabled must be true or false (a YAML boolean)" $prefix) -}}{{- end -}}
      {{- $on = $route.enabled -}}
    {{- end -}}
    {{- if and (hasKey $route "api_key_env") (not (kindIs "string" $route.api_key_env)) -}}{{- fail (printf "memoryServer.modelRoutes[%q]: api_key_env must be a string" $prefix) -}}{{- end -}}
    {{- with (get $route "api_key_env") -}}
      {{- if eq . $reserved -}}{{- fail (printf "memoryServer.modelRoutes[%q]: api_key_env %s is reserved for the chart-computed Mistral route" $prefix $reserved) -}}{{- end -}}
      {{- if not (regexMatch $envRe .) -}}{{- fail (printf "memoryServer.modelRoutes[%q]: api_key_env %q does not match %s" $prefix . $envRe) -}}{{- end -}}
      {{- $_ := set $named . true -}}
      {{- if $on -}}{{- $_ := set $live . true -}}{{- end -}}
    {{- end -}}
  {{- else if not (kindIs "string" $route) -}}
    {{- fail (printf "memoryServer.modelRoutes[%q]: must be a URL string or an object" $prefix) -}}
  {{- end -}}
  {{- if or (not (kindIs "string" $url)) (not $url) -}}{{- fail (printf "memoryServer.modelRoutes[%q]: base_url is missing" $prefix) -}}{{- end -}}
  {{- $u := urlParse $url -}}
  {{- if or (not (has $u.scheme (list "http" "https"))) (not $u.hostname) $u.userinfo $u.query $u.fragment -}}
    {{- fail (printf "memoryServer.modelRoutes[%q]: base_url must be http(s)://host[:port]/path with no credentials, query or fragment" $prefix) -}}
  {{- end -}}
  {{- $_ := set $routes $prefix $route -}}
  {{- /* The app validates the port of every route, on or off: so does the chart. */ -}}
  {{- /* Leading zeros are trimmed first (sprig would read them as octal); a long digit run would overflow int to 0. */ -}}
  {{- $portNumber := 0 -}}
  {{- with regexFind ":[0-9]+$" $u.host -}}
    {{- $digits := regexReplaceAll "^0+" (trimPrefix ":" .) "" -}}
    {{- if or (not $digits) (gt (len $digits) 5) (gt (int $digits) 65535) -}}{{- fail (printf "memoryServer.modelRoutes[%q]: port %s is outside 1-65535" $prefix (trimPrefix ":" .)) -}}{{- end -}}
    {{- $portNumber = int $digits -}}
  {{- end -}}
  {{- if and $on (eq $u.scheme "https") -}}
    {{- $host := $u.hostname -}}
    {{- if not (regexMatch "^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$" $host) -}}{{- fail (printf "memoryServer.modelRoutes[%q]: host %q is not a lower-case DNS name" $prefix $host) -}}{{- end -}}
    {{- $port := $portNumber | default 443 -}}
    {{- $name := printf "model-route-%s" (replace "." "-" $host) -}}
    {{- if gt (len $name) 63 -}}{{- fail (printf "memoryServer.modelRoutes[%q]: ServiceEntry name %q is longer than 63 characters" $prefix $name) -}}{{- end -}}
    {{- if and (hasKey $names $name) (ne (get $names $name) $host) -}}{{- fail (printf "memoryServer.modelRoutes[%q]: hosts %q and %q give the same ServiceEntry name %q" $prefix $host (get $names $name) $name) -}}{{- end -}}
    {{- $_ := set $names $name $host -}}
    {{- if not (hasKey $known (printf "%s:%d" $host $port)) -}}
      {{- $_ := set $egress $host (append (get $egress $host | default list) (toString $port) | uniq | sortAlpha) -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- end -}}
{{- $exports := dict -}}{{- $keyNames := dict -}}
{{- range $env, $ref := (.Values.memoryServer.modelRouteKeys | default dict) -}}
{{- if not (kindIs "invalid" $ref) -}}
  {{- if eq $env $reserved -}}{{- fail (printf "memoryServer.modelRouteKeys: %s is reserved for the chart-computed Mistral route" $reserved) -}}{{- end -}}
  {{- if not (regexMatch $envRe $env) -}}{{- fail (printf "memoryServer.modelRouteKeys: %q does not match %s" $env $envRe) -}}{{- end -}}
  {{- if not (regexMatch "^llm/routes/[a-z0-9][a-z0-9-]{0,62}$" (toString $ref.vaultPath)) -}}{{- fail (printf "memoryServer.modelRouteKeys[%s]: vaultPath must match ^llm/routes/[a-z0-9][a-z0-9-]{0,62}$" $env) -}}{{- end -}}
  {{- if not (regexMatch "^[a-z_][a-z0-9_]{0,62}$" (toString $ref.vaultKey)) -}}{{- fail (printf "memoryServer.modelRouteKeys[%s]: vaultKey must match ^[a-z_][a-z0-9_]{0,62}$" $env) -}}{{- end -}}
  {{- $_ := set $keyNames $env true -}}
  {{- if hasKey $live $env -}}{{- $_ := set $exports $env $ref -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- if ne (keys $named | sortAlpha | toJson) (keys $keyNames | sortAlpha | toJson) -}}
  {{- fail (printf "memoryServer: the api_key_env names of the operator routes %s must equal the modelRouteKeys names %s" (keys $named | sortAlpha | toJson) (keys $keyNames | sortAlpha | toJson)) -}}
{{- end -}}
{{- if and $keyNames (not .Values.vault.enabled) -}}{{- fail "memoryServer.modelRouteKeys needs vault.enabled=true" -}}{{- end -}}
{{- $mistralExport := false -}}
{{- if and .Values.externalLLM.enabled .Values.externalLLM.mistral.enabled (not (hasKey $routes "mistral")) -}}
  {{- $mistralUrl := printf "http://%s-llm-mistral:%v/v1" .Release.Name .Values.externalLLM.mistral.port -}}
  {{- if and .Values.memoryServer.llmApiKey.enabled .Values.vault.enabled -}}
    {{- $_ := set $routes "mistral" (dict "base_url" $mistralUrl "api_key_env" $reserved) -}}
    {{- $mistralExport = true -}}
  {{- else -}}
    {{- $_ := set $routes "mistral" $mistralUrl -}}
  {{- end -}}
{{- end -}}
{{- dict "routes" $routes "exports" $exports "mistralExport" $mistralExport "egress" $egress | toJson -}}
{{- end -}}

{{/*
Object-storage backend selector (ADR-006). Returns "minio" or "aws".
Anything else fails `objectStorageAssertAws` below.
*/}}
{{- define "audittrace.objectStorageBackend" -}}
{{- default "minio" .Values.objectStorage.backend -}}
{{- end -}}

{{/*
Assert the AWS-backend required fields when objectStorage.backend=aws.
Called from NOTES.txt so it fires on every helm template / install /
upgrade — fail-fast with a clear diagnostic instead of leaving the
operator with an unrenderable Deployment template downstream.
*/}}
{{- define "audittrace.objectStorageAssertAws" -}}
{{- $backend := include "audittrace.objectStorageBackend" . -}}
{{- if and (ne $backend "minio") (ne $backend "aws") -}}
  {{- fail (printf "objectStorage.backend=%q is invalid. Accepted values: \"minio\", \"aws\" (ADR-006)." $backend) -}}
{{- end -}}
{{- if eq $backend "aws" -}}
  {{- if not .Values.objectStorage.aws.region -}}
    {{- fail "objectStorage.backend=aws but objectStorage.aws.region is empty. Set it to the AWS region the bucket lives in (e.g. eu-central-2). ADR-006." -}}
  {{- end -}}
  {{- if not .Values.objectStorage.aws.privateBucket -}}
    {{- fail "objectStorage.backend=aws but objectStorage.aws.privateBucket is empty. The private tier needs its own bucket (the memory server refuses to start without AUDITTRACE_AWS_PRIVATE_BUCKET). ADR-062." -}}
  {{- end -}}
  {{- if eq .Values.objectStorage.aws.privateBucket .Values.objectStorage.aws.bucket -}}
    {{- fail "objectStorage.aws.privateBucket must differ from objectStorage.aws.bucket: the private tier never shares a bucket with the shared tier. ADR-062." -}}
  {{- end -}}
  {{- if not .Values.objectStorage.aws.bucket -}}
    {{- fail "objectStorage.backend=aws but objectStorage.aws.bucket is empty. Set it to the Terraform-provisioned bucket name. ADR-006." -}}
  {{- end -}}
  {{- if and (not .Values.objectStorage.aws.useIRSA) (not .Values.objectStorage.aws.existingSecret) -}}
    {{- if or (not .Values.objectStorage.aws.accessKeyId) (not .Values.objectStorage.aws.secretAccessKey) -}}
      {{- fail "objectStorage.aws.useIRSA=false requires objectStorage.aws.existingSecret, or objectStorage.aws.accessKeyId AND objectStorage.aws.secretAccessKey, to be set. In production prefer useIRSA=true (default) so EKS injects credentials via STS-via-AssumeRoleWithWebIdentity. ADR-006." -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/*
Langfuse key delivery (WP-13). Both helpers answer "yes" with a non-empty
string and "no" with the empty string (use with `include ... | `).

audittrace.langfuseKeysFromVault: the Vault Agent template exports the pair
(vault.enabled AND memoryServer.langfuseKeys.vaultSecret).
audittrace.langfuseKeysFromSecret: the Deployment env entries are
valueFrom.secretKeyRef -- Langfuse not switched off AND the pair is not
delivered by Vault.
*/}}
{{- define "audittrace.langfuseKeysFromVault" -}}
{{- if and .Values.vault.enabled .Values.memoryServer.langfuseKeys.vaultSecret -}}yes{{- end -}}
{{- end }}

{{- define "audittrace.langfuseKeysFromSecret" -}}
{{- if and (ne (toString (index .Values.memoryServer.env "AUDITTRACE_LANGFUSE_ENABLED")) "false") (not (include "audittrace.langfuseKeysFromVault" .)) -}}yes{{- end -}}
{{- end }}

{{/*
Vault Agent Injector annotations — memory-server (ADR-043 §4).
Emits /vault/secrets/env as shell-sourceable exports for the four
secret-sourced env vars the memory-server consumes (postgres URL,
summariser URL, redis pw, chromadb token, minio secret key).

The {{ "{{" }} ... {{ "}}" }} escape sequences emit Vault Agent
template syntax through Helm without interpolation; the literal
braces survive into the rendered annotation so Vault Agent itself
processes them at sidecar startup.
*/}}
{{- define "audittrace.vaultAnnotations.memoryServer" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: "audittrace-server"
vault.hashicorp.com/agent-inject-status: "update"
vault.hashicorp.com/agent-inject-secret-env: "kv/data/audittrace/postgres/app"
vault.hashicorp.com/agent-inject-template-env: |
  {{ "{{ with secret \"kv/data/audittrace/postgres/app\" }}" }}
  export AUDITTRACE_POSTGRES_URL='postgresql+psycopg2://audittrace_app:{{ "{{ .Data.data.password }}" }}@{{ .Release.Name }}-postgresql:5432/{{ .Values.postgresql.auth.database }}'
  {{ "{{ end }}" }}
  {{ "{{ with secret \"kv/data/audittrace/summariser/db\" }}" }}
  export AUDITTRACE_SUMMARIZER_POSTGRES_URL='postgresql+psycopg2://{{ .Values.memoryServer.summariser.roleName }}:{{ "{{ .Data.data.password }}" }}@{{ .Release.Name }}-postgresql:5432/{{ .Values.postgresql.auth.database }}'
  {{ "{{ end }}" }}
  {{- if .Values.memoryServer.redis.username }}
  {{ "{{ with secret \"kv/data/audittrace/redis/memory-server\" }}" }}
  {{- else }}
  {{ "{{ with secret \"kv/data/audittrace/redis/main\" }}" }}
  {{- end }}
  export AUDITTRACE_REDIS_PASSWORD='{{ "{{ .Data.data.password }}" }}'
  {{ "{{ end }}" }}
  {{ "{{ with secret \"kv/data/audittrace/chromadb/main\" }}" }}
  export AUDITTRACE_CHROMA_TOKEN='{{ "{{ .Data.data.token }}" }}'
  {{ "{{ end }}" }}
  {{- if .Values.memoryServer.llmApiKey.enabled }}
  {{ "{{ with secret \"kv/data/audittrace/llm/api-key\" }}" }}
  # LC-5 / M3-WU-4 -- ONE shared key, three settings (a later split costs
  # nothing). Allow-list ^[A-Za-z0-9._~+/=-]{20,512}$ (enforced by
  # scripts/setup-vault.sh at seed time; no quote, space, dollar, backtick or
  # backslash), so the single quotes below can never be broken out of (PM-4).
  # Gated by memoryServer.llmApiKey.enabled: the path must exist in Vault first.
  export AUDITTRACE_LLAMA_API_KEY='{{ "{{ .Data.data.api_key }}" }}'
  export AUDITTRACE_EMBED_API_KEY='{{ "{{ .Data.data.api_key }}" }}'
  export AUDITTRACE_SUMMARIZER_API_KEY='{{ "{{ .Data.data.api_key }}" }}'
  {{- if (include "audittrace.modelRoutePlan" . | fromJson).mistralExport }}
  export AUDITTRACE_ROUTE_KEY_MISTRAL='{{ "{{ .Data.data.api_key }}" }}'
  {{- end }}
  {{ "{{ end }}" }}
  {{- end }}
  {{- range $envName, $ref := (include "audittrace.modelRoutePlan" . | fromJson).exports }}
  {{ printf "{{ with secret \"kv/data/audittrace/%s\" }}" $ref.vaultPath }}
  export {{ $envName }}='{{ printf "{{ .Data.data.%s }}" $ref.vaultKey }}'
  {{ "{{ end }}" }}
  {{- end }}
  {{- if include "audittrace.langfuseKeysFromVault" . }}
  {{ "{{ with secret \"kv/data/audittrace/langfuse/keys\" }}" }}
  # WP-13 -- the Langfuse key pair. Pass 2 only (memoryServer.langfuseKeys.
  # vaultSecret=true, AFTER setup-vault.sh seeded the path): the two env
  # entries are then absent from the Deployment spec. Single-quoted exports
  # (PM-4); the stored values carry no trailing newline (seed_kv strips it).
  export AUDITTRACE_LANGFUSE_PUBLIC_KEY='{{ "{{ .Data.data.public_key }}" }}'
  export AUDITTRACE_LANGFUSE_SECRET_KEY='{{ "{{ .Data.data.secret_key }}" }}'
  {{ "{{ end }}" }}
  {{- end }}
  {{- if and .Values.webSearch.enabled (eq .Values.webSearch.provider "api") }}
  {{ "{{ with secret \"kv/data/audittrace/web_search/api\" }}" }}
  # B6 WEB-SEARCH-AUDITED -- the paid search API's endpoint and key: never a chart value.
  # Single-quoted exports (PM-4); the seeded values carry no quote, space, dollar,
  # backtick or backslash.
  export AUDITTRACE_WEB_SEARCH_API_URL='{{ "{{ .Data.data.url }}" }}'
  export AUDITTRACE_WEB_SEARCH_API_KEY='{{ "{{ .Data.data.key }}" }}'
  {{ "{{ end }}" }}
  {{- end }}
  {{- if eq (include "audittrace.objectStorageBackend" .) "minio" }}
  {{ "{{ with secret \"kv/data/audittrace/minio/audittrace_app\" }}" }}
  # ADR-048 PR-B8 — memory-server's MinIO client uses the scoped
  # `audittrace_app` user (not root). The IAM policy attached to this
  # user has an explicit DENY on s3:GetObject against quarantine/*,
  # which is the parser-exploit close (ADR-048 Decision rule §1).
  export AUDITTRACE_MINIO_ACCESS_KEY='{{ "{{ .Data.data.username }}" }}'
  export AUDITTRACE_MINIO_SECRET_KEY='{{ "{{ .Data.data.password }}" }}'
  {{ "{{ end }}" }}
  {{- end }}
  # ADR-006 — when objectStorage.backend=aws the MinIO secret block above
  # is skipped; boto3's default credential chain resolves STS-via-
  # AssumeRoleWithWebIdentity from the EKS IRSA env vars instead. No
  # Vault MinIO secret is needed because there is no MinIO running.
  # ADR-057 / PR-B8 — AUDITTRACE_RABBITMQ_PASSWORD + AUDITTRACE_SCAN_AMQP_URL
  # are sourced from the Bitnami subchart's `<release>-rabbitmq` Secret
  # via plain secretKeyRef + $() expansion in the deployment template
  # (NOT via Vault Agent). Rationale: the Bitnami Secret is already the
  # source of truth for RabbitMQ creds — Vault would just mirror it
  # (same pattern as Redis). Keeps the audittrace-server Vault policy
  # surface narrow and avoids a coupling that would force a policy
  # upload on every chart upgrade.
{{- end }}

{{/*
Vault Agent Injector annotations — Keycloak (ADR-043 §4).
Emits exports for KEYCLOAK_ADMIN_PASSWORD + KC_DB_PASSWORD.
*/}}
{{- define "audittrace.vaultAnnotations.keycloak" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: "keycloak"
vault.hashicorp.com/agent-inject-status: "update"
vault.hashicorp.com/agent-inject-secret-env: "kv/data/audittrace/keycloak/admin"
vault.hashicorp.com/agent-inject-template-env: |
  {{ "{{ with secret \"kv/data/audittrace/keycloak/admin\" }}" }}
  export KEYCLOAK_ADMIN_PASSWORD='{{ "{{ .Data.data.password }}" }}'
  {{ "{{ end }}" }}
  {{ "{{ with secret \"kv/data/audittrace/postgres/app\" }}" }}
  export KC_DB_PASSWORD='{{ "{{ .Data.data.password }}" }}'
  {{ "{{ end }}" }}
{{- end }}

{{/*
Vault Agent Injector annotations — MinIO (ADR-043 §4).
Emits exports for MINIO_ROOT_PASSWORD + MINIO_KMS_SECRET_KEY.
*/}}
{{- define "audittrace.vaultAnnotations.minio" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: "minio"
vault.hashicorp.com/agent-inject-status: "update"
vault.hashicorp.com/agent-inject-secret-env: "kv/data/audittrace/minio/root"
vault.hashicorp.com/agent-inject-template-env: |
  {{ "{{ with secret \"kv/data/audittrace/minio/root\" }}" }}
  export MINIO_ROOT_PASSWORD='{{ "{{ .Data.data.secret_key }}" }}'
  export MINIO_KMS_SECRET_KEY='audittrace-key:{{ "{{ .Data.data.kms_master_key }}" }}'
  {{ "{{ end }}" }}
{{- end }}

{{/*
Vault Agent Injector annotations — bucket-init Job (2026-05-13 fix).
Emits MINIO_ROOT_PASSWORD for the bucket-init Job's mc admin commands.
Uses a dedicated `bucket-init` Vault role bound to the
`<release>-bucket-init` SA (see vault/configmap-policies.yaml). Replaces
the prior pattern of reading from `audittrace-minio-secret.root-password`
(a values-rendered Secret that drifted from MinIO server's actual
Vault-sourced password). Single source of truth: kv/audittrace/minio/root.
*/}}
{{- define "audittrace.vaultAnnotations.bucketInit" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: "bucket-init"
# pre-populate-only=true: Vault Agent runs ONLY as init container,
# does NOT run as a long-lived sidecar. Correct for a one-shot Job —
# without this the agent sidecar keeps running indefinitely and the
# pod cannot transition to Succeeded.
vault.hashicorp.com/agent-pre-populate-only: "true"
vault.hashicorp.com/agent-inject-secret-env: "kv/data/audittrace/minio/root"
vault.hashicorp.com/agent-inject-template-env: |
  {{ "{{ with secret \"kv/data/audittrace/minio/root\" }}" }}
  export MINIO_ROOT_PASSWORD='{{ "{{ .Data.data.secret_key }}" }}'
  {{ "{{ end }}" }}
{{- end }}

{{/*
Vault Agent Injector annotations — RLS integration test Pod (ADR-043 §4).
Emits export for POSTGRES_SUPERUSER_PASSWORD sourced from
kv/audittrace/postgres/superuser. The Pod reuses the audittrace-server
Vault role since that policy already grants read on postgres/*.
*/}}
{{- define "audittrace.vaultAnnotations.tests" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: "audittrace-server"
vault.hashicorp.com/agent-inject-status: "update"
# Run as init container only — no long-lived sidecar renewal. The test
# Pod is short-lived; once the tests finish we want vault-agent to exit
# so the Pod can terminate cleanly. Without this `helm test` hangs at
# 2/3 NotReady forever.
vault.hashicorp.com/agent-pre-populate-only: "true"
vault.hashicorp.com/agent-inject-secret-env: "kv/data/audittrace/postgres/superuser"
vault.hashicorp.com/agent-inject-template-env: |
  {{ "{{ with secret \"kv/data/audittrace/postgres/superuser\" }}" }}
  export POSTGRES_SUPERUSER_PASSWORD='{{ "{{ .Data.data.password }}" }}'
  {{ "{{ end }}" }}
{{- end }}

{{/*
Vault Agent Injector annotations — ChromaDB (ADR-043 §4).
Emits export for CHROMA_SERVER_AUTHN_CREDENTIALS sourced from
kv/audittrace/chromadb/main.token.
*/}}
{{- define "audittrace.vaultAnnotations.chromadb" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: "chromadb"
vault.hashicorp.com/agent-inject-status: "update"
vault.hashicorp.com/agent-inject-secret-env: "kv/data/audittrace/chromadb/main"
vault.hashicorp.com/agent-inject-template-env: |
  {{ "{{ with secret \"kv/data/audittrace/chromadb/main\" }}" }}
  export CHROMA_SERVER_AUTHN_CREDENTIALS='{{ "{{ .Data.data.token }}" }}'
  {{ "{{ end }}" }}
{{- end }}

{{/*
Vault Agent Injector annotations — LibreChat BFF (M3-WU-3b, ADR-043 §4, D4).
Emits export for AUDITTRACE_BFF_EXCHANGE_CLIENT_SECRET sourced from
kv/audittrace/librechat/bff-secret.secret — the Keycloak-generated
confidential-client secret for `audittrace-librechat-bff` (WU-2b), seeded
manually by the operator (it is Keycloak-generated, not operator-chosen, so
there is no secrets/*.txt file for it — same posture as the Keycloak admin
password).
*/}}
{{- define "audittrace.vaultAnnotations.librechatBff" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: "librechat-bff"
vault.hashicorp.com/agent-inject-status: "update"
vault.hashicorp.com/agent-inject-secret-env: "kv/data/audittrace/librechat/bff-secret"
vault.hashicorp.com/agent-inject-template-env: |
  {{ "{{ with secret \"kv/data/audittrace/librechat/bff-secret\" }}" }}
  export AUDITTRACE_BFF_EXCHANGE_CLIENT_SECRET='{{ "{{ .Data.data.secret }}" }}'
  {{ "{{ end }}" }}
{{- end }}

{{/*
M3-WU-3c (D1) — single source of truth for whether the BFF's RFC 8693
exchange-client secret is sourced from Vault. Returns the literal string
"true" only when BOTH the cluster-wide `vault.enabled` AND the BFF's own
`console.bff.secretSource` opt in (default "vault" — WU-3b's production
posture, byte-identical). `secretSource: values` ALWAYS falls through to
the k8s Secret path below, even when vault.enabled=true cluster-wide — the
unblock that lets a test deploy pass the exchange secret as a value with
no Vault root token. Every branch that used to gate on `.Values.vault.enabled`
directly (annotations, the /vault/secrets/env sourcing shell, the
k8s-Secret env fallback, and secret-bff.yaml's render condition) now gates
on this helper instead, so the two can never drift apart.
*/}}
{{- define "audittrace.console.bff.useVault" -}}
{{- if and .Values.vault.enabled (eq .Values.console.bff.secretSource "vault") -}}
true
{{- end -}}
{{- end }}

{{/*
M3-WU-3c (D3) — generate-if-absent + persist for one LibreChat session/
creds-material Secret field (creds-key/creds-iv/jwt-secret/
jwt-refresh-secret/openid-session-secret). Regenerating these on every
`helm upgrade` silently invalidates every active session and any
already-encrypted stored credential (spec D3) — so no field may be
recomputed once it exists.

Precedence:
  1. an explicit non-empty `secrets.console.<field>` value (operator- or
     external-secret-manager-supplied override — unchanged from WU-3b);
  2. the value already present in the cluster's Secret, discovered via a
     `lookup`-guarded read (`lookup` only sees a REAL cluster — under
     `helm template`/`helm lint`, with no cluster connection, it always
     returns an empty map, so those renders fall through to (3)
     deterministically — expected, and why (1) exists for CI/guards);
  3. a freshly generated value — hex of the exact byte length LibreChat's
     AES-256-CBC creds fields require (sha256sum of a random seed, kept
     full-length for the 32-byte key or truncated for the 16-byte IV), or
     an opaque random string for the JWT/session fields. No `openssl` in
     the operator's hands.

Args (dict): explicit (string), existing (dict of already-base64 values
keyed by Secret data-key, or empty), key (the Secret data key to look up
in `existing`), kind ("hex64" | "hex32" | "alnum" — the generated shape).
Returns a base64 string ready for a Secret's `data:` map — `existing`
values are ALREADY base64 (as stored by the API server) and pass through
untouched; explicit/generated values are base64-encoded here.
*/}}
{{- define "audittrace.console.persistedSecret" -}}
{{- if .explicit -}}
{{ .explicit | b64enc }}
{{- else if hasKey .existing .key -}}
{{ index .existing .key }}
{{- else if eq .kind "hex64" -}}
{{ sha256sum (randAlphaNum 40) | b64enc }}
{{- else if eq .kind "hex32" -}}
{{ (sha256sum (randAlphaNum 40) | trunc 32) | b64enc }}
{{- else -}}
{{ randAlphaNum 64 | b64enc }}
{{- end -}}
{{- end }}

{{/*
Vault Agent secret-source guard — emit before any `set -a; . /vault/secrets/env`.

If the Vault Agent injector failed to add the sidecar (e.g. transient
TLS handshake failure during pod admission — observed 2026-05-03), the
inline `. /vault/secrets/env` blows up with a cryptic "No such file"
error. This guard makes the failure mode unambiguous: exit 79 with a
diagnostic that tells the operator EXACTLY what went wrong and how to
recover. See scripts/deploy-preflight.sh for the pre-deploy gate that
should catch this BEFORE any pod is created.

Use inside `args: [- |]` blocks, BEFORE the `set -a; . /vault/secrets/env`
line, so the guard runs before the source attempt.
*/}}
{{- define "audittrace.vaultSecretFileGuard" -}}
if [ ! -f /vault/secrets/env ]; then
  echo "==============================================================" >&2
  echo "ERROR: Vault Agent did not inject /vault/secrets/env (exit 79)" >&2
  echo "==============================================================" >&2
  echo "The Vault Agent injector failed to attach its sidecar to this" >&2
  echo "pod, so no secret file was rendered. Most common cause is a" >&2
  echo "transient TLS handshake failure between the kube-apiserver and" >&2
  echo "the injector webhook (CA bundle drift in the auto-tls path)." >&2
  echo "" >&2
  echo "Diagnose:" >&2
  echo "  kubectl logs -n audittrace -l app.kubernetes.io/name=vault-agent-injector \\" >&2
  echo "    | grep -i 'tls handshake error'" >&2
  echo "" >&2
  echo "Recover:" >&2
  echo "  kubectl delete pod \"\$HOSTNAME\" -n audittrace" >&2
  echo "  # deployment will recreate via the now-healthy injector." >&2
  echo "" >&2
  echo "Prevent: scripts/deploy-preflight.sh runs a synthetic-pod" >&2
  echo "injection probe before deploys; ensure k8s-rolling-image / " >&2
  echo "k8s-upgrade depend on it." >&2
  exit 79
fi
{{- end }}

{{/*
Vault Agent Injector annotations — summariser-role-creation Job (ADR-043 §4).
Emits exports for PGPASSWORD + SUMMARISER_PASSWORD. Bound to a 1h-TTL
role so the Job's identity is short-lived.
*/}}
{{- define "audittrace.vaultAnnotations.summariserJob" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: "summariser-job"
vault.hashicorp.com/agent-inject-status: "update"
# Run vault-agent as init container only — no long-lived sidecar renewal.
# The Job is short-lived (renders the role, exits). Without this the
# vault-agent SIDECAR keeps the Pod at 2/3 NotReady forever and the
# Helm post-upgrade hook reports `failed: context deadline exceeded`
# (the 2026-05-03 Phase C.8 root cause). Same pattern as the
# `vaultAnnotations.tests` block above.
vault.hashicorp.com/agent-pre-populate-only: "true"
vault.hashicorp.com/agent-inject-secret-env: "kv/data/audittrace/summariser/db"
vault.hashicorp.com/agent-inject-template-env: |
  {{ "{{ with secret \"kv/data/audittrace/postgres/superuser\" }}" }}
  export PGPASSWORD='{{ "{{ .Data.data.password }}" }}'
  {{ "{{ end }}" }}
  {{ "{{ with secret \"kv/data/audittrace/summariser/db\" }}" }}
  export SUMMARISER_PASSWORD='{{ "{{ .Data.data.password }}" }}'
  {{ "{{ end }}" }}
{{- end }}

{{/*
Vault Agent Injector annotations — memory-scopes provisioning Job
(memory CRUD backoffice). Same `agent-pre-populate-only` posture as
the summariser Job: vault-agent runs as an init container and exits
before the kcadm container starts, so the Pod can complete cleanly
once kcadm + Istio sidecar have shut down.

Exposes KEYCLOAK_ADMIN_PASSWORD only — the Job uses it to authenticate
against the realm's master admin and provision client scopes
idempotently.
*/}}
{{- define "audittrace.vaultAnnotations.memoryScopesJob" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: "memory-scopes-job"
vault.hashicorp.com/agent-inject-status: "update"
vault.hashicorp.com/agent-pre-populate-only: "true"
vault.hashicorp.com/agent-inject-secret-env: "kv/data/audittrace/keycloak/admin"
vault.hashicorp.com/agent-inject-template-env: |
  {{ "{{ with secret \"kv/data/audittrace/keycloak/admin\" }}" }}
  export KEYCLOAK_ADMIN_PASSWORD='{{ "{{ .Data.data.password }}" }}'
  {{ "{{ end }}" }}
{{- end }}

{{/*
LLM stub mutual-exclusion gate.

llmStub.enabled deploys three in-cluster Services named
`<release>-llm-chat` / `-llm-embed` / `-llm-summarizer`. externalLLM.enabled
renders ExternalName Services with the SAME names. Both at once is a name
collision (and a logic error — point memory-server at a real out-of-cluster
llama-server OR at the in-cluster stub, never both). Refuse to render.
Called from templates/NOTES.txt so it evaluates on every helm template /
install / upgrade.
*/}}
{{- define "audittrace.assertLlmStub" -}}
{{- if and (.Values.llmStub | default dict).enabled (.Values.externalLLM | default dict).enabled -}}
  {{- fail "llmStub.enabled=true requires externalLLM.enabled=false — the stub Services shadow the same names as the ExternalName Services. Set externalLLM.enabled=false for stub/wiring tests." -}}
{{- end -}}
{{- end -}}

{{/*
audittrace.webuiOrigin -> webui.publicOrigin, validated. The hosted curator page's
origin is registered as an exact redirect URI of the `audittrace-curator` client
and as its web origin, so it must be an https origin and nothing else: no path,
no trailing slash, no wildcard, no userinfo. Fails the render otherwise (a wrong
origin would silently register a wrong URI). It must also equal the origin
(scheme://host[:port], path ignored, host case-insensitive) of keycloak.hostnameUrl:
the page signs in on its own origin while Keycloak posts its login form to
hostnameUrl, so two origins give LOGIN_ERROR cookie_not_found. Default ports are not
normalised (https://h and https://h:443 differ). Callers include it
only when webui.enabled.
*/}}
{{- define "audittrace.webuiOrigin" -}}
{{- $origin := .Values.webui.publicOrigin | default "" -}}
{{- if not (regexMatch "^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$" $origin) -}}
  {{- fail (printf "webui.publicOrigin must be an https origin like https://host[:port] (no path, no trailing slash), got %q" $origin) -}}
{{- end -}}
{{- $kc := .Values.keycloak.hostnameUrl | default "" -}}
{{- if not (regexMatch "^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/.*)?$" $kc) -}}
  {{- fail (printf "keycloak.hostnameUrl must be an http(s) URL like https://host[:port][/path], got %q" $kc) -}}
{{- end -}}
{{- $kcOrigin := regexFind "^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?" $kc | lower -}}
{{- if ne $kcOrigin ($origin | lower) -}}
  {{- fail (printf "webui.publicOrigin (%s) must be the same origin as keycloak.hostnameUrl (%s): the hosted curator page signs in on its own origin, so Keycloak's login cookie would not match (default ports are not normalised: https://h and https://h:443 are different origins; write the same literal in both values)" $origin $kc) -}}
{{- end -}}
{{- $origin -}}
{{- end -}}

{{/*
console.librechat.models -> the JSON list rendered as the custom endpoint's
`models.default`. The proxy forwards the model name unchanged (ADR-024), so a
deployment fronting a hosted API names that API's model here. Fail closed on
anything but a non-empty list of non-empty strings (a scalar, an empty list or a
blank name would render a config the console cannot use).
*/}}
{{- define "audittrace.consoleModels" -}}
{{- $models := .Values.console.librechat.models -}}
{{- if or (not (kindIs "slice" $models)) (empty $models) -}}
  {{- fail "console.librechat.models must be a non-empty list of model names" -}}
{{- end -}}
{{- range $models -}}
  {{- if or (not (kindIs "string" .)) (eq (trim .) "") -}}
    {{- fail (printf "console.librechat.models entries must be non-empty strings, got %q" (toString .)) -}}
  {{- end -}}
{{- end -}}
{{- $models | toJson -}}
{{- end -}}

{{/*
F39 -- template-time refusals for the Redis ACL wiring (fail closed). Included
once from the memory-server Deployment, which always renders.
*/}}
{{- define "audittrace.redisAcl.validate" -}}
{{- $acl := .Values.redisAcl.enabled -}}
{{- $user := .Values.memoryServer.redis.username -}}
{{- $lc := .Values.console.librechat.redis -}}
{{- if and $user (not $acl) -}}
{{- fail "memoryServer.redis.username needs redisAcl.enabled=true (pass values-redis-acl.yaml): the user does not exist on Redis otherwise" -}}
{{- end -}}
{{- if and $user (eq (toString $user) "default") -}}
{{- fail "memoryServer.redis.username must be a dedicated ACL user, not 'default'" -}}
{{- end -}}
{{- if and $user (not .Values.vault.enabled) -}}
{{- fail "memoryServer.redis.username needs vault.enabled=true: the ACL password comes from Vault only" -}}
{{- end -}}
{{- if and .Values.console.enabled $lc.enabled -}}
{{- if not $acl -}}
{{- fail "console.librechat.redis.enabled needs redisAcl.enabled=true (pass values-redis-acl.yaml): the console must not use the full-power default user" -}}
{{- end -}}
{{- if not .Values.vault.enabled -}}
{{- fail "console.librechat.redis.enabled needs vault.enabled=true: the console ACL password comes from Vault only" -}}
{{- end -}}
{{- if ne (int $lc.db) 0 -}}
{{- fail "console.librechat.redis.db must be 0: the console ACL user denies SELECT, so db 0 is the only database it can use" -}}
{{- end -}}
{{- end -}}
{{- if eq (int .Values.memoryServer.redis.db) (int $lc.db) -}}
{{- fail "memoryServer.redis.db must differ from console.librechat.redis.db (0): the console user must never share a database with the memory-server" -}}
{{- end -}}
{{- end }}

{{/*
F39 -- the console runs on Redis (true only when the console AND its redis
switch are on). One definition so the Deployment, the AuthorizationPolicy and
the Vault policy/role cannot drift.
*/}}
{{- define "audittrace.console.redisEnabled" -}}
{{- if and .Values.console.enabled .Values.console.librechat.redis.enabled -}}
true
{{- end -}}
{{- end }}

{{/*
F39 -- Vault Agent Injector annotations for the console LibreChat pod: exports
REDIS_URI (user + password + db in the URI; the fork's ioredis and node-redis
clients both parse it) from kv/audittrace/redis/console. The password alphabet
is hex (generated), so it needs no URL-encoding.
*/}}
{{- define "audittrace.vaultAnnotations.librechatRedis" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: "librechat"
vault.hashicorp.com/agent-inject-status: "update"
vault.hashicorp.com/agent-inject-secret-env: "kv/data/audittrace/redis/console"
vault.hashicorp.com/agent-inject-template-env: |
  {{ "{{ with secret \"kv/data/audittrace/redis/console\" }}" }}
  export REDIS_URI='redis://console:{{ "{{ .Data.data.password }}" }}@{{ .Release.Name }}-redis-master:6379/{{ int .Values.console.librechat.redis.db }}'
  {{ "{{ end }}" }}
{{- end }}

{{/*
B6 WEB-SEARCH-AUDITED -- the IPv4 networks the page fetcher's NetworkPolicy must refuse.
This is the floor: webSearch.fetcher.deniedCidrs may ADD networks and may never remove
one of these. It mirrors audittrace.services.web_search.resolver.REFUSED_IPV4_NETWORKS;
tests/test_chart_web_search_addendum2.py pins the values default, the render and the code
to one tuple.
*/}}
{{- define "audittrace.webSearch.requiredDeniedCidrs" -}}
{{- list "0.0.0.0/8" "10.0.0.0/8" "100.64.0.0/10" "127.0.0.0/8" "169.254.0.0/16" "172.16.0.0/12" "192.0.0.0/24" "192.0.2.0/24" "192.168.0.0/16" "198.18.0.0/15" "198.51.100.0/24" "203.0.113.0/24" "224.0.0.0/3" | toJson -}}
{{- end }}

{{/* ADDENDUM-4 -- the engine ceiling as a JSON list of names, in the order of the value. */}}
{{- define "audittrace.webSearch.engineNames" -}}
{{- $names := list }}
{{- range (.Values.webSearch.searxng.engines | default list) }}{{ $names = append $names .name }}{{ end }}
{{- $names | toJson -}}
{{- end }}

{{/*
B6 WEB-SEARCH-AUDITED -- fail the render, naming the value, on any web search value
that is stale, unsafe or incomplete. Called from templates/web-search/ (every render).
*/}}
{{- define "audittrace.webSearch.validate" -}}
{{- $ws := .Values.webSearch }}
{{- if hasKey $ws "fetchHosts" }}{{ fail "webSearch.fetchHosts is no longer a chart value: what a page fetch may read is the read-policy file in object storage (PUT /system/web-search/read-policy)" }}{{ end }}
{{- if and (hasKey $ws.api "key") $ws.api.key }}{{ fail "webSearch.api.key must not be a chart value: the search API key is read from Vault kv/<pathPrefix>/web_search/api" }}{{ end }}
{{- $required := include "audittrace.webSearch.requiredDeniedCidrs" . | fromJsonArray }}
{{- $given := $ws.fetcher.deniedCidrs | default list }}
{{- range $required }}
{{- if not (has . $given) }}{{ fail (printf "webSearch.fetcher.deniedCidrs must contain %s (a value may add networks, never remove one)" .) }}{{ end }}
{{- end }}
{{- if $ws.enabled }}
{{- if not (has $ws.provider (list "searxng" "api")) }}{{ fail (printf "webSearch.provider must be \"searxng\" or \"api\" when webSearch.enabled=true, got %q" (toString $ws.provider)) }}{{ end }}
{{- /* a DNS name: dotted labels, the last one starting with a letter (so an IPv4 literal never matches) */ -}}
{{- $hostPattern := "^([a-z0-9]([-a-z0-9]*[a-z0-9])?\\.)+[a-z]([-a-z0-9]*[a-z0-9])?$" }}
{{- if eq $ws.provider "searxng" }}
{{- $engines := $ws.searxng.engines | default list }}
{{- if or (not $engines) (gt (len $engines) 32) }}{{ fail "webSearch.searxng.engines must list 1 to 32 engines when webSearch.provider=searxng: each entry is {name, hosts}; SearXNG loads only these and the memory server validates the engine selection of the read policy against them" }}{{ end }}
{{- $names := list }}
{{- $claimed := list }}
{{- $contact := $ws.searxng.contactUrl | default "" }}
{{- if and $contact (or (not (kindIs "string" $contact)) (not (regexMatch "^(mailto:[!-?A-~]+@[!-?A-~]+|https://[!-~]+)$" (toString $contact))) (gt (len (toString $contact)) 254)) }}{{ fail (printf "webSearch.searxng.contactUrl: %q must be mailto:<address> or https://<url>, without whitespace or control characters" (toString $contact)) }}{{ end }}
{{- range $engines }}
{{- if and (kindIs "map" .) (has .name (list "ahmia" "torch")) }}{{ fail (printf "webSearch.searxng.engines: %q is an onion engine; this chart configures no Tor proxy, so it can never load" .name) }}{{ end }}
{{- if and (kindIs "map" .) (has .name (list "openstreetmap" "wikidata" "wikipedia")) (not $contact) }}{{ fail (printf "webSearch.searxng.engines: %q needs webSearch.searxng.contactUrl (SearXNG refuses to load it without a contact)" .name) }}{{ end }}
{{- if not (kindIs "map" .) }}{{ fail (printf "webSearch.searxng.engines: %q is not an entry of the form {name, hosts}" (toString .)) }}{{ end }}
{{- if or (not (kindIs "string" .name)) (not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9 ._-]{0,62}[A-Za-z0-9])?$" (toString .name))) }}{{ fail (printf "webSearch.searxng.engines: %q is not a SearXNG engine name (letters, digits, space, dot, underscore, hyphen; 1 to 64 characters)" (toString .name)) }}{{ end }}
{{- if has .name $names }}{{ fail (printf "webSearch.searxng.engines: %q is listed twice" .name) }}{{ end }}
{{- $names = append $names .name }}
{{- $hosts := .hosts | default list }}
{{- if and $ws.searxng.enabled (not $hosts) }}{{ fail (printf "webSearch.searxng.engines: %q must list the hosts it reaches (hosts) when webSearch.searxng.enabled=true" .name) }}{{ end }}
{{- if and (not $ws.searxng.enabled) $hosts }}{{ fail (printf "webSearch.searxng.engines: %q lists hosts, but webSearch.searxng.enabled=false renders no egress for a SearXNG you run yourself" .name) }}{{ end }}
{{- range $hosts }}
{{- if not (has . $ws.searxng.engineHosts) }}{{ fail (printf "webSearch.searxng.engines: host %q is not in webSearch.searxng.engineHosts" (toString .)) }}{{ end }}
{{- $claimed = append $claimed . }}
{{- end }}
{{- end }}
{{- if $ws.searxng.enabled }}
{{- range $ws.searxng.engineHosts }}
{{- if not (has . $claimed) }}{{ fail (printf "webSearch.searxng.engineHosts: %q is reached by no engine of webSearch.searxng.engines (an egress host needs an engine that names it)" (toString .)) }}{{ end }}
{{- end }}
{{- if not $ws.searxng.engineHosts }}{{ fail "webSearch.searxng.engineHosts must list at least one host when webSearch.searxng.enabled=true" }}{{ end }}
{{- if not (regexMatch "^sha256:[0-9a-f]{64}$" (toString $ws.searxng.image.digest)) }}{{ fail "webSearch.searxng.image.digest must be a sha256 digest (sha256:<64 hex>): the SearXNG image is pinned by digest, never by tag alone" }}{{ end }}
{{- range $ws.searxng.engineHosts }}
{{- if or (not (kindIs "string" .)) (not (regexMatch $hostPattern .)) }}{{ fail (printf "webSearch.searxng.engineHosts: %q must be a lowercase DNS name (no wildcard, no IP literal, no port)" (toString .)) }}{{ end }}
{{- end }}
{{- end }}
{{- end }}
{{- if eq $ws.provider "api" }}
{{- if not .Values.vault.enabled }}{{ fail "webSearch.provider=api needs vault.enabled=true: the endpoint and the key are read from Vault, never from a value" }}{{ end }}
{{- if not (and (kindIs "string" $ws.api.host) (regexMatch $hostPattern $ws.api.host)) }}{{ fail (printf "webSearch.api.host must be a lowercase DNS name (no wildcard, no IP literal, no port), got %q" (toString $ws.api.host)) }}{{ end }}
{{- end }}
{{- end }}
{{- end }}

{{/*
I3 model catalogue: values that contradict each other fail the render, each naming its fix.
*/}}
{{- define "audittrace.modelCatalogue.validate" -}}
{{- $c := .Values.memoryServer.modelCatalogue -}}
{{- if and .Values.console.librechat.modelsFetch (not $c.enabled) -}}
{{- fail "console.librechat.modelsFetch=true needs memoryServer.modelCatalogue.enabled=true: otherwise the console lists every model of the provider" -}}
{{- end -}}
{{- if $c.enabled -}}
{{- if not $c.seed -}}
{{- fail "memoryServer.modelCatalogue.enabled=true needs a non-empty memoryServer.modelCatalogue.seed (first id = default): without an object every chat would be refused" -}}
{{- end -}}
{{- if and (ne (include "audittrace.objectStorageBackend" .) "minio") (not .Values.webSearch.enabled) (not $c.policyPrefixGranted) -}}
{{- fail "memoryServer.modelCatalogue.enabled=true on an external object store needs memoryServer.modelCatalogue.policyPrefixGranted=true once GET and PUT on policy/models/* are granted to the memory server there" -}}
{{- end -}}
{{- end -}}
{{- end -}}
