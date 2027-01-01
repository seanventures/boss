{{/*
Expand the name of the chart.
*/}}
{{- define "boss.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "boss.fullname" -}}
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
Create chart name and version as used by the chart label.
*/}}
{{- define "boss.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels across all BOSS Kubernetes resources.
*/}}
{{- define "boss.labels" -}}
helm.sh/chart: {{ include "boss.chart" . }}
app.kubernetes.io/name: {{ include "boss.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
boss.ai/deployment-profile: {{ .Values.deploymentProfile | quote }}
{{- end }}

{{/*
Component selector labels.
*/}}
{{- define "boss.selectorLabels" -}}
app.kubernetes.io/name: {{ include "boss.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
ServiceAccount name.
*/}}
{{- define "boss.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "boss.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
API container image.
*/}}
{{- define "boss.apiImage" -}}
{{- $tag := default .Chart.AppVersion .Values.image.api.tag }}
{{- include "boss.withRegistry" (dict "root" . "ref" (printf "%s:%s" .Values.image.api.repository $tag)) }}
{{- end }}

{{/*
Worker container image.
*/}}
{{- define "boss.workerImage" -}}
{{- $tag := default .Chart.AppVersion .Values.image.worker.tag }}
{{- include "boss.withRegistry" (dict "root" . "ref" (printf "%s:%s" .Values.image.worker.repository $tag)) }}
{{- end }}

{{/*
Effective BOSS code version for run pinning (BOSSAPP-1518).
*/}}
{{- define "boss.codeVersion" -}}
{{- default .Chart.AppVersion .Values.worker.codeVersion }}
{{- end }}

{{/*
DNS-safe slug for a version string (e.g., "1.3.1" -> "1-3-1").
*/}}
{{- define "boss.versionSlug" -}}
{{- . | lower | replace "." "-" | replace "_" "-" | trunc 24 | trimSuffix "-" }}
{{- end }}

{{/*
Budget Governor ceiling annotations applied to HPA/KEDA resources.
INVARIANT: Budget governor always wins over autoscaler.
*/}}
{{- define "boss.budgetGovernorAnnotations" -}}
boss.ai/budget-governor-enabled: {{ .Values.autoscaling.budgetGovernor.enabled | quote }}
boss.ai/budget-governor-wins: {{ .Values.autoscaling.budgetGovernor.overrideAutoscaler | quote }}
boss.ai/budget-red-max-replicas: {{ .Values.autoscaling.budgetGovernor.redStateMaxReplicas | quote }}
boss.ai/budget-orange-allow-scale-up: {{ .Values.autoscaling.budgetGovernor.orangeStateAllowScaleUp | quote }}
boss.ai/budget-concurrency-ceiling: {{ .Values.autoscaling.budgetGovernor.concurrencyCeiling | quote }}
boss.ai/budget-enforcement-mode: {{ .Values.autoscaling.budgetGovernor.enforcementMode | quote }}
{{- end }}

{{/*
============================================================================
THE REFERENCE DEPLOYMENT (Phase 6): helpers for templates/components.yaml and
templates/networkpolicy-components.yaml.
============================================================================
*/}}

{{/*
A component's image: global.imageRegistry + repository + tag (BOSS's own images take
global.imageTag, else the Chart appVersion; third-party images keep their pinned tag).
Call with (dict "root" $ "image" $component.image).
*/}}
{{- define "boss.componentImage" -}}
{{- $root := .root }}
{{- $img := .image }}
{{- $tag := $img.tag | default (default $root.Chart.AppVersion $root.Values.global.imageTag) }}
{{- $registry := $root.Values.global.imageRegistry | default "" | trimSuffix "/" }}
{{- if $registry }}
{{- printf "%s/%s:%s" $registry $img.repository $tag }}
{{- else }}
{{- printf "%s:%s" $img.repository $tag }}
{{- end }}
{{- end }}

{{/*
A component's in-cluster Service name.
*/}}
{{- define "boss.componentService" -}}
{{- printf "%s-%s" (include "boss.fullname" .root) .name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Secret-backed environment variables: every entry is a variable name (the key in
credentials.existingSecret is the same name) or {name, key}. credentials.refs points a variable
at another Secret. Optional unless listed in credentials.required. NEVER a literal value.
Call with (dict "root" $ "entries" $list).
*/}}
{{- define "boss.secretEnv" -}}
{{- $root := .root }}
{{- $creds := $root.Values.credentials }}
{{- range .entries }}
{{- $name := . }}
{{- $key := . }}
{{- if kindIs "map" . }}
{{- $name = .name }}
{{- $key = .key | default .name }}
{{- end }}
{{- $secret := $creds.existingSecret }}
{{- if hasKey $creds.refs $name }}
{{- $ref := get $creds.refs $name }}
{{- $secret = $ref.name | default $creds.existingSecret }}
{{- $key = $ref.key | default $key }}
{{- end }}
- name: {{ $name }}
  valueFrom:
    secretKeyRef:
      name: {{ required "credentials.existingSecret: name the Secret that holds BOSS's credentials (never inline them)" $secret | quote }}
      key: {{ $key | quote }}
      optional: {{ not (has $name $creds.required) }}
{{- end }}
{{- end }}

{{/*
Volume mounts of the shared volumes a pod lists. Call with (dict "root" $ "names" $list).
*/}}
{{- define "boss.sharedVolumeMounts" -}}
{{- $root := .root }}
{{- range .names }}
{{- $vol := get $root.Values.sharedVolumes.volumes . }}
- name: shared-{{ . | kebabcase }}
  mountPath: {{ $vol.mountPath }}
{{- end }}
{{- end }}

{{- define "boss.sharedVolumes" -}}
{{- $root := .root }}
{{- range .names }}
- name: shared-{{ . | kebabcase }}
  persistentVolumeClaim:
    claimName: {{ include "boss.fullname" $root }}-{{ . | kebabcase }}
{{- end }}
{{- end }}

{{/*
Is component NAME (its k8s name, e.g. "egress") enabled? "api" and "worker" always are.
Call with (dict "root" $ "name" "egress"); prints "true" or "".
*/}}
{{- define "boss.componentEnabled" -}}
{{- $root := .root }}
{{- $want := .name }}
{{- if or (eq $want "api") (eq $want "worker") }}true{{- else }}
{{- range $key, $c := $root.Values.components }}
{{- if and (eq $c.name $want) $c.enabled }}true{{- end }}
{{- end }}
{{- end }}
{{- end }}

{{/*
An image reference with global.imageRegistry in front (air-gapped: the local registry).
Call with (dict "root" $ "ref" "name:tag").
*/}}
{{- define "boss.withRegistry" -}}
{{- $registry := ((.root.Values.global).imageRegistry) | default "" | trimSuffix "/" }}
{{- if $registry }}{{ printf "%s/%s" $registry .ref }}{{ else }}{{ .ref }}{{ end }}
{{- end }}
