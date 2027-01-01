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

{{/*
THE BUILD SANDBOX (THREAT_MODEL R2). Every pod that can run a build (api, worker, version pools)
carries the same boundary as Compose: the per-run uid sandbox (BOSS_SANDBOX_ISOLATION=required,
the network fence enforced) inside a gVisor pod (runtimeClassName). Without it builds are
REFUSED (SandboxUnavailable), never run as the control plane's uid. Turning any of it off needs
an explicit, loudly named opt-out; anything else fails the render.
*/}}
{{- define "boss.sandboxCheck" -}}
{{- $s := .Values.sandbox | default dict -}}
{{- if $s.enabled -}}
{{- if and (not $s.runtimeClassName) (not $s.allowSharedKernel) -}}
{{- fail "sandbox.runtimeClassName is empty: builds would share the node's kernel. Install gVisor and set sandbox.runtimeClassName (default \"gvisor\"), or set sandbox.allowSharedKernel=true to run the per-run uid sandbox on the default runtime (the Compose boundary, no gVisor)." -}}
{{- end -}}
{{- if not (has (toString $s.network) (list "enforce" "required")) -}}
{{- fail (printf "sandbox.network must be \"enforce\" or \"required\" (got %q). An unfenced build network needs sandbox.enabled=false with sandbox.allowUnsandboxedBuilds=true." (toString $s.network)) -}}
{{- end -}}
{{- range $comp := list "api" "worker" -}}
{{- range $e := (index $.Values $comp "extraEnv") | default list -}}
{{- if has $e.name (list "BOSS_SANDBOX_ISOLATION" "BOSS_SANDBOX_NETWORK" "BOSS_SANDBOX_HELPER") -}}
{{- fail (printf "%s.extraEnv sets %s: the build sandbox is set by the `sandbox` values only (a per-pod override could fall back to running builds unisolated)." $comp $e.name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- else if not $s.allowUnsandboxedBuilds -}}
{{- fail "sandbox.enabled=false would run builds unsandboxed, as the control plane's uid with its secrets. Keep sandbox.enabled=true, or set sandbox.allowUnsandboxedBuilds=true to accept that explicitly (never with untrusted code)." -}}
{{- end -}}
{{- end -}}

{{/* The isolation mode the engine runs builds with: never `auto` (which falls back silently). */}}
{{- define "boss.sandboxIsolation" -}}
{{- if .Values.sandbox.enabled -}}required{{- else -}}off{{- end -}}
{{- end -}}

{{- define "boss.sandboxNetwork" -}}
{{- if .Values.sandbox.enabled -}}{{ .Values.sandbox.network }}{{- else -}}off{{- end -}}
{{- end -}}

{{/* Pod-spec lines for a pod that can run builds. Call with (dict "root" $ "podSecurityContext" <component's>). */}}
{{- define "boss.sandboxPodSpec" -}}
{{- $root := .root -}}
{{- if and $root.Values.sandbox.enabled $root.Values.sandbox.runtimeClassName }}
runtimeClassName: {{ $root.Values.sandbox.runtimeClassName | quote }}
{{- end }}
securityContext:
{{- if $root.Values.sandbox.enabled }}
  {{- toYaml $root.Values.sandbox.podSecurityContext | nindent 2 }}
{{- else }}
  {{- toYaml .podSecurityContext | nindent 2 }}
{{- end }}
{{- end -}}

{{/* Container securityContext for a container that can run builds. */}}
{{- define "boss.sandboxContainerSecurityContext" -}}
{{- $root := .root -}}
{{- if $root.Values.sandbox.enabled -}}
{{- toYaml $root.Values.sandbox.containerSecurityContext -}}
{{- else -}}
{{- toYaml .securityContext -}}
{{- end -}}
{{- end -}}

{{/* The sandbox's run and shim roots: writable, per pod. */}}
{{- define "boss.sandboxVolumeMounts" -}}
{{- if .Values.sandbox.enabled }}
- name: sandbox-runs
  mountPath: /var/lib/boss/sandboxes
- name: sandbox-shim
  mountPath: /run/boss-shim
{{- end }}
{{- end -}}

{{- define "boss.sandboxVolumes" -}}
{{- if .Values.sandbox.enabled }}
- name: sandbox-runs
  emptyDir: {}
- name: sandbox-shim
  emptyDir:
    medium: Memory
{{- end }}
{{- end -}}
