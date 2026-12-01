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
{{- printf "%s:%s" .Values.image.api.repository $tag }}
{{- end }}

{{/*
Worker container image.
*/}}
{{- define "boss.workerImage" -}}
{{- $tag := default .Chart.AppVersion .Values.image.worker.tag }}
{{- printf "%s:%s" .Values.image.worker.repository $tag }}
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
